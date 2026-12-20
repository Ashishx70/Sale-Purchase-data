import sys
# Configure UTF-8 encoding for stdout and stderr on Windows and all platforms
if hasattr(sys.stdout, 'reconfigure'):
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='backslashreplace')
    except Exception:
        pass
if hasattr(sys.stderr, 'reconfigure'):
    try:
        sys.stderr.reconfigure(encoding='utf-8', errors='backslashreplace')
    except Exception:
        pass

import os
import sqlite3
import io
import gzip
import time
import math
import json
import traceback
import csv
from urllib.parse import quote, unquote
import pickle
import tempfile
import requests
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from flask import Flask, render_template, request, jsonify, send_file
import xlrd
import openpyxl
import zipfile
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter

app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 250 * 1024 * 1024  # 250MB max upload

_COMPRESSIBLE_MIMETYPES = frozenset({
    'text/html',
    'text/css',
    'text/plain',
    'text/csv',
    'application/json',
    'application/javascript',
    'text/javascript',
})


@app.after_request
def add_header(response):
    if request.path.startswith('/static/'):
        response.headers['Cache-Control'] = 'public, max-age=86400'
    else:
        response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
        response.headers['Pragma'] = 'no-cache'
        response.headers['Expires'] = '0'

    # Gzip-compress eligible text/JSON responses when client supports gzip
    if (
        200 <= response.status_code < 300
        and not response.direct_passthrough
        and 'Content-Encoding' not in response.headers
        and response.mimetype in _COMPRESSIBLE_MIMETYPES
        and 'gzip' in request.headers.get('Accept-Encoding', '').lower()
    ):
        data = response.get_data()
        if data and len(data) >= 512:
            compressed = gzip.compress(data, compresslevel=6)
            if len(compressed) < len(data):
                response.set_data(compressed)
                response.headers['Content-Encoding'] = 'gzip'
                response.headers['Content-Length'] = str(len(compressed))
                response.headers.add('Vary', 'Accept-Encoding')

    return response


# ─── Persistent Data Storage ────────────────────────────────────────────────
# Store data in the workspace folder so it persists between restarts
WORKSPACE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get('DATA_DIR')
if not DATA_DIR:
    if os.path.exists('/data') and os.access('/data', os.W_OK):
        DATA_DIR = '/data'
        print("[STORAGE] Using persistent storage at /data", flush=True)
    else:
        # Use WORKSPACE (disk-backed container directory) instead of RAM-backed /tmp on Render
        DATA_DIR = WORKSPACE



UPLOAD_FOLDER = os.path.join(DATA_DIR, 'uploads')
os.makedirs(UPLOAD_FOLDER, exist_ok=True)
app.config['UPLOAD_FOLDER'] = UPLOAD_FOLDER
DATA_STORE_PATH = os.path.join(DATA_DIR, 'processed_data_store.pkl')


@app.errorhandler(413)
def request_too_large(error):
    return jsonify({'error': 'Uploaded files are too large. Please reduce file size or upload smaller files.'}), 413


@app.errorhandler(500)
def internal_server_error(error):
    traceback.print_exc()
    return jsonify({'error': 'Server error while processing. Please try again; if it repeats, check Render logs.'}), 500



def get_financial_year():
    """Get current financial year string like '2026-27'."""
    now = datetime.now()
    if now.month >= 4:  # April onwards = new FY
        return f'{now.year}-{str(now.year + 1)[2:]}'
    else:
        return f'{now.year - 1}-{str(now.year)[2:]}'


LOCAL_DB_PATH = os.path.join(DATA_DIR, 'local_store.db')

def get_db_connection(db_path=LOCAL_DB_PATH):
    conn = sqlite3.connect(db_path, timeout=30.0)
    conn.execute("PRAGMA journal_mode=WAL")
    return conn

def init_local_db():
    conn = get_db_connection()
    # Create sales table
    conn.execute("""
        CREATE TABLE IF NOT EXISTS sale (
            no INTEGER,
            invoice_no TEXT,
            type TEXT,
            invoice_date TEXT,
            warehouse_name TEXT,
            warehouse_code TEXT,
            gst_no TEXT,
            order_id TEXT,
            item_asin TEXT,
            item_sku TEXT,
            item_name TEXT,
            hsn_number TEXT,
            quantity REAL,
            item_cost REAL,
            gross REAL,
            igst REAL,
            cgst REAL,
            sgst REAL,
            igst_amt REAL,
            cgst_amt REAL,
            sgst_amt REAL,
            invoice REAL,
            reason TEXT,
            zoho_status TEXT,
            invoice_id TEXT,
            state_code TEXT,
            sale_unique_id TEXT PRIMARY KEY,
            calc_qty REAL,
            calc_cost REAL,
            calc_gross REAL,
            calc_igst REAL,
            calc_cgst REAL,
            calc_sgst REAL,
            calc_igst_amt REAL,
            calc_cgst_amt REAL,
            calc_sgst_amt REAL,
            calc_invoice REAL,
            state_code_short TEXT,
            sheet_name TEXT
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sale_uid ON sale(sale_unique_id)")
    
    # Create purchase table
    conn.execute("""
        CREATE TABLE IF NOT EXISTS purchase (
            no INTEGER,
            invoice_no TEXT,
            warehouse_name TEXT,
            warehouse_code TEXT,
            gst_no TEXT,
            order_id TEXT,
            item_asin TEXT,
            item_sku TEXT,
            item_name TEXT,
            hsn_number TEXT,
            quantity REAL,
            item_cost REAL,
            gross REAL,
            igst REAL,
            cgst REAL,
            sgst REAL,
            igst_amt REAL,
            cgst_amt REAL,
            sgst_amt REAL,
            invoice REAL,
            purchase_unique_id TEXT PRIMARY KEY,
            calc_qty REAL,
            calc_cost REAL,
            calc_gross REAL,
            calc_igst REAL,
            calc_cgst REAL,
            calc_sgst REAL,
            calc_igst_amt REAL,
            calc_cgst_amt REAL,
            calc_sgst_amt REAL,
            calc_total_amt REAL,
            sheet_name TEXT
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_purchase_uid ON purchase(purchase_unique_id)")
    conn.commit()
    conn.close()

def migrate_pickle_to_sqlite():
    if os.path.exists(DATA_STORE_PATH):
        print("[MIGRATION] Found processed_data_store.pkl. Migrating to SQLite...", flush=True)
        try:
            with open(DATA_STORE_PATH, 'rb') as f:
                stored = pickle.load(f)
            stored = normalize_stored_data(stored)
            
            conn = get_db_connection()
            
            # Insert sales
            sales = stored.get('sale', [])
            if sales:
                keys = [
                    'no', 'invoice_no', 'type', 'invoice_date', 'warehouse_name',
                    'warehouse_code', 'gst_no', 'order_id', 'item_asin', 'item_sku',
                    'item_name', 'hsn_number', 'quantity', 'item_cost', 'gross',
                    'igst', 'cgst', 'sgst', 'igst_amt', 'cgst_amt', 'sgst_amt',
                    'invoice', 'reason', 'zoho_status', 'invoice_id', 'state_code',
                    'sale_unique_id', 'calc_qty', 'calc_cost', 'calc_gross',
                    'calc_igst', 'calc_cgst', 'calc_sgst', 'calc_igst_amt',
                    'calc_cgst_amt', 'calc_sgst_amt', 'calc_invoice', 'state_code_short', 'sheet_name'
                ]
                placeholders = ','.join(['?' for _ in keys])
                insert_query = f"INSERT OR IGNORE INTO sale ({','.join(keys)}) VALUES ({placeholders})"
                
                batch = []
                for row in sales:
                    if 'sheet_name' not in row:
                        row['sheet_name'] = get_financial_year()
                    batch.append(tuple(row.get(k, '') for k in keys))
                conn.executemany(insert_query, batch)
                
            # Insert purchases
            purchases = stored.get('purchase', [])
            if purchases:
                keys = [
                    'no', 'invoice_no', 'warehouse_name', 'warehouse_code', 'gst_no',
                    'order_id', 'item_asin', 'item_sku', 'item_name', 'hsn_number',
                    'quantity', 'item_cost', 'gross', 'igst', 'cgst', 'sgst',
                    'igst_amt', 'cgst_amt', 'sgst_amt', 'invoice',
                    'purchase_unique_id', 'calc_qty', 'calc_cost', 'calc_gross',
                    'calc_igst', 'calc_cgst', 'calc_sgst', 'calc_igst_amt',
                    'calc_cgst_amt', 'calc_sgst_amt', 'calc_total_amt', 'sheet_name'
                ]
                placeholders = ','.join(['?' for _ in keys])
                insert_query = f"INSERT OR IGNORE INTO purchase ({','.join(keys)}) VALUES ({placeholders})"
                
                batch = []
                for row in purchases:
                    if 'sheet_name' not in row:
                        row['sheet_name'] = get_financial_year()
                    batch.append(tuple(row.get(k, '') for k in keys))
                conn.executemany(insert_query, batch)
                
            conn.commit()
            conn.close()
            
            # Rename the pickle file so we don't migrate it again
            backup_path = DATA_STORE_PATH + '.bak'
            if os.path.exists(backup_path):
                os.remove(backup_path)
            os.rename(DATA_STORE_PATH, backup_path)
            print("[MIGRATION] Migration successful! Backup created at processed_data_store.pkl.bak", flush=True)
        except Exception as e:
            print(f"[MIGRATION ERROR] Failed to migrate pickle to SQLite: {str(e)}", flush=True)
            traceback.print_exc()

# Initialize local database tables and migrate old data if needed
init_local_db()
migrate_pickle_to_sqlite()


def save_new_data_sqlite(new_sale_data, new_purchase_data):
    """Save new data directly into SQLite, skipping duplicates, and return counts of new/duplicate rows."""
    conn = get_db_connection()
    
    sale_keys = [
        'no', 'invoice_no', 'type', 'invoice_date', 'warehouse_name',
        'warehouse_code', 'gst_no', 'order_id', 'item_asin', 'item_sku',
        'item_name', 'hsn_number', 'quantity', 'item_cost', 'gross',
        'igst', 'cgst', 'sgst', 'igst_amt', 'cgst_amt', 'sgst_amt',
        'invoice', 'reason', 'zoho_status', 'invoice_id', 'state_code',
        'sale_unique_id', 'calc_qty', 'calc_cost', 'calc_gross',
        'calc_igst', 'calc_cgst', 'calc_sgst', 'calc_igst_amt',
        'calc_cgst_amt', 'calc_sgst_amt', 'calc_invoice', 'state_code_short', 'sheet_name'
    ]
    
    purchase_keys = [
        'no', 'invoice_no', 'warehouse_name', 'warehouse_code', 'gst_no',
        'order_id', 'item_asin', 'item_sku', 'item_name', 'hsn_number',
        'quantity', 'item_cost', 'gross', 'igst', 'cgst', 'sgst',
        'igst_amt', 'cgst_amt', 'sgst_amt', 'invoice',
        'purchase_unique_id', 'calc_qty', 'calc_cost', 'calc_gross',
        'calc_igst', 'calc_cgst', 'calc_sgst', 'calc_igst_amt',
        'calc_cgst_amt', 'calc_sgst_amt', 'calc_total_amt', 'sheet_name'
    ]
    
    # 1. Deduplicate new sales
    sale_new = 0
    sale_dups = 0
    
    cursor = conn.cursor()
    cursor.execute("SELECT sale_unique_id FROM sale")
    existing_sale_ids = {r[0] for r in cursor.fetchall()}
    
    cursor.execute("SELECT COALESCE(MAX(no), 0) FROM sale")
    current_sale_no = cursor.fetchone()[0]
    
    sale_insert_batch = []
    for row in new_sale_data:
        uid = row.get('sale_unique_id')
        if uid in existing_sale_ids:
            sale_dups += 1
        else:
            current_sale_no += 1
            row['no'] = current_sale_no
            row['sheet_name'] = get_financial_year()
            sale_insert_batch.append(tuple(row.get(k, '') for k in sale_keys))
            existing_sale_ids.add(uid)
            sale_new += 1
            
    if sale_insert_batch:
        placeholders = ','.join(['?' for _ in sale_keys])
        conn.executemany(f"INSERT INTO sale ({','.join(sale_keys)}) VALUES ({placeholders})", sale_insert_batch)
        
    # 2. Deduplicate new purchases
    purchase_new = 0
    purchase_dups = 0
    
    cursor.execute("SELECT purchase_unique_id FROM purchase")
    existing_purchase_ids = {r[0] for r in cursor.fetchall()}
    
    cursor.execute("SELECT COALESCE(MAX(no), 0) FROM purchase")
    current_purchase_no = cursor.fetchone()[0]
    
    purchase_insert_batch = []
    for row in new_purchase_data:
        uid = row.get('purchase_unique_id')
        if uid in existing_purchase_ids:
            purchase_dups += 1
        else:
            current_purchase_no += 1
            row['no'] = current_purchase_no
            row['sheet_name'] = get_financial_year()
            purchase_insert_batch.append(tuple(row.get(k, '') for k in purchase_keys))
            existing_purchase_ids.add(uid)
            purchase_new += 1
            
    if purchase_insert_batch:
        placeholders = ','.join(['?' for _ in purchase_keys])
        conn.executemany(f"INSERT INTO purchase ({','.join(purchase_keys)}) VALUES ({placeholders})", purchase_insert_batch)
        
    conn.commit()
    conn.close()
    
    return sale_new, sale_dups, purchase_new, purchase_dups

def get_rows_as_dicts(table_name, limit=100, offset=0):
    conn = get_db_connection()
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute(f"SELECT * FROM {table_name} ORDER BY no ASC LIMIT ? OFFSET ?", (limit, offset))
    rows = [dict(r) for r in cursor.fetchall()]
    conn.close()
    return rows

def clean_json_value(value):
    """Return a value that can be safely serialized as strict JSON."""
    if isinstance(value, float):
        return value if math.isfinite(value) else 0
    if isinstance(value, dict):
        return {k: clean_json_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [clean_json_value(v) for v in value]
    return value


def clean_rows(rows):
    return [clean_json_value(dict(row)) for row in rows]


def normalize_stored_data(data):
    """Normalize old/new pickle data into the current strict JSON-safe shape."""
    if not isinstance(data, dict):
        return {'sale': [], 'purchase': [], 'sale_ids': set(), 'purchase_ids': set()}

    sale = clean_rows(data.get('sale', []))
    purchase = clean_rows(data.get('purchase', []))
    sale_ids = set(data.get('sale_ids') or [])
    purchase_ids = set(data.get('purchase_ids') or [])

    if not sale_ids:
        sale_ids = {row.get('sale_unique_id') for row in sale if row.get('sale_unique_id')}
    if not purchase_ids:
        purchase_ids = {row.get('purchase_unique_id') for row in purchase if row.get('purchase_unique_id')}

    return {
        'sale': sale,
        'purchase': purchase,
        'sale_ids': sale_ids,
        'purchase_ids': purchase_ids,
    }


def merge_with_dedup(existing_data, new_data, existing_ids, unique_id_key):
    """Merge new data into existing, skipping duplicates by UNIQUE ID.
    
    Returns: (merged_data, merged_ids, new_count, duplicate_count)
    """
    new_count = 0
    dup_count = 0
    merged = list(existing_data)
    merged_ids = set(existing_ids)
    
    for row in new_data:
        uid = row.get(unique_id_key, '')
        if uid and uid in merged_ids:
            dup_count += 1
        else:
            merged.append(row)
            if uid:
                merged_ids.add(uid)
            new_count += 1
    
    # Re-number all rows
    for i, row in enumerate(merged):
        row['no'] = i + 1
    
    return merged, merged_ids, new_count, dup_count

# ─── Helpers ──────────────────────────────────────────────────────────

def roundup2(value):
    """Round up to 2 decimal places (like Excel ROUNDUP)."""
    if value is None or value == '':
        return 0
    try:
        v = float(value)
        if not math.isfinite(v):
            return 0
        return math.ceil(v * 100) / 100
    except (ValueError, TypeError):
        return 0


def safe_float(value, default=0):
    """Safely convert to float."""
    if value is None or value == '':
        return default
    try:
        v = float(value)
        return v if math.isfinite(v) else default
    except (ValueError, TypeError):
        return default


def stream_xls_file(filepath):
    """Yield rows from .xls file one by one to save memory."""
    try:
        wb = xlrd.open_workbook(filepath, ignore_workbook_corruption=True)
        ws = wb.sheet_by_index(0)
    except Exception as e:
        raise Exception(f"Failed to open/parse .xls Excel file: {str(e)}")
    
    headers = []
    seen = {}
    for c in range(ws.ncols):
        h = str(ws.cell_value(1, c)).strip()
        if not h or h == '':
            h = f'Col_{c}'
        if h in seen:
            seen[h] += 1
            h = f"{h}_{seen[h]}"
        else:
            seen[h] = 1
        headers.append(h)
        
    for r in range(2, ws.nrows):
        row_data = {}
        for c in range(ws.ncols):
            cell_value = ws.cell_value(r, c)
            if ws.cell_type(r, c) == xlrd.XL_CELL_DATE:
                try:
                    date_tuple = xlrd.xldate_as_tuple(cell_value, wb.datemode)
                    cell_value = f'{date_tuple[2]:02d}/{date_tuple[1]:02d}/{date_tuple[0]}'
                except Exception:
                    pass
            row_data[headers[c]] = cell_value
        yield row_data


def stream_xlsx_file(filepath):
    """Yield rows from .xlsx file one by one to save memory."""
    f = None
    wb = None
    try:
        f = open(filepath, 'rb')
        wb = openpyxl.load_workbook(f, read_only=True, data_only=True)
        ws = wb.active if wb.active is not None else wb.worksheets[0]
    except Exception as e:
        if f:
            f.close()
        raise Exception(f"Failed to open/parse .xlsx Excel file: {str(e)}")
    
    try:
        headers = []
        seen = {}
        for r_idx, row in enumerate(ws.iter_rows(values_only=True), start=1):
            if r_idx == 2:
                for c_idx, cell_value in enumerate(row):
                    h = cell_value if cell_value is not None else f'Col_{c_idx + 1}'
                    h = str(h).strip()
                    if h in seen:
                        seen[h] += 1
                        h = f"{h}_{seen[h]}"
                    else:
                        seen[h] = 1
                    headers.append(h)
            elif r_idx >= 3:
                if not any(cell_value is not None and str(cell_value).strip() != '' for cell_value in row):
                    continue
                row_data = {}
                for c_idx, cell_value in enumerate(row):
                    if c_idx < len(headers):
                        row_data[headers[c_idx]] = cell_value
                    else:
                        row_data[f'Col_{c_idx + 1}'] = cell_value
                yield row_data
    finally:
        if wb:
            wb.close()
        if f:
            f.close()


def try_repair_excel_with_excel_app(filepath):
    """
    On Windows, if the file is corrupted (e.g. Ajio export),
    use Microsoft Excel COM interface to open, repair, and save it in background.
    """
    import os
    if os.name != 'nt':
        return None
        
    try:
        import win32com.client
        import pythoncom
        
        # Initialize COM thread if running in Flask request thread
        pythoncom.CoInitialize()
        
        excel = win32com.client.DispatchEx("Excel.Application")
        excel.Visible = False
        excel.DisplayAlerts = False
        
        abs_path = os.path.abspath(filepath)
        repaired_path = os.path.splitext(abs_path)[0] + "_repaired.xlsx"
        
        # Open workbook (Excel automatically repairs on open)
        wb = excel.Workbooks.Open(abs_path)
        
        # Save as standard XLSX workbook (FileFormat 51 = xlOpenXMLWorkbook)
        wb.SaveAs(repaired_path, FileFormat=51)
        wb.Close(SaveChanges=True)
        excel.Quit()
        
        pythoncom.CoUninitialize()
        
        if os.path.exists(repaired_path):
            return repaired_path
    except Exception as e:
        print(f"Failed to auto-repair Excel file using COM: {str(e)}")
        try:
            excel.Quit()
        except:
            pass
            
    return None


def stream_file(filepath):
    """Robustly stream Excel file by auto-detecting the underlying format."""
    filename = os.path.basename(filepath)
    try:
        if zipfile.is_zipfile(filepath):
            return stream_xlsx_file(filepath)
        else:
            return stream_xls_file(filepath)
    except Exception as e:
        try:
            if zipfile.is_zipfile(filepath):
                return stream_xls_file(filepath)
            else:
                return stream_xlsx_file(filepath)
        except Exception:
            # Fallback 2: Try to repair using Windows Excel COM
            repaired_path = try_repair_excel_with_excel_app(filepath)
            if repaired_path:
                try:
                    def stream_repaired_generator():
                        try:
                            for row in stream_xlsx_file(repaired_path):
                                yield row
                        finally:
                            try:
                                if os.path.exists(repaired_path):
                                    os.remove(repaired_path)
                            except:
                                pass
                    return stream_repaired_generator()
                except Exception as stream_err:
                    try:
                        if os.path.exists(repaired_path):
                            os.remove(repaired_path)
                    except:
                        pass
                    raise stream_err
            else:
                raise Exception(
                    f"The uploaded Excel file '{filename}' appears to be corrupted or malformed. "
                    "Please open the file in Microsoft Excel on your computer, save it (Ctrl+S), and then try uploading it again."
                )


def build_sale_summary_lookup_streaming(filepath):
    lookup = {}
    for row in stream_file(filepath):
        key = None
        for possible_key in ['New Invoice No.', 'New Invoice No', 'New invoice No.']:
            if possible_key in row:
                key = safe_str(row[possible_key])
                break
        if key:
            lookup[key] = {
                'invoice_type': safe_str(row.get('Invoice Type', '')),
                'invoice_id': safe_str(row.get('Invoice No', row.get('Invoice No.', ''))),
                'state_code': safe_str(row.get('State Code', '')),
                'channel': safe_str(row.get('Channel', '')),
            }
    return lookup


def build_purchase_summary_lookup_streaming(filepath):
    lookup = {}
    for row in stream_file(filepath):
        key = None
        for possible_key in ['Invoice No.', 'Invoice No', 'Invoice Number']:
            if possible_key in row:
                key = safe_str(row[possible_key])
                break
        if key:
            lookup[key] = {
                'invoice_type': safe_str(row.get('Invoice Type', '')),
                'order_no': safe_str(row.get('Order No', '')),
            }
    return lookup


def process_and_save_streaming(file_paths):
    """Process Excel files in a streaming fashion, write directly to SQLite, and return stats."""
    import gc
    conn = get_db_connection()
    cursor = conn.cursor()
    
    # ─── 1. Get initial database counts ───
    cursor.execute("SELECT COUNT(*) FROM sale")
    init_sale_count = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(*) FROM purchase")
    init_purchase_count = cursor.fetchone()[0]
    
    # ─── 2. Build lookups ───
    sale_lookup = build_sale_summary_lookup_streaming(file_paths['sale_summary'])
    purchase_lookup = build_purchase_summary_lookup_streaming(file_paths['purchase_summary'])
    
    # ─── 3. Stream & Process Sales details ───
    cursor.execute("SELECT COALESCE(MAX(no), 0) FROM sale")
    current_sale_no = cursor.fetchone()[0]
    
    sale_keys = [
        'no', 'invoice_no', 'type', 'invoice_date', 'warehouse_name',
        'warehouse_code', 'gst_no', 'order_id', 'item_asin', 'item_sku',
        'item_name', 'hsn_number', 'quantity', 'item_cost', 'gross',
        'igst', 'cgst', 'sgst', 'igst_amt', 'cgst_amt', 'sgst_amt',
        'invoice', 'reason', 'zoho_status', 'invoice_id', 'state_code',
        'sale_unique_id', 'calc_qty', 'calc_cost', 'calc_gross',
        'calc_igst', 'calc_cgst', 'calc_sgst', 'calc_igst_amt',
        'calc_cgst_amt', 'calc_sgst_amt', 'calc_invoice', 'state_code_short', 'sheet_name'
    ]
    sale_placeholders = ','.join(['?' for _ in sale_keys])
    sale_insert_sql = f"INSERT OR IGNORE INTO sale ({','.join(sale_keys)}) VALUES ({sale_placeholders})"
    
    attempted_sales = 0
    sale_batch = []
    fy_str = get_financial_year()
    
    for row in stream_file(file_paths['sale_details']):
        invoice_no = safe_str(row.get('Invoice No', ''))
        summary = sale_lookup.get(invoice_no, {})
        
        quantity = safe_float(row.get('Quantity', 0))
        item_cost = safe_float(row.get('Item Cost', row.get('Item cost', 0)))
        gross = safe_float(row.get('Gross', 0))
        igst_rate = safe_float(row.get('IGST', 0))
        cgst_rate = safe_float(row.get('CGST', 0))
        sgst_rate = safe_float(row.get('SGST', 0))
        igst_amt = safe_float(row.get('IGST Amt', 0))
        cgst_amt = safe_float(row.get('CGST Amt', 0))
        sgst_amt = safe_float(row.get('SGST Amt', 0))
        invoice_val = safe_float(row.get('Invoice', 0))
        
        order_id = safe_str(row.get('Order ID', ''))
        item_asin = safe_str(row.get('Item Asin', ''))
        item_sku = safe_str(row.get('Item SKU', ''))
        
        sale_unique_id = f'{invoice_no}-{order_id}-{item_asin}-{item_sku}'
        state_code_full = summary.get('state_code', '')
        state_code_short = extract_state_short(state_code_full)
        
        calc_qty = quantity
        calc_cost = item_cost
        calc_gross = roundup2(calc_qty * calc_cost)
        calc_igst = igst_rate
        calc_cgst = cgst_rate
        calc_sgst = sgst_rate
        calc_igst_amt = roundup2(calc_gross * calc_igst / 100) if calc_igst else 0
        calc_cgst_amt = roundup2(calc_gross * calc_cgst / 100) if calc_cgst else 0
        calc_sgst_amt = roundup2(calc_gross * calc_sgst / 100) if calc_sgst else 0
        calc_invoice = calc_gross + calc_igst_amt + calc_cgst_amt + calc_sgst_amt
        
        current_sale_no += 1
        attempted_sales += 1
        
        sale_dict = {
            'no': current_sale_no,
            'invoice_no': invoice_no,
            'type': summary.get('invoice_type', ''),
            'invoice_date': safe_str(row.get('Invoice Date', '')),
            'warehouse_name': safe_str(row.get('Warehouse Name', '')),
            'warehouse_code': safe_str(row.get('Warehouse Code', '')),
            'gst_no': safe_str(row.get('GST No', '')),
            'order_id': order_id,
            'item_asin': item_asin,
            'item_sku': item_sku,
            'item_name': safe_str(row.get('Item Name', '')),
            'hsn_number': safe_str(row.get('HSN Number', '')),
            'quantity': quantity,
            'item_cost': item_cost,
            'gross': gross,
            'igst': igst_rate,
            'cgst': cgst_rate,
            'sgst': sgst_rate,
            'igst_amt': igst_amt,
            'cgst_amt': cgst_amt,
            'sgst_amt': sgst_amt,
            'invoice': invoice_val,
            'reason': safe_str(row.get('Reason', '')),
            'zoho_status': safe_str(row.get('Zoho Status', '')),
            'invoice_id': summary.get('invoice_id', ''),
            'state_code': state_code_full,
            'sale_unique_id': sale_unique_id,
            'calc_qty': calc_qty,
            'calc_cost': calc_cost,
            'calc_gross': calc_gross,
            'calc_igst': calc_igst,
            'calc_cgst': calc_cgst,
            'calc_sgst': calc_sgst,
            'calc_igst_amt': calc_igst_amt,
            'calc_cgst_amt': calc_cgst_amt,
            'calc_sgst_amt': calc_sgst_amt,
            'calc_invoice': roundup2(calc_invoice),
            'state_code_short': state_code_short,
            'sheet_name': fy_str
        }
        
        sale_batch.append(tuple(sale_dict.get(k, '') for k in sale_keys))
        if len(sale_batch) >= 1000:
            cursor.executemany(sale_insert_sql, sale_batch)
            sale_batch = []
            
    if sale_batch:
        cursor.executemany(sale_insert_sql, sale_batch)
        sale_batch = []
        
    conn.commit()
    
    # ─── 4. Reclaim Sales lookup RAM instantly ───
    sale_lookup = None
    gc.collect()
    
    # ─── 5. Stream & Process Purchase details ───
    cursor.execute("SELECT COALESCE(MAX(no), 0) FROM purchase")
    current_purchase_no = cursor.fetchone()[0]
    
    purchase_keys = [
        'no', 'invoice_no', 'warehouse_name', 'warehouse_code', 'gst_no',
        'order_id', 'item_asin', 'item_sku', 'item_name', 'hsn_number',
        'quantity', 'item_cost', 'gross', 'igst', 'cgst', 'sgst',
        'igst_amt', 'cgst_amt', 'sgst_amt', 'invoice',
        'purchase_unique_id', 'calc_qty', 'calc_cost', 'calc_gross',
        'calc_igst', 'calc_cgst', 'calc_sgst', 'calc_igst_amt',
        'calc_cgst_amt', 'calc_sgst_amt', 'calc_total_amt', 'sheet_name'
    ]
    purchase_placeholders = ','.join(['?' for _ in purchase_keys])
    purchase_insert_sql = f"INSERT OR IGNORE INTO purchase ({','.join(purchase_keys)}) VALUES ({purchase_placeholders})"
    
    attempted_purchases = 0
    purchase_batch = []
    
    for row in stream_file(file_paths['purchase_details']):
        invoice_no = safe_str(row.get('Invoice No', ''))
        order_id = safe_str(row.get('Order ID', ''))
        item_asin = safe_str(row.get('Item Asin', ''))
        item_sku = safe_str(row.get('Item SKU', ''))
        quantity = safe_float(row.get('Quantity', 0))
        
        item_cost = 0
        if 'Quantity_2' in row:
            item_cost = safe_float(row.get('Quantity_2', 0))
        else:
            item_cost_key = 'Item cost'
            if item_cost_key not in row:
                item_cost_key = 'Item Cost'
            item_cost = safe_float(row.get(item_cost_key, 0))
            if item_cost == 0:
                for k, v in row.items():
                    if k not in [item_cost_key] and 'cost' in k.lower():
                        item_cost = safe_float(v)
                        break
                        
        gross = safe_float(row.get('Gross', 0))
        igst_rate = safe_float(row.get('IGST', 0))
        cgst_rate = safe_float(row.get('CGST', 0))
        sgst_rate = safe_float(row.get('SGST', 0))
        igst_amt = safe_float(row.get('IGST Amt', 0))
        cgst_amt = safe_float(row.get('CGST Amt', 0))
        sgst_amt = safe_float(row.get('SGST Amt', 0))
        invoice_val = safe_float(row.get('Invoice', 0))
        
        purchase_unique_id = f'{invoice_no}-{order_id}-{item_asin}-{item_sku}'
        
        calc_qty = quantity
        calc_cost = item_cost
        calc_gross = roundup2(calc_qty * calc_cost)
        calc_igst = igst_rate
        calc_cgst = cgst_rate
        calc_sgst = sgst_rate
        calc_igst_amt = roundup2(calc_gross * calc_igst / 100) if calc_igst else 0
        calc_cgst_amt = roundup2(calc_gross * calc_cgst / 100) if calc_cgst else 0
        calc_sgst_amt = roundup2(calc_gross * calc_sgst / 100) if calc_sgst else 0
        calc_total_amt = roundup2(calc_gross + calc_igst_amt + calc_cgst_amt + calc_sgst_amt)
        
        current_purchase_no += 1
        attempted_purchases += 1
        
        purchase_dict = {
            'no': current_purchase_no,
            'invoice_no': invoice_no,
            'warehouse_name': safe_str(row.get('Warehouse Name', '')),
            'warehouse_code': safe_str(row.get('Warehouse Code', '')),
            'gst_no': safe_str(row.get('GST No', '')),
            'order_id': order_id,
            'item_asin': item_asin,
            'item_sku': item_sku,
            'item_name': safe_str(row.get('Item Name', '')),
            'hsn_number': safe_str(row.get('HSN Number', '')),
            'quantity': quantity,
            'item_cost': item_cost,
            'gross': gross,
            'igst': igst_rate,
            'cgst': cgst_rate,
            'sgst': sgst_rate,
            'igst_amt': igst_amt,
            'cgst_amt': cgst_amt,
            'sgst_amt': sgst_amt,
            'invoice': invoice_val,
            'purchase_unique_id': purchase_unique_id,
            'calc_qty': calc_qty,
            'calc_cost': calc_cost,
            'calc_gross': calc_gross,
            'calc_igst': calc_igst,
            'calc_cgst': calc_cgst,
            'calc_sgst': calc_sgst,
            'calc_igst_amt': calc_igst_amt,
            'calc_cgst_amt': calc_cgst_amt,
            'calc_sgst_amt': calc_sgst_amt,
            'calc_total_amt': calc_total_amt,
            'sheet_name': fy_str
        }
        
        purchase_batch.append(tuple(purchase_dict.get(k, '') for k in purchase_keys))
        if len(purchase_batch) >= 1000:
            cursor.executemany(purchase_insert_sql, purchase_batch)
            purchase_batch = []
            
    if purchase_batch:
        cursor.executemany(purchase_insert_sql, purchase_batch)
        purchase_batch = []
        
    conn.commit()
    
    # ─── 6. Reclaim Purchase lookup RAM instantly ───
    purchase_lookup = None
    gc.collect()
    
    # ─── 7. Calculate final stats ───
    cursor.execute("SELECT COUNT(*) FROM sale")
    final_sale_count = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(*) FROM purchase")
    final_purchase_count = cursor.fetchone()[0]
    
    conn.close()
    
    sale_new = final_sale_count - init_sale_count
    sale_dups = attempted_sales - sale_new
    
    purchase_new = final_purchase_count - init_purchase_count
    purchase_dups = attempted_purchases - purchase_new
    
    return {
        'sale_count': final_sale_count,
        'purchase_count': final_purchase_count,
        'sale_new': sale_new,
        'sale_duplicates': sale_dups,
        'purchase_new': purchase_new,
        'purchase_duplicates': purchase_dups
    }


def export_to_excel_streaming(output_path):
    """Export combined data to Excel directly streaming rows to disk using write-only workbook."""
    from openpyxl.cell import WriteOnlyCell
    wb = openpyxl.Workbook(write_only=True)
    fy = get_financial_year()
    sheet_title = f'SALE-PURCHASE {fy}'[:31]
    ws = wb.create_sheet(title=sheet_title)
    
    # Define styles
    header_font = Font(name='Calibri', bold=True, size=12, color='FFFFFF')
    sale_fill = PatternFill(start_color='1B5E20', end_color='1B5E20', fill_type='solid')
    purchase_fill = PatternFill(start_color='0D47A1', end_color='0D47A1', fill_type='solid')
    subheader_font = Font(name='Calibri', bold=True, size=10)
    sale_subheader_fill = PatternFill(start_color='C8E6C9', end_color='C8E6C9', fill_type='solid')
    purchase_subheader_fill = PatternFill(start_color='BBDEFB', end_color='BBDEFB', fill_type='solid')
    thin_border = Border(
        left=Side(style='thin'), right=Side(style='thin'),
        top=Side(style='thin'), bottom=Side(style='thin')
    )
    center_align = Alignment(horizontal='center', vertical='center')
    
    # ─── Row 1: Merged Headers ──────────────────────────────────────────
    row1 = []
    for col_idx in range(1, 71):
        cell = WriteOnlyCell(ws, value=None)
        cell.border = thin_border
        
        if col_idx <= 38:
            cell.fill = sale_fill
            if col_idx == 1:
                cell.value = "SALE"
                cell.font = header_font
                cell.alignment = center_align
        elif col_idx == 39:
            pass
        else:
            cell.fill = purchase_fill
            if col_idx == 40:
                cell.value = "PURCHASE"
                cell.font = header_font
                cell.alignment = center_align
        row1.append(cell)
    ws.append(row1)
    
    # WriteOnlyWorksheet uses merged_cells.add() instead of ws.merge_cells()
    try:
        ws.merged_cells.add('A1:AL1')
        ws.merged_cells.add('AN1:BR1')
    except Exception:
        try:
            ws.merged_cells.ranges.add('A1:AL1')
            ws.merged_cells.ranges.add('AN1:BR1')
        except Exception:
            try:
                ws.merge_cells('A1:AL1')
                ws.merge_cells('AN1:BR1')
            except Exception:
                pass
    
    # ─── Row 2: Column Headers ──────────────────────────────────────────
    sale_headers = [
        'No.', 'Invoice No', 'TYPE', 'Invoice Date', 'Warehouse Name',
        'Warehouse Code', 'GST No', 'Order ID', 'Item Asin', 'Item SKU',
        'Item Name', 'HSN Number', 'Quantity', 'Item Cost', 'Gross',
        'IGST', 'CGST', 'SGST', 'IGST Amt', 'CGST Amt', 'SGST Amt',
        'Invoice', 'Reason', 'Zoho Status', 'invoice id', 'State Code',
        'SALE UNIQUE ID', 'Quantity', 'Item Cost', 'Gross',
        'IGST', 'CGST', 'SGST', 'IGST Amt', 'CGST Amt', 'SGST Amt',
        'Invoice', 'STATE CODE'
    ]
    
    purchase_headers = [
        'No.', 'Invoice No', 'Warehouse Name', 'Warehouse Code', 'GST No',
        'Order ID', 'Item Asin', 'Item SKU', 'Item Name', 'HSN Number',
        'Quantity', 'Item cost', 'Gross', 'IGST', 'CGST', 'SGST',
        'IGST Amt', 'CGST Amt', 'SGST Amt', 'Invoice',
        'PURCHASE UNIQUE ID', 'Quantity', 'Item cost', 'Gross',
        'IGST', 'CGST', 'SGST', 'IGST Amt', 'CGST Amt', 'SGST Amt',
        'Total Amt'
    ]
    
    row2 = []
    for col_idx in range(1, 71):
        cell = WriteOnlyCell(ws, value=None)
        cell.border = thin_border
        
        if col_idx <= 38:
            cell.fill = sale_subheader_fill
            cell.font = subheader_font
            cell.alignment = center_align
            s_idx = col_idx - 1
            if 0 <= s_idx < len(sale_headers):
                cell.value = sale_headers[s_idx]
        elif col_idx == 39:
            pass
        else:
            cell.fill = purchase_subheader_fill
            cell.font = subheader_font
            cell.alignment = center_align
            p_idx = col_idx - 40
            if 0 <= p_idx < len(purchase_headers):
                cell.value = purchase_headers[p_idx]
        row2.append(cell)
    ws.append(row2)
    
    # ─── Data Rows ──────────────────────────────────────────────────────
    conn = get_db_connection()
    conn.row_factory = sqlite3.Row
    cursor_sale = conn.cursor()
    cursor_sale.execute("SELECT * FROM sale ORDER BY no ASC")
    
    cursor_purchase = conn.cursor()
    cursor_purchase.execute("SELECT * FROM purchase ORDER BY no ASC")
    
    sale_keys = [
        'no', 'invoice_no', 'type', 'invoice_date', 'warehouse_name',
        'warehouse_code', 'gst_no', 'order_id', 'item_asin', 'item_sku',
        'item_name', 'hsn_number', 'quantity', 'item_cost', 'gross',
        'igst', 'cgst', 'sgst', 'igst_amt', 'cgst_amt', 'sgst_amt',
        'invoice', 'reason', 'zoho_status', 'invoice_id', 'state_code',
        'sale_unique_id', 'calc_qty', 'calc_cost', 'calc_gross',
        'calc_igst', 'calc_cgst', 'calc_sgst', 'calc_igst_amt',
        'calc_cgst_amt', 'calc_sgst_amt', 'calc_invoice', 'state_code_short'
    ]
    
    purchase_keys = [
        'no', 'invoice_no', 'warehouse_name', 'warehouse_code', 'gst_no',
        'order_id', 'item_asin', 'item_sku', 'item_name', 'hsn_number',
        'quantity', 'item_cost', 'gross', 'igst', 'cgst', 'sgst',
        'igst_amt', 'cgst_amt', 'sgst_amt', 'invoice',
        'purchase_unique_id', 'calc_qty', 'calc_cost', 'calc_gross',
        'calc_igst', 'calc_cgst', 'calc_sgst', 'calc_igst_amt',
        'calc_cgst_amt', 'calc_sgst_amt', 'calc_total_amt'
    ]
    
    while True:
        s_row = cursor_sale.fetchone()
        p_row = cursor_purchase.fetchone()
        
        if s_row is None and p_row is None:
            break
            
        row_cells = []
        for col_idx in range(1, 71):
            cell = WriteOnlyCell(ws, value=None)
            cell.border = thin_border
            
            if col_idx <= 38:
                if s_row is not None:
                    s_idx = col_idx - 1
                    if 0 <= s_idx < len(sale_keys):
                        k = sale_keys[s_idx]
                        cell.value = s_row[k]
            elif col_idx == 39:
                pass
            else:
                if p_row is not None:
                    p_idx = col_idx - 40
                    if 0 <= p_idx < len(purchase_keys):
                        k = purchase_keys[p_idx]
                        cell.value = p_row[k]
            row_cells.append(cell)
        ws.append(row_cells)
        
    conn.close()
    
    for col in range(1, 71):
        ws.column_dimensions[get_column_letter(col)].width = 15
    ws.column_dimensions['K'].width = 40
    ws.column_dimensions['AW'].width = 40
    
    wb.save(output_path)


def safe_str(value, default=''):
    """Safely convert to string."""
    if value is None:
        return default
    s = str(value).strip()
    # Remove trailing .0 from numeric strings
    if s.endswith('.0'):
        try:
            int_val = int(float(s))
            if float(s) == int_val:
                return str(int_val)
        except (ValueError, TypeError):
            pass
    return s


def extract_state_short(state_code_full):
    """Extract short state code: 'Gujarat(GJ)' → '(GJ)'"""
    if not state_code_full:
        return ''
    s = str(state_code_full)
    # Find content in parentheses
    start = s.find('(')
    if start != -1:
        end = s.find(')', start)
        if end != -1:
            return s[start:end + 1]
    return s


def read_xls_file(filepath):
    """Read .xls file handling corruption."""
    try:
        wb = xlrd.open_workbook(filepath, ignore_workbook_corruption=True)
        ws = wb.sheet_by_index(0)
        
        # Read all data into list of dicts
        headers = []
        seen = {}
        for c in range(ws.ncols):
            h = str(ws.cell_value(1, c)).strip()  # Row 2 = headers (index 1)
            if not h or h == '':
                h = f'Col_{c}'
            if h in seen:
                seen[h] += 1
                h = f"{h}_{seen[h]}"
            else:
                seen[h] = 1
            headers.append(h)
        
        rows = []
        for r in range(2, ws.nrows):  # Skip title row and header row
            row_data = {}
            for c in range(ws.ncols):
                cell_value = ws.cell_value(r, c)
                # Handle dates
                if ws.cell_type(r, c) == xlrd.XL_CELL_DATE:
                    try:
                        date_tuple = xlrd.xldate_as_tuple(cell_value, wb.datemode)
                        cell_value = f'{date_tuple[2]:02d}/{date_tuple[1]:02d}/{date_tuple[0]}'
                    except Exception:
                        pass
                row_data[headers[c]] = cell_value
            rows.append(row_data)
        
        return headers, rows
    except Exception as e:
        raise Exception(f'Error reading {os.path.basename(filepath)}: {str(e)}')


def read_xlsx_file(filepath):
    """Read .xlsx file using read_only=True for extremely low memory usage."""
    f = None
    wb = None
    try:
        f = open(filepath, 'rb')
        wb = openpyxl.load_workbook(f, read_only=True, data_only=True)
        ws = wb.active if wb.active is not None else wb.worksheets[0]
        
        headers = []
        seen = {}
        rows = []
        
        for r_idx, row in enumerate(ws.iter_rows(values_only=True), start=1):
            if r_idx == 2:
                # Row 2 = headers
                for c_idx, cell_value in enumerate(row):
                    h = cell_value
                    if h is None:
                        h = f'Col_{c_idx + 1}'
                    h = str(h).strip()
                    if h in seen:
                        seen[h] += 1
                        h = f"{h}_{seen[h]}"
                    else:
                        seen[h] = 1
                    headers.append(h)
            elif r_idx >= 3:
                # Row 3 onwards = data
                # Skip row if it is completely empty
                if not any(cell_value is not None and str(cell_value).strip() != '' for cell_value in row):
                    continue
                
                row_data = {}
                for c_idx, cell_value in enumerate(row):
                    if c_idx < len(headers):
                        row_data[headers[c_idx]] = cell_value
                    else:
                        row_data[f'Col_{c_idx + 1}'] = cell_value
                rows.append(row_data)
                
        wb.close()
        return headers, rows
    except Exception as e:
        raise Exception(f'Error reading {os.path.basename(filepath)}: {str(e)}')
    finally:
        if f:
            f.close()


def read_file(filepath):
    """Read Excel file (auto-detect format)."""
    filename = os.path.basename(filepath)
    try:
        if zipfile.is_zipfile(filepath):
            return read_xlsx_file(filepath)
        else:
            return read_xls_file(filepath)
    except Exception as e:
        try:
            if zipfile.is_zipfile(filepath):
                return read_xls_file(filepath)
            else:
                return read_xlsx_file(filepath)
        except Exception:
            # Fallback 2: Try to repair using Windows Excel COM
            repaired_path = try_repair_excel_with_excel_app(filepath)
            if repaired_path:
                try:
                    headers, rows = read_xlsx_file(repaired_path)
                    return headers, rows
                finally:
                    try:
                        if os.path.exists(repaired_path):
                            os.remove(repaired_path)
                    except:
                        pass
            else:
                raise Exception(
                    f"The uploaded Excel file '{filename}' appears to be corrupted or malformed. "
                    "Please open the file in Microsoft Excel on your computer, save it (Ctrl+S), and then try uploading it again."
                )


# ─── LOOKUP Logic ────────────────────────────────────────────────────────

def build_sale_summary_lookup(sale_summary_rows, sale_summary_headers):
    """Build lookup dict from SALE SUMMARY keyed by New Invoice No."""
    lookup = {}
    for row in sale_summary_rows:
        # Try "New Invoice No." first, then "New Invoice No"
        key = None
        for possible_key in ['New Invoice No.', 'New Invoice No', 'New invoice No.']:
            if possible_key in row:
                key = safe_str(row[possible_key])
                break
        
        if key:
            lookup[key] = {
                'invoice_type': safe_str(row.get('Invoice Type', '')),
                'invoice_id': safe_str(row.get('Invoice No', row.get('Invoice No.', ''))),
                'state_code': safe_str(row.get('State Code', '')),
                'channel': safe_str(row.get('Channel', '')),
            }
    return lookup


def build_purchase_summary_lookup(purchase_summary_rows, purchase_summary_headers):
    """Build lookup dict from PURCHASE SUMMARY keyed by Invoice No."""
    lookup = {}
    for row in purchase_summary_rows:
        key = None
        for possible_key in ['Invoice No.', 'Invoice No', 'Invoice Number']:
            if possible_key in row:
                key = safe_str(row[possible_key])
                break
        
        if key:
            lookup[key] = {
                'invoice_type': safe_str(row.get('Invoice Type', '')),
                'order_no': safe_str(row.get('Order No', '')),
            }
    return lookup


# ─── Main Processing ───────────────────────────────────────────────────────

def process_files(sale_details_path, sale_summary_path, purchase_details_path, purchase_summary_path):
    """Process 4 files and generate combined data."""
    
    # Read all files
    sd_headers, sd_rows = read_file(sale_details_path)
    ss_headers, ss_rows = read_file(sale_summary_path)
    pd_headers, pd_rows = read_file(purchase_details_path)
    ps_headers, ps_rows = read_file(purchase_summary_path)
    
    # Build LOOKUP dicts
    sale_lookup = build_sale_summary_lookup(ss_rows, ss_headers)
    purchase_lookup = build_purchase_summary_lookup(ps_rows, ps_headers)
    
    # ─── Process SALE side ──────────────────────────────────────────────
    sale_processed = []
    for idx, row in enumerate(sd_rows):
        invoice_no = safe_str(row.get('Invoice No', ''))
        
        # VLOOKUP from SALE SUMMARY
        summary = sale_lookup.get(invoice_no, {})
        
        # Direct columns from SALE DETAILS
        quantity = safe_float(row.get('Quantity', 0))
        item_cost = safe_float(row.get('Item Cost', row.get('Item cost', 0)))
        gross = safe_float(row.get('Gross', 0))
        igst_rate = safe_float(row.get('IGST', 0))
        cgst_rate = safe_float(row.get('CGST', 0))
        sgst_rate = safe_float(row.get('SGST', 0))
        igst_amt = safe_float(row.get('IGST Amt', 0))
        cgst_amt = safe_float(row.get('CGST Amt', 0))
        sgst_amt = safe_float(row.get('SGST Amt', 0))
        invoice_val = safe_float(row.get('Invoice', 0))
        
        order_id = safe_str(row.get('Order ID', ''))
        item_asin = safe_str(row.get('Item Asin', ''))
        item_sku = safe_str(row.get('Item SKU', ''))
        
        # SALE UNIQUE ID = InvoiceNo - OrderID - ItemAsin - ItemSKU
        sale_unique_id = f'{invoice_no}-{order_id}-{item_asin}-{item_sku}'
        
        # State code
        state_code_full = summary.get('state_code', '')
        state_code_short = extract_state_short(state_code_full)
        
        # Duplicate calculated columns (Col 28-37)
        calc_qty = quantity  # Col 28 = Col 13
        calc_cost = item_cost  # Col 29 = Col 14
        calc_gross = roundup2(calc_qty * calc_cost)  # Col 30 = 28 * 29
        calc_igst = igst_rate  # Col 31 = Col 16
        calc_cgst = cgst_rate  # Col 32 = Col 17
        calc_sgst = sgst_rate  # Col 33 = Col 18
        calc_igst_amt = roundup2(calc_gross * calc_igst / 100) if calc_igst else 0  # Col 34
        calc_cgst_amt = roundup2(calc_gross * calc_cgst / 100) if calc_cgst else 0  # Col 35
        calc_sgst_amt = roundup2(calc_gross * calc_sgst / 100) if calc_sgst else 0  # Col 36
        calc_invoice = calc_gross + calc_igst_amt + calc_cgst_amt + calc_sgst_amt  # Col 37
        
        sale_row = {
            'no': idx + 1,
            'invoice_no': invoice_no,
            'type': summary.get('invoice_type', ''),
            'invoice_date': safe_str(row.get('Invoice Date', '')),
            'warehouse_name': safe_str(row.get('Warehouse Name', '')),
            'warehouse_code': safe_str(row.get('Warehouse Code', '')),
            'gst_no': safe_str(row.get('GST No', '')),
            'order_id': order_id,
            'item_asin': item_asin,
            'item_sku': item_sku,
            'item_name': safe_str(row.get('Item Name', '')),
            'hsn_number': safe_str(row.get('HSN Number', '')),
            'quantity': quantity,
            'item_cost': item_cost,
            'gross': gross,
            'igst': igst_rate,
            'cgst': cgst_rate,
            'sgst': sgst_rate,
            'igst_amt': igst_amt,
            'cgst_amt': cgst_amt,
            'sgst_amt': sgst_amt,
            'invoice': invoice_val,
            'reason': safe_str(row.get('Reason', '')),
            'zoho_status': safe_str(row.get('Zoho Status', '')),
            'invoice_id': summary.get('invoice_id', ''),
            'state_code': state_code_full,
            'sale_unique_id': sale_unique_id,
            # Duplicate calculated columns
            'calc_qty': calc_qty,
            'calc_cost': calc_cost,
            'calc_gross': calc_gross,
            'calc_igst': calc_igst,
            'calc_cgst': calc_cgst,
            'calc_sgst': calc_sgst,
            'calc_igst_amt': calc_igst_amt,
            'calc_cgst_amt': calc_cgst_amt,
            'calc_sgst_amt': calc_sgst_amt,
            'calc_invoice': roundup2(calc_invoice),
            'state_code_short': state_code_short,
        }
        sale_processed.append(sale_row)
    
    # ─── Process PURCHASE side ──────────────────────────────────────────
    purchase_processed = []
    for idx, row in enumerate(pd_rows):
        invoice_no = safe_str(row.get('Invoice No', ''))
        
        order_id = safe_str(row.get('Order ID', ''))
        item_asin = safe_str(row.get('Item Asin', ''))
        item_sku = safe_str(row.get('Item SKU', ''))
        
        quantity = safe_float(row.get('Quantity', 0))
        
        # Handle the duplicate "Quantity" column that's actually "Item cost"
        # In PURCHASE DETAILS, Col 12 header says "Quantity" but value is Item cost
        item_cost = 0
        if 'Quantity_2' in row:
            item_cost = safe_float(row.get('Quantity_2', 0))
        else:
            item_cost_key = 'Item cost'
            if item_cost_key not in row:
                item_cost_key = 'Item Cost'
            item_cost = safe_float(row.get(item_cost_key, 0))
            if item_cost == 0:
                # Fallback: the item cost might be mislabeled
                # Look at all values and find the one that looks like a cost
                for k, v in row.items():
                    if k not in [item_cost_key] and 'cost' in k.lower():
                        item_cost = safe_float(v)
                        break
        
        gross = safe_float(row.get('Gross', 0))
        igst_rate = safe_float(row.get('IGST', 0))
        cgst_rate = safe_float(row.get('CGST', 0))
        sgst_rate = safe_float(row.get('SGST', 0))
        igst_amt = safe_float(row.get('IGST Amt', 0))
        cgst_amt = safe_float(row.get('CGST Amt', 0))
        sgst_amt = safe_float(row.get('SGST Amt', 0))
        invoice_val = safe_float(row.get('Invoice', 0))
        
        # PURCHASE UNIQUE ID = InvoiceNo - OrderID - ItemAsin - ItemSKU (with "-" separator)
        purchase_unique_id = f'{invoice_no}-{order_id}-{item_asin}-{item_sku}'
        
        # Duplicate calculated columns (Col 61-69)
        calc_qty = quantity  # Col 61
        calc_cost = item_cost  # Col 62
        calc_gross = roundup2(calc_qty * calc_cost)  # Col 63
        calc_igst = igst_rate  # Col 64
        calc_cgst = cgst_rate  # Col 65
        calc_sgst = sgst_rate  # Col 66
        calc_igst_amt = roundup2(calc_gross * calc_igst / 100) if calc_igst else 0  # Col 67
        calc_cgst_amt = roundup2(calc_gross * calc_cgst / 100) if calc_cgst else 0  # Col 68
        calc_sgst_amt = roundup2(calc_gross * calc_sgst / 100) if calc_sgst else 0  # Col 69
        calc_total_amt = roundup2(calc_gross + calc_igst_amt + calc_cgst_amt + calc_sgst_amt)  # Col 70
        
        purchase_row = {
            'no': idx + 1,
            'invoice_no': invoice_no,
            'warehouse_name': safe_str(row.get('Warehouse Name', '')),
            'warehouse_code': safe_str(row.get('Warehouse Code', '')),
            'gst_no': safe_str(row.get('GST No', '')),
            'order_id': order_id,
            'item_asin': item_asin,
            'item_sku': item_sku,
            'item_name': safe_str(row.get('Item Name', '')),
            'hsn_number': safe_str(row.get('HSN Number', '')),
            'quantity': quantity,
            'item_cost': item_cost,
            'gross': gross,
            'igst': igst_rate,
            'cgst': cgst_rate,
            'sgst': sgst_rate,
            'igst_amt': igst_amt,
            'cgst_amt': cgst_amt,
            'sgst_amt': sgst_amt,
            'invoice': invoice_val,
            'purchase_unique_id': purchase_unique_id,
            # Duplicate calculated columns
            'calc_qty': calc_qty,
            'calc_cost': calc_cost,
            'calc_gross': calc_gross,
            'calc_igst': calc_igst,
            'calc_cgst': calc_cgst,
            'calc_sgst': calc_sgst,
            'calc_igst_amt': calc_igst_amt,
            'calc_cgst_amt': calc_cgst_amt,
            'calc_sgst_amt': calc_sgst_amt,
            'calc_total_amt': calc_total_amt,
        }
        purchase_processed.append(purchase_row)
    
    return sale_processed, purchase_processed


# ─── Excel Export ────────────────────────────────────────────────────────

def export_to_excel(sale_data, purchase_data, output_path):
    """Export combined data to Excel in the final format."""
    wb = openpyxl.Workbook()
    ws = wb.active
    fy = get_financial_year()
    ws.title = f'AJIO & MYNTRA SALE-PURCHASE {fy}'
    
    # ─── Styles ─────────────────────────────────────────────────────────
    header_font = Font(name='Calibri', bold=True, size=12, color='FFFFFF')
    sale_fill = PatternFill(start_color='1B5E20', end_color='1B5E20', fill_type='solid')
    purchase_fill = PatternFill(start_color='0D47A1', end_color='0D47A1', fill_type='solid')
    subheader_font = Font(name='Calibri', bold=True, size=10)
    sale_subheader_fill = PatternFill(start_color='C8E6C9', end_color='C8E6C9', fill_type='solid')
    purchase_subheader_fill = PatternFill(start_color='BBDEFB', end_color='BBDEFB', fill_type='solid')
    thin_border = Border(
        left=Side(style='thin'),
        right=Side(style='thin'),
        top=Side(style='thin'),
        bottom=Side(style='thin')
    )
    center_align = Alignment(horizontal='center', vertical='center')
    
    # ─── Row 1: Merged Headers ──────────────────────────────────────────
    ws.merge_cells('A1:AL1')  # SALE
    ws.merge_cells('AN1:BR1')  # PURCHASE
    
    sale_cell = ws.cell(row=1, column=1, value='SALE')
    sale_cell.font = header_font
    sale_cell.fill = sale_fill
    sale_cell.alignment = center_align
    
    purchase_cell = ws.cell(row=1, column=40, value='PURCHASE')
    purchase_cell.font = header_font
    purchase_cell.fill = purchase_fill
    purchase_cell.alignment = center_align
    
    # ─── Row 2: Column Headers ──────────────────────────────────────────
    sale_headers = [
        'No.', 'Invoice No', 'TYPE', 'Invoice Date', 'Warehouse Name',
        'Warehouse Code', 'GST No', 'Order ID', 'Item Asin', 'Item SKU',
        'Item Name', 'HSN Number', 'Quantity', 'Item Cost', 'Gross',
        'IGST', 'CGST', 'SGST', 'IGST Amt', 'CGST Amt', 'SGST Amt',
        'Invoice', 'Reason', 'Zoho Status', 'invoice id', 'State Code',
        'SALE UNIQUE ID', 'Quantity', 'Item Cost', 'Gross',
        'IGST', 'CGST', 'SGST', 'IGST Amt', 'CGST Amt', 'SGST Amt',
        'Invoice', 'STATE CODE'
    ]
    
    purchase_headers = [
        'No.', 'Invoice No', 'Warehouse Name', 'Warehouse Code', 'GST No',
        'Order ID', 'Item Asin', 'Item SKU', 'Item Name', 'HSN Number',
        'Quantity', 'Item cost', 'Gross', 'IGST', 'CGST', 'SGST',
        'IGST Amt', 'CGST Amt', 'SGST Amt', 'Invoice',
        'PURCHASE UNIQUE ID', 'Quantity', 'Item cost', 'Gross',
        'IGST', 'CGST', 'SGST', 'IGST Amt', 'CGST Amt', 'SGST Amt',
        'Total Amt'
    ]
    
    # Write SALE headers (Col 1-38)
    for i, h in enumerate(sale_headers):
        cell = ws.cell(row=2, column=i + 1, value=h)
        cell.font = subheader_font
        cell.fill = sale_subheader_fill
        cell.border = thin_border
        cell.alignment = center_align
    
    # Write PURCHASE headers (Col 40-70)
    for i, h in enumerate(purchase_headers):
        cell = ws.cell(row=2, column=40 + i, value=h)
        cell.font = subheader_font
        cell.fill = purchase_subheader_fill
        cell.border = thin_border
        cell.alignment = center_align
    
    # ─── Data Rows ──────────────────────────────────────────────────────
    max_rows = max(len(sale_data), len(purchase_data))
    
    sale_keys = [
        'no', 'invoice_no', 'type', 'invoice_date', 'warehouse_name',
        'warehouse_code', 'gst_no', 'order_id', 'item_asin', 'item_sku',
        'item_name', 'hsn_number', 'quantity', 'item_cost', 'gross',
        'igst', 'cgst', 'sgst', 'igst_amt', 'cgst_amt', 'sgst_amt',
        'invoice', 'reason', 'zoho_status', 'invoice_id', 'state_code',
        'sale_unique_id', 'calc_qty', 'calc_cost', 'calc_gross',
        'calc_igst', 'calc_cgst', 'calc_sgst', 'calc_igst_amt',
        'calc_cgst_amt', 'calc_sgst_amt', 'calc_invoice', 'state_code_short'
    ]
    
    purchase_keys = [
        'no', 'invoice_no', 'warehouse_name', 'warehouse_code', 'gst_no',
        'order_id', 'item_asin', 'item_sku', 'item_name', 'hsn_number',
        'quantity', 'item_cost', 'gross', 'igst', 'cgst', 'sgst',
        'igst_amt', 'cgst_amt', 'sgst_amt', 'invoice',
        'purchase_unique_id', 'calc_qty', 'calc_cost', 'calc_gross',
        'calc_igst', 'calc_cgst', 'calc_sgst', 'calc_igst_amt',
        'calc_cgst_amt', 'calc_sgst_amt', 'calc_total_amt'
    ]
    
    for r in range(max_rows):
        row_num = r + 3  # Data starts at row 3
        
        # SALE data
        if r < len(sale_data):
            for c, key in enumerate(sale_keys):
                cell = ws.cell(row=row_num, column=c + 1, value=sale_data[r].get(key, ''))
                cell.border = thin_border
        
        # PURCHASE data
        if r < len(purchase_data):
            for c, key in enumerate(purchase_keys):
                cell = ws.cell(row=row_num, column=40 + c, value=purchase_data[r].get(key, ''))
                cell.border = thin_border
    
    # ─── Column Widths ──────────────────────────────────────────────────
    for col in range(1, 72):
        ws.column_dimensions[get_column_letter(col)].width = 15
    # Wider columns for names
    ws.column_dimensions['K'].width = 40  # Item Name
    ws.column_dimensions['AW'].width = 40  # Purchase Item Name
    
    wb.save(output_path)
    return output_path


# ─── Routes ──────────────────────────────────────────────────────────

# Cache storage for Google Sheet Sale-Purchase Quantities (SQLite-based for low memory)
import threading
import re
import csv
import sqlite3
import gc

_CACHE_DB_PATH = os.path.join(DATA_DIR, 'sale_cache.db')
_cache_loaded_event = threading.Event()
_is_cache_loading = False

def _init_cache_db():
    """Initialize the SQLite cache database."""
    # Check if we need to migrate the database
    if os.path.exists(_CACHE_DB_PATH):
        try:
            conn = sqlite3.connect(_CACHE_DB_PATH)
            cursor = conn.cursor()
            cursor.execute("PRAGMA table_info(sale_cache)")
            columns = [col[1] for col in cursor.fetchall()]
            conn.close()
            # Migrate if any new column like 'invoice_no' or 'igst_amt' is missing
            if columns and ('invoice_no' not in columns or 'igst_amt' not in columns):
                print("[CACHE SYNC] Outdated SQLite schema detected. Deleting old DB to trigger fresh load.", flush=True)
                try:
                    os.remove(_CACHE_DB_PATH)
                except Exception as del_err:
                    print(f"[CACHE SYNC] Failed to delete old DB: {str(del_err)}", flush=True)
        except Exception as check_err:
            print(f"[CACHE SYNC] Error checking schema migration: {str(check_err)}", flush=True)

    conn = sqlite3.connect(_CACHE_DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS sale_cache (
            key TEXT PRIMARY KEY, qty REAL, rate REAL, state TEXT, seller_name TEXT, sheet_name TEXT,
            invoice_no TEXT, invoice_date TEXT, warehouse_code TEXT, gst_no TEXT,
            order_id TEXT, item_asin TEXT, item_sku TEXT, item_name TEXT, hsn_number TEXT,
            invoice_val REAL, reason TEXT, zoho_status TEXT, invoice_id TEXT,
            gross REAL, igst REAL, cgst REAL, sgst REAL, igst_amt REAL, cgst_amt REAL, sgst_amt REAL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_key ON sale_cache(key)")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS purchase_cache (
            key TEXT PRIMARY KEY, qty REAL, rate REAL, seller_name TEXT, sheet_name TEXT,
            invoice_no TEXT, warehouse_code TEXT, gst_no TEXT, order_id TEXT,
            item_asin TEXT, item_sku TEXT, item_name TEXT, hsn_number TEXT,
            invoice_val REAL,
            gross REAL, igst REAL, cgst REAL, sgst REAL, igst_amt REAL, cgst_amt REAL, sgst_amt REAL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_key_purchase ON purchase_cache(key)")
    conn.commit()
    conn.close()


# ─── Multi-Year FY Settings Storage ───────────────────────────────────────
FY_SETTINGS_FILE = os.path.join(DATA_DIR, 'fy_settings.json')

DEFAULT_FY_URLS = {
    '2025-26': 'https://script.google.com/macros/s/AKfycbwNUZf-kOwrze7bJOa89vHU1J2atjsyCTt3lQ7E15KJptTsBJ3g4tUH0MqnhSt-LHhoCw/exec',
    '2026-27': 'https://script.google.com/macros/s/AKfycbyWMb69Xfk-Gkkp5Ye5mYCE8DoFUG0ua804LBlLErACpGPBAh1yZc3UhaIcRWvaiMGA/exec'
}

DEFAULT_SHEET_URLS = {
    '2025-26': 'https://docs.google.com/spreadsheets/d/1xXR4gfDPN-0A1B8gaY7kcW52gr4uRjfJ-TmafuJr6To/edit',
    '2026-27': 'https://docs.google.com/spreadsheets/d/1AvlkDSR_zA3Vov2PGNLnZC6NDqM_-3On52ncpLf6d6w/edit',
    '2026-27-1': 'https://docs.google.com/spreadsheets/d/1wcnhQnTZruaVNDMJbg3ssCskDV-7WmKLDXX8Q6YgvU4/edit?usp=sharing'
}

def load_fy_all_settings():
    urls = dict(DEFAULT_FY_URLS)
    sheet_urls = dict(DEFAULT_SHEET_URLS)
    
    # 1. Cloud-backed persistence via Turso (survives Render restarts and ephemeral disk wipes)
    try:
        import turso_client
        t_urls, t_sheet_urls = turso_client.load_fy_settings_turso()
        if t_urls or t_sheet_urls:
            if t_urls:
                urls.update(t_urls)
            if t_sheet_urls:
                sheet_urls.update(t_sheet_urls)
            return urls, sheet_urls
    except Exception as te:
        pass

    # 2. Local file fallback
    if os.path.exists(FY_SETTINGS_FILE):
        try:
            with open(FY_SETTINGS_FILE, 'r', encoding='utf-8') as f:
                data = json.load(f)
                if isinstance(data, dict):
                    if 'urls' in data and isinstance(data['urls'], dict):
                        urls.update(data['urls'])
                    if 'sheet_urls' in data and isinstance(data['sheet_urls'], dict):
                        sheet_urls.update(data['sheet_urls'])
        except Exception as err:
            print(f"[FY SETTINGS] Error reading fy_settings.json: {str(err)}", flush=True)
    return urls, sheet_urls

def load_fy_settings():
    urls, _ = load_fy_all_settings()
    return urls

def parse_fy_key(k):
    m = re.match(r'(\d{4})[-/](\d{2,4})(?:[-/](\d+))?', str(k).strip())
    if m:
        start_yr = int(m.group(1))
        end_raw = int(m.group(2))
        end_yr = 2000 + end_raw if end_raw < 100 else end_raw
        part = int(m.group(3)) if m.group(3) else 0
        return (start_yr, end_yr, part)
    nums = [int(n) for n in re.findall(r'\d+', str(k))]
    return tuple(nums) if nums else (0, 0, 0)

def get_latest_fy():
    urls, sheet_urls = load_fy_all_settings()
    all_keys = list(set(list(urls.keys()) + list(sheet_urls.keys())))
    if not all_keys:
        return '2026-27-1'
    return sorted(all_keys, key=parse_fy_key)[-1]

def save_fy_settings_file(urls, sheet_urls=None):
    try:
        clean_urls = dict(urls) if isinstance(urls, dict) else {}
        clean_sheet_urls = dict(sheet_urls) if isinstance(sheet_urls, dict) else {}
        
        # Ensure default baseline exists if not present
        for k, v in DEFAULT_FY_URLS.items():
            if k not in clean_urls:
                clean_urls[k] = v
        for k, v in DEFAULT_SHEET_URLS.items():
            if k not in clean_sheet_urls:
                clean_sheet_urls[k] = v

        full_data = {
            'urls': clean_urls,
            'sheet_urls': clean_sheet_urls
        }
        
        # 1. Local disk persistence
        with open(FY_SETTINGS_FILE, 'w', encoding='utf-8') as f:
            json.dump(full_data, f, indent=2, ensure_ascii=False)
        print(f"[FY SETTINGS] Saved multi-year settings to fy_settings.json: {full_data}", flush=True)

        # 2. Turso Cloud persistence (Never wiped across Render container resets)
        try:
            import turso_client
            turso_client.save_fy_settings_turso(full_data)
        except Exception as te:
            print(f"[FY SETTINGS TURSO WRITE ERR]: {te}", flush=True)

    except Exception as err:
        print(f"[FY SETTINGS ERROR] Failed to save fy_settings.json: {str(err)}", flush=True)


@app.route('/api/get-fy-settings', methods=['GET', 'OPTIONS'])
def get_fy_settings():
    if request.method == 'OPTIONS':
        response = jsonify({"status": "Success"})
        response.headers.add("Access-Control-Allow-Origin", "*")
        response.headers.add("Access-Control-Allow-Headers", "Content-Type")
        response.headers.add("Access-Control-Allow-Methods", "GET, OPTIONS")
        return response
    urls, sheet_urls = load_fy_all_settings()
    latest_fy = get_latest_fy()
    response = jsonify({"status": "Success", "urls": urls, "sheet_urls": sheet_urls, "latest_fy": latest_fy})
    response.headers.add("Access-Control-Allow-Origin", "*")
    return response

@app.route('/api/save-fy-settings', methods=['POST', 'OPTIONS'])
def save_fy_settings():
    if request.method == 'OPTIONS':
        response = jsonify({"status": "Success"})
        response.headers.add("Access-Control-Allow-Origin", "*")
        response.headers.add("Access-Control-Allow-Headers", "Content-Type")
        response.headers.add("Access-Control-Allow-Methods", "POST, OPTIONS")
        return response
    try:
        data = request.get_json(force=True, silent=True) or {}
        urls = data.get('urls', {})
        sheet_urls = data.get('sheet_urls', {})
        if isinstance(urls, dict) or isinstance(sheet_urls, dict):
            save_fy_settings_file(urls, sheet_urls)
            threading.Thread(target=_load_cache_safely, daemon=True).start()
            latest_fy = get_latest_fy()
            response = jsonify({"status": "Success", "message": "Multi-Year FY settings saved successfully", "urls": urls, "sheet_urls": sheet_urls, "latest_fy": latest_fy})
            response.headers.add("Access-Control-Allow-Origin", "*")
            return response
        else:
            response = jsonify({"status": "Error", "message": "Invalid urls format"})
            response.headers.add("Access-Control-Allow-Origin", "*")
            return response, 400
    except Exception as e:
        traceback.print_exc()
        response = jsonify({"status": "Error", "message": str(e)})
        response.headers.add("Access-Control-Allow-Origin", "*")
        return response, 500

_sheet_headers_cache = {}  # key: "{sid}_{gid}" -> {"timestamp": float, "header_idx": int, "headers": list}


def _detect_header_idx(rows):
    """Find the column-header row index among the top rows (handles Row 1 banner or Row 1 headers)."""
    for idx, row in enumerate(rows[:4]):
        if any('invoice' in str(c).lower() for c in row):
            return idx
    return 0


def _pad_rows(rows, num_cols):
    if num_cols <= 0:
        return rows
    for row_item in rows:
        if len(row_item) < num_cols:
            row_item.extend([''] * (num_cols - len(row_item)))
    return rows


def _fetch_gviz_count_only(sid, gid, headers_req):
    """Fetch only row count via GViz (~50 bytes response, zero sheet download)."""
    try:
        count_url = f"https://docs.google.com/spreadsheets/d/{sid}/gviz/tq?tqx=out:csv&gid={gid}&tq=" + quote('select count(A)')
        r = requests.get(count_url, headers=headers_req, timeout=3)
        if r.status_code == 200:
            c_reader = list(csv.reader(io.StringIO(r.text)))
            if len(c_reader) > 1 and c_reader[1]:
                return max(0, int(float(c_reader[1][0])) - 1)
    except Exception as ce:
        print(f"[GVIZ COUNT] Count query failed: {ce}", flush=True)
    return 0


def _fetch_gviz_range(sid, gid, from_row, to_row, headers_req):
    """Fetch only the requested row slice via GViz range CSV (e.g. 50 rows = ~20 KB)."""
    csv_url = f"https://docs.google.com/spreadsheets/d/{sid}/gviz/tq?tqx=out:csv&gid={gid}&range=A{from_row}:BR{to_row}"
    r = requests.get(csv_url, headers=headers_req, timeout=10)
    if r.status_code != 200:
        raise ValueError(f"Google Sheets returned HTTP {r.status_code}")
    return list(csv.reader(io.StringIO(r.text)))


def _get_sheet_headers_light(sid, gid, headers_req, use_direct=False, force=False):
    """Fetch and cache only the header row (A1:BR3) for a sheet (~1 KB)."""
    cache_key = f"{sid}_{gid}"
    now = time.time()
    if not force and cache_key in _sheet_headers_cache:
        entry = _sheet_headers_cache[cache_key]
        if now - entry['timestamp'] < 300:
            return entry['header_idx'], entry['headers']

    top_rows = []
    if use_direct:
        from sheets_direct_sync import read_sheet_page_direct
        top_rows, _ = read_sheet_page_direct(sid, gid=gid, from_row=1, to_row=3)
    else:
        top_rows = _fetch_gviz_range(sid, gid, 1, 3, headers_req)

    if not top_rows:
        return 0, []
    h_idx = _detect_header_idx(top_rows)
    headers = top_rows[h_idx]
    _sheet_headers_cache[cache_key] = {
        'timestamp': now,
        'header_idx': h_idx,
        'headers': headers
    }
    return h_idx, headers


_sheet_metadata_cache = {}  # In-memory fast cache: { cache_key: (timestamp, data_dict) }

@app.route('/api/view-sheet-data', methods=['GET', 'POST', 'OPTIONS'])
def api_view_sheet_data():
    """Direct, low-memory proxy for Google Sheet viewing (Turso-first metadata + single-page slice)."""
    if request.method == 'OPTIONS':
        response = jsonify({"status": "Success"})
        response.headers.add("Access-Control-Allow-Origin", "*")
        response.headers.add("Access-Control-Allow-Headers", "Content-Type")
        response.headers.add("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        return response

    data = request.get_json(silent=True) or {}
    args = request.args

    action = args.get('action') or data.get('action') or 'getData'
    latest_fy = get_latest_fy()
    fy = args.get('fy') or data.get('fy') or latest_fy
    sheet_url = args.get('sheetUrl') or data.get('sheetUrl') or ''
    gid = args.get('gid') or data.get('gid') or '0'
    query = (args.get('query') or data.get('query') or '').strip()
    force_refresh = args.get('refresh') == '1' or data.get('refresh') == '1'

    # 1. Resolve spreadsheet ID & sheet URL
    if not sheet_url:
        urls, sheet_urls = load_fy_all_settings()
        sheet_url = sheet_urls.get(fy, '')
        if not sheet_url:
            sheet_url = DEFAULT_SHEET_URLS.get(fy, DEFAULT_SHEET_URLS.get(latest_fy, ''))

    match = re.search(r'/spreadsheets/d/([a-zA-Z0-9-_]+)', sheet_url)
    sid = match.group(1) if match else ''

    gid_match = re.search(r'[#?&]gid=([0-9]+)', sheet_url)
    if gid_match and (not gid or gid == '0'):
        gid = gid_match.group(1)

    if not sid:
        response = jsonify({'success': False, 'error': f'Invalid Google Sheet URL for FY {fy}'})
        response.headers.add("Access-Control-Allow-Origin", "*")
        return response, 400

    try:
        urls, current_sheet_urls = load_fy_all_settings()
        if fy not in current_sheet_urls or current_sheet_urls[fy] != sheet_url:
            current_sheet_urls[fy] = sheet_url
            save_fy_settings_file(urls, current_sheet_urls)
    except Exception:
        pass

    headers_req = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}

    # Handle action: getMetadata
    if action == 'getMetadata':
        cache_key = f"{fy}_{sid}"
        if force_refresh and cache_key in _sheet_metadata_cache:
            del _sheet_metadata_cache[cache_key]
        if not force_refresh and cache_key in _sheet_metadata_cache:
            c_time, c_data = _sheet_metadata_cache[cache_key]
            if time.time() - c_time < 300:
                response = jsonify(c_data)
                response.headers.add("Access-Control-Allow-Origin", "*")
                return response

        urls_map, _ = load_fy_all_settings()
        as_url = urls_map.get(fy, '').strip()

        # Fast path 1: Turso count check first (0 Google Sheet load if already synced in Turso)
        turso_rows = 0
        try:
            t_s, t_p = turso_client.get_turso_sheet_counts(fy)
            turso_rows = max(t_s, t_p)
        except Exception:
            turso_rows = 0

        # Fast path 2: Apps Script metadata (~1 KB)
        if as_url:
            try:
                as_res = requests.get(f"{as_url}?action=getSheetNames", headers=headers_req, timeout=6)
                if as_res.status_code == 200:
                    as_json = as_res.json()
                    if as_json.get('success'):
                        sheets = as_json.get('sheets', [])
                        m_rows = 0
                        for s in sheets:
                            raw_s_rows = int(s.get('rows', 0) or 0)
                            s_rows = max(0, raw_s_rows - 2 if raw_s_rows > 2 else 0)
                            if turso_rows > 0 and s_rows == 0:
                                s_rows = turso_rows
                            s['rows'] = s_rows
                            if s_rows > m_rows:
                                m_rows = s_rows
                        as_json['totalRows'] = max(m_rows, turso_rows)
                        _sheet_metadata_cache[cache_key] = (time.time(), as_json)
                        response = jsonify(as_json)
                        response.headers.add("Access-Control-Allow-Origin", "*")
                        return response
            except Exception as ae:
                print(f"[VIEW SHEET META] Apps script fast path fallback: {ae}", flush=True)

        # Fast path 3: Direct API v4 metadata (tab names + col A count only)
        sheets_list = []
        total_rows = turso_rows
        try:
            from sheets_direct_sync import is_direct_sync_available, get_sheet_tabs_metadata_direct
            if is_direct_sync_available():
                d_sheets, d_rows = get_sheet_tabs_metadata_direct(sid, gid=gid, force=force_refresh)
                if d_sheets:
                    sheets_list = d_sheets
                    if total_rows <= 0:
                        total_rows = d_rows
        except Exception as de:
            print(f"[VIEW SHEET META] Direct API metadata fallback: {de}", flush=True)

        # Fast path 4: GViz count(A) (~50 bytes) + /edit tab extraction (when Turso & Direct API had no count)
        if total_rows <= 0:
            total_rows = _fetch_gviz_count_only(sid, gid, headers_req)

        if not sheets_list:
            try:
                edit_url = f"https://docs.google.com/spreadsheets/d/{sid}/edit"
                res = requests.get(edit_url, headers=headers_req, timeout=10)
                if res.status_code == 200:
                    html = res.text
                    match = re.search(r'bootstrapData\s*=\s*({.+?});', html)
                    if not match:
                        match = re.search(r'var\s+bootstrapData\s*=\s*({.+?});', html)
                    if match:
                        bdata = json.loads(match.group(1))
                        topsnapshot = bdata.get('changes', {}).get('topsnapshot', [])
                        for item in topsnapshot:
                            if isinstance(item, list) and len(item) >= 2:
                                payload_str = item[1]
                                if isinstance(payload_str, str) and payload_str.startswith('['):
                                    inner = json.loads(payload_str)
                                    if isinstance(inner, list) and len(inner) >= 4:
                                        s_gid = str(inner[2])
                                        props_list = inner[3]
                                        if isinstance(props_list, list) and len(props_list) > 0:
                                            p_dict = props_list[0]
                                            if isinstance(p_dict, dict) and '1' in p_dict:
                                                tb = p_dict['1']
                                                if isinstance(tb, list) and len(tb) > 0 and len(tb[0]) >= 3:
                                                    s_title = tb[0][2]
                                                    sheets_list.append({"name": s_title, "gid": s_gid, "rows": total_rows})
            except Exception as se:
                print(f"[VIEW SHEET META] Sheet tabs extraction failed: {se}", flush=True)

        if not sheets_list:
            sheets_list = [{"name": f"AJ&MY&FK SALE-PURCHASE {fy}", "gid": gid or "0", "rows": total_rows}]
        else:
            for sh in sheets_list:
                if (not sh.get('rows') or sh.get('rows') <= 0) and total_rows > 0:
                    sh['rows'] = total_rows

        meta_result = {
            'success': True,
            'spreadsheetId': sid,
            'sheets': sheets_list,
            'totalRows': total_rows
        }
        _sheet_metadata_cache[cache_key] = (time.time(), meta_result)
        response = jsonify(meta_result)
        response.headers.add("Access-Control-Allow-Origin", "*")
        return response

    # Handle action: getData (ONLY fetch requested page slice, never whole sheet!)
    if action == 'getData':
        try:
            from_row = int(args.get('fromRow') or data.get('fromRow') or 1)
            to_row = int(args.get('toRow') or data.get('toRow') or (from_row + 49))
            limit = int(args.get('limit') or data.get('limit') or max(1, to_row - from_row + (0 if from_row == 1 else 1)))

            use_direct = False
            try:
                from sheets_direct_sync import is_direct_sync_available
                use_direct = is_direct_sync_available()
            except Exception:
                use_direct = False

            cache_key = f"{sid}_{gid}"
            meta_cache_key = f"{fy}_{sid}"

            if from_row <= 1 and not force_refresh and cache_key not in _sheet_headers_cache:
                # Single combined fetch for Page 1 (headers + first page rows in 1 request!)
                raw_top = []
                if use_direct:
                    from sheets_direct_sync import read_sheet_page_direct
                    raw_top, _ = read_sheet_page_direct(sid, gid=gid, from_row=1, to_row=limit + 2)
                else:
                    raw_top = _fetch_gviz_range(sid, gid, 1, limit + 2, headers_req)

                header_idx = _detect_header_idx(raw_top) if raw_top else 0
                headers = raw_top[header_idx] if raw_top and header_idx < len(raw_top) else []
                if headers:
                    _sheet_headers_cache[cache_key] = {
                        'timestamp': time.time(),
                        'header_idx': header_idx,
                        'headers': headers
                    }
                page_data = raw_top[header_idx + 1 : header_idx + 1 + limit] if raw_top else []
            else:
                header_idx, headers = _get_sheet_headers_light(sid, gid, headers_req, use_direct=use_direct, force=force_refresh)
                actual_from = (header_idx + 2) if from_row <= 1 else (from_row + header_idx)
                actual_to = actual_from + limit - 1

                page_data = []
                if use_direct:
                    from sheets_direct_sync import read_sheet_page_direct
                    _, page_data = read_sheet_page_direct(sid, gid=gid, from_row=actual_from, to_row=actual_to)
                else:
                    page_data = _fetch_gviz_range(sid, gid, actual_from, actual_to, headers_req)

            num_cols = len(headers) if headers else (len(page_data[0]) if page_data else 0)
            page_data = _pad_rows(page_data[:limit], num_cols)

            total_rows = int(args.get('totalRows') or data.get('totalRows') or 0)
            if total_rows <= 0:
                # Reuse recent getMetadata count first (0ms, avoids slow GViz count timeout)
                meta_cached = _sheet_metadata_cache.get(meta_cache_key)
                if meta_cached and (time.time() - meta_cached[0] < 300):
                    total_rows = int(meta_cached[1].get('totalRows') or 0)
                else:
                    try:
                        t_s, t_p = turso_client.get_turso_sheet_counts(fy)
                        total_rows = max(t_s, t_p)
                    except Exception:
                        total_rows = 0
                    if total_rows <= 0:
                        total_rows = _fetch_gviz_count_only(sid, gid, headers_req) or len(page_data)

            response = jsonify({
                'success': True,
                'headers': [headers] if headers else [],
                'data': page_data,
                'totalRows': total_rows
            })
            response.headers.add("Access-Control-Allow-Origin", "*")
            return response
        except Exception as de:
            traceback.print_exc()
            response = jsonify({'success': False, 'error': str(de)})
            response.headers.add("Access-Control-Allow-Origin", "*")
            return response, 500

    # Handle action: search (Apps Script textFinder or streaming line-by-line, 0 full-sheet RAM cache)
    if action == 'search':
        try:
            if not query:
                response = jsonify({'success': True, 'headers': [], 'data': [], 'totalMatches': 0})
                response.headers.add("Access-Control-Allow-Origin", "*")
                return response

            urls_map, _ = load_fy_all_settings()
            as_url = urls_map.get(fy, '').strip()
            sheet_name_arg = args.get('sheetName') or data.get('sheetName') or ''
            if as_url and sheet_name_arg:
                try:
                    sr = requests.get(
                        f"{as_url}?action=searchSheetData&sheetName={quote(sheet_name_arg)}&query={quote(query)}&maxResults=200",
                        headers=headers_req,
                        timeout=20
                    )
                    if sr.status_code == 200:
                        sjson = sr.json()
                        if sjson.get('success'):
                            response = jsonify(sjson)
                            response.headers.add("Access-Control-Allow-Origin", "*")
                            return response
                except Exception as as_se:
                    print(f"[VIEW SHEET SEARCH] Apps Script fallback: {as_se}", flush=True)

            # Streaming CSV scan with 200-match cap (never buffers full sheet in RAM)
            export_url = f"https://docs.google.com/spreadsheets/d/{sid}/export?format=csv&gid={gid}"
            q_lower = query.lower()
            headers = []
            matched = []
            top_buf = []
            header_idx = None
            with requests.get(export_url, headers=headers_req, timeout=25, stream=True) as r:
                if r.status_code != 200:
                    raise ValueError(f"Google Sheets returned HTTP {r.status_code}")
                line_iter = (line for line in r.iter_lines(decode_unicode=True) if line is not None)
                reader = csv.reader(line_iter)
                for idx, row_item in enumerate(reader):
                    if header_idx is None:
                        top_buf.append(row_item)
                        if any('invoice' in str(c).lower() for c in row_item):
                            header_idx = idx
                            headers = row_item
                        elif idx >= 3:
                            header_idx = _detect_header_idx(top_buf)
                            headers = top_buf[header_idx]
                            for prev_r in top_buf[header_idx + 1:]:
                                if any(q_lower in str(cell).lower() for cell in prev_r):
                                    matched.append(prev_r)
                        continue
                    if any(q_lower in str(cell).lower() for cell in row_item):
                        matched.append(row_item)
                        if len(matched) >= 200:
                            break

            if headers is None:
                headers = []
            matched = _pad_rows(matched, len(headers))

            response = jsonify({
                'success': True,
                'headers': [headers] if headers else [],
                'data': matched,
                'totalMatches': len(matched),
                'limited': len(matched) >= 200
            })
            response.headers.add("Access-Control-Allow-Origin", "*")
            return response
        except Exception as se:
            response = jsonify({'success': False, 'error': str(se)})
            response.headers.add("Access-Control-Allow-Origin", "*")
            return response, 500

    response = jsonify({'success': False, 'error': f'Unknown action {action}'})
    response.headers.add("Access-Control-Allow-Origin", "*")
    return response, 400

_sync_progress = {"status": "idle", "percent": 0, "message": ""}

def _fetch_and_store_google_sheet_to_sqlite():
    """Download Google Sheet CSV & Web App data for all Financial Years and store into SQLite (low memory)."""
    global _sync_progress
    _sync_progress = {"status": "running", "percent": 5, "message": "Fetching spreadsheet bootstrap data..."}
    def to_float(val):
        if val is None or val == "":
            return 0.0
        if isinstance(val, (int, float)):
            return float(val)
        try:
            s = str(val).strip()
            return float(s) if s else 0.0
        except ValueError:
            return 0.0

    def to_str(val):
        if val is None:
            return ""
        return str(val).strip()

    spreadsheet_id = "1xXR4gfDPN-0A1B8gaY7kcW52gr4uRjfJ-TmafuJr6To"
    edit_url = f"https://docs.google.com/spreadsheets/d/{spreadsheet_id}/edit"

    
    try:
        res = requests.get(edit_url, timeout=120)
        if res.status_code != 200:
            print(f"[CACHE SYNC ERROR] Failed to fetch edit page. Status: {res.status_code}", flush=True)
            return False
            
        html = res.text
        match = re.search(r'bootstrapData\s*=\s*({.+?});', html)
        if not match:
            match = re.search(r'var\s+bootstrapData\s*=\s*({.+?});', html)
            
        sheets = []
        if match:
            try:
                data = json.loads(match.group(1))
                topsnapshot = data.get("changes", {}).get("topsnapshot", [])
                for item in topsnapshot:
                    if not isinstance(item, list) or len(item) < 2:
                        continue
                    payload_str = item[1]
                    if isinstance(payload_str, str) and payload_str.startswith("["):
                        inner = json.loads(payload_str)
                        if isinstance(inner, list) and len(inner) >= 4:
                            gid = str(inner[2])
                            props_list = inner[3]
                            if isinstance(props_list, list) and len(props_list) > 0:
                                props_dict = props_list[0]
                                if isinstance(props_dict, dict) and "1" in props_dict:
                                    title_block = props_dict["1"]
                                    if isinstance(title_block, list) and len(title_block) > 0:
                                        title_info = title_block[0]
                                        if isinstance(title_info, list) and len(title_info) >= 3:
                                            title = title_info[2]
                                            sheets.append((gid, title))
            except Exception as e:
                print(f"[CACHE SYNC ERROR] Parsing bootstrapData failed: {str(e)}", flush=True)
        
        # Free the HTML string immediately
        del html, res
        gc.collect()
        
        print(f"[CACHE SYNC] Detected {len(sheets)} sheets from bootstrapData: {sheets}", flush=True)
        
        # Always ensure both known years are included
        known_sheets = {
            "0": "AJ&MY&FK SALE-PURCHASE 2025-26",
            "1563945167": "AJ&MY&FK SALE-PURCHASE 2025-26"
        }
        existing_gids = {s[0] for s in sheets}
        existing_titles = {s[1].upper().strip() for s in sheets}
        for gid, title in known_sheets.items():
            if gid not in existing_gids and title.upper().strip() not in existing_titles:
                sheets.append((gid, title))
                print(f"[CACHE SYNC] Added missing fallback sheet: {title} (GID {gid})", flush=True)
                existing_titles.add(title.upper().strip())
        
        if not sheets:
            sheets = list(known_sheets.items())
            sheets = list(known_sheets.items())
        
        # Use a temporary table in the main database
        conn = sqlite3.connect(_CACHE_DB_PATH)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("DROP TABLE IF EXISTS sale_cache_new")
        conn.execute("""
            CREATE TABLE sale_cache_new (
                key TEXT PRIMARY KEY, qty REAL, rate REAL, state TEXT, seller_name TEXT, sheet_name TEXT,
                invoice_no TEXT, invoice_date TEXT, warehouse_code TEXT, gst_no TEXT,
                order_id TEXT, item_asin TEXT, item_sku TEXT, item_name TEXT, hsn_number TEXT,
                invoice_val REAL, reason TEXT, zoho_status TEXT, invoice_id TEXT,
                gross REAL, igst REAL, cgst REAL, sgst REAL, igst_amt REAL, cgst_amt REAL, sgst_amt REAL
            )
        """)
        conn.execute("DROP TABLE IF EXISTS purchase_cache_new")
        conn.execute("""
            CREATE TABLE purchase_cache_new (
                key TEXT PRIMARY KEY, qty REAL, rate REAL, seller_name TEXT, sheet_name TEXT,
                invoice_no TEXT, warehouse_code TEXT, gst_no TEXT, order_id TEXT,
                item_asin TEXT, item_sku TEXT, item_name TEXT, hsn_number TEXT,
                invoice_val REAL,
                gross REAL, igst REAL, cgst REAL, sgst REAL, igst_amt REAL, cgst_amt REAL, sgst_amt REAL
            )
        """)
        conn.commit()
        
        total_keys = 0
        for gid, title in sheets:
            _sync_progress["message"] = f"Downloading CSV for '{title}'..."
            title_upper = title.upper()
            if any(x in title_upper for x in ["DASHBOARD", "SUMMARY", "CONFIG", "INSTRUCTION", "LIMIT", "USER", "PART", "REPORT", "WELCOME"]):
                continue
                
            csv_url = f"https://docs.google.com/spreadsheets/d/{spreadsheet_id}/gviz/tq?tqx=out:csv&gid={gid}"
            print(f"[CACHE SYNC] Downloading CSV for tab '{title}' (GID {gid})...", flush=True)
            
            try:
                headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}
                res_csv = requests.get(csv_url, headers=headers, timeout=120)
                if res_csv.status_code != 200:
                    fallback_url = f"https://docs.google.com/spreadsheets/d/{spreadsheet_id}/export?format=csv&gid={gid}"
                    res_csv = requests.get(fallback_url, headers=headers, timeout=120)
                if res_csv.status_code == 200:
                    csv_text = res_csv.text
                    res_csv.close()
                    del res_csv
                    gc.collect()
                    _sync_progress["message"] = f"Parsing and storing '{title}' in SQLite..."
                    reader = csv.reader(io.StringIO(csv_text))
                    
                    sheet_count = 0
                    batch = []
                    pur_batch = []
                    for r_idx, row in enumerate(reader):
                        if r_idx < 2:  # Skip header rows
                            continue
                        if len(row) < 28:
                            continue
                            
                        key_val = row[26].strip()
                        qty_val = row[27].strip()
                        rate_val = row[28].strip() if len(row) > 28 else ""
                        state_val = ""
                        if len(row) > 37 and row[37].strip():
                            state_val = row[37].strip()
                        elif len(row) > 25 and row[25].strip():
                            state_val = row[25].strip()
                        seller_name_val = row[4].strip() if len(row) > 4 else ""
                        
                        inv_no_v = row[1].strip() if len(row) > 1 else ""
                        inv_date_v = row[3].strip() if len(row) > 3 else ""
                        wh_code_v = row[5].strip() if len(row) > 5 else ""
                        gst_no_v = row[6].strip() if len(row) > 6 else ""
                        ord_id_v = row[7].strip() if len(row) > 7 else ""
                        asin_v = row[8].strip() if len(row) > 8 else ""
                        sku_v = row[9].strip() if len(row) > 9 else ""
                        item_name_v = row[10].strip() if len(row) > 10 else ""
                        hsn_v = row[11].strip() if len(row) > 11 else ""
                        
                        try:
                            igst_v = float(row[15].strip()) if len(row) > 15 and row[15].strip() else 0.0
                        except ValueError:
                            igst_v = 0.0
                        try:
                            cgst_v = float(row[16].strip()) if len(row) > 16 and row[16].strip() else 0.0
                        except ValueError:
                            cgst_v = 0.0
                        try:
                            sgst_v = float(row[17].strip()) if len(row) > 17 and row[17].strip() else 0.0
                        except ValueError:
                            sgst_v = 0.0
                        try:
                            igst_amt_v = float(row[18].strip()) if len(row) > 18 and row[18].strip() else 0.0
                        except ValueError:
                            igst_amt_v = 0.0
                        try:
                            cgst_amt_v = float(row[19].strip()) if len(row) > 19 and row[19].strip() else 0.0
                        except ValueError:
                            cgst_amt_v = 0.0
                        try:
                            sgst_amt_v = float(row[20].strip()) if len(row) > 20 and row[20].strip() else 0.0
                        except ValueError:
                            sgst_amt_v = 0.0
                            
                        reason_v = row[22].strip() if len(row) > 22 else ""
                        zoho_stat_v = row[23].strip() if len(row) > 23 else ""
                        inv_id_v = row[24].strip() if len(row) > 24 else ""
                        
                        # Fallback key construction
                        if not key_val:
                            if inv_no_v and (ord_id_v or sku_v):
                                key_val = f"{inv_no_v}-{ord_id_v}-{asin_v}-{sku_v}"
                                
                        if key_val:
                            norm_key = key_val.strip().upper()
                            try:
                                qty = float(qty_val) if qty_val else 0.0
                            except ValueError:
                                qty = 0.0
                            try:
                                rate = float(rate_val) if rate_val else 0.0
                            except ValueError:
                                rate = 0.0
                            state = state_val.strip()
                            try:
                                gross_v = float(row[14].strip()) if len(row) > 14 and row[14].strip() else round(qty * rate, 2)
                            except ValueError:
                                gross_v = round(qty * rate, 2)
                            try:
                                inv_val_v = float(row[21].strip()) if len(row) > 21 and row[21].strip() else round(qty * rate + igst_amt_v + cgst_amt_v + sgst_amt_v, 2)
                            except ValueError:
                                inv_val_v = round(qty * rate + igst_amt_v + cgst_amt_v + sgst_amt_v, 2)
                            
                            batch.append((
                                norm_key, qty, rate, state, seller_name_val, "AJ&MY&FK SALE-PURCHASE 2025-26",
                                inv_no_v, inv_date_v, wh_code_v, gst_no_v, ord_id_v, asin_v, sku_v, item_name_v, hsn_v,
                                inv_val_v, reason_v, zoho_stat_v, inv_id_v, gross_v, igst_v, cgst_v, sgst_v, igst_amt_v, cgst_amt_v, sgst_amt_v
                            ))
                            sheet_count += 1
                            
                            if len(batch) >= 5000:
                                conn.executemany("""
                                    INSERT OR REPLACE INTO sale_cache_new (
                                        key, qty, rate, state, seller_name, sheet_name,
                                        invoice_no, invoice_date, warehouse_code, gst_no, order_id, item_asin, item_sku, item_name, hsn_number,
                                        invoice_val, reason, zoho_status, invoice_id, gross, igst, cgst, sgst, igst_amt, cgst_amt, sgst_amt
                                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                """, batch)
                                conn.commit()
                                batch = []
                                
                        pur_key_val = row[59].strip() if len(row) > 59 else ""
                        if pur_key_val:
                            pur_norm_key = pur_key_val.strip().upper()
                            pur_inv_no = row[39].strip() if len(row) > 39 else ""
                            pur_wh_code = row[41].strip() if len(row) > 41 else ""
                            pur_gst_no = row[42].strip() if len(row) > 42 else ""
                            pur_ord_id = row[43].strip() if len(row) > 43 else ""
                            pur_asin = row[44].strip() if len(row) > 44 else ""
                            pur_sku = row[45].strip() if len(row) > 45 else ""
                            pur_item_name = row[46].strip() if len(row) > 46 else ""
                            pur_hsn = row[47].strip() if len(row) > 47 else ""
                            try:
                                pur_qty = float(row[60].strip()) if len(row) > 60 and row[60].strip() else 0.0
                            except ValueError:
                                pur_qty = 0.0
                            try:
                                pur_rate = float(row[61].strip()) if len(row) > 61 and row[61].strip() else 0.0
                            except ValueError:
                                pur_rate = 0.0
                                
                            try:
                                pur_igst = float(row[51].strip()) if len(row) > 51 and row[51].strip() else (float(row[63].strip()) if len(row) > 63 and row[63].strip() else 0.0)
                            except ValueError:
                                pur_igst = 0.0
                            try:
                                pur_cgst = float(row[52].strip()) if len(row) > 52 and row[52].strip() else (float(row[64].strip()) if len(row) > 64 and row[64].strip() else 0.0)
                            except ValueError:
                                pur_cgst = 0.0
                            try:
                                pur_sgst = float(row[53].strip()) if len(row) > 53 and row[53].strip() else (float(row[65].strip()) if len(row) > 65 and row[65].strip() else 0.0)
                            except ValueError:
                                pur_sgst = 0.0
                            try:
                                pur_igst_amt = float(row[54].strip()) if len(row) > 54 and row[54].strip() else (float(row[66].strip()) if len(row) > 66 and row[66].strip() else 0.0)
                            except ValueError:
                                pur_igst_amt = 0.0
                            try:
                                pur_cgst_amt = float(row[55].strip()) if len(row) > 55 and row[55].strip() else (float(row[67].strip()) if len(row) > 67 and row[67].strip() else 0.0)
                            except ValueError:
                                pur_cgst_amt = 0.0
                            try:
                                pur_sgst_amt = float(row[56].strip()) if len(row) > 56 and row[56].strip() else (float(row[68].strip()) if len(row) > 68 and row[68].strip() else 0.0)
                            except ValueError:
                                pur_sgst_amt = 0.0

                            pur_seller_name_val = row[40].strip() if len(row) > 40 else ""
                            pur_gross = round(pur_qty * pur_rate, 2)
                            pur_inv_val = round(pur_qty * pur_rate + pur_igst_amt + pur_cgst_amt + pur_sgst_amt, 2)
                            
                            pur_batch.append((
                                pur_norm_key, pur_qty, pur_rate, pur_seller_name_val, "AJ&MY&FK SALE-PURCHASE 2025-26",
                                pur_inv_no, pur_wh_code, pur_gst_no, pur_ord_id, pur_asin, pur_sku, pur_item_name, pur_hsn,
                                pur_inv_val, pur_gross, pur_igst, pur_cgst, pur_sgst, pur_igst_amt, pur_cgst_amt, pur_sgst_amt
                            ))

                            
                            if len(pur_batch) >= 5000:
                                conn.executemany("""
                                    INSERT OR REPLACE INTO purchase_cache_new (
                                        key, qty, rate, seller_name, sheet_name,
                                        invoice_no, warehouse_code, gst_no, order_id, item_asin, item_sku, item_name, hsn_number,
                                        invoice_val, gross, igst, cgst, sgst, igst_amt, cgst_amt, sgst_amt
                                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                """, pur_batch)
                                conn.commit()
                                pur_batch = []
                    
                    # Insert remaining batch
                    if batch:
                        conn.executemany("""
                            INSERT OR REPLACE INTO sale_cache_new (
                                key, qty, rate, state, seller_name, sheet_name,
                                invoice_no, invoice_date, warehouse_code, gst_no, order_id, item_asin, item_sku, item_name, hsn_number,
                                invoice_val, reason, zoho_status, invoice_id, gross, igst, cgst, sgst, igst_amt, cgst_amt, sgst_amt
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """, batch)
                        conn.commit()
                        batch = []
                    if pur_batch:
                        conn.executemany("""
                            INSERT OR REPLACE INTO purchase_cache_new (
                                key, qty, rate, seller_name, sheet_name,
                                invoice_no, warehouse_code, gst_no, order_id, item_asin, item_sku, item_name, hsn_number,
                                invoice_val, gross, igst, cgst, sgst, igst_amt, cgst_amt, sgst_amt
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """, pur_batch)
                        conn.commit()
                        pur_batch = []

                        
                    total_keys += sheet_count
                    _sync_progress["percent"] = min(30, _sync_progress.get("percent", 5) + 12)
                    print(f"[CACHE SYNC] Loaded {sheet_count} keys for FY 2025-26", flush=True)
                    
                    res_csv.close()
                    del res_csv
                    gc.collect()
                else:
                    print(f"[CACHE SYNC ERROR] Failed to fetch tab '{title}'. Status: {res_csv.status_code}", flush=True)
            except Exception as ex:
                print(f"[CACHE SYNC ERROR] Error loading tab '{title}': {str(ex)}", flush=True)

        # Fetch FY 2026-27 full data from configured FY Web App URL via parallel workers
        _sync_progress["message"] = "Querying Web App config for FY 2026-27..."
        fy_urls = load_fy_settings()
        web_app_2026_27 = fy_urls.get("2026-27")
        if web_app_2026_27 and str(web_app_2026_27).strip():
            target_url = str(web_app_2026_27).strip()
            print("[CACHE SYNC] Syncing FY 2026-27 full records from Web App...", flush=True)
            try:
                sheet_title_26_27 = "AJ&MY&FK SALE-PURCHASE 2026-27"
                sheet_name_param = "AJ%26MY%26FK%20SALE-PURCHASE%202026-27"
                sn_url = f"{target_url}?action=getSheetNames"
                r_sn = requests.get(sn_url, timeout=30)
                csv_success = False
                loaded_26_27_count = 0
                if r_sn.status_code == 200 and r_sn.json().get("success"):
                    r_json = r_sn.json()
                    spreadsheet_id_26_27 = r_json.get("spreadsheetId")
                    sheets_info = r_json.get("sheets", [])
                    total_rows_26_27 = sheets_info[0].get("rows", 65000) if sheets_info else 65000
                    if spreadsheet_id_26_27 and sheets_info and "gid" in sheets_info[0]:
                        gid_26_27 = sheets_info[0].get("gid")
                        csv_url = f"https://docs.google.com/spreadsheets/d/{spreadsheet_id_26_27}/gviz/tq?tqx=out:csv&gid={gid_26_27}"
                        print(f"[CACHE SYNC] Attempting fast CSV sync for FY 2026-27 via {csv_url}...", flush=True)
                        _sync_progress["message"] = "Downloading CSV for FY 2026-27..."
                        try:
                            headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}
                            res_csv = requests.get(csv_url, headers=headers, timeout=120)
                            if res_csv.status_code != 200:
                                fallback_url = f"https://docs.google.com/spreadsheets/d/{spreadsheet_id_26_27}/export?format=csv&gid={gid_26_27}"
                                res_csv = requests.get(fallback_url, headers=headers, timeout=120)
                            
                            if res_csv.status_code == 200:
                                csv_text = res_csv.text
                                res_csv.close()
                                del res_csv
                                gc.collect()
                                _sync_progress["message"] = "Parsing and storing FY 2026-27 CSV in SQLite..."
                                reader = csv.reader(io.StringIO(csv_text))
                                
                                batch = []
                                pur_batch = []
                                
                                for r_idx, row in enumerate(reader):
                                    if r_idx % 2000 == 0:
                                        pct = min(98, 30 + int((r_idx / max(1, total_rows_26_27)) * 68))
                                        _sync_progress["percent"] = pct
                                        _sync_progress["message"] = f"Parsing and storing FY 2026-27 CSV... ({r_idx:,}/{total_rows_26_27:,} rows)"
                                    if r_idx < 2:  # Skip header rows
                                        continue
                                    if len(row) < 28:
                                        continue
                                        
                                    key_val = row[26].strip()
                                    qty_val = row[27].strip()
                                    rate_val = row[28].strip() if len(row) > 28 else ""
                                    state_val = ""
                                    if len(row) > 37 and row[37].strip():
                                        state_val = row[37].strip()
                                    elif len(row) > 25 and row[25].strip():
                                        state_val = row[25].strip()
                                    seller_name_val = row[4].strip() if len(row) > 4 else ""
                                    
                                    inv_no_v = row[1].strip() if len(row) > 1 else ""
                                    inv_date_v = row[3].strip() if len(row) > 3 else ""
                                    wh_code_v = row[5].strip() if len(row) > 5 else ""
                                    gst_no_v = row[6].strip() if len(row) > 6 else ""
                                    ord_id_v = row[7].strip() if len(row) > 7 else ""
                                    asin_v = row[8].strip() if len(row) > 8 else ""
                                    sku_v = row[9].strip() if len(row) > 9 else ""
                                    item_name_v = row[10].strip() if len(row) > 10 else ""
                                    hsn_v = row[11].strip() if len(row) > 11 else ""
                                    
                                    try:
                                        igst_v = float(row[15].strip()) if len(row) > 15 and row[15].strip() else 0.0
                                    except ValueError:
                                        igst_v = 0.0
                                    try:
                                        cgst_v = float(row[16].strip()) if len(row) > 16 and row[16].strip() else 0.0
                                    except ValueError:
                                        cgst_v = 0.0
                                    try:
                                        sgst_v = float(row[17].strip()) if len(row) > 17 and row[17].strip() else 0.0
                                    except ValueError:
                                        sgst_v = 0.0
                                    try:
                                        igst_amt_v = float(row[18].strip()) if len(row) > 18 and row[18].strip() else 0.0
                                    except ValueError:
                                        igst_amt_v = 0.0
                                    try:
                                        cgst_amt_v = float(row[19].strip()) if len(row) > 19 and row[19].strip() else 0.0
                                    except ValueError:
                                        cgst_amt_v = 0.0
                                    try:
                                        sgst_amt_v = float(row[20].strip()) if len(row) > 20 and row[20].strip() else 0.0
                                    except ValueError:
                                        sgst_amt_v = 0.0
                                        
                                    reason_v = row[22].strip() if len(row) > 22 else ""
                                    zoho_stat_v = row[23].strip() if len(row) > 23 else ""
                                    inv_id_v = row[24].strip() if len(row) > 24 else ""
                                    
                                    # Fallback key construction
                                    key_val_to_use = key_val
                                    if not key_val_to_use:
                                        if inv_no_v and (ord_id_v or sku_v):
                                            key_val_to_use = f"{inv_no_v}-{ord_id_v}-{asin_v}-{sku_v}"
                                            
                                    if key_val_to_use:
                                        norm_key = key_val_to_use.strip().upper()
                                        try:
                                            qty = float(qty_val) if qty_val else 0.0
                                        except ValueError:
                                            qty = 0.0
                                        try:
                                            rate = float(rate_val) if rate_val else 0.0
                                        except ValueError:
                                            rate = 0.0
                                        state = state_val.strip()
                                        try:
                                            gross_v = float(row[14].strip()) if len(row) > 14 and row[14].strip() else round(qty * rate, 2)
                                        except ValueError:
                                            gross_v = round(qty * rate, 2)
                                        try:
                                            inv_val_v = float(row[21].strip()) if len(row) > 21 and row[21].strip() else round(qty * rate + igst_amt_v + cgst_amt_v + sgst_amt_v, 2)
                                        except ValueError:
                                            inv_val_v = round(qty * rate + igst_amt_v + cgst_amt_v + sgst_amt_v, 2)
                                        
                                        batch.append((
                                            norm_key, qty, rate, state, seller_name_val, sheet_title_26_27,
                                            inv_no_v, inv_date_v, wh_code_v, gst_no_v, ord_id_v, asin_v, sku_v, item_name_v, hsn_v,
                                            inv_val_v, reason_v, zoho_stat_v, inv_id_v, gross_v, igst_v, cgst_v, sgst_v, igst_amt_v, cgst_amt_v, sgst_amt_v
                                        ))
                                        
                                        if len(batch) >= 5000:
                                            conn.executemany("""
                                                INSERT OR REPLACE INTO sale_cache_new (
                                                    key, qty, rate, state, seller_name, sheet_name,
                                                    invoice_no, invoice_date, warehouse_code, gst_no, order_id, item_asin, item_sku, item_name, hsn_number,
                                                    invoice_val, reason, zoho_status, invoice_id, gross, igst, cgst, sgst, igst_amt, cgst_amt, sgst_amt
                                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                            """, batch)
                                            conn.commit()
                                            loaded_26_27_count += len(batch)
                                            batch = []
                                            
                                    pur_key_val = row[59].strip() if len(row) > 59 else ""
                                    if pur_key_val:
                                        pur_norm_key = pur_key_val.strip().upper()
                                        pur_inv_no = row[39].strip() if len(row) > 39 else ""
                                        pur_wh_code = row[41].strip() if len(row) > 41 else ""
                                        pur_gst_no = row[42].strip() if len(row) > 42 else ""
                                        pur_ord_id = row[43].strip() if len(row) > 43 else ""
                                        pur_asin = row[44].strip() if len(row) > 44 else ""
                                        pur_sku = row[45].strip() if len(row) > 45 else ""
                                        pur_item_name = row[46].strip() if len(row) > 46 else ""
                                        pur_hsn = row[47].strip() if len(row) > 47 else ""
                                        try:
                                            pur_qty = float(row[60].strip()) if len(row) > 60 and row[60].strip() else 0.0
                                        except ValueError:
                                            pur_qty = 0.0
                                        try:
                                            pur_rate = float(row[61].strip()) if len(row) > 61 and row[61].strip() else 0.0
                                        except ValueError:
                                            pur_rate = 0.0
                                            
                                        try:
                                            pur_igst = float(row[51].strip()) if len(row) > 51 and row[51].strip() else (float(row[63].strip()) if len(row) > 63 and row[63].strip() else 0.0)
                                        except ValueError:
                                            pur_igst = 0.0
                                        try:
                                            pur_cgst = float(row[52].strip()) if len(row) > 52 and row[52].strip() else (float(row[64].strip()) if len(row) > 64 and row[64].strip() else 0.0)
                                        except ValueError:
                                            pur_cgst = 0.0
                                        try:
                                            pur_sgst = float(row[53].strip()) if len(row) > 53 and row[53].strip() else (float(row[65].strip()) if len(row) > 65 and row[65].strip() else 0.0)
                                        except ValueError:
                                            pur_sgst = 0.0
                                        try:
                                            pur_igst_amt = float(row[54].strip()) if len(row) > 54 and row[54].strip() else (float(row[66].strip()) if len(row) > 66 and row[66].strip() else 0.0)
                                        except ValueError:
                                            pur_igst_amt = 0.0
                                        try:
                                            pur_cgst_amt = float(row[55].strip()) if len(row) > 55 and row[55].strip() else (float(row[67].strip()) if len(row) > 67 and row[67].strip() else 0.0)
                                        except ValueError:
                                            pur_cgst_amt = 0.0
                                        try:
                                            pur_sgst_amt = float(row[56].strip()) if len(row) > 56 and row[56].strip() else (float(row[68].strip()) if len(row) > 68 and row[68].strip() else 0.0)
                                        except ValueError:
                                            pur_sgst_amt = 0.0
                                            
                                        pur_seller_name_val = row[40].strip() if len(row) > 40 else ""
                                        pur_gross = round(pur_qty * pur_rate, 2)
                                        pur_inv_val = round(pur_qty * pur_rate + pur_igst_amt + pur_cgst_amt + pur_sgst_amt, 2)
                                        
                                        pur_batch.append((
                                            pur_norm_key, pur_qty, pur_rate, pur_seller_name_val, sheet_title_26_27,
                                            pur_inv_no, pur_wh_code, pur_gst_no, pur_ord_id, pur_asin, pur_sku, pur_item_name, pur_hsn,
                                            pur_inv_val, pur_gross, pur_igst, pur_cgst, pur_sgst, pur_igst_amt, pur_cgst_amt, pur_sgst_amt
                                        ))
                                        
                                        if len(pur_batch) >= 5000:
                                            conn.executemany("""
                                                INSERT OR REPLACE INTO purchase_cache_new (
                                                    key, qty, rate, seller_name, sheet_name,
                                                    invoice_no, warehouse_code, gst_no, order_id, item_asin, item_sku, item_name, hsn_number,
                                                    invoice_val, gross, igst, cgst, sgst, igst_amt, cgst_amt, sgst_amt
                                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                            """, pur_batch)
                                            conn.commit()
                                            pur_batch = []
                                
                                if batch:
                                    conn.executemany("""
                                        INSERT OR REPLACE INTO sale_cache_new (
                                            key, qty, rate, state, seller_name, sheet_name,
                                            invoice_no, invoice_date, warehouse_code, gst_no, order_id, item_asin, item_sku, item_name, hsn_number,
                                            invoice_val, reason, zoho_status, invoice_id, gross, igst, cgst, sgst, igst_amt, cgst_amt, sgst_amt
                                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                    """, batch)
                                    conn.commit()
                                    loaded_26_27_count += len(batch)
                                if pur_batch:
                                    conn.executemany("""
                                        INSERT OR REPLACE INTO purchase_cache_new (
                                            key, qty, rate, seller_name, sheet_name,
                                            invoice_no, warehouse_code, gst_no, order_id, item_asin, item_sku, item_name, hsn_number,
                                            invoice_val, gross, igst, cgst, sgst, igst_amt, cgst_amt, sgst_amt
                                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                    """, pur_batch)
                                    conn.commit()
                                
                                total_keys += loaded_26_27_count
                                _sync_progress["percent"] = 98
                                print(f"[CACHE SYNC SUCCESS] Fast CSV sync loaded {loaded_26_27_count} full records for FY 2026-27.", flush=True)
                                csv_success = True
                        except Exception as csv_err:
                            print(f"[CACHE SYNC WARNING] Fast CSV sync failed: {str(csv_err)}, falling back to paginated sync.", flush=True)

                if not csv_success:
                    print("[CACHE SYNC] Starting paginated chunk fetch fallback for FY 2026-27...", flush=True)
                    _sync_progress["message"] = "Initializing 2026-27 paginated chunk sync (Fallback)..."
                    total_26_27_rows = 65000
                    if r_sn.status_code == 200 and r_sn.json().get("success"):
                        sheets_info = r_sn.json().get("sheets", [])
                        if sheets_info:
                            total_26_27_rows = sheets_info[0].get("rows", 65000)

                    batch_size = 500
                    start_rows = list(range(3, total_26_27_rows + 3, batch_size))
                    
                    completed_batches = 0
                    total_b = max(1, len(start_rows))

                    def _fetch_26_27_batch(start_row):
                        u = f"{target_url}?action=getSheetData&sheetName={sheet_name_param}&startRow={start_row}&numRows={batch_size}"
                        for attempt in range(3):
                            try:
                                res = requests.get(u, timeout=60)
                                if res.status_code == 200 and res.json().get("success"):
                                    return res.json().get("data", [])
                            except Exception as b_err:
                                time.sleep(1)
                        return []

                    with ThreadPoolExecutor(max_workers=5) as executor:
                        futures = {executor.submit(_fetch_26_27_batch, sr): sr for sr in start_rows}
                        for future in as_completed(futures):
                            rows = future.result()
                            completed_batches += 1
                            _sync_progress["percent"] = min(98, 30 + int((completed_batches / total_b) * 65))
                            _sync_progress["message"] = f"Loading 2026-27 data... ({completed_batches}/{total_b} batches loaded)"
                            if rows:
                                to_sale = []
                                to_purchase = []
                                for row in rows:
                                    if len(row) > 26:
                                        k = to_str(row[26]).upper()
                                        if k:
                                            q = to_float(row[27])
                                            rt = to_float(row[28])
                                            st = to_str(row[37]) if len(row) > 37 and row[37] else to_str(row[25])
                                            sel = to_str(row[4])
                                            
                                            inv_no_v = to_str(row[1])
                                            inv_date_v = to_str(row[3])
                                            wh_code_v = to_str(row[5])
                                            gst_no_v = to_str(row[6])
                                            ord_id_v = to_str(row[7])
                                            asin_v = to_str(row[8])
                                            sku_v = to_str(row[9])
                                            item_name_v = to_str(row[10])
                                            hsn_v = to_str(row[11])
                                            
                                            igst_v = to_float(row[15]) if len(row) > 15 else 0.0
                                            cgst_v = to_float(row[16]) if len(row) > 16 else 0.0
                                            sgst_v = to_float(row[17]) if len(row) > 17 else 0.0
                                            igst_amt_v = to_float(row[18]) if len(row) > 18 else 0.0
                                            cgst_amt_v = to_float(row[19]) if len(row) > 19 else 0.0
                                            sgst_amt_v = to_float(row[20]) if len(row) > 20 else 0.0
                                                
                                            reason_v = to_str(row[22]) if len(row) > 22 else ""
                                            zoho_stat_v = to_str(row[23]) if len(row) > 23 else ""
                                            inv_id_v = to_str(row[24]) if len(row) > 24 else ""
                                            gross_v = to_float(row[14]) if len(row) > 14 and row[14] is not None else round(q * rt, 2)
                                            inv_val_v = to_float(row[21]) if len(row) > 21 and row[21] is not None else round(q * rt + igst_amt_v + cgst_amt_v + sgst_amt_v, 2)

                                            to_sale.append((
                                                k, q, rt, st, sel, sheet_title_26_27,
                                                inv_no_v, inv_date_v, wh_code_v, gst_no_v, ord_id_v, asin_v, sku_v, item_name_v, hsn_v,
                                                inv_val_v, reason_v, zoho_stat_v, inv_id_v, gross_v, igst_v, cgst_v, sgst_v, igst_amt_v, cgst_amt_v, sgst_amt_v
                                            ))
                                    if len(row) > 59:
                                        pk = to_str(row[59]).upper()
                                        if pk:
                                            pq = to_float(row[60])
                                            prt = to_float(row[61])
                                            psel = to_str(row[40]) if len(row) > 40 and row[40] else to_str(row[4])
                                            
                                            pur_inv_no = to_str(row[39])
                                            pur_wh_code = to_str(row[41])
                                            pur_gst_no = to_str(row[42])
                                            pur_ord_id = to_str(row[43])
                                            pur_asin = to_str(row[44])
                                            pur_sku = to_str(row[45])
                                            pur_item_name = to_str(row[46])
                                            pur_hsn = to_str(row[47])
                                            
                                            pur_igst = to_float(row[51]) if len(row) > 51 and row[51] is not None else (to_float(row[63]) if len(row) > 63 else 0.0)
                                            pur_cgst = to_float(row[52]) if len(row) > 52 and row[52] is not None else (to_float(row[64]) if len(row) > 64 else 0.0)
                                            pur_sgst = to_float(row[53]) if len(row) > 53 and row[53] is not None else (to_float(row[65]) if len(row) > 65 else 0.0)
                                            pur_igst_amt = to_float(row[54]) if len(row) > 54 and row[54] is not None else (to_float(row[66]) if len(row) > 66 else 0.0)
                                            pur_cgst_amt = to_float(row[55]) if len(row) > 55 and row[55] is not None else (to_float(row[67]) if len(row) > 67 else 0.0)
                                            pur_sgst_amt = to_float(row[56]) if len(row) > 56 and row[56] is not None else (to_float(row[68]) if len(row) > 68 else 0.0)

                                            pur_gross = round(pq * prt, 2)
                                            pur_inv_val = round(pq * prt + pur_igst_amt + pur_cgst_amt + pur_sgst_amt, 2)
                                            
                                            to_purchase.append((
                                                pk, pq, prt, psel, sheet_title_26_27,
                                                pur_inv_no, pur_wh_code, pur_gst_no, pur_ord_id, pur_asin, pur_sku, pur_item_name, pur_hsn,
                                                pur_inv_val, pur_gross, pur_igst, pur_cgst, pur_sgst, pur_igst_amt, pur_cgst_amt, pur_sgst_amt
                                            ))

                                if to_sale:
                                    conn.executemany("""
                                        INSERT OR REPLACE INTO sale_cache_new (
                                            key, qty, rate, state, seller_name, sheet_name,
                                            invoice_no, invoice_date, warehouse_code, gst_no, order_id, item_asin, item_sku, item_name, hsn_number,
                                            invoice_val, reason, zoho_status, invoice_id, gross, igst, cgst, sgst, igst_amt, cgst_amt, sgst_amt
                                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                    """, to_sale)
                                if to_purchase:
                                    conn.executemany("""
                                        INSERT OR REPLACE INTO purchase_cache_new (
                                            key, qty, rate, seller_name, sheet_name,
                                            invoice_no, warehouse_code, gst_no, order_id, item_asin, item_sku, item_name, hsn_number,
                                            invoice_val, gross, igst, cgst, sgst, igst_amt, cgst_amt, sgst_amt
                                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                    """, to_purchase)
                                conn.commit()

                                loaded_26_27_count += len(to_sale)

                print(f"[CACHE SYNC SUCCESS] Loaded {loaded_26_27_count} full records for FY 2026-27.", flush=True)

            except Exception as e_26_27:
                print(f"[CACHE SYNC ERROR] Failed to fetch 2026-27 Web App full records: {str(e_26_27)}", flush=True)
        
        # Create index on the temporary table
        conn.execute("CREATE INDEX IF NOT EXISTS idx_key_new ON sale_cache_new(key)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_key_purchase_new ON purchase_cache_new(key)")
        conn.commit()
        
        # Preserve dynamically fetched Web App keys before dropping old cache
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='sale_cache'")
            if cursor.fetchone():
                conn.execute("""
                    INSERT OR IGNORE INTO sale_cache_new (key, qty, rate, state, seller_name, sheet_name)
                    SELECT key, qty, rate, state, seller_name, sheet_name FROM sale_cache
                """)
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='purchase_cache'")
            if cursor.fetchone():
                conn.execute("""
                    INSERT OR IGNORE INTO purchase_cache_new (key, qty, rate, seller_name, sheet_name)
                    SELECT key, qty, rate, seller_name, sheet_name FROM purchase_cache
                """)
            conn.commit()
        except Exception as preserve_err:
            print(f"[CACHE SYNC] Note on preserving dynamic keys: {str(preserve_err)}", flush=True)

        # Atomically swap table names
        _sync_progress["message"] = "Atomic swap: Renaming cache tables in SQLite..."
        conn.execute("BEGIN TRANSACTION")
        try:
            conn.execute("DROP TABLE IF EXISTS sale_cache_old")
            conn.execute("DROP TABLE IF EXISTS purchase_cache_old")
            cursor = conn.cursor()
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='sale_cache'")
            if cursor.fetchone():
                conn.execute("ALTER TABLE sale_cache RENAME TO sale_cache_old")
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='purchase_cache'")
            if cursor.fetchone():
                conn.execute("ALTER TABLE purchase_cache RENAME TO purchase_cache_old")
            
            conn.execute("ALTER TABLE sale_cache_new RENAME TO sale_cache")
            conn.execute("ALTER TABLE purchase_cache_new RENAME TO purchase_cache")
            conn.execute("DROP TABLE IF EXISTS sale_cache_old")
            conn.execute("DROP TABLE IF EXISTS purchase_cache_old")
            conn.commit()
            try:
                conn.execute("VACUUM")
            except:
                pass
        except Exception as swap_ex:
            conn.rollback()
            raise swap_ex
        finally:
            conn.close()
        
        _sync_progress = {"status": "idle", "percent": 100, "message": "Sync complete!"}
        gc.collect()
        return total_keys > 0
    except Exception as e:
        _sync_progress = {"status": "idle", "percent": 0, "message": f"Sync failed: {str(e)}"}
        print(f"[CACHE SYNC ERROR] Global sheet load failed: {str(e)}", flush=True)
        traceback.print_exc()
        try:
            conn.close()
        except:
            pass
        return False

def get_cache_db_connection():
    conn = sqlite3.connect(_CACHE_DB_PATH, timeout=30.0)
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
    except:
        pass
    return conn

def _load_cache_safely(force_sync=False):
    global _is_cache_loading
    if _is_cache_loading:
        return
    try:
        _is_cache_loading = True
        
        # Check if database already exists on disk and has records
        has_existing_cache = False
        if os.path.exists(_CACHE_DB_PATH):
            try:
                conn = get_cache_db_connection()
                count = conn.execute("SELECT COUNT(*) FROM sale_cache").fetchone()[0]
                conn.close()
                if count > 0:
                    print(f"[CACHE SYNC] Found existing SQLite cache on disk with {count} keys. Marking loaded immediately.", flush=True)
                    _cache_loaded_event.set()
                    has_existing_cache = True
            except Exception as check_err:
                print(f"[CACHE SYNC] Error checking existing cache: {str(check_err)}", flush=True)
                
        # Only download from Google Sheets if cache does not exist or if force_sync is True
        if not has_existing_cache or force_sync:
            print("[CACHE SYNC] Starting background sync from Google Sheets...", flush=True)
            success = _fetch_and_store_google_sheet_to_sqlite()
            if success:
                _cache_loaded_event.set()
                # Count keys in DB
                try:
                    conn = sqlite3.connect(_CACHE_DB_PATH)
                    count = conn.execute("SELECT COUNT(*) FROM sale_cache").fetchone()[0]
                    conn.close()
                    print(f"[CACHE SYNC SUCCESS] SQLite cache updated with {count} keys.", flush=True)
                except:
                    print("[CACHE SYNC SUCCESS] SQLite cache updated.", flush=True)
            else:
                print("[CACHE SYNC WARNING] Failed to load data, keeping previous cache.", flush=True)
                if has_existing_cache:
                    _cache_loaded_event.set()
        else:
            print("[CACHE SYNC] Using existing cache on disk. Skipping Google Sheets download.", flush=True)
    except Exception as e:
        print(f"[CACHE SYNC ERROR] {str(e)}", flush=True)
        traceback.print_exc()
        if has_existing_cache:
            _cache_loaded_event.set()
    finally:
        _is_cache_loading = False

def _background_cache_loader_loop():
    _load_cache_safely()
    while True:
        time.sleep(43200)  # Refresh every 12 hours (43200 seconds) to save CPU/RAM on Render
        _load_cache_safely(force_sync=True)

_last_user_activity = time.time()

def _auto_cleanup_idle_loop():
    global _last_user_activity
    while True:
        time.sleep(300)  # Check every 5 minutes
        idle_seconds = time.time() - _last_user_activity
        if idle_seconds >= 10800:  # 3 hours of inactivity (180 minutes)
            try:
                conn = get_cache_db_connection()
                conn.execute("DELETE FROM sale_cache WHERE sheet_name IN ('NOT_FOUND', 'unmapped')")
                conn.execute("DELETE FROM purchase_cache WHERE sheet_name IN ('NOT_FOUND', 'unmapped')")
                conn.commit()
                conn.close()
                print("[AUTO CLEANUP] Cleared dummy/unmapped cache after 3 hours of inactivity.", flush=True)
            except Exception as ex:
                pass

_cache_loader_started = False
_cache_loader_lock = threading.Lock()

def start_background_cache_loader():
    global _cache_loader_started
    # Disabled background loader to run stateless lookups directly from Google Sheets Web App.
    _cache_loader_started = True
    _cache_loaded_event.set()
    return

_gviz_metadata = {
    '2025-26': {
        'spreadsheet_id': '1xXR4gfDPN-0A1B8gaY7kcW52gr4uRjfJ-TmafuJr6To',
        'gid': '0'
    }
}
_gviz_metadata_lock = threading.Lock()

def get_gviz_metadata(fy):
    global _gviz_metadata
    if fy in _gviz_metadata:
        return _gviz_metadata[fy]
    
    with _gviz_metadata_lock:
        if fy in _gviz_metadata:
            return _gviz_metadata[fy]
            
        fy_urls = load_fy_settings()
        web_app_url = fy_urls.get(fy)
        if web_app_url and str(web_app_url).strip():
            try:
                sn_url = f"{str(web_app_url).strip()}?action=getSheetNames"
                r = requests.get(sn_url, timeout=30)
                if r.status_code == 200 and r.json().get("success"):
                    r_json = r.json()
                    sheets_info = r_json.get("sheets", [])
                    if sheets_info:
                        meta = {
                            'spreadsheet_id': r_json.get("spreadsheetId"),
                            'gid': str(sheets_info[0].get("gid", "0"))
                        }
                        _gviz_metadata[fy] = meta
                        return meta
            except Exception as e:
                print(f"[GVIZ METADATA ERROR] Failed to fetch metadata for {fy}: {e}", flush=True)
    return None

def query_gviz_lookup(fy, keys, is_sale=True):
    import urllib.parse
    import csv
    import io
    
    meta = get_gviz_metadata(fy)
    if not meta:
        return {}
        
    spreadsheet_id = meta.get('spreadsheet_id')
    gid = meta.get('gid')
    if not spreadsheet_id or not gid:
        return {}
        
    mapping = {}
    headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}
    
    # E is Seller Name, AA is SALE UNIQUE ID, AB is Quantity, AC is Rate, AL is State
    # AP is Seller Name, BH is PURCHASE UNIQUE ID, BI is Quantity, BJ is Rate
    select_cols = "E, AA, AB, AC, AL" if is_sale else "AP, BH, BI, BJ"
    
    query = f"SELECT {select_cols}"
    encoded_query = urllib.parse.quote(query)
    
    gviz_url = f"https://docs.google.com/spreadsheets/d/{spreadsheet_id}/gviz/tq?tqx=out:csv&gid={gid}&tq={encoded_query}"
    try:
        print(f"[GVIZ LOOKUP] Downloading columns for {fy}...", flush=True)
        res = requests.get(gviz_url, headers=headers, timeout=90)
        if res.status_code == 200:
            csv_data = res.text
            reader = csv.reader(io.StringIO(csv_data))
            rows = list(reader)
            
            norm_search_keys = {str(k).strip().upper(): k for k in keys if k}
            
            if len(rows) > 1:
                for row_idx, row in enumerate(rows):
                    if row_idx == 0:
                        continue # skip header
                    if is_sale:
                        if len(row) >= 5:
                            seller, key_val, qty, rate, state = row[0], row[1], row[2], row[3], row[4]
                            norm_key = key_val.strip().upper()
                            if norm_key in norm_search_keys:
                                orig_key = norm_search_keys[norm_key]
                                mapping[orig_key] = {
                                    "qty": float(qty) if qty else 0.0,
                                    "rate": float(rate) if rate else 0.0,
                                    "state": state,
                                    "sellerName": seller
                                }
                    else:
                        if len(row) >= 4:
                            seller, key_val, qty, rate = row[0], row[1], row[2], row[3]
                            norm_key = key_val.strip().upper()
                            if norm_key in norm_search_keys:
                                orig_key = norm_search_keys[norm_key]
                                mapping[orig_key] = {
                                    "qty": float(qty) if qty else 0.0,
                                    "rate": float(rate) if rate else 0.0,
                                    "state": "",
                                    "sellerName": seller
                                }
    except Exception as e:
        print(f"[GVIZ LOOKUP ERROR] Failed querying {fy}: {e}", flush=True)
        
    return mapping

# ─── TURSO CLOUD LOOKUP (5GB CAPACITY, ULTRA-FAST libSQL SQLite) ────────
import turso_client

CACHE_SESSION_FILE = os.path.join(DATA_DIR, 'supabase_session.json')
CACHE_TTL_SECONDS = 9 * 3600  # 9 Hours Working Cache TTL

_supabase_sync_status = {
    "status": "idle",
    "message": "Ready",
    "percent": 0,
    "sale_synced": 0,
    "purchase_synced": 0
}

# Ensure Turso tables exist on startup
try:
    turso_client.ensure_tables()
except Exception as _e:
    print(f"[TURSO STARTUP WARN]: {_e}", flush=True)

def get_supabase_session():
    return turso_client.get_turso_session(CACHE_SESSION_FILE)

def save_supabase_session(data):
    turso_client.save_turso_session(data, CACHE_SESSION_FILE)

def nill_supabase_tables():
    """Deletes all rows in sale_cache and purchase_cache, resetting Turso database to 0 (Nill). Sheet details remain preserved in sheet_details_cache."""
    return turso_client.nill_turso_tables(CACHE_SESSION_FILE)

def _supabase_ttl_auto_cleaner():
    """Persistent mode active: 9-hour auto-cleaner disabled.
    Month-end table reset is handled via the standalone Google Apps Script Master Trigger."""
    pass

def get_supabase_live_counts():
    return turso_client.get_turso_live_counts()

def sync_selected_sheets_worker(selected_sheets, clear_first=False, force_full=False):
    global _supabase_sync_status
    import csv, io, urllib.parse
    from concurrent.futures import ThreadPoolExecutor, as_completed
    import threading, gc
    
    _supabase_sync_status = {
        "status": "running",
        "message": "Initializing sync...",
        "percent": 10,
        "sale_synced": 0,
        "purchase_synced": 0
    }
    
    if clear_first:
        _supabase_sync_status["message"] = "Clearing previous database (Nill)..."
        print("[TURSO SYNC] Clearing previous cache tables before sync...", flush=True)
        nill_supabase_tables()
        
    total_sale_all = 0
    total_purchase_all = 0
    total_skipped_all = 0
    num_sheets = max(1, len(selected_sheets))
    print(f"[TURSO SYNC] Starting diff-based sync to Turso for {num_sheets} sheet(s): {selected_sheets} (force_full={force_full})", flush=True)

    def _filter_diff_slice(rows, existing_hashes, seen_keys, is_sale, track_seen):
        """Return only new or modified rows based on CRC32 fingerprint."""
        if not rows:
            return [], 0
        filtered = []
        skipped = 0
        for row in rows:
            k = str(row.get("key") or "").strip().upper()
            if not k:
                continue
            if track_seen:
                seen_keys.add(k)
            fp = turso_client.compute_row_fingerprint(row, is_sale=is_sale)
            if existing_hashes.get(k) != fp:
                existing_hashes[k] = fp
                filtered.append(row)
            else:
                skipped += 1
        return filtered, skipped
    
    for s_idx, target in enumerate(selected_sheets):
        sheet_base_pct = int((s_idx / num_sheets) * 90)
        sheet_span = int(90 / num_sheets)

        existing_s_hashes = {}
        existing_p_hashes = {}
        initial_s_keys = set()
        initial_p_keys = set()
        if not clear_first:
            _supabase_sync_status["message"] = f"Checking existing Turso cache for '{target}'..."
            _supabase_sync_status["percent"] = max(10, sheet_base_pct + 2)
            try:
                existing_s_hashes = turso_client.fetch_existing_sheet_hashes(target, is_sale=True)
                existing_p_hashes = turso_client.fetch_existing_sheet_hashes(target, is_sale=False)
                if force_full:
                    initial_s_keys = set(existing_s_hashes.keys())
                    initial_p_keys = set(existing_p_hashes.keys())
                print(f"[TURSO DIFF] [{target}] Loaded {len(existing_s_hashes):,} sale & {len(existing_p_hashes):,} purchase fingerprints from Turso.", flush=True)
            except Exception as diff_err:
                print(f"[TURSO DIFF WARN] [{target}] Could not fetch existing hashes, falling back to full upsert: {diff_err}", flush=True)
                existing_s_hashes = {}
                existing_p_hashes = {}

        seen_s_keys = set()
        seen_p_keys = set()
        track_seen = bool(force_full and not clear_first)

        _supabase_sync_status["message"] = f"Reading '{target}' from Google Sheets..."
        _supabase_sync_status["percent"] = max(10, sheet_base_pct + 5)
        print(f"[TURSO SYNC] [{target}] Streaming data to Turso (diff-only upsert, 0 downtime)...", flush=True)

        target_s_synced = 0
        target_p_synced = 0
        target_skipped = 0
        sync_lock = threading.Lock()

        def _upload_slice_to_turso(sale_slice, purch_slice, pct_now):
            nonlocal target_s_synced, target_p_synced, target_skipped, total_sale_all, total_purchase_all, total_skipped_all
            diff_sale, s_skip = _filter_diff_slice(sale_slice, existing_s_hashes, seen_s_keys, True, track_seen)
            diff_purch, p_skip = _filter_diff_slice(purch_slice, existing_p_hashes, seen_p_keys, False, track_seen)
            slice_skipped = s_skip + p_skip

            if not diff_sale and not diff_purch:
                with sync_lock:
                    target_skipped += slice_skipped
                    total_skipped_all += slice_skipped
                    _supabase_sync_status["percent"] = pct_now
                    _supabase_sync_status["message"] = (
                        f"Scanning '{target}' | New/Updated: {target_s_synced:,}S, {target_p_synced:,}P | "
                        f"Unchanged skipped: {target_skipped:,} ({pct_now}%)"
                    )
                return

            PIPELINE_CHUNK = 5000
            s_chunks = [diff_sale[i:i + PIPELINE_CHUNK] for i in range(0, len(diff_sale), PIPELINE_CHUNK)]
            p_chunks = [diff_purch[i:i + PIPELINE_CHUNK] for i in range(0, len(diff_purch), PIPELINE_CHUNK)]

            tasks = []
            max_chunks = max(len(s_chunks), len(p_chunks))
            for idx in range(max_chunks):
                if idx < len(s_chunks):
                    tasks.append(("sale_cache", s_chunks[idx], True))
                if idx < len(p_chunks):
                    tasks.append(("purchase_cache", p_chunks[idx], False))

            with sync_lock:
                target_skipped += slice_skipped
                total_skipped_all += slice_skipped

            def _worker(table_name, chunk_data, is_sale):
                nonlocal target_s_synced, target_p_synced, total_sale_all, total_purchase_all
                turso_client.batch_insert_turso(table_name, chunk_data, chunk_size=2500, pipeline_batch=5000)
                chunk_len = len(chunk_data)
                with sync_lock:
                    if is_sale:
                        total_sale_all += chunk_len
                        target_s_synced += chunk_len
                    else:
                        total_purchase_all += chunk_len
                        target_p_synced += chunk_len
                    _supabase_sync_status["percent"] = pct_now
                    _supabase_sync_status["sale_synced"] = total_sale_all
                    _supabase_sync_status["purchase_synced"] = total_purchase_all
                    _supabase_sync_status["message"] = (
                        f"Saving '{target}' | Sales: {target_s_synced:,} | Purchases: {target_p_synced:,} "
                        f"| Skipped: {target_skipped:,} ({pct_now}%)"
                    )

            with ThreadPoolExecutor(max_workers=4) as executor:
                futures = [executor.submit(_worker, tbl, chk, is_s) for tbl, chk, is_s in tasks]
                for fut in as_completed(futures):
                    try:
                        fut.result()
                    except Exception as ex:
                        print(f"[TURSO CHUNK ERROR] {target}: {ex}", flush=True)

        direct_streamed = False
        # 1. Direct Google Sheets API v4 (9-column 15,000-row streaming slices, ~5MB RAM!)
        try:
            from sheets_direct_sync import (
                is_direct_sync_available,
                get_spreadsheet_id_for_target,
                iter_sheet_sales_and_purchases_direct_chunked
            )
            if is_direct_sync_available():
                direct_sid = get_spreadsheet_id_for_target(target)
                if direct_sid:
                    print(f"[TURSO SYNC] [{target}] Streaming 9 cols via Direct API v4 (SSID: {direct_sid})...", flush=True)
                    for sale_slice, purch_slice, cur_end, total_grid in iter_sheet_sales_and_purchases_direct_chunked(
                        direct_sid, target, row_batch_size=15000
                    ):
                        direct_streamed = True
                        pct_now = min(98, max(12, sheet_base_pct + int((cur_end / max(1, total_grid)) * sheet_span)))
                        _upload_slice_to_turso(sale_slice, purch_slice, pct_now)
                        del sale_slice, purch_slice
                        gc.collect()
        except Exception as direct_err:
            print(f"[TURSO SYNC] [{target}] Direct streaming error: {direct_err}. Trying GViz fallback...", flush=True)

        # 2. GViz Streaming Fallback (line-by-line stream, flushes every 10,000 rows)
        if not direct_streamed:
            meta = get_gviz_metadata(target)
            if meta:
                ss_id = meta.get("spreadsheet_id")
                gid = meta.get("gid", "0")

                def _stream_gviz_to_turso(q_str, is_sale):
                    gviz_url = f"https://docs.google.com/spreadsheets/d/{ss_id}/gviz/tq?tqx=out:csv&gid={gid}&tq={urllib.parse.quote(q_str)}"
                    buf = []
                    header_seen = False
                    with requests.get(gviz_url, timeout=60, stream=True) as resp:
                        if resp.status_code != 200:
                            return
                        line_iter = (ln for ln in resp.iter_lines(decode_unicode=True) if ln is not None)
                        for r in csv.reader(line_iter):
                            if not header_seen:
                                header_seen = True
                                continue
                            if is_sale:
                                if len(r) < 5: continue
                                k = str(r[1]).strip().upper()
                                if not k: continue
                                try: qty = float(str(r[2]).replace(',', '').strip()) if r[2] else 0.0
                                except ValueError: qty = 0.0
                                try: rate = float(str(r[3]).replace(',', '').strip()) if r[3] else 0.0
                                except ValueError: rate = 0.0
                                buf.append({
                                    "key": k,
                                    "seller_name": str(r[0]).strip()[:150],
                                    "qty": qty,
                                    "rate": rate,
                                    "state": str(r[4]).strip()[:50],
                                    "sheet_name": target
                                })
                            else:
                                if len(r) < 4: continue
                                pk = str(r[1]).strip().upper()
                                if not pk: continue
                                try: pqty = float(str(r[2]).replace(',', '').strip()) if r[2] else 0.0
                                except ValueError: pqty = 0.0
                                try: prate = float(str(r[3]).replace(',', '').strip()) if r[3] else 0.0
                                except ValueError: prate = 0.0
                                buf.append({
                                    "key": pk,
                                    "seller_name": str(r[0]).strip()[:150],
                                    "qty": pqty,
                                    "rate": prate,
                                    "sheet_name": target
                                })
                            if len(buf) >= 10000:
                                pct_now = min(98, max(15, sheet_base_pct + int(sheet_span * 0.5)))
                                _upload_slice_to_turso(buf if is_sale else [], [] if is_sale else buf, pct_now)
                                buf.clear()
                                gc.collect()
                    if buf:
                        pct_now = min(98, max(20, sheet_base_pct + int(sheet_span * 0.9)))
                        _upload_slice_to_turso(buf if is_sale else [], [] if is_sale else buf, pct_now)
                        buf.clear()
                        gc.collect()

                try:
                    _stream_gviz_to_turso("SELECT E, AA, AB, AC, AL", True)
                except Exception as err:
                    print(f"[SYNC SALE ERROR] {target}: {err}", flush=True)
                try:
                    _stream_gviz_to_turso("SELECT AP, BH, BI, BJ WHERE BH IS NOT NULL", False)
                except Exception as p_err:
                    print(f"[SYNC PURCH ERROR] {target}: {p_err}", flush=True)

        # In Full Check mode, remove only keys deleted from the Google Sheet (only if sheet actually yielded rows)
        if track_seen and (seen_s_keys or seen_p_keys):
            stale_s = initial_s_keys - seen_s_keys if seen_s_keys else set()
            stale_p = initial_p_keys - seen_p_keys if seen_p_keys else set()
            if stale_s:
                _supabase_sync_status["message"] = f"Removing {len(stale_s):,} deleted sale keys for '{target}'..."
                turso_client.delete_stale_keys_from_turso("sale_cache", stale_s)
            if stale_p:
                _supabase_sync_status["message"] = f"Removing {len(stale_p):,} deleted purchase keys for '{target}'..."
                turso_client.delete_stale_keys_from_turso("purchase_cache", stale_p)
            if stale_s or stale_p:
                print(f"[TURSO FULL CHECK] [{target}] Removed {len(stale_s):,} deleted sales & {len(stale_p):,} deleted purchases.", flush=True)

        if target_s_synced == 0 and target_p_synced == 0 and target_skipped == 0:
            print(f"[TURSO SYNC] [{target}] [WARN] No data rows could be retrieved from sheet! Check permissions.", flush=True)

        del existing_s_hashes, existing_p_hashes, initial_s_keys, initial_p_keys, seen_s_keys, seen_p_keys
        gc.collect()

    # Automatically query and preserve all currently active sheets in database
    active_sheets_set = set(selected_sheets)
    try:
        res_distinct = turso_client.execute_pipeline([{"sql": "SELECT DISTINCT sheet_name FROM sale_cache"}])
        if res_distinct:
            rows_distinct = turso_client.parse_turso_rows(res_distinct[0])
            for rd in rows_distinct:
                if rd.get("sheet_name"):
                    active_sheets_set.add(rd["sheet_name"])
    except Exception as ex_act:
        print(f"[TURSO ACTIVE SHEETS ERR]: {ex_act}", flush=True)

    save_supabase_session({
        "synced_at": time.time(),
        "active_sheets": sorted(list(active_sheets_set))
    })
    
    if total_skipped_all > 0:
        done_msg = (
            f"Synced {total_sale_all:,} new/updated sales & {total_purchase_all:,} purchases to Turso "
            f"({total_skipped_all:,} unchanged skipped)!"
        )
    else:
        done_msg = f"Successfully loaded {total_sale_all:,} sale & {total_purchase_all:,} purchase records to Turso!"

    _supabase_sync_status = {
        "status": "success",
        "message": done_msg,
        "percent": 100,
        "sale_synced": total_sale_all,
        "purchase_synced": total_purchase_all
    }
    print(f"[TURSO SYNC COMPLETE] {done_msg}", flush=True)

@app.route('/api/supabase-cache-status', methods=['GET', 'OPTIONS'])
@app.route('/api/turso-cache-status', methods=['GET', 'OPTIONS'])
def supabase_cache_status():
    if request.method == 'OPTIONS':
        res = jsonify({"status": "Success"})
        res.headers.add("Access-Control-Allow-Origin", "*")
        res.headers.add("Access-Control-Allow-Headers", "Content-Type")
        res.headers.add("Access-Control-Allow-Methods", "GET, OPTIONS")
        return res
        
    urls, sheet_urls = load_fy_all_settings()
    available_sheets = list(urls.keys())
    session = get_supabase_session()
    synced_at = session.get("synced_at", 0)
    active_sheets = list(session.get("active_sheets", []))
    now = time.time()
    
    sale_count, purchase_count = get_supabase_live_counts()

    # If active_sheets is empty but records exist in Turso, auto-detect sheet names from sale_cache
    if (sale_count > 0 or purchase_count > 0) and not active_sheets:
        try:
            results = turso_client.execute_pipeline([{
                "sql": "SELECT DISTINCT sheet_name FROM sale_cache LIMIT 50"
            }], timeout=5)
            if results:
                rows = turso_client.parse_turso_rows(results[0])
                raw_names = set(x.get('sheet_name', '') for x in rows if x.get('sheet_name'))
                detected = []
                for sh in raw_names:
                    matched = False
                    for avail in available_sheets:
                        if avail in sh and avail not in detected:
                            detected.append(avail)
                            matched = True
                    if not matched and sh and sh not in detected:
                        detected.append(sh)
                if detected:
                    active_sheets = detected
        except Exception as e:
            print(f"[ACTIVE SHEETS DETECT ERR]: {e}", flush=True)

    # In persistent mode, data does not expire after 9 hours.
    # It remains active until manually cleared or auto-reset at month-end.
    is_expired = False
    expires_in = 0
    if sale_count == 0 and purchase_count == 0:
        is_expired = True
        active_sheets = []
        
    platform_usage = {}
    try:
        from turso_client import get_platform_usage
        platform_usage = get_platform_usage()
    except Exception as u_err:
        print(f"[TURSO USAGE FETCH ERR]: {u_err}", flush=True)

    res_data = {
        "status": "Success",
        "available_sheets": available_sheets,
        "active_sheets": active_sheets,
        "sale_count": sale_count,
        "purchase_count": purchase_count,
        "synced_at": synced_at,
        "expires_in_seconds": 0,
        "is_expired": is_expired,
        "mode": "persistent",
        "ttl_hours": "Month-End",
        "engine": "Turso (libSQL SQLite Cloud 5GB)",
        "platform_usage": platform_usage
    }
    resp = jsonify(res_data)
    resp.headers.add("Access-Control-Allow-Origin", "*")
    return resp

@app.route('/api/turso-usage', methods=['GET', 'OPTIONS'])
def turso_usage_endpoint():
    if request.method == 'OPTIONS':
        res = jsonify({"status": "Success"})
        res.headers.add("Access-Control-Allow-Origin", "*")
        res.headers.add("Access-Control-Allow-Headers", "Content-Type")
        res.headers.add("Access-Control-Allow-Methods", "GET, OPTIONS")
        return res
    force_refresh = request.args.get('refresh', 'false').lower() in ('true', '1')
    try:
        from turso_client import get_platform_usage
        usage = get_platform_usage(force_refresh=force_refresh)
        resp = jsonify(usage)
    except Exception as e:
        resp = jsonify({"success": False, "error": str(e)})
    resp.headers.add("Access-Control-Allow-Origin", "*")
    return resp

@app.route('/api/nill-supabase-cache', methods=['POST', 'OPTIONS'])
@app.route('/api/nill-turso-cache', methods=['POST', 'OPTIONS'])
def nill_supabase_cache():
    if request.method == 'OPTIONS':
        res = jsonify({"status": "Success"})
        res.headers.add("Access-Control-Allow-Origin", "*")
        res.headers.add("Access-Control-Allow-Headers", "Content-Type")
        res.headers.add("Access-Control-Allow-Methods", "POST, OPTIONS")
        return res
        
    ok = nill_supabase_tables()
    resp = jsonify({
        "status": "Success" if ok else "Error",
        "message": "Turso database cache successfully cleared (Nill)!" if ok else "Failed to clear database"
    })
    resp.headers.add("Access-Control-Allow-Origin", "*")
    return resp

@app.route('/api/sync-supabase-cache', methods=['POST', 'OPTIONS'])
@app.route('/api/sync-turso-cache', methods=['POST', 'OPTIONS'])
def sync_supabase_cache():
    if request.method == 'OPTIONS':
        res = jsonify({"status": "Success"})
        res.headers.add("Access-Control-Allow-Origin", "*")
        res.headers.add("Access-Control-Allow-Headers", "Content-Type")
        res.headers.add("Access-Control-Allow-Methods", "POST, OPTIONS")
        return res
        
    req_data = request.get_json(force=True, silent=True) or {}
    selected_sheets = req_data.get("sheets", [])
    clear_first = bool(req_data.get("clear_first", False))
    force_full = bool(req_data.get("force_full", False))
    
    if not selected_sheets:
        resp = jsonify({"status": "Error", "message": "No sheets selected"})
        resp.headers.add("Access-Control-Allow-Origin", "*")
        return resp, 400
        
    threading.Thread(target=sync_selected_sheets_worker, args=(selected_sheets, clear_first, force_full)).start()
    
    resp = jsonify({
        "status": "Success",
        "message": f"Sync started for sheets: {', '.join(selected_sheets)}"
    })
    resp.headers.add("Access-Control-Allow-Origin", "*")
    return resp

@app.route('/api/supabase-sync-progress', methods=['GET', 'OPTIONS'])
@app.route('/api/turso-sync-progress', methods=['GET', 'OPTIONS'])
def supabase_sync_progress():
    if request.method == 'OPTIONS':
        res = jsonify({"status": "Success"})
        res.headers.add("Access-Control-Allow-Origin", "*")
        res.headers.add("Access-Control-Allow-Headers", "Content-Type")
        res.headers.add("Access-Control-Allow-Methods", "GET, OPTIONS")
        return res
    resp = jsonify(_supabase_sync_status)
    resp.headers.add("Access-Control-Allow-Origin", "*")
    return resp

def query_supabase_lookup(keys, is_sale=True):
    """Query keys from Turso libSQL cache in ultra-fast batches (~0MB RAM)."""
    if not keys:
        return {}
    return turso_client.query_turso_lookup(keys, is_sale=is_sale)

@app.route('/api/lookup-sale-quantities', methods=['POST', 'OPTIONS'])
def lookup_sale_quantities():
    if request.method == 'OPTIONS':
        response = jsonify({"status": "Success"})
        response.headers.add("Access-Control-Allow-Origin", "*")
        response.headers.add("Access-Control-Allow-Headers", "Content-Type")
        response.headers.add("Access-Control-Allow-Methods", "POST, OPTIONS")
        return response

    global _last_user_activity
    try:
        _last_user_activity = time.time()
        
        print("[LOOKUP] Received lookup request!", flush=True)
        req_data = request.get_json(force=True, silent=True) or {}
        keys = req_data.get('keys', [])
        print(f"[LOOKUP] Keys count: {len(keys)}", flush=True)
        if not keys or not isinstance(keys, list):
            response = jsonify({"status": "Error", "message": "Invalid keys format"})
            response.headers.add("Access-Control-Allow-Origin", "*")
            return response, 400

        mapping = {}

        # 1. Search in local 'sale' table (active session uploaded data)
        try:
            conn = get_db_connection()
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            placeholders = ','.join(['?' for _ in keys])
            query = f"SELECT sale_unique_id, calc_qty, quantity, calc_cost, item_cost, state_code_short, warehouse_name FROM sale WHERE UPPER(sale_unique_id) IN ({placeholders})"
            cursor.execute(query, [str(k).strip().upper() for k in keys])
            sale_rows = [dict(r) for r in cursor.fetchall()]
            conn.close()
            
            for row in sale_rows:
                uid = row.get('sale_unique_id')
                if uid:
                    uid_str = str(uid).strip().upper()
                    for orig_key in keys:
                        if str(orig_key).strip().upper() == uid_str:
                            mapping[orig_key] = {
                                "qty": row.get('calc_qty', row.get('quantity', 0)),
                                "rate": row.get('calc_cost', row.get('item_cost', 0)),
                                "state": row.get('state_code_short', ''),
                                "sellerName": row.get('warehouse_name', '')
                            }
                            break
        except Exception as e:
            print(f"[LOOKUP] Local query error: {str(e)}", flush=True)

        # 2. Query unmapped keys from Supabase (Ultra-fast, indexed, low memory)
        unmapped_keys = [k for k in keys if k not in mapping or not (mapping[k].get('qty') or mapping[k].get('rate'))]
        if unmapped_keys:
            try:
                res_mapping = query_supabase_lookup(unmapped_keys, is_sale=True)
                for orig_key in unmapped_keys:
                    norm_k = str(orig_key).strip().upper()
                    if norm_k in res_mapping:
                        mapping[orig_key] = res_mapping[norm_k]
            except Exception as sb_err:
                print(f"[LOOKUP SUPABASE ERROR]: {sb_err}", flush=True)

        # 3. Fallback to Google Sheets only if any keys are STILL missing
        still_unmapped = [k for k in keys if k not in mapping or not (mapping[k].get('qty') or mapping[k].get('rate'))]
        if still_unmapped:
            fy_urls = load_fy_settings()
            
            # Group keys by targeted FY based on prefix
            keys_by_fy = {}
            for k in still_unmapped:
                k_upper = str(k).strip().upper()
                target_fy = None
                if "27" in k_upper[:10]:
                    target_fy = "2026-27"
                elif "26" in k_upper[:10]:
                    target_fy = "2025-26"
                
                if target_fy and target_fy in fy_urls and fy_urls[target_fy]:
                    keys_by_fy.setdefault(target_fy, []).append(k)
                else:
                    for fy in fy_urls:
                        keys_by_fy.setdefault(fy, []).append(k)

            for fy, fy_keys in keys_by_fy.items():
                if fy_keys:
                    try:
                        res_mapping = query_gviz_lookup(fy, fy_keys, is_sale=True)
                        for k, v in res_mapping.items():
                            norm_k = str(k).strip().upper()
                            for orig_key in keys:
                                if str(orig_key).strip().upper() == norm_k:
                                    mapping[orig_key] = v
                                    break
                    except Exception as fallback_err:
                        print(f"[LOOKUP DIRECT ERROR] Failed querying Web App for FY {fy}: {str(fallback_err)}", flush=True)

        print(f"[LOOKUP] Found {len(mapping)} matches out of {len(keys)} keys.", flush=True)
        response = jsonify({"status": "Success", "mapping": mapping})
        response.headers.add("Access-Control-Allow-Origin", "*")
        return response
    except Exception as e:
        traceback.print_exc()
        response = jsonify({"status": "Error", "message": str(e)})
        response.headers.add("Access-Control-Allow-Origin", "*")
        return response, 500



    # Auto-persist sheet_url in fy_settings if missing
    try:
        urls, current_sheet_urls = load_fy_all_settings()
        if fy not in current_sheet_urls or current_sheet_urls[fy] != sheet_url:
            current_sheet_urls[fy] = sheet_url
            save_fy_settings_file(urls, current_sheet_urls)
    except Exception:
        pass

    headers_req = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}

    # Handle action: getMetadata
    if action == 'getMetadata':
        total_rows = 0
        try:
            count_url = f"https://docs.google.com/spreadsheets/d/{sid}/gviz/tq?tqx=out:csv&gid={gid}&tq=" + quote('select count(A)')
            r = requests.get(count_url, headers=headers_req, timeout=10)
            if r.status_code == 200:
                c_reader = list(csv.reader(io.StringIO(r.text)))
                if len(c_reader) > 1 and len(c_reader[1]) > 0:
                    total_rows = int(float(c_reader[1][0]))
        except Exception as ce:
            print(f"[VIEW SHEET META] Count query failed: {ce}", flush=True)

        sheets_list = []
        try:
            edit_url = f"https://docs.google.com/spreadsheets/d/{sid}/edit"
            res = requests.get(edit_url, headers=headers_req, timeout=10)
            if res.status_code == 200:
                html = res.text
                match = re.search(r'bootstrapData\s*=\s*({.+?});', html)
                if not match:
                    match = re.search(r'var\s+bootstrapData\s*=\s*({.+?});', html)
                if match:
                    bdata = json.loads(match.group(1))
                    topsnapshot = bdata.get('changes', {}).get('topsnapshot', [])
                    for item in topsnapshot:
                        if isinstance(item, list) and len(item) >= 2:
                            payload_str = item[1]
                            if isinstance(payload_str, str) and payload_str.startswith('['):
                                inner = json.loads(payload_str)
                                if isinstance(inner, list) and len(inner) >= 4:
                                    s_gid = str(inner[2])
                                    props_list = inner[3]
                                    if isinstance(props_list, list) and len(props_list) > 0:
                                        p_dict = props_list[0]
                                        if isinstance(p_dict, dict) and '1' in p_dict:
                                            tb = p_dict['1']
                                            if isinstance(tb, list) and len(tb) > 0 and len(tb[0]) >= 3:
                                                s_title = tb[0][2]
                                                sheets_list.append({"name": s_title, "gid": s_gid, "rows": total_rows})
        except Exception as se:
            print(f"[VIEW SHEET META] Sheet tabs extraction failed: {se}", flush=True)

        if not sheets_list:
            sheets_list = [{"name": f"Sheet FY {fy}", "gid": gid or "0", "rows": total_rows}]

        response = jsonify({
            'success': True,
            'spreadsheetId': sid,
            'sheets': sheets_list,
            'totalRows': total_rows
        })
        response.headers.add("Access-Control-Allow-Origin", "*")
        return response

    # Handle action: getData
    if action == 'getData':
        try:
            from_row = int(args.get('fromRow') or data.get('fromRow') or 1)
            to_row = int(args.get('toRow') or data.get('toRow') or 52)

            csv_url = f"https://docs.google.com/spreadsheets/d/{sid}/gviz/tq?tqx=out:csv&gid={gid}&range=A{from_row}:ZZ{to_row}"
            r = requests.get(csv_url, headers=headers_req, timeout=12)
            if r.status_code != 200:
                response = jsonify({'success': False, 'error': f'Google Sheets returned HTTP {r.status_code}'})
                response.headers.add("Access-Control-Allow-Origin", "*")
                return response, 500

            parsed = list(csv.reader(io.StringIO(r.text)))
            if not parsed:
                response = jsonify({'success': True, 'headers': [], 'data': [], 'totalRows': 0})
                response.headers.add("Access-Control-Allow-Origin", "*")
                return response

            headers = []
            data_rows = []

            if from_row == 1:
                headers = parsed[0]
                data_rows = parsed[1:]
            else:
                data_rows = parsed
                try:
                    h_url = f"https://docs.google.com/spreadsheets/d/{sid}/gviz/tq?tqx=out:csv&gid={gid}&range=A1:ZZ1"
                    hr = requests.get(h_url, headers=headers_req, timeout=8)
                    if hr.status_code == 200:
                        h_parsed = list(csv.reader(io.StringIO(hr.text)))
                        if h_parsed:
                            headers = h_parsed[0]
                except Exception:
                    pass

            num_cols = len(headers) if headers else (len(data_rows[0]) if data_rows else 0)
            if num_cols > 0:
                for row_item in data_rows:
                    if len(row_item) < num_cols:
                        row_item.extend([''] * (num_cols - len(row_item)))

            total_rows = int(args.get('totalRows') or data.get('totalRows') or 0)
            if total_rows <= 0:
                try:
                    count_url = f"https://docs.google.com/spreadsheets/d/{sid}/gviz/tq?tqx=out:csv&gid={gid}&tq=" + quote('select count(A)')
                    cr = requests.get(count_url, headers=headers_req, timeout=6)
                    if cr.status_code == 200:
                        c_reader = list(csv.reader(io.StringIO(cr.text)))
                        if len(c_reader) > 1 and len(c_reader[1]) > 0:
                            total_rows = int(float(c_reader[1][0]))
                except Exception:
                    total_rows = len(data_rows)

            response = jsonify({
                'success': True,
                'headers': [headers] if headers else [],
                'data': data_rows,
                'totalRows': total_rows
            })
            response.headers.add("Access-Control-Allow-Origin", "*")
            return response
        except Exception as de:
            traceback.print_exc()
            response = jsonify({'success': False, 'error': str(de)})
            response.headers.add("Access-Control-Allow-Origin", "*")
            return response, 500

    # Handle action: search
    if action == 'search':
        try:
            if not query:
                response = jsonify({'success': True, 'headers': [], 'data': [], 'totalMatches': 0})
                response.headers.add("Access-Control-Allow-Origin", "*")
                return response

            csv_url = f"https://docs.google.com/spreadsheets/d/{sid}/gviz/tq?tqx=out:csv&gid={gid}&range=A1:ZZ5000"
            r = requests.get(csv_url, headers=headers_req, timeout=15)
            if r.status_code != 200:
                response = jsonify({'success': False, 'error': f'Google Sheets returned HTTP {r.status_code}'})
                response.headers.add("Access-Control-Allow-Origin", "*")
                return response, 500

            parsed = list(csv.reader(io.StringIO(r.text)))
            if not parsed:
                response = jsonify({'success': True, 'headers': [], 'data': [], 'totalMatches': 0})
                response.headers.add("Access-Control-Allow-Origin", "*")
                return response

            headers = parsed[0]
            q_lower = query.lower()
            matched = []
            for r_item in parsed[1:]:
                if any(q_lower in str(cell).lower() for cell in r_item):
                    if len(r_item) < len(headers):
                        r_item.extend([''] * (len(headers) - len(r_item)))
                    matched.append(r_item)
                    if len(matched) >= 200:
                        break

            response = jsonify({
                'success': True,
                'headers': [headers],
                'data': matched,
                'totalMatches': len(matched),
                'limited': len(matched) >= 200
            })
            response.headers.add("Access-Control-Allow-Origin", "*")
            return response
        except Exception as se:
            response = jsonify({'success': False, 'error': str(se)})
            response.headers.add("Access-Control-Allow-Origin", "*")
            return response, 500

    response = jsonify({'success': False, 'error': f'Unknown action {action}'})
    response.headers.add("Access-Control-Allow-Origin", "*")
    return response, 400
@app.route('/api/force-refresh-cache', methods=['POST', 'GET', 'OPTIONS'])
def force_refresh_cache():
    if request.method == 'OPTIONS':
        response = jsonify({"status": "Success"})
        response.headers.add("Access-Control-Allow-Origin", "*")
        response.headers.add("Access-Control-Allow-Headers", "Content-Type")
        response.headers.add("Access-Control-Allow-Methods", "POST, GET, OPTIONS")
        return response

    global _is_cache_loading
    if _is_cache_loading:
        response = jsonify({
            "status": "Success",
            "message": "Cache refresh is already in progress. Please wait."
        })
        response.headers.add("Access-Control-Allow-Origin", "*")
        return response

    try:
        print("[FORCE REFRESH] Clearing old negative cache and re-fetching fresh data from Google Sheets...", flush=True)
        try:
            conn = sqlite3.connect(_CACHE_DB_PATH)
            conn.execute("DELETE FROM sale_cache WHERE sheet_name IN ('NOT_FOUND', 'unmapped')")
            conn.execute("DELETE FROM purchase_cache WHERE sheet_name IN ('NOT_FOUND', 'unmapped')")
            conn.commit()
            conn.close()
        except Exception as e:
            print(f"[FORCE REFRESH] Error clearing old cache: {str(e)}", flush=True)

        # Run synchronously since it has been optimized to complete in a few seconds
        _load_cache_safely(force_sync=True)
        
        count = 0
        try:
            conn = sqlite3.connect(_CACHE_DB_PATH)
            count = conn.execute("SELECT COUNT(*) FROM sale_cache WHERE sheet_name NOT IN ('NOT_FOUND', 'unmapped')").fetchone()[0]
            conn.close()
        except Exception as c_err:
            pass

        _last_user_activity = time.time()
        response = jsonify({
            "status": "Success",
            "message": f"Fresh Sale & Purchase data synced successfully ({count:,} records loaded).",
            "count": count
        })
        response.headers.add("Access-Control-Allow-Origin", "*")
        return response
    except Exception as err:
        traceback.print_exc()
        response = jsonify({"status": "Error", "message": str(err)})
        response.headers.add("Access-Control-Allow-Origin", "*")
        return response, 500


@app.route('/api/sync-progress', methods=['GET', 'OPTIONS'])
def sync_progress():
    if request.method == 'OPTIONS':
        response = jsonify({"status": "Success"})
        response.headers.add("Access-Control-Allow-Origin", "*")
        return response
    response = jsonify(_sync_progress)
    response.headers.add("Access-Control-Allow-Origin", "*")
    return response


@app.route('/api/view-cache', methods=['GET', 'OPTIONS'])
def view_cache():
    if request.method == 'OPTIONS':
        response = jsonify({"status": "Success"})
        response.headers.add("Access-Control-Allow-Origin", "*")
        return response

    sale_count = 0
    purchase_count = 0
    sample_sales = []

    try:
        conn = get_cache_db_connection()
        sale_count = conn.execute("SELECT COUNT(*) FROM sale_cache WHERE sheet_name NOT IN ('NOT_FOUND', 'unmapped')").fetchone()[0]
        purchase_count = conn.execute("SELECT COUNT(*) FROM purchase_cache WHERE sheet_name NOT IN ('NOT_FOUND', 'unmapped')").fetchone()[0]
        
        sample_rows = conn.execute("SELECT key, qty, rate, state, seller_name FROM sale_cache WHERE sheet_name NOT IN ('NOT_FOUND', 'unmapped') LIMIT 5").fetchall()
        for r in sample_rows:
            sample_sales.append({"key": r[0], "qty": r[1], "rate": r[2], "state": r[3], "sellerName": r[4]})
        conn.close()
    except Exception as e:
        print("[VIEW CACHE ERROR]", str(e))

    idle_mins = round((time.time() - _last_user_activity) / 60, 1)

    response = jsonify({
        "status": "Success",
        "saleRecords": sale_count,
        "purchaseRecords": purchase_count,
        "totalRecords": sale_count + purchase_count,
        "idleMinutes": idle_mins,
        "autoCleanupPolicy": "Removes temporary unmapped data after 3 hours inactivity",
        "sampleSales": sample_sales
    })
    response.headers.add("Access-Control-Allow-Origin", "*")
    return response


@app.route('/api/lookup-purchase-quantities', methods=['POST', 'OPTIONS'])
def lookup_purchase_quantities():
    if request.method == 'OPTIONS':
        response = jsonify({"status": "Success"})
        response.headers.add("Access-Control-Allow-Origin", "*")
        response.headers.add("Access-Control-Allow-Headers", "Content-Type")
        response.headers.add("Access-Control-Allow-Methods", "POST, OPTIONS")
        return response

    try:
        print("[LOOKUP PURCHASE] Received lookup request!", flush=True)
        req_data = request.get_json(force=True, silent=True) or {}
        keys = req_data.get('keys', [])
        print(f"[LOOKUP PURCHASE] Keys count: {len(keys)}", flush=True)
        if not keys or not isinstance(keys, list):
            response = jsonify({"status": "Error", "message": "Invalid keys format"})
            response.headers.add("Access-Control-Allow-Origin", "*")
            return response, 400

        mapping = {}

        # 1. Search in local 'purchase' table (active session uploaded data)
        try:
            conn = get_db_connection()
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            placeholders = ','.join(['?' for _ in keys])
            query = f"SELECT purchase_unique_id, calc_qty, quantity, calc_cost, item_cost, warehouse_name FROM purchase WHERE UPPER(purchase_unique_id) IN ({placeholders})"
            cursor.execute(query, [str(k).strip().upper() for k in keys])
            purchase_rows = [dict(r) for r in cursor.fetchall()]
            conn.close()
            
            for row in purchase_rows:
                uid = row.get('purchase_unique_id')
                if uid:
                    uid_str = str(uid).strip().upper()
                    for orig_key in keys:
                        if str(orig_key).strip().upper() == uid_str:
                            mapping[orig_key] = {
                                "qty": row.get('calc_qty', row.get('quantity', 0)),
                                "rate": row.get('calc_cost', row.get('item_cost', 0)),
                                "state": "",
                                "sellerName": row.get('warehouse_name', '')
                            }
                            break
        except Exception as e:
            print(f"[LOOKUP PURCHASE] Local query error: {str(e)}", flush=True)

        # 2. Query unmapped keys from Supabase (Ultra-fast, indexed, low memory)
        unmapped_keys = [k for k in keys if k not in mapping or not (mapping[k].get('qty') or mapping[k].get('rate'))]
        if unmapped_keys:
            try:
                res_mapping = query_supabase_lookup(unmapped_keys, is_sale=False)
                for orig_key in unmapped_keys:
                    norm_k = str(orig_key).strip().upper()
                    if norm_k in res_mapping:
                        mapping[orig_key] = res_mapping[norm_k]
            except Exception as sb_err:
                print(f"[LOOKUP PURCHASE SUPABASE ERROR]: {sb_err}", flush=True)

        # 3. Fallback to Google Sheets only if any keys are STILL missing
        still_unmapped = [k for k in keys if k not in mapping or not (mapping[k].get('qty') or mapping[k].get('rate'))]
        if still_unmapped:
            fy_urls = load_fy_settings()
            
            # Group keys by targeted FY based on prefix
            keys_by_fy = {}
            for k in still_unmapped:
                k_upper = str(k).strip().upper()
                target_fy = None
                if "27" in k_upper[:10]:
                    target_fy = "2026-27"
                elif "26" in k_upper[:10]:
                    target_fy = "2025-26"
                
                if target_fy and target_fy in fy_urls and fy_urls[target_fy]:
                    keys_by_fy.setdefault(target_fy, []).append(k)
                else:
                    for fy in fy_urls:
                        keys_by_fy.setdefault(fy, []).append(k)

            for fy, fy_keys in keys_by_fy.items():
                if fy_keys:
                    try:
                        res_mapping = query_gviz_lookup(fy, fy_keys, is_sale=False)
                        for k, v in res_mapping.items():
                            norm_k = str(k).strip().upper()
                            for orig_key in keys:
                                if str(orig_key).strip().upper() == norm_k:
                                    mapping[orig_key] = v
                                    break
                    except Exception as fallback_err:
                        print(f"[LOOKUP PURCHASE DIRECT ERROR] Failed querying Web App for FY {fy}: {str(fallback_err)}", flush=True)

        print(f"[LOOKUP PURCHASE] Found {len(mapping)} matches out of {len(keys)} keys.", flush=True)
        response = jsonify({"status": "Success", "mapping": mapping})
        response.headers.add("Access-Control-Allow-Origin", "*")
        return response
    except Exception as e:
        traceback.print_exc()
        response = jsonify({"status": "Error", "message": str(e)})
        response.headers.add("Access-Control-Allow-Origin", "*")
        return response, 500



    # Auto-persist sheet_url in fy_settings if missing
    try:
        urls, current_sheet_urls = load_fy_all_settings()
        if fy not in current_sheet_urls or current_sheet_urls[fy] != sheet_url:
            current_sheet_urls[fy] = sheet_url
            save_fy_settings_file(urls, current_sheet_urls)
    except Exception:
        pass

    headers_req = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}

    # Handle action: getMetadata
    if action == 'getMetadata':
        total_rows = 0
        try:
            count_url = f"https://docs.google.com/spreadsheets/d/{sid}/gviz/tq?tqx=out:csv&gid={gid}&tq=" + quote('select count(A)')
            r = requests.get(count_url, headers=headers_req, timeout=10)
            if r.status_code == 200:
                c_reader = list(csv.reader(io.StringIO(r.text)))
                if len(c_reader) > 1 and len(c_reader[1]) > 0:
                    total_rows = int(float(c_reader[1][0]))
        except Exception as ce:
            print(f"[VIEW SHEET META] Count query failed: {ce}", flush=True)

        sheets_list = []
        try:
            edit_url = f"https://docs.google.com/spreadsheets/d/{sid}/edit"
            res = requests.get(edit_url, headers=headers_req, timeout=10)
            if res.status_code == 200:
                html = res.text
                match = re.search(r'bootstrapData\s*=\s*({.+?});', html)
                if not match:
                    match = re.search(r'var\s+bootstrapData\s*=\s*({.+?});', html)
                if match:
                    bdata = json.loads(match.group(1))
                    topsnapshot = bdata.get('changes', {}).get('topsnapshot', [])
                    for item in topsnapshot:
                        if isinstance(item, list) and len(item) >= 2:
                            payload_str = item[1]
                            if isinstance(payload_str, str) and payload_str.startswith('['):
                                inner = json.loads(payload_str)
                                if isinstance(inner, list) and len(inner) >= 4:
                                    s_gid = str(inner[2])
                                    props_list = inner[3]
                                    if isinstance(props_list, list) and len(props_list) > 0:
                                        p_dict = props_list[0]
                                        if isinstance(p_dict, dict) and '1' in p_dict:
                                            tb = p_dict['1']
                                            if isinstance(tb, list) and len(tb) > 0 and len(tb[0]) >= 3:
                                                s_title = tb[0][2]
                                                sheets_list.append({"name": s_title, "gid": s_gid, "rows": total_rows})
        except Exception as se:
            print(f"[VIEW SHEET META] Sheet tabs extraction failed: {se}", flush=True)

        if not sheets_list:
            sheets_list = [{"name": f"Sheet FY {fy}", "gid": gid or "0", "rows": total_rows}]

        response = jsonify({
            'success': True,
            'spreadsheetId': sid,
            'sheets': sheets_list,
            'totalRows': total_rows
        })
        response.headers.add("Access-Control-Allow-Origin", "*")
        return response

    # Handle action: getData
    if action == 'getData':
        try:
            from_row = int(args.get('fromRow') or data.get('fromRow') or 1)
            to_row = int(args.get('toRow') or data.get('toRow') or 52)

            csv_url = f"https://docs.google.com/spreadsheets/d/{sid}/gviz/tq?tqx=out:csv&gid={gid}&range=A{from_row}:ZZ{to_row}"
            r = requests.get(csv_url, headers=headers_req, timeout=12)
            if r.status_code != 200:
                response = jsonify({'success': False, 'error': f'Google Sheets returned HTTP {r.status_code}'})
                response.headers.add("Access-Control-Allow-Origin", "*")
                return response, 500

            parsed = list(csv.reader(io.StringIO(r.text)))
            if not parsed:
                response = jsonify({'success': True, 'headers': [], 'data': [], 'totalRows': 0})
                response.headers.add("Access-Control-Allow-Origin", "*")
                return response

            headers = []
            data_rows = []

            if from_row == 1:
                headers = parsed[0]
                data_rows = parsed[1:]
            else:
                data_rows = parsed
                try:
                    h_url = f"https://docs.google.com/spreadsheets/d/{sid}/gviz/tq?tqx=out:csv&gid={gid}&range=A1:ZZ1"
                    hr = requests.get(h_url, headers=headers_req, timeout=8)
                    if hr.status_code == 200:
                        h_parsed = list(csv.reader(io.StringIO(hr.text)))
                        if h_parsed:
                            headers = h_parsed[0]
                except Exception:
                    pass

            num_cols = len(headers) if headers else (len(data_rows[0]) if data_rows else 0)
            if num_cols > 0:
                for row_item in data_rows:
                    if len(row_item) < num_cols:
                        row_item.extend([''] * (num_cols - len(row_item)))

            total_rows = int(args.get('totalRows') or data.get('totalRows') or 0)
            if total_rows <= 0:
                try:
                    count_url = f"https://docs.google.com/spreadsheets/d/{sid}/gviz/tq?tqx=out:csv&gid={gid}&tq=" + quote('select count(A)')
                    cr = requests.get(count_url, headers=headers_req, timeout=6)
                    if cr.status_code == 200:
                        c_reader = list(csv.reader(io.StringIO(cr.text)))
                        if len(c_reader) > 1 and len(c_reader[1]) > 0:
                            total_rows = int(float(c_reader[1][0]))
                except Exception:
                    total_rows = len(data_rows)

            response = jsonify({
                'success': True,
                'headers': [headers] if headers else [],
                'data': data_rows,
                'totalRows': total_rows
            })
            response.headers.add("Access-Control-Allow-Origin", "*")
            return response
        except Exception as de:
            traceback.print_exc()
            response = jsonify({'success': False, 'error': str(de)})
            response.headers.add("Access-Control-Allow-Origin", "*")
            return response, 500

    # Handle action: search
    if action == 'search':
        try:
            if not query:
                response = jsonify({'success': True, 'headers': [], 'data': [], 'totalMatches': 0})
                response.headers.add("Access-Control-Allow-Origin", "*")
                return response

            csv_url = f"https://docs.google.com/spreadsheets/d/{sid}/gviz/tq?tqx=out:csv&gid={gid}&range=A1:ZZ5000"
            r = requests.get(csv_url, headers=headers_req, timeout=15)
            if r.status_code != 200:
                response = jsonify({'success': False, 'error': f'Google Sheets returned HTTP {r.status_code}'})
                response.headers.add("Access-Control-Allow-Origin", "*")
                return response, 500

            parsed = list(csv.reader(io.StringIO(r.text)))
            if not parsed:
                response = jsonify({'success': True, 'headers': [], 'data': [], 'totalMatches': 0})
                response.headers.add("Access-Control-Allow-Origin", "*")
                return response

            headers = parsed[0]
            q_lower = query.lower()
            matched = []
            for r_item in parsed[1:]:
                if any(q_lower in str(cell).lower() for cell in r_item):
                    if len(r_item) < len(headers):
                        r_item.extend([''] * (len(headers) - len(r_item)))
                    matched.append(r_item)
                    if len(matched) >= 200:
                        break

            response = jsonify({
                'success': True,
                'headers': [headers],
                'data': matched,
                'totalMatches': len(matched),
                'limited': len(matched) >= 200
            })
            response.headers.add("Access-Control-Allow-Origin", "*")
            return response
        except Exception as se:
            response = jsonify({'success': False, 'error': str(se)})
            response.headers.add("Access-Control-Allow-Origin", "*")
            return response, 500

    response = jsonify({'success': False, 'error': f'Unknown action {action}'})
    response.headers.add("Access-Control-Allow-Origin", "*")
    return response, 400

@app.route('/api/get-available-sheets', methods=['GET', 'OPTIONS'])
def get_available_sheets():
    if request.method == 'OPTIONS':
        response = jsonify({"status": "Success"})
        response.headers.add("Access-Control-Allow-Origin", "*")
        response.headers.add("Access-Control-Allow-Headers", "Content-Type")
        response.headers.add("Access-Control-Allow-Methods", "GET, OPTIONS")
        return response

    try:
        # Lazy start of background loader
        _init_cache_db()
        start_background_cache_loader()
        
        # Wait up to 10s if cache is loading
        if not _cache_loaded_event.is_set():
            _cache_loaded_event.wait(timeout=10)

        conn = sqlite3.connect(_CACHE_DB_PATH)
        cursor = conn.cursor()
        cursor.execute("SELECT DISTINCT sheet_name FROM sale_cache WHERE sheet_name IS NOT NULL AND sheet_name != ''")
        sales_sheets = [r[0] for r in cursor.fetchall()]
        cursor.execute("SELECT DISTINCT sheet_name FROM purchase_cache WHERE sheet_name IS NOT NULL AND sheet_name != ''")
        purchases_sheets = [r[0] for r in cursor.fetchall()]
        conn.close()
        
        all_sheets = list(set(sales_sheets + purchases_sheets))
        
        import re
        years = []
        for s in all_sheets:
            m = re.search(r'\d{4}-\d{2}', s)
            if m:
                years.append(m.group(0))
                
        fy_urls = load_fy_settings()
        configured_years = list(fy_urls.keys())
        years = sorted(list(set(years + configured_years)), key=parse_fy_key)
        if not years:
            years = ["2025-26", "2026-27"] # Fallbacks if empty

            
        response = jsonify({
            "status": "Success",
            "sheets": all_sheets,
            "years": years
        })
        response.headers.add("Access-Control-Allow-Origin", "*")
        return response

    except Exception as e:
        traceback.print_exc()
        response = jsonify({"status": "Error", "message": str(e)})
        response.headers.add("Access-Control-Allow-Origin", "*")
        return response, 500



    # Auto-persist sheet_url in fy_settings if missing
    try:
        urls, current_sheet_urls = load_fy_all_settings()
        if fy not in current_sheet_urls or current_sheet_urls[fy] != sheet_url:
            current_sheet_urls[fy] = sheet_url
            save_fy_settings_file(urls, current_sheet_urls)
    except Exception:
        pass

    headers_req = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}

    # Handle action: getMetadata
    if action == 'getMetadata':
        total_rows = 0
        try:
            count_url = f"https://docs.google.com/spreadsheets/d/{sid}/gviz/tq?tqx=out:csv&gid={gid}&tq=" + quote('select count(A)')
            r = requests.get(count_url, headers=headers_req, timeout=10)
            if r.status_code == 200:
                c_reader = list(csv.reader(io.StringIO(r.text)))
                if len(c_reader) > 1 and len(c_reader[1]) > 0:
                    total_rows = int(float(c_reader[1][0]))
        except Exception as ce:
            print(f"[VIEW SHEET META] Count query failed: {ce}", flush=True)

        sheets_list = []
        try:
            edit_url = f"https://docs.google.com/spreadsheets/d/{sid}/edit"
            res = requests.get(edit_url, headers=headers_req, timeout=10)
            if res.status_code == 200:
                html = res.text
                match = re.search(r'bootstrapData\s*=\s*({.+?});', html)
                if not match:
                    match = re.search(r'var\s+bootstrapData\s*=\s*({.+?});', html)
                if match:
                    bdata = json.loads(match.group(1))
                    topsnapshot = bdata.get('changes', {}).get('topsnapshot', [])
                    for item in topsnapshot:
                        if isinstance(item, list) and len(item) >= 2:
                            payload_str = item[1]
                            if isinstance(payload_str, str) and payload_str.startswith('['):
                                inner = json.loads(payload_str)
                                if isinstance(inner, list) and len(inner) >= 4:
                                    s_gid = str(inner[2])
                                    props_list = inner[3]
                                    if isinstance(props_list, list) and len(props_list) > 0:
                                        p_dict = props_list[0]
                                        if isinstance(p_dict, dict) and '1' in p_dict:
                                            tb = p_dict['1']
                                            if isinstance(tb, list) and len(tb) > 0 and len(tb[0]) >= 3:
                                                s_title = tb[0][2]
                                                sheets_list.append({"name": s_title, "gid": s_gid, "rows": total_rows})
        except Exception as se:
            print(f"[VIEW SHEET META] Sheet tabs extraction failed: {se}", flush=True)

        if not sheets_list:
            sheets_list = [{"name": f"Sheet FY {fy}", "gid": gid or "0", "rows": total_rows}]

        response = jsonify({
            'success': True,
            'spreadsheetId': sid,
            'sheets': sheets_list,
            'totalRows': total_rows
        })
        response.headers.add("Access-Control-Allow-Origin", "*")
        return response

    # Handle action: getData
    if action == 'getData':
        try:
            from_row = int(args.get('fromRow') or data.get('fromRow') or 1)
            to_row = int(args.get('toRow') or data.get('toRow') or 52)

            csv_url = f"https://docs.google.com/spreadsheets/d/{sid}/gviz/tq?tqx=out:csv&gid={gid}&range=A{from_row}:ZZ{to_row}"
            r = requests.get(csv_url, headers=headers_req, timeout=12)
            if r.status_code != 200:
                response = jsonify({'success': False, 'error': f'Google Sheets returned HTTP {r.status_code}'})
                response.headers.add("Access-Control-Allow-Origin", "*")
                return response, 500

            parsed = list(csv.reader(io.StringIO(r.text)))
            if not parsed:
                response = jsonify({'success': True, 'headers': [], 'data': [], 'totalRows': 0})
                response.headers.add("Access-Control-Allow-Origin", "*")
                return response

            headers = []
            data_rows = []

            if from_row == 1:
                headers = parsed[0]
                data_rows = parsed[1:]
            else:
                data_rows = parsed
                try:
                    h_url = f"https://docs.google.com/spreadsheets/d/{sid}/gviz/tq?tqx=out:csv&gid={gid}&range=A1:ZZ1"
                    hr = requests.get(h_url, headers=headers_req, timeout=8)
                    if hr.status_code == 200:
                        h_parsed = list(csv.reader(io.StringIO(hr.text)))
                        if h_parsed:
                            headers = h_parsed[0]
                except Exception:
                    pass

            num_cols = len(headers) if headers else (len(data_rows[0]) if data_rows else 0)
            if num_cols > 0:
                for row_item in data_rows:
                    if len(row_item) < num_cols:
                        row_item.extend([''] * (num_cols - len(row_item)))

            total_rows = int(args.get('totalRows') or data.get('totalRows') or 0)
            if total_rows <= 0:
                try:
                    count_url = f"https://docs.google.com/spreadsheets/d/{sid}/gviz/tq?tqx=out:csv&gid={gid}&tq=" + quote('select count(A)')
                    cr = requests.get(count_url, headers=headers_req, timeout=6)
                    if cr.status_code == 200:
                        c_reader = list(csv.reader(io.StringIO(cr.text)))
                        if len(c_reader) > 1 and len(c_reader[1]) > 0:
                            total_rows = int(float(c_reader[1][0]))
                except Exception:
                    total_rows = len(data_rows)

            response = jsonify({
                'success': True,
                'headers': [headers] if headers else [],
                'data': data_rows,
                'totalRows': total_rows
            })
            response.headers.add("Access-Control-Allow-Origin", "*")
            return response
        except Exception as de:
            traceback.print_exc()
            response = jsonify({'success': False, 'error': str(de)})
            response.headers.add("Access-Control-Allow-Origin", "*")
            return response, 500

    # Handle action: search
    if action == 'search':
        try:
            if not query:
                response = jsonify({'success': True, 'headers': [], 'data': [], 'totalMatches': 0})
                response.headers.add("Access-Control-Allow-Origin", "*")
                return response

            csv_url = f"https://docs.google.com/spreadsheets/d/{sid}/gviz/tq?tqx=out:csv&gid={gid}&range=A1:ZZ5000"
            r = requests.get(csv_url, headers=headers_req, timeout=15)
            if r.status_code != 200:
                response = jsonify({'success': False, 'error': f'Google Sheets returned HTTP {r.status_code}'})
                response.headers.add("Access-Control-Allow-Origin", "*")
                return response, 500

            parsed = list(csv.reader(io.StringIO(r.text)))
            if not parsed:
                response = jsonify({'success': True, 'headers': [], 'data': [], 'totalMatches': 0})
                response.headers.add("Access-Control-Allow-Origin", "*")
                return response

            headers = parsed[0]
            q_lower = query.lower()
            matched = []
            for r_item in parsed[1:]:
                if any(q_lower in str(cell).lower() for cell in r_item):
                    if len(r_item) < len(headers):
                        r_item.extend([''] * (len(headers) - len(r_item)))
                    matched.append(r_item)
                    if len(matched) >= 200:
                        break

            response = jsonify({
                'success': True,
                'headers': [headers],
                'data': matched,
                'totalMatches': len(matched),
                'limited': len(matched) >= 200
            })
            response.headers.add("Access-Control-Allow-Origin", "*")
            return response
        except Exception as se:
            response = jsonify({'success': False, 'error': str(se)})
            response.headers.add("Access-Control-Allow-Origin", "*")
            return response, 500

    response = jsonify({'success': False, 'error': f'Unknown action {action}'})
    response.headers.add("Access-Control-Allow-Origin", "*")
    return response, 400


@app.route('/api/export-returns', methods=['POST', 'OPTIONS'])
def export_returns():
    if request.method == 'OPTIONS':
        response = jsonify({"status": "Success"})
        response.headers.add("Access-Control-Allow-Origin", "*")
        response.headers.add("Access-Control-Allow-Headers", "Content-Type")
        response.headers.add("Access-Control-Allow-Methods", "POST, OPTIONS")
        return response

    try:
        start_background_cache_loader()
        
        req_data = request.get_json(force=True, silent=True) or {}
        platform = req_data.get('platform', '').strip().upper()
        year = req_data.get('year', 'ALL').strip() # 'ALL' or '2025-26', '2026-27', etc.
        data_type = req_data.get('dataType', 'ALL').strip().upper() # 'ALL', 'SALE', 'PURCHASE'
        
        def matches_platform(plat, key, seller_name, row_type=""):
            if not plat or plat == 'ALL':
                return True
            plat = plat.upper()
            key = (key or '').upper()
            seller_name = (seller_name or '').upper()
            row_type = (row_type or '').upper()
            
            if plat == 'AJIO':
                # Exclude Myntra and Flipkart specific prefixes
                if key.startswith('MY') or key.startswith('FK'):
                    return False
                if key.startswith('AJ') or key.startswith('CG') or key.startswith('PG'):
                    return True
                if 'AJIO' in key or 'AJIO' in seller_name or 'AJ' in seller_name:
                    return True
            elif plat == 'MYNTRA':
                # Exclude Ajio and Flipkart specific prefixes
                if key.startswith('AJ') or key.startswith('FK'):
                    return False
                if key.startswith('MY') or key.startswith('CG') or key.startswith('PG'):
                    return True
                if 'MYNTRA' in key or 'MYNTRA' in seller_name or 'MY' in seller_name:
                    return True
            elif plat == 'FLIPKART':
                # Exclude Ajio and Myntra specific prefixes
                if key.startswith('AJ') or key.startswith('MY'):
                    return False
                if key.startswith('FK') or key.startswith('CG') or key.startswith('PG'):
                    return True
                if 'FLIPKART' in key or 'FLIPKART' in seller_name or 'FK' in seller_name:
                    return True
            return False

        if not _cache_loaded_event.is_set():
            _cache_loaded_event.wait(timeout=120)

        conn = sqlite3.connect(_CACHE_DB_PATH)
        
        # Build query for sales
        sale_query = """
            SELECT 
                key, qty, rate, state, seller_name, sheet_name,
                invoice_no, invoice_date, warehouse_code, gst_no,
                order_id, item_asin, item_sku, item_name, hsn_number,
                invoice_val, reason, zoho_status, invoice_id,
                gross, igst, cgst, sgst, igst_amt, cgst_amt, sgst_amt
            FROM sale_cache
        """
        params = []
        conditions = []
        if year != 'ALL':
            conditions.append("sheet_name LIKE ?")
            params.append(f"%{year}%")
        if conditions:
            sale_query += " WHERE " + " AND ".join(conditions)
        
        sale_results = conn.execute(sale_query, params).fetchall()
        
        # Build query for purchases
        purchase_query = """
            SELECT 
                key, qty, rate, seller_name, sheet_name,
                invoice_no, warehouse_code, gst_no, order_id,
                item_asin, item_sku, item_name, hsn_number,
                invoice_val, gross, igst, cgst, sgst, igst_amt, cgst_amt, sgst_amt
            FROM purchase_cache
        """
        pur_params = []
        pur_conditions = []
        if year != 'ALL':
            pur_conditions.append("sheet_name LIKE ?")
            pur_params.append(f"%{year}%")
        if pur_conditions:
            purchase_query += " WHERE " + " AND ".join(pur_conditions)
            
        purchase_results = conn.execute(purchase_query, pur_params).fetchall()
        conn.close()
        
        # Format database records to match the expected Excel schema
        sale_rows = []
        for row in sale_results:
            db_key, db_qty, db_rate, db_state, db_seller_name, db_sheet = row[0:6]
            (
                invoice_no, invoice_date, warehouse_code, gst_no,
                order_id, item_asin, item_sku, item_name, hsn_number,
                invoice_val, reason, zoho_status, invoice_id,
                gross_val, igst_val, cgst_val, sgst_val, igst_amt_val, cgst_amt_val, sgst_amt_val
            ) = row[6:]
            
            if not matches_platform(platform, db_key, db_seller_name):
                continue
            
            sale_rows.append({
                'no': len(sale_rows) + 1,
                'invoice_no': invoice_no,
                'type': platform,
                'invoice_date': invoice_date,
                'warehouse_name': db_seller_name,
                'warehouse_code': warehouse_code,
                'gst_no': gst_no,
                'order_id': order_id,
                'item_asin': item_asin,
                'item_sku': item_sku,
                'item_name': item_name,
                'hsn_number': hsn_number,
                'quantity': db_qty,
                'item_cost': db_rate,
                'gross': gross_val,
                'igst': igst_val, 'cgst': cgst_val, 'sgst': sgst_val,
                'igst_amt': igst_amt_val, 'cgst_amt': cgst_amt_val, 'sgst_amt': sgst_amt_val,
                'invoice': invoice_val,
                'reason': reason,
                'zoho_status': zoho_status,
                'invoice_id': invoice_id,
                'state_code': db_state,
                'sale_unique_id': db_key,
                'calc_qty': db_qty,
                'calc_cost': db_rate,
                'calc_gross': gross_val if gross_val is not None else round(db_qty * db_rate, 2),
                'calc_igst': igst_val or 0, 
                'calc_cgst': cgst_val or 0, 
                'calc_sgst': sgst_val or 0,
                'calc_igst_amt': igst_amt_val or 0, 
                'calc_cgst_amt': cgst_amt_val or 0, 
                'calc_sgst_amt': sgst_amt_val or 0,
                'calc_invoice': round((gross_val or 0) + (igst_amt_val or 0) + (cgst_amt_val or 0) + (sgst_amt_val or 0), 2) if gross_val is not None else round(db_qty * db_rate, 2),
                'state_code_short': f"({db_state})" if db_state else "",
                'sheet_name': db_sheet
            })
            
        purchase_rows = []
        for row in purchase_results:
            db_key, db_qty, db_rate, db_seller_name, db_sheet = row[0:5]
            (
                invoice_no, warehouse_code, gst_no, order_id,
                item_asin, item_sku, item_name, hsn_number,
                invoice_val,
                gross_val, igst_val, cgst_val, sgst_val, igst_amt_val, cgst_amt_val, sgst_amt_val
            ) = row[5:]
            
            if not matches_platform(platform, db_key, db_seller_name):
                continue
                    
            purchase_rows.append({
                'no': len(purchase_rows) + 1,
                'invoice_no': invoice_no,
                'warehouse_name': db_seller_name,
                'warehouse_code': warehouse_code,
                'gst_no': gst_no,
                'order_id': order_id,
                'item_asin': item_asin,
                'item_sku': item_sku,
                'item_name': item_name,
                'hsn_number': hsn_number,
                'quantity': db_qty,
                'item_cost': db_rate,
                'gross': gross_val,
                'igst': igst_val, 'cgst': cgst_val, 'sgst': sgst_val,
                'igst_amt': igst_amt_val, 'cgst_amt': cgst_amt_val, 'sgst_amt': sgst_amt_val,
                'invoice': invoice_val,
                'purchase_unique_id': db_key,
                'calc_qty': db_qty,
                'calc_cost': db_rate,
                'calc_gross': round(db_qty * db_rate, 2),
                'calc_igst': 0, 'calc_cgst': 0, 'calc_sgst': 0,
                'calc_igst_amt': 0, 'calc_cgst_amt': 0, 'calc_sgst_amt': 0,
                'calc_total_amt': round(db_qty * db_rate, 2),
                'sheet_name': db_sheet
            })

        # Merge with locally uploaded data from SQLite
        try:
            conn = get_db_connection()
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM sale")
            local_sales = [dict(r) for r in cursor.fetchall()]
            cursor.execute("SELECT * FROM purchase")
            local_purchases = [dict(r) for r in cursor.fetchall()]
            conn.close()
            
            for row in local_sales:
                db_sheet = row.get('sheet_name', get_financial_year())
                if year != 'ALL' and year not in db_sheet:
                    continue
                if not matches_platform(platform, row.get('sale_unique_id', ''), row.get('warehouse_name', ''), row.get('type', '')):
                    continue
                row['sheet_name'] = db_sheet
                row['no'] = len(sale_rows) + 1
                sale_rows.append(row)
                
            for row in local_purchases:
                db_sheet = row.get('sheet_name', get_financial_year())
                if year != 'ALL' and year not in db_sheet:
                    continue
                if not matches_platform(platform, row.get('purchase_unique_id', ''), row.get('warehouse_name', '')):
                    continue
                row['sheet_name'] = db_sheet
                row['no'] = len(purchase_rows) + 1
                purchase_rows.append(row)
        except Exception:
            pass

        # Organize by sheet/year dynamically based on matched sheets
        sheets_data = {}
        
        # Helper to extract year suffix
        import re
        def get_year_key(sh):
            m = re.search(r'\d{4}-\d{2}', sh)
            return m.group(0) if m else sh

        # Find all distinct years in results to construct keys
        found_years = set()
        for r in sale_rows:
            found_years.add(get_year_key(r.get('sheet_name', '')))
        for r in purchase_rows:
            found_years.add(get_year_key(r.get('sheet_name', '')))
            
        for y_key in found_years:
            if y_key:
                sheets_data[y_key] = { 'sale': [], 'purchase': [] }
                
        # If no years found, make sure we have current year as default
        if not sheets_data:
            sheets_data[get_financial_year()] = { 'sale': [], 'purchase': [] }
            
        for row in sale_rows:
            y_key = get_year_key(row.get('sheet_name', ''))
            if y_key in sheets_data:
                sheets_data[y_key]['sale'].append(row)
            else:
                # Default fallback
                first_key = list(sheets_data.keys())[0]
                sheets_data[first_key]['sale'].append(row)
                
        for row in purchase_rows:
            y_key = get_year_key(row.get('sheet_name', ''))
            if y_key in sheets_data:
                sheets_data[y_key]['purchase'].append(row)
            else:
                first_key = list(sheets_data.keys())[0]
                sheets_data[first_key]['purchase'].append(row)
                
        # Re-index row 'no' within each sheet
        for yr in sheets_data:
            for i, row in enumerate(sheets_data[yr]['sale']):
                row['no'] = i + 1
            for i, row in enumerate(sheets_data[yr]['purchase']):
                row['no'] = i + 1

        response = jsonify({
            "status": "Success",
            "data": sheets_data
        })
        response.headers.add("Access-Control-Allow-Origin", "*")
        return response
    except Exception as e:
        traceback.print_exc()
        response = jsonify({"status": "Error", "message": str(e)})
        response.headers.add("Access-Control-Allow-Origin", "*")
        return response, 500



    # Auto-persist sheet_url in fy_settings if missing
    try:
        urls, current_sheet_urls = load_fy_all_settings()
        if fy not in current_sheet_urls or current_sheet_urls[fy] != sheet_url:
            current_sheet_urls[fy] = sheet_url
            save_fy_settings_file(urls, current_sheet_urls)
    except Exception:
        pass

    headers_req = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}

    # Handle action: getMetadata
    if action == 'getMetadata':
        total_rows = 0
        try:
            count_url = f"https://docs.google.com/spreadsheets/d/{sid}/gviz/tq?tqx=out:csv&gid={gid}&tq=" + quote('select count(A)')
            r = requests.get(count_url, headers=headers_req, timeout=10)
            if r.status_code == 200:
                c_reader = list(csv.reader(io.StringIO(r.text)))
                if len(c_reader) > 1 and len(c_reader[1]) > 0:
                    total_rows = int(float(c_reader[1][0]))
        except Exception as ce:
            print(f"[VIEW SHEET META] Count query failed: {ce}", flush=True)

        sheets_list = []
        try:
            edit_url = f"https://docs.google.com/spreadsheets/d/{sid}/edit"
            res = requests.get(edit_url, headers=headers_req, timeout=10)
            if res.status_code == 200:
                html = res.text
                match = re.search(r'bootstrapData\s*=\s*({.+?});', html)
                if not match:
                    match = re.search(r'var\s+bootstrapData\s*=\s*({.+?});', html)
                if match:
                    bdata = json.loads(match.group(1))
                    topsnapshot = bdata.get('changes', {}).get('topsnapshot', [])
                    for item in topsnapshot:
                        if isinstance(item, list) and len(item) >= 2:
                            payload_str = item[1]
                            if isinstance(payload_str, str) and payload_str.startswith('['):
                                inner = json.loads(payload_str)
                                if isinstance(inner, list) and len(inner) >= 4:
                                    s_gid = str(inner[2])
                                    props_list = inner[3]
                                    if isinstance(props_list, list) and len(props_list) > 0:
                                        p_dict = props_list[0]
                                        if isinstance(p_dict, dict) and '1' in p_dict:
                                            tb = p_dict['1']
                                            if isinstance(tb, list) and len(tb) > 0 and len(tb[0]) >= 3:
                                                s_title = tb[0][2]
                                                sheets_list.append({"name": s_title, "gid": s_gid, "rows": total_rows})
        except Exception as se:
            print(f"[VIEW SHEET META] Sheet tabs extraction failed: {se}", flush=True)

        if not sheets_list:
            sheets_list = [{"name": f"Sheet FY {fy}", "gid": gid or "0", "rows": total_rows}]

        response = jsonify({
            'success': True,
            'spreadsheetId': sid,
            'sheets': sheets_list,
            'totalRows': total_rows
        })
        response.headers.add("Access-Control-Allow-Origin", "*")
        return response

    # Handle action: getData
    if action == 'getData':
        try:
            from_row = int(args.get('fromRow') or data.get('fromRow') or 1)
            to_row = int(args.get('toRow') or data.get('toRow') or 52)

            csv_url = f"https://docs.google.com/spreadsheets/d/{sid}/gviz/tq?tqx=out:csv&gid={gid}&range=A{from_row}:ZZ{to_row}"
            r = requests.get(csv_url, headers=headers_req, timeout=12)
            if r.status_code != 200:
                response = jsonify({'success': False, 'error': f'Google Sheets returned HTTP {r.status_code}'})
                response.headers.add("Access-Control-Allow-Origin", "*")
                return response, 500

            parsed = list(csv.reader(io.StringIO(r.text)))
            if not parsed:
                response = jsonify({'success': True, 'headers': [], 'data': [], 'totalRows': 0})
                response.headers.add("Access-Control-Allow-Origin", "*")
                return response

            headers = []
            data_rows = []

            if from_row == 1:
                headers = parsed[0]
                data_rows = parsed[1:]
            else:
                data_rows = parsed
                try:
                    h_url = f"https://docs.google.com/spreadsheets/d/{sid}/gviz/tq?tqx=out:csv&gid={gid}&range=A1:ZZ1"
                    hr = requests.get(h_url, headers=headers_req, timeout=8)
                    if hr.status_code == 200:
                        h_parsed = list(csv.reader(io.StringIO(hr.text)))
                        if h_parsed:
                            headers = h_parsed[0]
                except Exception:
                    pass

            num_cols = len(headers) if headers else (len(data_rows[0]) if data_rows else 0)
            if num_cols > 0:
                for row_item in data_rows:
                    if len(row_item) < num_cols:
                        row_item.extend([''] * (num_cols - len(row_item)))

            total_rows = int(args.get('totalRows') or data.get('totalRows') or 0)
            if total_rows <= 0:
                try:
                    count_url = f"https://docs.google.com/spreadsheets/d/{sid}/gviz/tq?tqx=out:csv&gid={gid}&tq=" + quote('select count(A)')
                    cr = requests.get(count_url, headers=headers_req, timeout=6)
                    if cr.status_code == 200:
                        c_reader = list(csv.reader(io.StringIO(cr.text)))
                        if len(c_reader) > 1 and len(c_reader[1]) > 0:
                            total_rows = int(float(c_reader[1][0]))
                except Exception:
                    total_rows = len(data_rows)

            response = jsonify({
                'success': True,
                'headers': [headers] if headers else [],
                'data': data_rows,
                'totalRows': total_rows
            })
            response.headers.add("Access-Control-Allow-Origin", "*")
            return response
        except Exception as de:
            traceback.print_exc()
            response = jsonify({'success': False, 'error': str(de)})
            response.headers.add("Access-Control-Allow-Origin", "*")
            return response, 500

    # Handle action: search
    if action == 'search':
        try:
            if not query:
                response = jsonify({'success': True, 'headers': [], 'data': [], 'totalMatches': 0})
                response.headers.add("Access-Control-Allow-Origin", "*")
                return response

            csv_url = f"https://docs.google.com/spreadsheets/d/{sid}/gviz/tq?tqx=out:csv&gid={gid}&range=A1:ZZ5000"
            r = requests.get(csv_url, headers=headers_req, timeout=15)
            if r.status_code != 200:
                response = jsonify({'success': False, 'error': f'Google Sheets returned HTTP {r.status_code}'})
                response.headers.add("Access-Control-Allow-Origin", "*")
                return response, 500

            parsed = list(csv.reader(io.StringIO(r.text)))
            if not parsed:
                response = jsonify({'success': True, 'headers': [], 'data': [], 'totalMatches': 0})
                response.headers.add("Access-Control-Allow-Origin", "*")
                return response

            headers = parsed[0]
            q_lower = query.lower()
            matched = []
            for r_item in parsed[1:]:
                if any(q_lower in str(cell).lower() for cell in r_item):
                    if len(r_item) < len(headers):
                        r_item.extend([''] * (len(headers) - len(r_item)))
                    matched.append(r_item)
                    if len(matched) >= 200:
                        break

            response = jsonify({
                'success': True,
                'headers': [headers],
                'data': matched,
                'totalMatches': len(matched),
                'limited': len(matched) >= 200
            })
            response.headers.add("Access-Control-Allow-Origin", "*")
            return response
        except Exception as se:
            response = jsonify({'success': False, 'error': str(se)})
            response.headers.add("Access-Control-Allow-Origin", "*")
            return response, 500

    response = jsonify({'success': False, 'error': f'Unknown action {action}'})
    response.headers.add("Access-Control-Allow-Origin", "*")
    return response, 400


@app.route('/api/export-returns-file', methods=['POST', 'OPTIONS'])
def export_returns_file():
    if request.method == 'OPTIONS':
        response = jsonify({"status": "Success"})
        response.headers.add("Access-Control-Allow-Origin", "*")
        response.headers.add("Access-Control-Allow-Headers", "Content-Type")
        response.headers.add("Access-Control-Allow-Methods", "POST, OPTIONS")
        return response

    try:
        start_background_cache_loader()
        if not _cache_loaded_event.is_set():
            _cache_loaded_event.wait(timeout=120)
        req_data = request.get_json(force=True, silent=True) or {}
        platform = req_data.get('platform', '').strip().upper()
        year = req_data.get('year', 'ALL').strip()
        data_type = req_data.get('dataType', 'ALL').strip().upper()
        
        _init_cache_db()
        conn = sqlite3.connect(_CACHE_DB_PATH)
        fy_urls = load_fy_settings()
        configured_years = list(fy_urls.keys())
        
        cursor = conn.cursor()
        cursor.execute("SELECT DISTINCT sheet_name FROM sale_cache UNION SELECT DISTINCT sheet_name FROM purchase_cache")

        cached_sheets = [r[0] for r in cursor.fetchall() if r[0]]
        
        import re
        import csv
        import zipfile
        db_years = []
        for s in cached_sheets:
            m = re.search(r'\d{4}-\d{2}', s)
            if m:
                db_years.append(m.group(0))
        
        all_avail_years = sorted(list(set(configured_years + db_years)), key=parse_fy_key)
        if not all_avail_years:
            all_avail_years = ["2025-26", "2026-27"]
            
        years_to_process = all_avail_years if year == 'ALL' else [year]
        
        sale_headers = [
            'No.', 'Invoice No', 'TYPE', 'Invoice Date', 'Warehouse Name',
            'Warehouse Code', 'GST No', 'Order ID', 'Item Asin', 'Item SKU',
            'Item Name', 'HSN Number', 'Quantity', 'Item Cost', 'Gross',
            'IGST', 'CGST', 'SGST', 'IGST Amt', 'CGST Amt', 'SGST Amt',
            'Invoice', 'Reason', 'Zoho Status', 'invoice id', 'State Code',
            'SALE UNIQUE ID', 'Quantity', 'Item Cost', 'Gross',
            'IGST', 'CGST', 'SGST', 'IGST Amt', 'CGST Amt', 'SGST Amt',
            'Invoice', 'STATE CODE'
        ]
        
        purchase_headers = [
            'No.', 'Invoice No', 'Warehouse Name', 'Warehouse Code', 'GST No',
            'Order ID', 'Item Asin', 'Item SKU', 'Item Name', 'HSN Number',
            'Quantity', 'Item cost', 'Gross', 'IGST', 'CGST', 'SGST',
            'IGST Amt', 'CGST Amt', 'SGST Amt', 'Invoice',
            'PURCHASE UNIQUE ID', 'Quantity', 'Item cost', 'Gross',
            'IGST', 'CGST', 'SGST', 'IGST Amt', 'CGST Amt', 'SGST Amt',
            'Total Amt'
        ]

        def matches_platform(plat, key, seller_name):
            if not plat or plat == 'ALL':
                return True
            plat = plat.upper()
            key = (key or '').upper()
            seller_name = (seller_name or '').upper()
            if plat == 'AJIO':
                if key.startswith('MY') or key.startswith('FK'):
                    return False
                if key.startswith('AJ') or key.startswith('CG') or key.startswith('PG'):
                    return True
                if 'AJIO' in key or 'AJIO' in seller_name or 'AJ' in seller_name:
                    return True
            elif plat == 'MYNTRA':
                if key.startswith('AJ') or key.startswith('FK'):
                    return False
                if key.startswith('MY') or key.startswith('CG') or key.startswith('PG'):
                    return True
                if 'MYNTRA' in key or 'MYNTRA' in seller_name or 'MY' in seller_name:
                    return True
            elif plat == 'FLIPKART':
                if key.startswith('AJ') or key.startswith('MY'):
                    return False
                if key.startswith('FK') or key.startswith('CG') or key.startswith('PG'):
                    return True
                if 'FLIPKART' in key or 'FLIPKART' in seller_name or 'FK' in seller_name:
                    return True
            return False

        def parse_key_components(k):
            inv_no, ord_id, asin, sku = "", "", "", ""
            if k:
                parts = str(k).strip().split('-')
                if len(parts) >= 4:
                    if len(parts[0]) <= 10 and len(parts[1]) <= 10 and parts[1].isdigit():
                        inv_no = f"{parts[0]}-{parts[1]}"
                        ord_id = parts[2]
                        asin = parts[3]
                        sku = "-".join(parts[4:]) if len(parts) > 4 else ""
                    else:
                        inv_no = parts[0]
                        ord_id = parts[1]
                        asin = parts[2]
                        sku = "-".join(parts[3:])
                elif len(parts) == 3:
                    inv_no = parts[0]
                    ord_id = parts[1]
                    asin = parts[2]
                else:
                    inv_no = str(k)
            return inv_no, ord_id, asin, sku

        generated_files = [] # List of tuples: (filename, csv_bytes)

        for yr in years_to_process:
            # Determine active sale and purchase tables
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='sale_cache'")
            has_sale_cache = bool(cursor.fetchone())
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='sale_cache_new'")
            has_sale_cache_new = bool(cursor.fetchone())
            
            sale_tbl = 'sale_cache'
            if not has_sale_cache and has_sale_cache_new:
                sale_tbl = 'sale_cache_new'
            elif has_sale_cache and has_sale_cache_new:
                cursor.execute("SELECT COUNT(*) FROM sale_cache")
                if cursor.fetchone()[0] == 0:
                    sale_tbl = 'sale_cache_new'

            cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='purchase_cache'")
            has_pur_cache = bool(cursor.fetchone())
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='purchase_cache_new'")
            has_pur_cache_new = bool(cursor.fetchone())

            purchase_tbl = 'purchase_cache'
            if not has_pur_cache and has_pur_cache_new:
                purchase_tbl = 'purchase_cache_new'
            elif has_pur_cache and has_pur_cache_new:
                cursor.execute("SELECT COUNT(*) FROM purchase_cache")
                if cursor.fetchone()[0] == 0:
                    purchase_tbl = 'purchase_cache_new'

            # Inspect available columns in active tables
            cursor.execute(f"PRAGMA table_info({sale_tbl})")
            has_detailed_sale = any(col[1] == 'invoice_no' for col in cursor.fetchall())

            cursor.execute(f"PRAGMA table_info({purchase_tbl})")
            has_detailed_pur = any(col[1] == 'invoice_no' for col in cursor.fetchall())

            # Fetch sales
            sale_rows = []
            if data_type in ('ALL', 'SALE'):
                if has_detailed_sale:
                    cursor.execute(f"""
                        SELECT key, qty, rate, state, seller_name, sheet_name,
                               invoice_no, invoice_date, warehouse_code, gst_no,
                               order_id, item_asin, item_sku, item_name, hsn_number,
                               invoice_val, reason, zoho_status, invoice_id,
                               gross, igst, cgst, sgst, igst_amt, cgst_amt, sgst_amt
                        FROM {sale_tbl} WHERE sheet_name LIKE ?
                    """, (f"%{yr}%",))
                    for s_row in cursor.fetchall():
                        k, qty, rate, state, seller_name = s_row[0:5]
                        sheet_n = s_row[5]
                        (
                            inv_no, inv_date, wh_code, gst_no, ord_id, asin, sku, item_name, hsn,
                            inv_val, reason, zoho_stat, inv_id, gross, igst, cgst, sgst, igst_amt, cgst_amt, sgst_amt
                        ) = s_row[6:]
                        if matches_platform(platform, k, seller_name):
                            sale_rows.append((
                                k, qty, rate, state, seller_name, sheet_n,
                                inv_no, inv_date, wh_code, gst_no, ord_id, asin, sku, item_name, hsn,
                                inv_val, reason, zoho_stat, inv_id, gross, igst, cgst, sgst, igst_amt, cgst_amt, sgst_amt
                            ))
                else:
                    cursor.execute(f"""
                        SELECT key, qty, rate, state, seller_name, sheet_name
                        FROM {sale_tbl} WHERE sheet_name LIKE ?
                    """, (f"%{yr}%",))
                    for s_row in cursor.fetchall():
                        k, qty, rate, state, seller_name, sheet_n = s_row
                        if matches_platform(platform, k, seller_name):
                            sale_rows.append((
                                k, qty, rate, state, seller_name, sheet_n,
                                "", "", "", "", "", "", "", "", "",
                                None, "", "", "", None, 0, 0, 0, 0, 0, 0
                            ))
                        
            # Fetch purchases
            purchase_rows = []
            if data_type in ('ALL', 'PURCHASE'):
                if has_detailed_pur:
                    cursor.execute(f"""
                        SELECT key, qty, rate, seller_name, sheet_name,
                               invoice_no, warehouse_code, gst_no, order_id,
                               item_asin, item_sku, item_name, hsn_number,
                               invoice_val, gross, igst, cgst, sgst, igst_amt, cgst_amt, sgst_amt
                        FROM {purchase_tbl} WHERE sheet_name LIKE ?
                    """, (f"%{yr}%",))
                    for p_row in cursor.fetchall():
                        pk, pqty, prate, pseller_name, psheet_n = p_row[0:5]
                        (
                            pinv_no, pwh_code, pgst_no, pord_id, pasin, psku, pitem_name, phsn,
                            pinv_val, pgross, pigst, pcgst, psgst, pigst_amt, pcgst_amt, psgst_amt
                        ) = p_row[5:]
                        if matches_platform(platform, pk, pseller_name):
                            purchase_rows.append((
                                pk, pqty, prate, pseller_name, psheet_n,
                                pinv_no, pwh_code, pgst_no, pord_id, pasin, psku, pitem_name, phsn,
                                pinv_val, pgross, pigst, pcgst, psgst, pigst_amt, pcgst_amt, psgst_amt
                            ))
                else:
                    cursor.execute(f"""
                        SELECT key, qty, rate, seller_name, sheet_name
                        FROM {purchase_tbl} WHERE sheet_name LIKE ?
                    """, (f"%{yr}%",))
                    for p_row in cursor.fetchall():
                        pk, pqty, prate, pseller_name, psheet_n = p_row
                        if matches_platform(platform, pk, pseller_name):
                            purchase_rows.append((
                                pk, pqty, prate, pseller_name, psheet_n,
                                "", "", "", "", "", "", "", "",
                                None, None, 0, 0, 0, 0, 0, 0
                            ))

            # Generate CSV content for this year
            csv_io = io.StringIO()
            writer = csv.writer(csv_io)
            
            header_row = []
            if data_type == 'ALL':
                header_row = sale_headers + purchase_headers
            elif data_type == 'SALE':
                header_row = sale_headers
            else:
                header_row = purchase_headers
            writer.writerow(header_row)
            
            max_len = max(len(sale_rows), len(purchase_rows)) if data_type == 'ALL' else (len(sale_rows) if data_type == 'SALE' else len(purchase_rows))
            
            for idx in range(max_len):
                row_vals = []
                if data_type in ('ALL', 'SALE'):
                    if idx < len(sale_rows):
                        sr = sale_rows[idx]
                        (
                            k, qty, rate, state, seller_name, sheet_n,
                            inv_no, inv_date, wh_code, gst_no, ord_id, asin, sku, item_name, hsn,
                            inv_val, reason, zoho_stat, inv_id, gross, igst, cgst, sgst, igst_amt, cgst_amt, sgst_amt
                        ) = sr
                        p_inv_no, p_ord_id, p_asin, p_sku = parse_key_components(k)
                        final_inv_no = inv_no if inv_no else p_inv_no
                        final_ord_id = ord_id if ord_id else p_ord_id
                        final_asin = asin if asin else p_asin
                        final_sku = sku if sku else p_sku
                        gross_calc = gross if (gross is not None and gross != 0) else round((qty or 0) * (rate or 0), 2)
                        inv_calc = inv_val if (inv_val is not None and inv_val != 0) else round(gross_calc + (igst_amt or 0) + (cgst_amt or 0) + (sgst_amt or 0), 2)
                        st_short = f"({state})" if state else ""

                        row_vals.extend([
                            idx + 1, final_inv_no, platform, inv_date or '', seller_name or '', wh_code or '', gst_no or '', final_ord_id, final_asin, final_sku,
                            item_name or final_sku, hsn or '', qty or 0, rate or 0, gross_calc, igst or 0, cgst or 0, sgst or 0, igst_amt or 0, cgst_amt or 0, sgst_amt or 0,
                            inv_calc, reason or '', zoho_stat or '', inv_id or '', state or '',
                            k, qty or 0, rate or 0, gross_calc, igst or 0, cgst or 0, sgst or 0, igst_amt or 0, cgst_amt or 0, sgst_amt or 0, inv_calc, st_short
                        ])
                    else:
                        row_vals.extend([''] * len(sale_headers))
                        
                if data_type in ('ALL', 'PURCHASE'):
                    if idx < len(purchase_rows):
                        pr = purchase_rows[idx]
                        (
                            pk, pqty, prate, pseller_name, psheet_n,
                            pinv_no, pwh_code, pgst_no, pord_id, pasin, psku, pitem_name, phsn,
                            pinv_val, pgross, pigst, pcgst, psgst, pigst_amt, pcgst_amt, psgst_amt
                        ) = pr
                        p_inv_no, p_ord_id, p_asin, p_sku = parse_key_components(pk)
                        final_pinv_no = pinv_no if pinv_no else p_inv_no
                        final_pord_id = pord_id if pord_id else p_ord_id
                        final_pasin = pasin if pasin else p_asin
                        final_psku = psku if psku else p_sku
                        pgross_calc = pgross if (pgross is not None and pgross != 0) else round((pqty or 0) * (prate or 0), 2)
                        pinv_calc = pinv_val if (pinv_val is not None and pinv_val != 0) else round(pgross_calc + (pigst_amt or 0) + (pcgst_amt or 0) + (psgst_amt or 0), 2)

                        row_vals.extend([
                            idx + 1, final_pinv_no, pseller_name or '', pwh_code or '', pgst_no or '', final_pord_id, final_pasin, final_psku, pitem_name or final_psku, phsn or '',
                            pqty or 0, prate or 0, pgross_calc, pigst or 0, pcgst or 0, psgst or 0, pigst_amt or 0, pcgst_amt or 0, psgst_amt or 0, pinv_calc,
                            pk, pqty or 0, prate or 0, pgross_calc, pigst or 0, pcgst or 0, psgst or 0, pigst_amt or 0, pcgst_amt or 0, psgst_amt or 0, pinv_calc
                        ])
                    else:
                        row_vals.extend([''] * len(purchase_headers))
                        
                writer.writerow(row_vals)
            
            csv_data = csv_io.getvalue().encode('utf-8')
            scope_str = 'both' if data_type == 'ALL' else (data_type.lower() + 's')
            filename = f"{platform or 'ALL'}_export_{yr}_{scope_str}_{datetime.now().strftime('%Y-%m-%d')}.csv"
            generated_files.append((filename, csv_data))

        conn.close()

        if len(generated_files) == 1:
            fn, data = generated_files[0]
            io_buf = io.BytesIO(data)
            res = send_file(
                io_buf,
                mimetype='text/csv',
                as_attachment=True,
                download_name=fn
            )
            res.headers.add("Access-Control-Allow-Origin", "*")
            res.headers.add("Access-Control-Expose-Headers", "Content-Disposition")
            return res
        else:
            zip_buf = io.BytesIO()
            scope_str = 'both' if data_type == 'ALL' else (data_type.lower() + 's')
            zip_filename = f"{platform or 'ALL'}_export_all_years_{scope_str}_{datetime.now().strftime('%Y-%m-%d')}.zip"
            
            with zipfile.ZipFile(zip_buf, 'w', zipfile.ZIP_DEFLATED) as zip_file:
                for fn, data in generated_files:
                    zip_file.writestr(fn, data)
            
            zip_buf.seek(0)
            res = send_file(
                zip_buf,
                mimetype='application/zip',
                as_attachment=True,
                download_name=zip_filename
            )
            res.headers.add("Access-Control-Allow-Origin", "*")
            res.headers.add("Access-Control-Expose-Headers", "Content-Disposition")
            return res
    except Exception as e:
        traceback.print_exc()
        res = jsonify({"status": "Error", "message": str(e)})
        res.headers.add("Access-Control-Allow-Origin", "*")
        return res, 500


@app.route('/')
def index():

    return render_template('index.html')


@app.route('/upload', methods=['POST'])
def upload_files():
    """Handle file uploads, process data, merge with existing, deduplicate."""
    file_paths = {}
    try:
        print("\n[UPLOAD] [INFO] 4 Excel files received. Processing & Deduplicating...", flush=True)
        required_files = ['sale_details', 'sale_summary', 'purchase_details', 'purchase_summary']
        
        for file_key in required_files:
            if file_key not in request.files:
                print(f"[UPLOAD ERROR] [FAIL] Missing file: {file_key}", flush=True)
                return jsonify({'error': f'Missing file: {file_key}'}), 400
            
            file = request.files[file_key]
            if file.filename == '':
                print(f"[UPLOAD ERROR] [FAIL] No file selected for: {file_key}", flush=True)
                return jsonify({'error': f'No file selected for: {file_key}'}), 400
            
            filepath = os.path.join(app.config['UPLOAD_FOLDER'], f'{file_key}_{file.filename}')
            file.save(filepath)
            file_paths[file_key] = filepath
            print(f"  -> Received {file_key}: {file.filename}", flush=True)
        
        # Process and save new uploaded files directly using streaming
        stats = process_and_save_streaming(file_paths)
        print(f"[UPLOAD SUCCESS] [OK] Sales: +{stats['sale_new']} new ({stats['sale_duplicates']} dups skipped) | Purchases: +{stats['purchase_new']} new ({stats['purchase_duplicates']} dups skipped)", flush=True)
        
        # Clean up uploaded files to save disk space
        for path in file_paths.values():
            try:
                os.remove(path)
            except Exception:
                pass
                
        # Force garbage collection to reclaim memory instantly
        gc.collect()
        
        # Return previews (first 100 rows)
        preview_sale = get_rows_as_dicts('sale', limit=100)
        preview_purchase = get_rows_as_dicts('purchase', limit=100)
        
        return jsonify({
            'success': True,
            'sale_count': stats['sale_count'],
            'purchase_count': stats['purchase_count'],
            'sale_new': stats['sale_new'],
            'sale_duplicates': stats['sale_duplicates'],
            'purchase_new': stats['purchase_new'],
            'purchase_duplicates': stats['purchase_duplicates'],
            'financial_year': get_financial_year(),
            'sale_preview': preview_sale,
            'purchase_preview': preview_purchase,
        })
    except Exception as e:
        print(f"[UPLOAD ERROR] [FAIL] Exception during upload: {str(e)}", flush=True)
        # Clean up files in case of error as well!
        for path in file_paths.values():
            try:
                os.remove(path)
            except Exception:
                pass
        gc.collect()
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


SALE_TABLE_KEYS = [
    'no', 'invoice_no', 'type', 'invoice_date', 'warehouse_name',
    'warehouse_code', 'gst_no', 'order_id', 'item_asin', 'item_sku',
    'item_name', 'hsn_number', 'quantity', 'item_cost', 'gross',
    'igst', 'cgst', 'sgst', 'igst_amt', 'cgst_amt', 'sgst_amt',
    'invoice', 'reason', 'zoho_status', 'invoice_id', 'state_code',
    'sale_unique_id', 'calc_qty', 'calc_cost', 'calc_gross',
    'calc_igst', 'calc_cgst', 'calc_sgst', 'calc_igst_amt',
    'calc_cgst_amt', 'calc_sgst_amt', 'calc_invoice', 'state_code_short', 'sheet_name'
]

PURCHASE_TABLE_KEYS = [
    'no', 'invoice_no', 'warehouse_name', 'warehouse_code', 'gst_no',
    'order_id', 'item_asin', 'item_sku', 'item_name', 'hsn_number',
    'quantity', 'item_cost', 'gross', 'igst', 'cgst', 'sgst',
    'igst_amt', 'cgst_amt', 'sgst_amt', 'invoice',
    'purchase_unique_id', 'calc_qty', 'calc_cost', 'calc_gross',
    'calc_igst', 'calc_cgst', 'calc_sgst', 'calc_igst_amt',
    'calc_cgst_amt', 'calc_sgst_amt', 'calc_total_amt', 'sheet_name'
]


def _insert_master_rows_chunk(conn, table_name, keys, rows, fy_str):
    """Insert a chunk of pre-processed rows into SQLite using INSERT OR IGNORE."""
    if not rows:
        cnt = conn.execute(f"SELECT COUNT(*) FROM {table_name}").fetchone()[0]
        return 0, 0, cnt

    init_count = conn.execute(f"SELECT COUNT(*) FROM {table_name}").fetchone()[0]
    start_no = conn.execute(f"SELECT COALESCE(MAX(no), 0) FROM {table_name}").fetchone()[0]

    batch = []
    for idx, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        vals = []
        for k in keys:
            if k == 'no':
                vals.append(start_no + idx + 1)
            elif k == 'sheet_name':
                vals.append(row.get('sheet_name') or fy_str)
            else:
                v = row.get(k, '')
                vals.append('' if v is None else v)
        batch.append(tuple(vals))

    if batch:
        placeholders = ','.join(['?' for _ in keys])
        conn.execute("BEGIN TRANSACTION")
        conn.executemany(
            f"INSERT OR IGNORE INTO {table_name} ({','.join(keys)}) VALUES ({placeholders})",
            batch
        )
        conn.commit()

    final_count = conn.execute(f"SELECT COUNT(*) FROM {table_name}").fetchone()[0]
    inserted = final_count - init_count
    dups = len(batch) - inserted
    return inserted, dups, final_count


@app.route('/api/master-upload-chunk', methods=['POST'])
def master_upload_chunk():
    """Save a chunk of pre-processed Master JSON rows directly into local SQLite."""
    conn = None
    try:
        payload = request.get_json(force=True, silent=True) or {}
        fy_str = str(payload.get('financial_year') or get_financial_year()).strip()
        sale_rows = payload.get('sale_rows') or []
        purchase_rows = payload.get('purchase_rows') or []

        conn = get_db_connection()
        s_ins, s_dups, s_total = _insert_master_rows_chunk(conn, 'sale', SALE_TABLE_KEYS, sale_rows, fy_str)
        p_ins, p_dups, p_total = _insert_master_rows_chunk(conn, 'purchase', PURCHASE_TABLE_KEYS, purchase_rows, fy_str)
        conn.close()
        conn = None

        del sale_rows, purchase_rows, payload
        gc.collect()

        return jsonify({
            'success': True,
            'sale_inserted': s_ins,
            'sale_duplicates': s_dups,
            'sale_count': s_total,
            'purchase_inserted': p_ins,
            'purchase_duplicates': p_dups,
            'purchase_count': p_total,
            'financial_year': fy_str
        })
    except Exception as e:
        if conn:
            try:
                conn.close()
            except Exception:
                pass
        gc.collect()
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


@app.route('/export', methods=['GET'])
def export_file():
    """Export processed data as Excel."""
    try:
        # Verify if we have any data
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM sale")
        s_count = cursor.fetchone()[0]
        cursor.execute("SELECT COUNT(*) FROM purchase")
        p_count = cursor.fetchone()[0]
        conn.close()
        
        if s_count == 0 and p_count == 0:
            return jsonify({'error': 'No processed data. Please upload files first.'}), 400
        
        fy = get_financial_year()
        output_path = os.path.join(app.config['UPLOAD_FOLDER'], f'AJIO_MYNTRA_FLIPKART_{fy}_Output.xlsx')
        export_to_excel_streaming(output_path)
        
        # Force garbage collection to reclaim memory instantly
        gc.collect()
        
        return send_file(
            output_path,
            as_attachment=True,
            download_name=f'AJIO_MYNTRA_FLIPKART_Sale_Purchase_{fy}.xlsx',
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        )
    except Exception as e:
        gc.collect()
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


@app.route('/preview-more', methods=['GET'])
def preview_more():
    """Get more rows for preview."""
    try:
        offset = int(request.args.get('offset', 0))
        limit = int(request.args.get('limit', 100))
        
        sale_data = get_rows_as_dicts('sale', limit=limit, offset=offset)
        purchase_data = get_rows_as_dicts('purchase', limit=limit, offset=offset)
        
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM sale")
        sale_total = cursor.fetchone()[0]
        cursor.execute("SELECT COUNT(*) FROM purchase")
        purchase_total = cursor.fetchone()[0]
        conn.close()
        
        return jsonify({
            'sale_data': sale_data,
            'purchase_data': purchase_data,
            'sale_total': sale_total,
            'purchase_total': purchase_total,
        })
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/status', methods=['GET'])
def status():
    """Get current data status."""
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM sale")
        sale_count = cursor.fetchone()[0]
        cursor.execute("SELECT COUNT(*) FROM purchase")
        purchase_count = cursor.fetchone()[0]
        conn.close()
        
        return jsonify({
            'sale_count': sale_count,
            'purchase_count': purchase_count,
            'financial_year': get_financial_year(),
            'has_data': bool(sale_count or purchase_count),
        })
    except Exception:
        return jsonify({
            'sale_count': 0,
            'purchase_count': 0,
            'financial_year': get_financial_year(),
            'has_data': False,
        })


@app.route('/clear', methods=['POST'])
def clear_data():
    """Clear all stored data (fresh start)."""
    try:
        conn = get_db_connection()
        conn.execute("DELETE FROM sale")
        conn.execute("DELETE FROM purchase")
        conn.execute("DROP TABLE IF EXISTS sync_sale_temp")
        conn.execute("DROP TABLE IF EXISTS sync_purchase_temp")
        conn.commit()
        try:
            conn.execute("VACUUM")
        except Exception as vac_err:
            print(f"[VACUUM ERROR] Failed to vacuum DB: {str(vac_err)}", flush=True)
        conn.close()
        
        # Also clean up output excels
        try:
            for f in os.listdir(app.config['UPLOAD_FOLDER']):
                if f.endswith('.xlsx') or f.endswith('.pkl'):
                    os.remove(os.path.join(app.config['UPLOAD_FOLDER'], f))
        except Exception:
            pass
            
        return jsonify({'success': True, 'message': 'All data cleared!'})
    except Exception as e:
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


@app.route('/api/prepare-sync', methods=['POST'])
def prepare_sync():
    """Prepare sync by filtering local data against sheets unique IDs and storing in temp tables."""
    try:
        req_data = request.json or {}
        web_app_url = req_data.get('webAppUrl')
        sheet_name = req_data.get('sheetName')
        mode = req_data.get('mode', 'append')
        
        print(f"\n[SYNC PREPARE] [SYNC] Target Sheet: '{sheet_name}', Mode: '{mode}'...", flush=True)
        direct_active = False
        try:
            from sheets_direct_sync import is_direct_sync_available
            direct_active = is_direct_sync_available()
        except Exception as dir_chk_err:
            print(f"[SYNC PREPARE] Direct sync check note: {dir_chk_err}", flush=True)
            direct_active = False
        if not direct_active and not web_app_url:
            print("[SYNC PREPARE ERROR] [FAIL] Google Web App URL is required (Legacy Mode)", flush=True)
            return jsonify({'error': 'Google Web App URL is required for legacy mode'}), 400
        if not sheet_name:
            print("[SYNC PREPARE ERROR] [FAIL] Target Sheet Name is required", flush=True)
            return jsonify({'error': 'Target Sheet Name is required'}), 400
            
        conn = get_db_connection()
        cursor = conn.cursor()

        # Get count of original records
        cursor.execute("SELECT COUNT(*) FROM sale")
        original_sale_count = cursor.fetchone()[0]
        cursor.execute("SELECT COUNT(*) FROM purchase")
        original_purchase_count = cursor.fetchone()[0]

        existing_sale_ids = set()
        existing_purchase_ids = set()

        sheet_sale_count = 0
        sheet_purchase_count = 0

        used_turso = False
        is_direct = False
        if mode == 'append':
            # 1. Turso First: If Turso has rows for this sheet, check ONLY local keys against Turso (0 sheet download!)
            try:
                t_s_cnt, t_p_cnt = turso_client.get_turso_sheet_counts(sheet_name)
                if t_s_cnt > 0 or t_p_cnt > 0:
                    local_s_keys = [r[0] for r in cursor.execute("SELECT sale_unique_id FROM sale") if r[0]]
                    local_p_keys = [r[0] for r in cursor.execute("SELECT purchase_unique_id FROM purchase") if r[0]]
                    existing_sale_ids = turso_client.find_existing_keys_in_turso(local_s_keys, is_sale=True)
                    existing_purchase_ids = turso_client.find_existing_keys_in_turso(local_p_keys, is_sale=False)
                    sheet_sale_count = t_s_cnt
                    sheet_purchase_count = t_p_cnt
                    used_turso = True
                    del local_s_keys, local_p_keys
                    print(f"[TURSO SYNC PREPARE] Checked against Turso ({t_s_cnt} sales, {t_p_cnt} purchases): matched {len(existing_sale_ids)} sale dups, {len(existing_purchase_ids)} purchase dups.", flush=True)
            except Exception as turso_err:
                print(f"[TURSO SYNC PREPARE] Turso check failed, falling back to Google Sheet: {turso_err}", flush=True)

            # 2. Google Sheet Fallback (when Turso is empty for this sheet)
            if not used_turso:
                try:
                    from sheets_direct_sync import is_direct_sync_available, get_spreadsheet_id_for_target, get_existing_unique_ids_fast
                    if is_direct_sync_available():
                        sid = get_spreadsheet_id_for_target(sheet_name, web_app_url)
                        if sid:
                            print(f"[DIRECT SYNC] Fetching existing unique IDs via Google Sheets API v4 (SID: {sid})...", flush=True)
                            ids_data = get_existing_unique_ids_fast(sid, sheet_name)
                            existing_sale_ids = ids_data['sale_ids']
                            existing_purchase_ids = ids_data['purchase_ids']
                            sheet_sale_count = ids_data['sale_count']
                            sheet_purchase_count = ids_data['purchase_count']
                            is_direct = True
                            print(f"[DIRECT SYNC] Fast IDs fetch complete: {len(existing_sale_ids)} sales, {len(existing_purchase_ids)} purchases.", flush=True)
                except Exception as dir_err:
                    print(f"[DIRECT SYNC] Note on fast unique IDs fetch: {dir_err}", flush=True)

                if not is_direct:
                    try:
                        # Fallback to Google Sheets Web App
                        from urllib.parse import quote
                        url = f"{web_app_url}?action=getExistingUniqueIds&sheetName={quote(sheet_name)}"
                        res = requests.get(url, allow_redirects=False, timeout=120)
                        if res.status_code in [302, 307, 308]:
                            redirect_url = res.headers.get('Location')
                            res = requests.get(redirect_url, timeout=120)

                        if res.status_code == 200:
                            res_data = res.json()
                            if res_data.get('success'):
                                existing_sale_ids = set(str(uid) for uid in res_data.get('saleIds', []))
                                existing_purchase_ids = set(str(uid) for uid in res_data.get('purchaseIds', []))
                                sheet_sale_count = int(res_data.get('saleCount', len(existing_sale_ids)))
                                sheet_purchase_count = int(res_data.get('purchaseCount', len(existing_purchase_ids)))
                    except Exception as e:
                        print(f"Error fetching unique IDs from sheet: {str(e)}", flush=True)
                        # Fallback: check SQLite cache
                        try:
                            cache_conn = sqlite3.connect(_CACHE_DB_PATH)
                            cache_cursor = cache_conn.cursor()
                            cache_cursor.execute("SELECT key FROM sale_cache WHERE sheet_name = ?", (sheet_name,))
                            existing_sale_ids = {str(r[0]) for r in cache_cursor.fetchall()}
                            cache_cursor.execute("SELECT key FROM purchase_cache WHERE sheet_name = ?", (sheet_name,))
                            existing_purchase_ids = {str(r[0]) for r in cache_cursor.fetchall()}
                            cache_conn.close()
                        except Exception as cache_err:
                            print(f"Fallback cache query failed: {str(cache_err)}", flush=True)

        def _populate_sync_temp_sql(src_table, temp_table, keys, uid_col, existing_ids, existing_count):
            conn.execute(f"DROP TABLE IF EXISTS {temp_table}")
            conn.execute(f"CREATE TABLE {temp_table} AS SELECT * FROM {src_table} WHERE 1=0")
            all_cols = ','.join(keys)
            non_no_keys = [k for k in keys if k != 'no']

            if mode == 'append' and existing_ids:
                conn.execute("DROP TABLE IF EXISTS _tmp_existing_uids")
                conn.execute("CREATE TEMP TABLE _tmp_existing_uids (uid TEXT PRIMARY KEY)")
                conn.execute("BEGIN TRANSACTION")
                conn.executemany(
                    "INSERT OR IGNORE INTO _tmp_existing_uids (uid) VALUES (?)",
                    ((str(u).strip().upper(),) for u in existing_ids if u)
                )
                conn.commit()
                existing_ids.clear()
                other_s_cols = ','.join(f"s.{k}" for k in non_no_keys)
                conn.execute(
                    f"INSERT INTO {temp_table} ({all_cols}) "
                    f"SELECT (? + ROW_NUMBER() OVER (ORDER BY s.no ASC)), {other_s_cols} "
                    f"FROM {src_table} s "
                    f"LEFT JOIN _tmp_existing_uids e ON UPPER(TRIM(s.{uid_col})) = e.uid "
                    f"WHERE e.uid IS NULL "
                    f"ORDER BY s.no ASC",
                    (existing_count,)
                )
                conn.execute("DROP TABLE IF EXISTS _tmp_existing_uids")
            else:
                base_no = existing_count if mode == 'append' else 0
                other_cols = ','.join(non_no_keys)
                conn.execute(
                    f"INSERT INTO {temp_table} ({all_cols}) "
                    f"SELECT (? + ROW_NUMBER() OVER (ORDER BY no ASC)), {other_cols} "
                    f"FROM {src_table} "
                    f"ORDER BY no ASC",
                    (base_no,)
                )
            conn.commit()
            return conn.execute(f"SELECT COUNT(*) FROM {temp_table}").fetchone()[0]

        existing_sale_count = max(sheet_sale_count, len(existing_sale_ids)) if mode == 'append' else 0
        inserted_sale = _populate_sync_temp_sql(
            'sale', 'sync_sale_temp', SALE_TABLE_KEYS, 'sale_unique_id',
            existing_sale_ids, existing_sale_count
        )
        skipped_sale = original_sale_count - inserted_sale

        existing_purchase_count = max(sheet_purchase_count, len(existing_purchase_ids)) if mode == 'append' else 0
        inserted_purchase = _populate_sync_temp_sql(
            'purchase', 'sync_purchase_temp', PURCHASE_TABLE_KEYS, 'purchase_unique_id',
            existing_purchase_ids, existing_purchase_count
        )
        skipped_purchase = original_purchase_count - inserted_purchase

        conn.close()

        # Free memory
        del existing_sale_ids, existing_purchase_ids
        gc.collect()
        
        print(f"[SYNC PREPARE SUCCESS] [OK] Ready to sync: {inserted_sale} sales, {inserted_purchase} purchases. (Skipped: {skipped_sale} sales, {skipped_purchase} purchases)", flush=True)
        try:
            from sheets_direct_sync import is_direct_sync_available
            has_direct = is_direct_sync_available()
        except Exception:
            has_direct = False

        return jsonify({
            'success': True,
            'originalSale': original_sale_count,
            'originalPurchase': original_purchase_count,
            'skippedSale': skipped_sale,
            'skippedPurchase': skipped_purchase,
            'toSyncSale': inserted_sale,
            'toSyncPurchase': inserted_purchase,
            'directSync': has_direct
        })
    except Exception as e:
        print(f"[SYNC PREPARE ERROR] [FAIL] Exception in prepare_sync: {str(e)}", flush=True)
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500

@app.route('/api/get-sync-chunk', methods=['GET'])
def get_sync_chunk():
    """Retrieve a paginated chunk of sync data from temp tables as 2D lists."""
    try:
        offset = int(request.args.get('offset', 0))
        limit = int(request.args.get('limit', 2000))
        
        conn = get_db_connection()
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        
        # Verify if tables exist
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='sync_sale_temp'")
        has_sale = cursor.fetchone() is not None
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='sync_purchase_temp'")
        has_purchase = cursor.fetchone() is not None
        
        sale_rows = []
        if has_sale:
            cursor.execute("SELECT * FROM sync_sale_temp ORDER BY no ASC LIMIT ? OFFSET ?", (limit, offset))
            sale_rows = [dict(r) for r in cursor.fetchall()]
            
        purchase_rows = []
        if has_purchase:
            cursor.execute("SELECT * FROM sync_purchase_temp ORDER BY no ASC LIMIT ? OFFSET ?", (limit, offset))
            purchase_rows = [dict(r) for r in cursor.fetchall()]
            
        conn.close()
        
        # Map to 2D list format matching Google Sheets Columns
        sale_keys = [
            'no', 'invoice_no', 'type', 'invoice_date', 'warehouse_name',
            'warehouse_code', 'gst_no', 'order_id', 'item_asin', 'item_sku',
            'item_name', 'hsn_number', 'quantity', 'item_cost', 'gross',
            'igst', 'cgst', 'sgst', 'igst_amt', 'cgst_amt', 'sgst_amt',
            'invoice', 'reason', 'zoho_status', 'invoice_id', 'state_code',
            'sale_unique_id', 'calc_qty', 'calc_cost', 'calc_gross',
            'calc_igst', 'calc_cgst', 'calc_sgst', 'calc_igst_amt',
            'calc_cgst_amt', 'calc_sgst_amt', 'calc_invoice', 'state_code_short'
        ]
        
        purchase_keys = [
            'no', 'invoice_no', 'warehouse_name', 'warehouse_code', 'gst_no',
            'order_id', 'item_asin', 'item_sku', 'item_name', 'hsn_number',
            'quantity', 'item_cost', 'gross', 'igst', 'cgst', 'sgst',
            'igst_amt', 'cgst_amt', 'sgst_amt', 'invoice',
            'purchase_unique_id', 'calc_qty', 'calc_cost', 'calc_gross',
            'calc_igst', 'calc_cgst', 'calc_sgst', 'calc_igst_amt',
            'calc_cgst_amt', 'calc_sgst_amt', 'calc_total_amt'
        ]
        
        sale_rows_2d = [[row.get(k, '') for k in sale_keys] for row in sale_rows]
        purchase_rows_2d = [[row.get(k, '') for k in purchase_keys] for row in purchase_rows]
        
        # Free memory
        del sale_rows, purchase_rows
        import gc
        gc.collect()
        
        return jsonify({
            'success': True,
            'saleRows': sale_rows_2d,
            'purchaseRows': purchase_rows_2d
        })
    except Exception as e:
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


@app.route('/api/send-sync-chunk', methods=['POST'])
def send_sync_chunk():
    """Proxy endpoint to send a batch chunk to Google Apps Script safely without browser CORS issues."""
    try:
        data = request.get_json(force=True, silent=True) or {}
        web_app_url = data.get('webAppUrl')
        payload = data.get('payload')
        
        if not web_app_url or not payload:
            print("[SYNC CHUNK ERROR] [FAIL] Missing webAppUrl or payload in request", flush=True)
            return jsonify({'success': False, 'error': 'Missing webAppUrl or payload'}), 400
            
        try:
            b_idx = int(payload.get('batchIndex', 1))
            b_tot = int(payload.get('totalBatches', 1))
            remaining = max(0, b_tot - b_idx)
        except Exception:
            b_idx = payload.get('batchIndex', '?')
            b_tot = payload.get('totalBatches', '?')
            remaining = '?'

        # Continuous printing in English with live timestamp & remaining batches
        stop_ticker = threading.Event()
        def live_heartbeat():
            while not stop_ticker.wait(2.0):
                now_str = datetime.now().strftime("%I:%M:%S %p")
                print(f"[{now_str}] Updating data to database... (Batch {b_idx}/{b_tot} | Remaining: {remaining})", flush=True)
                
        ticker_thread = threading.Thread(target=live_heartbeat, daemon=True)
        ticker_thread.start()
        
        try:
            compact_body = json.dumps(payload, separators=(',', ':')).encode('utf-8')
            response = requests.post(
                web_app_url,
                data=compact_body,
                headers={'Content-Type': 'application/json'},
                timeout=180
            )
        finally:
            stop_ticker.set()
            ticker_thread.join(timeout=1.0)
        
        if response.status_code != 200:
            return jsonify({'success': False, 'error': f'Google Apps Script returned status {response.status_code}'}), 500
            
        try:
            result = response.json()
        except Exception:
            return jsonify({'success': False, 'error': f'Google Apps Script returned invalid response (HTML/Text): {response.text[:150]}'}), 500

        if result.get('success'):
            now_str = datetime.now().strftime("%I:%M:%S %p")
            print(f"[{now_str}] Updating data to database... (Batch {b_idx}/{b_tot} done | Remaining: {remaining})", flush=True)
        return jsonify(result)
    except Exception as e:
        print(f"[SYNC CHUNK EXCEPTION] [FAIL] {str(e)}", flush=True)
        traceback.print_exc()
        return jsonify({'success': False, 'error': str(e)}), 500



@app.route('/api/direct-sync-init', methods=['POST'])
def direct_sync_init():
    """Initialize sheet capacity, clear data if overwrite, and retrieve starting row indices directly."""
    try:
        from sheets_direct_sync import is_direct_sync_available, get_spreadsheet_id_for_target, ensure_sheet_headers_and_capacity
        if not is_direct_sync_available():
            return jsonify({'success': False, 'error': 'Direct sync credentials not found'}), 400
            
        data = request.json or {}
        sheet_name = data.get('sheetName')
        mode = data.get('mode', 'append')
        to_sync_sale = int(data.get('toSyncSale', 0))
        to_sync_purchase = int(data.get('toSyncPurchase', 0))
        
        sid = get_spreadsheet_id_for_target(sheet_name)
        if not sid:
            return jsonify({'success': False, 'error': f'Could not resolve Google Spreadsheet ID for {sheet_name}'}), 400
            
        res = ensure_sheet_headers_and_capacity(sid, sheet_name, mode, to_sync_sale, to_sync_purchase)
        return jsonify({
            'success': True,
            'tabName': res['tab_name'],
            'saleStartRow': res['sale_start_row'],
            'purchaseStartRow': res['purchase_start_row']
        })
    except Exception as e:
        traceback.print_exc()
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/direct-sync-chunk', methods=['POST'])
def direct_sync_chunk():
    """Ultra-fast direct sync endpoint writing 5,000+ rows directly via Google Sheets API v4."""
    try:
        from sheets_direct_sync import get_spreadsheet_id_for_target, sync_batch_direct_api
        import gc
        from threading import Thread

        data = request.json or {}
        sheet_name = data.get('sheetName')
        offset = int(data.get('offset', 0))
        limit = int(data.get('limit', 5000))
        sale_start_row = int(data.get('saleStartRow', 3))
        purchase_start_row = int(data.get('purchaseStartRow', 3))
        batch_idx = data.get('batchIndex', 1)
        total_batches = data.get('totalBatches', 1)
        
        sid = get_spreadsheet_id_for_target(sheet_name)
        if not sid:
            return jsonify({'success': False, 'error': 'Spreadsheet ID not found'}), 400
            
        conn = get_db_connection()
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        
        cursor.execute("SELECT * FROM sync_sale_temp ORDER BY no ASC LIMIT ? OFFSET ?", (limit, offset))
        sale_rows = [dict(r) for r in cursor.fetchall()]
        
        cursor.execute("SELECT * FROM sync_purchase_temp ORDER BY no ASC LIMIT ? OFFSET ?", (limit, offset))
        purchase_rows = [dict(r) for r in cursor.fetchall()]
        conn.close()
        
        sale_keys = [
            'no', 'invoice_no', 'type', 'invoice_date', 'warehouse_name',
            'warehouse_code', 'gst_no', 'order_id', 'item_asin', 'item_sku',
            'item_name', 'hsn_number', 'quantity', 'item_cost', 'gross',
            'igst', 'cgst', 'sgst', 'igst_amt', 'cgst_amt', 'sgst_amt',
            'invoice', 'reason', 'zoho_status', 'invoice_id', 'state_code',
            'sale_unique_id', 'calc_qty', 'calc_cost', 'calc_gross',
            'calc_igst', 'calc_cgst', 'calc_sgst', 'calc_igst_amt',
            'calc_cgst_amt', 'calc_sgst_amt', 'calc_invoice', 'state_code_short'
        ]
        
        purchase_keys = [
            'no', 'invoice_no', 'warehouse_name', 'warehouse_code', 'gst_no',
            'order_id', 'item_asin', 'item_sku', 'item_name', 'hsn_number',
            'quantity', 'item_cost', 'gross', 'igst', 'cgst', 'sgst',
            'igst_amt', 'cgst_amt', 'sgst_amt', 'invoice',
            'purchase_unique_id', 'calc_qty', 'calc_cost', 'calc_gross',
            'calc_igst', 'calc_cgst', 'calc_sgst', 'calc_igst_amt',
            'calc_cgst_amt', 'calc_sgst_amt', 'calc_total_amt'
        ]
        
        sale_rows_2d = [[r.get(k, '') for k in sale_keys] for r in sale_rows]
        purchase_rows_2d = [[r.get(k, '') for k in purchase_keys] for r in purchase_rows]
        
        now_str = datetime.now().strftime("%I:%M:%S %p")
        print(f"[{now_str}] [DIRECT SYNC API] Writing Batch {batch_idx}/{total_batches} ({len(sale_rows_2d)} sales, {len(purchase_rows_2d)} purchases) directly to Google Sheets API...", flush=True)
        
        res = sync_batch_direct_api(sid, sheet_name, sale_rows_2d, purchase_rows_2d, sale_start_row, purchase_start_row)
        
        # Note: Auto-sync to Supabase is turned off as per user preference (manual sync only via Cache Manager)
        
        del sale_rows, purchase_rows, sale_rows_2d, purchase_rows_2d
        gc.collect()
        
        return jsonify({
            'success': True,
            'batchIndex': batch_idx,
            'totalBatches': total_batches,
            'nextSaleStartRow': res['nextSaleStartRow'],
            'nextPurchaseStartRow': res['nextPurchaseStartRow']
        })
    except Exception as e:
        traceback.print_exc()
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/get-sync-data', methods=['POST'])
def get_sync_data():
    """Fallback get-sync-data using SQLite (returns all sync rows)."""
    try:
        req_data = request.json or {}
        web_app_url = req_data.get('webAppUrl')
        sheet_name = req_data.get('sheetName')
        mode = req_data.get('mode', 'append')
        
        # Call prepare_sync logic and fetch all rows from temp tables
        # This keeps compatibility with anything expecting this endpoint
        # but loads from SQLite.
        prepare_res = prepare_sync()
        if prepare_res.status_code != 200:
            return prepare_res
            
        conn = get_db_connection()
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        
        cursor.execute("SELECT * FROM sync_sale_temp ORDER BY no ASC")
        sale_rows = [dict(r) for r in cursor.fetchall()]
        cursor.execute("SELECT * FROM sync_purchase_temp ORDER BY no ASC")
        purchase_rows = [dict(r) for r in cursor.fetchall()]
        
        cursor.execute("SELECT COUNT(*) FROM sale")
        original_sale = cursor.fetchone()[0]
        cursor.execute("SELECT COUNT(*) FROM purchase")
        original_purchase = cursor.fetchone()[0]
        conn.close()
        
        sale_keys = [
            'no', 'invoice_no', 'type', 'invoice_date', 'warehouse_name',
            'warehouse_code', 'gst_no', 'order_id', 'item_asin', 'item_sku',
            'item_name', 'hsn_number', 'quantity', 'item_cost', 'gross',
            'igst', 'cgst', 'sgst', 'igst_amt', 'cgst_amt', 'sgst_amt',
            'invoice', 'reason', 'zoho_status', 'invoice_id', 'state_code',
            'sale_unique_id', 'calc_qty', 'calc_cost', 'calc_gross',
            'calc_igst', 'calc_cgst', 'calc_sgst', 'calc_igst_amt',
            'calc_cgst_amt', 'calc_sgst_amt', 'calc_invoice', 'state_code_short'
        ]
        
        purchase_keys = [
            'no', 'invoice_no', 'warehouse_name', 'warehouse_code', 'gst_no',
            'order_id', 'item_asin', 'item_sku', 'item_name', 'hsn_number',
            'quantity', 'item_cost', 'gross', 'igst', 'cgst', 'sgst',
            'igst_amt', 'cgst_amt', 'sgst_amt', 'invoice',
            'purchase_unique_id', 'calc_qty', 'calc_cost', 'calc_gross',
            'calc_igst', 'calc_cgst', 'calc_sgst', 'calc_igst_amt',
            'calc_cgst_amt', 'calc_sgst_amt', 'calc_total_amt'
        ]
        
        sale_rows_2d = [[row.get(k, '') for k in sale_keys] for row in sale_rows]
        purchase_rows_2d = [[row.get(k, '') for k in purchase_keys] for row in purchase_rows]
        
        skipped_sale = original_sale - len(sale_rows)
        skipped_purchase = original_purchase - len(purchase_rows)
        
        return jsonify({
            'success': True,
            'saleRows': sale_rows_2d,
            'purchaseRows': purchase_rows_2d,
            'originalSale': original_sale,
            'originalPurchase': original_purchase,
            'skippedSale': skipped_sale,
            'skippedPurchase': skipped_purchase,
            'toSyncSale': len(sale_rows_2d),
            'toSyncPurchase': len(purchase_rows_2d),
        })
    except Exception as e:
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


@app.route('/sync-sheet', methods=['POST'])
def sync_sheet():
    """Fallback sync-sheet using SQLite."""
    try:
        req_data = request.json or {}
        web_app_url = req_data.get('webAppUrl')
        sheet_name = req_data.get('sheetName')
        mode = req_data.get('mode', 'append')
        
        sync_data_res = get_sync_data()
        if sync_data_res.status_code != 200:
            return sync_data_res
            
        sync_data = sync_data_res.json
        sale_rows_2d = sync_data.get('saleRows', [])
        purchase_rows_2d = sync_data.get('purchaseRows', [])
        
        payload = {
            'action': 'writeData',
            'sheetName': sheet_name,
            'saleRows': sale_rows_2d,
            'purchaseRows': purchase_rows_2d,
            'isAppend': (mode == 'append')
        }
        
        compact_body = json.dumps(payload, separators=(',', ':')).encode('utf-8')
        req_headers = {'Content-Type': 'application/json'}
        response = requests.post(web_app_url, data=compact_body, headers=req_headers, allow_redirects=False)
        if response.status_code in [302, 307, 308]:
            redirect_url = response.headers.get('Location')
            response = requests.post(redirect_url, data=compact_body, headers=req_headers)
            
        if response.status_code != 200:
            return jsonify({'error': f'Failed to write to Google Sheets. Status code: {response.status_code}'}), 500
            
        result = response.json()
        if not result.get('success'):
            return jsonify({'error': result.get('error', 'Unknown error writing to Google Sheets')}), 500
            
        return jsonify({
            'success': True,
            'message': result.get('message', 'Data synced successfully!'),
            'saleRows': result.get('saleRows', 0),
            'purchaseRows': result.get('purchaseRows', 0)
        })
    except Exception as e:
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500

if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    app.run(debug=False, use_reloader=False, threaded=True, host='0.0.0.0', port=port)
