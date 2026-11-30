"""Tests for the emergency-fund target in sync.py and format_email.py.

Covers: the target parsed from the PF Summary plug formula (and following
the sheet constant when Harshit edits it), the fallback to the table total
row, the missing-structure warning + omitted email line, the plug formula
surviving a sync write cycle untouched, and the email line rendering.
"""

import json
import os
from unittest.mock import patch

os.environ.setdefault("GSHEET_SHEET_ID", "test-sheet-id")
os.environ.setdefault("GSHEET_SERVICE_ACCOUNT_JSON", json.dumps({"type": "service_account"}))
os.environ.setdefault("MONARCH_COOKIE", "test-token")
os.environ.setdefault(
    "ACCOUNTS_JSON",
    '[{"mask": "1234", "sheet_category": "Bank", "sheet_institution": "Chase"}]',
)

import format_email as fe
import sync


# ── Fixtures mirroring the live PF Summary tab ────────────────────────────────
# Rows 2-9 are the real reserve accounts; row 10 (Bond ETF / iShares) is the
# plug "=60000-sum(C2:C9)"; row 11 is the table total. A "Total:" label row
# further down anchors the SGOV write in update_google_sheet.

def _values_grid():
    return [
        ["Category", "Institution", "Amount"],
        ["Bank", "Chase", "$11,400.59"],
        ["Bank", "Chase", "$1,481.00"],
        ["Bank", "ICICI", "$2,310.01"],
        ["Bank", "PayPal", "$0.00"],
        ["PPF", "ICICI", "$2,299.76"],
        ["CDs", "Synchrony", "$11,489.18"],
        ["CDs", "Marcus", "$11,893.88"],
        ["CDs", "Marcus", "$11,875.04"],
        ["Bond ETF", "iShares", "$7,250.54"],
        ["", "", "$60,000.00"],
        [],
        ["Total:", "", ""],
    ]


def _formulas_grid(plug_formula="=60000-sum(C2:C9)", total_formula="=SUM(Emergency_Funds[Amount])"):
    return [
        ["Category", "Institution", "Amount"],
        ["Bank", "Chase", 11400.59],
        ["Bank", "Chase", 1481],
        ["Bank", "ICICI", 2310.01],
        ["Bank", "PayPal", 0],
        ["PPF", "ICICI", 2299.76],
        ["CDs", "Synchrony", 11489.18],
        ["CDs", "Marcus", 11893.88],
        ["CDs", "Marcus", 11875.04],
        ["Bond ETF", "iShares", plug_formula],
        ["", "", total_formula],
        [],
        ["Total:", "", ""],
    ]


class _FakeRequest:
    def __init__(self, resp):
        self._resp = resp

    def execute(self):
        return self._resp


class _FakeValues:
    def __init__(self, values_grid, formulas_grid=None):
        self._values_grid = values_grid
        self._formulas_grid = formulas_grid if formulas_grid is not None else values_grid
        self.batch_updates = []

    def get(self, spreadsheetId, range, valueRenderOption=None):
        grid = self._formulas_grid if valueRenderOption == "FORMULA" else self._values_grid
        return _FakeRequest({"values": grid})

    def batchUpdate(self, spreadsheetId, body):
        self.batch_updates.append(body)
        return _FakeRequest({})


class _FakeSpreadsheets:
    def __init__(self, values):
        self._values = values

    def values(self):
        return self._values


class _FakeService:
    def __init__(self, values_grid, formulas_grid=None):
        self.values = _FakeValues(values_grid, formulas_grid)
        self._spreadsheets = _FakeSpreadsheets(self.values)

    def spreadsheets(self):
        return self._spreadsheets


# ── extract_ef_target ─────────────────────────────────────────────────────────

class TestExtractEfTarget:
    def test_parsed_from_plug_formula(self):
        target = sync.extract_ef_target(_formulas_grid(), _values_grid())
        assert target == 60000.0

    def test_follows_the_sheet_constant(self):
        """Harshit edits the constant (60000 -> 70000); the target follows."""
        formulas = _formulas_grid(plug_formula="=70000-sum(C2:C9)")
        assert sync.extract_ef_target(formulas, _values_grid()) == 70000.0

    def test_fallback_to_table_total(self):
        """Plug formula shape changed — the total row still gives the target."""
        formulas = _formulas_grid(plug_formula="=C9*1.05")
        assert sync.extract_ef_target(formulas, _values_grid()) == 60000.0

    def test_missing_table_returns_none(self):
        assert sync.extract_ef_target([], []) is None
        assert sync.extract_ef_target([["A", "B", "C"]], [["A", "B", "C"]]) is None

    def test_no_total_row_returns_none(self):
        formulas = _formulas_grid(plug_formula="=C9*1.05", total_formula="")
        values = _values_grid()
        values[10] = ["", "", ""]
        assert sync.extract_ef_target(formulas, values) is None


# ── print_ef_target ───────────────────────────────────────────────────────────

class TestPrintEfTarget:
    def test_emits_target_log_line(self, capsys):
        service = _FakeService(_values_grid(), _formulas_grid())
        target = sync.print_ef_target(service=service)
        assert target == 60000.0
        assert "[EmergencyFund] Target: $60,000.00" in capsys.readouterr().out

    def test_missing_structure_warns_and_returns_none(self, capsys):
        service = _FakeService([["Nothing", "Here", "1"]])
        assert sync.print_ef_target(service=service) is None
        out = capsys.readouterr().out
        assert "[EmergencyFund] WARNING: target not found in PF Summary — email line omitted" in out

    def test_read_failure_warns_and_returns_none(self, capsys):
        class _Boom:
            def spreadsheets(self):
                raise RuntimeError("boom")

        assert sync.print_ef_target(service=_Boom()) is None
        assert "target not found in PF Summary" in capsys.readouterr().out


# ── Plug preservation across a write cycle ────────────────────────────────────

_EF_ACCOUNTS = [
    {"mask": "8843", "sheet_category": "Bank", "sheet_institution": "Chase"},
    {"mask": "6986", "sheet_category": "Bank", "sheet_institution": "Chase"},
    {"mask": "5182", "sheet_category": "Bank", "sheet_institution": "ICICI"},
    {"mask": "0000", "sheet_category": "Bank", "sheet_institution": "PayPal"},
    {"mask": "1100", "sheet_category": "PPF", "sheet_institution": "ICICI"},
    {"mask": "0001", "sheet_category": "CDs", "sheet_institution": "Synchrony"},
    {"mask": "0002", "sheet_category": "CDs", "sheet_institution": "Marcus"},
    {"mask": "0003", "sheet_category": "CDs", "sheet_institution": "Marcus"},
]


class TestPlugPreservedAcrossWriteCycle:
    def test_update_google_sheet_never_writes_the_plug_row(self):
        service = _FakeService(_values_grid(), _formulas_grid())
        balances = {i: 1000.0 + i for i in range(len(_EF_ACCOUNTS))}
        with patch.object(sync, "SHEET_ACCOUNTS", _EF_ACCOUNTS), \
             patch.object(sync, "_sheets_service", return_value=service):
            sync.update_google_sheet(balances, sgov_total=42.0)

        assert len(service.values.batch_updates) == 1
        ranges = [d["range"] for d in service.values.batch_updates[0]["data"]]
        # Real accounts land on their own amount cells (rows 2-9)...
        for row in range(2, 10):
            assert f"'PF Summary'!C{row}" in ranges
        # ...and nothing touches the plug row (10) or the total row (11).
        assert not any(r.endswith("!C10") or r.endswith("!C11") for r in ranges)


# ── format_email ──────────────────────────────────────────────────────────────

EF_LOG = """\
[EF] Bank|Chase: $11400.59
[EF] Bank|Chase: $1481.00
[EF] Bank|ICICI: $2310.01
[EF] PPF|ICICI: $2299.76
[EF] CDs|Synchrony: $11489.18
[EF] CDs|Marcus: $11893.88
[EF] CDs|Marcus: $11875.04
[EmergencyFund] Target: $60,000.00
"""


class TestEmailTarget:
    def test_parse_target(self):
        data = fe.parse(EF_LOG)
        assert data["ef_target"] == 60000.0

    def test_email_line_renders_after_liquid_reserves(self):
        html = fe.build_html(fe.parse(EF_LOG))
        assert "Emergency fund target: $60,000" in html
        assert html.index("Liquid Reserves") < html.index("Emergency fund target: $60,000")

    def test_email_line_absent_without_target(self):
        log = "[EF] Bank|Chase: $11400.59\n"
        html = fe.build_html(fe.parse(log))
        assert "Emergency fund target" not in html

    def test_warning_line_is_not_a_target(self):
        log = "[EmergencyFund] WARNING: target not found in PF Summary — email line omitted\n"
        data = fe.parse(log)
        assert data["ef_target"] is None
        assert data["warnings"] == []
        assert "Emergency fund target" not in fe.build_html(data)
