import os
import json
import time
import zlib
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

TURSO_DB_URL = os.environ.get(
    "TURSO_DB_URL"
) or os.environ.get(
    "TURSO_DATABASE_URL"
) or "https://sale-purchase-db-ashishx70.aws-ap-south-1.turso.io"
if TURSO_DB_URL.startswith("libsql://"):
    TURSO_DB_URL = TURSO_DB_URL.replace("libsql://", "https://")

TURSO_AUTH_TOKEN = os.environ.get(
    "TURSO_AUTH_TOKEN",
    "eyJhbGciOiJFZERTQSIsInR5cCI6IkpXVCJ9.eyJhIjoicnciLCJpYXQiOjE3OTQ1ODEyOTMsImlkIjoiMDFhMWQ1NjAtMmIwMS03ZmZhLWJlNDktYTlmMDBiNzNmY2MyIiwia2lkIjoianBTUEJoNkJBcHcwVXN2Mmx5eWZPRUpBZWpiaF9VVlp4d2x6MGZwT1lBRSIsInJpZCI6IjFlMzFmZTc4LTU4MTItNDkxNi1hYmI1LWUzZDgzZDAxNTA2YyJ9.qOHHq62dlCuJ527kuawkcaaOHKTR5IdStrWRG5gUcHz3xFPI-td6RaYTOdInv-ZriJNhx3dTjUntuU0R-O2gCw"
)

TURSO_PLATFORM_API_TOKEN = os.environ.get(
    "TURSO_PLATFORM_API_TOKEN"
) or os.environ.get(
    "TURSO_API_TOKEN", ""
)

TURSO_ORG_SLUG = os.environ.get("TURSO_ORG_SLUG", "ashishx70")

# Persistent HTTP Session with connection pooling
_session = requests.Session()
_adapter = HTTPAdapter(
    pool_connections=20,
    pool_maxsize=20,
    max_retries=Retry(total=3, backoff_factor=0.3, status_forcelist=[502, 503, 504])
)
_session.mount("https://", _adapter)
_session.mount("http://", _adapter)


def _get_headers():
    return {
        "Authorization": f"Bearer {TURSO_AUTH_TOKEN}",
        "Content-Type": "application/json"
    }


def to_turso_val(v):
    if v is None:
        return {"type": "null"}
    elif isinstance(v, bool):
        return {"type": "integer", "value": str(int(v))}
    elif isinstance(v, int):
        return {"type": "integer", "value": str(v)}
    elif isinstance(v, float):
        return {"type": "float", "value": float(v)}
    else:
        return {"type": "text", "value": str(v)}


def parse_turso_rows(execute_result):
    cols = [c.get("name") for c in execute_result.get("cols", [])]
    rows = []
    for r in execute_result.get("rows", []):
        row_dict = {}
        for idx, col_val in enumerate(r):
            v_type = col_val.get("type")
            val = col_val.get("value")
            if v_type == "integer":
                val = int(val) if val is not None else 0
            elif v_type == "float":
                val = float(val) if val is not None else 0.0
            elif v_type == "null":
                val = None
            row_dict[cols[idx]] = val
        rows.append(row_dict)
    return rows


def execute_pipeline(stmts, timeout=20):
    """
    Executes a list of statement dicts against Turso HTTP Pipeline API.
    stmts: [{'sql': '...', 'args': [...]}, ...]
    Returns list of parsed execute result dicts.
    """
    url = f"{TURSO_DB_URL}/v2/pipeline"
    requests_payload = []
    for s in stmts:
        requests_payload.append({
            "type": "execute",
            "stmt": {
                "sql": s["sql"],
                "args": s.get("args", [])
            }
        })
    requests_payload.append({"type": "close"})

    payload_bytes = json.dumps({"requests": requests_payload}, separators=(",", ":")).encode("utf-8")
    resp = _session.post(
        url,
        headers=_get_headers(),
        data=payload_bytes,
        timeout=timeout
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Turso pipeline error HTTP {resp.status_code}: {resp.text}")

    data = resp.json()
    results = []
    for res_item in data.get("results", []):
        if res_item.get("type") == "ok":
            response_obj = res_item.get("response", {})
            if response_obj.get("type") == "execute":
                results.append(response_obj.get("result", {}))
        elif res_item.get("type") == "error":
            err_msg = res_item.get("error", {}).get("message", "Unknown Turso Error")
            raise RuntimeError(f"Turso Query Error: {err_msg}")
    return results


def ensure_tables():
    """Ensure required tables exist in Turso with dedicated separation for sheet details and system cache."""
    ddl_stmts = [
        # Dedicated cache for Sheet details (name, web_app_url, sheet_url)
        {
            "sql": """CREATE TABLE IF NOT EXISTS sheet_details_cache (
                sheet_name TEXT PRIMARY KEY,
                web_app_url TEXT DEFAULT '',
                sheet_url TEXT DEFAULT '',
                updated_at REAL DEFAULT 0
            )"""
        },
        # Dedicated cache for session and system state
        {
            "sql": """CREATE TABLE IF NOT EXISTS system_cache (
                key TEXT PRIMARY KEY,
                value TEXT DEFAULT '',
                updated_at REAL DEFAULT 0
            )"""
        },
        # Pure Sales Cache table (NO system rows allowed)
        {
            "sql": """CREATE TABLE IF NOT EXISTS sale_cache (
                key TEXT PRIMARY KEY,
                qty REAL DEFAULT 0,
                rate REAL DEFAULT 0,
                state TEXT DEFAULT '',
                seller_name TEXT DEFAULT '',
                sheet_name TEXT DEFAULT ''
            )"""
        },
        # Pure Purchase Cache table (NO system rows allowed)
        {
            "sql": """CREATE TABLE IF NOT EXISTS purchase_cache (
                key TEXT PRIMARY KEY,
                qty REAL DEFAULT 0,
                rate REAL DEFAULT 0,
                state TEXT DEFAULT '',
                seller_name TEXT DEFAULT '',
                sheet_name TEXT DEFAULT ''
            )"""
        },
        {"sql": "CREATE INDEX IF NOT EXISTS idx_sale_sheet ON sale_cache(sheet_name)"},
        {"sql": "CREATE INDEX IF NOT EXISTS idx_purch_sheet ON purchase_cache(sheet_name)"}
    ]
    try:
        execute_pipeline(ddl_stmts, timeout=15)
        return True
    except Exception as e:
        print(f"[TURSO INIT ERROR]: {e}", flush=True)
        return False


def get_turso_session(cache_session_file=None):
    """Retrieve the cached session metadata from dedicated system_cache table."""
    data = {"synced_at": 0, "active_sheets": []}
    try:
        results = execute_pipeline([{
            "sql": "SELECT value FROM system_cache WHERE key = ?",
            "args": [to_turso_val("__CACHE_SESSION__")]
        }], timeout=5)
        if results:
            rows = parse_turso_rows(results[0])
            if rows and rows[0].get("value"):
                return json.loads(rows[0]["value"])
    except Exception as e:
        print(f"[SESSION TURSO READ ERR]: {e}", flush=True)

    if cache_session_file and os.path.exists(cache_session_file):
        try:
            with open(cache_session_file, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            pass
    return data


def save_turso_session(data, cache_session_file=None):
    """Save session metadata to dedicated system_cache table."""
    try:
        sql = "INSERT OR REPLACE INTO system_cache (key, value, updated_at) VALUES (?, ?, ?)"
        args = [to_turso_val("__CACHE_SESSION__"), to_turso_val(json.dumps(data)), to_turso_val(time.time())]
        execute_pipeline([{"sql": sql, "args": args}], timeout=10)
    except Exception as e:
        print(f"[SESSION TURSO WRITE ERR]: {e}", flush=True)

    if cache_session_file:
        try:
            with open(cache_session_file, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
        except Exception as e:
            print(f"[CACHE SESSION ERROR]: {e}", flush=True)


def load_fy_settings_turso():
    """Load Sheet details (names and URLs) from dedicated sheet_details_cache table."""
    try:
        results = execute_pipeline([{
            "sql": "SELECT sheet_name, web_app_url, sheet_url FROM sheet_details_cache",
            "args": []
        }], timeout=5)
        if results:
            rows = parse_turso_rows(results[0])
            if rows:
                urls = {}
                sheet_urls = {}
                for r in rows:
                    s_name = r.get("sheet_name")
                    if s_name:
                        if r.get("web_app_url"):
                            urls[s_name] = r.get("web_app_url")
                        if r.get("sheet_url"):
                            sheet_urls[s_name] = r.get("sheet_url")
                if urls or sheet_urls:
                    return urls, sheet_urls
    except Exception as e:
        print(f"[FY SETTINGS TURSO LOAD ERR]: {e}", flush=True)
    return None, None


def save_fy_settings_turso(full_data):
    """Save Sheet details (names, web app URLs, and sheet URLs) into dedicated sheet_details_cache table."""
    try:
        urls = full_data.get("urls", {}) if isinstance(full_data, dict) else {}
        sheet_urls = full_data.get("sheet_urls", {}) if isinstance(full_data, dict) else {}
        all_sheet_names = set(list(urls.keys()) + list(sheet_urls.keys()))

        if not all_sheet_names:
            return False

        stmts = []
        now = time.time()
        for s_name in all_sheet_names:
            w_url = urls.get(s_name, "")
            sh_url = sheet_urls.get(s_name, "")
            stmts.append({
                "sql": "INSERT OR REPLACE INTO sheet_details_cache (sheet_name, web_app_url, sheet_url, updated_at) VALUES (?, ?, ?, ?)",
                "args": [to_turso_val(s_name), to_turso_val(w_url), to_turso_val(sh_url), to_turso_val(now)]
            })

        execute_pipeline(stmts, timeout=10)
        print(f"[SHEET DETAILS] Successfully cached {len(stmts)} sheets into sheet_details_cache table in Turso!", flush=True)
        return True
    except Exception as e:
        print(f"[SHEET DETAILS TURSO WRITE ERR]: {e}", flush=True)
        return False


def nill_turso_tables(cache_session_file=None):
    """
    Wipes sale_cache and purchase_cache tables to 0 rows using one-shot DROP & RECREATE.
    Leaves sheet_details_cache completely untouched!
    Takes ~50ms, zero row-by-row write waste in Turso.
    """
    try:
        stmts = [
            {"sql": "DROP TABLE IF EXISTS sale_cache"},
            {"sql": "CREATE TABLE IF NOT EXISTS sale_cache (key TEXT PRIMARY KEY, qty REAL DEFAULT 0, rate REAL DEFAULT 0, state TEXT DEFAULT '', seller_name TEXT DEFAULT '', sheet_name TEXT DEFAULT '')"},
            {"sql": "CREATE INDEX IF NOT EXISTS idx_sale_sheet ON sale_cache(sheet_name)"},
            {"sql": "DROP TABLE IF EXISTS purchase_cache"},
            {"sql": "CREATE TABLE IF NOT EXISTS purchase_cache (key TEXT PRIMARY KEY, qty REAL DEFAULT 0, rate REAL DEFAULT 0, state TEXT DEFAULT '', seller_name TEXT DEFAULT '', sheet_name TEXT DEFAULT '')"},
            {"sql": "CREATE INDEX IF NOT EXISTS idx_purch_sheet ON purchase_cache(sheet_name)"}
        ]
        execute_pipeline(stmts, timeout=30)
        save_turso_session({"synced_at": 0, "active_sheets": []}, cache_session_file)
        print("[TURSO NILL] Successfully one-shot reset cache tables to 0 rows while preserving sheet details.", flush=True)
        return True
    except Exception as e:
        print(f"[NILL TURSO ERROR]: {e}", flush=True)
        return False


def get_turso_live_counts():
    """Retrieve row counts of sale_cache and purchase_cache (pure counts)."""
    try:
        stmts = [
            {"sql": "SELECT COUNT(*) as cnt FROM sale_cache"},
            {"sql": "SELECT COUNT(*) as cnt FROM purchase_cache"}
        ]
        results = execute_pipeline(stmts, timeout=10)
        if len(results) >= 2:
            s_rows = parse_turso_rows(results[0])
            p_rows = parse_turso_rows(results[1])
            s_cnt = int(s_rows[0].get("cnt", 0)) if s_rows else 0
            p_cnt = int(p_rows[0].get("cnt", 0)) if p_rows else 0
            return s_cnt, p_cnt
    except Exception as e:
        print(f"[TURSO LIVE COUNT ERR]: {e}", flush=True)
    return 0, 0


def compute_row_fingerprint(row, is_sale=True):
    """Compute a compact 32-bit CRC fingerprint for diff-based Turso sync."""
    try:
        qty = round(float(row.get("qty") or 0), 4) + 0.0
    except (TypeError, ValueError):
        qty = 0.0
    try:
        rate = round(float(row.get("rate") or 0), 4) + 0.0
    except (TypeError, ValueError):
        rate = 0.0
    seller = str(row.get("seller_name") or "").strip()[:150]
    if is_sale:
        state = str(row.get("state") or "").strip()[:50]
        raw = f"{qty}|{rate}|{state}|{seller}"
    else:
        raw = f"{qty}|{rate}|{seller}"
    return zlib.crc32(raw.encode("utf-8"))


def fetch_existing_sheet_hashes(sheet_or_fy, is_sale=True, page_size=15000):
    """
    Fetch {KEY_UPPER: crc32_int} for all rows of a sheet currently stored in Turso.
    Uses keyset pagination over implicit rowid to avoid timeouts and minimize RAM.
    """
    candidates = _sheet_name_candidates(sheet_or_fy)
    if not candidates:
        return {}

    table = "sale_cache" if is_sale else "purchase_cache"
    placeholders = ",".join(["?"] * len(candidates))
    cand_args = [to_turso_val(c) for c in candidates]
    hashes = {}
    last_rowid = 0

    while True:
        sql = (
            f"SELECT rowid, key, qty, rate, state, seller_name "
            f"FROM {table} "
            f"WHERE sheet_name IN ({placeholders}) AND rowid > ? "
            f"ORDER BY rowid ASC LIMIT ?"
        )
        args = cand_args + [to_turso_val(last_rowid), to_turso_val(page_size)]
        results = execute_pipeline([{"sql": sql, "args": args}], timeout=25)
        if not results:
            break
        rows = parse_turso_rows(results[0])
        if not rows:
            break
        for row in rows:
            k = str(row.get("key") or "").strip().upper()
            if k:
                hashes[k] = compute_row_fingerprint(row, is_sale=is_sale)
            rid = int(row.get("rowid") or 0)
            if rid > last_rowid:
                last_rowid = rid
        if len(rows) < page_size:
            break

    return hashes


def delete_stale_keys_from_turso(table_name, keys, chunk_size=400):
    """Delete specific stale keys from Turso in batched IN clauses (never wipes whole table)."""
    if not keys:
        return 0
    clean_keys = list({str(k).strip().upper() for k in keys if k})
    if not clean_keys:
        return 0

    deleted = 0
    for i in range(0, len(clean_keys), chunk_size):
        chunk = clean_keys[i:i + chunk_size]
        placeholders = ",".join(["?"] * len(chunk))
        sql = f"DELETE FROM {table_name} WHERE key IN ({placeholders})"
        args = [to_turso_val(k) for k in chunk]
        execute_pipeline([{"sql": sql, "args": args}], timeout=20)
        deleted += len(chunk)
    return deleted


def batch_insert_turso(table_name, rows, chunk_size=2500, pipeline_batch=5000):
    """
    Inserts a list of dicts into table_name using multi-row INSERT OR REPLACE.
    Each SQL statement uses up to chunk_size (2,500 rows = 15,000 params, safely under
    SQLite's 32,766 parameter limit), and up to pipeline_batch (5,000 rows) per HTTP call.
    """
    if not rows:
        return 0

    total_inserted = 0
    for p_start in range(0, len(rows), pipeline_batch):
        pipe_rows = rows[p_start:p_start + pipeline_batch]
        stmts = []
        for i in range(0, len(pipe_rows), chunk_size):
            chunk = pipe_rows[i:i + chunk_size]
            vals = []
            args = []
            for r in chunk:
                vals.append("(?, ?, ?, ?, ?, ?)")
                args.extend([
                    to_turso_val(r.get("key", "")),
                    to_turso_val(r.get("qty", 0)),
                    to_turso_val(r.get("rate", 0)),
                    to_turso_val(r.get("state", "")),
                    to_turso_val(r.get("seller_name", "")),
                    to_turso_val(r.get("sheet_name", ""))
                ])
            sql = f"INSERT OR REPLACE INTO {table_name} (key, qty, rate, state, seller_name, sheet_name) VALUES " + ",".join(vals)
            stmts.append({"sql": sql, "args": args})
        if stmts:
            execute_pipeline(stmts, timeout=45)
        total_inserted += len(pipe_rows)
    return total_inserted


def query_turso_lookup(keys, is_sale=True, chunk_size=300):
    """
    Ultra-fast batch lookup for sales or purchase keys from Turso.
    Returns: mapping[clean_key] = {"qty": ..., "rate": ..., "state": ..., "sellerName": ...}
    """
    if not keys:
        return {}

    mapping = {}
    table = "sale_cache" if is_sale else "purchase_cache"
    clean_keys = list(set(str(k).strip().upper() for k in keys if k))

    for i in range(0, len(clean_keys), chunk_size):
        chunk = clean_keys[i:i + chunk_size]
        placeholders = ",".join(["?"] * len(chunk))
        sql = f"SELECT key, qty, rate, state, seller_name FROM {table} WHERE key IN ({placeholders})"
        args = [to_turso_val(k) for k in chunk]
        try:
            results = execute_pipeline([{"sql": sql, "args": args}], timeout=15)
            if results:
                rows = parse_turso_rows(results[0])
                for row in rows:
                    k = str(row.get("key", "")).strip().upper()
                    if k:
                        mapping[k] = {
                            "qty": row.get("qty", 0),
                            "rate": row.get("rate", 0),
                            "state": row.get("state", "") if is_sale else "",
                            "sellerName": row.get("seller_name", "")
                        }
        except Exception as e:
            print(f"[TURSO LOOKUP EXCEPTION]: {e}", flush=True)

    return mapping


def _sheet_name_candidates(sheet_or_fy):
    """Build exact sheet_name candidates (e.g. '2026-27' and 'AJ&MY&FK SALE-PURCHASE 2026-27')."""
    import re
    raw = str(sheet_or_fy or "").strip()
    if not raw:
        return []
    candidates = [raw]
    m = re.search(r'(\d{4}-\d{2}(?:-\d+)?)', raw)
    if m:
        fy_tok = m.group(1)
        if fy_tok not in candidates:
            candidates.append(fy_tok)
        full_tok = f"AJ&MY&FK SALE-PURCHASE {fy_tok}"
        if full_tok not in candidates:
            candidates.append(full_tok)
    return candidates


def get_turso_sheet_counts(sheet_or_fy):
    """Return (sale_count, purchase_count) in Turso for a given sheet/FY, or (0, 0) if empty/unavailable."""
    candidates = _sheet_name_candidates(sheet_or_fy)
    if not candidates:
        return 0, 0
    try:
        placeholders = ",".join(["?"] * len(candidates))
        args = [to_turso_val(c) for c in candidates]
        stmts = [
            {"sql": f"SELECT COUNT(*) as cnt FROM sale_cache WHERE sheet_name IN ({placeholders})", "args": args},
            {"sql": f"SELECT COUNT(*) as cnt FROM purchase_cache WHERE sheet_name IN ({placeholders})", "args": args},
        ]
        results = execute_pipeline(stmts, timeout=8)
        if len(results) >= 2:
            s_rows = parse_turso_rows(results[0])
            p_rows = parse_turso_rows(results[1])
            s_cnt = int(s_rows[0].get("cnt", 0)) if s_rows else 0
            p_cnt = int(p_rows[0].get("cnt", 0)) if p_rows else 0
            return s_cnt, p_cnt
    except Exception as e:
        print(f"[TURSO SHEET COUNT ERR]: {e}", flush=True)
    return 0, 0


def find_existing_keys_in_turso(keys, is_sale=True, chunk_size=400):
    """Return the subset of uppercase keys that already exist in Turso sale_cache/purchase_cache."""
    if not keys:
        return set()

    from concurrent.futures import ThreadPoolExecutor
    table = "sale_cache" if is_sale else "purchase_cache"
    clean_keys = list({str(k).strip().upper() for k in keys if k})
    if not clean_keys:
        return set()

    chunks = [clean_keys[i:i + chunk_size] for i in range(0, len(clean_keys), chunk_size)]

    def _query_chunk(chunk):
        placeholders = ",".join(["?"] * len(chunk))
        sql = f"SELECT key FROM {table} WHERE key IN ({placeholders})"
        args = [to_turso_val(k) for k in chunk]
        found = set()
        results = execute_pipeline([{"sql": sql, "args": args}], timeout=15)
        if results:
            for row in parse_turso_rows(results[0]):
                k = str(row.get("key", "")).strip().upper()
                if k:
                    found.add(k)
        return found

    existing = set()
    with ThreadPoolExecutor(max_workers=4) as pool:
        for res_set in pool.map(_query_chunk, chunks):
            existing.update(res_set)
    return existing


_usage_cache = {
    "timestamp": 0,
    "data": None
}


def format_turso_count(n):
    if n >= 1_000_000_000:
        return f"{n / 1_000_000_000:.2f}B"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 1_000:
        return f"{n / 1_000:.2f}K"
    return str(n)


def format_turso_bytes(b):
    if b >= 1_000_000_000:
        return f"{b / 1_000_000_000:.2f} GB"
    if b >= 1_000_000:
        return f"{b / 1_000_000:.2f} MB"
    if b >= 1_000:
        return f"{b / 1_000:.2f} KB"
    return f"{b} B"


def get_platform_usage(force_refresh=False):
    """
    Fetch Turso organization resource usage (Rows Read, Rows Written, Syncs, Storage)
    via Turso Platform Management API. Caches response for 30s.
    """
    global _usage_cache
    now = time.time()
    if not force_refresh and _usage_cache["data"] and (now - _usage_cache["timestamp"] < 30):
        return _usage_cache["data"]

    token = os.environ.get("TURSO_PLATFORM_API_TOKEN") or os.environ.get("TURSO_API_TOKEN") or TURSO_PLATFORM_API_TOKEN
    if not token or not token.strip():
        return {
            "success": False,
            "configured": False,
            "plan": "starter",
            "plan_label": "Starter Plan",
            "rows_read": {"raw": 0, "formatted": "0", "limit_raw": 500_000_000, "limit_formatted": "500M", "percent": 0.0},
            "rows_written": {"raw": 0, "formatted": "0", "limit_raw": 10_000_000, "limit_formatted": "10M", "percent": 0.0},
            "syncs": {"raw": 0, "formatted": "0 B", "limit_raw": 3_000_000_000, "limit_formatted": "3 GB", "percent": 0.0},
            "storage": {"raw": 0, "formatted": "0 B", "limit_raw": 5_000_000_000, "limit_formatted": "5 GB", "percent": 0.0}
        }

    url = f"https://api.turso.tech/v1/organizations/{TURSO_ORG_SLUG}/usage"
    headers = {
        "Authorization": f"Bearer {token.strip()}",
        "Accept": "application/json"
    }

    try:
        r = _session.get(url, headers=headers, timeout=8)
        if r.status_code == 200:
            res_json = r.json()
            total = res_json.get("total", {})
            
            rows_read = total.get("rows_read", 0)
            rows_written = total.get("rows_written", 0)
            storage_bytes = total.get("storage_bytes", 0)
            bytes_synced = total.get("bytes_synced", 0)
            
            limit_rows_read = 500_000_000
            limit_rows_written = 10_000_000
            limit_syncs_bytes = 3_000_000_000
            limit_storage_bytes = 5_000_000_000

            pct_read = round(min(100.0, (rows_read / limit_rows_read) * 100), 2) if limit_rows_read else 0.0
            pct_written = round(min(100.0, (rows_written / limit_rows_written) * 100), 2) if limit_rows_written else 0.0
            pct_synced = round(min(100.0, (bytes_synced / limit_syncs_bytes) * 100), 2) if limit_syncs_bytes else 0.0
            pct_storage = round(min(100.0, (storage_bytes / limit_storage_bytes) * 100), 2) if limit_storage_bytes else 0.0

            data = {
                "success": True,
                "plan": "starter",
                "plan_label": "Starter Plan",
                "rows_read": {
                    "raw": rows_read,
                    "formatted": format_turso_count(rows_read),
                    "limit_raw": limit_rows_read,
                    "limit_formatted": "500M",
                    "percent": pct_read
                },
                "rows_written": {
                    "raw": rows_written,
                    "formatted": format_turso_count(rows_written),
                    "limit_raw": limit_rows_written,
                    "limit_formatted": "10M",
                    "percent": pct_written
                },
                "syncs": {
                    "raw": bytes_synced,
                    "formatted": format_turso_bytes(bytes_synced),
                    "limit_raw": limit_syncs_bytes,
                    "limit_formatted": "3 GB",
                    "percent": pct_synced
                },
                "storage": {
                    "raw": storage_bytes,
                    "formatted": format_turso_bytes(storage_bytes),
                    "limit_raw": limit_storage_bytes,
                    "limit_formatted": "5 GB",
                    "percent": pct_storage
                }
            }
            _usage_cache["timestamp"] = now
            _usage_cache["data"] = data
            return data
        else:
            print(f"[TURSO USAGE API ERROR] HTTP {r.status_code}: {r.text}", flush=True)
    except Exception as e:
        print(f"[TURSO USAGE API EXCEPTION]: {e}", flush=True)

    if _usage_cache["data"]:
        return _usage_cache["data"]

    return {
        "success": False,
        "plan": "starter",
        "plan_label": "Starter Plan",
        "rows_read": {"raw": 0, "formatted": "0", "limit_raw": 500_000_000, "limit_formatted": "500M", "percent": 0.0},
        "rows_written": {"raw": 0, "formatted": "0", "limit_raw": 10_000_000, "limit_formatted": "10M", "percent": 0.0},
        "syncs": {"raw": 0, "formatted": "0 B", "limit_raw": 3_000_000_000, "limit_formatted": "3 GB", "percent": 0.0},
        "storage": {"raw": 0, "formatted": "0 B", "limit_raw": 5_000_000_000, "limit_formatted": "5 GB", "percent": 0.0}
    }
