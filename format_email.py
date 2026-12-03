#!/usr/bin/env python3
"""Parse sync_output.txt and write an HTML email + subject to GITHUB_OUTPUT."""

import html as _html
import os
import re
import sys
from datetime import datetime, timezone

from monarch_auth import AUTH_MARKER, cookie_status


def parse(text: str) -> dict:
    data = {
        "run_url":       None,
        "net_worth":     None,   # "$1,144,966.35"
        "indian_pf":     None,   # "$234,629.00"
        "indian_pct":    None,   # "29.81%"
        "us_pf":         None,   # "$552,332.00"
        "us_pct":        None,   # "70.19%"
        "total":         None,   # "$786,962.00"
        "cash":          None,   # "$112,907.25"
        "cash_pct":      None,   # "14.64%"
        "indian_diffs":  [],     # [("FEDFINA", "+500")]
        "indian_closed": [],     # ["WINDLAS"]
        "indian_new":    [],     # [("GPIL", "5804")]
        "us_closed":     [],     # ["ZS"]
        "us_diffs":      [],     # [("HROW", "+5.0")]
        "us_new":        [],     # [("RKLB", "460.87")]
        "zerodha_margin": None,  # 12345.67
        "sgov":          [],     # [("Robinhood individual (...8902)", 56.76)]
        "uninvested_cash": [],   # [("Robinhood IRA (...8051)", 2624.84)]
        "ef":            [],     # [("Bank", "Chase", 11995.54)]
        "ef_target":     None,   # 60000.0
        "home_value":    None,   # 732000.0
        "home_mortgage": None,   # 393584.94
        "home_equity":   None,   # 338415.06
        "transient_open":    [],     # [(id, title, "$5,000.00", 0)]
        "transient_margin_cover": {},  # {id: (amount_inr, fx_rate)} — open entries covering the Zerodha margin
        "transient_cleared": [],     # [(id, title, "$5,000.00", "2026-12-02")]
        "transient_unregistered": [],  # [("$1,000.00", "212517796292496161")]
        "override_applied":  [],     # [(id, title, "1622", "8110")]
        "override_resolved": [],     # [(id, title)]
        "override_warnings": [],     # ["<id> quantity 2000 matches neither pre (1622) nor post (8110) — not applied"]
        "override_error":    None,   # "registry unavailable" | "step failed"
        "overrides_seen":    False,  # an [Override] marker line was in the log
        "transient_error":   None,   # "registry unavailable" | "step failed"
        "transient_seen":    False,  # a [Transient] summary line was in the log
        "warnings":      [],
        "cookie_status": None,   # "MONARCH_COOKIE_STATUS: ok — 3 days old (...)"
    }

    for line in text.splitlines():
        line_s = line.strip()

        if line_s.startswith("Run: http"):
            data["run_url"] = line_s[5:].strip()

        # [Monarch] Net Worth: $1,144,966.35
        m = re.match(r"\[Monarch\] Net Worth: \$([0-9,]+\.\d+)", line_s)
        if m:
            data["net_worth"] = f"${m.group(1)}"

        # PF Summary: Indian PF $234,629.00 29.81% | US PF $552,332.00 70.19% | Total $786,962.00
        if line_s.startswith("PF Summary:"):
            for part in line_s[len("PF Summary:"):].strip().split("|"):
                part = part.strip()
                m = re.match(r"Indian PF \$([0-9,]+\.\d+) ([0-9.]+%)", part)
                if m:
                    data["indian_pf"]  = f"${m.group(1)}"
                    data["indian_pct"] = m.group(2)
                m = re.match(r"US PF \$([0-9,]+\.\d+) ([0-9.]+%)", part)
                if m:
                    data["us_pf"]  = f"${m.group(1)}"
                    data["us_pct"] = m.group(2)
                m = re.match(r"Cash (-?)\$([0-9,]+\.\d+) (-?[0-9.]+%)", part)
                if m:
                    data["cash"]     = f"{m.group(1)}${m.group(2)}"
                    data["cash_pct"] = m.group(3)
                m = re.match(r"Total \$([0-9,]+\.\d+)", part)
                if m:
                    data["total"] = f"${m.group(1)}"

        # [Indian] Diff: FEDFINA +500
        m = re.match(r"\[Indian\] Diff: (\S+) ([+-]\d+)", line_s)
        if m:
            sign = "+" if m.group(2).startswith("+") else "−"
            data["indian_diffs"].append((m.group(1), f"{sign}{m.group(2).lstrip('+-')}"))

        # [Indian] Closed: WINDLAS
        m = re.match(r"\[Indian\] Closed: (\S+)", line_s)
        if m:
            data["indian_closed"].append(m.group(1))

        # [Indian] Added: GPIL +5804
        m = re.match(r"\[Indian\] Added: (\S+) \+(\S+)", line_s)
        if m:
            data["indian_new"].append((m.group(1), m.group(2)))

        # [US] Closed: ZS
        m = re.match(r"\[US\] Closed: (\S+)", line_s)
        if m:
            data["us_closed"].append(m.group(1))

        # [US] Added: RKLB +460.870000
        m = re.match(r"\[US\] Added: (\S+) \+(\S+)", line_s)
        if m:
            data["us_new"].append((m.group(1), m.group(2)))

        # [US] Diff: HROW +5.000000
        m = re.match(r"\[US\] Diff: (\S+) ([+-][0-9.]+)", line_s)
        if m:
            sign = "+" if m.group(2).startswith("+") else "−"
            data["us_diffs"].append((m.group(1), f"{sign}{m.group(2).lstrip('+-')}"))

        # [Indian] Margin: 12345.67
        m = re.match(r"\[Indian\] Margin: (-?[0-9.]+)", line_s)
        if m:
            data["zerodha_margin"] = float(m.group(1))

        # [SGOV] Robinhood individual (...8902): $5710.85
        m = re.match(r"\[SGOV\] (.+): \$([0-9.]+)", line_s)
        if m:
            data["sgov"].append((m.group(1), float(m.group(2))))

        # [Cash] Robinhood IRA (...8051): $2624.84
        m = re.match(r"\[Cash\] (.+): \$([0-9.]+)", line_s)
        if m:
            data["uninvested_cash"].append((m.group(1), float(m.group(2))))

        # [EF] Bank|Chase: $11995.54
        m = re.match(r"\[EF\] ([^|]+)\|([^:]+): \$([0-9.]+)", line_s)
        if m:
            data["ef"].append((m.group(1), m.group(2), float(m.group(3))))

        # [EmergencyFund] Target: $60,000.00
        m = re.match(r"\[EmergencyFund\] Target: \$([0-9,]+\.\d+)", line_s)
        if m:
            data["ef_target"] = float(m.group(1).replace(",", ""))

        # [Home] Value: $732,000.00
        m = re.match(r"\[Home\] Value: \$([0-9,]+\.\d+)", line_s)
        if m:
            data["home_value"] = float(m.group(1).replace(",", ""))

        # [Home] Mortgage: $393,584.94
        m = re.match(r"\[Home\] Mortgage: \$([0-9,]+\.\d+)", line_s)
        if m:
            data["home_mortgage"] = float(m.group(1).replace(",", ""))

        # [Home] Equity: $338,415.06
        m = re.match(r"\[Home\] Equity: \$([0-9,]+\.\d+)", line_s)
        if m:
            data["home_equity"] = float(m.group(1).replace(",", ""))

        # [Transient] Open: <id> | <title> | $5,000.00 | 3d open
        m = re.match(r"\[Transient\] Open: (\S+) \| (.+) \| \$([0-9,]+\.\d\d) \| (\d+)d open", line_s)
        if m:
            data["transient_open"].append(
                (m.group(1), m.group(2), f"${m.group(3)}", int(m.group(4))))

        # [Transient] Open: <id> | ... | margin-cover: INR 1,250,000.00 @ 0.010781
        m = re.match(r"\[Transient\] Open: (\S+) \| .* \| margin-cover: INR ([0-9,]+\.\d\d) @ ([0-9.]+)", line_s)
        if m:
            data["transient_margin_cover"][m.group(1)] = (
                float(m.group(2).replace(",", "")), float(m.group(3)))

        # [Transient] Cleared: <id> | <title> | $5,000.00 | landed 2026-12-02
        m = re.match(r"\[Transient\] Cleared: (\S+) \| (.+) \| \$([0-9,]+\.\d\d) \| landed (\d{4}-\d{2}-\d{2})", line_s)
        if m:
            data["transient_cleared"].append(
                (m.group(1), m.group(2), f"${m.group(3)}", m.group(4)))

        # [Transient] WARNING: unregistered balance $1,000.00 in Transient (212517796292496161) — not explained by the registry
        m = re.match(r"\[Transient\] WARNING: unregistered balance \$([0-9,]+\.\d\d) in Transient \((\S+)\)", line_s)
        if m:
            data["transient_unregistered"].append((f"${m.group(1)}", m.group(2)))
            data["transient_seen"] = True

        # [Transient] Summary: registry unavailable | step failed
        m = re.match(r"\[Transient\] Summary: (registry unavailable|step failed)", line_s)
        if m:
            data["transient_seen"] = True
            data["transient_error"] = m.group(1)

        # [Transient] 1 open, $5,000.00 staged (no change)
        if re.match(r"\[Transient\] \d+ open, \$[0-9,]+\.\d\d staged \(", line_s):
            data["transient_seen"] = True

        # [Override] Applied: <id> | <title> | qty 1622 -> 8110
        m = re.match(r"\[Override\] Applied: (\S+) \| (.+) \| qty (\d+) -> (\d+)", line_s)
        if m:
            data["override_applied"].append(
                (m.group(1), m.group(2), m.group(3), m.group(4)))
            data["overrides_seen"] = True

        # [Override] Resolved natively: <id> | <title>
        m = re.match(r"\[Override\] Resolved natively: (\S+) \| (.+)", line_s)
        if m:
            data["override_resolved"].append((m.group(1), m.group(2)))
            data["overrides_seen"] = True

        # [Override] WARNING: <per-entry warning> — registry-load and
        # step-failure warnings are summarised via the Summary line instead.
        m = re.match(r"\[Override\] WARNING: (.+)", line_s)
        if m and not line_s.startswith(("[Override] WARNING: registry",
                                         "[Override] WARNING: override step failed")):
            data["override_warnings"].append(m.group(1))
            data["overrides_seen"] = True

        # [Override] Summary: registry unavailable | step failed
        m = re.match(r"\[Override\] Summary: (registry unavailable|step failed)", line_s)
        if m:
            data["overrides_seen"] = True
            data["override_error"] = m.group(1)

        # [Override] 0 open
        if re.match(r"\[Override\] 0 open", line_s):
            data["overrides_seen"] = True

        if re.match(r"(WARNING|ERROR):", line_s):
            data["warnings"].append(line_s)

    return data


def _pill(label, color, bg):
    return (f'<span style="background:{bg};color:{color};font-size:11px;'
            f'padding:2px 7px;border-radius:4px;font-weight:600;">{label}</span>')


def _change_row(ticker, value_html):
    return (f'\n      <tr>'
            f'<td style="padding:4px 0;font-family:monospace;font-size:13px;width:55%;">{ticker}</td>'
            f'<td style="padding:4px 0;font-size:13px;text-align:right;">{value_html}</td>'
            f'</tr>')


def _sgov_row(name, value_html):
    return (f'\n      <tr>'
            f'<td style="padding:3px 0;font-size:12px;color:#555;width:65%;">{name}</td>'
            f'<td style="padding:3px 0;font-size:12px;text-align:right;font-family:monospace;">{value_html}</td>'
            f'</tr>')


def _group_header(title):
    return (f'\n    <div style="padding:16px 24px 4px;border-top:2px solid #f0f0f0;">'
            f'\n      <span style="font-size:12px;font-weight:700;text-transform:uppercase;'
            f'letter-spacing:1.2px;color:#555;">{title}</span>'
            f'\n    </div>')


def _changes_section(title, rows_html):
    return (f'\n    <div style="padding:0 24px 20px;">'
            f'\n      <div style="color:#aaa;font-size:11px;text-transform:uppercase;letter-spacing:1px;'
            f'margin-bottom:12px;border-top:1px solid #f0f0f0;padding-top:16px;">{title}</div>'
            f'\n      <table style="width:100%;border-collapse:collapse;">{rows_html}\n      </table>'
            f'\n    </div>')


def build_html(data: dict) -> str:
    import datetime
    date_str = datetime.date.today().strftime("%a, %b %-d")

    emoji = "⚠️" if data["warnings"] else "✅"

    # Warning banner
    warning_html = ""
    if data["warnings"]:
        msgs = "<br>".join(f"⚠ {_html.escape(w)}" for w in data["warnings"])
        warning_html = (f'\n    <div style="padding:14px 24px;background:#fffbeb;border-bottom:1px solid #fde68a;">'
                        f'\n      <span style="font-size:13px;color:#92400e;">{msgs}</span>'
                        f'\n    </div>')

    # Summary table
    indian_pf  = data["indian_pf"]  or "—"
    indian_pct = data["indian_pct"] or ""
    us_pf      = data["us_pf"]      or "—"
    us_pct     = data["us_pct"]     or ""
    cash       = data["cash"]       or "—"
    cash_pct   = data["cash_pct"]   or ""
    total      = data["total"]      or "—"

    cash_row = ""
    if data["cash"]:
        cash_style = "color:#dc2626;" if cash.startswith("-") else ""
        cash_row = f"""
        <tr>
          <td style="padding:5px 0;color:#555;">Cash</td>
          <td style="padding:5px 0;text-align:right;font-weight:500;{cash_style}">{cash}</td>
          <td style="padding:5px 0;text-align:right;color:#aaa;font-size:13px;padding-left:16px;">{cash_pct}</td>
        </tr>"""

    summary_html = f"""
    <div style="padding:16px 24px 12px;">
      <table style="width:100%;border-collapse:collapse;">
        <tr>
          <td style="padding:5px 0;color:#555;">Indian PF</td>
          <td style="padding:5px 0;text-align:right;font-weight:500;">{indian_pf}</td>
          <td style="padding:5px 0;text-align:right;color:#aaa;font-size:13px;padding-left:16px;">{indian_pct}</td>
        </tr>
        <tr>
          <td style="padding:5px 0;color:#555;">US PF</td>
          <td style="padding:5px 0;text-align:right;font-weight:500;">{us_pf}</td>
          <td style="padding:5px 0;text-align:right;color:#aaa;font-size:13px;padding-left:16px;">{us_pct}</td>
        </tr>{cash_row}
        <tr style="border-top:1px solid #eee;">
          <td style="padding:8px 0 2px;font-weight:600;">Total</td>
          <td style="padding:8px 0 2px;text-align:right;font-weight:600;font-size:16px;">{total}</td>
          <td></td>
        </tr>
      </table>
    </div>"""

    # Indian PF changes
    indian_rows = ""
    for ticker, diff in data["indian_diffs"]:
        color = "#16a34a" if diff.startswith("+") else "#dc2626"
        indian_rows += _change_row(ticker, f'<span style="color:{color};font-weight:600;">{diff}</span>')
    for ticker in data["indian_closed"]:
        indian_rows += _change_row(ticker, _pill("exited", "#dc2626", "#fee2e2"))
    for ticker, qty in data["indian_new"]:
        val = _pill("new", "#16a34a", "#dcfce7") + f' <span style="color:#555;font-size:12px;">{qty} shares</span>'
        indian_rows += _change_row(ticker, val)
    indian_section = _changes_section("Indian PF changes", indian_rows) if indian_rows else ""

    # US PF changes
    us_rows = ""
    for ticker, diff in data["us_diffs"]:
        color = "#16a34a" if diff.startswith("+") else "#dc2626"
        us_rows += _change_row(ticker, f'<span style="color:{color};font-weight:600;">{diff}</span>')
    for ticker in data["us_closed"]:
        us_rows += _change_row(ticker, _pill("exited", "#dc2626", "#fee2e2"))
    for ticker, qty in data["us_new"]:
        val = _pill("new", "#16a34a", "#dcfce7") + f' <span style="color:#555;font-size:12px;">{qty} shares</span>'
        us_rows += _change_row(ticker, val)
    us_section = _changes_section("US PF changes", us_rows) if us_rows else ""

    # SGOV breakdown — grouped by institution
    sgov_section = ""
    if data["sgov"]:
        groups: dict[str, list] = {}
        for name, value in data["sgov"]:
            inst = "Robinhood" if "robinhood" in name.lower() else "Fidelity"
            groups.setdefault(inst, []).append((name, value))

        sgov_rows = ""
        total_sgov_value = 0.0
        for inst in sorted(groups.keys()):
            entries = sorted(groups[inst], key=lambda x: x[0])
            sgov_rows += (f'\n      <tr><td colspan="2" style="padding:6px 0 2px;'
                          f'font-size:11px;color:#888;text-transform:uppercase;'
                          f'letter-spacing:0.8px;font-weight:700;">{inst}</td></tr>')
            for name, value in entries:
                total_sgov_value += value
                sgov_rows += _sgov_row(name, f"${value:,.0f}")
        sgov_rows += (f'\n      <tr style="border-top:1px solid #f0f0f0;">'
                      f'<td style="padding:5px 0 2px;font-size:12px;font-weight:600;">Total</td>'
                      f'<td style="padding:5px 0 2px;font-size:12px;text-align:right;font-family:monospace;font-weight:600;">${total_sgov_value:,.0f}</td>'
                      f'</tr>')
        sgov_section = _changes_section("SGOV (0–3M Treasury)", sgov_rows)

    # Uninvested cash breakdown — split into US and India groups so the two
    # currencies are never visually added together. The US total sums USD
    # rows only and is labeled "US total". The Zerodha margin cash (INR,
    # shown when it clears the display gate: negative or > 1000) renders
    # under the India group with a "not in totals" note — EXCEPT while an
    # open transient adjustment covers it (the staged proceeds include the
    # margin): then the margin line moves into the Transient adjustments
    # section as that item's breakdown, so the figure appears in one place.
    margin = data["zerodha_margin"]
    zerodha_inr = margin if margin is not None and (margin < 0 or margin > 1000) else None
    _cover = data.get("transient_margin_cover") or {}
    _open_ids = {t[0] for t in data.get("transient_open", [])}
    margin_covered = bool(_cover) and bool(_open_ids & set(_cover))
    show_margin = zerodha_inr is not None and not margin_covered
    uninvested_section = ""
    if data["uninvested_cash"] or show_margin:
        cash_rows = ""
        if data["uninvested_cash"]:
            cash_rows += (f'\n      <tr><td colspan="2" style="padding:6px 0 2px;'
                          f'font-size:11px;color:#888;text-transform:uppercase;'
                          f'letter-spacing:0.8px;font-weight:700;">US</td></tr>')
            total_uninvested = 0.0
            for name, value in sorted(data["uninvested_cash"], key=lambda x: -x[1]):
                total_uninvested += value
                cash_rows += _sgov_row(name, f"${value:,.0f}")
            # The total row only earns its place with 2+ account lines —
            # with a single line it just repeats that line.
            if len(data["uninvested_cash"]) > 1:
                cash_rows += (f'\n      <tr style="border-top:1px solid #f0f0f0;">'
                              f'<td style="padding:5px 0 2px;font-size:12px;font-weight:600;">US total</td>'
                              f'<td style="padding:5px 0 2px;font-size:12px;text-align:right;font-family:monospace;font-weight:600;">${total_uninvested:,.0f}</td>'
                              f'</tr>')
        if show_margin:
            cash_rows += (f'\n      <tr><td colspan="2" style="padding:6px 0 2px;'
                          f'font-size:11px;color:#888;text-transform:uppercase;'
                          f'letter-spacing:0.8px;font-weight:700;">India</td></tr>')
            cash_rows += _sgov_row("Zerodha Margin", f"₹{zerodha_inr:,.2f}")
            cash_rows += _sgov_row("Not included in net-worth totals", "")
        uninvested_section = _changes_section("Uninvested Cash", cash_rows)

    # Liquid Reserves breakdown — grouped by category
    ef_section = ""
    if data["ef"]:
        groups: dict[str, list] = {}
        for category, institution, balance in data["ef"]:
            groups.setdefault(category, []).append((institution, balance))

        ef_rows = ""
        total_ef = 0.0
        for category in groups:
            ef_rows += (f'\n      <tr><td colspan="2" style="padding:6px 0 2px;'
                        f'font-size:11px;color:#888;text-transform:uppercase;'
                        f'letter-spacing:0.8px;font-weight:700;">{category}</td></tr>')
            for institution, balance in groups[category]:
                total_ef += balance
                ef_rows += _sgov_row(institution, f"${balance:,.2f}")
        ef_rows += (f'\n      <tr style="border-top:1px solid #f0f0f0;">'
                    f'<td style="padding:5px 0 2px;font-size:12px;font-weight:600;">Total</td>'
                    f'<td style="padding:5px 0 2px;font-size:12px;text-align:right;font-family:monospace;font-weight:600;">${total_ef:,.2f}</td>'
                    f'</tr>')
        ef_section = _changes_section("Liquid Reserves", ef_rows)

    # Emergency fund target — one plain machine-parseable line rendered
    # immediately after the Liquid Reserves section. Present only when the
    # sync found the target in the sheet; omitted entirely otherwise.
    ef_target_html = ""
    if data.get("ef_target") is not None:
        ef_target_html = (f'\n    <div style="padding:0 24px 16px;font-size:13px;color:#555;">'
                          f'Emergency fund target: ${data["ef_target"]:,.0f}</div>')

    # Real Estate
    home_section = ""
    if data["home_value"] is not None:
        home_rows = _sgov_row("Zillow estimate", f'${data["home_value"]:,.0f}')
        if data["home_mortgage"] is not None:
            home_rows += _sgov_row("Mortgage", f'−${data["home_mortgage"]:,.0f}')
        if data["home_equity"] is not None:
            home_rows += (f'\n      <tr style="border-top:1px solid #f0f0f0;">'
                          f'<td style="padding:5px 0 2px;font-size:12px;font-weight:600;">Equity</td>'
                          f'<td style="padding:5px 0 2px;font-size:12px;text-align:right;font-family:monospace;font-weight:600;">${data["home_equity"]:,.0f}</td>'
                          f'</tr>')
        home_section = _changes_section("Real Estate", home_rows)

    # Transient adjustments — open items by title + amount + days open,
    # plus anything that auto-cleared this run. Always rendered when the
    # sync's transient step ran (its summary line is the marker).
    transient_section = ""
    if data.get("transient_seen"):
        t_rows = ""
        for _tid, title, amount, landed in data.get("transient_cleared", []):
            val = (f'{amount} ' + _pill("cleared", "#16a34a", "#dcfce7")
                   + f' <span style="color:#555;font-size:12px;">landed {landed}</span>')
            t_rows += _change_row(_html.escape(title), val)
        for _tid, title, amount, days in data.get("transient_open", []):
            val = (f'{amount} <span style="color:#555;font-size:12px;">'
                   f'· {days}d open</span>')
            t_rows += _change_row(_html.escape(title), val)
            cover = (data.get("transient_margin_cover") or {}).get(_tid)
            if cover and zerodha_inr is not None:
                amount_inr, fx = cover
                avail_inr = min(max(zerodha_inr, 0.0), amount_inr)
                settle_inr = amount_inr - avail_inr
                t_rows += _sgov_row(
                    "↳ Available margin",
                    f"₹{avail_inr:,.2f} (≈ ${avail_inr * fx:,.0f})")
                t_rows += _sgov_row(
                    "↳ Settling",
                    f"₹{settle_inr:,.2f} (≈ ${settle_inr * fx:,.0f})")
        for amount, _acct_id in data.get("transient_unregistered", []):
            t_rows += _sgov_row(
                f"Unregistered balance in Transient: {amount} — "
                f"tell Krishna if this is a transfer to track", "")
        if data.get("transient_error"):
            t_rows += _sgov_row(f'Transient step: {_html.escape(data["transient_error"])} — see run log', "")
        elif not data.get("transient_open") and not data.get("transient_cleared") \
                and not data.get("transient_unregistered"):
            t_rows += _sgov_row("None", "")
        transient_section = _changes_section("Transient adjustments", t_rows)

    # Overrides — sync-applied sheet corrections: applied items by title,
    # natively-resolved items with a "resolved" marker, warnings as logged.
    # Rendered only when the sync's override step ran (its marker lines).
    overrides_section = ""
    if data.get("overrides_seen"):
        o_rows = ""
        for _oid, title, qty_pre, qty_post in data.get("override_applied", []):
            o_rows += _change_row(_html.escape(title), f"qty {qty_pre} → {qty_post}")
        for _oid, title in data.get("override_resolved", []):
            o_rows += _change_row(_html.escape(title),
                                  _pill("resolved", "#16a34a", "#dcfce7"))
        for warning in data.get("override_warnings", []):
            o_rows += _sgov_row(_html.escape(warning), "")
        if data.get("override_error"):
            o_rows += _sgov_row(f'Override step: {_html.escape(data["override_error"])} — see run log', "")
        elif not data.get("override_applied") and not data.get("override_resolved") \
                and not data.get("override_warnings"):
            o_rows += _sgov_row("None", "")
        overrides_section = _changes_section("Overrides", o_rows)

    # Footer — run link + always-on Monarch cookie status line (stable prefix, grep-able)
    footer_html = ""
    footer_parts = []
    if data["run_url"]:
        footer_parts.append(f'\n      <a href="{data["run_url"]}" style="color:#aaa;font-size:12px;text-decoration:none;">view run →</a>')
    if data.get("cookie_status"):
        footer_parts.append(f'\n      <div style="color:#aaa;font-size:11px;margin-top:4px;">{_html.escape(data["cookie_status"])}</div>')
    if footer_parts:
        footer_html = (f'\n    <div style="padding:8px 24px 10px;border-top:1px solid #f0f0f0;">'
                       + "".join(footer_parts)
                       + f'\n    </div>')

    return f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;padding:0;background:#f5f5f5;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;font-size:14px;color:#1a1a1a;">
<div style="max-width:520px;margin:20px auto;padding:0 16px;">
  <div style="background:#fff;border-radius:8px;overflow:hidden;">
    <div style="padding:20px 24px 16px;border-bottom:1px solid #f0f0f0;">
      <span style="font-size:18px;font-weight:600;">{emoji} Portfolio sync</span>
      <span style="color:#888;margin-left:8px;font-size:13px;">{date_str}</span>
      {f'<div style="margin-top:8px;font-size:26px;font-weight:700;letter-spacing:-0.5px;">{data["net_worth"]}<span style="font-size:13px;font-weight:400;color:#888;margin-left:6px;">net worth</span></div>' if data["net_worth"] else ""}
    </div>{warning_html}{summary_html}{_group_header("Portfolio Changes") if us_section or indian_section else ""}{us_section}{indian_section}{_group_header("Cash & Liquidity") if sgov_section or uninvested_section or ef_section or ef_target_html else ""}{sgov_section}{uninvested_section}{ef_section}{ef_target_html}{_group_header("Real Estate") if home_section else ""}{home_section}{transient_section}{overrides_section}{footer_html}
  </div>
  <p style="text-align:center;color:#ccc;font-size:11px;margin-top:8px;">portfolio-sync · GitHub Actions</p>
</div>
</body>
</html>"""


def build_subject(data: dict) -> str:
    emoji = "⚠️" if data["warnings"] else "✅"
    headline = data["net_worth"] or data["total"] or ""
    return f"{emoji} Portfolio sync | {headline}"


def apply_cookie_status(data: dict, set_at: str | None, today) -> dict:
    """Attach the Monarch cookie status line, and promote it to a warning when action is due."""
    status, warning = cookie_status(set_at, today)
    data["cookie_status"] = status
    if warning:
        data["warnings"].append(warning)
    return data


def build_failure_subject(text: str, run_id: str) -> str:
    """Name the cause in the subject when it's the known, recurring Monarch-cookie expiry."""
    if AUTH_MARKER in text:
        return f"❌ Portfolio sync FAILED — Monarch cookie expired — {run_id}"
    return f"❌ Portfolio sync FAILED — {run_id}"


def _read_log() -> str:
    try:
        with open("sync_output.txt") as f:
            return f.read()
    except FileNotFoundError:
        return ""


def _write_output(key: str, value: str) -> None:
    gh_output = os.environ.get("GITHUB_OUTPUT", "")
    if gh_output:
        with open(gh_output, "a") as f:
            f.write(f"{key}={value}\n")


if __name__ == "__main__":
    text = _read_log()

    if "--failure" in sys.argv[1:]:
        subject = build_failure_subject(text, os.environ.get("GITHUB_RUN_ID", ""))
        _write_output("subject", subject)
        print(f"Subject: {subject}")
        sys.exit(0)

    data = parse(text)
    apply_cookie_status(data, os.environ.get("MONARCH_COOKIE_SET_AT"),
                        datetime.now(timezone.utc).date())
    subject = build_subject(data)
    html = build_html(data)

    with open("email_body.html", "w") as f:
        f.write(html)

    _write_output("subject", subject)
    print(f"Subject: {subject}")
