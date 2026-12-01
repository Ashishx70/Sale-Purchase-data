import os
import re
import json
import sqlite3
import base64
import requests
import traceback
from threading import Thread
try:
    from google.oauth2.service_account import Credentials
    from googleapiclient.discovery import build
    GOOGLE_LIBS_AVAILABLE = True
except (ImportError, ModuleNotFoundError):
    Credentials = None
    build = None
    GOOGLE_LIBS_AVAILABLE = False

WORKSPACE = os.path.dirname(os.path.abspath(__file__))
SERVICE_ACCOUNT_KEY_PATH = os.path.join(WORKSPACE, 'flipkart-gmail-otp-reader-d7c1a22b35c6.json')

SCOPES = [
    'https://www.googleapis.com/auth/spreadsheets',
    'https://www.googleapis.com/auth/drive'
]

_cached_service = None
_cached_key_info = None

# Supabase cloud credentials for cache sync
_ENC_KEY = "c2Jfc2VjcmV0X05LRUt1SEtrRnRBQnlHZWJRTmFvUUFfVE5waklMNGg="
SUPABASE_URL = os.environ.get("SUPABASE_URL", "https://zjxaottgkumhydhsylor.supabase.co")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", base64.b64decode(_ENC_KEY).decode('utf-8'))

def get_service_account_path():
    """Return path to service account JSON key if present on disk."""
    if os.path.exists(SERVICE_ACCOUNT_KEY_PATH):
        return SERVICE_ACCOUNT_KEY_PATH
    render_secrets = [
        '/etc/secrets/flipkart-gmail-otp-reader-d7c1a22b35c6.json',
        '/etc/secrets/google_service_account.json',
        '/etc/secrets/credentials.json'
    ]
    for sp in render_secrets:
        if os.path.exists(sp):
            return sp
    import glob
    matches = glob.glob(os.path.join(WORKSPACE, '*gmail-otp-reader*.json')) + glob.glob(os.path.join(WORKSPACE, '*service_account*.json'))
    return matches[0] if matches else None

def get_service_account_info_cached():
    """Get service account info dict securely from Render Environment Variables or local disk file."""
    global _cached_key_info
    if _cached_key_info is not None:
        return _cached_key_info

    # 1. Render Encrypted Environment Variable (Best Security Standard)
    env_json = os.environ.get('GOOGLE_SERVICE_ACCOUNT_JSON')
    if env_json and env_json.strip():
        raw = env_json.strip()
        # Handle accidental wrapping in single or double quotes
        if (raw.startswith("'") and raw.endswith("'")) or (raw.startswith('"') and raw.endswith('"')):
            raw = raw[1:-1].strip()
        try:
            _cached_key_info = json.loads(raw)
            return _cached_key_info
        except Exception:
            try:
                dec = base64.b64decode(raw).decode('utf-8')
                _cached_key_info = json.loads(dec)
                return _cached_key_info
            except Exception as e:
                print(f"[DIRECT SYNC] Error parsing GOOGLE_SERVICE_ACCOUNT_JSON from env: {e}", flush=True)

    # 2. Local disk file (for local machine development)
    p = get_service_account_path()
    if p and os.path.exists(p):
        try:
            with open(p, 'r', encoding='utf-8') as f:
                _cached_key_info = json.load(f)
                return _cached_key_info
        except Exception as e:
            print(f"[DIRECT SYNC] Error loading credentials from {p}: {e}", flush=True)

    return None

def is_direct_sync_available():
    """Check if direct Google Sheets API sync is available."""
    if not GOOGLE_LIBS_AVAILABLE:
        return False
    info = get_service_account_info_cached()
    return bool(info and info.get('client_email'))

def get_sheets_service():
    """Create and cache googleapiclient sheets service."""
    global _cached_service
    if _cached_service is not None:
        return _cached_service
    if not GOOGLE_LIBS_AVAILABLE:
        raise ImportError("Google API client libraries are not installed. Please install google-api-python-client and google-auth.")
    info = get_service_account_info_cached()
    if not info:
        raise ValueError("Service account JSON key not found in environment or workspace.")
    creds = Credentials.from_service_account_info(info, scopes=SCOPES)
    _cached_service = build('sheets', 'v4', credentials=creds, cache_discovery=False)
    return _cached_service

def extract_spreadsheet_id(url):
    """Extract spreadsheet ID from any Google Sheet URL."""
    if not url:
        return None
    m = re.search(r'/spreadsheets/d/([a-zA-Z0-9-_]+)', url)
    return m.group(1) if m else None

def get_spreadsheet_id_for_target(sheet_name, web_app_url=None):
    """Resolve spreadsheet ID for target sheet or financial year."""
    fy_settings_path = os.path.join(WORKSPACE, 'fy_settings.json')
    sheet_urls = {}
    urls = {}
    if os.path.exists(fy_settings_path):
        try:
            with open(fy_settings_path, 'r', encoding='utf-8') as f:
                d = json.load(f)
                sheet_urls = d.get('sheet_urls', {})
                urls = d.get('urls', {})
        except Exception:
            pass

    # 1. Exact match in sheet_urls
    if sheet_name in sheet_urls and sheet_urls[sheet_name]:
        sid = extract_spreadsheet_id(sheet_urls[sheet_name])
        if sid:
            return sid

    # 2. Check passed web_app_url
    if web_app_url:
        sid = extract_spreadsheet_id(web_app_url)
        if sid:
            return sid

    # 3. Check keys in sheet_urls sorted by length descending
    for k in sorted(sheet_urls.keys(), key=lambda x: len(x), reverse=True):
        if k in str(sheet_name) and sheet_urls.get(k):
            sid = extract_spreadsheet_id(sheet_urls[k])
            if sid:
                return sid

    hardcoded = {
        '2025-26': '1xXR4gfDPN-0A1B8gaY7kcW52gr4uRjfJ-TmafuJr6To',
        '2026-27': '1AvlkDSR_zA3Vov2PGNLnZC6NDqM_-3On52ncpLf6d6w'
    }
    return hardcoded.get(str(sheet_name), hardcoded['2026-27'])

def read_sheet_sales_and_purchases_direct(spreadsheet_id, target_name):
    """
    Read all Sales and Purchases directly from Google Sheets API v4 using Service Account.
    Works for private sheets shared with service account, 100% immune to GViz 401 errors.
    """
    service = get_sheets_service()
    meta = service.spreadsheets().get(spreadsheetId=spreadsheet_id).execute()
    sheet_title = meta['sheets'][0]['properties']['title']

    res = service.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id,
        range=f"'{sheet_title}'!A1:BJ"
    ).execute()

    rows = res.get('values', [])
    if not rows:
        return [], []

    # Detect header row
    start_row = 1
    for idx, r in enumerate(rows[:5]):
        if len(r) > 26 and 'UNIQUE ID' in str(r[26]).upper():
            start_row = idx + 1
            break

    sale_rows = []
    seen_sale = set()
    purch_rows = []
    seen_purch = set()

    for r in rows[start_row:]:
        # 1. Sales: E (idx 4), AA (idx 26), AB (idx 27), AC (idx 28), AL (idx 37)
        if len(r) > 26:
            k = str(r[26]).strip().upper()
            if k and k not in seen_sale and 'UNIQUE' not in k:
                seen_sale.add(k)
                seller = str(r[4]).strip()[:150] if len(r) > 4 else ''
                qty_raw = str(r[27]).replace(',', '').strip() if len(r) > 27 else '0'
                rate_raw = str(r[28]).replace(',', '').strip() if len(r) > 28 else '0'
                state = str(r[37]).strip()[:50] if len(r) > 37 else ''
                try: qty = float(qty_raw) if qty_raw else 0.0
                except ValueError: qty = 0.0
                try: rate = float(rate_raw) if rate_raw else 0.0
                except ValueError: rate = 0.0
                sale_rows.append({
                    "key": k,
                    "seller_name": seller,
                    "qty": qty,
                    "rate": rate,
                    "state": state,
                    "sheet_name": target_name
                })

        # 2. Purchases: AP (idx 41), BH (idx 59), BI (idx 60), BJ (idx 61)
        if len(r) > 59:
            pk = str(r[59]).strip().upper()
            if pk and pk not in seen_purch and 'UNIQUE' not in pk:
                seen_purch.add(pk)
                pseller = str(r[41]).strip()[:150] if len(r) > 41 else ''
                pqty_raw = str(r[60]).replace(',', '').strip() if len(r) > 60 else '0'
                prate_raw = str(r[61]).replace(',', '').strip() if len(r) > 61 else '0'
                try: pqty = float(pqty_raw) if pqty_raw else 0.0
                except ValueError: pqty = 0.0
                try: prate = float(prate_raw) if prate_raw else 0.0
                except ValueError: prate = 0.0
                purch_rows.append({
                    "key": pk,
                    "seller_name": pseller,
                    "qty": pqty,
                    "rate": prate,
                    "sheet_name": target_name
                })

    return sale_rows, purch_rows


def _safe_num_cell(raw_val):
    if raw_val is None or raw_val == '':
        return 0.0
    try:
        return float(str(raw_val).replace(',', '').strip())
    except ValueError:
        return 0.0


def iter_sheet_sales_and_purchases_direct_chunked(spreadsheet_id, target_name, row_batch_size=15000):
    """
    Stream Sales and Purchases in row slices (default 15,000 rows) fetching ONLY the 9
    required columns (E, AA:AC, AL, AP, BH:BJ) instead of all 62 columns (A1:BJ).
    Yields: (sale_slice, purch_slice, end_row, total_grid_rows)
    """
    service = get_sheets_service()
    meta = service.spreadsheets().get(
        spreadsheetId=spreadsheet_id,
        fields="sheets.properties(title,gridProperties.rowCount)"
    ).execute()

    sheets = meta.get('sheets', [])
    if not sheets:
        return

    chosen_sheet = sheets[0]
    for s in sheets:
        t = s['properties']['title']
        if t == target_name or target_name in t:
            chosen_sheet = s
            break

    sheet_title = chosen_sheet['properties']['title']
    total_grid_rows = int(chosen_sheet['properties'].get('gridProperties', {}).get('rowCount', 0) or 0)
    if total_grid_rows < 2:
        return

    # Detect header row from top 5 rows of AA only
    hdr_res = service.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id,
        range=f"'{sheet_title}'!AA1:AA5"
    ).execute()
    hdr_vals = hdr_res.get('values', [])
    start_data_row = 2
    for idx, r in enumerate(hdr_vals):
        if r and 'UNIQUE ID' in str(r[0]).upper():
            start_data_row = idx + 2
            break

    if start_data_row > total_grid_rows:
        return

    for start in range(start_data_row, total_grid_rows + 1, row_batch_size):
        end = min(total_grid_rows, start + row_batch_size - 1)
        res = service.spreadsheets().values().batchGet(
            spreadsheetId=spreadsheet_id,
            ranges=[
                f"'{sheet_title}'!E{start}:E{end}",
                f"'{sheet_title}'!AA{start}:AC{end}",
                f"'{sheet_title}'!AL{start}:AL{end}",
                f"'{sheet_title}'!AP{start}:AP{end}",
                f"'{sheet_title}'!BH{start}:BJ{end}"
            ]
        ).execute()

        val_ranges = res.get('valueRanges', [])
        if all(not vr.get('values') for vr in val_ranges):
            break

        col_e = val_ranges[0].get('values', []) if len(val_ranges) > 0 else []
        col_aa_ac = val_ranges[1].get('values', []) if len(val_ranges) > 1 else []
        col_al = val_ranges[2].get('values', []) if len(val_ranges) > 2 else []
        col_ap = val_ranges[3].get('values', []) if len(val_ranges) > 3 else []
        col_bh_bj = val_ranges[4].get('values', []) if len(val_ranges) > 4 else []

        sale_slice = []
        seen_sale = set()
        for i, row_aa in enumerate(col_aa_ac):
            k = str(row_aa[0]).strip().upper() if row_aa and len(row_aa) > 0 else ''
            if not k or k in seen_sale or 'UNIQUE' in k:
                continue
            seen_sale.add(k)
            seller = str(col_e[i][0]).strip()[:150] if i < len(col_e) and col_e[i] else ''
            qty = _safe_num_cell(row_aa[1] if len(row_aa) > 1 else 0)
            rate = _safe_num_cell(row_aa[2] if len(row_aa) > 2 else 0)
            state = str(col_al[i][0]).strip()[:50] if i < len(col_al) and col_al[i] else ''
            sale_slice.append({
                "key": k,
                "seller_name": seller,
                "qty": qty,
                "rate": rate,
                "state": state,
                "sheet_name": target_name
            })

        purch_slice = []
        seen_purch = set()
        for i, row_bh in enumerate(col_bh_bj):
            pk = str(row_bh[0]).strip().upper() if row_bh and len(row_bh) > 0 else ''
            if not pk or pk in seen_purch or 'UNIQUE' in pk:
                continue
            seen_purch.add(pk)
            pseller = str(col_ap[i][0]).strip()[:150] if i < len(col_ap) and col_ap[i] else ''
            pqty = _safe_num_cell(row_bh[1] if len(row_bh) > 1 else 0)
            prate = _safe_num_cell(row_bh[2] if len(row_bh) > 2 else 0)
            purch_slice.append({
                "key": pk,
                "seller_name": pseller,
                "qty": pqty,
                "rate": prate,
                "sheet_name": target_name
            })

        del res, val_ranges, col_e, col_aa_ac, col_al, col_ap, col_bh_bj, seen_sale, seen_purch
        if sale_slice or purch_slice:
            yield sale_slice, purch_slice, end, total_grid_rows


def get_existing_unique_ids_fast(spreadsheet_id, tab_name):
    """Fetch existing Sale & Purchase unique IDs directly via Google Sheets API (Fast: < 1.5s)."""
    service = get_sheets_service()
    
    res = service.spreadsheets().values().batchGet(
        spreadsheetId=spreadsheet_id,
        ranges=[
            f"'{tab_name}'!AA:AA",
            f"'{tab_name}'!BH:BH",
            f"'{tab_name}'!A:A",
            f"'{tab_name}'!AN:AN"
        ]
    ).execute()
    
    val_ranges = res.get('valueRanges', [])
    sale_ids = set()
    purchase_ids = set()
    sale_count = 0
    purchase_count = 0
    
    if len(val_ranges) >= 1:
        vals = val_ranges[0].get('values', [])
        for r in vals[2:]:
            if r and str(r[0]).strip():
                sale_ids.add(str(r[0]).strip())
                
    if len(val_ranges) >= 2:
        vals = val_ranges[1].get('values', [])
        for r in vals[2:]:
            if r and str(r[0]).strip():
                purchase_ids.add(str(r[0]).strip())
                
    if len(val_ranges) >= 3:
        vals = val_ranges[2].get('values', [])
        for r in vals[2:]:
            if r and str(r[0]).strip():
                sale_count += 1
                
    if len(val_ranges) >= 4:
        vals = val_ranges[3].get('values', [])
        for r in vals[2:]:
            if r and str(r[0]).strip():
                purchase_count += 1

    del res, val_ranges
                
    return {
        'sale_ids': sale_ids,
        'purchase_ids': purchase_ids,
        'sale_count': max(sale_count, len(sale_ids)),
        'purchase_count': max(purchase_count, len(purchase_ids))
    }

def ensure_sheet_headers_and_capacity(spreadsheet_id, tab_name, mode, expected_sale_rows=0, expected_purchase_rows=0):
    """Ensure Row 1 & 2 headers, check grid capacity, and clear data if overwrite mode."""
    service = get_sheets_service()
    meta = service.spreadsheets().get(spreadsheetId=spreadsheet_id).execute()
    
    target_sheet = None
    for s in meta.get('sheets', []):
        if s['properties']['title'] == tab_name:
            target_sheet = s
            break
            
    if not target_sheet:
        target_sheet = meta['sheets'][0]
        tab_name = target_sheet['properties']['title']
        
    sheet_id = target_sheet['properties']['sheetId']
    grid_props = target_sheet['properties'].get('gridProperties', {})
    current_rows = grid_props.get('rowCount', 1000)
    current_cols = grid_props.get('columnCount', 70)
    
    sale_start_row = 3
    purchase_start_row = 3
    
    if mode == 'overwrite':
        service.spreadsheets().values().clear(
            spreadsheetId=spreadsheet_id,
            range=f"'{tab_name}'!A3:BR"
        ).execute()
        sale_start_row = 3
        purchase_start_row = 3
    else:
        res = service.spreadsheets().values().batchGet(
            spreadsheetId=spreadsheet_id,
            ranges=[f"'{tab_name}'!A:A", f"'{tab_name}'!AN:AN"]
        ).execute()
        
        v_ranges = res.get('valueRanges', [])
        last_s = 2
        if len(v_ranges) >= 1:
            vals = v_ranges[0].get('values', [])
            for i in range(len(vals) - 1, -1, -1):
                if vals[i] and str(vals[i][0]).strip():
                    last_s = i + 1
                    break
        sale_start_row = max(3, last_s + 1)
        
        last_p = 2
        if len(v_ranges) >= 2:
            vals = v_ranges[1].get('values', [])
            for i in range(len(vals) - 1, -1, -1):
                if vals[i] and str(vals[i][0]).strip():
                    last_p = i + 1
                    break
        purchase_start_row = max(3, last_p + 1)

    max_needed_rows = max(sale_start_row + expected_sale_rows + 10, purchase_start_row + expected_purchase_rows + 10)
    dim_requests = []
    
    if current_cols < 70:
        dim_requests.append({
            "appendDimension": {
                "sheetId": sheet_id,
                "dimension": "COLUMNS",
                "length": 70 - current_cols
            }
        })
        
    if max_needed_rows > current_rows:
        dim_requests.append({
            "appendDimension": {
                "sheetId": sheet_id,
                "dimension": "ROWS",
                "length": max_needed_rows - current_rows
            }
        })
        
    if dim_requests:
        service.spreadsheets().batchUpdate(
            spreadsheetId=spreadsheet_id,
            body={"requests": dim_requests}
        ).execute()
        
    return {
        'tab_name': tab_name,
        'sale_start_row': sale_start_row,
        'purchase_start_row': purchase_start_row
    }

def sync_batch_direct_api(spreadsheet_id, tab_name, sale_rows_2d, purchase_rows_2d, sale_start_row, purchase_start_row):
    """Write a large batch of Sale & Purchase rows directly in 1 API call (Fast: ~2s for 5,000 rows)."""
    service = get_sheets_service()
    
    data_updates = []
    if sale_rows_2d and len(sale_rows_2d) > 0:
        end_s = sale_start_row + len(sale_rows_2d) - 1
        data_updates.append({
            'range': f"'{tab_name}'!A{sale_start_row}:AL{end_s}",
            'values': sale_rows_2d
        })
        
    if purchase_rows_2d and len(purchase_rows_2d) > 0:
        end_p = purchase_start_row + len(purchase_rows_2d) - 1
        data_updates.append({
            'range': f"'{tab_name}'!AN{purchase_start_row}:BR{end_p}",
            'values': purchase_rows_2d
        })
        
    if data_updates:
        service.spreadsheets().values().batchUpdate(
            spreadsheetId=spreadsheet_id,
            body={
                'valueInputOption': 'USER_ENTERED',
                'data': data_updates
            }
        ).execute()
        
    next_sale_start = sale_start_row + (len(sale_rows_2d) if sale_rows_2d else 0)
    next_purchase_start = purchase_start_row + (len(purchase_rows_2d) if purchase_rows_2d else 0)
    
    return {
        'success': True,
        'nextSaleStartRow': next_sale_start,
        'nextPurchaseStartRow': next_purchase_start
    }


_sheet_tabs_cache = {}


def _get_spreadsheet_tabs_cached(spreadsheet_id, force=False):
    """Fetch sheet tab titles and sheetIds (gid) with a short 60s cache."""
    import time
    now = time.time()
    if not force and spreadsheet_id in _sheet_tabs_cache:
        ts, tabs = _sheet_tabs_cache[spreadsheet_id]
        if now - ts < 60:
            return tabs
    service = get_sheets_service()
    meta = service.spreadsheets().get(
        spreadsheetId=spreadsheet_id,
        fields="sheets.properties(sheetId,title,gridProperties.rowCount)"
    ).execute()
    tabs = []
    for s in meta.get('sheets', []):
        props = s.get('properties', {})
        tabs.append({
            'gid': str(props.get('sheetId', '0')),
            'name': props.get('title', ''),
            'grid_rows': int(props.get('gridProperties', {}).get('rowCount', 0) or 0)
        })
    _sheet_tabs_cache[spreadsheet_id] = (now, tabs)
    return tabs


def get_sheet_tabs_metadata_direct(spreadsheet_id, gid=None, force=False):
    """Get sheet tab names and accurate data row count via Column A only (low RAM)."""
    tabs = _get_spreadsheet_tabs_cached(spreadsheet_id, force=force)
    if not tabs:
        return [], 0
    service = get_sheets_service()
    target_tab = tabs[0]
    if gid is not None:
        for t in tabs:
            if t['gid'] == str(gid):
                target_tab = t
                break
    res = service.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id,
        range=f"'{target_tab['name']}'!A:A"
    ).execute()
    col_a = res.get('values', [])
    non_empty = sum(1 for r in col_a if r and str(r[0]).strip())
    data_rows = max(0, non_empty - 1)
    sheets_out = [
        {'name': t['name'], 'gid': t['gid'], 'rows': data_rows if t['gid'] == target_tab['gid'] else max(0, t['grid_rows'] - 2)}
        for t in tabs
    ]
    return sheets_out, data_rows


def read_sheet_page_direct(spreadsheet_id, gid=None, from_row=1, to_row=51):
    """Read ONLY header rows (1..3) and requested page rows (from_row..to_row) via Sheets API v4."""
    tabs = _get_spreadsheet_tabs_cached(spreadsheet_id)
    if not tabs:
        return [], []
    target_tab = tabs[0]['name']
    if gid is not None:
        for t in tabs:
            if t['gid'] == str(gid):
                target_tab = t['name']
                break
    service = get_sheets_service()
    if from_row <= 1:
        ranges = [f"'{target_tab}'!A1:BR{max(3, to_row)}"]
    else:
        ranges = [f"'{target_tab}'!A1:BR3", f"'{target_tab}'!A{from_row}:BR{to_row}"]
    res = service.spreadsheets().values().batchGet(
        spreadsheetId=spreadsheet_id,
        ranges=ranges
    ).execute()
    val_ranges = res.get('valueRanges', [])
    top_rows = val_ranges[0].get('values', []) if len(val_ranges) >= 1 else []
    page_rows = val_ranges[1].get('values', []) if len(val_ranges) >= 2 else []
    return top_rows, page_rows
