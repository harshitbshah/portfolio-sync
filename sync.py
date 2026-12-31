#!/usr/bin/env python3
"""Sync between Zerodha/Monarch Money and Google Sheets (bidirectional)."""

import datetime
import json
import os
import re
import sys

from google.oauth2 import service_account
from googleapiclient.discovery import build

from monarch_auth import report_auth_failure

# ── Config ────────────────────────────────────────────────────────────────────
SHEET_ID = os.environ["GSHEET_SHEET_ID"]
SHEET_TAB = os.getenv("GSHEET_TAB", "PF Summary")
LABEL_TO_FIND = os.getenv("GSHEET_LABEL", "Indian PF")
MONARCH_ACCOUNT_NAME = os.getenv("MONARCH_ACCOUNT_NAME", "Zerodha")

# Maps Monarch accounts to sheet rows via stable identifiers.
# Use "mask" (last 4 digits) for institution-synced accounts.
# Use "monarch_name" for manual accounts (no mask).
# sheet_category + sheet_institution locate the row dynamically at runtime.
# For duplicate category+institution (e.g. two Chase or two Marcus rows),
# entries are matched in the order they appear in the sheet.
SHEET_ACCOUNTS = json.loads(os.environ["ACCOUNTS_JSON"])

# Label to search for in the sheet to locate the SGOV quantity cell.
# The value is written to the cell immediately to the right of this label.
SGOV_LABEL = os.getenv("SGOV_LABEL", "Total:")
PF_BREAKDOWN_LABEL = os.getenv("PF_BREAKDOWN_LABEL", "PF Breakdown")


# ── Google Sheets helpers ─────────────────────────────────────────────────────
def _sheets_service(readonly: bool = True):
    raw_key = os.environ["GSHEET_SERVICE_ACCOUNT_JSON"]
    key_info = json.loads(raw_key)
    scope = (
        "https://www.googleapis.com/auth/spreadsheets.readonly"
        if readonly
        else "https://www.googleapis.com/auth/spreadsheets"
    )
    creds = service_account.Credentials.from_service_account_info(
        key_info, scopes=[scope]
    )
    return build("sheets", "v4", credentials=creds)


def _read_sheet_rows() -> list:
    """Return all rows from the sheet tab."""
    service = _sheets_service(readonly=True)
    result = (
        service.spreadsheets()
        .values()
        .get(spreadsheetId=SHEET_ID, range=f"'{SHEET_TAB}'")
        .execute()
    )
    return result.get("values", [])


# ── Step 1: Read Indian PF balance from Google Sheets ─────────────────────────
def get_indian_pf_balance() -> float:
    rows = _read_sheet_rows()
    for row in rows:
        for i, cell in enumerate(row):
            if cell.strip() == LABEL_TO_FIND and i + 1 < len(row):
                raw = row[i + 1].strip()
                clean = re.sub(r"[^\d.]", "", raw)
                return float(clean)
    raise ValueError(f"Could not find row labeled '{LABEL_TO_FIND}' in sheet")


# ── Step 2: Update Monarch Money (Zerodha balance) ───────────────────────────
def _cookie_value(cookie: str, name: str) -> str:
    for part in cookie.split(";"):
        key, _, value = part.strip().partition("=")
        if key == name:
            return value
    raise ValueError(f"Cookie '{name}' not found in MONARCH_COOKIE")


def monarch_request(cookie: str, payload: bytes) -> dict:
    """Call Monarch's GraphQL API using a browser session cookie.

    Monarch put programmatic /auth/login/ behind a Cloudflare CAPTCHA and
    stopped accepting `Authorization: Token` on /graphql (Sep 2026), so auth
    now requires a session_id + csrftoken cookie pulled from a logged-in
    browser (see monarch-mcp-server login_setup docs for how to refresh it).
    """
    import urllib.error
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
    try:
        with urllib.request.urlopen(req) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        if report_auth_failure(e):  # prints the marker the failure email keys off
            raise RuntimeError(
                "MONARCH_COOKIE expired or invalid — Monarch returned "
                f"HTTP {e.code}. Refresh the MONARCH_COOKIE secret in the "
                "portfolio-sync repo from a signed-in app.monarch.com "
                "session (session_id + csrftoken cookies), then re-run."
            ) from e
        raise


def get_monarch_accounts(cookie: str) -> list:
    payload = json.dumps({
        "query": "{ accounts { id displayName isHidden deactivatedAt displayBalance mask type { name } institution { name } } }",
    }).encode()
    result = monarch_request(cookie, payload)
    return result.get("data", {}).get("accounts", [])


def account_label(account: dict) -> str:
    """Standard display name: institution, account type if any, then ··last 4.

    "ROTH IRA (...4882)" at Fidelity -> "Fidelity Roth IRA ··4882".
    """
    name = account.get("displayName") or str(account.get("id", ""))
    tail = re.search(r"\s*\(\.\.\.\**(\w+)\)\s*$", name)
    mask = tail[1] if tail else account.get("mask")
    if tail:
        name = name[:tail.start()]
    name = name.replace("Health Savings Account", "HSA").replace("ROTH", "Roth")
    name = re.sub(r"\s*\bindividual\b", "", name, flags=re.IGNORECASE).strip()
    institution = (account.get("institution") or {}).get("name") or ""
    institution = re.sub(r"\s+(Investments|Bank)$", "", institution.strip())
    if institution and institution.lower() not in name.lower():
        name = f"{institution} {name}".strip()
    return f"{name} ··{mask}" if mask else name


def get_monarch_account_id(cookie: str) -> str:
    accounts = get_monarch_accounts(cookie)
    for account in accounts:
        if account.get("displayName") == MONARCH_ACCOUNT_NAME:
            return account["id"]
    names = [a.get("displayName") for a in accounts]
    raise ValueError(f"No Monarch account named '{MONARCH_ACCOUNT_NAME}'. Found: {names}")


def update_monarch(balance: float) -> None:
    cookie = os.environ["MONARCH_COOKIE"]

    print(f"  Looking up Monarch account '{MONARCH_ACCOUNT_NAME}'...")
    account_id = get_monarch_account_id(cookie)
    print(f"  Found account ID: {account_id}")

    query = """
    mutation Common_UpdateAccount($input: UpdateAccountMutationInput!) {
        updateAccount(input: $input) {
            account {
                id
                displayName
                displayBalance
            }
            errors {
                message
            }
        }
    }
    """
    payload = json.dumps({
        "query": query,
        "variables": {
            "input": {
                "id": account_id,
                "displayBalance": balance,
            }
        },
    }).encode()

    result = monarch_request(cookie, payload)

    errors = result.get("data", {}).get("updateAccount", {}).get("errors", [])
    if errors:
        print(f"ERROR: {errors}", file=sys.stderr)
        sys.exit(1)

    updated = result.get("data", {}).get("updateAccount", {}).get("account", {})
    print(f"Updated: {updated.get('displayName')} → ${updated.get('displayBalance'):,.2f}")


# ── Step 3: Read account balances + SGOV total from Monarch ──────────────────
def get_account_balances(cookie: str) -> dict[str, float]:
    """Match Monarch accounts to SHEET_ACCOUNTS entries by mask or monarch_name.

    Returns {entry_index: balance} keyed by position in SHEET_ACCOUNTS so
    duplicate category+institution entries are handled unambiguously.
    """
    accounts = get_monarch_accounts(cookie)
    balances: dict[int, float] = {}
    unmatched: list[int] = []

    for i, entry in enumerate(SHEET_ACCOUNTS):
        matched = None
        if "mask" in entry:
            for acct in accounts:
                if acct.get("mask") == entry["mask"]:
                    matched = acct
                    break
        elif "monarch_name" in entry:
            for acct in accounts:
                if acct.get("displayName") == entry["monarch_name"]:
                    matched = acct
                    break

        if matched is not None:
            balances[i] = matched.get("displayBalance", 0.0) or 0.0
        else:
            unmatched.append(i)

    if unmatched:
        descs = [
            entry.get("mask") or entry.get("monarch_name")
            for entry in (SHEET_ACCOUNTS[i] for i in unmatched)
        ]
        print(f"  WARNING: could not match Monarch accounts: {descs}", file=sys.stderr)

    return balances


_SGOV_HOLDINGS_QUERY = """
query GetHoldings($accountId: ID!) {
    portfolio(input: { accountIds: [$accountId] }) {
        aggregateHoldings {
            edges {
                node {
                    quantity
                    totalValue
                    holdings {
                        ticker
                    }
                }
            }
        }
    }
}
"""


def get_sgov_total(cookie: str) -> float:
    """Sum SGOV quantity across all active brokerage accounts."""
    accounts = get_monarch_accounts(cookie)
    brokerage_ids = [
        a["id"] for a in accounts
        if a.get("type", {}).get("name") == "brokerage" and not a.get("deactivatedAt")
    ]

    total_sgov = 0.0
    for account_id in brokerage_ids:
        payload = json.dumps({
            "query": _SGOV_HOLDINGS_QUERY,
            "variables": {"accountId": account_id},
        }).encode()
        result = monarch_request(cookie, payload)
        edges = (
            result.get("data", {})
            .get("portfolio", {})
            .get("aggregateHoldings", {})
            .get("edges", [])
        )
        for edge in edges:
            node = edge.get("node", {})
            holdings = node.get("holdings", [])
            for holding in holdings:
                if holding.get("ticker") == "SGOV":
                    total_sgov += node.get("quantity", 0.0)
                    break

    return round(total_sgov, 6)


def print_sgov_breakdown(cookie: str) -> float:
    """Print per-account SGOV holdings as structured log lines and return total."""
    accounts = get_monarch_accounts(cookie)
    brokerage_accounts = [
        a for a in accounts
        if a.get("type", {}).get("name") == "brokerage" and not a.get("deactivatedAt")
    ]

    total_sgov = 0.0
    for acct in brokerage_accounts:
        account_id = acct["id"]
        name = account_label(acct)
        payload = json.dumps({
            "query": _SGOV_HOLDINGS_QUERY,
            "variables": {"accountId": account_id},
        }).encode()
        result = monarch_request(cookie, payload)
        edges = (
            result.get("data", {})
            .get("portfolio", {})
            .get("aggregateHoldings", {})
            .get("edges", [])
        )
        for edge in edges:
            node = edge.get("node", {})
            holdings = node.get("holdings", [])
            for holding in holdings:
                if holding.get("ticker") == "SGOV":
                    qty = node.get("quantity", 0.0)
                    value = node.get("totalValue", 0.0) or 0.0
                    total_sgov += qty
                    print(f"[SGOV] {name}: ${value:.2f}")
                    break

    return round(total_sgov, 6)


# ── Step 4: Write balances back to Google Sheets ──────────────────────────────
def _resolve_sheet_rows(rows: list) -> list[int | None]:
    """Return sheet row number (1-indexed) for each entry in SHEET_ACCOUNTS.

    Matches by sheet_category (col A) + sheet_institution (col B) in order,
    consuming each match so duplicate rows are assigned correctly.
    """
    # Build ordered list of (category, institution, 1-indexed row)
    candidates = []
    for row_idx, row in enumerate(rows):
        cat = row[0].strip() if len(row) > 0 else ""
        inst = row[1].strip() if len(row) > 1 else ""
        if cat and inst:
            candidates.append([cat, inst, row_idx + 1, False])  # False = not yet used

    result: list[int | None] = []
    for entry in SHEET_ACCOUNTS:
        cat = entry["sheet_category"]
        inst = entry["sheet_institution"]
        found = None
        for candidate in candidates:
            if candidate[0] == cat and candidate[1] == inst and not candidate[3]:
                candidate[3] = True  # mark as used
                found = candidate[2]
                break
        if found is None:
            print(f"  WARNING: could not find sheet row for {cat}/{inst}", file=sys.stderr)
        result.append(found)
    return result


def _find_sgov_cell(rows: list) -> str:
    """Return the A1 address of the cell to the right of SGOV_LABEL."""
    col_letters = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    for row_idx, row in enumerate(rows):
        for col_idx, cell in enumerate(row):
            if cell.strip() == SGOV_LABEL and col_idx + 1 < 26:
                return f"{col_letters[col_idx + 1]}{row_idx + 1}"
    raise ValueError(f"Could not find SGOV label '{SGOV_LABEL}' in sheet")


def update_google_sheet(balances: dict[int, float], sgov_total: float) -> None:
    rows = _read_sheet_rows()
    row_numbers = _resolve_sheet_rows(rows)
    sgov_cell = _find_sgov_cell(rows)

    service = _sheets_service(readonly=False)
    data = []

    for i, entry in enumerate(SHEET_ACCOUNTS):
        balance = balances.get(i)
        row = row_numbers[i]
        if balance is None or row is None:
            label = entry.get("mask") or entry.get("monarch_name")
            print(f"  Skipping '{label}' (not matched)")
            continue
        cell = f"'{SHEET_TAB}'!C{row}"
        data.append({"range": cell, "values": [[round(balance, 2)]]})
        label = entry.get("mask") or entry.get("monarch_name")
        print(f"  {label} → C{row}: ${balance:,.2f}")

    data.append({"range": f"'{SHEET_TAB}'!{sgov_cell}", "values": [[sgov_total]]})
    print(f"  SGOV total → {sgov_cell}: {sgov_total:,.4f} shares")

    service.spreadsheets().values().batchUpdate(
        spreadsheetId=SHEET_ID,
        body={"valueInputOption": "RAW", "data": data},
    ).execute()


# ── Step 5: Fetch Monarch net worth ───────────────────────────────────────────
def print_net_worth(cookie: str) -> None:
    """Fetch the most recent aggregate net worth from Monarch and emit a log line.

    Queries a 2-day window ending today (UTC) so the call succeeds even when
    run at midnight UTC, before Monarch has computed today's ET-date snapshot.
    """
    import datetime
    today = datetime.date.today()
    start = (today - datetime.timedelta(days=1)).isoformat()
    end = today.isoformat()
    payload = json.dumps({
        "query": """
        query GetAggregateSnapshots($filters: AggregateSnapshotFilters) {
            aggregateSnapshots(filters: $filters) {
                date
                balance
            }
        }
        """,
        "variables": {"filters": {"startDate": start, "endDate": end}},
    }).encode()
    result = monarch_request(cookie, payload)
    snapshots = result.get("data", {}).get("aggregateSnapshots", [])
    if snapshots:
        snap = snapshots[-1]
        print(f"[Monarch] Net Worth: ${snap['balance']:,.2f} (as of {snap['date']})")
    else:
        print("WARNING: No aggregate snapshot returned from Monarch", file=sys.stderr)


# ── Step 6: Read PF Breakdown summary table ───────────────────────────────────
def _find_bad_tickers(tab: str, ticker_col: int = 1, value_col: int = 4) -> list[str]:
    """Return tickers from a sheet tab whose value column is unparseable (e.g. #N/A)."""
    service = _sheets_service(readonly=True)
    result = (
        service.spreadsheets()
        .values()
        .get(spreadsheetId=SHEET_ID, range=f"'{tab}'")
        .execute()
    )
    bad = []
    for row in result.get("values", [])[1:]:  # skip header
        ticker = row[ticker_col].strip() if len(row) > ticker_col else ""
        value = row[value_col].strip() if len(row) > value_col else ""
        if re.match(r"^[A-Z]{1,5}$", ticker) and not re.sub(r"[^\d.]", "", value):
            bad.append(ticker)
    return bad


def print_pf_summary(monarch_us_pf: float | None = None) -> None:
    """Find 'PF Breakdown' header dynamically and print a parseable summary line."""
    rows = _read_sheet_rows()

    # Find the header cell by label
    header_row_idx = component_col = None
    for row_idx, row in enumerate(rows):
        for col_idx, cell in enumerate(row):
            if isinstance(cell, str) and cell.strip() == PF_BREAKDOWN_LABEL:
                header_row_idx, component_col = row_idx, col_idx
                break
        if header_row_idx is not None:
            break

    if header_row_idx is None:
        print(f"  WARNING: '{PF_BREAKDOWN_LABEL}' header not found in sheet", file=sys.stderr)
        return

    # Read rows below header: label | amount | percentage
    components = []
    total = None
    for row in rows[header_row_idx + 1:]:
        if len(row) <= component_col:
            continue
        label = str(row[component_col]).strip() if row[component_col] else ""
        amount_raw = row[component_col + 1] if len(row) > component_col + 1 else None
        pct_raw    = row[component_col + 2] if len(row) > component_col + 2 else None

        if amount_raw is None:
            break
        amount_str = re.sub(r"[^\d.-]", "", str(amount_raw))
        if not amount_str or amount_str == "-":
            if not label:
                break  # totals row with bad value — nothing useful after this
            bad = _find_bad_tickers("US Portfolio") if label == "US PF" else []
            detail = f" (caused by: {', '.join(bad)})" if bad else ""
            print(f"  WARNING: {label} price data unavailable{detail} — skipping", file=sys.stderr)
            continue
        amount = float(amount_str)
        amount_display = f"{'-' if amount < 0 else ''}${abs(amount):,.2f}"

        if not label:
            total = amount  # blank label = total row
            break
        if pct_raw is not None:
            pct_str = str(pct_raw).strip()
            try:
                if pct_str.endswith("%"):
                    pct = float(pct_str[:-1])
                else:
                    pct = float(pct_str) * 100
                components.append(f"{label} {amount_display} {pct:.2f}%")
            except ValueError:
                components.append(f"{label} {amount_display}")

        if label == "US PF" and monarch_us_pf is not None and monarch_us_pf > 0:
            divergence = abs(amount - monarch_us_pf) / monarch_us_pf
            if divergence > 0.25:
                print(
                    f"WARNING: US PF sheet value (${amount:,.0f}) diverges from "
                    f"Monarch estimate (${monarch_us_pf:,.0f}) by {divergence:.0%} — "
                    f"GOOGLEFINANCE may have bad prices",
                    file=sys.stderr,
                )

    parts = components + ([f"Total ${total:,.2f}"] if total else [])
    print(f"PF Summary: {' | '.join(parts)}")


# ── Step 5b: Print uninvested cash breakdown ──────────────────────────────────
_UNINVESTED_TICKERS = {"CUR:USD", "FCASH", "FDRXX", "SPAXX"}


def print_uninvested_cash(cookie: str) -> None:
    """Print per-account uninvested cash as structured log lines (>= $1 only)."""
    accounts = get_monarch_accounts(cookie)
    brokerage_accounts = [
        a for a in accounts
        if a.get("type", {}).get("name") == "brokerage" and not a.get("deactivatedAt")
    ]

    for acct in brokerage_accounts:
        account_id = acct["id"]
        name = account_label(acct)
        payload = json.dumps({
            "query": _SGOV_HOLDINGS_QUERY,
            "variables": {"accountId": account_id},
        }).encode()
        result = monarch_request(cookie, payload)
        edges = (
            result.get("data", {})
            .get("portfolio", {})
            .get("aggregateHoldings", {})
            .get("edges", [])
        )
        for edge in edges:
            node = edge.get("node", {})
            for holding in node.get("holdings", []):
                if holding.get("ticker") in _UNINVESTED_TICKERS:
                    value = node.get("totalValue", 0.0) or 0.0
                    if value >= 1.0:
                        print(f"[Cash] {name}: ${value:.2f}")
                    break


# ── Step 5b-2: Fetch Monarch equity total for US PF sanity check ─────────────
def get_monarch_us_pf_estimate(cookie: str) -> float:
    """Sum Monarch's totalValue for equity holdings across all active brokerage accounts.

    Used to sanity-check the sheet's GOOGLEFINANCE-computed US PF value.
    """
    accounts = get_monarch_accounts(cookie)
    brokerage_ids = [
        a["id"] for a in accounts
        if a.get("type", {}).get("name") == "brokerage" and not a.get("deactivatedAt")
    ]
    _skip = _UNINVESTED_TICKERS | {"SGOV"}
    total = 0.0
    for account_id in brokerage_ids:
        payload = json.dumps({
            "query": _SGOV_HOLDINGS_QUERY,
            "variables": {"accountId": account_id},
        }).encode()
        result = monarch_request(cookie, payload)
        edges = (
            result.get("data", {})
            .get("portfolio", {})
            .get("aggregateHoldings", {})
            .get("edges", [])
        )
        for edge in edges:
            node = edge.get("node", {})
            holdings = node.get("holdings", [])
            ticker = holdings[0].get("ticker", "") if holdings else ""
            if ticker and ticker not in _skip and re.match(r"^[A-Z]{1,5}$", ticker):
                total += node.get("totalValue", 0.0) or 0.0
    return round(total, 2)


# ── Step 5c: Print Emergency Fund breakdown ───────────────────────────────────
def print_ef_breakdown(balances: dict[int, float]) -> None:
    """Emit [EF] log lines for each matched account in SHEET_ACCOUNTS."""
    for i, entry in enumerate(SHEET_ACCOUNTS):
        balance = balances.get(i)
        if balance is None:
            continue
        category = entry["sheet_category"]
        institution = entry["sheet_institution"]
        # Last 4 digits tell apart accounts at the same bank. Manual accounts have none.
        mask = entry.get("mask")
        label = f"{institution} ··{mask}" if mask else institution
        print(f"[EF] {category}|{label}: ${balance:.2f}")


# ── Step 5d: Print home value ─────────────────────────────────────────────────
def print_home_value(cookie: str) -> None:
    """Emit [Home] log lines for Zillow home value and mortgage."""
    accounts = get_monarch_accounts(cookie)
    home_value = None
    mortgage = None
    for acct in accounts:
        if acct.get("deactivatedAt"):
            continue
        acct_type = (acct.get("type") or {}).get("name", "")
        balance = acct.get("displayBalance") or 0.0
        if acct_type == "real_estate" and balance > 0:
            home_value = balance
        elif acct_type == "loan":
            mortgage = abs(balance)
    if home_value is not None:
        print(f"[Home] Value: ${home_value:,.2f}")
    if mortgage is not None:
        print(f"[Home] Mortgage: ${mortgage:,.2f}")
    if home_value is not None and mortgage is not None:
        print(f"[Home] Equity: ${home_value - mortgage:,.2f}")


# ── Step 5e: Emergency fund target ────────────────────────────────────────────
# The Emergency_Funds table at the top of PF Summary is topped up to the
# emergency-fund target by a plug row (Bond ETF / iShares) whose formula is
# "=<target>-sum(C<first>:C<last-1>)" — the constant IS the target, and
# Harshit edits it in the sheet (50000 -> 60000 -> ...). The sync writes only
# the real accounts' amount cells (Step 4), never the plug row, so the
# formula and its constant survive every run untouched; this step just reads
# the target back out and hands it to format_email via a log line.
_EF_TABLE_HEADER = ("Category", "Institution", "Amount")
_EF_PLUG_RE = re.compile(r"^=\s*([0-9][0-9,]*(?:\.\d+)?)\s*-\s*SUM\(", re.IGNORECASE)
_EF_TOTAL_RE = re.compile(r"^=\s*SUM\(", re.IGNORECASE)


def _ef_cell_str(row: list, idx: int) -> str:
    if idx < len(row) and row[idx] is not None:
        return str(row[idx]).strip()
    return ""


def _ef_parse_amount(cell) -> float | None:
    if cell is None:
        return None
    clean = re.sub(r"[^0-9.\-]", "", str(cell))
    if not clean or clean in ("-", ".", "-."):
        return None
    try:
        return float(clean)
    except ValueError:
        return None


def extract_ef_target(formula_rows: list, value_rows: list) -> float | None:
    """Emergency-fund target from the PF Summary Emergency_Funds table.

    Primary source: the constant in the plug row's formula
    (``=<target>-sum(...)``) — the last table row topped up by formula.
    Fallback: the table's total row (blank category/institution, a SUM
    formula), whose value equals the target by construction. Returns None
    when the table structure isn't found.
    """
    header_idx = None
    for i, row in enumerate(value_rows):
        if tuple(_ef_cell_str(row, c) for c in range(3)) == _EF_TABLE_HEADER:
            header_idx = i
            break
    if header_idx is None:
        return None

    data_rows = []
    for i in range(header_idx + 1, len(value_rows)):
        row = value_rows[i]
        if _ef_cell_str(row, 0) and _ef_cell_str(row, 1):
            data_rows.append(i)
        else:
            break
    if not data_rows:
        return None

    # Plug row: the last data row whose amount formula is <constant>-SUM(...).
    for i in reversed(data_rows):
        frow = formula_rows[i] if i < len(formula_rows) else []
        m = _EF_PLUG_RE.match(_ef_cell_str(frow, 2))
        if m:
            return float(m.group(1).replace(",", ""))

    # Fallback: the total row directly below the data rows.
    last = data_rows[-1]
    for i in range(last + 1, min(last + 3, len(value_rows))):
        if _ef_cell_str(value_rows[i], 0) or _ef_cell_str(value_rows[i], 1):
            continue
        frow = formula_rows[i] if i < len(formula_rows) else []
        if _EF_TOTAL_RE.match(_ef_cell_str(frow, 2)):
            cell = value_rows[i][2] if len(value_rows[i]) > 2 else None
            return _ef_parse_amount(cell)
    return None


def print_ef_target(service=None) -> float | None:
    """Emit the [EmergencyFund] log line for format_email. Never raises."""
    try:
        service = service or _sheets_service(readonly=True)
        values = service.spreadsheets().values().get(
            spreadsheetId=SHEET_ID, range=f"'{SHEET_TAB}'",
        ).execute().get("values", [])
        formulas = service.spreadsheets().values().get(
            spreadsheetId=SHEET_ID, range=f"'{SHEET_TAB}'",
            valueRenderOption="FORMULA",
        ).execute().get("values", [])
        target = extract_ef_target(formulas, values)
    except Exception as e:  # the EF target must never fail the sync
        print(f"  WARNING: emergency fund target read failed ({e})", file=sys.stderr)
        target = None
    if target is None:
        print("[EmergencyFund] WARNING: target not found in PF Summary — email line omitted")
        return None
    print(f"[EmergencyFund] Target: ${target:,.2f}")
    return target


# ── Step 7: Transient adjustments ─────────────────────────────────────────────
# Registry of temporary net-worth distortions (in-flight transfers staged in a
# manual "Transient" Monarch account, manual-account corrections, corporate
# actions). Lives at the repo root; the workflow never edits it — the morning
# sweep closes entries from this run's email report. Detection runs BEFORE
# application every run, so a resolved entry is never re-staged. Every
# Transient account is then reconciled against the registry: staging left
# behind by a registry close is withdrawn, and any balance the registry
# cannot explain is warned about, never written away.
TRANSIENT_REGISTRY_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "transient-adjustments.json"
)

_TXN_LIST_QUERY = """
query GetTransactionsList($offset: Int, $limit: Int, $filters: TransactionFilterInput, $orderBy: TransactionOrdering) {
    allTransactions(filters: $filters) {
        totalCount
        results(offset: $offset, limit: $limit, orderBy: $orderBy) {
            id
            amount
            pending
            date
            account { id }
        }
    }
}
"""

_UPDATE_ACCOUNT_MUTATION = """
mutation Common_UpdateAccount($input: UpdateAccountMutationInput!) {
    updateAccount(input: $input) {
        account {
            id
            displayName
            displayBalance
        }
        errors {
            message
        }
    }
}
"""


def _read_transient_registry(path: str | None = None) -> list | None:
    """Return the registry's raw adjustments list, or None when unavailable.

    A missing/unreadable registry must never fail the sync — the caller logs
    the summary line and continues with no adjustments.
    """
    path = path or TRANSIENT_REGISTRY_PATH
    try:
        with open(path) as f:
            data = json.load(f)
    except FileNotFoundError:
        print("[Transient] WARNING: registry file not found — skipping transient adjustments")
        return None
    except (OSError, json.JSONDecodeError) as e:
        print(f"[Transient] WARNING: registry unreadable ({e}) — skipping transient adjustments")
        return None
    entries = data.get("adjustments") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        print("[Transient] WARNING: registry has no 'adjustments' list — skipping transient adjustments")
        return None
    return [e for e in entries if isinstance(e, dict)]


def load_transient_registry(path: str | None = None) -> list | None:
    """Return the registry's OPEN entries, or None when it is unavailable."""
    entries = _read_transient_registry(path)
    if entries is None:
        return None
    return [e for e in entries if e.get("status") == "open"]


def get_monarch_accounts_ext(cookie: str) -> list:
    """Accounts with institution names (for destination matching) + balances."""
    payload = json.dumps({
        "query": "{ accounts { id displayName displayBalance institution { name } } }",
    }).encode()
    result = monarch_request(cookie, payload)
    return result.get("data", {}).get("accounts", [])


def get_monarch_transactions(cookie: str, account_ids: list, start_date: str,
                             end_date: str) -> list:
    """All transactions for the given accounts in [start_date, end_date]."""
    txns: list = []
    offset = 0
    limit = 100
    for _ in range(20):  # page cap — detection windows are short
        payload = json.dumps({
            "query": _TXN_LIST_QUERY,
            "variables": {
                "offset": offset,
                "limit": limit,
                "orderBy": "date",
                "filters": {
                    "search": "",
                    "categories": [],
                    "accounts": account_ids,
                    "tags": [],
                    "startDate": start_date,
                    "endDate": end_date,
                },
            },
        }).encode()
        result = monarch_request(cookie, payload)
        block = result.get("data", {}).get("allTransactions", {})
        page = block.get("results", []) or []
        txns.extend(page)
        total = block.get("totalCount") or 0
        if not page or len(txns) >= total:
            break
        offset += limit
    return txns


def update_monarch_account(cookie: str, account_id: str, balance: float) -> dict:
    """Write an absolute balance to any Monarch account (Common_UpdateAccount)."""
    payload = json.dumps({
        "query": _UPDATE_ACCOUNT_MUTATION,
        "variables": {"input": {"id": account_id, "displayBalance": balance}},
    }).encode()
    result = monarch_request(cookie, payload)
    update = result.get("data", {}).get("updateAccount", {})
    errors = update.get("errors", [])
    if errors:
        raise RuntimeError(f"updateAccount errors for {account_id}: {errors}")
    return update.get("account", {})


def find_destination_credit(cookie: str, check: dict, accounts: list,
                            today: datetime.date) -> str | None:
    """Return the landed date if a matching credit reached the destination.

    Matches a non-pending credit (amount > 0) within ±tolerance of the entry
    amount, in any Monarch account at the named institution, on/after `since`.
    """
    institution = str(check.get("institution", "")).lower()
    if not institution:
        return None
    dest_ids = [
        a["id"] for a in accounts
        if institution in ((a.get("institution") or {}).get("name") or "").lower()
        or institution in (a.get("displayName") or "").lower()
    ]
    if not dest_ids:
        return None
    target = float(check.get("amount_usd") or 0)
    tolerance = float(check.get("tolerance_usd", 1.00))
    since = str(check.get("since") or "1970-01-01")
    end = (today + datetime.timedelta(days=1)).isoformat()
    for txn in get_monarch_transactions(cookie, dest_ids, since, end):
        amount = txn.get("amount") or 0.0
        if txn.get("pending"):
            continue
        if amount > 0 and abs(amount - target) <= tolerance \
                and (txn.get("date") or "") >= since:
            return txn["date"]
    return None


def _transient_entry_amount(entry: dict) -> float:
    if entry.get("amount_usd") is not None:
        return float(entry["amount_usd"])
    for key in ("staging", "correction"):
        block = entry.get(key)
        if isinstance(block, dict) and block.get("applied_amount_usd") is not None:
            return float(block["applied_amount_usd"])
        if isinstance(block, dict) and block.get("amount_usd") is not None:
            return float(block["amount_usd"])
    return 0.0


def _transient_days_open(entry: dict, today: datetime.date) -> int:
    try:
        opened = datetime.date.fromisoformat(str(entry.get("opened")))
        return max((today - opened).days, 0)
    except (TypeError, ValueError):
        return 0


def _closed_staging_attribution(settled_entries: list, acct_id: str,
                                diff: float) -> tuple[float, float]:
    """Split an excess Transient balance into (explained, unexplained) parts.

    Settled entries (registry-closed, plus any resolved earlier in this run)
    are attributed most-recently-settled first, as a prefix: an entry counts
    only when every more-recent settled entry for the account counts too, and
    attribution stops at the first entry that would overshoot the excess.
    The excess is cleanly explained only when a prefix sums exactly to it.
    That is what makes a registry close self-cleaning — the just-closed entry
    is the most recent, so its staging is attributed first — without letting
    older, long-since-withdrawn staging "explain" a fresh manual balance.
    Anything left unexplained is money the registry does not know about:
    the caller warns and never writes it away.
    """
    amounts = []
    for entry in settled_entries:
        staging = entry.get("staging")
        if isinstance(staging, dict) \
                and str(staging.get("monarch_account_id") or "") == acct_id:
            amounts.append((
                str(entry.get("closed_on") or ""),
                float(staging.get("applied_amount_usd")
                      or _transient_entry_amount(entry)),
            ))
    amounts.sort(key=lambda item: item[0], reverse=True)
    explained = 0.0
    for _settled_on, amount in amounts:
        if explained + amount > diff + 0.005:
            break
        explained += amount
    return round(explained, 2), round(diff - explained, 2)


def process_transient_adjustments(cookie: str, today: datetime.date | None = None,
                                  registry_path: str | None = None) -> None:
    """Detect resolutions, then apply staging/corrections. Never raises."""
    today = today or datetime.date.today()
    all_entries = _read_transient_registry(registry_path)
    if all_entries is None:
        print("[Transient] Summary: registry unavailable")
        return
    entries = [e for e in all_entries if e.get("status") == "open"]
    closed_entries = [e for e in all_entries if e.get("status") == "closed"]
    try:
        accounts = get_monarch_accounts_ext(cookie)
        by_id = {a["id"]: a for a in accounts}

        # 1) DETECT — before any application, so resolved entries never re-stage.
        resolved: dict[str, str] = {}  # entry id -> landed date
        for entry in entries:
            check = entry.get("check")
            if entry.get("type") == "in-flight-transfer" \
                    and isinstance(check, dict) \
                    and check.get("kind") == "credit-in-institution":
                landed = find_destination_credit(cookie, check, accounts, today)
                if landed:
                    resolved[entry["id"]] = landed
                    print(f"[Transient] Cleared: {entry['id']} | "
                          f"{entry.get('title') or entry.get('description', '')} | "
                          f"${_transient_entry_amount(entry):,.2f} | landed {landed}")

        # 2) RECONCILE staging — every Transient account, every run. An
        # account's target is the SUM of its unresolved open staging amounts
        # (0 when every entry resolved, which is what zeroes a cleared
        # entry's contribution). A shortfall against the target is applied
        # (the target IS the registry's open staging). An EXCESS is written
        # back only when it is exactly staging left behind by settled
        # entries (registry closes, or entries resolved in step 1); any
        # remainder the registry cannot explain is warned about and left
        # untouched — it may be money staged manually outside the registry.
        staging_targets: dict[str, float] = {}
        for entry in entries:
            staging = entry.get("staging")
            if isinstance(staging, dict) and staging.get("monarch_account_id"):
                acct_id = str(staging["monarch_account_id"])
                staging_targets.setdefault(acct_id, 0.0)
                if entry["id"] not in resolved:
                    staging_targets[acct_id] += float(
                        staging.get("applied_amount_usd")
                        or _transient_entry_amount(entry)
                    )
        # Entries resolved in step 1 settle today: for attribution they are
        # the most recent settled entries for their account.
        settled_entries = list(closed_entries)
        for entry in entries:
            if entry["id"] in resolved:
                settled = dict(entry)
                settled["closed_on"] = today.isoformat()
                settled_entries.append(settled)
        transient_ids = [a["id"] for a in accounts
                         if (a.get("displayName") or "") == "Transient"]
        reconcile_ids = list(staging_targets) + [
            acct_id for acct_id in transient_ids
            if acct_id not in staging_targets
        ]
        staged_total = 0.0
        staged_before = 0.0
        staged_changed = False
        for acct_id in reconcile_ids:
            target = round(staging_targets.get(acct_id, 0.0), 2)
            current = float((by_id.get(acct_id) or {}).get("displayBalance") or 0.0)
            staged_total += target
            staged_before += current
            diff = round(current - target, 2)
            if abs(diff) <= 0.005:
                continue
            name = (by_id.get(acct_id) or {}).get("displayName") or acct_id
            if diff < 0:
                update_monarch_account(cookie, acct_id, target)
                staged_changed = True
                print(f"[Transient] Staging updated: "
                      f"{name} ${current:,.2f} -> ${target:,.2f}")
                continue
            _explained, unexplained = _closed_staging_attribution(
                settled_entries, acct_id, diff)
            if unexplained <= 0.005:
                update_monarch_account(cookie, acct_id, target)
                staged_changed = True
                print(f"[Transient] Withdrew closed staging: "
                      f"{name} ${current:,.2f} -> ${target:,.2f}")
            else:
                print(f"[Transient] WARNING: unregistered balance "
                      f"${unexplained:,.2f} in Transient ({acct_id}) — "
                      f"not explained by the registry")

        # 3) APPLY manual-account corrections — write the corrected amount
        # into the (manual) account itself.
        for entry in entries:
            correction = entry.get("correction")
            if entry.get("type") == "manual-correction" \
                    and isinstance(correction, dict) \
                    and correction.get("monarch_account_id") \
                    and entry["id"] not in resolved:
                acct_id = str(correction["monarch_account_id"])
                target = round(float(correction.get("amount_usd") or 0), 2)
                current = float((by_id.get(acct_id) or {}).get("displayBalance") or 0.0)
                if abs(current - target) > 0.005:
                    update_monarch_account(cookie, acct_id, target)
                    print(f"[Transient] Corrected: "
                          f"{correction.get('monarch_account_name', acct_id)} "
                          f"${current:,.2f} -> ${target:,.2f}")

        # 4) REPORT the still-open entries for the email section.
        open_entries = [e for e in entries if e["id"] not in resolved]
        for entry in open_entries:
            line = (f"[Transient] Open: {entry['id']} | "
                    f"{entry.get('title') or entry.get('description', '')} | "
                    f"${_transient_entry_amount(entry):,.2f} | "
                    f"{_transient_days_open(entry, today)}d open")
            if entry.get("covers_zerodha_margin") and entry.get("amount_inr"):
                amount_inr = float(entry["amount_inr"])
                fx = float(entry.get("fx_rate") or 0) \
                    or _transient_entry_amount(entry) / amount_inr
                line += f" | margin-cover: INR {amount_inr:,.2f} @ {fx:.6f}"
            print(line)
        if staged_changed:
            print(f"[Transient] {len(open_entries)} open, ${staged_total:,.2f} "
                  f"staged (updated from ${staged_before:,.2f})")
        else:
            print(f"[Transient] {len(open_entries)} open, ${staged_total:,.2f} "
                  f"staged (no change)")
    except Exception as e:  # the transient step must never fail the sync
        print(f"[Transient] WARNING: transient step failed ({e}) — continuing without adjustments")
        print("[Transient] Summary: step failed")


# ── Overrides: sync-applied sheet overrides ───────────────────────────────────
# Durable corrections the sync itself re-applies every run, for facts the
# feeds get wrong for a while (e.g. Kite still showing a pre-split position
# until Zerodha credits the split shares). Registry at the repo root, same
# contract as transient-adjustments.json: the sync reads it, never edits it;
# the morning sweep closes entries from this run's email report (an entry
# whose fix has landed natively logs "Resolved natively" every run until
# closed). Runs after sync_indian_portfolio.py has rewritten the Indian tab
# from Kite and before any totals are read from it. Never raises.
OVERRIDES_REGISTRY_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "overrides.json"
)
INDIAN_PORTFOLIO_TAB = os.getenv("INDIAN_PORTFOLIO_TAB", "Indian Portfolio")
_INDIAN_TICKER_RE = re.compile(r"^[A-Z][A-Z0-9&]{0,19}$")
_GAIN_DENOM_RE = re.compile(r"/([0-9]+(?:\.[0-9]+)?)-1,\"\"\)$")


def _read_overrides_registry(path: str | None = None) -> list | None:
    """Return the registry's raw overrides list, or None when unavailable."""
    path = path or OVERRIDES_REGISTRY_PATH
    try:
        with open(path) as f:
            data = json.load(f)
    except FileNotFoundError:
        print("[Override] WARNING: registry file not found — skipping overrides")
        return None
    except (OSError, json.JSONDecodeError) as e:
        print(f"[Override] WARNING: registry unreadable ({e}) — skipping overrides")
        return None
    entries = data.get("overrides") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        print("[Override] WARNING: registry has no 'overrides' list — skipping overrides")
        return None
    return [e for e in entries if isinstance(e, dict)]


def _gain_denominator(formula: str) -> float | None:
    """The cost denominator of a gain formula '=IFERROR(<value>/<cost>-1,"")'."""
    m = _GAIN_DENOM_RE.search(formula or "")
    return float(m.group(1)) if m else None


def _with_gain_denominator(formula: str, new_denom: float) -> str:
    return _GAIN_DENOM_RE.sub(
        lambda _m: f"/{round(new_denom, 2)}-1,\"\")", formula, count=1)


def _read_indian_tab(service) -> dict:
    """Indian Portfolio tab state: per-ticker row/quantity/gain formula,
    plus the totals row (directly below the last ticker row) and its formula."""
    result = service.spreadsheets().values().get(
        spreadsheetId=SHEET_ID, range=f"'{INDIAN_PORTFOLIO_TAB}'!B:E",
        valueRenderOption="FORMULA",
    ).execute()
    rows = result.get("values", [])
    tickers: dict[str, dict] = {}
    last_ticker_row = 0
    for i, row in enumerate(rows):
        row_num = i + 1
        if row_num == 1 or not row:
            continue
        ticker = row[0].strip() if row else ""
        if not _INDIAN_TICKER_RE.match(ticker):
            continue
        try:
            qty = int(float(str(row[1]).replace(",", ""))) if len(row) > 1 else 0
        except (TypeError, ValueError):
            qty = 0
        tickers[ticker] = {
            "row": row_num,
            "quantity": qty,
            "gain_formula": row[3] if len(row) > 3 else "",
        }
        last_ticker_row = max(last_ticker_row, row_num)
    total_row = last_ticker_row + 1 if last_ticker_row else None
    total_formula = ""
    if total_row and len(rows) >= total_row:
        trow = rows[total_row - 1]
        total_formula = trow[3] if len(trow) > 3 else ""
    return {"tickers": tickers, "total_row": total_row,
            "total_formula": total_formula}


def _apply_stock_split_override(service, entry: dict, tab: dict) -> None:
    entry_id = entry.get("id")
    title = entry.get("title") or entry.get("description", "")
    ticker = str(entry.get("ticker") or "")
    mult = entry.get("quantity_multiplier")
    pre = entry.get("expected_pre_quantity")
    post = entry.get("expected_post_quantity")
    if not ticker or not isinstance(mult, (int, float)) \
            or not isinstance(pre, (int, float)) \
            or not isinstance(post, (int, float)):
        print(f"[Override] WARNING: {entry_id} stock-split fields incomplete — not applied")
        return
    pre, post, mult = int(pre), int(post), float(mult)
    info = tab["tickers"].get(ticker)
    if info is None:
        print(f"[Override] WARNING: {entry_id} ticker {ticker} not in the Indian Portfolio tab — not applied")
        return
    qty = info["quantity"]
    if qty == post:
        # Zerodha has credited the split shares — the feed is correct now.
        print(f"[Override] Resolved natively: {entry_id} | {title}")
        return
    if qty != pre:
        print(f"[Override] WARNING: {entry_id} quantity {qty} matches neither pre ({pre}) nor post ({post}) — not applied")
        return
    # Post-split/bonus: quantity x multiplier only. The price already trades
    # ex-split/ex-bonus, so value is restored by quantity alone; total cost
    # (the gain-formula denominator) is unchanged, keeping gain % correct.
    # (Scaling the denominator, as before Dec 24, 2026, broke SBCL gain %:
    # -41.6% shown vs +75.3% true.)
    data = [
        {"range": f"'{INDIAN_PORTFOLIO_TAB}'!C{info['row']}",
         "values": [[post]]},
    ]
    service.spreadsheets().values().batchUpdate(
        spreadsheetId=SHEET_ID,
        body={"valueInputOption": "USER_ENTERED", "data": data},
    ).execute()
    print(f"[Override] Applied: {entry_id} | {title} | qty {qty} -> {post}")


def process_overrides(registry_path: str | None = None, service=None) -> None:
    """Apply every open override to the Indian Portfolio tab. Never raises."""
    overrides = _read_overrides_registry(registry_path)
    if overrides is None:
        print("[Override] Summary: registry unavailable")
        return
    open_overrides = [o for o in overrides if o.get("status") == "open"]
    if not open_overrides:
        print("[Override] 0 open")
        return
    try:
        service = service or _sheets_service(readonly=False)
        tab = _read_indian_tab(service)
        for entry in open_overrides:
            if entry.get("type") == "stock-split":
                _apply_stock_split_override(service, entry, tab)
            else:
                print(f"[Override] WARNING: {entry.get('id')} unknown type {entry.get('type')!r} — not applied")
    except Exception as e:  # overrides must never fail the sync
        print(f"[Override] WARNING: override step failed ({e}) — continuing unoverridden")
        print("[Override] Summary: step failed")


# ── Main ──────────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    cookie = os.environ["MONARCH_COOKIE"]

    # Sync-applied overrides (the Indian tab was just rewritten from Kite by
    # the previous workflow step; totals are read right after — never fails)
    print("Applying sync overrides...")
    process_overrides()

    # Zerodha → Monarch
    print("Fetching Indian PF balance from Google Sheets...")
    balance = get_indian_pf_balance()
    print(f"  Found: ${balance:,.2f}")
    print("Updating Monarch Money (Zerodha)...")
    update_monarch(balance)

    # Transient adjustments (detect-before-apply; never fails the run)
    print("\nProcessing transient adjustments...")
    process_transient_adjustments(cookie)

    # Monarch → Google Sheets
    print("\nFetching account balances from Monarch...")
    balances = get_account_balances(cookie)
    print(f"  Found {len(balances)} accounts")

    print("Fetching SGOV holdings from Monarch...")
    sgov_total = print_sgov_breakdown(cookie)
    print(f"  SGOV total: {sgov_total:,.4f} shares")

    print("Fetching uninvested cash from Monarch...")
    print_uninvested_cash(cookie)

    print("Writing to Google Sheets...")
    update_google_sheet(balances, sgov_total)

    print("Emergency fund balances:")
    print_ef_breakdown(balances)
    print_ef_target()

    print("\nFetching home value from Monarch...")
    print_home_value(cookie)

    print("\nFetching Monarch net worth...")
    print_net_worth(cookie)

    print("\nFetching Monarch US PF estimate for sanity check...")
    monarch_us_pf = get_monarch_us_pf_estimate(cookie)
    print(f"  Monarch equity estimate: ${monarch_us_pf:,.2f}")

    print("\nReading PF summary...")
    print_pf_summary(monarch_us_pf=monarch_us_pf)

    print("\nDone.")
