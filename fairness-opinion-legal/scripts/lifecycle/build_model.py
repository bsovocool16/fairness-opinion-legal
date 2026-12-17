#!/usr/bin/env python3
"""Stage 2 of the ticker-to-proxy lifecycle: the banker's Excel valuation model, then the valuation it computes.

  python3 build_model.py <company.json> <deal_terms.json> <out dir>      writes model.xlsx and valuation.json

Tabs: Cover, Assumptions, Historicals, DCF, WACC, Comps, LBO, Sensitivity, Summary. Drafting conventions (references/lifecycle.md):
  - blue font: a hardcoded input; black: a formula on the same tab; green: a formula that pulls from another tab
  - every input lives on Assumptions, Historicals, Comps (peer data) or WACC (peer betas), with its source beside it
  - no number typed inside a formula other than structural constants (0, 1, 2, 4 quartile arguments, 0.5, 365)
  - one unit per model ($ in millions, shares in millions, per-share in $), stated on every tab
  - sensitivity grids are live formulas (no Excel data tables, which LibreOffice and some viewers do not compute)
After writing, the model is recalculated headless in LibreOffice and every output the deck and the letter need is read back
from the recalculated cells into valuation.json, with the cell it came from. No downstream number is computed in Python."""
import sys, math, shutil, subprocess, tempfile, statistics, datetime, argparse
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import load, save, need, SCHEMAS, disclaimer, STATES
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter as L
from openpyxl.chart import BarChart, Reference
from openpyxl.workbook.properties import CalcProperties

BLUE, BLACK, GREEN, NAVY, GREY = "0000FF", "000000", "008000", "1F3864", "808080"
FMT = {"mm": '#,##0.0_);(#,##0.0);"–"_)', "pct": '0.0%_);(0.0%);"–"_)', "x": '0.0x_);(0.0x)', "ps": '$#,##0.00_);($#,##0.00)', "shares": '#,##0.0_);(#,##0.0)',
       "beta": '0.00_);(0.00)', "date": 'mmm d, yyyy', "year": '0"A"', "yearE": '0"E"', "int": '0', "factor": '0.000_);(0.000)', "flag": '0'}
THIN = Side(style="thin", color="000000")
UNITS = "($ in millions, except per-share data; shares in millions)"
SHEETS = ["Cover", "Assumptions", "Historicals", "DCF", "WACC", "Comps", "Precedents", "LBO", "FuturePrice", "Research", "Sensitivity", "Summary"]
N_PROJ = 5

class Tab:
    """One worksheet with the color convention applied by what is written: a number is an input (blue), a formula is black
    unless it reaches another tab (green). put() returns the absolute address for use in other formulas."""
    def __init__(self, wb, name, title, widths=None):
        self.ws = wb.create_sheet(name); self.name = name; ws = self.ws
        ws.sheet_view.showGridLines = False
        for col, w in (widths or {"A": 2, "B": 44}).items(): ws.column_dimensions[col].width = w
        ws["B1"] = title; ws["B1"].font = Font(bold=True, size=14, color=NAVY)
        ws["B2"] = UNITS; ws["B2"].font = Font(italic=True, size=9, color=GREY)
        ws.page_setup.orientation = "landscape"; ws.page_setup.fitToWidth = 1; ws.sheet_properties.pageSetUpPr.fitToPage = True
    def put(self, r, c, v, fmt=None, bold=False, note=None, italic=False, align=None):
        cell = self.ws.cell(row=r, column=c, value=v)
        if isinstance(v, str) and v.startswith("="): color = GREEN if "!" in v else BLACK
        elif isinstance(v, (int, float, datetime.date)) and not isinstance(v, bool): color = BLUE
        else: color = BLACK
        cell.font = Font(color=color, bold=bold, italic=italic, size=10)
        if fmt: cell.number_format = FMT.get(fmt, fmt)
        if align: cell.alignment = Alignment(horizontal=align)
        if note is not None:
            n = self.ws.cell(row=r, column=note[0], value=note[1]); n.font = Font(italic=True, size=9, color=GREY)
        return self.a(r, c)
    def label(self, r, text, c=2, bold=False, indent=0, italic=False):
        cell = self.ws.cell(row=r, column=c, value=text); cell.font = Font(bold=bold, italic=italic, size=10); cell.alignment = Alignment(indent=indent); return cell
    def header(self, r, c1, c2, text=None):
        for c in range(c1, c2 + 1):
            cell = self.ws.cell(row=r, column=c); cell.fill = PatternFill("solid", fgColor=NAVY); cell.font = Font(bold=True, color="FFFFFF", size=10)
        if text: self.ws.cell(row=r, column=c1, value=text)
    def colhead(self, r, c, text):
        cell = self.ws.cell(row=r, column=c, value=text); cell.font = Font(bold=True, size=10); cell.alignment = Alignment(horizontal="center", wrap_text=True)
        cell.border = Border(bottom=THIN); return cell
    def total(self, r, c1, c2):
        for c in range(c1, c2 + 1): self.ws.cell(row=r, column=c).border = Border(top=THIN)
    def a(self, r, c, absolute=True, sheet=True):
        ref = f"${L(c)}${r}" if absolute else f"{L(c)}{r}"
        return f"{self.name}!{ref}" if sheet else ref
    def loc(self, r, c): return f"{L(c)}{r}"

def r2(x, step): return round(round(x / step) * step, 6)
def clamp(x, lo, hi): return max(lo, min(hi, x))
def pctile(xs, q):
    xs = sorted(xs); k = (len(xs) - 1) * q; f = math.floor(k); c = min(f + 1, len(xs) - 1); return xs[f] + (xs[c] - xs[f]) * (k - f)

# EBITDA definitions a reviewer can disagree about. Each case is a full model (its own workbook, recalculated); the base case
# is the first, and the others are shown beside it in valuation.json["cases"], the book and the backtest scorecard.
CASES = {"reported": "Reported EBITDA (EBIT + D&A); stock-based compensation treated as a cash cost",
         "ex_sbc": "EBITDA not burdened by stock-based compensation (SBC added back, target and peers)",
         "management": "Management's Adjusted EBITDA (LTM, from the earnings release); peers with SBC added back"}

# Discount-rate judgment calls, each one change from the base WACC, layered on the richest EBITDA case the data supports
# (management's, when the earnings release gives it), so a reviewer sees how far each choice moves the DCF.
# None of the alternative values is read from the advisor's book: each has a public, pre-cutoff basis written beside it.
WACC_CASES = {"own_beta": "the target's own adjusted unlevered beta instead of the peer median",
              "long_rf": "a long-bond risk-free rate (20-year, or 30-year where the 20-year is not available) instead of the 10-year",
              "erp_high": "a 6.5% equity risk premium (the upper end of commonly used long-horizon estimates) instead of 5.5%",
              "lower_rating": "a pre-tax cost of debt one rating bucket lower (the market yield for the next weaker rating)",
              "no_size": "no size premium (CAPM alone)",
              "combined": "all three discount-rate changes together"}
WACC_KEYS = ("own_beta", "long_rf", "erp_high")

# Trading-multiple judgment call, built only when the base case anchors its multiples to the target's own (see anchor_multiples()):
# the same model with the peers' interquartile range and median alone, so a reviewer sees what the anchor moved.
MULT_CASES = {"peer_multiples": "trading multiples from the peers alone (not anchored to the target's own trading multiple)"}

def case_label(case):
    e, _, w = case.partition("+")
    if w in MULT_CASES: return CASES[e] + f"; {MULT_CASES[w]}"
    return CASES[e] + (f"; WACC with {WACC_CASES[w]}" if w else "")

# Equity-method (unconsolidated) investments: a stake in a business the target does not control, such as a 29% interest in a
# leasing company. Its earnings are not the target's operations, so a sum of the parts values it separately: the operating
# business on EBITDA without the stake's income, the stake added to equity value beside cash. Fixed rules:
#   - the stake at its balance-sheet carrying value (EquityMethodInvestments), a judgment input to replace with a market value
#     of the investee where one exists;
#   - XBRL operating income (EBIT) is taken to exclude equity-method income, the usual presentation; management's Adjusted
#     EBITDA is taken to include it, because its reconciliation starts from net income, which does. Both are a 1/0 input on the
#     Assumptions tab, so a reviewer who reads the reconciliation can flip them;
#   - peers get the same treatment: their carrying values come out of enterprise value, since their EBITDA is EBIT-based.
def equity_stake(co, case):
    t = co["target"]; v = t["balance"].get("equity_investments") or 0
    if v <= 0: return None
    inc = t["ltm"]["values"].get("equity_income") or 0
    return {"value": v, "income": inc, "in_ebitda": 1 if case == "management" else 0}

def peer_ev(p):
    """A peer's enterprise value: equity value plus debt, NCI and preferred, less cash and its equity-method investments (valued apart from EBITDA)."""
    b = p["balance"]; return (p["price"]["last"] * p["shares_out_mm"] + b["debt"] - b["cash"] + (b.get("nci") or 0) + (b.get("preferred") or 0)
                             - (b.get("equity_investments") or 0))

# Anchoring to the target's own trading multiple. When the target trades outside the band the peers set (more than 15% below
# their 25th percentile or above their 75th: the same test as the reviewer flag in sanity()), the market is telling us the peers
# are not priced like the target: a shrinking business, a conglomerate discount, a scarcity premium. An advisor then selects a
# range that brackets the target's own multiple rather than the peers'. The rule, fixed before any deal was rerun:
#   selected range = from the target's own EV / LTM EBITDA to the midpoint between it and the nearest edge of the peers'
#   interquartile range (equal weight on how the market prices the target and how it prices the peers); exit multiple (DCF and
#   LBO) = the midpoint of that range. Inside the band, nothing changes: peer quartiles and the peer median.
ANCHOR_BAND = (0.85, 1.15)
def anchor_multiples(own, q1, q3):
    """(low, high, exit) when the target's own multiple is outside the peers' band, else None."""
    if not own or q1 is None or q3 is None: return None
    if q1 * ANCHOR_BAND[0] <= own <= q3 * ANCHOR_BAND[1]: return None
    edge = q1 if own < q1 else q3; a, b = sorted((own, (own + edge) / 2))
    return a, b, (a + b) / 2

def available_wacc_cases(co):
    out = []
    if (co["target"].get("price") or {}).get("beta_raw") is not None: out.append("own_beta")
    if ((co["market"].get("long_rate") or {}).get("rate")): out.append("long_rf")
    out.append("erp_high")
    if len(out) > 1: out.append("combined")
    cr = credit_rating(co)
    if cr and cr["rating"] != "CCC": out.insert(-1 if "combined" in out else len(out), "lower_rating")
    if size_premium(co)[0] > 0: out.insert(-1 if "combined" in out else len(out), "no_size")
    return out

# Size premium: the return small companies have earned above what CAPM predicts for their beta, by size decile of the NYSE
# (CRSP deciles; Kroll Cost of Capital Navigator). Advisors add it to the cost of equity of all but the largest companies.
# Grouped premia as of December 31, 2025 (equity value breakpoints in $mm, lower bound of each group): large cap (deciles
# 1-2) none; mid cap (3-5) 0.42%; low cap (6-8) 0.90%; micro cap (9-10) 2.59%. Fixed published values, not fitted to any deal;
# replace with the licensed Navigator's decile figure for the valuation date when one is available.
SIZE_PREMIA = ((20494.0, 0.0, "deciles 1-2 (large cap)"), (4237.0, 0.0042, "deciles 3-5 (mid cap)"), (783.0, 0.0090, "deciles 6-8 (low cap)"), (0.0, 0.0259, "deciles 9-10 (micro cap)"))
SIZE_SOURCE = "Kroll Cost of Capital Navigator, CRSP Deciles Size Premia as of December 31, 2025 (grouped)"

def size_premium(co, price=None):
    """(premium, basis) for the target's equity value at the unaffected price (or the last close when none is given)."""
    t = co["target"]; px = price or (t.get("price") or {}).get("last"); sh = t.get("shares_out_mm")
    if not px or not sh: return 0.0, "no equity value to size the target; none applied"
    mv = px * sh
    for lo, prem, grp in SIZE_PREMIA:
        if mv >= lo: return prem, f"CRSP {grp} size premium for an equity value of ${mv:,.0f}mm at ${px:,.2f}: {SIZE_SOURCE}; replace with the decile figure for the valuation date"
    return 0.0, ""

# Implied rating, for the market cost of debt. No ratings data is public in XBRL, so the rating is read from two public facts
# with S&P's corporate methodology anchor matrix (business risk x financial risk), at the bucket level (notches dropped):
#   financial risk from debt / EBITDA: minimal < 1.5x, modest 1.5-2x, intermediate 2-3x, significant 3-4x, aggressive 4-5x, highly leveraged > 5x
#   business risk from scale (LTM revenue): satisfactory at $5bn and above, fair at $1bn-5bn, weak below $1bn (a stand-in for a full business-risk review)
# Interest coverage (EBITDA / interest) below 1.5x overrides to CCC. These are fixed rules, written before any held-out deal was scored.
LEV_STEPS = (1.5, 2.0, 3.0, 4.0, 5.0)
ANCHOR = {"satisfactory": ("A", "BBB", "BBB", "BBB", "BB", "B"), "fair": ("BBB", "BBB", "BB", "BB", "BB", "B"), "weak": ("BB", "BB", "BB", "BB", "B", "B")}
RATING_ORDER = ("AA", "A", "BBB", "BB", "B", "CCC")

def credit_rating(co):
    """The target's implied rating and the market yield for it. Credit EBITDA follows the agencies: management's adjusted
    EBITDA where the earnings release gives it, less stock-based compensation (which S&P and Moody's treat as a cost); otherwise EBIT + D&A."""
    grid = {g["rating"]: g for g in ((co["market"].get("credit_yields") or {}).get("grid") or [])}
    if not grid: return None
    t = co["target"]; LV = t["ltm"]["values"]; debt = (t["balance"].get("debt") or 0)
    if debt <= 0: return None
    adj = ((t.get("management") or {}).get("ltm_adj_ebitda") or {}).get("value")
    if adj: ebitda, basis = adj - (LV.get("sbc") or 0), "management's LTM Adjusted EBITDA less LTM stock-based compensation"
    elif LV.get("ebit") is not None: ebitda, basis = (LV.get("ebit") or 0) + (LV.get("da") or 0), "LTM EBIT + D&A"
    else: return None
    rev = LV.get("revenue") or 0; biz = "satisfactory" if rev >= 5000 else "fair" if rev >= 1000 else "weak"
    lev = debt / ebitda if ebitda > 0 else float("inf"); cov = ebitda / LV["interest"] if LV.get("interest") else None
    rating = "CCC" if ebitda <= 0 or (cov is not None and cov < 1.5) else ANCHOR[biz][sum(lev >= x for x in LEV_STEPS)]
    if rating not in grid: return None
    lower = RATING_ORDER[min(RATING_ORDER.index(rating) + 1, len(RATING_ORDER) - 1)]
    return {"rating": rating, "yield": grid[rating]["yield"], "lower": lower, "lower_yield": (grid.get(lower) or {}).get("yield"), "date": grid[rating]["date"], "series": grid[rating]["series"],
            "ebitda": ebitda, "ebitda_basis": basis, "lev": lev, "cov": cov, "biz": biz, "revenue": rev, "grid": [grid[k] for k in RATING_ORDER if k in grid]}

def available_cases(co):
    t = co["target"]; out = ["reported"]
    if (t["ltm"]["values"].get("sbc") or 0) > 0: out.append("ex_sbc")
    if ((t.get("management") or {}).get("ltm_adj_ebitda") or {}).get("value"): out.append("management")
    return out

def nci_after(t, case):
    """Management's Adjusted EBITDA that subtracts the noncontrolling interests' share (earnings_release nci_basis): the bridge must not deduct NCI again."""
    return case == "management" and bool((t.get("management") or {}).get("nci_basis"))

def ebitda_of(v, case):
    """EBITDA on a case's definition from reported values (ebit, da, sbc). Management add-backs beyond SBC exist for the LTM only."""
    if v.get("ebit") is None: return None
    return (v.get("ebit") or 0) + (v.get("da") or 0) + ((v.get("sbc") or 0) if case in ("ex_sbc", "management") else 0)

def precedent_ebitda(d, case):
    """A precedent target's LTM EBITDA: EBIT + D&A + impairment and restructuring charges (non-cash or one-off; deal multiples are
    quoted before them), + SBC except in the reported case. Matches the Precedents tab's formula."""
    v = d["ltm"]["values"]
    if v.get("ebit") is None: return None
    return v["ebit"] + (v.get("da") or 0) + (v.get("impairment") or 0) + (v.get("restructuring") or 0) + ((v.get("sbc") or 0) if case in ("ex_sbc", "management") else 0)

def precedent_tv(d):
    b = d["balance"]; return d["offer_price"] * d["shares_out_mm"] + (b.get("debt") or 0) - (b.get("cash") or 0) + (b.get("nci") or 0) + (b.get("preferred") or 0)

def precedent_multiple(d, case):
    e = precedent_ebitda(d, case); return precedent_tv(d) / e if e and e > 0 else None

def defaults(co, terms, case="reported"):
    case, _, wacc = case.partition("+"); w = set(WACC_KEYS) if wacc == "combined" else {wacc} if wacc else set()
    """Starting assumptions, all judgment inputs entered in blue and editable; each one's basis is written next to it."""
    t = co["target"]; A = [r for r in t["annual"] if r.get("revenue")]; last3 = A[-3:]
    def avg(f, base="revenue"):
        xs = [r[f] / r[base] for r in last3 if r.get(f) is not None and r.get(base)]; return sum(xs) / len(xs) if xs else None
    cagr = (A[-1]["revenue"] / A[-4]["revenue"]) ** (1 / 3) - 1 if len(A) >= 4 else ((A[-1]["revenue"] / A[0]["revenue"]) ** (1 / max(1, len(A) - 1)) - 1 if len(A) > 1 else 0.03)
    g_term = 0.025; g0 = clamp(cagr, -0.05, 0.15)
    growth = [r2(g0 + (g_term + 0.01 - g0) * i / (N_PROJ - 1), 0.0025) for i in range(N_PROJ)]
    # Year one starts from what has already happened: LTM revenue, plus the rest of the fiscal year at the year-two rate.
    # Without this a projection off the last 10-K can forecast a year below the twelve months already reported.
    LV = t["ltm"]["values"]; lfy_end = datetime.date.fromisoformat(A[-1]["period_end"])
    ltm_end = (t["ltm"]["sources"].get("revenue") or {}).get("ending")
    anchor = None
    if ltm_end and LV.get("revenue") and A[-1]["revenue"]:
        fy1_end = lfy_end + datetime.timedelta(days=365 + (1 if (lfy_end.month > 2 and (lfy_end.year + 1) % 4 == 0) else 0))
        rest = clamp((fy1_end - datetime.date.fromisoformat(ltm_end)).days / 365, 0, 1)
        g1 = LV["revenue"] * (1 + growth[1] * rest) / A[-1]["revenue"] - 1
        anchor = (g1, ltm_end, rest); growth[0] = r2(clamp(g1, -0.5, 1.0), 0.0025)
    ebitda_m = [ebitda_of(r, case) / r["revenue"] for r in last3 if r.get("ebit") is not None]
    avg_m = sum(ebitda_m) / len(ebitda_m) if ebitda_m else 0.15
    ltm_m = ebitda_of(LV, case) / LV["revenue"] if LV.get("revenue") and LV.get("ebit") is not None else None
    stake = equity_stake(co, case); stake_inc = stake["income"] * stake["in_ebitda"] if stake else 0
    if case == "management":
        ltm_m = (t["management"]["ltm_adj_ebitda"]["value"] - stake_inc) / LV["revenue"]; rising = True   # history carries no add-backs beyond SBC; hold the LTM margin
    else: rising = ltm_m is not None and len(ebitda_m) >= 2 and ltm_m >= ebitda_m[-1] >= avg_m
    margin = r2(ltm_m if rising else avg_m, 0.0025)
    da = r2(avg("da") or 0.03, 0.0025); capex = r2(avg("capex") or da, 0.0025)
    nwc = r2((A[-1]["nwc"] / A[-1]["revenue"]) if A[-1].get("nwc") is not None else 0.10, 0.0025)
    peers = co["peers"]; mults, dcaps, betas = [], [], []
    for p in peers:
        v = p["ltm"]["values"]; eb = ebitda_of(v, case) or 0; mcap = p["price"]["last"] * p["shares_out_mm"]; ev = peer_ev(p)
        if eb > 0 and 0 < ev / eb < 50: mults.append(ev / eb)
        dcaps.append(p["balance"]["debt"] / (p["balance"]["debt"] + mcap))
        if p["price"].get("beta_adj"): betas.append(p["price"]["beta_adj"])
    pm = [m for m in (precedent_multiple(d, case) for d in co.get("precedents") or []) if m is not None and 0 < m <= 50]
    pmed = statistics.median(pm) if pm else None
    plo, phi = (pctile(pm, 0.25), pctile(pm, 0.75)) if len(pm) >= 3 else ((pmed * 0.85, pmed * 1.15) if pm else (None, None))
    hist1 = [x[1] for x in (t["price"].get("history_1y") or []) if x[1]]
    # Fewer than three meaningful peer multiples cannot carry quartiles: bracket the median by +/-15%. With none at all, anchor on
    # the target's own multiple at the unaffected price (or 10.0x when that is not meaningful either) and say so in the basis.
    own = None; b = t["balance"]; eb_t = (ebitda_of(LV, case) if case != "management" else t["management"]["ltm_adj_ebitda"]["value"])
    if eb_t is not None: eb_t -= stake_inc
    if eb_t and eb_t > 0 and terms.get("unaffected_price"):
        ev_t = (float(terms["unaffected_price"]) * t["shares_out_mm"] + (b.get("debt") or 0) - (b.get("cash") or 0) + (0 if nci_after(t, case) else (b.get("nci") or 0)) + (b.get("preferred") or 0)
                - (stake["value"] if stake else 0))
        own = ev_t / eb_t if 0 < ev_t / eb_t < 50 else None
    med = statistics.median(mults) if mults else (own or 10.0)
    lo, hi = (pctile(mults, 0.25), pctile(mults, 0.75)) if len(mults) >= 3 else (med * 0.85, med * 1.15)
    nm = len(mults); exit_m = med
    anc = anchor_multiples(own, lo, hi) if nm >= 3 and "peer_multiples" not in w else None
    if anc:
        q1, q3 = lo, hi; lo, hi, exit_m = anc
    comps_basis = (f"anchored to {t['name']}'s own EV / LTM EBITDA of {own:.1f}x at the unaffected price, which is outside the peers' band "
                   f"({q1:.1f}x-{q3:.1f}x interquartile, less 15% / plus 15%): from the target's own multiple to the midpoint between it and the nearest peer quartile, rounded to 0.5x"
                   if anc else
                   "peer 25th-75th percentile EV / LTM EBITDA, rounded to 0.5x" + (" (peers alone: judgment case; the base case anchors to the target's own multiple)" if "peer_multiples" in w else "") if nm >= 3 else
                   f"only {nm} peer(s) with a meaningful EV / LTM EBITDA multiple: the peer median +/-15%, rounded to 0.5x; judgment input, name peers with --peers" if nm else
                   ("no peer has a meaningful EV / LTM EBITDA multiple: the target's own multiple at the unaffected price +/-15%, rounded to 0.5x; judgment input, name peers with --peers" if own else
                    "no meaningful peer or target multiple: an illustrative 10.0x +/-15%, rounded to 0.5x; judgment input, name peers with --peers"))
    exit_basis = ("midpoint of the selected trading range (anchored to the target's own multiple), rounded to 0.5x" if anc else
                  "peer median EV / LTM EBITDA, rounded to 0.5x" if nm else
                  "the target's own EV / LTM EBITDA at the unaffected price, rounded to 0.5x (no meaningful peer multiple)" if own else "illustrative 10.0x (no meaningful peer or target multiple)")
    rf = co["market"]["risk_free"].get("rate") or 0.0425; rf_src = co["market"]["risk_free"]
    lr = co["market"].get("long_rate") or {}
    if "long_rf" in w and lr.get("rate"): rf, rf_src = lr["rate"], lr
    ltm = t["ltm"]["values"]; debt = t["balance"]["debt"] or 0
    kd_book = clamp((ltm.get("interest") or 0) / debt, rf + 0.005, 0.12) if debt > 0 and ltm.get("interest") else rf + 0.0175
    cr = credit_rating(co)
    if cr and "lower_rating" in w and cr.get("lower_yield"):
        kd = cr["lower_yield"]; kd_basis = (f"{cr['lower']} market yield, one bucket below the implied {cr['rating']} rating (judgment case): ICE BofA {cr['lower']} effective yield on {cr['date']} (FRED)")
    elif cr:
        kd = cr["yield"]; kd_basis = (f"market yield for the implied {cr['rating']} rating: ICE BofA {cr['rating']} effective yield on {cr['date']} (FRED {cr['series']}); "
                                      f"rating from debt / credit EBITDA {cr['lev']:.1f}x and {cr['biz']} business risk (LTM revenue ${cr['revenue']:,.0f}mm), S&P anchor matrix; "
                                      f"credit EBITDA is {cr['ebitda_basis']}; LTM interest / debt {(ltm.get('interest') or 0) / debt:.1%} shown for reference on the WACC tab")
    else:
        kd = kd_book; kd_basis = "LTM interest expense / total debt (bounded rf + 0.5% to 12%); no market yields by rating were available"
    return {"growth": growth, "margin": [margin] * N_PROJ, "da": [da] * N_PROJ, "capex": [capex] * N_PROJ, "nwc": [nwc] * N_PROJ, "tax": [0.25] * N_PROJ,
            "rf": rf, "rf_source": rf_src.get("source", "") + (f", {rf_src.get('date')}" if rf_src.get("date") else ""), "erp": 0.065 if "erp_high" in w else 0.055, "size": 0.0 if "no_size" in w else size_premium(co, terms.get("unaffected_price"))[0],
            "beta_src": 2 if ("own_beta" in w or not peers) else 1, "debt_beta": 0.30, "hy_lev": 3.0, "wacc_case": wacc, "kd": round(kd, 4), "credit": cr, "tax_marginal": 0.25, "dcap": r2(statistics.median(dcaps), 0.05) if dcaps else 0.2,
            "wacc_step": 0.005, "g_mid": g_term, "g_step": 0.005, "exit_mid": r2(exit_m, 0.5), "exit_step": 1.0, "midyear": 1,
            "comps_lo": r2(lo, 0.5), "comps_hi": max(r2(hi, 0.5), r2(lo, 0.5) + 0.5), "nm_cap": 50.0,
            "prec_lo": r2(plo, 0.5) if pm else None, "prec_hi": max(r2(phi, 0.5), r2(plo, 0.5) + 0.5) if pm else None, "n_prec": len(pm),
            "px_med1y": round(statistics.median(hist1), 4) if hist1 else None, "prem_lo": 0.25, "prem_hi": 0.45,
            "lbo_lev": 5.0, "lbo_rate": r2(rf + 0.04, 0.0025), "lbo_exit": r2(exit_m, 0.5), "anchored": bool(anc), "own_mult": own, "stake": stake, "irr_lo": 0.20, "irr_hi": 0.25, "lbo_fees": 0.02, "hold": N_PROJ,
            "basis": {"growth": (f"year 1: LTM revenue to {anchor[1]} plus the remaining {anchor[2]:.2f} of the year at the year-2 rate; then " if anchor else "")
                                + f"3-year revenue CAGR {cagr:.1%} (capped -5% to 15%), fading to terminal growth + 1.0% by year {N_PROJ}",
                      "margin": (f"management LTM Adjusted EBITDA margin {ltm_m:.1%}, held flat (earnings release; the history carries no add-backs beyond SBC)"
                                 + ("; less equity-method income, valued separately" if stake_inc else "") if case == "management" else
                                 f"LTM EBITDA margin {ltm_m:.1%}, held flat: margins have risen (3-year average {avg_m:.1%})" if rising else f"3-year average EBITDA margin {avg_m:.1%} ({'EBIT + D&A + SBC' if case == 'ex_sbc' else 'EBIT + D&A'} over revenue)"),
                      "case": CASES[case], "da": "3-year average D&A / revenue", "capex": "3-year average capex / revenue",
                      "nwc": "latest fiscal year NWC (current assets less cash, less current liabilities excluding debt) / revenue",
                      "tax": "U.S. federal 21% plus a blended state rate", "exit": exit_basis, "comps": comps_basis,
                      "prec": (f"precedent 25th-75th percentile transaction value / LTM EBITDA ({len(pm)} deals with a meaningful multiple), rounded to 0.5x" if len(pm) >= 3 else
                               f"precedent median transaction value / LTM EBITDA ± 15% (only {len(pm)} deal(s) with a meaningful multiple), rounded to 0.5x"),
                      "future": "multiples: the target's EV / NTM EBITDA at the unaffected price and at its one-year median closing price (on the same NTM EBITDA); discounted at the cost of equity",
                      "size": "no size premium (judgment case)" if "no_size" in w else size_premium(co, terms.get("unaffected_price"))[1],
                      "erp": ("upper end of commonly used long-horizon estimates (about 5% to 6.5%), judgment input" if "erp_high" in w else "long-horizon equity risk premium, judgment input"),
                      "beta_src": "1 = peer median adjusted unlevered beta; 2 = the target's own (both on the WACC tab)" + ("; no peers, so the target's own" if not peers else ""),
                      "debt_beta": "debt beta for a high-yield issuer, used when unlevering and relevering; judgment input",
                      "hy_lev": "debt / LTM EBITDA above which a company is treated as a high-yield issuer (no ratings data); judgment input", "kd": kd_basis, "dcap": "peer median debt / total capitalization, rounded to 5%",
                      "prem": "illustrative control-premium range, judgment input; replace with a premiums-paid study for the sector", "lbo": "judgment inputs typical of a sponsor financing"}}

def nm_mult(r, den, cap):
    """EV over a denominator, NM when the denominator is not positive or the multiple is above the cap. Nested IFs, not OR:
    LibreOffice evaluates every OR argument, so a zero denominator would surface #DIV/0! through it."""
    return f"=IF({den}{r}<=0,\"NM\",IF(J{r}/{den}{r}>{cap},\"NM\",J{r}/{den}{r}))"

def build(co, terms, out, case="reported", fname="model.xlsx"):
    t = co["target"]; D = defaults(co, terms, case); peers = co["peers"]; reg = {}
    case = case.partition("+")[0]           # the EBITDA definition; a WACC judgment call lives only in D
    A = [r for r in t["annual"] if r.get("revenue")][-5:]; nA = len(A)
    wb = Workbook(); wb.remove(wb.active)
    tabs = {}
    # ---------------- Cover ----------------
    cv = Tab(wb, "Cover", f"{t['name']} — Illustrative Valuation Model", {"A": 2, "B": 30, "C": 70}); tabs["Cover"] = cv
    rows = [("Company", f"{t['name']} ({t.get('exchange') or ''}: {t['ticker']})"), ("Transaction (hypothetical)", f"Acquisition by {terms['buyer']} for ${terms['offer_price']:,.2f} per share in {terms['consideration']}"),
            ("Financial advisor (hypothetical)", terms["advisor"]), ("Valuation date", terms["opinion_date"]), ("Data as of", co["as_of"]),
            ("Sources", "SEC EDGAR XBRL company facts and submissions; daily share prices (Yahoo Finance / Stooq); FRED DGS10 10-year Treasury"),
            ("Projections", "Illustrative, derived from reported history on the Assumptions tab; not management projections")]
    for i, (k, v) in enumerate(rows, 4): cv.label(i, k, bold=True); cv.ws.cell(row=i, column=3, value=v)
    r = 13; cv.label(r, "Color code", bold=True)
    for i, (txt, col) in enumerate([("1,000.0   hardcoded input or historical figure", BLUE), ("1,000.0   formula on the same tab", BLACK), ("1,000.0   formula linking another tab", GREEN)], r + 1):
        c = cv.ws.cell(row=i, column=3, value=txt); c.font = Font(color=col)
    r = 18; cv.label(r, "Tabs", bold=True)
    desc = {"Assumptions": "every judgment input, with its basis", "Historicals": "reported financials from XBRL, with the tag and filing", "DCF": "unlevered free cash flow, both terminal value methods, equity bridge",
            "WACC": "CAPM cost of equity with peer betas unlevered and relevered", "Comps": "selected public companies, multiples and implied value", "LBO": "sponsor ability-to-pay at target returns",
            "Sensitivity": "per-share value across WACC and terminal assumptions", "Summary": "transaction overview and the summary of analyses (football field)"}
    for i, (k, v) in enumerate(desc.items(), r + 1): cv.ws.cell(row=i, column=2, value=k).font = Font(bold=True, size=10); cv.ws.cell(row=i, column=3, value=v)
    c = cv.ws.cell(row=29, column=2, value=disclaimer(terms["advisor"], t["name"])); c.font = Font(italic=True, color="C00000", size=9)
    cv.ws.merge_cells("B29:C31"); c.alignment = Alignment(wrap_text=True, vertical="top")
    W = data_warnings(co)
    if W:
        cv.label(33, "Data warnings", bold=True).font = Font(bold=True, color="C00000", size=10)
        for i, w in enumerate(W, 34): c = cv.ws.cell(row=i, column=3, value=w); c.font = Font(color="C00000", size=9); c.alignment = Alignment(wrap_text=True, vertical="top")

    # ---------------- Assumptions ----------------
    asm = Tab(wb, "Assumptions", "Assumptions", {"A": 2, "B": 44, "C": 13, "D": 13, "E": 13, "F": 13, "G": 13, "H": 14, "I": 70}); tabs["Assumptions"] = asm
    r = 4; asm.header(r, 2, 9, "Transaction and market data"); r += 1
    P = t["price"]; B = t["balance"]
    def scalar(label, v, fmt, key, source=""):
        nonlocal r
        asm.label(r, label, indent=1); reg[key] = asm.put(r, 3, v, fmt, note=(9, source)); r += 1; return reg[key]
    vd = datetime.date.fromisoformat(terms["opinion_date"])
    scalar("Valuation date", vd, "date", "val_date", "the opinion date; cash flows before it are excluded (stub period)")
    scalar("Unaffected share price", float(terms["unaffected_price"]), "ps", "px_unaff", f"closing price on {terms['unaffected_date']} ({P['source']})")
    scalar("Offer price per share", float(terms["offer_price"]), "ps", "px_offer", "the hypothetical deal terms (deal_terms.json)")
    scalar("52-week high", P["high_52w"], "ps", "px_hi", f"daily closes, 52 weeks to {P['date']}")
    scalar("52-week low", P["low_52w"], "ps", "px_lo", f"daily closes, 52 weeks to {P['date']}")
    scalar("30-trading-day average", P["avg_30d"], "ps", "px_30d", "simple average of daily closes")
    scalar("Shares outstanding (mm)", t["shares_out_mm"], "shares", "shares", f"{t['shares_source'].get('tag', '')} as of {t['shares_source'].get('as_of', '')}; {t['shares_source'].get('basis', '')}; replace with fully diluted (treasury method) from the latest 10-Q")
    src = lambda k: (lambda s: f"{s.get('tag', '')} {s.get('form', '')} {s.get('period', '')}".strip())(B.get("sources", {}).get(k, {}))
    scalar("Total debt", B["debt"], "mm", "debt", f"balance sheet as of {B['as_of']}: {B.get('debt_basis', '')}; {src('debt_total') or src('debt_noncurrent')}")
    scalar("Cash and short-term investments", B["cash"], "mm", "cash", f"balance sheet as of {B['as_of']}: {src('cash')}")
    if nci_after(t, case):
        scalar("Noncontrolling interests", 0, "mm", "nci", f"not deducted: management's Adjusted EBITDA is already after the noncontrolling interests' share (its reconciliation subtracts their net income), so deducting their book value of {B.get('nci') or 0:,.1f} as well would count them twice")
    else: scalar("Noncontrolling interests", B.get("nci") or 0, "mm", "nci", f"balance sheet as of {B['as_of']}")
    scalar("Preferred stock", B.get("preferred") or 0, "mm", "pref", f"balance sheet as of {B['as_of']}")
    SK = D.get("stake")
    if SK:
        s_ = (B.get("sources") or {}).get("equity_investments") or {}
        scalar("Equity-method investments (valued separately)", round(SK["value"], 3), "mm", "eq_inv",
               f"carrying value, balance sheet as of {B['as_of']} ({s_.get('tag', '')} {s_.get('form', '')}); sum of the parts: added to equity value, its income kept out of the EBITDA the multiples apply to; "
               "judgment input: replace with a market value of the investee where one exists")
        scalar("Equity-method income included in LTM EBITDA (1 = yes)", SK["in_ebitda"], "flag", "eq_in_ebitda",
               "1 for management's Adjusted EBITDA (its reconciliation starts from net income, which includes it); 0 for EBIT + D&A (operating income usually excludes it); "
               "check the reconciliation and set to match, so the stake is not counted twice")
    r += 1; asm.header(r, 2, 9, "Projection drivers (illustrative; not management projections)"); r += 1
    fy0 = A[-1]["fy"]
    asm.label(r, "Fiscal year", bold=True)
    # year headers are formulas off the last historical year so the model rolls forward by changing one input
    reg["proj_year_row"] = r
    for i in range(N_PROJ):
        asm.put(r, 3 + i, f"=Historicals!{L(2 + nA)}$4+{1}" if i == 0 else f"={L(2 + i)}{r}+1", "yearE", bold=True, align="center")
    asm.colhead(r, 8, "3-yr hist."); asm.colhead(r, 9, "Basis"); r += 1
    drivers = [("Revenue growth", "growth", "rev_g"), ("EBITDA margin", "margin", "ebitda_m"), ("D&A % of revenue", "da", "da_pct"), ("Capex % of revenue", "capex", "capex_pct"),
               ("Net working capital % of revenue", "nwc", "nwc_pct"), ("Cash tax rate on EBIT", "tax", "tax_pct")]
    for label, k, hk in drivers:
        asm.label(r, label, indent=1)
        for i in range(N_PROJ): asm.put(r, 3 + i, D[k][i], "pct")
        reg[f"drv_{k}"] = r
        asm.put(r, 8, None, "pct")   # the 3-year reference average is written once the Historicals rows are known
        asm.ws.cell(row=r, column=9, value=D["basis"].get(k, "")).font = Font(italic=True, size=9, color=GREY); r += 1
    r += 1; asm.header(r, 2, 9, "Discount rate"); r += 1
    scalar("Risk-free rate", D["rf"], "pct", "rf", D["rf_source"])
    scalar("Equity risk premium", D["erp"], "pct", "erp", D["basis"]["erp"])
    scalar("Size premium", D["size"], "pct", "size", D["basis"].get("size") or "judgment input")
    scalar("Pre-tax cost of debt", D["kd"], "pct", "kd", D["basis"]["kd"])
    scalar("Marginal tax rate", D["tax_marginal"], "pct", "tax_m", "for unlevering and relevering beta and the debt tax shield")
    scalar("Adjusted beta: weight on raw beta", 0.67, "factor", "beta_w", "Blume / Bloomberg adjustment: adjusted = weight x raw + (1 - weight) x 1.0")
    scalar("Beta source", D["beta_src"], "int", "beta_src", D["basis"]["beta_src"])
    scalar("Debt beta, high-yield issuer", D["debt_beta"], "beta", "debt_beta", D["basis"]["debt_beta"])
    scalar("High-yield threshold, debt / LTM EBITDA", D["hy_lev"], "x", "hy_lev", D["basis"]["hy_lev"])
    scalar("Target debt / total capitalization", D["dcap"], "pct", "dcap", D["basis"]["dcap"] + "; peer median shown on the WACC tab")
    scalar("WACC sensitivity step", D["wacc_step"], "pct", "wacc_step", "rows of the sensitivity grids; the selected range is midpoint ± one step")
    r += 1; asm.header(r, 2, 9, "Terminal value"); r += 1
    scalar("Perpetuity growth rate (midpoint)", D["g_mid"], "pct", "g_mid", "long-run nominal growth, judgment input")
    scalar("Perpetuity growth step", D["g_step"], "pct", "g_step", "selected range is midpoint ± one step")
    scalar("Exit multiple, EV / EBITDA (midpoint)", D["exit_mid"], "x", "exit_mid", D["basis"]["exit"] + "; the target's own multiple at the unaffected price is beside it, for reference")
    exit_ref_row = r - 1
    scalar("Exit multiple step", D["exit_step"], "x", "exit_step", "selected range is midpoint ± one step")
    scalar("Mid-year convention (1 = on, 0 = off)", D["midyear"], "flag", "midyear", "cash flows assumed to arrive mid-period")
    r += 1; asm.header(r, 2, 9, "Selected public companies"); r += 1
    scalar("Selected EV / LTM EBITDA, low", D["comps_lo"], "x", "comps_lo", D["basis"]["comps"])
    scalar("Selected EV / LTM EBITDA, high", D["comps_hi"], "x", "comps_hi", D["basis"]["comps"])
    scalar("Multiples above this are shown as NM", D["nm_cap"], "x", "nm_cap", "excluded from the statistics, as is any negative EBITDA")
    if D["prec_lo"] is not None:
        r += 1; asm.header(r, 2, 9, "Selected precedent transactions"); r += 1
        scalar("Selected transaction value / LTM EBITDA, low", D["prec_lo"], "x", "prec_lo", D["basis"]["prec"])
        scalar("Selected transaction value / LTM EBITDA, high", D["prec_hi"], "x", "prec_hi", D["basis"]["prec"])
    if D["px_med1y"]:
        r += 1; asm.header(r, 2, 9, "Illustrative future share price"); r += 1
        scalar("One-year median closing price", D["px_med1y"], "ps", "px_med1y", f"median of daily closes, 52 weeks to {P['date']}; sets the high (or low) EV / NTM EBITDA multiple")
    r += 1; asm.header(r, 2, 9, "Premiums paid"); r += 1
    scalar("Premium to unaffected price, low", D["prem_lo"], "pct", "prem_lo", D["basis"]["prem"])
    scalar("Premium to unaffected price, high", D["prem_hi"], "pct", "prem_hi", D["basis"]["prem"])
    r += 1; asm.header(r, 2, 9, "Leveraged buyout"); r += 1
    scalar("Total leverage, x LTM EBITDA", D["lbo_lev"], "x", "lbo_lev", D["basis"]["lbo"])
    scalar("Blended interest rate", D["lbo_rate"], "pct", "lbo_rate", "risk-free rate plus about 400 bp, judgment input")
    scalar("Exit multiple, EV / EBITDA", D["lbo_exit"], "x", "lbo_exit", D["basis"]["exit"])
    scalar("Target IRR, low", D["irr_lo"], "pct", "irr_lo", "sponsor return threshold, judgment input")
    scalar("Target IRR, high", D["irr_hi"], "pct", "irr_hi", "sponsor return threshold, judgment input")
    scalar("Transaction fees and expenses, % of EV", D["lbo_fees"], "pct", "lbo_fees", "judgment input")
    scalar("Holding period (years)", D["hold"], "int", "hold", f"equal to the {N_PROJ}-year projection period")
    asm.ws.freeze_panes = "C4"

    # ---------------- Historicals ----------------
    hs = Tab(wb, "Historicals", "Historical Financials (as reported, from SEC XBRL)", {"A": 2, "B": 40, **{L(3 + i): 12 for i in range(nA + 1)}, L(4 + nA): 80}); tabs["Historicals"] = hs
    hs.header(3, 2, 3 + nA + 1, "Fiscal year ended"); C_LTM = 3 + nA
    for i, row in enumerate(A): hs.put(4, 3 + i, row["fy"], "year", bold=True, align="center"); hs.put(5, 3 + i, datetime.date.fromisoformat(row["period_end"]), "date", align="center")
    hs.colhead(4, C_LTM, "LTM"); ltm_src = t["ltm"]["sources"].get("revenue", {})
    hs.ws.cell(row=5, column=C_LTM, value=ltm_src.get("ending") or "").alignment = Alignment(horizontal="center"); hs.ws.cell(row=5, column=C_LTM).font = Font(size=9, color=BLUE)
    hs.colhead(4, C_LTM + 1, "Source (XBRL tag, form, filed)"); LV = t["ltm"]["values"]
    hrows = {}; r = 6
    def raw(label, key, ltm_key=None, fmt="mm"):
        nonlocal r
        hs.label(r, label, indent=1)
        for i, row in enumerate(A):
            v = row.get(key)
            if v is not None: hs.put(r, 3 + i, round(v, 3), fmt)
        lk = ltm_key if ltm_key is not None else key
        if lk and LV.get(lk) is not None: hs.put(r, C_LTM, round(LV[lk], 3), fmt)
        s = A[-1].get("sources", {}).get(key) or {}
        hs.ws.cell(row=r, column=C_LTM + 1, value=f"{s.get('tag', '')} · {s.get('form', '')} filed {s.get('filed', '')}" if s else "").font = Font(size=8, color=GREY)
        hrows[key] = r; r += 1
    def calc(label, key, f, fmt="pct", cols=None, italic=True, bold=False):
        nonlocal r
        hs.label(r, label, indent=2 if italic else 1, italic=italic, bold=bold)
        for c in (cols or range(3, C_LTM + 1)):
            hs.put(r, c, f(c), fmt, italic=italic, bold=bold)
        hrows[key] = r; r += 1
    raw("Revenue", "revenue")
    calc("% growth", "rev_g", lambda c: f"=IFERROR({L(c)}{hrows['revenue']}/{L(c - 1)}{hrows['revenue']}-1,\"\")", cols=range(4, 3 + nA))
    raw("Operating income (EBIT)", "ebit"); raw("Depreciation and amortization", "da")
    parts = ["ebit", "da"]
    if case in ("ex_sbc", "management"): raw("Add: stock-based compensation", "sbc"); parts.append("sbc")
    if case == "management":
        M = t["management"]; src = M["source"]
        hs.label(r, "Management Adjusted EBITDA, as reported", indent=1, italic=True); hs.put(r, C_LTM, round(M["ltm_adj_ebitda"]["value"], 3), "mm", italic=True)
        hs.ws.cell(row=r, column=C_LTM + 1, value=f"earnings release · {src['form']} filed {src['filed']} · \"{M['ltm_adj_ebitda']['quote']}\"").font = Font(size=8, color=GREY)
        hrows["mgmt_adj"] = r; r += 1
        calc("Add: other management adjustments", "other_adj", lambda c: f"={L(c)}{hrows['mgmt_adj']}-" + "-".join(f"{L(c)}{hrows[k]}" for k in parts), fmt="mm", cols=[C_LTM], italic=False)
        hs.ws.cell(row=hrows["other_adj"], column=C_LTM + 1, value="transformation, M&A, non-cash and other items management adds back; LTM only (not in XBRL)").font = Font(size=8, color=GREY)
        parts.append("other_adj")
    label = {"reported": "EBITDA", "ex_sbc": "EBITDA (not burdened by SBC)", "management": "Adjusted EBITDA (management basis)"}[case]
    less_eq = lambda c: ""
    if SK:
        raw("Less: equity-method income, where included (valued separately)", "equity_income")
        hs.ws.cell(row=hrows["equity_income"], column=C_LTM + 1).value = ((hs.ws.cell(row=hrows["equity_income"], column=C_LTM + 1).value or "")
                                                                          + "  · deducted x the 1/0 input on Assumptions" + (" (LTM column only: the history is EBIT-based)" if case == "management" else ""))
        less_eq = lambda c: (f"-{reg['eq_in_ebitda']}*{L(c)}{hrows['equity_income']}" if (case != "management" or c == C_LTM) else "")
        label += ", excluding equity-method income"
    calc(label, "ebitda", lambda c: "=" + "+".join(f"{L(c)}{hrows[k]}" for k in parts) + less_eq(c), fmt="mm", italic=False, bold=True); hs.total(hrows["ebitda"], 3, C_LTM)
    calc("% margin", "ebitda_m", lambda c: f"=IFERROR({L(c)}{hrows['ebitda']}/{L(c)}{hrows['revenue']},\"\")")
    calc("D&A % of revenue", "da_pct", lambda c: f"=IFERROR({L(c)}{hrows['da']}/{L(c)}{hrows['revenue']},\"\")")
    raw("Capital expenditures", "capex")
    calc("% of revenue", "capex_pct", lambda c: f"=IFERROR({L(c)}{hrows['capex']}/{L(c)}{hrows['revenue']},\"\")")
    raw("Net working capital (ex. cash and debt)", "nwc", ltm_key="")
    calc("% of revenue", "nwc_pct", lambda c: f"=IFERROR({L(c)}{hrows['nwc']}/{L(c)}{hrows['revenue']},\"\")", cols=range(3, 3 + nA))
    raw("Interest expense", "interest"); raw("Pre-tax income", "pretax"); raw("Income tax expense", "tax")
    calc("Effective tax rate", "eff_tax", lambda c: f"=IFERROR({L(c)}{hrows['tax']}/{L(c)}{hrows['pretax']},\"\")")
    raw("Net income", "net_income")
    if "sbc" not in hrows: raw("Stock-based compensation", "sbc")
    hs.ws.cell(row=r + 1, column=2, value="LTM = latest fiscal year + current year-to-date - prior year-to-date, from the 10-Q; NWC is a fiscal-year-end balance.").font = Font(italic=True, size=9, color=GREY)
    hs.ws.freeze_panes = "C6"
    reg.update({"h_rev_ltm": hs.a(hrows["revenue"], C_LTM), "h_ebitda_ltm": hs.a(hrows["ebitda"], C_LTM), "h_ebit_ltm": hs.a(hrows["ebit"], C_LTM)})
    # patch the Assumptions 3-yr reference averages now the Historicals rows are known
    for label, k, hk in drivers:
        rr = reg[f"drv_{k}"]; key = {"growth": "rev_g", "margin": "ebitda_m", "da": "da_pct", "capex": "capex_pct", "nwc": "nwc_pct", "tax": "eff_tax"}[k]
        last = 2 + nA; first = max(3 if key != "rev_g" else 4, last - 2)
        asm.ws.cell(row=rr, column=8).value = f"=IFERROR(AVERAGE(Historicals!{L(first)}{hrows[key]}:{L(last)}{hrows[key]}),\"\")"; asm.ws.cell(row=rr, column=8).font = Font(color=GREEN, size=10)

    # ---------------- WACC ----------------
    wc = Tab(wb, "WACC", "Weighted Average Cost of Capital", {"A": 2, "B": 40, "C": 10, **{L(c): 11 for c in range(4, 13)}, "M": 48}); tabs["WACC"] = wc
    # filled after Comps so it can link market cap and debt
    # ---------------- Comps ----------------
    cp = Tab(wb, "Comps", "Selected Public Companies Analysis", {"A": 2, "B": 36, "C": 9, **{L(c): 11 for c in range(4, 19)}}); tabs["Comps"] = cp
    heads = ["Company", "Ticker", "Share price", "Shares (mm)", "Equity value", "Debt", "Cash", "NCI + pref. less equity inv.", "Enterprise value", "LTM revenue", "LTM EBIT", "LTM D&A", "LTM EBITDA",
             "EV / LTM revenue", "EV / LTM EBITDA", "EV / LTM EBIT", "EBITDA margin"]
    cp.header(4, 2, 18)
    for i, h in enumerate(heads): c = cp.ws.cell(row=4, column=2 + i, value=h); c.alignment = Alignment(horizontal="center" if i else "left", wrap_text=True)
    cp.ws.row_dimensions[4].height = 30
    r0 = 5
    for j, p in enumerate(peers):
        r = r0 + j; v = p["ltm"]["values"]; b = p["balance"]
        cp.ws.cell(row=r, column=2, value=p["name"]); cp.ws.cell(row=r, column=3, value=p["ticker"]).alignment = Alignment(horizontal="center")
        cp.put(r, 4, p["price"]["last"], "ps"); cp.put(r, 5, p["shares_out_mm"], "shares"); cp.put(r, 6, f"=D{r}*E{r}", "mm")
        cp.put(r, 7, round(b["debt"], 3), "mm"); cp.put(r, 8, round(b["cash"], 3), "mm"); cp.put(r, 9, round((b.get("nci") or 0) + (b.get("preferred") or 0) - (b.get("equity_investments") or 0), 3), "mm")
        cp.put(r, 10, f"=F{r}+G{r}-H{r}+I{r}", "mm"); cp.put(r, 11, round(v.get("revenue") or 0, 3), "mm"); cp.put(r, 12, round(v.get("ebit") or 0, 3), "mm"); cp.put(r, 13, round(v.get("da") or 0, 3), "mm")
        if case == "reported": cp.put(r, 14, f"=L{r}+M{r}", "mm")
        else: cp.put(r, 20, round(v.get("sbc") or 0, 3), "mm"); cp.put(r, 14, f"=L{r}+M{r}+T{r}", "mm")
        for c, den in ((15, "K"), (16, "N"), (17, "L")): cp.put(r, c, nm_mult(r, den, "Assumptions!" + reg['nm_cap'].split('!')[1]), "x", align="right")
        cp.put(r, 18, f"=IFERROR(N{r}/K{r},\"\")", "pct")
    if not peers:       # an empty row keeps every range below valid; its multiples show NM, so the statistics do too
        for c, den in ((15, "K"), (16, "N"), (17, "L")): cp.put(r0, c, nm_mult(r0, den, "Assumptions!" + reg['nm_cap'].split('!')[1]), "x", align="right")
    rN = r0 + max(len(peers), 1) - 1; r = rN + 1; cp.total(r, 2, 18)
    if case != "reported":
        cp.header(4, 20, 20); c = cp.ws.cell(row=4, column=20, value="LTM SBC (added back)"); c.alignment = Alignment(horizontal="center", wrap_text=True); cp.ws.column_dimensions["T"].width = 11
    stats = [("Maximum", "MAX({})"), ("75th percentile", "QUARTILE({},3)"), ("Median", "MEDIAN({})"), ("Mean", "AVERAGE({})"), ("25th percentile", "QUARTILE({},1)"), ("Minimum", "MIN({})")]
    srow = {}
    for name, f in stats:
        cp.label(r, name, bold=True)
        # NM when no peer has a numeric value in the column (MAX/MIN would show 0, QUARTILE/MEDIAN/AVERAGE would error)
        for c in (15, 16, 17, 18): rg = f"{L(c)}{r0}:{L(c)}{rN}"; cp.put(r, c, f"=IF(COUNT({rg})=0,\"NM\"," + f.format(rg) + ")", "x" if c < 18 else "pct", bold=True, align="right")
        srow[name] = r; r += 1
    r += 1; cp.label(r, f"{t['name']} at the unaffected price (for reference; not in the statistics)", italic=True); rt = r
    cp.ws.cell(row=r, column=3, value=t["ticker"]).alignment = Alignment(horizontal="center")
    cp.put(r, 4, f"={reg['px_unaff']}", "ps"); cp.put(r, 5, f"={reg['shares']}", "shares"); cp.put(r, 6, f"=D{r}*E{r}", "mm"); cp.put(r, 7, f"={reg['debt']}", "mm"); cp.put(r, 8, f"={reg['cash']}", "mm")
    cp.put(r, 9, f"={reg['nci']}+{reg['pref']}" + (f"-{reg['eq_inv']}" if SK else ""), "mm"); cp.put(r, 10, f"=F{r}+G{r}-H{r}+I{r}", "mm"); cp.put(r, 11, f"={reg['h_rev_ltm']}", "mm"); cp.put(r, 12, f"={reg['h_ebit_ltm']}", "mm")
    cp.put(r, 13, f"=Historicals!{L(C_LTM)}{hrows['da']}", "mm"); cp.put(r, 14, f"={reg['h_ebitda_ltm']}", "mm")
    for c, den in ((15, "K"), (16, "N"), (17, "L")): cp.put(r, c, f"=IFERROR(J{r}/{den}{r},\"NM\")", "x")
    cp.put(r, 18, f"=IFERROR(N{r}/K{r},\"\")", "pct")
    r += 3; cp.header(r, 2, 6, "Implied value per share"); r += 1
    cp.colhead(r, 4, "Low"); cp.colhead(r, 5, "High"); r += 1
    cp.label(r, "Selected EV / LTM EBITDA multiple", indent=1); cp.put(r, 4, f"={reg['comps_lo']}", "x"); cp.put(r, 5, f"={reg['comps_hi']}", "x"); rm = r; r += 1
    cp.label(r, "Target LTM EBITDA", indent=1); cp.put(r, 4, f"={reg['h_ebitda_ltm']}", "mm"); cp.put(r, 5, f"={reg['h_ebitda_ltm']}", "mm"); re_ = r; r += 1
    cp.label(r, "Implied enterprise value", indent=1); cp.put(r, 4, f"=D{rm}*D{re_}", "mm"); cp.put(r, 5, f"=E{rm}*E{re_}", "mm"); rev_ = r; r += 1
    # net adjustments are defined on the DCF tab; filled once that address exists
    cp.label(r, "Less: net debt, NCI and preferred" + ("; plus equity-method investments" if SK else ""), indent=1); radj = r; r += 1
    cp.label(r, "Implied equity value", indent=1); cp.put(r, 4, f"=D{rev_}+D{radj}", "mm"); cp.put(r, 5, f"=E{rev_}+E{radj}", "mm"); req = r; cp.total(r, 4, 5); r += 1
    cp.label(r, "Implied value per share", bold=True); reg["comps_ps_lo"] = cp.put(r, 4, f"=D{req}/{reg['shares']}", "ps", bold=True); reg["comps_ps_hi"] = cp.put(r, 5, f"=E{req}/{reg['shares']}", "ps", bold=True)
    reg.update({"comps_median_ebitda": cp.a(srow["Median"], 16), "comps_q1_ebitda": cp.a(srow["25th percentile"], 16), "comps_q3_ebitda": cp.a(srow["75th percentile"], 16),
                "comps_median_rev": cp.a(srow["Median"], 15), "tgt_ev_ltm_ebitda_unaff": cp.a(rt, 16)})
    cp.ws.cell(row=r + 2, column=2, value=f"Peers: {co['peer_basis']}. Balance sheets as of each company's latest 10-Q or 10-K; prices as of {co['as_of']}.").font = Font(italic=True, size=9, color=GREY)
    cp.ws.freeze_panes = "C5"
    cell = asm.ws.cell(row=exit_ref_row, column=4, value=f"=Comps!$P${rt}"); cell.font = Font(color=GREEN, size=10, italic=True); cell.number_format = FMT["x"]
    cell = asm.ws.cell(row=exit_ref_row, column=5, value=f"=Comps!$P${srow['Median']}"); cell.font = Font(color=GREEN, size=10, italic=True); cell.number_format = FMT["x"]
    asm.ws.cell(row=exit_ref_row - 1, column=4, value="target").font = Font(italic=True, size=8, color=GREY); asm.ws.cell(row=exit_ref_row - 1, column=5, value="peer median").font = Font(italic=True, size=8, color=GREY)
    reg["comps_table"] = f"Comps!B{r0}:R{rN}"; reg["comps_stats"] = f"Comps!B{srow['Maximum']}:R{srow['Minimum']}"; reg["comps_target_row"] = f"Comps!B{rt}:R{rt}"

    # ---------------- WACC (now that Comps exists) ----------------
    wc.header(4, 2, 13, "Peer betas"); heads = ["Company", "Ticker", "Raw beta", "Adjusted beta", "Equity value", "Debt", "Debt / equity", "Debt / total cap.", "High yield (1 = yes)", "Debt beta", "Unlevered beta", "Beta basis"]
    for i, h in enumerate(heads): c = wc.ws.cell(row=4, column=2 + i, value=h); c.alignment = Alignment(horizontal="center" if i else "left", wrap_text=True)
    wc.ws.row_dimensions[4].height = 30
    tm = reg["tax_m"]
    def beta_row(r, cr, pr):
        """Raw and adjusted beta typed; capital structure linked from Comps; debt beta for a high-yield issuer; unlevered with it."""
        if pr.get("beta_raw") is not None: wc.put(r, 4, pr["beta_raw"], "beta")
        if pr.get("beta_raw") is not None: wc.put(r, 5, f"={reg['beta_w']}*D{r}+(1-{reg['beta_w']})", "beta")      # Blume / Bloomberg adjustment toward 1.0
        wc.put(r, 6, f"=Comps!F{cr}", "mm"); wc.put(r, 7, f"=Comps!G{cr}", "mm"); wc.put(r, 8, f"=IFERROR(G{r}/F{r},\"\")", "pct"); wc.put(r, 9, f"=IFERROR(G{r}/(F{r}+G{r}),\"\")", "pct")
        wc.put(r, 10, f"=IF(G{r}<=0,0,IF(Comps!N{cr}<=0,1,IF(G{r}/Comps!N{cr}>{reg['hy_lev']},1,0)))", "int", align="center")
        wc.put(r, 11, f"=J{r}*{reg['debt_beta']}", "beta")
        wc.put(r, 12, f"=IFERROR((E{r}+K{r}*(1-{tm})*H{r})/(1+(1-{tm})*H{r}),\"\")", "beta")
        wc.ws.cell(row=r, column=13, value=pr.get("beta_basis", "")).font = Font(size=8, color=GREY)
    for j, p in enumerate(peers):
        r = 5 + j; cr = r0 + j
        wc.put(r, 2, f"=Comps!B{cr}"); wc.put(r, 3, f"=Comps!C{cr}", align="center"); beta_row(r, cr, p["price"])
    wN = 5 + max(len(peers), 1) - 1; r = wN + 1; wc.total(r, 2, 12)
    wc.label(r, "Median", bold=True)
    for c in (4, 5, 9, 12): wc.put(r, c, f"=IFERROR(MEDIAN({L(c)}5:{L(c)}{wN}),\"\")", "pct" if c == 9 else "beta", bold=True)
    wmed = r; r += 1
    wc.label(r, "Mean", bold=True)
    for c in (4, 5, 9, 12): wc.put(r, c, f"=IFERROR(AVERAGE({L(c)}5:{L(c)}{wN}),\"\")", "pct" if c == 9 else "beta")
    r += 1
    wc.label(r, f"{t['name']} (own beta, at the unaffected price)", italic=True); wc.put(r, 3, t["ticker"], align="center"); beta_row(r, rt, t["price"]); wt = r; r += 2
    wc.header(r, 2, 4, "Cost of capital"); r += 1
    def wl(label, f, fmt, key=None, bold=False, note=""):
        nonlocal r
        wc.label(r, label, indent=0 if bold else 1, bold=bold); addr = wc.put(r, 4, f, fmt, bold=bold)
        if note: wc.ws.cell(row=r, column=5, value=note).font = Font(italic=True, size=9, color=GREY)
        if key: reg[key] = addr
        r += 1; return wc.loc(r - 1, 4)
    a_med = wl("Unlevered beta, peer median", f"=L{wmed}", "beta", "beta_u_peers")
    a_own = wl(f"Unlevered beta, {t['name']}", f"=L{wt}", "beta", "beta_u_own", note="for reference unless the beta source on Assumptions is 2")
    a_bu = wl("Unlevered beta (selected)", f"=CHOOSE({reg['beta_src']},{a_med},{a_own})", "beta", "beta_u", note="beta source on Assumptions: 1 = peer median, 2 = the target's own")
    a_dc = wl("Target debt / total capitalization", f"={reg['dcap']}", "pct", None, note="Assumptions tab; peer median shown above")
    a_de = wl("Implied debt / equity", f"={a_dc}/(1-{a_dc})", "pct")
    a_bd = wl("Target debt beta", f"=K{wt}", "beta", None, note="the target's own high-yield test above")
    a_bl = wl("Relevered beta", f"={a_bu}*(1+(1-{reg['tax_m']})*{a_de})-{a_bd}*(1-{reg['tax_m']})*{a_de}", "beta", "beta_l", note="Hamada with debt beta: βL = βU × (1 + (1 - t) × D/E) - βD × (1 - t) × D/E")
    a_rf = wl("Risk-free rate", f"={reg['rf']}", "pct"); a_erp = wl("Equity risk premium", f"={reg['erp']}", "pct"); a_sz = wl("Size premium", f"={reg['size']}", "pct")
    a_ke = wl("Cost of equity", f"={a_rf}+{a_bl}*{a_erp}+{a_sz}", "pct", "ke", bold=True, note="CAPM: rf + β × ERP + size premium")
    a_kd = wl("Pre-tax cost of debt", f"={reg['kd']}", "pct"); a_kdat = wl("After-tax cost of debt", f"={a_kd}*(1-{reg['tax_m']})", "pct", "kd_at")
    wc.total(r, 4, 4)
    wl("WACC", f"=(1-{a_dc})*{a_ke}+{a_dc}*{a_kdat}", "pct", "wacc", bold=True)
    # how the pre-tax cost of debt was chosen: the implied rating, the market yields by rating, and the book rate beside them
    cr = D.get("credit"); r += 1
    wc.header(r, 2, 4, "Cost of debt: implied rating and market yields (reference)"); r += 1
    if cr:
        a_ce = wl("Credit EBITDA", round(cr["ebitda"], 3), "mm", note=cr["ebitda_basis"] + " (rating agencies treat stock compensation as a cost)")
        wl("Total debt / credit EBITDA", f"=IFERROR({reg['debt']}/{a_ce},\"\")", "x", "credit_lev")
        wl("Credit EBITDA / LTM interest expense", f"=IFERROR({a_ce}/Historicals!{L(C_LTM)}{hrows['interest']},\"\")", "x", "credit_cov", note="below 1.5x implies CCC")
        wc.label(r, "Business risk (from scale)", indent=1); wc.ws.cell(row=r, column=4, value=cr["biz"]).alignment = Alignment(horizontal="right")
        wc.ws.cell(row=r, column=5, value=f"LTM revenue ${cr['revenue']:,.0f}mm: satisfactory at $5bn and above, fair at $1bn-5bn, weak below $1bn").font = Font(italic=True, size=9, color=GREY); r += 1
        wc.label(r, "Implied rating", indent=1, bold=True); wc.ws.cell(row=r, column=4, value=cr["rating"]).alignment = Alignment(horizontal="right")
        wc.ws.cell(row=r, column=5, value="S&P anchor matrix (business x financial risk), at the bucket level; debt / EBITDA steps 1.5x, 2x, 3x, 4x, 5x").font = Font(italic=True, size=9, color=GREY); r += 1
        for g_ in cr["grid"]:
            wl(f"ICE BofA {g_['rating']} effective yield", g_["yield"], "pct", note=f"FRED {g_['series']}, {g_['date']}" + ("  <- implied rating" if g_["rating"] == cr["rating"] else ""))
    wl("LTM interest expense / total debt (book rate)", f"=IFERROR(Historicals!{L(C_LTM)}{hrows['interest']}/{reg['debt']},\"\")", "pct", "kd_book",
       note="what the existing debt costs after hedges and older coupons; a valuation uses the cost of new debt")
    wc.ws.freeze_panes = "C5"

    # ---------------- DCF ----------------
    dc = Tab(wb, "DCF", "Discounted Cash Flow Analysis", {"A": 2, "B": 40, **{L(c): 12 for c in range(3, 9)}, "I": 4, "J": 40}); tabs["DCF"] = dc
    C0 = 3; cols = list(range(C0 + 1, C0 + 1 + N_PROJ)); last = cols[-1]
    dc.header(3, 2, last, "Fiscal year"); dc.put(4, C0, f"=Historicals!{L(2 + nA)}4", "year", bold=True, align="center")
    for i, c in enumerate(cols): dc.put(4, c, f"=Assumptions!{L(3 + i)}{reg['proj_year_row']}", "yearE", bold=True, align="center")
    dc.label(5, "Period ending", italic=True); dc.put(5, C0, f"=Historicals!{L(2 + nA)}5", "date", align="center")
    for c in cols: dc.put(5, c, f"=EDATE({L(c - 1)}5,12)", "date", align="center")
    R = {}; r = 6
    def line(key, label, f0, f, fmt="mm", bold=False, italic=False, indent=1):
        nonlocal r
        dc.label(r, label, bold=bold, italic=italic, indent=indent)
        if f0 is not None: dc.put(r, C0, f0, fmt, bold=bold, italic=italic)
        for i, c in enumerate(cols): dc.put(r, c, f(i, c), fmt, bold=bold, italic=italic)
        R[key] = r; r += 1
    hcol = L(2 + nA); dr = lambda k, i: f"Assumptions!{L(3 + i)}{reg['drv_' + k]}"
    line("rev", "Revenue", f"=Historicals!{hcol}{hrows['revenue']}", lambda i, c: f"={L(c - 1)}{R['rev'] if 'rev' in R else r}*(1+{L(c)}{r + 1})", bold=True, indent=0)
    line("g", "% growth", None, lambda i, c: f"={dr('growth', i)}", "pct", italic=True, indent=2)
    line("ebitda", "EBITDA", f"=Historicals!{hcol}{hrows['ebitda']}", lambda i, c: f"={L(c)}{R['rev']}*{L(c)}{r + 1}", bold=True, indent=0)
    line("m", "% margin", None, lambda i, c: f"={dr('margin', i)}", "pct", italic=True, indent=2)
    line("da", "Less: depreciation and amortization", f"=-Historicals!{hcol}{hrows['da']}", lambda i, c: f"=-{L(c)}{R['rev']}*{dr('da', i)}")
    line("ebit", "EBIT", f"={L(C0)}{R['ebitda']}+{L(C0)}{R['da']}", lambda i, c: f"={L(c)}{R['ebitda']}+{L(c)}{R['da']}", bold=True, indent=0); dc.total(R["ebit"], C0, last)
    line("tax", "Less: taxes on EBIT", None, lambda i, c: f"=-{L(c)}{R['ebit']}*{dr('tax', i)}")
    line("nopat", "NOPAT", None, lambda i, c: f"={L(c)}{R['ebit']}+{L(c)}{R['tax']}", bold=True, indent=0); dc.total(R["nopat"], C0 + 1, last)
    line("addda", "Plus: depreciation and amortization", None, lambda i, c: f"=-{L(c)}{R['da']}")
    line("capex", "Less: capital expenditures", f"=-Historicals!{hcol}{hrows['capex']}", lambda i, c: f"=-{L(c)}{R['rev']}*{dr('capex', i)}")
    line("nwc", "Net working capital (memo)", f"=Historicals!{hcol}{hrows['nwc']}", lambda i, c: f"={L(c)}{R['rev']}*{dr('nwc', i)}", italic=True, indent=2)
    line("dnwc", "Less: increase in net working capital", None, lambda i, c: f"=-({L(c)}{R['nwc']}-{L(c - 1)}{R['nwc']})")
    line("ufcf", "Unlevered free cash flow", None, lambda i, c: f"={L(c)}{R['nopat']}+{L(c)}{R['addda']}+{L(c)}{R['capex']}+{L(c)}{R['dnwc']}", bold=True, indent=0); dc.total(R["ufcf"], C0 + 1, last)
    r += 1
    line("frac", "Fraction of year after the valuation date", None, lambda i, c: f"=MAX(0,MIN(1,({L(c)}5-{reg['val_date']})/365))", "factor", italic=True)
    line("ufcf_p", "Unlevered free cash flow in period", None, lambda i, c: f"={L(c)}{R['ufcf']}*{L(c)}{R['frac']}")
    line("per", "Discount period (years)", None, lambda i, c: f"=SUM(${L(cols[0])}${R['frac']}:{L(c)}{R['frac']})-{reg['midyear']}*{L(c)}{R['frac']}/2", "factor", italic=True)
    line("df", "Discount factor", None, lambda i, c: f"=1/(1+{reg['wacc']})^{L(c)}{R['per']}", "factor", italic=True)
    line("pv", "Present value of unlevered free cash flow", None, lambda i, c: f"={L(c)}{R['ufcf_p']}*{L(c)}{R['df']}", bold=True, indent=0)
    r += 1; dc.header(r, 2, 5, "Valuation at the midpoint assumptions"); r += 1
    dc.colhead(r, 4, "Perpetuity growth"); dc.colhead(r, 5, "Exit multiple"); dc.ws.row_dimensions[r].height = 28; r += 1
    LC = L(last); rng = lambda k: f"{L(cols[0])}{R[k]}:{LC}{R[k]}"
    def two(label, f_perp, f_exit, fmt, key=None, bold=False, note=None):
        nonlocal r
        dc.label(r, label, bold=bold, indent=0 if bold else 1)
        if f_perp is not None: a1 = dc.put(r, 4, f_perp, fmt, bold=bold)
        if f_exit is not None: a2 = dc.put(r, 5, f_exit, fmt, bold=bold)
        if note: dc.ws.cell(row=r, column=10, value=note).font = Font(italic=True, size=9, color=GREY)
        if key:
            if f_perp is not None: reg[key + "_perp"] = dc.a(r, 4)
            if f_exit is not None: reg[key + "_exit"] = dc.a(r, 5)
        r += 1; return r - 1
    rw = two("WACC", f"={reg['wacc']}", f"={reg['wacc']}", "pct", "wacc_dcf")
    rg = two("Perpetuity growth rate / exit multiple", f"={reg['g_mid']}", f"={reg['exit_mid']}", "pct")
    dc.ws.cell(row=rg, column=5).number_format = FMT["x"]
    rs = two("Sum of PV of unlevered free cash flow", f"=SUM({rng('pv')})", f"=SUM({rng('pv')})", "mm")
    rn = two("Terminal value discount period (years)", f"=SUM({rng('frac')})", f"=SUM({rng('frac')})", "factor", note="end of the final projection year")
    rtv = two("Terminal value", f"={LC}{R['ufcf']}*(1+D{rg})/(D{rw}-D{rg})", f"={LC}{R['ebitda']}*E{rg}", "mm", "tv", note="perpetuity: final-year UFCF × (1 + g) / (WACC - g); exit: final-year EBITDA × multiple")
    rpv = two("PV of terminal value", f"=D{rtv}/(1+D{rw})^D{rn}", f"=E{rtv}/(1+E{rw})^E{rn}", "mm")
    rev = two("Enterprise value", f"=D{rs}+D{rpv}", f"=E{rs}+E{rpv}", "mm", "ev", bold=True); dc.total(rev, 4, 5)
    two("PV of terminal value % of enterprise value", f"=D{rpv}/D{rev}", f"=E{rpv}/E{rev}", "pct", "tv_share")
    two("Implied exit multiple / implied perpetuity growth", f"=D{rtv}/{LC}{R['ebitda']}", f"=(E{rtv}*E{rw}-{LC}{R['ufcf']})/(E{rtv}+{LC}{R['ufcf']})", "x", "implied", note="cross-check of each method against the other")
    dc.ws.cell(row=r - 1, column=5).number_format = FMT["pct"]
    r += 1
    rd = two("Less: total debt", f"=-{reg['debt']}", f"=-{reg['debt']}", "mm"); rc = two("Plus: cash and short-term investments", f"={reg['cash']}", f"={reg['cash']}", "mm")
    if SK: two("Plus: equity-method investments (sum of the parts)", f"={reg['eq_inv']}", f"={reg['eq_inv']}", "mm", note="carrying value (Assumptions); its income is kept out of EBITDA")
    rnci = two("Less: noncontrolling interests and preferred", f"=-({reg['nci']}+{reg['pref']})", f"=-({reg['nci']}+{reg['pref']})", "mm")
    radj_d = two("Net adjustments", f"=SUM(D{rd}:D{rnci})", f"=SUM(E{rd}:E{rnci})", "mm", bold=True); dc.total(radj_d, 4, 5); reg["net_adj"] = dc.a(radj_d, 4)
    req_d = two("Equity value", f"=D{rev}+D{radj_d}", f"=E{rev}+E{radj_d}", "mm", "equity", bold=True)
    two("Implied value per share", f"=D{req_d}/{reg['shares']}", f"=E{req_d}/{reg['shares']}", "ps", "dcf_ps_mid", bold=True)
    r += 1; dc.header(r, 2, 5, "Reverse DCF: what the unaffected price implies (at the midpoint WACC)"); r += 1
    def one(label, f, fmt, key, bold=False, note=None):
        nonlocal r
        dc.label(r, label, bold=bold, indent=0 if bold else 1); reg[key] = dc.put(r, 4, f, fmt, bold=bold)
        if note: dc.ws.cell(row=r, column=10, value=note).font = Font(italic=True, size=9, color=GREY)
        r += 1; return r - 1
    ru = one("Enterprise value at the unaffected price", f"={reg['px_unaff']}*{reg['shares']}-D{radj_d}", "mm", "rdcf_ev")
    rpt = one("Less: PV of projected unlevered free cash flow", f"=-D{rs}", "mm", "rdcf_pvcf")
    rtt = one("Terminal value the price requires", f"=(D{ru}+D{rpt})*(1+D{rw})^D{rn}", "mm", "rdcf_tv", note="undiscounted, at the end of the final projection year")
    one("Implied perpetuity growth rate", f"=(D{rtt}*D{rw}-{LC}{R['ufcf']})/(D{rtt}+{LC}{R['ufcf']})", "pct", "rdcf_g", bold=True, note="compare with the perpetuity growth rate assumed; a gap means the projections and the market disagree")
    one("Implied exit multiple (EV / final-year EBITDA)", f"=D{rtt}/{LC}{R['ebitda']}", "x", "rdcf_x", bold=True, note="compare with the exit multiple assumed")
    dc.ws.freeze_panes = "C6"
    reg.update({k: dc.a(R[k], last) for k in ("ufcf", "ebitda")}); reg["ufcf_N"], reg["ebitda_N"] = reg.pop("ufcf"), reg.pop("ebitda")
    reg["ebitda_fy1"] = dc.a(R["ebitda"], cols[0]); reg["tv_period"] = dc.a(rn, 4)
    reg["dcf_years"] = f"DCF!{L(C0)}4:{LC}4"
    for k in ("g", "m", "ebit", "tax", "capex", "dnwc", "addda", "ufcf_p", "per", "df"): reg[f"row_{k}"] = f"DCF!{L(C0)}{R[k]}:{LC}{R[k]}"
    for k in ("rev", "ebitda", "ufcf", "pv"): reg[f"row_{k}"] = f"DCF!{L(C0)}{R[k]}:{LC}{R[k]}"
    # fill the Comps net adjustments now that the DCF address exists
    for c in (4, 5): cell = cp.ws.cell(row=radj, column=c, value=f"={reg['net_adj']}"); cell.font = Font(color=GREEN, size=10); cell.number_format = FMT["mm"]

    # ---------------- LBO ----------------
    lb = Tab(wb, "LBO", "Leveraged Buyout Analysis (sponsor ability to pay)", {"A": 2, "B": 44, **{L(c): 12 for c in range(3, 9)}, "J": 50}); tabs["LBO"] = lb
    r = 4; lb.header(r, 2, 4, "Financing"); r += 1
    def ll(label, f, fmt, key=None, bold=False, note="", col=3):
        nonlocal r
        lb.label(r, label, bold=bold, indent=0 if bold else 1); addr = lb.put(r, col, f, fmt, bold=bold)
        if note: lb.ws.cell(row=r, column=10, value=note).font = Font(italic=True, size=9, color=GREY)
        if key: reg[key] = addr
        r += 1; return lb.loc(r - 1, col)
    l_eb = ll("LTM EBITDA", f"={reg['h_ebitda_ltm']}", "mm"); l_lev = ll("Total leverage (x LTM EBITDA)", f"={reg['lbo_lev']}", "x")
    l_debt = ll("New debt raised", f"={l_eb}*{l_lev}", "mm", bold=True); l_rate = ll("Blended interest rate", f"={reg['lbo_rate']}", "pct")
    l_tax = ll("Tax rate", f"={reg['tax_m']}", "pct"); l_exit = ll("Exit multiple (EV / EBITDA)", f"={reg['lbo_exit']}", "x"); l_hold = ll("Holding period (years)", f"={reg['hold']}", "int")
    l_fee = ll("Fees and expenses (% of EV)", f"={reg['lbo_fees']}", "pct")
    r += 1; lb.header(r, 2, 8, "Cash flow available for debt paydown"); r += 1
    for i, c in enumerate(cols): lb.put(r, c, f"=DCF!{L(c)}4", "yearE", bold=True, align="center")
    r += 1; LR = {}
    def lline(key, label, f, fmt="mm", bold=False):
        nonlocal r
        lb.label(r, label, bold=bold, indent=0 if bold else 1)
        for i, c in enumerate(cols): lb.put(r, c, f(i, c), fmt, bold=bold)
        LR[key] = r; r += 1
    lline("ebitda", "EBITDA", lambda i, c: f"=DCF!{L(c)}{R['ebitda']}")
    lline("ufcf", "Unlevered free cash flow (full year)", lambda i, c: f"=DCF!{L(c)}{R['ufcf']}")
    lline("int", "Less: after-tax interest", lambda i, c: f"=-{l_debt}*{l_rate}*(1-{l_tax})")
    lline("lfcf", "Levered free cash flow", lambda i, c: f"={L(c)}{LR['ufcf']}+{L(c)}{LR['int']}", bold=True); lb.total(LR["lfcf"], cols[0], last)
    lline("cum", "Cumulative debt paydown", lambda i, c: f"=SUM(${L(cols[0])}${LR['lfcf']}:{L(c)}{LR['lfcf']})")
    lb.ws.cell(row=r, column=2, value="Interest is charged on the opening debt balance throughout (no paydown credit), which is conservative and avoids a circular reference.").font = Font(italic=True, size=9, color=GREY); r += 2
    lb.header(r, 2, 5, "Exit and implied entry price"); r += 1
    lb.colhead(r, 4, "Low IRR"); lb.colhead(r, 5, "High IRR"); r += 1
    def l2(label, f1, f2, fmt, key=None, bold=False):
        nonlocal r
        lb.label(r, label, bold=bold, indent=0 if bold else 1); lb.put(r, 4, f1, fmt, bold=bold); lb.put(r, 5, f2, fmt, bold=bold)
        if key: reg[key + "_a"] = lb.a(r, 4); reg[key + "_b"] = lb.a(r, 5)
        r += 1; return r - 1
    ri = l2("Target IRR", f"={reg['irr_lo']}", f"={reg['irr_hi']}", "pct")
    rx = l2("Exit enterprise value", f"={LC}{LR['ebitda']}*{l_exit}", f"={LC}{LR['ebitda']}*{l_exit}", "mm")
    rxd = l2("Less: debt outstanding at exit", f"=-({l_debt}-{LC}{LR['cum']})", f"=-({l_debt}-{LC}{LR['cum']})", "mm")
    rxe = l2("Exit equity value", f"=D{rx}+D{rxd}", f"=E{rx}+E{rxd}", "mm", bold=True)
    ree = l2("Sponsor equity at entry (discounted at the IRR)", f"=D{rxe}/(1+D{ri})^{l_hold}", f"=E{rxe}/(1+E{ri})^{l_hold}", "mm")
    rev2 = l2("Implied entry enterprise value", f"=(D{ree}+{l_debt})/(1+{l_fee})", f"=(E{ree}+{l_debt})/(1+{l_fee})", "mm", bold=True)
    l2("Implied EV / LTM EBITDA", f"=D{rev2}/{l_eb}", f"=E{rev2}/{l_eb}", "x", "lbo_mult")
    rq = l2("Implied equity value", f"=D{rev2}+{reg['net_adj']}", f"=E{rev2}+{reg['net_adj']}", "mm")
    l2("Implied value per share", f"=D{rq}/{reg['shares']}", f"=E{rq}/{reg['shares']}", "ps", "lbo_ps", bold=True)
    reg["lbo_ps_hi"], reg["lbo_ps_lo"] = reg.pop("lbo_ps_a"), reg.pop("lbo_ps_b")     # the low IRR gives the high price
    reg["lbo_debt"] = f"LBO!${l_debt[0]}${l_debt[1:]}"

    # ---------------- Precedents ----------------
    deals = [d for d in (co.get("precedents") or []) if d.get("ltm", {}).get("values", {}).get("ebit") is not None]
    if D["prec_lo"] is not None and deals:
        pr = Tab(wb, "Precedents", "Selected Precedent Transactions Analysis", {"A": 2, "B": 11, "C": 30, "D": 26, **{L(c): 11 for c in range(5, 21)}, "U": 60}); tabs["Precedents"] = pr
        heads = ["Announced", "Target", "Acquirer", "Price per share", "Shares (mm)", "Equity value", "Debt", "Cash", "NCI + pref.", "Transaction value", "LTM revenue", "LTM EBIT",
                 "LTM D&A", "Impairment and restructuring", "LTM SBC" if case != "reported" else "LTM SBC (memo)", "LTM EBITDA", "TV / LTM revenue", "TV / LTM EBITDA", "Source"]
        pr.header(4, 2, 21)
        for i, h in enumerate(heads): c = pr.ws.cell(row=4, column=2 + i, value=h); c.alignment = Alignment(horizontal="center" if i > 2 else "left", wrap_text=True)
        pr.ws.row_dimensions[4].height = 42; p0 = 5
        for j, d in enumerate(deals):
            r = p0 + j; v = d["ltm"]["values"]; b = d["balance"]; s_ = d["source"]
            pr.put(r, 2, datetime.date.fromisoformat(d["announced"]), "mmm yy", align="center"); pr.ws.cell(row=r, column=3, value=d["target"]); pr.ws.cell(row=r, column=4, value=d.get("acquirer") or "–")
            pr.put(r, 5, d["offer_price"], "ps"); pr.put(r, 6, round(d["shares_out_mm"], 3), "shares"); pr.put(r, 7, f"=E{r}*F{r}", "mm")
            pr.put(r, 8, round(b.get("debt") or 0, 3), "mm"); pr.put(r, 9, round(b.get("cash") or 0, 3), "mm"); pr.put(r, 10, round((b.get("nci") or 0) + (b.get("preferred") or 0), 3), "mm")
            pr.put(r, 11, f"=G{r}+H{r}-I{r}+J{r}", "mm"); pr.put(r, 12, round(v.get("revenue") or 0, 3), "mm"); pr.put(r, 13, round(v.get("ebit") or 0, 3), "mm"); pr.put(r, 14, round(v.get("da") or 0, 3), "mm")
            pr.put(r, 15, round((v.get("impairment") or 0) + (v.get("restructuring") or 0), 3), "mm"); pr.put(r, 16, round(v.get("sbc") or 0, 3), "mm")
            pr.put(r, 17, f"=M{r}+N{r}+O{r}" + (f"+P{r}" if case != "reported" else ""), "mm")
            for c, den in ((18, "L"), (19, "Q")): pr.put(r, c, f"=IF({den}{r}<=0,\"NM\",IF(K{r}/{den}{r}>Assumptions!{reg['nm_cap'].split('!')[1]},\"NM\",K{r}/{den}{r}))", "x", align="right")   # nested IFs: LibreOffice evaluates every OR argument
            pr.ws.cell(row=r, column=21, value=f"{s_['form']} filed {s_['filed']} ({s_['acc']}): \"{d['quote'][:150]}\"; consideration {d['consideration']}; announced {d['announced']} ({d['announced_basis']})"
                       + ("; named by the user" if d.get("named_by_user") else "")).font = Font(size=8, color=GREY)
        pN = p0 + len(deals) - 1; r = pN + 1; pr.total(r, 2, 19); prow = {}
        for name, f in stats:
            pr.label(r, name, c=3, bold=True)
            for c in (18, 19): pr.put(r, c, "=IFERROR(" + f.format(f"{L(c)}{p0}:{L(c)}{pN}") + ",\"NM\")", "x", bold=True)
            prow[name] = r; r += 1
        r += 2; pr.header(r, 3, 6, "Implied value per share"); r += 1
        pr.colhead(r, 5, "Low"); pr.colhead(r, 6, "High"); r += 1
        pr.label(r, "Selected transaction value / LTM EBITDA", c=3); pr.put(r, 5, f"={reg['prec_lo']}", "x"); pr.put(r, 6, f"={reg['prec_hi']}", "x"); rm_ = r; r += 1
        pr.label(r, f"{t['name']} LTM EBITDA", c=3); pr.put(r, 5, f"={reg['h_ebitda_ltm']}", "mm"); pr.put(r, 6, f"={reg['h_ebitda_ltm']}", "mm"); re2 = r; r += 1
        pr.label(r, "Implied enterprise value", c=3); pr.put(r, 5, f"=E{rm_}*E{re2}", "mm"); pr.put(r, 6, f"=F{rm_}*F{re2}", "mm"); rv2 = r; r += 1
        pr.label(r, "Less: net debt, NCI and preferred" + ("; plus equity-method investments" if SK else ""), c=3); pr.put(r, 5, f"={reg['net_adj']}", "mm"); pr.put(r, 6, f"={reg['net_adj']}", "mm"); ra2 = r; r += 1
        pr.label(r, "Implied equity value", c=3); pr.put(r, 5, f"=E{rv2}+E{ra2}", "mm"); pr.put(r, 6, f"=F{rv2}+F{ra2}", "mm"); rq2 = r; pr.total(r, 5, 6); r += 1
        pr.label(r, "Implied value per share", c=3, bold=True); reg["prec_ps_lo"] = pr.put(r, 5, f"=E{rq2}/{reg['shares']}", "ps", bold=True); reg["prec_ps_hi"] = pr.put(r, 6, f"=F{rq2}/{reg['shares']}", "ps", bold=True); r += 2
        pr.ws.cell(row=r, column=2, value=f"Deals: {co.get('precedent_basis', '')}. Transaction value = price per share x cover-page shares + debt - cash + NCI and preferred, from the target's last balance sheet filed before the announcement. "
                   "LTM EBITDA = EBIT + D&A + impairment and restructuring charges" + (" + stock-based compensation" if case != "reported" else "") + ", from XBRL as filed before the announcement; not the adjusted EBITDA each acquirer saw.").font = Font(italic=True, size=9, color=GREY)
        pr.ws.freeze_panes = "E5"
        reg.update({"prec_table": f"Precedents!B{p0}:T{pN}", "prec_stats": f"Precedents!C{prow['Maximum']}:S{prow['Minimum']}", "prec_median": pr.a(prow["Median"], 19),
                    "prec_q1": pr.a(prow["25th percentile"], 19), "prec_q3": pr.a(prow["75th percentile"], 19)})

    # ---------------- Illustrative future share price ----------------
    if D["px_med1y"]:
        fp = Tab(wb, "FuturePrice", "Illustrative Future Share Price Analysis (present value)", {"A": 2, "B": 48, **{L(c): 13 for c in range(3, 8)}, "H": 60}); tabs["FuturePrice"] = fp
        c1, c2 = L(cols[0]), L(cols[1]); r = 4; fp.header(r, 2, 4, "Trading multiples"); r += 1
        def fl(label, f, fmt, key=None, bold=False, note=""):
            nonlocal r
            fp.label(r, label, indent=0 if bold else 1, bold=bold); a_ = fp.put(r, 3, f, fmt, bold=bold)
            if note: fp.ws.cell(row=r, column=8, value=note).font = Font(italic=True, size=9, color=GREY)
            if key: reg[key] = a_
            r += 1; return fp.loc(r - 1, 3)
        f_ntm = fl("NTM EBITDA at the valuation date", f"=DCF!{c1}{R['frac']}*DCF!{c1}{R['ebitda']}+(1-DCF!{c1}{R['frac']})*DCF!{c2}{R['ebitda']}", "mm", "fp_ntm", note="the rest of the first projected year plus the matching part of the second")
        f_ev0 = fl("Enterprise value at the unaffected price", f"=Comps!J{rt}", "mm")
        f_m0 = fl("EV / NTM EBITDA at the unaffected price", f"={f_ev0}/{f_ntm}", "x", "fp_mult_now")
        f_ev1 = fl("Enterprise value at the one-year median price", f"={reg['px_med1y']}*{reg['shares']}-{reg['net_adj']}", "mm")
        f_m1 = fl("EV / NTM EBITDA at the one-year median price", f"={f_ev1}/{f_ntm}", "x", "fp_mult_med", note="same NTM EBITDA: an approximation of the median of daily NTM multiples, which needs consensus estimates")
        f_lo = fl("Multiple applied, low", f"=MIN({f_m0},{f_m1})", "x", "fp_mult_lo", bold=True); f_hi = fl("Multiple applied, high", f"=MAX({f_m0},{f_m1})", "x", "fp_mult_hi", bold=True)
        f_ke = fl("Discount rate: cost of equity", f"={reg['ke']}", "pct", "fp_ke", note="WACC tab")
        r += 1; fp.header(r, 2, 6, "Future value at each fiscal year end, discounted to the valuation date"); r += 1
        fcols = [3, 4, 5]
        for k, c in enumerate(fcols): fp.put(r, c, f"=DCF!{L(cols[k])}4", "yearE", bold=True, align="center")
        FR = {}; r += 1
        def frow(key, label, f, fmt="mm", bold=False):
            nonlocal r
            fp.label(r, label, indent=0 if bold else 1, bold=bold)
            for k, c in enumerate(fcols): fp.put(r, c, f(k, c), fmt, bold=bold)
            FR[key] = r; r += 1
        frow("date", "Fiscal year end", lambda k, c: f"=DCF!{L(cols[k])}5", "date")
        frow("yrs", "Years from the valuation date", lambda k, c: f"=({L(c)}{FR['date']}-{reg['val_date']})/365", "factor")
        frow("ntm", "NTM EBITDA (next fiscal year)", lambda k, c: f"=DCF!{L(cols[k + 1])}{R['ebitda']}")
        frow("lfcf", "Levered free cash flow to that date", lambda k, c: f"=DCF!{L(cols[k])}{R['ufcf_p']}-{reg['debt']}*{reg['kd']}*(1-{reg['tax_m']})*DCF!{L(cols[k])}{R['frac']}")
        frow("adj", "Net debt, NCI and preferred (negative)", lambda k, c: f"={reg['net_adj']}+SUM($C${FR['lfcf']}:{L(c)}{FR['lfcf']})")
        for tag, m_ in (("lo", f_lo), ("hi", f_hi)):
            frow(f"ev_{tag}", f"Future enterprise value at the {'low' if tag == 'lo' else 'high'} multiple", lambda k, c, m_=m_: f"=${m_[0]}${m_[1:]}*{L(c)}{FR['ntm']}")
            frow(f"ps_{tag}", "Future value per share", lambda k, c, tag=tag: f"=({L(c)}{FR['ev_' + tag]}+{L(c)}{FR['adj']})/{reg['shares']}", "ps")
            frow(f"pv_{tag}", "Present value per share", lambda k, c, tag=tag, ke=f_ke: f"={L(c)}{FR['ps_' + tag]}/(1+${ke[0]}${ke[1:]})^{L(c)}{FR['yrs']}", "ps", bold=True)
        r += 1; fp.header(r, 2, 4, "Implied value per share (present value)"); r += 1
        fp.colhead(r, 3, "Low"); fp.colhead(r, 4, "High"); r += 1
        fp.label(r, "Range across the three dates and two multiples", bold=True)
        reg["fp_ps_lo"] = fp.put(r, 3, f"=MIN(C{FR['pv_lo']}:E{FR['pv_lo']})", "ps", bold=True); reg["fp_ps_hi"] = fp.put(r, 4, f"=MAX(C{FR['pv_hi']}:E{FR['pv_hi']})", "ps", bold=True)
        reg["fp_grid"] = f"FuturePrice!C{FR['date']}:E{FR['pv_hi']}"
        fp.ws.cell(row=r + 2, column=2, value="Net debt rolls forward with levered free cash flow (unlevered free cash flow less after-tax interest at the pre-tax cost of debt on today's debt); no dividends or buybacks; share count held flat.").font = Font(italic=True, size=9, color=GREY)

    # ---------------- Research analyst price targets ----------------
    tg = co.get("analyst_targets") or {}; items = tg.get("items") or []
    if items:
        rs_ = Tab(wb, "Research", "Research Analyst Price Targets (for reference)", {"A": 2, "B": 34, "C": 13, "D": 13, "E": 80}); tabs["Research"] = rs_
        rs_.header(4, 2, 5); [rs_.ws.cell(row=4, column=c, value=h) for c, h in ((2, "Firm"), (3, "Date"), (4, "Price target"), (5, "Source"))]
        for j, it in enumerate(sorted(items, key=lambda x: x["date"], reverse=True)):
            rr = 5 + j; rs_.ws.cell(row=rr, column=2, value=it["firm"]); rs_.put(rr, 3, datetime.date.fromisoformat(it["date"]), "date", align="center"); rs_.put(rr, 4, float(it["target"]), "ps")
            rs_.ws.cell(row=rr, column=5, value=it.get("source", "")).font = Font(size=8, color=GREY)
        tN = 5 + len(items) - 1; r = tN + 1; rs_.total(r, 2, 4)
        for name, f in (("High", "MAX"), ("Median", "MEDIAN"), ("Low", "MIN")):
            rs_.label(r, name, bold=True); reg[f"tgt_{name.lower()}"] = rs_.put(r, 4, f"={f}(D5:D{tN})", "ps", bold=True); r += 1
        rs_.label(r, "Number of targets"); reg["tgt_n"] = rs_.put(r, 4, f"=COUNT(D5:D{tN})", "int"); r += 1
        reg["tgt_table"] = f"Research!B5:D{tN}"
        rs_.ws.cell(row=r + 1, column=2, value=f"{tg.get('basis', '')} Undiscounted; price targets are each analyst's estimate of the share price in about twelve months, not a valuation.").font = Font(italic=True, size=9, color=GREY)

    # ---------------- Sensitivity ----------------
    se = Tab(wb, "Sensitivity", "Discounted Cash Flow Sensitivity — Implied Value per Share", {"A": 2, "B": 30, **{L(c): 12 for c in range(3, 9)}}); tabs["Sensitivity"] = se
    pvsum = lambda w: f"SUMPRODUCT(DCF!${L(cols[0])}${R['ufcf_p']}:${LC}${R['ufcf_p']},1/(1+{w})^DCF!${L(cols[0])}${R['per']}:${LC}${R['per']})"
    tail = f"+{reg['net_adj']})/{reg['shares']}"
    def grid(r, title, col_label, mid, step, fmt, tv):
        se.header(r, 2, 8, title); r += 1
        se.ws.cell(row=r, column=4, value=col_label).font = Font(bold=True, size=10); se.ws.merge_cells(start_row=r, start_column=4, end_row=r, end_column=8)
        se.ws.cell(row=r, column=4).alignment = Alignment(horizontal="center"); r += 1
        hr = r; se.label(hr, "WACC", bold=True); se.ws.cell(row=hr, column=2).alignment = Alignment(horizontal="right")
        for k, c in enumerate(range(4, 9)): se.put(hr, c, f"={mid}+({k - 2})*{step}", fmt, bold=True, align="center"); se.ws.cell(row=hr, column=c).border = Border(bottom=THIN)
        for k in range(5):
            rr = hr + 1 + k; se.put(rr, 3, f"={reg['wacc']}+({k - 2})*{reg['wacc_step']}", "pct", bold=True)
            for c in range(4, 9):
                w = f"$C{rr}"; x = f"{L(c)}${hr}"
                se.put(rr, c, f"=({pvsum(w)}+{tv(w, x)}/(1+{w})^{reg['tv_period']}{tail}", "ps")
            for c in range(4, 9):
                if k == 2 and c == 6: se.ws.cell(row=rr, column=c).fill = PatternFill("solid", fgColor="DDEBF7"); se.ws.cell(row=rr, column=c).font = Font(bold=True, size=10, color=GREEN)
        return hr
    hr1 = grid(4, "Perpetuity growth method", "Perpetuity growth rate", reg["g_mid"], reg["g_step"], "pct", lambda w, g: f"{reg['ufcf_N']}*(1+{g})/({w}-{g})")
    hr2 = grid(hr1 + 8, "Exit multiple method", "Exit multiple (EV / EBITDA)", reg["exit_mid"], reg["exit_step"], "x", lambda w, m: f"{reg['ebitda_N']}*{m}")
    r = hr2 + 8; se.header(r, 2, 5, "Selected ranges (midpoint WACC ± one step; terminal assumption ± one step)"); r += 1
    se.colhead(r, 4, "Low"); se.colhead(r, 5, "High"); r += 1
    se.label(r, "Perpetuity growth method", indent=1); reg["dcf_pgr_lo"] = se.put(r, 4, f"=E{hr1 + 4}", "ps"); reg["dcf_pgr_hi"] = se.put(r, 5, f"=G{hr1 + 2}", "ps"); r += 1
    se.label(r, "Exit multiple method", indent=1); reg["dcf_exit_lo"] = se.put(r, 4, f"=E{hr2 + 4}", "ps"); reg["dcf_exit_hi"] = se.put(r, 5, f"=G{hr2 + 2}", "ps"); r += 1
    se.ws.cell(row=r + 1, column=2, value="Low = WACC one step above the midpoint with the terminal assumption one step below; high = the reverse. The shaded cell is the midpoint, equal to the DCF tab.").font = Font(italic=True, size=9, color=GREY)
    reg["sens_pgr"] = f"Sensitivity!C{hr1}:H{hr1 + 5}"; reg["sens_exit"] = f"Sensitivity!C{hr2}:H{hr2 + 5}"
    reg["sens_pgr_mid"] = se.a(hr1 + 3, 6); reg["sens_exit_mid"] = se.a(hr2 + 3, 6)

    # ---------------- Summary ----------------
    sm = Tab(wb, "Summary", "Summary of Financial Analyses", {"A": 2, "B": 44, "C": 13, "D": 13, "E": 13, "F": 60}); tabs["Summary"] = sm
    r = 4; sm.header(r, 2, 4, "Transaction overview"); r += 1
    def so(label, f, fmt, key, bold=False):
        nonlocal r
        sm.label(r, label, indent=0 if bold else 1, bold=bold); reg[key] = sm.put(r, 3, f, fmt, bold=bold); r += 1; return sm.loc(r - 1, 3)
    s_off = so("Offer price per share", f"={reg['px_offer']}", "ps", "s_offer", bold=True)
    so("Premium to unaffected price", f"={s_off}/{reg['px_unaff']}-1", "pct", "prem_unaff"); so("Premium to 30-trading-day average", f"={s_off}/{reg['px_30d']}-1", "pct", "prem_30d")
    so("Premium (discount) to 52-week high", f"={s_off}/{reg['px_hi']}-1", "pct", "prem_hi52")
    s_eq = so("Implied equity value", f"={s_off}*{reg['shares']}", "mm", "offer_equity"); s_ev = so("Implied enterprise value", f"={s_eq}-{reg['net_adj']}", "mm", "offer_ev")
    so("Implied EV / LTM revenue", f"={s_ev}/{reg['h_rev_ltm']}", "x", "offer_ev_rev"); so("Implied EV / LTM EBITDA", f"={s_ev}/{reg['h_ebitda_ltm']}", "x", "offer_ev_ebitda")
    so(f"Implied EV / FY{A[-1]['fy'] + 1}E EBITDA", f"={s_ev}/{reg['ebitda_fy1']}", "x", "offer_ev_fy1")
    r += 1; sm.header(r, 2, 6, "Implied value per share"); r += 1
    sm.colhead(r, 3, "Low"); sm.colhead(r, 4, "High"); sm.colhead(r, 5, "Spread"); sm.colhead(r, 6, "Basis"); r += 1; ff0 = r
    ff = [("52-week trading range (reference)", f"={reg['px_lo']}", f"={reg['px_hi']}", "52-week low and high closing prices", "trading_range"),
          ("Premiums paid (illustrative)", f"={reg['px_unaff']}*(1+{reg['prem_lo']})", f"={reg['px_unaff']}*(1+{reg['prem_hi']})", "premium range applied to the unaffected price", "premiums"),
          ("Selected public companies", f"={reg['comps_ps_lo']}", f"={reg['comps_ps_hi']}", "selected EV / LTM EBITDA range", "comps"),
          ("Discounted cash flow — perpetuity growth", f"={reg['dcf_pgr_lo']}", f"={reg['dcf_pgr_hi']}", "WACC and perpetuity growth ranges", "dcf_pgr"),
          ("Discounted cash flow — exit multiple", f"={reg['dcf_exit_lo']}", f"={reg['dcf_exit_hi']}", "WACC and exit multiple ranges", "dcf_exit"),
          ("Leveraged buyout", f"={reg['lbo_ps_lo']}", f"={reg['lbo_ps_hi']}", "target IRR range", "lbo")]
    if "prec_ps_lo" in reg: ff.insert(3, ("Selected precedent transactions", f"={reg['prec_ps_lo']}", f"={reg['prec_ps_hi']}", "selected transaction value / LTM EBITDA range", "precedents"))
    if "fp_ps_lo" in reg: ff.append(("Illustrative future share price (reference)", f"={reg['fp_ps_lo']}", f"={reg['fp_ps_hi']}", "EV / NTM EBITDA, discounted at the cost of equity", "future_price"))
    if "tgt_low" in reg: ff.append(("Analyst price targets (reference)", f"={reg['tgt_low']}", f"={reg['tgt_high']}", "research analyst price targets, undiscounted", "targets"))
    for label, lo, hi, basis, key in ff:
        sm.label(r, label, indent=1); reg[f"ff_{key}_lo"] = sm.put(r, 3, lo, "ps"); reg[f"ff_{key}_hi"] = sm.put(r, 4, hi, "ps"); sm.put(r, 5, f"=D{r}-C{r}", "ps")
        sm.ws.cell(row=r, column=6, value=basis).font = Font(italic=True, size=9, color=GREY); r += 1
    ffN = r - 1; sm.total(r, 2, 5); sm.label(r, "Offer price per share", bold=True); sm.put(r, 3, f"={s_off}", "ps", bold=True)
    ch = BarChart(); ch.type = "bar"; ch.grouping = "stacked"; ch.overlap = 100; ch.title = "Implied value per share"; ch.legend = None; ch.height = 7.5; ch.width = 18
    data = Reference(sm.ws, min_col=3, min_row=ff0, max_row=ffN); spread = Reference(sm.ws, min_col=5, min_row=ff0, max_row=ffN); cats = Reference(sm.ws, min_col=2, min_row=ff0, max_row=ffN)
    ch.add_data(data, titles_from_data=False); ch.add_data(spread, titles_from_data=False); ch.set_categories(cats)
    ch.series[0].graphicalProperties.noFill = True; ch.series[0].graphicalProperties.line.noFill = True; ch.series[1].graphicalProperties.solidFill = NAVY
    ch.y_axis.scaling.orientation = "minMax"; ch.x_axis.scaling.orientation = "maxMin"; ch.y_axis.numFmt = "$#,##0"; ch.y_axis.majorGridlines = None
    sm.ws.add_chart(ch, f"B{r + 3}")
    wb.calculation = CalcProperties(fullCalcOnLoad=True)
    wb._sheets = [wb[n] for n in SHEETS if n in wb.sheetnames]
    out = Path(out); out.mkdir(parents=True, exist_ok=True); p = out / fname; wb.save(p)
    return p, reg, D

def recalc(xlsx):
    """Recalculate in headless LibreOffice and return the path of a copy that carries the computed values."""
    soffice = shutil.which("soffice") or shutil.which("libreoffice") or ("/Applications/LibreOffice.app/Contents/MacOS/soffice" if Path("/Applications/LibreOffice.app").exists() else None)
    if not soffice: raise SystemExit("LibreOffice (soffice) is needed to recalculate the model headless: brew install --cask libreoffice")
    tmp = Path(tempfile.mkdtemp(prefix="recalc_")); prof = Path(tempfile.mkdtemp(prefix="lo_profile_"))
    subprocess.run([soffice, f"-env:UserInstallation={Path(prof).resolve().as_uri()}", "--headless", "--calc", "--convert-to", "xlsx:Calc MS Excel 2007 XML", "--outdir", str(tmp), str(xlsx)], capture_output=True, text=True, timeout=180)
    got = tmp / Path(xlsx).name
    if not got.exists(): raise SystemExit("LibreOffice did not produce a recalculated copy")
    return got

def read_values(xlsx_calc, reg):
    wb = load_workbook(xlsx_calc, data_only=True)
    def val(addr):
        sh, ref = addr.split("!"); ref = ref.replace("$", "")
        if ":" in ref:
            rows = wb[sh][ref]; return [[c.value for c in row] for row in rows]
        return wb[sh][ref].value
    return {k: {"value": val(v), "cell": v} for k, v in reg.items() if isinstance(v, str) and "!" in v}, wb

def errors(wb):
    bad = []
    for ws in wb.worksheets:
        for row in ws.iter_rows():
            for c in row:
                if isinstance(c.value, str) and c.value.startswith("#") and c.value.rstrip("!?0/").upper() in ("#DIV", "#REF", "#NAME", "#VALUE", "#N/A", "#NUM", "#NULL", "#DIV/"): bad.append(f"{ws.title}!{c.coordinate} {c.value}")
                elif isinstance(c.value, str) and c.value in ("#DIV/0!", "#REF!", "#NAME?", "#VALUE!", "#N/A", "#NUM!", "Err:502", "Err:504", "Err:522"): bad.append(f"{ws.title}!{c.coordinate} {c.value}")
    return sorted(set(bad))

def data_warnings(co):
    """What the fetch could not read or does not trust (fetch_company warn()): the target's, then any peer's, by name."""
    W = list(co["target"].get("warnings") or [])
    for p in co.get("peers") or []: W += [f"peer {p.get('ticker')}: {w}" for w in p.get("warnings") or []]
    return W

def sanity(v):
    """Reviewer flags: values a banker would question before the deck goes out. Flags, not failures."""
    g = lambda k: (v.get(k) or {}).get("value"); F = []
    w = g("wacc")
    if isinstance(w, (int, float)) and not 0.05 <= w <= 0.15: F.append(f"WACC {w:.1%} is outside 5%-15%")
    ts = g("tv_share_perp")
    if isinstance(ts, (int, float)) and ts > 0.85: F.append(f"terminal value is {ts:.0%} of DCF enterprise value (perpetuity method)")
    im = g("implied_perp")
    if isinstance(im, (int, float)) and not 4 <= im <= 25: F.append(f"perpetuity method implies a {im:.1f}x exit multiple")
    ig = g("implied_exit")
    if isinstance(ig, (int, float)) and not -0.01 <= ig <= 0.05: F.append(f"exit multiple method implies {ig:.1%} perpetuity growth")
    tm, q1, q3 = g("tgt_ev_ltm_ebitda_unaff"), g("comps_q1_ebitda"), g("comps_q3_ebitda")
    if all(isinstance(x, (int, float)) for x in (tm, q1, q3)) and (tm > q3 * 1.15 or tm < q1 * 0.85):
        F.append(f"the target trades at {tm:.1f}x LTM EBITDA, outside the peers' {q1:.1f}x-{q3:.1f}x interquartile range: the peer set may not be comparable (name peers with --peers)")
    npeers = len([r for r in (g("comps_table") or []) if r and r[0]])
    if npeers < 3: F.append(f"only {npeers} peer(s): too few for a selected public companies analysis; name peers with --peers")
    n = lambda k: g(k) if isinstance(g(k), (int, float)) else 0
    px = g("px_unaff"); intrinsic = [(n(f"ff_{k}_lo") + n(f"ff_{k}_hi")) / 2 for k in ("comps", "dcf_pgr", "dcf_exit")]
    if isinstance(px, (int, float)) and px > 0:
        far = [m for m in intrinsic if abs(m / px - 1) > 0.30]
        rg, rx = g("rdcf_g"), g("rdcf_x")
        rev = f" (reverse DCF: the unaffected price implies {rg:.1%} perpetuity growth or a {rx:.1f}x exit multiple)" if isinstance(rg, (int, float)) and isinstance(rx, (int, float)) else ""
        if len(far) >= 2: F.append(f"the comps and DCF midpoints ({', '.join(f'${m:,.2f}' for m in intrinsic)}) sit more than 30% from the unaffected price of ${px:,.2f}: the projections or the peers likely do not reflect what the market prices in; review both before relying on a 'fair' result{rev}")
    for k in [k for k in RANGE_KEYS if f"ff_{k}_lo" in v]:
        lo, hi = g(f"ff_{k}_lo"), g(f"ff_{k}_hi")
        if not isinstance(lo, (int, float)) or not isinstance(hi, (int, float)): F.append(f"{k}: no numeric range"); continue
        if lo > hi: F.append(f"{k}: low {lo:.2f} above high {hi:.2f}")
        if lo <= 0: F.append(f"{k}: non-positive value per share ({lo:.2f})")
    return F

RANGE_KEYS = ("trading_range", "premiums", "comps", "precedents", "dcf_pgr", "dcf_exit", "lbo", "future_price", "targets")
REFERENCE = ("trading_range", "future_price", "targets")       # shown for reference; not valuation methodologies the opinion rests on

def evaluate(model, reg, co, D, out, log=print):
    """Recalculate a model (freshly built or edited by hand) and write valuation.json from its cells."""
    calc = recalc(model); vals, wb = read_values(calc, reg); errs = errors(wb)
    shutil.copy(calc, Path(out) / "model_values.xlsx")
    flags = [f"data: {w}" for w in data_warnings(co)] + sanity(vals); num = lambda k: vals[k]["value"]
    ranges = {k: {"low": num(f"ff_{k}_lo"), "high": num(f"ff_{k}_hi")} for k in RANGE_KEYS if f"ff_{k}_lo" in vals}
    doc = {"schema": SCHEMAS["valuation"], "ticker": co["target"]["ticker"], "target": co["target"]["name"], "model": str(model), "model_values": str(Path(out) / "model_values.xlsx"),
           "synthetic": bool(co.get("synthetic")), "ranges": ranges, "cells": vals, "assumption_basis": D["basis"], "errors": errs, "flags": flags, "data_warnings": data_warnings(co),
           "peers": [{"name": x["name"], "ticker": x["ticker"]} for x in co["peers"]], "peer_basis": co["peer_basis"], "as_of": co["as_of"],
           "precedents": [{"target": d["target"], "acquirer": d.get("acquirer"), "announced": d["announced"]} for d in co.get("precedents") or []] if "precedents" in ranges else [],
           "precedent_basis": co.get("precedent_basis"), "targets_basis": (co.get("analyst_targets") or {}).get("basis"), "reference": [k for k in REFERENCE if k in ranges]}
    vp = save(doc, Path(out) / "valuation.json"); log(f"wrote {vp}")
    log("ranges ($/share): " + "; ".join(f"{k} {v['low']:.2f}-{v['high']:.2f}" if isinstance(v['low'], (int, float)) and isinstance(v['high'], (int, float)) else f"{k} n/a" for k, v in ranges.items()))
    if errs: log(f"FORMULA ERRORS ({len(errs)}): {errs[:10]}")
    for f in flags: log(f"flag: {f}")
    return doc

CASE_CELLS = ("eq_inv", "eq_in_ebitda", "size", "prec_lo", "prec_hi", "prec_median", "fp_mult_lo", "fp_mult_hi", "fp_ke", "beta_u", "beta_l", "ke", "rf", "erp", "kd", "kd_book", "credit_lev", "dcf_years", "row_rev", "h_ebitda_ltm", "wacc", "comps_lo", "comps_hi", "exit_mid", "tgt_ev_ltm_ebitda_unaff", "comps_median_ebitda", "row_ebitda", "row_ufcf", "offer_ev_ebitda")
def case_summary(doc, case):
    return {"label": case_label(case), "ranges": doc["ranges"], "flags": doc["flags"], "errors": doc["errors"], "model": doc["model"], "model_values": doc["model_values"],
            "cells": {k: doc["cells"][k] for k in CASE_CELLS if k in doc["cells"]}}

def base_case(co):
    """The case the book, the letter and model.xlsx rest on: management's Adjusted EBITDA when the earnings releases give it
    (the measure every advisor values on, and the one management's projections use), else reported EBITDA."""
    return "management" if "management" in available_cases(co) else "reported"

def run(company_json, terms_json, out, log=print, cases=True):
    """The base case (base_case(): management's Adjusted EBITDA when available, else reported) as model.xlsx and valuation.json;
    with cases, each other EBITDA definition the data supports as its own workbook under cases/<case>/, summarized in valuation.json["cases"]."""
    co = need(load(company_json), "company", company_json); terms = need(load(terms_json), "deal_terms", terms_json)
    base = base_case(co)
    p, reg, D = build(co, terms, out, case=base); log(f"wrote {p} (base case: {CASES[base]})")
    doc = evaluate(p, reg, co, D, out, log); doc["base_case"] = base
    if not cases: return doc
    doc["cases"] = {base: case_summary(doc, base)}
    for case in [c for c in available_cases(co) if c != base]:
        cdir = Path(out) / "cases" / case; log(f"case {case}: {CASES[case]}")
        cp_, creg, cD = build(co, terms, cdir, case=case)
        cdoc = evaluate(cp_, creg, co, cD, cdir, log=lambda m: log(f"  {m}"))
        doc["cases"][case] = case_summary(cdoc, case)
    top = available_cases(co)[-1]
    for wcase in available_wacc_cases(co):
        case = f"{top}+{wcase}"; cdir = Path(out) / "cases" / case; log(f"case {case}: {case_label(case)}")
        cp_, creg, cD = build(co, terms, cdir, case=case)
        cdoc = evaluate(cp_, creg, co, cD, cdir, log=lambda m: log(f"  {m}"))
        doc["cases"][case] = case_summary(cdoc, case)
    if D.get("anchored"):          # what the anchor to the target's own multiple moved: the same top case with the peers' multiples alone
        case = f"{top}+peer_multiples"; cdir = Path(out) / "cases" / case; log(f"case {case}: {case_label(case)}")
        cp_, creg, cD = build(co, terms, cdir, case=case)
        cdoc = evaluate(cp_, creg, co, cD, cdir, log=lambda m: log(f"  {m}"))
        doc["cases"][case] = case_summary(cdoc, case)
    save(doc, Path(out) / "valuation.json")
    return doc

def revalue(company_json, valuation_json, log=print):
    """After the user edits model.xlsx by hand (an assumption, a peer's data): recalculate it and refresh valuation.json, keeping the edits."""
    co = need(load(company_json), "company", company_json); old = need(load(valuation_json), "valuation", valuation_json)
    reg = {k: v["cell"] for k, v in old["cells"].items()}
    return evaluate(Path(old["model"]), reg, co, {"basis": old["assumption_basis"]}, Path(valuation_json).parent, log)

if __name__ == "__main__":
    ap = argparse.ArgumentParser(); ap.add_argument("company"); ap.add_argument("terms"); ap.add_argument("out"); a = ap.parse_args()
    d = run(a.company, a.terms, a.out); sys.exit(1 if d["errors"] else 0)
