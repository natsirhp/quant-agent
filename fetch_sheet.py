"""Download the Investment_Tracker Google Sheet and write full-precision JSON + Markdown.

    python fetch_sheet.py work/portfolio.md                      # Google Sheets API v4 (.xlsx fallback)
    python fetch_sheet.py work/portfolio.md --json out.json      # explicit JSON output path
    python fetch_sheet.py work/portfolio.md --gsheets-cli <ID>   # use connected Antigravity gsheets CLI
    python fetch_sheet.py work/portfolio.md --xlsx local.xlsx    # read a local .xlsx export instead

Environment (service-account mode):
  GOOGLE_SERVICE_ACCOUNT_JSON  the full JSON key of a Google service account
                               that the sheet is shared with as Viewer
  GOOGLE_SHEET_ID              the ID from the sheet's URL (/spreadsheets/d/<ID>/edit)
"""

from __future__ import annotations

import argparse
import datetime as dt
import io
import json
import math
import os
import re
import subprocess
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import openpyxl
import requests

TABS = ["Dashboard", "Holdings", "Transactions", "Prices", "Monthly", "PnL_History", "Lists"]
REQUIRED_TABS = {"Dashboard", "Holdings", "Transactions", "Prices", "Monthly"}
OPTIONAL_TABS = {"PnL_History", "Lists"}

XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
EXCEL_EPOCH = dt.date(1899, 12, 30)
WIB_TZ = ZoneInfo("Asia/Jakarta")

ERROR_TOKENS = {
    "#N/A",
    "#N/A N/A",
    "#REF!",
    "#DIV/0!",
    "#VALUE!",
    "#NAME?",
    "#NUM!",
    "#ERROR!",
    "#NULL!",
}

APR_RE = re.compile(
    r"(?:\bAPR\s*([0-9]+(?:\.[0-9]+)?)\s*%|\b([0-9]+(?:\.[0-9]+)?)\s*%\s*APR\b)",
    re.IGNORECASE,
)
KNOWN_CURRENCIES = {"IDR", "USD", "SGD", "CHF", "EUR", "GBP", "JPY", "AUD", "HKD", "CNY"}

NOTE_RANGES = [
    "Dashboard!A1:E45",
    "Holdings!A1:N40",
    "Transactions!A1:Q500",
    "Prices!A1:G45",
    "Monthly!A1:I40",
]


def _col_letter(idx_1based: int) -> str:
    res = ""
    n = idx_1based
    while n > 0:
        n, rem = divmod(n - 1, 26)
        res = chr(65 + rem) + res
    return res


def _range_for_tab(tab: str) -> str:
    if tab == "PnL_History":
        return f"'{tab}'!A1:AN1000"
    return f"'{tab}'!A1:Z2004"


def is_error_token(v: Any) -> bool:
    if not isinstance(v, str):
        return False
    u = v.strip().upper()
    return u in ERROR_TOKENS or u.startswith("#N/A ") or u.startswith("#N/A(")


def parse_number(v: Any) -> tuple[float | int | None, str | None]:
    """Return (numeric_value, error_token) without rounding or truncating floats."""
    if v is None or isinstance(v, bool):
        return None, None
    if isinstance(v, (int, float)):
        if math.isnan(v) or math.isinf(v):
            return None, str(v)
        return v, None
    if isinstance(v, str):
        s = v.strip()
        if s == "":
            return None, None
        if is_error_token(s):
            u = s.upper()
            return None, "#N/A" if u.startswith("#N/A") else u
        try:
            if re.fullmatch(r"-?\d+", s):
                return int(s), None
            num = float(s)
            if math.isnan(num) or math.isinf(num):
                return None, s
            return num, None
        except ValueError:
            return None, None
    return None, None


def parse_date(v: Any) -> str | None:
    """Convert Excel serial dates, date/datetime objects, or ISO strings to YYYY-MM-DD."""
    if v is None or v == "" or isinstance(v, bool):
        return None
    if isinstance(v, dt.datetime):
        return v.date().isoformat()
    if isinstance(v, dt.date):
        return v.isoformat()
    if isinstance(v, (int, float)):
        if math.isnan(v) or math.isinf(v):
            return None
        if 1 <= v <= 2958465:
            return (EXCEL_EPOCH + dt.timedelta(days=int(math.floor(v)))).isoformat()
        return None
    if isinstance(v, str):
        s = v.strip()
        if not s or is_error_token(s):
            return None
        m = re.match(r"^(\d{4}-\d{2}-\d{2})", s)
        if m:
            try:
                dt.date.fromisoformat(m.group(1))
                return m.group(1)
            except ValueError:
                return None
    return None


def parse_apr(text: str | None) -> float | None:
    if not text:
        return None
    m = APR_RE.search(text)
    if not m:
        return None
    num_str = m.group(1) if m.group(1) is not None else m.group(2)
    return float(Decimal(num_str) / Decimal(100))


def fmt_full(v: Any, is_date_col: bool = False) -> str:
    """Format cell value for portfolio.md at full precision (zero rounding)."""
    if v is None or v == "":
        return ""
    if isinstance(v, bool):
        return str(v)
    if is_date_col:
        d = parse_date(v)
        if d is not None:
            return d
    if isinstance(v, dt.datetime):
        return v.date().isoformat() if v.time() == dt.time() else v.isoformat(sep=" ")
    if isinstance(v, dt.date):
        return v.isoformat()
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        if math.isnan(v) or math.isinf(v):
            return str(v)
        if v.is_integer():
            return str(int(v))
        return str(v)
    return str(v).replace("|", "/").replace("\r\n", " ").replace("\r", " ").replace("\n", " ")


def _str_val(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return str(v)
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v).strip()


def _get_cell(row: list[Any], idx: int | None) -> Any:
    if idx is None or idx < 0 or idx >= len(row):
        return None
    return row[idx]


def _validate_service_account_json(key_json: str) -> dict[str, Any]:
    try:
        info = json.loads(key_json)
    except json.JSONDecodeError as exc:
        sys.exit(f"Invalid GOOGLE_SERVICE_ACCOUNT_JSON (not valid JSON): {exc}")
    if not isinstance(info, dict) or info.get("type") != "service_account":
        sys.exit(
            "Invalid GOOGLE_SERVICE_ACCOUNT_JSON: expected a JSON object with "
            '"type": "service_account".'
        )
    return info


def _get_credentials(key_json: str, scopes: list[str]) -> str:
    from google.auth.transport.requests import Request
    from google.oauth2 import service_account

    info = _validate_service_account_json(key_json)
    try:
        creds = service_account.Credentials.from_service_account_info(
            info,
            scopes=scopes,
        )
    except (ValueError, TypeError, KeyError) as exc:
        sys.exit(f"Invalid GOOGLE_SERVICE_ACCOUNT_JSON: {exc}")
    creds.refresh(Request())
    return creds.token


def download_xlsx(sheet_id: str, key_json: str, token: str | None = None) -> bytes:
    if token is None:
        token = _get_credentials(key_json, ["https://www.googleapis.com/auth/drive.readonly"])
    r = requests.get(
        f"https://www.googleapis.com/drive/v3/files/{sheet_id}/export",
        params={"mimeType": XLSX_MIME},
        headers={"Authorization": f"Bearer {token}"},
        timeout=120,
    )
    if r.status_code == 404:
        sys.exit(
            "Sheet not found: share it with the service account's email (Viewer) "
            "and check GOOGLE_SHEET_ID."
        )
    if r.status_code == 403:
        sys.exit(
            f"Google refused access (403). Is the Google Drive API enabled for the "
            f"service account's project? {r.text[:300]}"
        )
    r.raise_for_status()
    return r.content


def _extract_a1_start_row(range_str: str) -> int:
    # e.g. "Dashboard!A1:E45" -> 1, "'Holdings'!A1:N40" -> 1
    m = re.search(r"![A-Z]+(\d+)", range_str)
    return int(m.group(1)) if m else 1


def _extract_a1_start_col(range_str: str) -> int:
    m = re.search(r"!([A-Z]+)\d+", range_str)
    if not m:
        return 1
    col = 0
    for ch in m.group(1):
        col = col * 26 + (ord(ch) - 64)
    return col


def fetch_via_sheets_api(
    sheet_id: str, key_json: str
) -> tuple[dict[str, list[list[Any]]], dict[str, str], str | None, list[str]]:
    """Fetch tabs via Google Sheets API v4 (UNFORMATTED_VALUE + SERIAL_NUMBER) + bounded notes."""
    warnings: list[str] = []
    token = _get_credentials(
        key_json,
        [
            "https://www.googleapis.com/auth/spreadsheets.readonly",
            "https://www.googleapis.com/auth/drive.readonly",
        ],
    )
    headers = {"Authorization": f"Bearer {token}"}
    base_url = f"https://sheets.googleapis.com/v4/spreadsheets/{sheet_id}"

    def _batch_get(tabs_to_fetch: list[str]) -> requests.Response:
        params: list[tuple[str, str]] = [
            ("valueRenderOption", "UNFORMATTED_VALUE"),
            ("dateTimeRenderOption", "SERIAL_NUMBER"),
        ]
        for tab in tabs_to_fetch:
            params.append(("ranges", _range_for_tab(tab)))
        return requests.get(f"{base_url}/values:batchGet", params=params, headers=headers, timeout=60)

    resp = _batch_get(TABS)
    if resp.status_code == 400 and "Unable to parse range" in resp.text:
        # Optional tab (e.g., PnL_History or Lists) may not exist; discover existing tabs via metadata.
        meta_resp = requests.get(
            base_url,
            params={"fields": "sheets.properties.title"},
            headers=headers,
            timeout=30,
        )
        if meta_resp.status_code == 200:
            existing = {
                s["properties"]["title"]
                for s in meta_resp.json().get("sheets", [])
                if "properties" in s and "title" in s["properties"]
            }
            tabs_to_fetch = [t for t in TABS if t in existing]
            missing_opt = [t for t in OPTIONAL_TABS if t not in existing]
            if missing_opt:
                warnings.append(f"Optional tab(s) absent from spreadsheet: {', '.join(sorted(missing_opt))}")
            resp = _batch_get(tabs_to_fetch)

    if resp.status_code != 200:
        raise RuntimeError(f"Sheets API v4 batchGet failed with HTTP {resp.status_code}: {resp.text[:300]}")

    payload = resp.json()
    raw_tabs: dict[str, list[list[Any]]] = {}
    for vr in payload.get("valueRanges", []):
        rng = vr.get("range", "")
        tab_name = rng.split("!", 1)[0].strip("'")
        raw_tabs[tab_name] = vr.get("values", [])

    # Bounded metadata & cell notes fetch (soft warning on failure)
    cell_notes: dict[str, str] = {}
    spreadsheet_locale: str | None = None
    try:
        meta_params: list[tuple[str, str]] = [
            ("fields", "properties(title,locale,timeZone),sheets(properties(sheetId,title),data(startRow,startColumn,rowData.values(note)))")
        ]
        for nr in NOTE_RANGES:
            nr_tab = nr.split("!", 1)[0].strip("'")
            if nr_tab in raw_tabs:
                meta_params.append(("ranges", nr))
        meta_resp = requests.get(base_url, params=meta_params, headers=headers, timeout=60)
        if meta_resp.status_code == 200:
            meta_json = meta_resp.json()
            spreadsheet_locale = meta_json.get("properties", {}).get("locale")
            for sheet in meta_json.get("sheets", []):
                title = sheet.get("properties", {}).get("title", "")
                for grid in sheet.get("data", []):
                    start_row = int(grid.get("startRow", 0)) + 1
                    start_col = int(grid.get("startColumn", 0)) + 1
                    for r_offset, row_obj in enumerate(grid.get("rowData", [])):
                        for c_offset, cell_obj in enumerate(row_obj.get("values", [])):
                            note = cell_obj.get("note")
                            if note:
                                ref = f"{title}!{_col_letter(start_col + c_offset)}{start_row + r_offset}"
                                cell_notes[ref] = str(note)
        else:
            warnings.append(
                f"Sheets API metadata/notes fetch returned HTTP {meta_resp.status_code}; continuing without hover notes."
            )
    except Exception as exc:
        warnings.append(f"Sheets API metadata/notes fetch failed ({exc}); continuing without hover notes.")

    return raw_tabs, cell_notes, spreadsheet_locale, warnings


def parse_xlsx_bytes(xlsx_bytes: bytes) -> tuple[dict[str, list[list[Any]]], dict[str, str]]:
    wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), data_only=True)
    raw_tabs: dict[str, list[list[Any]]] = {}
    cell_notes: dict[str, str] = {}

    for name in TABS:
        if name not in wb.sheetnames:
            continue
        ws = wb[name]
        rows: list[list[Any]] = []
        for r_idx, row in enumerate(ws.iter_rows(values_only=False), start=1):
            row_vals: list[Any] = []
            for c_idx, cell in enumerate(row, start=1):
                val = cell.value
                row_vals.append(val)
                if cell.comment and cell.comment.text:
                    ref = f"{name}!{_col_letter(c_idx)}{r_idx}"
                    cell_notes[ref] = cell.comment.text.strip()
            rows.append(row_vals)
        raw_tabs[name] = rows

    return raw_tabs, cell_notes


_NO_NEW_BUYS_RE = re.compile(r"\bno\s+new\s+buys?\b", re.IGNORECASE)
_NO_NEW_BUYS_LIST_HDR_RE = re.compile(r"\bno\s+new\s+buys?\s*(?::|\bin\b|\bfor\b)", re.IGNORECASE)


def _split_top_level(text: str, seps: tuple[str, ...]) -> list[str]:
    clauses: list[str] = []
    buf: list[str] = []
    depth = 0
    for ch in text:
        if ch == "(":
            depth += 1
            buf.append(ch)
        elif ch == ")":
            depth = max(0, depth - 1)
            buf.append(ch)
        elif ch in seps and depth == 0:
            clause = "".join(buf).strip()
            if clause:
                clauses.append(clause)
            buf = []
        else:
            buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        clauses.append(tail)
    return clauses


def _extract_top_level_parens(text: str) -> tuple[str, list[str]]:
    """Return (text_with_parens_removed, list_of_top_level_paren_contents)."""
    outer_buf: list[str] = []
    parens: list[str] = []
    inner_buf: list[str] = []
    depth = 0
    for ch in text:
        if ch == "(":
            if depth == 0:
                inner_buf = []
            else:
                inner_buf.append(ch)
            depth += 1
        elif ch == ")":
            if depth > 0:
                depth -= 1
                if depth == 0:
                    parens.append("".join(inner_buf).strip())
                    outer_buf.append(" ")
                else:
                    inner_buf.append(ch)
            else:
                outer_buf.append(ch)
        elif depth > 0:
            inner_buf.append(ch)
        else:
            outer_buf.append(ch)
    if depth > 0 and inner_buf:
        parens.append("".join(inner_buf).strip())
    return " ".join("".join(outer_buf).split()), parens


def parse_no_new_buys_currencies(rules_text: str, known_ccys: set[str] | None = None) -> list[str]:
    if not rules_text:
        return []
    allowed = (known_ccys or set()) | KNOWN_CURRENCIES
    found: list[str] = []

    def _add_tokens(s: str) -> None:
        for tok in re.findall(r"\b([A-Z]{3,5})\b", s):
            if tok in allowed and tok not in found:
                found.append(tok)

    def _process_segment(segment: str) -> None:
        in_list = False
        for clause in _split_top_level(segment, (",",)):
            outer, parens = _extract_top_level_parens(clause)
            outer_has_rule = bool(_NO_NEW_BUYS_RE.search(outer))
            parens_have_rule_without_ccy = False

            for inner in parens:
                if _NO_NEW_BUYS_RE.search(inner):
                    inner_found = parse_no_new_buys_currencies(inner, allowed)
                    if inner_found:
                        for tok in inner_found:
                            if tok not in found:
                                found.append(tok)
                    else:
                        parens_have_rule_without_ccy = True

            if outer_has_rule:
                _add_tokens(outer)
                in_list = bool(_NO_NEW_BUYS_LIST_HDR_RE.search(outer)) or "%" not in clause
            elif parens_have_rule_without_ccy:
                _add_tokens(outer)
                in_list = False
            elif in_list:
                if not re.search(r"%|\bbuys?\b|\btarget\b|\ballow\b", clause, re.IGNORECASE):
                    _add_tokens(outer)
                else:
                    in_list = False

    for sentence in _split_top_level(rules_text, (".", ";")):
        _process_segment(sentence)

    return found


def parse_dashboard(rows: list[list[Any]]) -> tuple[dict[str, Any], str | None]:
    kpis: dict[str, float | int | None] = {
        "net_invested_idr": None,
        "portfolio_value_idr": None,
        "gain_loss_idr": None,
        "gain_loss_pct": None,
        "div_int_all_time_idr": None,
        "div_int_ytd_idr": None,
        "total_return_pct": None,
        "portfolio_value_usd": None,
    }
    plan_vs_actual: dict[str, float | int | None] = {
        "plan_cumul_idr": None,
        "actual_cumul_idr": None,
        "diff_idr": None,
    }
    kpi_map = {
        "net invested (idr)": "net_invested_idr",
        "portfolio value (idr)": "portfolio_value_idr",
        "gain / loss (idr)": "gain_loss_idr",
        "gain / loss %": "gain_loss_pct",
        "dividends + interest, all time (idr)": "div_int_all_time_idr",
        "dividends + interest, this year (idr)": "div_int_ytd_idr",
        "total return % (incl. dividends)": "total_return_pct",
        "portfolio value (usd)": "portfolio_value_usd",
    }
    plan_map = {
        "plan cumulative to this month (idr)": "plan_cumul_idr",
        "actual cumulative to this month (idr)": "actual_cumul_idr",
        "ahead / (behind) plan (idr)": "diff_idr",
    }

    as_of: str | None = None
    asset_classes: list[dict[str, Any]] = []
    currency_targets: dict[str, dict[str, Any]] = {}
    rules_text = ""
    errors: list[str] = []

    i = 0
    while i < len(rows):
        row = rows[i]
        a = _str_val(_get_cell(row, 0))
        a_low = a.lower()

        if a_low == "as of":
            d = parse_date(_get_cell(row, 1))
            if d:
                as_of = d

        if a_low in kpi_map:
            field = kpi_map[a_low]
            num, err = parse_number(_get_cell(row, 1))
            kpis[field] = num
            if err is not None:
                errors.append(f"kpis.{field}:{err}")

        if a_low in plan_map:
            field = plan_map[a_low]
            num, err = parse_number(_get_cell(row, 1))
            plan_vs_actual[field] = num
            if err is not None:
                errors.append(f"plan_vs_actual.{field}:{err}")

        if a_low == "asset class" and _str_val(_get_cell(row, 1)).lower() == "value (idr)":
            headers = [_str_val(c).lower() for c in row]
            idx_val = next((j for j, h in enumerate(headers) if h == "value (idr)"), 1)
            idx_net = next((j for j, h in enumerate(headers) if "net invested" in h), 2)
            idx_gl = next((j for j, h in enumerate(headers) if "gain" in h), 3)
            idx_w = next((j for j, h in enumerate(headers) if "weight" in h), 4)
            i += 1
            while i < len(rows):
                sub = rows[i]
                name = _str_val(_get_cell(sub, 0))
                if not name:
                    break
                if name.lower() == "total":
                    break
                val_idr, err_val = parse_number(_get_cell(sub, idx_val))
                net_idr, err_net = parse_number(_get_cell(sub, idx_net))
                gl_idr, err_gl = parse_number(_get_cell(sub, idx_gl))
                wt, err_w = parse_number(_get_cell(sub, idx_w))
                for col_name, err in (
                    ("value_idr", err_val),
                    ("net_invested_idr", err_net),
                    ("gain_loss_idr", err_gl),
                    ("weight", err_w),
                ):
                    if err is not None:
                        errors.append(f"asset_classes.{name}.{col_name}:{err}")
                asset_classes.append(
                    {
                        "asset_class": name,
                        "value_idr": val_idr,
                        "net_invested_idr": net_idr,
                        "gain_loss_idr": gl_idr,
                        "weight": wt,
                    }
                )
                i += 1
            continue

        if a_low == "currency exposure" and _str_val(_get_cell(row, 1)).lower() == "value (idr)":
            headers = [_str_val(c).lower() for c in row]
            idx_val = next((j for j, h in enumerate(headers) if h == "value (idr)"), 1)
            idx_w = next((j for j, h in enumerate(headers) if "weight" in h), 2)
            idx_t = next((j for j, h in enumerate(headers) if "target" in h), 3)
            i += 1
            while i < len(rows):
                sub = rows[i]
                ccy = _str_val(_get_cell(sub, 0))
                if not ccy or ccy.lower().startswith("targets"):
                    break
                if ccy.lower() == "total":
                    break
                if not re.fullmatch(r"[A-Z]{3,5}", ccy):
                    break
                val_idr, err_val = parse_number(_get_cell(sub, idx_val))
                wt, err_w = parse_number(_get_cell(sub, idx_w))
                tgt, err_t = parse_number(_get_cell(sub, idx_t))
                for col_name, err in (
                    ("value_idr", err_val),
                    ("weight", err_w),
                    ("target", err_t),
                ):
                    if err is not None:
                        errors.append(f"currency_targets.{ccy}.{col_name}:{err}")
                currency_targets[ccy] = {
                    "value_idr": val_idr,
                    "weight": wt,
                    "target": tgt,
                }
                i += 1
            continue

        if a_low.startswith("targets") or _NO_NEW_BUYS_RE.search(a):
            rules_text = a

        i += 1

    no_new_buys = parse_no_new_buys_currencies(rules_text, set(currency_targets.keys()))
    dashboard = {
        "kpis": kpis,
        "plan_vs_actual": plan_vs_actual,
        "asset_classes": asset_classes,
        "currency_targets": currency_targets,
        "rules_text": rules_text,
        "no_new_buys_currencies": no_new_buys,
        "errors": errors,
    }
    return dashboard, as_of


def _find_header_row(rows: list[list[Any]], required_tokens: set[str]) -> tuple[int, dict[str, int]]:
    for r_idx, row in enumerate(rows):
        lowered = [_str_val(c).lower() for c in row]
        col_map = {name: c_idx for c_idx, name in enumerate(lowered) if name}
        if required_tokens.issubset(col_map.keys()):
            return r_idx, col_map
    return -1, {}


def _num_with_error(
    row: list[Any], col_idx: int | None, field: str, errors: list[str]
) -> float | int | None:
    val, err = parse_number(_get_cell(row, col_idx))
    if err is not None:
        errors.append(f"{field}:{err}")
    return val


def parse_holdings(rows: list[list[Any]]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    hdr_idx, col_map = _find_header_row(rows, {"ticker", "asset class", "currency"})
    if hdr_idx < 0:
        return [], {}

    def _col(*candidates: str) -> int | None:
        for cand in candidates:
            if cand in col_map:
                return col_map[cand]
        return None

    idx_ticker = _col("ticker")
    idx_class = _col("asset class")
    idx_ccy = _col("currency")
    idx_units = _col("units held", "units")
    idx_net = _col("net invested (idr)")
    idx_price = _col("price (native)")
    idx_val_nat = _col("value (native)")
    idx_fx = _col("fx to idr")
    idx_val_idr = _col("value (idr)")
    idx_gl_idr = _col("gain / loss (idr)")
    idx_gl_pct = _col("gain / loss %")
    idx_div = _col("dividends + interest (idr)")
    idx_tot_ret = _col("total return %")
    idx_weight = _col("weight")

    holdings: list[dict[str, Any]] = []
    holdings_total: dict[str, Any] = {}

    for r_idx in range(hdr_idx + 1, len(rows)):
        row = rows[r_idx]
        row_num = r_idx + 1
        ticker = _str_val(_get_cell(row, idx_ticker))
        if not ticker:
            # Skip blank template rows (e.g., rows 20..28) without stopping before USD-IBKR
            continue
        if ticker.lower() == "total":
            tot_errs: list[str] = []
            holdings_total = {
                "net_invested_idr": _num_with_error(row, idx_net, "net_invested_idr", tot_errs),
                "value_idr": _num_with_error(row, idx_val_idr, "value_idr", tot_errs),
                "gain_loss_idr": _num_with_error(row, idx_gl_idr, "gain_loss_idr", tot_errs),
                "gain_loss_pct": _num_with_error(row, idx_gl_pct, "gain_loss_pct", tot_errs),
                "div_int_idr": _num_with_error(row, idx_div, "div_int_idr", tot_errs),
                "total_return_pct": _num_with_error(row, idx_tot_ret, "total_return_pct", tot_errs),
            }
            if tot_errs:
                holdings_total["errors"] = tot_errs
            break

        errs: list[str] = []
        item = {
            "row": row_num,
            "ticker": ticker,
            "asset_class": _str_val(_get_cell(row, idx_class)),
            "currency": _str_val(_get_cell(row, idx_ccy)),
            "units": _num_with_error(row, idx_units, "units", errs),
            "net_invested_idr": _num_with_error(row, idx_net, "net_invested_idr", errs),
            "price_native": _num_with_error(row, idx_price, "price_native", errs),
            "value_native": _num_with_error(row, idx_val_nat, "value_native", errs),
            "fx": _num_with_error(row, idx_fx, "fx", errs),
            "value_idr": _num_with_error(row, idx_val_idr, "value_idr", errs),
            "gain_loss_idr": _num_with_error(row, idx_gl_idr, "gain_loss_idr", errs),
            "gain_loss_pct": _num_with_error(row, idx_gl_pct, "gain_loss_pct", errs),
            "div_int_idr": _num_with_error(row, idx_div, "div_int_idr", errs),
            "total_return_pct": _num_with_error(row, idx_tot_ret, "total_return_pct", errs),
            "weight": _num_with_error(row, idx_weight, "weight", errs),
            "errors": errs,
        }
        holdings.append(item)

    return holdings, holdings_total


def parse_transactions(rows: list[list[Any]], cell_notes: dict[str, str] | None = None) -> list[dict[str, Any]]:
    hdr_idx, _ = _find_header_row(rows, {"date", "ticker", "type"})
    if hdr_idx < 0:
        return []

    headers = [_str_val(c).lower() for c in rows[hdr_idx]]

    def _find_exact(name: str) -> int | None:
        for idx, h in enumerate(headers):
            if h == name:
                return idx
        return None

    idx_date = _find_exact("date")
    idx_plat = _find_exact("platform")
    idx_class = _find_exact("asset class")
    idx_ticker = _find_exact("ticker")
    idx_type = _find_exact("type")
    idx_units = _find_exact("units")
    idx_price = _find_exact("price (native)")
    idx_ccy = _find_exact("currency")
    idx_amt_opt = _find_exact("amount (native), optional")
    idx_fx_opt = _find_exact("fx to idr, optional")
    idx_amt_used = _find_exact("amount (native)")
    idx_fx_used = _find_exact("fx used")
    idx_amt_idr = _find_exact("amount (idr)")
    idx_net_inv = _find_exact("net invested (idr)")
    idx_units_chg = _find_exact("units held change")
    idx_note = _find_exact("note")

    txns: list[dict[str, Any]] = []
    for r_idx in range(hdr_idx + 1, len(rows)):
        row = rows[r_idx]
        row_num = r_idx + 1
        ticker = _str_val(_get_cell(row, idx_ticker))
        if not ticker:
            continue

        date_iso = parse_date(_get_cell(row, idx_date))
        ccy = _str_val(_get_cell(row, idx_ccy))
        errs: list[str] = []

        fx_opt_val, fx_opt_err = parse_number(_get_cell(row, idx_fx_opt))
        if fx_opt_err is not None:
            fx_opt_missing = False
            errs.append(f"fx_opt:{fx_opt_err}")
        elif fx_opt_val is None and ccy and ccy.upper() != "IDR":
            fx_opt_missing = True
        else:
            fx_opt_missing = False

        note_text = _str_val(_get_cell(row, idx_note))
        hover_notes: list[str] = []
        if cell_notes:
            if idx_note is not None:
                hn = cell_notes.get(f"Transactions!{_col_letter(idx_note + 1)}{row_num}", "").strip()
                if hn:
                    hover_notes.append(hn)
            if idx_ticker is not None:
                ht = cell_notes.get(f"Transactions!{_col_letter(idx_ticker + 1)}{row_num}", "").strip()
                if ht:
                    hover_notes.append(ht)
        combined_note = "; ".join(dict.fromkeys(x for x in (note_text, *hover_notes) if x))

        tx = {
            "row": row_num,
            "date": date_iso,
            "platform": _str_val(_get_cell(row, idx_plat)),
            "asset_class": _str_val(_get_cell(row, idx_class)),
            "ticker": ticker,
            "type": _str_val(_get_cell(row, idx_type)),
            "units": _num_with_error(row, idx_units, "units", errs),
            "price_native": _num_with_error(row, idx_price, "price_native", errs),
            "currency": ccy,
            "amount_opt": _num_with_error(row, idx_amt_opt, "amount_opt", errs),
            "fx_opt": fx_opt_val,
            "fx_opt_missing": fx_opt_missing,
            "fx_opt_error": fx_opt_err,
            "amount_used": _num_with_error(row, idx_amt_used, "amount_used", errs),
            "fx_used": _num_with_error(row, idx_fx_used, "fx_used", errs),
            "amount_idr": _num_with_error(row, idx_amt_idr, "amount_idr", errs),
            "net_invested_idr": _num_with_error(row, idx_net_inv, "net_invested_idr", errs),
            "units_change": _num_with_error(row, idx_units_chg, "units_change", errs),
            "note": combined_note,
            "errors": errs,
        }
        txns.append(tx)

    txns.sort(key=lambda t: (t["date"] or "9999-99-99", t["row"]))
    return txns


def parse_prices(
    rows: list[list[Any]],
    cell_notes: dict[str, str] | None = None,
    txns: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    hdr_idx, col_map = _find_header_row(rows, {"ticker", "live price", "manual price"})
    prices: list[dict[str, Any]] = []
    fx_rates: dict[str, dict[str, Any]] = {}

    # Build fallback APR map from transaction notes (if Prices lacks a note for a ticker)
    tx_apr_by_ticker: dict[str, float] = {}
    if txns:
        for t in txns:
            apr = parse_apr(t.get("note"))
            if apr is not None:
                tx_apr_by_ticker[t["ticker"]] = apr

    fx_hdr_idx = -1
    if hdr_idx >= 0:
        idx_ticker = col_map.get("ticker")
        idx_gf = col_map.get("google finance symbol")
        idx_ccy = col_map.get("currency")
        idx_live = col_map.get("live price")
        idx_manual = col_map.get("manual price")
        idx_used = col_map.get("price used")
        idx_note = col_map.get("note")

        for r_idx in range(hdr_idx + 1, len(rows)):
            row = rows[r_idx]
            row_num = r_idx + 1
            col0 = _str_val(_get_cell(row, 0))
            ticker = _str_val(_get_cell(row, idx_ticker))
            if col0.lower() == "fx rates to idr" or ticker.lower() == "fx rates to idr":
                break
            if (col0.lower() == "currency" or ticker.lower() == "currency") and "live rate" in [
                _str_val(c).lower() for c in row
            ]:
                fx_hdr_idx = r_idx
                break
            if not ticker:
                # Skip blank template rows (e.g., rows 20..28) so FUSD at row 29 is captured
                continue

            errs: list[str] = []
            note_text = _str_val(_get_cell(row, idx_note))
            hover_notes: list[str] = []
            if cell_notes:
                if idx_note is not None:
                    hn = cell_notes.get(f"Prices!{_col_letter(idx_note + 1)}{row_num}", "").strip()
                    if hn:
                        hover_notes.append(hn)
                if idx_ticker is not None:
                    ht = cell_notes.get(f"Prices!{_col_letter(idx_ticker + 1)}{row_num}", "").strip()
                    if ht:
                        hover_notes.append(ht)
            combined_note = "; ".join(dict.fromkeys(x for x in (note_text, *hover_notes) if x))
            apr_val = parse_apr(combined_note)
            if apr_val is None and ticker in tx_apr_by_ticker:
                apr_val = tx_apr_by_ticker[ticker]

            prices.append(
                {
                    "row": row_num,
                    "ticker": ticker,
                    "gf_symbol": _str_val(_get_cell(row, idx_gf)),
                    "currency": _str_val(_get_cell(row, idx_ccy)),
                    "live_price": _num_with_error(row, idx_live, "live_price", errs),
                    "manual_price": _num_with_error(row, idx_manual, "manual_price", errs),
                    "price_used": _num_with_error(row, idx_used, "price_used", errs),
                    "note": combined_note,
                    "parsed_apr": apr_val,
                    "errors": errs,
                }
            )

    if fx_hdr_idx < 0:
        fx_hdr_idx, fx_col_map = _find_header_row(rows, {"currency", "live rate", "manual rate"})
    else:
        fx_col_map = {_str_val(c).lower(): idx for idx, c in enumerate(rows[fx_hdr_idx]) if _str_val(c)}

    if fx_hdr_idx >= 0:
        idx_ccy = fx_col_map.get("currency", 0)
        idx_live = fx_col_map.get("live rate", 3)
        idx_manual = fx_col_map.get("manual rate", 4)
        idx_used = fx_col_map.get("rate used", 5)

        for r_idx in range(fx_hdr_idx + 1, len(rows)):
            row = rows[r_idx]
            ccy = _str_val(_get_cell(row, idx_ccy))
            if not ccy:
                break
            if len(ccy) > 8 or not re.fullmatch(r"[A-Z]{3,5}", ccy):
                break
            errs: list[str] = []
            live_v = _num_with_error(row, idx_live, "live", errs)
            manual_v = _num_with_error(row, idx_manual, "manual", errs)
            used_v = _num_with_error(row, idx_used, "used", errs)
            entry: dict[str, Any] = {
                "live": live_v,
                "manual": manual_v,
                "used": used_v,
            }
            if errs:
                entry["errors"] = errs
            fx_rates[ccy] = entry

    return prices, fx_rates


def parse_monthly(rows: list[list[Any]]) -> list[dict[str, Any]]:
    hdr_idx, col_map = _find_header_row(rows, {"month start", "month end"})
    if hdr_idx < 0:
        return []

    def _find_col(*substrings: str) -> int | None:
        for h, idx in col_map.items():
            if all(s in h for s in substrings):
                return idx
        return None

    idx_start = _find_col("month start")
    idx_end = _find_col("month end")
    idx_plan_new = _find_col("plan new")
    idx_plan_cum = _find_col("plan cumulative")
    idx_act_new = _find_col("actual new")
    idx_act_cum = _find_col("actual cumulative")
    idx_diff = _find_col("ahead")
    idx_div = _find_col("dividends")

    monthly: list[dict[str, Any]] = []
    for r_idx in range(hdr_idx + 1, len(rows)):
        row = rows[r_idx]
        start_d = parse_date(_get_cell(row, idx_start))
        end_d = parse_date(_get_cell(row, idx_end))
        if not start_d or not end_d:
            # Stop on blank row / footer note (e.g. row 31..32)
            break
        errs: list[str] = []
        entry: dict[str, Any] = {
            "row": r_idx + 1,
            "start_date": start_d,
            "end_date": end_d,
            "label": start_d[:7],
            "plan_new_idr": _num_with_error(row, idx_plan_new, "plan_new_idr", errs),
            "plan_cumul_idr": _num_with_error(row, idx_plan_cum, "plan_cumul_idr", errs),
            "actual_new_idr": _num_with_error(row, idx_act_new, "actual_new_idr", errs),
            "actual_cumul_idr": _num_with_error(row, idx_act_cum, "actual_cumul_idr", errs),
            "diff_idr": _num_with_error(row, idx_diff, "diff_idr", errs),
            "div_int_idr": _num_with_error(row, idx_div, "div_int_idr", errs),
        }
        if errs:
            entry["errors"] = errs
        monthly.append(entry)
    return monthly


def parse_pnl_history(rows: list[list[Any]]) -> list[dict[str, Any]]:
    hdr_idx, col_map = _find_header_row(rows, {"date", "net invested (idr)", "portfolio value (idr)"})
    if hdr_idx < 0:
        return []

    idx_date = col_map.get("date", 0)
    idx_net = col_map.get("net invested (idr)", 1)
    idx_val = col_map.get("portfolio value (idr)", 2)
    idx_pnl = col_map.get("p&l (idr)", 3)

    history: list[dict[str, Any]] = []
    for r_idx in range(hdr_idx + 1, len(rows)):
        row = rows[r_idx]
        d = parse_date(_get_cell(row, idx_date))
        if not d:
            # Stop cleanly when Col A goes blank (avoids trailing FX spillover in cols R/S rows 59..66)
            break
        errs: list[str] = []
        val_idr = _num_with_error(row, idx_val, "value_idr", errs)
        net_idr = _num_with_error(row, idx_net, "net_invested_idr", errs)
        pnl_idr = _num_with_error(row, idx_pnl, "pnl_idr", errs)
        entry: dict[str, Any] = {
            "date": d,
            "value_idr": val_idr,
            "net_invested_idr": net_idr,
            "pnl_idr": pnl_idr,
        }
        if errs:
            entry["errors"] = errs
        history.append(entry)
    return history


def parse_lists(rows: list[list[Any]]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {"asset_classes": [], "types": [], "currencies": []}
    if not rows:
        return out
    hdr_idx, col_map = _find_header_row(rows, {"asset class", "type", "currency"})
    if hdr_idx < 0:
        return out

    idx_ac = col_map.get("asset class", 0)
    idx_ty = col_map.get("type", 1)
    idx_cc = col_map.get("currency", 2)

    for r_idx in range(hdr_idx + 1, len(rows)):
        row = rows[r_idx]
        ac = _str_val(_get_cell(row, idx_ac))
        ty = _str_val(_get_cell(row, idx_ty))
        cc = _str_val(_get_cell(row, idx_cc))
        if ac:
            out["asset_classes"].append(ac)
        if ty:
            out["types"].append(ty)
        if cc:
            out["currencies"].append(cc)
    return out


def build_portfolio_json(
    raw_tabs: dict[str, list[list[Any]]],
    source: str,
    cell_notes: dict[str, str],
    spreadsheet_locale: str | None,
    warnings: list[str],
) -> dict[str, Any]:
    dashboard, as_of = parse_dashboard(raw_tabs.get("Dashboard", []))
    if not as_of:
        as_of = dt.datetime.now(WIB_TZ).date().isoformat()

    holdings, holdings_total = parse_holdings(raw_tabs.get("Holdings", []))
    transactions = parse_transactions(raw_tabs.get("Transactions", []), cell_notes=cell_notes)
    prices, fx_rates = parse_prices(
        raw_tabs.get("Prices", []), cell_notes=cell_notes, txns=transactions
    )
    monthly = parse_monthly(raw_tabs.get("Monthly", []))
    pnl_history = parse_pnl_history(raw_tabs.get("PnL_History", []))
    lists = parse_lists(raw_tabs.get("Lists", []))

    return {
        "schema_version": 1,
        "source": source,
        "as_of": as_of,
        "spreadsheet_locale": spreadsheet_locale,
        "warnings": list(warnings),
        "dashboard": dashboard,
        "holdings": holdings,
        "holdings_total": holdings_total,
        "transactions": transactions,
        "prices": prices,
        "fx_rates": fx_rates,
        "monthly": monthly,
        "pnl_history": pnl_history,
        "lists": lists,
        "cell_notes": cell_notes,
    }


def _date_columns_for_tab(tab_name: str, row_idx_0: int, row: list[Any]) -> set[int]:
    if tab_name == "Dashboard" and _str_val(_get_cell(row, 0)).lower() == "as of":
        return {1}
    if tab_name == "Transactions" and row_idx_0 >= 4:
        return {0}
    if tab_name == "Monthly" and row_idx_0 >= 4:
        return {0, 1}
    if tab_name == "PnL_History":
        if row_idx_0 == 2 and _str_val(_get_cell(row, 0)).lower() == "start date":
            return {1}
        if row_idx_0 >= 5:
            return {0, 7, 9, 11, 13, 15, 17, 19, 21}
    return set()


def render_markdown(raw_tabs: dict[str, list[list[Any]]], source: str, warnings: list[str]) -> str:
    now_utc = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines = [
        f"# Investment_Tracker export ({now_utc}, source={source})",
        "Values are full precision from Google Sheets. Currency amounts in IDR unless a "
        "column says otherwise. Percentages are fractions (0.0235 = 2.35%).",
        "",
    ]
    if warnings:
        lines.append("## Warnings")
        for w in warnings:
            lines.append(f"- {w}")
        lines.append("")

    for name in TABS:
        if name not in raw_tabs:
            continue
        lines.append(f"## {name}")
        rows = raw_tabs[name]
        for r_idx, row in enumerate(rows):
            vals = list(row)
            while vals and vals[-1] in (None, ""):
                vals.pop()
            if not any(v not in (None, "") for v in vals):
                continue
            date_cols = _date_columns_for_tab(name, r_idx, vals)
            lines.append(
                " | ".join(fmt_full(v, is_date_col=(c_idx in date_cols)) for c_idx, v in enumerate(vals))
            )
        lines.append("")
    return "\n".join(lines)


def fetch_via_gsheets_cli(
    sheet_id: str,
) -> tuple[dict[str, list[list[Any]]], dict[str, str], str | None, list[str]]:
    """Fetch tabs via connected Antigravity `gsheets` CLI (UNFORMATTED_VALUE JSON) in parallel."""
    from concurrent.futures import ThreadPoolExecutor

    def _read_tab(tab: str) -> tuple[str, list[list[Any]] | None, str | None]:
        rng = _range_for_tab(tab)
        proc = subprocess.run(
            [
                "gsheets",
                "readonly",
                "read",
                sheet_id,
                rng,
                "--value-render-option",
                "UNFORMATTED_VALUE",
                "--json",
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if proc.returncode != 0:
            if tab in OPTIONAL_TABS:
                return tab, None, f"Optional tab '{tab}' unavailable via gsheets CLI: {proc.stderr.strip()[:160]}"
            raise RuntimeError(f"gsheets readonly read failed for tab '{tab}': {proc.stderr.strip()[:300]}")
        try:
            rows = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"gsheets returned non-JSON for tab '{tab}': {exc}") from None
        if not isinstance(rows, list):
            raise RuntimeError(f"Unexpected gsheets JSON shape for tab '{tab}': expected list")
        return tab, rows, None

    warnings: list[str] = []
    raw_tabs: dict[str, list[list[Any]]] = {}
    with ThreadPoolExecutor(max_workers=len(TABS)) as pool:
        for tab, rows, warn in pool.map(_read_tab, TABS):
            if warn:
                warnings.append(warn)
            if rows is not None:
                raw_tabs[tab] = rows
    return raw_tabs, {}, None, warnings


def fetch_and_parse(
    xlsx_path: str | None = None,
    gsheets_cli_id: str | None = None,
) -> tuple[dict[str, Any], str]:
    warnings: list[str] = []
    cell_notes: dict[str, str] = {}
    spreadsheet_locale: str | None = None

    if xlsx_path:
        try:
            data = Path(xlsx_path).read_bytes()
        except FileNotFoundError:
            sys.exit(f"Local .xlsx file not found: {xlsx_path}")
        except OSError as exc:
            sys.exit(f"Failed to read local .xlsx file {xlsx_path}: {exc}")
        raw_tabs, cell_notes = parse_xlsx_bytes(data)
        source = "local_xlsx"
    elif gsheets_cli_id:
        raw_tabs, cell_notes, spreadsheet_locale, cli_warnings = fetch_via_gsheets_cli(gsheets_cli_id.strip())
        warnings.extend(cli_warnings)
        source = "gsheets_cli"
    else:
        missing = [k for k in ("GOOGLE_SERVICE_ACCOUNT_JSON", "GOOGLE_SHEET_ID") if not os.environ.get(k, "").strip()]
        if missing:
            sys.exit(f"Missing secret(s): {', '.join(missing)}")
        sheet_id = os.environ["GOOGLE_SHEET_ID"].strip()
        key_json = os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"].strip()
        _validate_service_account_json(key_json)

        try:
            raw_tabs, cell_notes, spreadsheet_locale, api_warnings = fetch_via_sheets_api(sheet_id, key_json)
            warnings.extend(api_warnings)
            source = "sheets_api_v4"
        except Exception as exc:
            warn_msg = (
                f"Sheets API v4 failed ({exc}); falling back to Google Drive .xlsx export. "
                "Enable the Google Sheets API on the service account's GCP project for error-free reads."
            )
            print(f"WARNING: {warn_msg}", file=sys.stderr)
            warnings.append(warn_msg)
            data = download_xlsx(sheet_id, key_json)
            raw_tabs, cell_notes = parse_xlsx_bytes(data)
            source = "drive_xlsx_fallback"

    if "Holdings" not in raw_tabs:
        sys.exit("The export has no Holdings tab - is GOOGLE_SHEET_ID the Investment_Tracker sheet?")
    holdings_hdr_idx, _ = _find_header_row(raw_tabs["Holdings"], {"ticker", "asset class", "currency"})
    if holdings_hdr_idx < 0:
        sys.exit(
            "Holdings tab has no recognizable header row (expected Ticker, Asset class, Currency) - "
            "is GOOGLE_SHEET_ID the Investment_Tracker sheet?"
        )

    portfolio = build_portfolio_json(
        raw_tabs=raw_tabs,
        source=source,
        cell_notes=cell_notes,
        spreadsheet_locale=spreadsheet_locale,
        warnings=warnings,
    )
    md_text = render_markdown(raw_tabs=raw_tabs, source=source, warnings=warnings)
    if "## Holdings" not in md_text:
        sys.exit("The export has no Holdings tab - is GOOGLE_SHEET_ID the Investment_Tracker sheet?")
    return portfolio, md_text


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("output", help="Markdown output path (e.g. work/portfolio.md)")
    p.add_argument("--json", dest="json_out", help="JSON output path (default: <output_stem>.json)")
    p.add_argument("--xlsx", help="Use a local .xlsx file instead of downloading from Google")
    p.add_argument("--gsheets-cli", dest="gsheets_cli", help="Read live spreadsheet ID via connected Antigravity gsheets CLI")
    args = p.parse_args()

    out_md = Path(args.output)
    out_json = Path(args.json_out) if args.json_out else out_md.with_suffix(".json")

    portfolio, md_text = fetch_and_parse(xlsx_path=args.xlsx, gsheets_cli_id=args.gsheets_cli)

    out_md.parent.mkdir(parents=True, exist_ok=True)
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_md.write_text(md_text, encoding="utf-8")
    out_json.write_text(json.dumps(portfolio, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Wrote {out_md} ({len(md_text.splitlines())} lines) and {out_json} (source={portfolio['source']})")


if __name__ == "__main__":
    main()
