#!/usr/bin/env python3
"""Sync US Portfolio holdings (quantities) from Monarch Money → Google Sheets.

Source of truth: Monarch Money brokerage accounts.

What this does each run:
  - Updates Column D (Quantity) for all tickers already in the sheet
  - Writes Column F (Gain %) = live Holdings / broker cost basis - 1 (basis from Monarch,
    summed across accounts; blank when an account doesn't report basis)
  - Deletes rows for tickers no longer held in Monarch (closed positions)
  - Inserts new rows for tickers in Monarch not yet in the sheet
    (Theme and Conviction Rating are left blank — fill in manually)

Required env vars:
  MONARCH_COOKIE                Monarch Money browser session cookie (session_id + csrftoken)
  GSHEET_SHEET_ID              Google Sheet ID
  GSHEET_SERVICE_ACCOUNT_JSON  Service account JSON (string)

Optional env vars:
  US_PORTFOLIO_TAB             Sheet tab name (default: US Portfolio)
"""

import json
import os
import re
import sys
from collections import defaultdict

from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from gain import build_gain_updates, percent_format_request, total_row_after
from monarch_auth import report_auth_failure

SHEET_ID = os.environ["GSHEET_SHEET_ID"]
US_PORTFOLIO_TAB = os.getenv("US_PORTFOLIO_TAB", "US Portfolio")
ACCOUNT_TAB = os.getenv("ACCOUNT_BREAKDOWN_TAB", "US Holdings By Account")

# Diffs smaller than this are floating-point noise from Monarch's API and are suppressed.
_MIN_REPORTABLE_DIFF = 0.01

_TICKER_RE = re.compile(r"^[A-Z]{1,5}$")

# Cash/money-market instruments and tickers managed elsewhere — skip these.
_SKIP_TICKERS = {"CUR:USD", "FCASH", "FDRXX", "SPAXX", "SGOV"}
# Tickers that never carry a cost basis in Monarch by design, so a missing basis
# is expected (no warning): AMZN is the 401(k) company-contribution stock.
# Gain % still stays blank for these and they stay out of the Gain % total.
_NO_BASIS_EXPECTED = {"AMZN"}


# ── Google Sheets helpers ─────────────────────────────────────────────────────

def _sheets_service(readonly: bool = True):
    key_info = json.loads(os.environ["GSHEET_SERVICE_ACCOUNT_JSON"])
    scope = (
        "https://www.googleapis.com/auth/spreadsheets.readonly"
        if readonly
        else "https://www.googleapis.com/auth/spreadsheets"
    )
    creds = service_account.Credentials.from_service_account_info(key_info, scopes=[scope])
    return build("sheets", "v4", credentials=creds)


def get_sheet_grid_id() -> int:
    """Return the numeric sheetId (not spreadsheetId) for the US Portfolio tab."""
    service = _sheets_service(readonly=True)
    meta = service.spreadsheets().get(
        spreadsheetId=SHEET_ID,
        fields="sheets.properties",
    ).execute()
    for sheet in meta["sheets"]:
        if sheet["properties"]["title"] == US_PORTFOLIO_TAB:
            return sheet["properties"]["sheetId"]
    raise ValueError(f"Tab '{US_PORTFOLIO_TAB}' not found in spreadsheet")


def get_sheet_tickers() -> list[tuple[int, str]]:
    """Return [(row_number, ticker)] for all equity rows (1-indexed, header excluded)."""
    service = _sheets_service(readonly=True)
    result = (
        service.spreadsheets()
        .values()
        .get(spreadsheetId=SHEET_ID, range=f"'{US_PORTFOLIO_TAB}'!B:B")
        .execute()
    )
    rows = result.get("values", [])
    tickers = []
    for i, row in enumerate(rows):
        row_num = i + 1
        if row_num == 1:
            continue  # header
        ticker = row[0].strip() if row else ""
        if _TICKER_RE.match(ticker):
            tickers.append((row_num, ticker))
    return tickers


# ── Monarch Money helpers ─────────────────────────────────────────────────────

def _cookie_value(cookie: str, name: str) -> str:
    for part in cookie.split(";"):
        key, _, value = part.strip().partition("=")
        if key == name:
            return value
    raise ValueError(f"Cookie '{name}' not found in MONARCH_COOKIE")


def _monarch_request(cookie: str, payload: bytes) -> dict:
    """Call Monarch's GraphQL API using a browser session cookie.

    Monarch put programmatic /auth/login/ behind a Cloudflare CAPTCHA and
    stopped accepting `Authorization: Token` on /graphql (Sep 2026), so auth
    now requires a session_id + csrftoken cookie pulled from a logged-in
    browser (see monarch-mcp-server login_setup docs for how to refresh it).
    """
    import urllib.request
    req = urllib.request.Request(
        "https://api.monarch.com/graphql",
        data=payload,
        headers={
            "Cookie": cookie,
            "X-Csrftoken": _cookie_value(cookie, "csrftoken"),
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Client-Platform": "web",
            "Origin": "https://app.monarch.com",
            "Referer": "https://app.monarch.com/",
            "User-Agent": (
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
            ),
        },
    )
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as e:
            if e.code in (502, 503, 504) and attempt < 2:
                import time
                time.sleep(10 * (attempt + 1))  # 10s, then 20s
                continue
            report_auth_failure(e)
            raise


_ACCOUNTS_QUERY = "{ accounts { id displayName deactivatedAt type { name } } }"

_HOLDINGS_QUERY = """
query GetHoldings($accountId: ID!) {
    portfolio(input: { accountIds: [$accountId] }) {
        aggregateHoldings {
            edges {
                node {
                    quantity
                    basis
                    holdings { ticker }
                }
            }
        }
    }
}
"""


def get_all_holdings(cookie: str) -> dict[str, float]:
    """Return {ticker: total_quantity} across all active brokerage accounts."""
    result = _monarch_request(cookie, json.dumps({"query": _ACCOUNTS_QUERY}).encode())
    accounts = result.get("data", {}).get("accounts", [])
    brokerage_ids = [
        a["id"] for a in accounts
        if a.get("type", {}).get("name") == "brokerage" and not a.get("deactivatedAt")
    ]
    print(f"  Found {len(brokerage_ids)} active brokerage accounts")

    totals: dict[str, float] = defaultdict(float)
    for account_id in brokerage_ids:
        payload = json.dumps({
            "query": _HOLDINGS_QUERY,
            "variables": {"accountId": account_id},
        }).encode()
        data = _monarch_request(cookie, payload)
        edges = (
            data.get("data", {})
            .get("portfolio", {})
            .get("aggregateHoldings", {})
            .get("edges", [])
        )
        for edge in edges:
            node = edge.get("node", {})
            qty = node.get("quantity") or 0.0
            for holding in node.get("holdings", []):
                ticker = holding.get("ticker")
                if ticker:
                    totals[ticker] += qty

    return {
        t: q for t, q in totals.items()
        if t not in _SKIP_TICKERS and _TICKER_RE.match(t)
    }


def get_cost_basis(cookie: str) -> dict[str, float]:
    """Return {ticker: total cost basis} across all active brokerage accounts.

    A ticker is left out entirely if any account holds it without reporting a basis,
    so the sheet shows a blank instead of an understated cost (an inflated gain).
    """
    result = _monarch_request(cookie, json.dumps({"query": _ACCOUNTS_QUERY}).encode())
    accounts = result.get("data", {}).get("accounts", [])
    brokerage_ids = [
        a["id"] for a in accounts
        if a.get("type", {}).get("name") == "brokerage" and not a.get("deactivatedAt")
    ]
    totals: dict[str, float] = defaultdict(float)
    unknown: set[str] = set()
    for account_id in brokerage_ids:
        payload = json.dumps({"query": _HOLDINGS_QUERY, "variables": {"accountId": account_id}}).encode()
        data = _monarch_request(cookie, payload)
        edges = data.get("data", {}).get("portfolio", {}).get("aggregateHoldings", {}).get("edges", [])
        for edge in edges:
            node = edge.get("node", {})
            qty = node.get("quantity") or 0.0
            basis = node.get("basis")
            for holding in node.get("holdings", []):
                ticker = holding.get("ticker")
                if not ticker or ticker in _SKIP_TICKERS or not _TICKER_RE.match(ticker) or qty <= 0:
                    continue
                if not basis or basis <= 0:
                    unknown.add(ticker)
                else:
                    totals[ticker] += basis
    return {t: b for t, b in totals.items() if t not in unknown}


# ── Sync operations ───────────────────────────────────────────────────────────

def write_gain_column(basis: dict[str, float]) -> list[str]:
    """Write Gain % formulas (column F) for every position row + the totals row.

    Runs after the sort, on freshly read row numbers. Returns tickers left blank.
    """
    service = _sheets_service(readonly=False)
    col_b = (
        service.spreadsheets().values()
        .get(spreadsheetId=SHEET_ID, range=f"'{US_PORTFOLIO_TAB}'!B:B")
        .execute().get("values", [])
    )
    rows = [
        (i + 1, row[0].strip()) for i, row in enumerate(col_b)
        if i > 0 and row and _TICKER_RE.match(row[0].strip())
    ]
    total_row = total_row_after(rows, len(col_b))
    data, missing = build_gain_updates(US_PORTFOLIO_TAB, "E", "F", rows, basis, total_row)
    service.spreadsheets().values().batchUpdate(
        spreadsheetId=SHEET_ID,
        body={"valueInputOption": "USER_ENTERED", "data": data},
    ).execute()
    end_row = total_row or (max(r for r, _ in rows) if rows else 1)
    service.spreadsheets().batchUpdate(
        spreadsheetId=SHEET_ID,
        body={"requests": [percent_format_request(get_sheet_grid_id(), 5, end_row)]},
    ).execute()
    return missing


def delete_closed_rows(to_remove: set[str], sheet_tickers: list[tuple[int, str]]) -> None:
    """Delete rows for tickers no longer held. Processes in reverse row order."""
    grid_id = get_sheet_grid_id()
    rows_to_delete = sorted(
        [row for row, ticker in sheet_tickers if ticker in to_remove],
        reverse=True,  # reverse so earlier deletions don't shift later indices
    )
    requests = [
        {
            "deleteRange": {
                "range": {
                    "sheetId":       grid_id,
                    "startRowIndex": row - 1,  # 0-indexed
                    "endRowIndex":   row,
                },
                "shiftDimension": "ROWS",
            }
        }
        for row in rows_to_delete
    ]
    _sheets_service(readonly=False).spreadsheets().batchUpdate(
        spreadsheetId=SHEET_ID,
        body={"requests": requests},
    ).execute()


def insert_new_rows(
    to_add: set[str],
    holdings: dict[str, float],
    sheet_tickers: list[tuple[int, str]],
) -> None:
    """Insert a row for each new ticker just before the totals row, then write data."""
    if not sheet_tickers:
        insert_before = 2
    else:
        insert_before = max(row for row, _ in sheet_tickers) + 1  # row after last data row

    grid_id = get_sheet_grid_id()
    service = _sheets_service(readonly=False)

    # Insert all blank rows at once (each insert shifts subsequent rows down,
    # so we insert at the same position repeatedly — they stack in order).
    sorted_tickers = sorted(to_add)
    insert_requests = [
        {
            "insertDimension": {
                "range": {
                    "sheetId": grid_id,
                    "dimension": "ROWS",
                    "startIndex": insert_before - 1,  # 0-indexed, insert before totals
                    "endIndex": insert_before,
                },
                "inheritFromBefore": True,
            }
        }
        for _ in sorted_tickers
    ]
    service.spreadsheets().batchUpdate(
        spreadsheetId=SHEET_ID,
        body={"requests": insert_requests},
    ).execute()

    # Write ticker + quantity into the newly inserted rows.
    # First new ticker lands at insert_before, second at insert_before+1, etc.
    value_data = []
    for i, ticker in enumerate(sorted_tickers):
        row = insert_before + i
        qty = round(holdings[ticker], 6)
        value_data.append({
            "range": f"'{US_PORTFOLIO_TAB}'!A{row}:F{row}",
            "values": [[
                "",       # Theme — fill in manually
                ticker,
                f"=E{row}/US_Portfolio[[#TOTALS],[Holdings]]",
                qty,
                # Hardcode ticker in formula — avoids needing a Finance chip in B.
                # (The Sheets API can only write plain text, not chip objects.)
                f'=IFERROR(D{row}*GOOGLEFINANCE("{ticker}"),0)',
                "",       # Conviction — fill in manually
            ]],
        })

    service.spreadsheets().values().batchUpdate(
        spreadsheetId=SHEET_ID,
        body={"valueInputOption": "USER_ENTERED", "data": value_data},
    ).execute()


def _shorten_account_name(display_name: str) -> str:
    """Replace the '...' prefix in account masks so '(...8902)' becomes '(8902)'.

    This preserves the disambiguating digits so two accounts with the same
    institution name (e.g. two Robinhood Individual accounts) remain distinct.
    """
    return re.sub(r'\(\.\.\.(.*?)\)', r'(\1)', display_name).strip() or display_name


def get_holdings_by_account(cookie: str) -> dict[str, dict[str, float]]:
    """Return {ticker: {account_short_name: qty}} across all active brokerage accounts."""
    result = _monarch_request(cookie, json.dumps({"query": _ACCOUNTS_QUERY}).encode())
    accounts = result.get("data", {}).get("accounts", [])
    brokerage_accounts = [
        a for a in accounts
        if a.get("type", {}).get("name") == "brokerage" and not a.get("deactivatedAt")
    ]

    by_account: dict[str, dict[str, float]] = {}
    for account in brokerage_accounts:
        account_id = account["id"]
        short_name = _shorten_account_name(account.get("displayName", account_id))
        payload = json.dumps({
            "query": _HOLDINGS_QUERY,
            "variables": {"accountId": account_id},
        }).encode()
        data = _monarch_request(cookie, payload)
        edges = (
            data.get("data", {})
            .get("portfolio", {})
            .get("aggregateHoldings", {})
            .get("edges", [])
        )
        for edge in edges:
            node = edge.get("node", {})
            qty = node.get("quantity") or 0.0
            for holding in node.get("holdings", []):
                ticker = holding.get("ticker")
                if not ticker or ticker in _SKIP_TICKERS or not _TICKER_RE.match(ticker):
                    continue
                if ticker not in by_account:
                    by_account[ticker] = {}
                by_account[ticker][short_name] = by_account[ticker].get(short_name, 0.0) + qty

    return by_account


def _get_or_create_tab(service, tab_name: str) -> int:
    """Return the sheetId for tab_name, creating it if it doesn't exist."""
    import unicodedata

    def _norm(s: str) -> str:
        return " ".join(unicodedata.normalize("NFKD", s).split()).casefold()

    def _find_in_meta(meta, fuzzy: bool = False):
        for sheet in meta.get("sheets", []):
            title = sheet["properties"]["title"]
            match = _norm(title) == _norm(tab_name) if fuzzy else title.strip() == tab_name.strip()
            if match:
                return sheet["properties"]["sheetId"]
        return None

    def _all_titles(meta):
        return [s["properties"]["title"] for s in meta.get("sheets", [])]

    meta = service.spreadsheets().get(
        spreadsheetId=SHEET_ID,
        fields="sheets.properties",
    ).execute()
    print(f"  [debug] tabs in sheet: {_all_titles(meta)}")

    sheet_id = _find_in_meta(meta) or _find_in_meta(meta, fuzzy=True)
    if sheet_id is not None:
        return sheet_id

    try:
        resp = service.spreadsheets().batchUpdate(
            spreadsheetId=SHEET_ID,
            body={"requests": [{"addSheet": {"properties": {"title": tab_name}}}]},
        ).execute()
        return resp["replies"][0]["addSheet"]["properties"]["sheetId"]
    except HttpError as e:
        if "already exists" not in str(e):
            raise
        meta = service.spreadsheets().get(
            spreadsheetId=SHEET_ID,
            fields="sheets.properties",
        ).execute()
        print(f"  [debug] tabs after 'already exists': {_all_titles(meta)}")
        sheet_id = _find_in_meta(meta) or _find_in_meta(meta, fuzzy=True)
        if sheet_id is not None:
            return sheet_id
        raise ValueError(
            f"Tab '{tab_name}' not found even after fuzzy match. Tabs: {_all_titles(meta)}"
        ) from e


def _sort_account_tab(service, sheet_id: int) -> None:
    """Sort account tab rows alphabetically by (ticker, account)."""
    col_a = (
        service.spreadsheets()
        .values()
        .get(spreadsheetId=SHEET_ID, range=f"'{ACCOUNT_TAB}'!A:A",
             valueRenderOption="UNFORMATTED_VALUE")
        .execute()
        .get("values", [])
    )
    last_row = len(col_a)
    if last_row <= 1:
        return
    service.spreadsheets().batchUpdate(
        spreadsheetId=SHEET_ID,
        body={"requests": [{
            "sortRange": {
                "range": {
                    "sheetId": sheet_id,
                    "startRowIndex": 1,
                    "endRowIndex": last_row,
                    "startColumnIndex": 0,
                    "endColumnIndex": 4,
                },
                "sortSpecs": [
                    {"dimensionIndex": 0, "sortOrder": "ASCENDING"},
                    {"dimensionIndex": 1, "sortOrder": "ASCENDING"},
                ],
            }
        }]},
    ).execute()


def _repair_account_formulas(service) -> int:
    """Rewrite column D Amount formulas using INDIRECT("C"&ROW()) so they survive row shifts.

    Fixes any rows that still have old hardcoded =C{n}*GOOGLEFINANCE(...) formulas
    written as text (RAW mode) from previous syncs.
    """
    col_a = (
        service.spreadsheets()
        .values()
        .get(spreadsheetId=SHEET_ID, range=f"'{ACCOUNT_TAB}'!A:A",
             valueRenderOption="UNFORMATTED_VALUE")
        .execute()
        .get("values", [])
    )
    formula_data = []
    for i, row in enumerate(col_a):
        if i == 0:
            continue  # header
        ticker = str(row[0]).strip() if row else ""
        if not ticker or not _TICKER_RE.match(ticker):
            continue
        formula_data.append({
            "range": f"'{ACCOUNT_TAB}'!D{i + 1}",
            "values": [[f'=INDIRECT("C"&ROW())*GOOGLEFINANCE("{ticker}")']],
        })
    if formula_data:
        service.spreadsheets().values().batchUpdate(
            spreadsheetId=SHEET_ID,
            body={"valueInputOption": "USER_ENTERED", "data": formula_data},
        ).execute()
    return len(formula_data)


def sync_account_tab(breakdown: dict[str, dict[str, float]]) -> None:
    """Incrementally sync the Holdings by Account tab (add/remove rows as needed).

    Reads the current state, then only updates changed quantities, deletes closed
    positions, and inserts new ones — preserving any user-added columns (e.g. D+).
    New rows are inserted with inheritFromBefore=True so column D formulas extend
    automatically.
    """
    service = _sheets_service(readonly=False)
    sheet_id = _get_or_create_tab(service, ACCOUNT_TAB)

    # Read current state of the tab
    raw_rows = (
        service.spreadsheets()
        .values()
        .get(
            spreadsheetId=SHEET_ID,
            range=f"'{ACCOUNT_TAB}'!A:C",
            valueRenderOption="UNFORMATTED_VALUE",
        )
        .execute()
        .get("values", [])
    )

    # Parse header + existing data rows → {(ticker, account): (row_num, qty)}
    has_header = bool(raw_rows and raw_rows[0] and str(raw_rows[0][0]).strip() == "Ticker")
    existing: dict[tuple[str, str], tuple[int, float]] = {}
    for i, row in enumerate(raw_rows):
        if i == 0:
            continue  # skip header
        ticker = str(row[0]).strip() if row else ""
        account = str(row[1]).strip() if len(row) > 1 else ""
        if not ticker or not account:
            continue
        qty = float(row[2]) if len(row) > 2 else 0.0
        existing[(ticker, account)] = (i + 1, qty)  # 1-indexed

    # Desired state
    new_data: dict[tuple[str, str], float] = {
        (t, a): q
        for t in sorted(breakdown)
        for a, q in sorted(breakdown[t].items())
    }

    existing_keys = set(existing)
    new_keys = set(new_data)
    to_remove = existing_keys - new_keys
    to_add    = new_keys - existing_keys
    to_update = {
        k for k in existing_keys & new_keys
        if round(new_data[k], 6) != round(existing[k][1], 6)
    }

    # ── Step 1: Write header + freeze on first run ────────────────────────────
    if not has_header:
        service.spreadsheets().values().update(
            spreadsheetId=SHEET_ID,
            range=f"'{ACCOUNT_TAB}'!A1",
            valueInputOption="RAW",
            body={"values": [["Ticker", "Account", "Qty", "Amount"]]},
        ).execute()
        service.spreadsheets().batchUpdate(
            spreadsheetId=SHEET_ID,
            body={"requests": [
                {
                    "repeatCell": {
                        "range": {"sheetId": sheet_id, "startRowIndex": 0, "endRowIndex": 1},
                        "cell": {"userEnteredFormat": {"textFormat": {"bold": True}}},
                        "fields": "userEnteredFormat.textFormat.bold",
                    },
                },
                {
                    "updateSheetProperties": {
                        "properties": {
                            "sheetId": sheet_id,
                            "gridProperties": {"frozenRowCount": 1},
                        },
                        "fields": "gridProperties.frozenRowCount",
                    },
                },
            ]},
        ).execute()

    # ── Step 2: Update changed quantities (before deletions, row numbers valid) ─
    if to_update:
        service.spreadsheets().values().batchUpdate(
            spreadsheetId=SHEET_ID,
            body={
                "valueInputOption": "RAW",
                "data": [
                    {
                        "range": f"'{ACCOUNT_TAB}'!C{existing[k][0]}",
                        "values": [[new_data[k]]],
                    }
                    for k in to_update
                ],
            },
        ).execute()

    # ── Step 3: Delete removed rows (reverse order to avoid index shifting) ────
    if to_remove:
        rows_to_delete = sorted([existing[k][0] for k in to_remove], reverse=True)
        service.spreadsheets().batchUpdate(
            spreadsheetId=SHEET_ID,
            body={"requests": [
                {
                    "deleteRange": {
                        "range": {
                            "sheetId": sheet_id,
                            "startRowIndex": row - 1,
                            "endRowIndex": row,
                        },
                        "shiftDimension": "ROWS",
                    }
                }
                for row in rows_to_delete
            ]},
        ).execute()

    # ── Step 4: Insert new rows (inheritFromBefore copies column D formula) ────
    if to_add:
        new_rows = sorted(to_add)
        n = len(new_rows)
        rows_remaining = len(existing) - len(to_remove)
        insert_at = 1 + rows_remaining  # 0-indexed: after header + remaining rows
        # Only inherit if there's at least one data row above (avoids inheriting
        # bold header formatting on the very first data row of a fresh tab)
        inherit = rows_remaining > 0

        service.spreadsheets().batchUpdate(
            spreadsheetId=SHEET_ID,
            body={"requests": [
                {
                    "insertDimension": {
                        "range": {
                            "sheetId": sheet_id,
                            "dimension": "ROWS",
                            "startIndex": insert_at,
                            "endIndex": insert_at + n,
                        },
                        "inheritFromBefore": inherit,
                    }
                }
            ]},
        ).execute()

        service.spreadsheets().values().batchUpdate(
            spreadsheetId=SHEET_ID,
            body={
                "valueInputOption": "USER_ENTERED",
                "data": [
                    {
                        "range": f"'{ACCOUNT_TAB}'!A{insert_at + 1 + i}:D{insert_at + 1 + i}",
                        "values": [[t, a, new_data[(t, a)],
                                    f'=INDIRECT("C"&ROW())*GOOGLEFINANCE("{t}")']],
                    }
                    for i, (t, a) in enumerate(new_rows)
                ],
            },
        ).execute()

    # ── Step 5: Sort by (ticker, account) ────────────────────────────────────
    _sort_account_tab(service, sheet_id)

    # ── Step 6: Repair column D formulas (always — fixes legacy hardcoded refs) ─
    n_fixed = _repair_account_formulas(service)
    if n_fixed:
        print(f"  Repaired {n_fixed} Amount formulas.")

    print(f"  Account tab: +{len(to_add)} added, -{len(to_remove)} removed, "
          f"{len(to_update)} updated.")


def find_duplicate_tickers(sheet_tickers: list[tuple[int, str]]) -> dict[str, list[int]]:
    """Return {ticker: [row, ...]} for tickers that appear on more than one row.

    Updates are keyed by ticker, so only one row of a duplicated ticker ever
    gets written — the others silently go stale and inflate the sheet total.
    """
    rows_by_ticker: dict[str, list[int]] = defaultdict(list)
    for row, ticker in sheet_tickers:
        rows_by_ticker[ticker].append(row)
    return {t: rows for t, rows in sorted(rows_by_ticker.items()) if len(rows) > 1}


def get_sheet_quantities() -> dict[str, float]:
    """Return {ticker: quantity} for all equity rows currently in the sheet."""
    service = _sheets_service(readonly=True)
    result = (
        service.spreadsheets()
        .values()
        .get(
            spreadsheetId=SHEET_ID,
            range=f"'{US_PORTFOLIO_TAB}'!B:D",
            valueRenderOption="UNFORMATTED_VALUE",
        )
        .execute()
    )
    rows = result.get("values", [])
    quantities = {}
    for i, row in enumerate(rows):
        if i == 0:
            continue  # header
        ticker = str(row[0]).strip() if row else ""
        if not _TICKER_RE.match(ticker):
            continue
        try:
            quantities[ticker] = float(row[2]) if len(row) > 2 else 0.0
        except (ValueError, TypeError):
            quantities[ticker] = 0.0
    return quantities


def sort_portfolio_sheet(sheet_tickers: list[tuple[int, str]]) -> None:
    """Sort all data rows in the US Portfolio tab by Amount (col E) descending."""
    if not sheet_tickers:
        return
    grid_id = get_sheet_grid_id()
    last_row = max(row for row, _ in sheet_tickers)
    _sheets_service(readonly=False).spreadsheets().batchUpdate(
        spreadsheetId=SHEET_ID,
        body={"requests": [{
            "sortRange": {
                "range": {
                    "sheetId": grid_id,
                    "startRowIndex": 1,        # skip header (0-indexed)
                    "endRowIndex": last_row,   # exclusive, covers all data rows
                    "startColumnIndex": 0,
                    "endColumnIndex": 7,       # columns A-G
                },
                "sortSpecs": [{"dimensionIndex": 4, "sortOrder": "DESCENDING"}],
            }
        }]},
    ).execute()


def update_quantities(
    to_update: set[str],
    holdings: dict[str, float],
    sheet_tickers: list[tuple[int, str]],
) -> None:
    """Write updated quantities to Column D for all tickers in both sources."""
    ticker_to_row = {ticker: row for row, ticker in sheet_tickers}
    value_data = [
        {
            "range": f"'{US_PORTFOLIO_TAB}'!D{ticker_to_row[ticker]}",
            "values": [[round(holdings[ticker], 6)]],
        }
        for ticker in sorted(to_update)
    ]
    _sheets_service(readonly=False).spreadsheets().values().batchUpdate(
        spreadsheetId=SHEET_ID,
        body={"valueInputOption": "RAW", "data": value_data},
    ).execute()


# ── Main ──────────────────────────────────────────────────────────────────────

def sync(cookie: str) -> None:
    print("Fetching brokerage holdings from Monarch Money...")
    holdings = get_all_holdings(cookie)
    print(f"  {len(holdings)} equity positions: {sorted(holdings.keys())}")

    print(f"\nReading tickers from '{US_PORTFOLIO_TAB}' tab...")
    sheet_tickers = get_sheet_tickers()
    print(f"  {len(sheet_tickers)} tickers in sheet")

    monarch_set = set(holdings.keys())
    sheet_set = {ticker for _, ticker in sheet_tickers}

    to_update = monarch_set & sheet_set
    to_remove = sheet_set - monarch_set
    to_add = monarch_set - sheet_set

    # ── Step 1: Remove closed positions ──────────────────────────────────────
    if to_remove:
        print(f"\nRemoving {len(to_remove)} closed positions: {sorted(to_remove)}")
        delete_closed_rows(to_remove, sheet_tickers)
        sheet_tickers = get_sheet_tickers()  # re-read after deletions
        for ticker in sorted(to_remove):
            print(f"[US] Closed: {ticker}")
    else:
        print("\nNo closed positions to remove.")

    # ── Step 2: Add new positions ─────────────────────────────────────────────
    if to_add:
        print(f"\nAdding {len(to_add)} new positions: {sorted(to_add)}")
        insert_new_rows(to_add, holdings, sheet_tickers)
        for ticker in sorted(to_add):
            qty = holdings[ticker]
            print(f"  {ticker:6s}: {qty:,.4f} shares (Theme/Conviction: fill manually)")
            print(f"[US] Added: {ticker} +{qty:,.6f}")
        sheet_tickers = get_sheet_tickers()  # re-read after insertions
    else:
        print("No new positions to add.")

    # ── Step 3: Update existing quantities ───────────────────────────────────
    duplicates = find_duplicate_tickers(sheet_tickers)
    # Row numbers aren't reported: the sort in Step 4 moves them.
    for ticker, rows in duplicates.items():
        print(f"WARNING: {ticker} appears on {len(rows)} '{US_PORTFOLIO_TAB}' rows — "
              f"only one is synced; delete the stale row(s)")

    print(f"\nUpdating {len(to_update)} existing positions...")
    if to_update:
        old_quantities = get_sheet_quantities()
        update_quantities(to_update, holdings, sheet_tickers)
        ticker_to_row = {ticker: row for row, ticker in sheet_tickers}
        for ticker in sorted(to_update):
            new_qty = round(holdings[ticker], 6)
            old_qty = round(old_quantities.get(ticker, 0.0), 6)
            diff = round(new_qty - old_qty, 6)
            print(f"  {ticker:6s} → D{ticker_to_row[ticker]}: {holdings[ticker]:,.4f}")
            # Old qty for a duplicated ticker could come from either row, so the diff is meaningless.
            if ticker in duplicates:
                continue
            if abs(diff) >= _MIN_REPORTABLE_DIFF:
                sign = "+" if diff >= 0 else ""
                print(f"[US] Diff: {ticker} {sign}{diff:.2f}")

    # ── Step 4: Sort US Portfolio by holdings (Amount) descending ─────────────
    print("\nSorting US Portfolio by holdings...")
    sort_portfolio_sheet(sheet_tickers)

    # ── Step 4b: Gain % per position (after the sort, so row numbers are final) ─
    print("\nWriting Gain % (live value vs broker cost basis)...")
    try:
        missing = write_gain_column(get_cost_basis(cookie))
        for ticker in missing:
            if ticker in _NO_BASIS_EXPECTED:
                continue  # expected: no basis by design (see _NO_BASIS_EXPECTED)
            print(f"WARNING: no cost basis from Monarch for {ticker} — Gain % left blank, excluded from the total")
        print(f"[US] Gain basis missing: {len(missing)}")
    except Exception as e:  # never let the extra column break the quantity sync
        print(f"WARNING: Could not write Gain % (skipping): {e}")

    # ── Step 5: Sync Holdings by Account tab ─────────────────────────────────
    print("\nFetching per-account breakdown...")
    breakdown = get_holdings_by_account(cookie)
    sync_account_tab(breakdown)
    print(f"  Wrote {sum(len(v) for v in breakdown.values())} rows to '{ACCOUNT_TAB}'.")

    print(f"\nDone. Updated {len(to_update)}, removed {len(to_remove)}, added {len(to_add)}.")


if __name__ == "__main__":
    sync(os.environ["MONARCH_COOKIE"])
