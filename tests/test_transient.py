"""Tests for transient-adjustment support in sync.py and format_email.py.

Covers: registry loading (missing/malformed/closed entries), staging-sum
application (incl. the POC no-write case), detect-before-apply ordering
(a resolved entry is zeroed, never re-staged), credit matching rules,
manual-correction application, Transient-account reconciliation (closed
entries' staging withdrawn; unregistered balances warned, never written),
and the email section rendering.
"""

import datetime
import json
import os
import sys
from unittest.mock import patch

import pytest

os.environ.setdefault("GSHEET_SHEET_ID", "test-sheet-id")
os.environ.setdefault("GSHEET_SERVICE_ACCOUNT_JSON", json.dumps({"type": "service_account"}))
os.environ.setdefault("MONARCH_COOKIE", "test-token")
os.environ.setdefault(
    "ACCOUNTS_JSON",
    '[{"mask": "1234", "sheet_category": "Bank", "sheet_institution": "Chase"}]',
)

import format_email as fe
import sync

TODAY = datetime.date(2026, 11, 30)
TRANSIENT_ID = "212517796292496161"
OTHER_TRANSIENT_ID = "219931672014391361"


def _poc_entry(**overrides):
    entry = {
        "id": "poc-2026-11-30-robinhood-chase",
        "opened": "2026-11-30",
        "type": "in-flight-transfer",
        "poc": True,
        "title": "Robinhood → Chase",
        "description": "Hypothetical POC: $5,000 transfer from Robinhood to Chase, in transit",
        "amount_usd": 5000.0,
        "source_account": "Robinhood (feed)",
        "destination_account": "Chase (feed)",
        "staging": {
            "monarch_account_name": "Transient",
            "monarch_account_id": TRANSIENT_ID,
            "applied_amount_usd": 5000.0,
        },
        "check": {
            "kind": "credit-in-institution",
            "institution": "Chase",
            "amount_usd": 5000.0,
            "tolerance_usd": 1.0,
            "since": "2026-11-30",
        },
        "resolution": "A $5,000 credit lands in the Chase account",
        "status": "open",
    }
    entry.update(overrides)
    return entry


def _accounts(transient_balance=5000.0):
    return [
        {"id": TRANSIENT_ID, "displayName": "Transient",
         "displayBalance": transient_balance, "institution": None},
        {"id": OTHER_TRANSIENT_ID, "displayName": "Transient",
         "displayBalance": 0.0, "institution": None},
        {"id": "chase-1", "displayName": "Checking (...8843)",
         "displayBalance": 11400.59, "institution": {"name": "Chase"}},
    ]


def _write_registry(tmp_path, entries):
    path = tmp_path / "transient-adjustments.json"
    path.write_text(json.dumps({"version": 1, "adjustments": entries}))
    return str(path)


def _run(tmp_path, entries, accounts, txns, capsys):
    """Run the transient step fully mocked; return (writes, stdout)."""
    writes = []

    def fake_update(cookie, account_id, balance):
        writes.append((account_id, balance))
        return {"id": account_id, "displayBalance": balance}

    with patch.object(sync, "get_monarch_accounts_ext", return_value=accounts), \
         patch.object(sync, "get_monarch_transactions", return_value=txns), \
         patch.object(sync, "update_monarch_account", side_effect=fake_update):
        sync.process_transient_adjustments(
            "cookie", today=TODAY, registry_path=_write_registry(tmp_path, entries))
    return writes, capsys.readouterr().out


# ── Registry loading ──────────────────────────────────────────────────────────

def test_load_missing_registry_returns_none(tmp_path, capsys):
    assert sync.load_transient_registry(str(tmp_path / "nope.json")) is None
    assert "registry file not found" in capsys.readouterr().out


def test_load_malformed_registry_returns_none(tmp_path, capsys):
    path = tmp_path / "bad.json"
    path.write_text("{not json")
    assert sync.load_transient_registry(str(path)) is None
    assert "registry unreadable" in capsys.readouterr().out


def test_load_registry_without_adjustments_list_returns_none(tmp_path):
    path = tmp_path / "reg.json"
    path.write_text(json.dumps({"version": 1}))
    assert sync.load_transient_registry(str(path)) is None


def test_load_registry_returns_only_open_entries(tmp_path):
    path = _write_registry(tmp_path, [
        _poc_entry(),
        _poc_entry(id="closed-1", status="closed"),
    ])
    entries = sync.load_transient_registry(path)
    assert [e["id"] for e in entries] == ["poc-2026-11-30-robinhood-chase"]


def test_missing_registry_prints_unavailable_summary(tmp_path, capsys):
    sync.process_transient_adjustments(
        "cookie", today=TODAY, registry_path=str(tmp_path / "nope.json"))
    assert "[Transient] Summary: registry unavailable" in capsys.readouterr().out


# ── Credit matching (detection) ───────────────────────────────────────────────

def _credit(amount=5000.0, date="2026-11-30", pending=False):
    return {"id": "t1", "amount": amount, "pending": pending, "date": date,
            "account": {"id": "chase-1"}}


def test_credit_match_within_tolerance():
    check = _poc_entry()["check"]
    with patch.object(sync, "get_monarch_transactions",
                      return_value=[_credit(5000.99)]):
        landed = sync.find_destination_credit("c", check, _accounts(), TODAY)
    assert landed == "2026-11-30"


def test_credit_outside_tolerance_does_not_match():
    check = _poc_entry()["check"]
    with patch.object(sync, "get_monarch_transactions",
                      return_value=[_credit(5001.01)]):
        assert sync.find_destination_credit("c", check, _accounts(), TODAY) is None


def test_pending_credit_does_not_match():
    check = _poc_entry()["check"]
    with patch.object(sync, "get_monarch_transactions",
                      return_value=[_credit(pending=True)]):
        assert sync.find_destination_credit("c", check, _accounts(), TODAY) is None


def test_debit_does_not_match():
    check = _poc_entry()["check"]
    with patch.object(sync, "get_monarch_transactions",
                      return_value=[_credit(-5000.0)]):
        assert sync.find_destination_credit("c", check, _accounts(), TODAY) is None


def test_credit_before_since_does_not_match():
    check = _poc_entry()["check"]
    with patch.object(sync, "get_monarch_transactions",
                      return_value=[_credit(date="2026-11-29")]):
        assert sync.find_destination_credit("c", check, _accounts(), TODAY) is None


def test_no_destination_accounts_no_match():
    check = _poc_entry()["check"]
    accounts = [{"id": "x", "displayName": "Other", "displayBalance": 0.0,
                 "institution": {"name": "Wells Fargo"}}]
    with patch.object(sync, "get_monarch_transactions", return_value=[_credit()]):
        assert sync.find_destination_credit("c", check, accounts, TODAY) is None


# ── Apply: staging sums ───────────────────────────────────────────────────────

def test_poc_no_credit_stays_open_and_no_write(tmp_path, capsys):
    """The live POC case: balance already equals the staged sum → no write."""
    writes, out = _run(tmp_path, [_poc_entry()], _accounts(5000.0), [], capsys)
    assert writes == []
    assert "[Transient] Open: poc-2026-11-30-robinhood-chase | Robinhood → Chase | $5,000.00 | 0d open" in out
    assert "[Transient] 1 open, $5,000.00 staged (no change)" in out


def test_staging_written_when_balance_differs(tmp_path, capsys):
    writes, out = _run(tmp_path, [_poc_entry()], _accounts(0.0), [], capsys)
    assert writes == [(TRANSIENT_ID, 5000.0)]
    assert "staged (updated from $0.00)" in out


def test_staging_sums_multiple_entries_same_account(tmp_path, capsys):
    second = _poc_entry(id="second", title="Second move", amount_usd=2500.0)
    second["staging"] = dict(second["staging"], applied_amount_usd=2500.0)
    second.pop("check")  # uncheckable entries simply stay open
    writes, out = _run(tmp_path, [_poc_entry(), second], _accounts(5000.0), [], capsys)
    assert writes == [(TRANSIENT_ID, 7500.0)]
    assert "[Transient] 2 open, $7,500.00 staged" in out


def test_resolved_entry_is_zeroed_and_never_restaged(tmp_path, capsys):
    """Detect-before-apply: the credit landed, so the staging contribution is
    removed in the same run (target sum drops to $0) and a Cleared line is
    printed; the entry is not listed as open."""
    writes, out = _run(
        tmp_path, [_poc_entry()], _accounts(5000.0),
        [_credit(5000.0, date="2026-11-30")], capsys)
    assert writes == [(TRANSIENT_ID, 0.0)]
    assert "[Transient] Cleared: poc-2026-11-30-robinhood-chase | Robinhood → Chase | $5,000.00 | landed 2026-11-30" in out
    assert "[Transient] Open:" not in out
    assert "[Transient] 0 open, $0.00 staged" in out


def test_entry_without_check_stays_open(tmp_path, capsys):
    entry = _poc_entry()
    entry.pop("check")
    writes, out = _run(tmp_path, [entry], _accounts(5000.0),
                       [_credit(5000.0)], capsys)
    assert writes == []
    assert "[Transient] Open:" in out
    assert "Cleared" not in out


# ── Reconcile: closed staging + unregistered balances ─────────────────────────

def test_closed_entry_staging_is_withdrawn(tmp_path, capsys):
    """The Nov 30 POC-close gap: the entry was closed in the registry while
    its staging still sat in the account → withdrawn to the $0 target."""
    closed = _poc_entry(status="closed", closed_on="2026-11-30")
    writes, out = _run(tmp_path, [closed], _accounts(5000.0), [], capsys)
    assert writes == [(TRANSIENT_ID, 0.0)]
    assert "[Transient] Withdrew closed staging: Transient $5,000.00 -> $0.00" in out
    assert "[Transient] 0 open, $0.00 staged (updated from $5,000.00)" in out


def test_second_close_withdraws_via_prefix_attribution(tmp_path, capsys):
    """Two closes over time: the older entry's staging was already withdrawn,
    so only the most recent close explains the current excess — attribution
    is a most-recent-first prefix, not a sum of all closed entries ever."""
    older = _poc_entry(id="older", status="closed", closed_on="2026-11-28")
    newer = _poc_entry(id="newer", title="Second move", amount_usd=3000.0,
                       status="closed", closed_on="2026-11-30")
    newer["staging"] = dict(newer["staging"], applied_amount_usd=3000.0)
    writes, out = _run(tmp_path, [older, newer], _accounts(3000.0), [], capsys)
    assert writes == [(TRANSIENT_ID, 0.0)]
    assert "Withdrew closed staging" in out


def test_unregistered_balance_warns_and_writes_nothing(tmp_path, capsys):
    """Money in a Transient account that no registry entry explains (e.g.
    staged manually, here in the OTHER Transient account — reconciliation
    discovers accounts by name) is warned about, never written away."""
    accounts = _accounts(0.0)
    accounts[1]["displayBalance"] = 250.0
    writes, out = _run(tmp_path, [], accounts, [], capsys)
    assert writes == []
    assert (f"[Transient] WARNING: unregistered balance $250.00 in "
            f"Transient ({OTHER_TRANSIENT_ID}) — not explained by the registry") in out
    assert "[Transient] 0 open, $0.00 staged (no change)" in out


def test_mixed_closed_and_unexplained_warns_and_writes_nothing(tmp_path, capsys):
    """Closed staging ($5,000) plus an extra unexplained $1,000: the balance
    cannot be cleanly decomposed, so the safe behavior is to write NOTHING
    and warn about only the unexplained remainder."""
    closed = _poc_entry(status="closed", closed_on="2026-11-30")
    writes, out = _run(tmp_path, [closed], _accounts(6000.0), [], capsys)
    assert writes == []
    assert "Withdrew closed staging" not in out
    assert (f"[Transient] WARNING: unregistered balance $1,000.00 in "
            f"Transient ({TRANSIENT_ID}) — not explained by the registry") in out


# ── Apply: manual-account corrections ─────────────────────────────────────────

def test_manual_correction_writes_account_itself(tmp_path, capsys):
    entry = {
        "id": "corr-1",
        "opened": "2026-11-28",
        "type": "manual-correction",
        "title": "Zerodha split fix",
        "description": "Interarch 1-for-5 split correction",
        "amount_usd": 308768.85,
        "correction": {"monarch_account_id": "zerodha-1",
                       "monarch_account_name": "Zerodha",
                       "amount_usd": 308768.85},
        "status": "open",
    }
    accounts = [{"id": "zerodha-1", "displayName": "Zerodha",
                 "displayBalance": 287157.20, "institution": None}]
    writes, out = _run(tmp_path, [entry], accounts, [], capsys)
    assert writes == [("zerodha-1", 308768.85)]
    assert "[Transient] Open: corr-1 | Zerodha split fix | $308,768.85 | 2d open" in out


def test_manual_correction_no_write_when_already_correct(tmp_path, capsys):
    entry = {
        "id": "corr-1",
        "opened": "2026-11-28",
        "type": "manual-correction",
        "title": "Zerodha split fix",
        "description": "Interarch 1-for-5 split correction",
        "amount_usd": 100.0,
        "correction": {"monarch_account_id": "zerodha-1",
                       "monarch_account_name": "Zerodha",
                       "amount_usd": 100.0},
        "status": "open",
    }
    accounts = [{"id": "zerodha-1", "displayName": "Zerodha",
                 "displayBalance": 100.0, "institution": None}]
    writes, _out = _run(tmp_path, [entry], accounts, [], capsys)
    assert writes == []


def test_step_failure_never_raises(tmp_path, capsys):
    with patch.object(sync, "get_monarch_accounts_ext",
                      side_effect=RuntimeError("boom")):
        sync.process_transient_adjustments(
            "cookie", today=TODAY,
            registry_path=_write_registry(tmp_path, [_poc_entry()]))
    out = capsys.readouterr().out
    assert "transient step failed" in out
    assert "[Transient] Summary: step failed" in out


# ── Email section ─────────────────────────────────────────────────────────────

TRANSIENT_LOG = """\
PF Summary: Indian PF $234,629.00 29.81% | US PF $552,332.00 55.55% | Cash $112,907.25 14.64% | Total $786,962.00
[Transient] Open: poc-2026-11-30-robinhood-chase | Robinhood → Chase | $5,000.00 | 0d open
[Transient] 1 open, $5,000.00 staged (no change)
"""

CLEARED_LOG = """\
PF Summary: Indian PF $234,629.00 29.81% | US PF $552,332.00 55.55% | Cash $112,907.25 14.64% | Total $786,962.00
[Transient] Cleared: poc-2026-11-30-robinhood-chase | Robinhood → Chase | $5,000.00 | landed 2026-12-02
[Transient] 0 open, $0.00 staged (updated from $5,000.00)
"""

EMPTY_LOG = """\
PF Summary: Indian PF $234,629.00 29.81% | US PF $552,332.00 55.55% | Cash $112,907.25 14.64% | Total $786,962.00
[Transient] 0 open, $0.00 staged (no change)
"""

UNAVAILABLE_LOG = """\
PF Summary: Indian PF $234,629.00 29.81% | US PF $552,332.00 55.55% | Cash $112,907.25 14.64% | Total $786,962.00
[Transient] Summary: registry unavailable
"""

NO_TRANSIENT_LOG = """\
PF Summary: Indian PF $234,629.00 29.81% | US PF $552,332.00 55.55% | Cash $112,907.25 14.64% | Total $786,962.00
Done.
"""

UNREGISTERED_LOG = """\
PF Summary: Indian PF $234,629.00 29.81% | US PF $552,332.00 55.55% | Cash $112,907.25 14.64% | Total $786,962.00
[Transient] WARNING: unregistered balance $1,000.00 in Transient (212517796292496161) — not explained by the registry
[Transient] 0 open, $0.00 staged (no change)
"""


def test_parse_transient_open():
    data = fe.parse(TRANSIENT_LOG)
    assert data["transient_seen"] is True
    assert data["transient_error"] is None
    assert data["transient_open"] == [
        ("poc-2026-11-30-robinhood-chase", "Robinhood → Chase", "$5,000.00", 0)]


def test_parse_transient_cleared():
    data = fe.parse(CLEARED_LOG)
    assert data["transient_cleared"] == [
        ("poc-2026-11-30-robinhood-chase", "Robinhood → Chase", "$5,000.00", "2026-12-02")]
    assert data["transient_open"] == []


def test_email_section_lists_open_item_by_title():
    html = fe.build_html(fe.parse(TRANSIENT_LOG))
    assert "Transient adjustments" in html
    assert "Robinhood → Chase" in html
    assert "$5,000.00" in html
    assert "0d open" in html
    # The full description is a registry record, not email display text.
    assert "Hypothetical POC" not in html


def test_email_section_shows_cleared_item():
    html = fe.build_html(fe.parse(CLEARED_LOG))
    assert "Transient adjustments" in html
    assert "cleared" in html
    assert "landed 2026-12-02" in html


def test_email_section_none_when_no_open_items():
    html = fe.build_html(fe.parse(EMPTY_LOG))
    assert "Transient adjustments" in html
    assert "None" in html


def test_email_section_unavailable_note():
    data = fe.parse(UNAVAILABLE_LOG)
    assert data["transient_error"] == "registry unavailable"
    html = fe.build_html(data)
    assert "Transient adjustments" in html
    assert "registry unavailable" in html


def test_email_section_absent_without_transient_step():
    html = fe.build_html(fe.parse(NO_TRANSIENT_LOG))
    assert "Transient adjustments" not in html


def test_parse_transient_unregistered():
    data = fe.parse(UNREGISTERED_LOG)
    assert data["transient_seen"] is True
    assert data["transient_unregistered"] == [("$1,000.00", TRANSIENT_ID)]


def test_email_section_shows_unregistered_warning():
    html = fe.build_html(fe.parse(UNREGISTERED_LOG))
    assert "Transient adjustments" in html
    assert ("Unregistered balance in Transient: $1,000.00 — "
            "tell Krishna if this is a transfer to track") in html
