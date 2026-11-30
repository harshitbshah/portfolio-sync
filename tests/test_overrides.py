"""Tests for sync-applied overrides in sync.py and format_email.py.

Covers: the stock-split application path (quantity + row gain denominator +
totals denominator), the resolved-natively path (feed already correct — no
writes), the unexpected-quantity warning (no writes), malformed/missing
registry (sync continues), and the email Overrides section rendering.
"""

import json
import os

os.environ.setdefault("GSHEET_SHEET_ID", "test-sheet-id")
os.environ.setdefault("GSHEET_SERVICE_ACCOUNT_JSON", json.dumps({"type": "service_account"}))
os.environ.setdefault("MONARCH_COOKIE", "test-token")
os.environ.setdefault(
    "ACCOUNTS_JSON",
    '[{"mask": "1234", "sheet_category": "Bank", "sheet_institution": "Chase"}]',
)

import format_email as fe
import sync


def _seed_entry(**overrides):
    entry = {
        "id": "interarch-split-2026-11-30",
        "status": "open",
        "type": "stock-split",
        "title": "Interarch 1:5 split",
        "description": "Interarch Building Products 1-for-5 split",
        "ticker": "INTERARCH",
        "quantity_multiplier": 5,
        "expected_pre_quantity": 1622,
        "expected_post_quantity": 8110,
    }
    entry.update(overrides)
    return entry


def _grid(interarch_qty="1622"):
    """Indian Portfolio tab B:E — INTERARCH on row 5, totals on row 6."""
    return [
        ["Ticker", "Quantity", "Holdings", "Gain %"],
        ["SYRMA", "1000", "=C2*10", '=IFERROR(D2/100000.0-1,"")'],
        ["SBCL", "2000", "=C3*20", '=IFERROR(D3/200000.0-1,"")'],
        ["GRAVITA", "3000", "=C4*30", '=IFERROR(D4/300000.0-1,"")'],
        ["INTERARCH", interarch_qty, "=C5*307.5", '=IFERROR(D5/499167.66-1,"")'],
        ["", "", "=SUM(D2:D5)", '=IFERROR(D6/22753444.55-1,"")'],
    ]


class _FakeRequest:
    def __init__(self, resp):
        self._resp = resp

    def execute(self):
        return self._resp


class _FakeValues:
    def __init__(self, grid):
        self._grid = grid
        self.batch_updates = []

    def get(self, spreadsheetId, range, valueRenderOption=None):
        return _FakeRequest({"values": self._grid})

    def batchUpdate(self, spreadsheetId, body):
        self.batch_updates.append(body)
        return _FakeRequest({})


class _FakeSpreadsheets:
    def __init__(self, values):
        self._values = values

    def values(self):
        return self._values


class _FakeService:
    def __init__(self, grid):
        self.values_api = _FakeValues(grid)

    def spreadsheets(self):
        return _FakeSpreadsheets(self.values_api)


def _write_registry(tmp_path, entries):
    path = tmp_path / "overrides.json"
    path.write_text(json.dumps({"version": 1, "overrides": entries}))
    return str(path)


def _run(tmp_path, entries, grid, capsys):
    service = _FakeService(grid)
    sync.process_overrides(
        registry_path=_write_registry(tmp_path, entries), service=service)
    return service, capsys.readouterr().out


# ── Stock-split application ───────────────────────────────────────────────────

def test_split_applied_writes_qty_and_both_denominators(tmp_path, capsys):
    service, out = _run(tmp_path, [_seed_entry()], _grid("1622"), capsys)
    assert len(service.values_api.batch_updates) == 1
    data = service.values_api.batch_updates[0]["data"]
    by_range = {d["range"]: d["values"][0][0] for d in data}
    assert by_range["'Indian Portfolio'!C5"] == 8110
    # Row denominator x5: 499167.66 * 5 = 2495838.3
    assert by_range["'Indian Portfolio'!E5"] == '=IFERROR(D5/2495838.3-1,"")'
    # Totals denominator += (5-1) x 499167.66: 22753444.55 -> 24750115.19
    assert by_range["'Indian Portfolio'!E6"] == '=IFERROR(D6/24750115.19-1,"")'
    assert ("[Override] Applied: interarch-split-2026-11-30 | "
            "Interarch 1:5 split | qty 1622 -> 8110") in out


def test_split_resolved_natively_writes_nothing(tmp_path, capsys):
    """Kite already shows the post-split quantity (Zerodha credited the
    shares): applying again would double-count, so nothing is written."""
    service, out = _run(tmp_path, [_seed_entry()], _grid("8110"), capsys)
    assert service.values_api.batch_updates == []
    assert ("[Override] Resolved natively: interarch-split-2026-11-30 | "
            "Interarch 1:5 split") in out


def test_unexpected_quantity_warns_and_writes_nothing(tmp_path, capsys):
    service, out = _run(tmp_path, [_seed_entry()], _grid("2000"), capsys)
    assert service.values_api.batch_updates == []
    assert ("[Override] WARNING: interarch-split-2026-11-30 quantity 2000 "
            "matches neither pre (1622) nor post (8110) — not applied") in out


def test_closed_override_is_not_applied(tmp_path, capsys):
    service, out = _run(
        tmp_path, [_seed_entry(status="closed")], _grid("1622"), capsys)
    assert service.values_api.batch_updates == []
    assert "[Override] 0 open" in out


# ── Registry failures never break the sync ────────────────────────────────────

def test_missing_registry_prints_unavailable_summary(tmp_path, capsys):
    sync.process_overrides(
        registry_path=str(tmp_path / "nope.json"), service=_FakeService(_grid()))
    assert "[Override] Summary: registry unavailable" in capsys.readouterr().out


def test_malformed_registry_prints_unavailable_summary(tmp_path, capsys):
    path = tmp_path / "bad.json"
    path.write_text("{not json")
    sync.process_overrides(registry_path=str(path), service=_FakeService(_grid()))
    assert "[Override] Summary: registry unavailable" in capsys.readouterr().out


def test_registry_without_overrides_list_is_unavailable(tmp_path, capsys):
    path = tmp_path / "reg.json"
    path.write_text(json.dumps({"version": 1}))
    sync.process_overrides(registry_path=str(path), service=_FakeService(_grid()))
    assert "[Override] Summary: registry unavailable" in capsys.readouterr().out


# ── Email section ─────────────────────────────────────────────────────────────

PF_LINE = ("PF Summary: Indian PF $234,629.00 29.81% | US PF $552,332.00 "
           "55.55% | Cash $112,907.25 14.64% | Total $786,962.00\n")

APPLIED_LOG = PF_LINE + (
    "[Override] Applied: interarch-split-2026-11-30 | Interarch 1:5 split | qty 1622 -> 8110\n")

RESOLVED_LOG = PF_LINE + (
    "[Override] Resolved natively: interarch-split-2026-11-30 | Interarch 1:5 split\n")

NONE_LOG = PF_LINE + "[Override] 0 open\n"

NO_OVERRIDE_LOG = PF_LINE + "Done.\n"


def test_parse_override_applied():
    data = fe.parse(APPLIED_LOG)
    assert data["overrides_seen"] is True
    assert data["override_applied"] == [
        ("interarch-split-2026-11-30", "Interarch 1:5 split", "1622", "8110")]


def test_email_section_shows_applied_item():
    html = fe.build_html(fe.parse(APPLIED_LOG))
    assert "Overrides" in html
    assert "Interarch 1:5 split" in html
    assert "qty 1622 → 8110" in html


def test_email_section_shows_resolved_item():
    html = fe.build_html(fe.parse(RESOLVED_LOG))
    assert "Overrides" in html
    assert "Interarch 1:5 split" in html
    assert "resolved" in html


def test_email_section_none_when_no_open_overrides():
    html = fe.build_html(fe.parse(NONE_LOG))
    assert "Overrides" in html
    assert "None" in html


def test_email_section_absent_without_override_step():
    html = fe.build_html(fe.parse(NO_OVERRIDE_LOG))
    assert "Overrides" not in html
