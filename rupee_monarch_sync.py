#!/usr/bin/env python3
"""Rupee Ledger -> Monarch sync (production, wired Nov 2026).

Pushes The Rupee Ledger's INR balances into the Monarch manual accounts
"ICICI" (combined NRE + NRO + NIB) and "PPF", converted at the latest
Frankfurter daily reference rate (INR->USD, no API key).

Dispatched weekly by the Rupee Ledger SMS refresh job with the fresh INR
totals as inputs (ICICI_INR / PPF_INR env vars). Uses the same Monarch web
GraphQL path as sync.py (MONARCH_COOKIE + Common_UpdateAccount mutation).
Prints before/after balances and verifies the written values by re-reading
the accounts.
"""

import json
import os
import sys
import urllib.request
from decimal import Decimal, ROUND_HALF_UP

from monarch_auth import report_auth_failure

FX_URL = "https://api.frankfurter.dev/v2/rate/inr/usd"
TARGETS = {
    "ICICI": Decimal(os.environ.get("ICICI_INR", "244187.01")),
    "PPF": Decimal(os.environ.get("PPF_INR", "213237.00")),
}


def _cookie_value(cookie: str, name: str) -> str:
    for part in cookie.split(";"):
        key, _, value = part.strip().partition("=")
        if key == name:
            return value
    raise ValueError(f"Cookie '{name}' not found in MONARCH_COOKIE")


def monarch_request(cookie: str, payload: bytes) -> dict:
    import urllib.error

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
        if report_auth_failure(e):
            raise RuntimeError(
                "MONARCH_COOKIE expired or invalid — Monarch returned "
                f"HTTP {e.code}. Refresh the MONARCH_COOKIE secret."
            ) from e
        raise


def get_accounts(cookie: str) -> list:
    payload = json.dumps({
        "query": "{ accounts { id displayName displayBalance } }",
    }).encode()
    result = monarch_request(cookie, payload)
    return result.get("data", {}).get("accounts", [])


def update_account(cookie: str, account_id: str, balance: float) -> dict:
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
        "variables": {"input": {"id": account_id, "displayBalance": balance}},
    }).encode()
    result = monarch_request(cookie, payload)
    update = result.get("data", {}).get("updateAccount", {})
    errors = update.get("errors", [])
    if errors:
        raise RuntimeError(f"updateAccount errors: {errors}")
    return update.get("account", {})


def main() -> int:
    cookie = os.environ["MONARCH_COOKIE"]

    with urllib.request.urlopen(FX_URL) as resp:
        fx = json.loads(resp.read())
    rate = Decimal(str(fx["rate"]))
    print(f"[RupeeMonarch] Frankfurter INR->USD rate {rate} (dated {fx['date']})")

    accounts = {a["displayName"]: a for a in get_accounts(cookie)}
    plan = {}
    for name, inr in TARGETS.items():
        acct = accounts.get(name)
        if acct is None:
            print(f"[RupeeMonarch] ERROR: no Monarch account named '{name}'", file=sys.stderr)
            return 1
        usd = (inr * rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        plan[name] = (acct, inr, usd)
        print(f"[RupeeMonarch] {name}: Rs {inr:,.2f} -> ${usd:,.2f} "
              f"(Monarch now ${acct.get('displayBalance'):,.2f})")

    for name, (acct, inr, usd) in plan.items():
        updated = update_account(cookie, acct["id"], float(usd))
        print(f"[RupeeMonarch] Updated {updated.get('displayName')} -> "
              f"${updated.get('displayBalance'):,.2f}")

    after = {a["displayName"]: a for a in get_accounts(cookie)}
    ok = True
    for name, (acct, inr, usd) in plan.items():
        got = after[name].get("displayBalance")
        match = got is not None and abs(got - float(usd)) < 0.005
        ok = ok and match
        print(f"[RupeeMonarch] Verify {name}: ${got:,.2f} "
              f"({'OK' if match else 'MISMATCH, expected $' + format(usd, ',.2f')})")

    # One-off Zerodha correction: armed only when zerodha_oneoff.json sits in
    # the repo checkout (placed for a single manual dispatch, removed right
    # after). Sets the Monarch "Zerodha" account to the file's USD amount —
    # used when the sheet's Indian PF total is corrected ahead of the daily
    # sync (e.g. a stock split Zerodha has not credited yet).
    oneoff_path = os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "zerodha_oneoff.json")
    if os.path.exists(oneoff_path):
        with open(oneoff_path) as fh:
            z_usd = Decimal(str(json.load(fh)["usd"]))
        zacct = accounts.get("Zerodha")
        if zacct is None:
            print("[ZerodhaOneoff] ERROR: no Monarch account named 'Zerodha'",
                  file=sys.stderr)
            return 1
        print(f"[ZerodhaOneoff] Zerodha -> ${z_usd:,.2f} "
              f"(Monarch now ${zacct.get('displayBalance'):,.2f})")
        updated = update_account(cookie, zacct["id"], float(z_usd))
        print(f"[ZerodhaOneoff] Updated {updated.get('displayName')} -> "
              f"${updated.get('displayBalance'):,.2f}")
        after_z = {a["displayName"]: a for a in get_accounts(cookie)}
        got = after_z["Zerodha"].get("displayBalance")
        zmatch = got is not None and abs(got - float(z_usd)) < 0.005
        print(f"[ZerodhaOneoff] Verify Zerodha: ${got:,.2f} "
              f"({'OK' if zmatch else 'MISMATCH'})")
        if not zmatch:
            return 1

    print("[RupeeMonarch] DONE" if ok else "[RupeeMonarch] FAILED verification")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
