#!/usr/bin/env python3
"""Stage 1 of the ticker-to-proxy lifecycle: public data for a ticker and its peers, written as company.json (schema company/1).

  python3 fetch_company.py <TICKER> <out dir> [--peers A,B,C] [--max-peers 6] [--as-of YYYY-MM-DD] [--cik N]

--as-of makes the fetch point-in-time: only XBRL facts filed on or before that date, the company's name as it stood then,
prices up to that close, and the Treasury yield on that date. A backtest relies on it (scripts/backtest). --cik names a
target no longer in the SEC ticker list (a company taken private is dropped from it). PRICE_CACHE=<dir> reads
yahoo_<SYMBOL>*.json chart files from that directory before the network, for a delisted ticker Yahoo no longer serves.

Sources, all public and keyless:
  SEC company_tickers.json            ticker -> CIK
  SEC submissions/CIK##########.json  legal name, SIC code, exchange, fiscal year end
  SEC XBRL companyfacts               annual and LTM revenue, EBIT, D&A, capex, interest, taxes, NWC; latest cash, debt, NCI, shares
  SEC EDGAR company browse by SIC     peer candidates (same SIC, has a ticker, revenue within 0.2x-5x), unless --peers is given
  Yahoo Finance chart API, Stooq CSV  daily closes, five years, for the price, the 52-week range and the 5-year weekly adjusted beta vs the S&P 500
  FRED DGS10                          10-year Treasury yield, the risk-free rate
  FRED ICE BofA effective yields      U.S. corporate bond yields by rating (AA to CCC), the market cost of debt for the target's implied rating

Every number carries its source (tag, form, period, filed date) so the model's Historicals tab can show it. A field that cannot
be found is null with a note; later stages flag it rather than guess. EDGAR requests send the profile's SEC contact identity."""
import sys, os, re, json, math, argparse, datetime, statistics, io, csv
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import sec_json, get, save, SCHEMAS, mm, sec_ua

TAGS = {  # priority order; the series is merged across tags by period, earlier tags winning
    "revenue": ["Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax", "RevenueFromContractWithCustomerIncludingAssessedTax", "SalesRevenueNet", "SalesRevenueGoodsNet", "RevenuesNetOfInterestExpense"],
    "ebit": ["OperatingIncomeLoss"],
    "da": ["DepreciationDepletionAndAmortization", "DepreciationAndAmortization", "DepreciationAmortizationAndAccretionNet", "Depreciation"],
    "capex": ["PaymentsToAcquirePropertyPlantAndEquipment", "PaymentsToAcquireProductiveAssets", "PaymentsForCapitalImprovements"],
    "interest": ["InterestExpense", "InterestExpenseNonoperating", "InterestExpenseDebt", "InterestPaidNet"],
    "pretax": ["IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest", "IncomeLossFromContinuingOperationsBeforeIncomeTaxesMinorityInterestAndIncomeLossFromEquityMethodInvestments"],
    "tax": ["IncomeTaxExpenseBenefit"],
    "net_income": ["NetIncomeLoss", "ProfitLoss"],
    "sbc": ["ShareBasedCompensation", "AllocatedShareBasedCompensationExpense"],
    "equity_income": ["IncomeLossFromEquityMethodInvestments"],      # share of unconsolidated affiliates' earnings; valued separately (sum of the parts)
}
INSTANT = {
    "cash": ["CashAndCashEquivalentsAtCarryingValue", "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents", "Cash"],
    "st_investments": ["ShortTermInvestments", "MarketableSecuritiesCurrent", "AvailableForSaleSecuritiesDebtSecuritiesCurrent"],
    "debt_total": ["LongTermDebt", "DebtLongtermAndShorttermCombinedAmount", "LongTermDebtAndCapitalLeaseObligationsIncludingCurrentMaturities"],
    "debt_noncurrent": ["LongTermDebtNoncurrent", "LongTermDebtAndCapitalLeaseObligations", "LongTermDebtAndFinanceLeaseObligationsNoncurrent",
                        "SecuredLongTermDebt", "UnsecuredLongTermDebt", "SeniorLongTermNotes", "LongTermNotesPayable", "LongTermLoansPayable",
                        "LongTermLineOfCredit", "ConvertibleNotesPayable", "OtherLongTermDebtNoncurrent", "NotesPayableNoncurrent"],
    "debt_current": ["LongTermDebtCurrent", "DebtCurrent", "LongTermDebtAndCapitalLeaseObligationsCurrent"],
    "st_borrowings": ["ShortTermBorrowings", "CommercialPaper", "LinesOfCreditCurrent"],
    "nci": ["MinorityInterest"],
    "equity_parent": ["StockholdersEquity"],
    "preferred": ["PreferredStockValue"],
    "equity_investments": ["EquityMethodInvestments", "InvestmentsInAffiliatesSubsidiariesAssociatesAndJointVentures"],
    "assets_current": ["AssetsCurrent"],
    "liabilities_current": ["LiabilitiesCurrent"],
}

def days(a, b): return (datetime.date.fromisoformat(b) - datetime.date.fromisoformat(a)).days

def _units(facts, tag, ns="us-gaap"):
    node = facts.get("facts", {}).get(ns, {}).get(tag)
    if not node: return []
    u = node.get("units", {})
    return u.get("USD") or u.get("shares") or next(iter(u.values()), [])

def _src(tag, e): return {"tag": tag, "form": e.get("form"), "period": f"{e.get('start', '')}..{e['end']}".lstrip("."), "filed": e.get("filed"), "accn": e.get("accn")}

def duration_series(facts, tags):
    """{end: (val, start, src)} for every reported period, latest filing winning; tags merged by priority."""
    out = {}
    for tag in reversed(tags):  # lower priority first, overwritten by higher
        best = {}
        for e in _units(facts, tag):
            if "start" not in e or e.get("form", "").startswith(("8-K", "S-", "424")): continue
            k = (e["start"], e["end"])
            if k not in best or (e.get("filed") or "") > (best[k].get("filed") or ""): best[k] = e
        for (s, en), e in best.items(): out[(s, en)] = (e["val"], s, _src(tag, e))
    return out

def annual(series):
    """Fiscal-year values: periods of 350-380 days, keyed by end date."""
    return {en: v for (s, en), v in series.items() if 350 <= days(s, en) <= 380}

def ltm(series):
    """LTM = latest fiscal year + current YTD - prior-year YTD, when a 10-Q period ends after the fiscal year; else the fiscal year."""
    ann = annual(series)
    if not ann: return None, None
    fy_end = max(ann); fy_val, fy_start, fy_src = ann[fy_end]
    ytd = [(en, s, v) for (s, en), v in series.items() if en > fy_end and s > fy_end and 80 <= days(s, en) <= 290 and days(fy_end, s) <= 5]
    if not ytd: return fy_val, {"basis": "fiscal year", "period": f"{fy_start}..{fy_end}", "sources": [fy_src]}
    en, s, cur = max(ytd)
    L = days(s, en); prior = [(v, ps, pe) for (ps, pe), v in series.items() if abs(days(pe, en) - 365) <= 10 and abs(days(ps, pe) - L) <= 10]
    if not prior: return fy_val, {"basis": "fiscal year (no prior-year YTD)", "period": f"{fy_start}..{fy_end}", "sources": [fy_src]}
    pv = prior[0][0]
    return fy_val + cur[0] - pv[0], {"basis": "LTM", "period": f"FY ending {fy_end} + YTD to {en} - prior YTD", "ending": en, "sources": [fy_src, cur[2], pv[2]]}

def instant_series(facts, tags):
    out = {}
    for tag in reversed(tags):
        for e in _units(facts, tag):
            if "start" in e: continue
            if e["end"] not in out or tag in tags[:1] or (e.get("filed") or "") >= (out[e["end"]][1].get("filed") or ""):
                out[e["end"]] = (e["val"], _src(tag, e))
    return out

def latest(series, on_or_before=None):
    keys = sorted(k for k in series if not on_or_before or k <= on_or_before)
    return (keys[-1], *series[keys[-1]]) if keys else (None, None, None)

def financials(facts, years=5):
    """Annual history (last `years` fiscal years), LTM flows, and the latest balance-sheet items, in $mm."""
    flows = {k: duration_series(facts, t) for k, t in TAGS.items()}
    inst = {k: instant_series(facts, t) for k, t in INSTANT.items()}
    ann_rev = annual(flows["revenue"]); ends = sorted(ann_rev)[-years:]
    hist = []
    for en in ends:
        row = {"period_end": en, "fy": int(en[:4]) if int(en[5:7]) >= 6 else int(en[:4]) - 1}  # a year ending Jan-May is the prior fiscal year
        src = {}
        for k in TAGS:
            a = annual(flows[k]); hit = a.get(en) or next((v for e2, v in a.items() if abs(days(e2, en)) <= 7), None)
            row[k] = mm(hit[0]) if hit else None
            if hit: src[k] = hit[2]
        for k in ("assets_current", "liabilities_current", "cash", "st_investments", "debt_current", "st_borrowings"):
            hit = inst[k].get(en)
            row[k] = mm(hit[0]) if hit else None
            if hit: src[k] = hit[1]
        row["nwc"] = None
        if row["assets_current"] is not None and row["liabilities_current"] is not None:
            row["nwc"] = (row["assets_current"] - (row["cash"] or 0) - (row["st_investments"] or 0)) - (row["liabilities_current"] - (row["debt_current"] or 0) - (row["st_borrowings"] or 0))
        row["sources"] = src; hist.append(row)
    L = {}; Ls = {}
    for k in TAGS:
        v, meta = ltm(flows[k]); L[k] = mm(v) if v is not None else None
        if meta: Ls[k] = meta
    bs_date = max((latest(inst[k])[0] or "") for k in ("cash", "debt_total", "debt_noncurrent")) or None
    bs = {}; bss = {}
    for k in INSTANT:
        d, v, s = latest(inst[k], bs_date)
        fresh = d is not None and bs_date is not None and days(d, bs_date) <= 100
        bs[k] = mm(v) if fresh else None
        if fresh: bss[k] = s
    if bs.get("debt_total") is not None:
        debt = bs["debt_total"] + (bs.get("st_borrowings") or 0)
        basis = "total debt tag + short-term borrowings"
    else:
        debt = sum(bs.get(k) or 0 for k in ("debt_noncurrent", "debt_current", "st_borrowings")); basis = "noncurrent + current portion + short-term borrowings"
    balance = {"as_of": bs_date, "cash": (bs.get("cash") or 0) + (bs.get("st_investments") or 0), "debt": debt, "debt_basis": basis,
               "nci": bs.get("nci") or 0, "preferred": bs.get("preferred") or 0, "equity_investments": bs.get("equity_investments") or 0, "equity_parent": bs.get("equity_parent"), "sources": bss,
               "notes": [] if bs.get("cash") is not None else ["no cash tag found; cash set to 0"]}
    return hist, {"values": L, "sources": Ls}, balance

def shares_out(facts):
    """Latest dei:EntityCommonStockSharesOutstanding (cover page, sum across classes on the same date), else diluted weighted average."""
    rows = [e for e in _units(facts, "EntityCommonStockSharesOutstanding", "dei") if "end" in e]
    if rows:
        d = max(e["end"] for e in rows); same = {}
        for e in rows:
            if e["end"] == d:
                key = (e.get("accn"), e.get("frame")); same[key] = e
        accn = max(same.values(), key=lambda e: e.get("filed") or "")["accn"]
        total = sum(e["val"] for e in same.values() if e.get("accn") == accn)
        return mm(total), {"tag": "dei:EntityCommonStockSharesOutstanding", "as_of": d, "accn": accn, "basis": "basic shares on the latest cover page"}
    s = duration_series(facts, ["WeightedAverageNumberOfDilutedSharesOutstanding"])
    if s:
        (st, en), (v, _, src) = max(s.items(), key=lambda kv: kv[0][1])
        return mm(v), {**src, "basis": "diluted weighted average, latest period (the XBRL company facts carry no single cover-page count, as with more than one share class)"}
    return None, {"basis": "not found"}

# ---- market data ---------------------------------------------------------------------------------------------------
def _cached_chart(symbol):
    d = os.environ.get("PRICE_CACHE")
    if not d: return None
    hits = sorted(Path(d).glob(f"yahoo_{symbol}_*.json")) + sorted(Path(d).glob(f"yahoo_{symbol}.json"))
    return json.loads(hits[0].read_text()) if hits else None

def yahoo_closes(symbol, years=2):
    j = _cached_chart(symbol)
    if j is not None:
        res = j["chart"]["result"][0]; ts = res["timestamp"]; cl = res["indicators"]["quote"][0]["close"]
        adj = (res["indicators"].get("adjclose") or [{}])[0].get("adjclose") or cl
        return [(datetime.datetime.utcfromtimestamp(t).date().isoformat(), c, a) for t, c, a in zip(ts, cl, adj) if c is not None]
    r = get(f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}", params={"range": f"{years}y", "interval": "1d"}, headers={"User-Agent": "Mozilla/5.0"}, gap=0.3)
    res = r.json()["chart"]["result"][0]; ts = res["timestamp"]; cl = res["indicators"]["quote"][0]["close"]
    adj = (res["indicators"].get("adjclose") or [{}])[0].get("adjclose") or cl
    return [(datetime.datetime.utcfromtimestamp(t).date().isoformat(), c, a) for t, c, a in zip(ts, cl, adj) if c is not None]

def stooq_closes(symbol, years=2):
    s = symbol.lower().replace("^gspc", "^spx"); s = s if s.startswith("^") or "." in s else s + ".us"
    r = get("https://stooq.com/q/d/l/", params={"s": s, "i": "d"}, gap=0.3)
    rows = list(csv.DictReader(io.StringIO(r.text))); cut = (datetime.date.today() - datetime.timedelta(days=365 * years)).isoformat()
    return [(x["Date"], float(x["Close"]), float(x["Close"])) for x in rows if x.get("Close") and x["Date"] >= cut]

def years_back(as_of, years=2):
    """Years of history to request so that `years` of it precede as_of."""
    lag = (datetime.date.today() - datetime.date.fromisoformat(as_of)).days if as_of else 0
    return years + max(0, math.ceil(lag / 365))

def closes(symbol, years=2):
    errs = []
    for f in (yahoo_closes, stooq_closes):
        try:
            out = f(symbol, years)
            if len(out) > 100: return out, f.__name__.split("_")[0]
        except Exception as e: errs.append(f"{f.__name__}: {e}")
    raise RuntimeError(f"no price history for {symbol}: {'; '.join(errs)}")

def weekly_beta(px, mkt):
    """OLS beta of weekly (Friday-to-Friday, last close of each ISO week) total returns, from adjusted closes."""
    def wk(series):
        out = {}
        for d, _, a in series: out[datetime.date.fromisoformat(d).isocalendar()[:2]] = a
        return out
    a, b = wk(px), wk(mkt); keys = sorted(set(a) & set(b))
    ra = [a[k] / a[j] - 1 for j, k in zip(keys, keys[1:])]; rb = [b[k] / b[j] - 1 for j, k in zip(keys, keys[1:])]
    if len(ra) < 52: return None, len(ra)
    mb, ma = statistics.fmean(rb), statistics.fmean(ra)
    cov = sum((x - ma) * (y - mb) for x, y in zip(ra, rb)); var = sum((y - mb) ** 2 for y in rb)
    return (cov / var if var else None), len(ra)

BETA_YEARS = 5           # a 5-year weekly window, the convention for the published (Bloomberg-style) adjusted beta

def adjusted_beta(raw):
    """Blume / Bloomberg adjustment toward the market: 0.67 x raw + 0.33 x 1.0."""
    return None if raw is None else 0.67 * raw + 0.33

def price_block(sym, mkt, as_of):
    px_all, src = closes(sym, years_back(as_of, BETA_YEARS))
    d0 = datetime.date.fromisoformat(as_of)
    start2, start5 = ((d0 - datetime.timedelta(days=d)).isoformat() for d in (730, 365 * BETA_YEARS + 1))
    px5 = [p for p in px_all if start5 < p[0] <= as_of]; px = [p for p in px5 if p[0] > start2]
    if not px: raise RuntimeError(f"no {sym} closes on or before {as_of}")
    mkt5 = [p for p in mkt if start5 < p[0] <= as_of] if mkt else mkt
    last_d, last, _ = px[-1]; yr = [p for p in px if p[0] > (datetime.date.fromisoformat(last_d) - datetime.timedelta(days=365)).isoformat()]
    beta, n = weekly_beta(px5, mkt5) if mkt else (None, 0)
    beta2, n2 = weekly_beta(px, [p for p in mkt5 if p[0] > start2]) if mkt else (None, 0)
    vw = [p[1] for p in px[-30:]]
    yrs = f"{n / 52:.1f}-year" if n < 52 * BETA_YEARS - 4 else f"{BETA_YEARS}-year"
    return {"last": round(last, 4), "date": last_d, "high_52w": round(max(p[1] for p in yr), 4), "low_52w": round(min(p[1] for p in yr), 4),
            "avg_30d": round(sum(vw) / len(vw), 4), "history_1y": [[d, round(c, 4)] for d, c, _ in yr], "source": src,
            "beta_raw": None if beta is None else round(beta, 3), "beta_adj": None if beta is None else round(adjusted_beta(beta), 3),
            "beta_raw_2y": None if beta2 is None else round(beta2, 3), "beta_window_start": px5[0][0],
            "beta_basis": (f"{yrs} weekly vs S&P 500 ({n} weeks), adjusted 0.67 x raw + 0.33" + (f"; 2-year raw {beta2:.2f}" if beta2 is not None else "")) if beta is not None else "not enough history"}

def long_rate(as_of):
    """30-year Treasury yield (Cboe ^TYX): the long-bond risk-free rate for the WACC judgment case. FRED DGS20 is preferred when reachable."""
    try:
        r = get("https://fred.stlouisfed.org/graph/fredgraph.csv", params={"id": "DGS20", "cosd": (datetime.date.fromisoformat(as_of) - datetime.timedelta(days=20)).isoformat(), "coed": as_of}, headers={"User-Agent": "Mozilla/5.0"}, gap=0.3, tries=1, timeout=15)
        rows = [(d, float(v)) for d, v in list(csv.reader(io.StringIO(r.text)))[1:] if v not in (".", "")]
        d, v = rows[-1]; return {"rate": round(v / 100, 5), "date": d, "tenor": 20, "source": "FRED DGS20 (20-year U.S. Treasury, constant maturity)"}
    except Exception: pass
    try:
        px = [p for p in yahoo_closes("^TYX", years=years_back(as_of, 1)) if p[0] <= as_of]
        d, v, _ = px[-1]; return {"rate": round(v / 100, 5), "date": d, "tenor": 30, "source": "Cboe 30-year U.S. Treasury yield index (^TYX, via Yahoo); FRED DGS20 unavailable"}
    except Exception as e:
        return {"rate": None, "date": None, "source": f"no long-bond yield ({e})"}

def risk_free(as_of):
    try:
        r = get("https://fred.stlouisfed.org/graph/fredgraph.csv", params={"id": "DGS10", "cosd": (datetime.date.fromisoformat(as_of) - datetime.timedelta(days=20)).isoformat(), "coed": as_of}, headers={"User-Agent": "Mozilla/5.0"}, gap=0.3, tries=2, timeout=20)
        rows = [x for x in csv.reader(io.StringIO(r.text))][1:]; rows = [(d, float(v)) for d, v in rows if v not in (".", "")]
        d, v = rows[-1]; return {"rate": round(v / 100, 5), "date": d, "source": "FRED DGS10 (10-year U.S. Treasury, constant maturity)"}
    except Exception as e:
        fred_err = e
    try:  # fallback: Cboe 10-year Treasury yield index (^TNX quotes the yield in percent)
        px = [p for p in yahoo_closes("^TNX", years=years_back(as_of, 1)) if p[0] <= as_of]
        d, v, _ = px[-1]; return {"rate": round(v / 100, 5), "date": d, "source": "Cboe 10-year U.S. Treasury yield index (^TNX, via Yahoo); FRED DGS10 unavailable"}
    except Exception as e:
        return {"rate": None, "date": None, "source": f"FRED unavailable ({fred_err}); ^TNX unavailable ({e}); set the risk-free rate on the Assumptions tab"}

# ICE BofA U.S. corporate and high-yield index effective yields by rating bucket, on FRED
ICE_BOFA = (("AA", "BAMLC0A2CAAEY"), ("A", "BAMLC0A3CAEY"), ("BBB", "BAMLC0A4CBBBEY"), ("BB", "BAMLH0A1HYBBEY"), ("B", "BAMLH0A2HYBEY"), ("CCC", "BAMLH0A3HYCEY"))

def credit_yields(as_of):
    """What new debt cost on as_of for each rating bucket: the ICE BofA index effective yield (yield to worst of the bonds in
    the index), last value on or before as_of. The model picks the bucket for the target's implied rating. Empty grid if FRED is unreachable."""
    grid, missing = [], []
    for rating, sid in ICE_BOFA:
        try:   # no browser User-Agent: FRED stalls a bare "Mozilla/5.0" from a non-browser client. One missing bucket does not sink the rest
            r = get("https://fred.stlouisfed.org/graph/fredgraph.csv", params={"id": sid, "cosd": (datetime.date.fromisoformat(as_of) - datetime.timedelta(days=20)).isoformat(), "coed": as_of}, gap=0.3, tries=3, timeout=60)
            rows = [(d, float(v)) for d, v in list(csv.reader(io.StringIO(r.text)))[1:] if v not in (".", "") and d <= as_of]
            d, v = rows[-1]; grid.append({"rating": rating, "yield": round(v / 100, 5), "date": d, "series": sid})
        except Exception as e: missing.append(f"{rating} ({str(e)[:120]})")
    src = "ICE BofA US Corporate and High Yield index effective yields by rating (FRED)"
    if missing: src += "; unavailable: " + ", ".join(missing) + (" (the cost of debt falls back to LTM interest / debt)" if not grid else "")
    return {"grid": grid, "source": src}

# ---- companies -----------------------------------------------------------------------------------------------------
def ticker_map():
    j = sec_json("https://www.sec.gov/files/company_tickers.json")
    return {v["ticker"].upper(): (int(v["cik_str"]), v["title"]) for v in j.values()}

def point_in_time(facts, as_of):
    """The company facts as they stood on as_of: every fact filed after it is dropped (a later 10-K's restatement included)."""
    if not as_of: return facts
    out = {k: v for k, v in facts.items() if k != "facts"}; out["facts"] = {}
    for ns, tags in facts.get("facts", {}).items():
        for tag, node in tags.items():
            units = {u: [e for e in rows if (e.get("filed") or "9999") <= as_of] for u, rows in node.get("units", {}).items()}
            units = {u: rows for u, rows in units.items() if rows}
            if units: out["facts"].setdefault(ns, {})[tag] = {**node, "units": units}
    return out

def name_as_of(sub, as_of):
    """The registrant's name on as_of (a company taken private is often renamed afterwards)."""
    for f in sorted(sub.get("formerNames") or [], key=lambda f: f.get("to") or ""):
        if as_of and (f.get("from") or "")[:10] <= as_of <= (f.get("to") or "")[:10]: return f["name"]
    return sub.get("name")

def company(ticker, cik, mkt, as_of, light=False, log=print):
    sub = sec_json(f"https://data.sec.gov/submissions/CIK{cik:010d}.json")
    facts = point_in_time(sec_json(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"), as_of)
    hist, L, bal = financials(facts, years=2 if light else 5)
    sh, shs = shares_out(facts)
    rec = {"ticker": ticker, "cik": cik, "name": name_as_of(sub, as_of), "sic": sub.get("sic"), "sic_description": sub.get("sicDescription"),
           "exchange": (sub.get("exchanges") or [None])[0], "fiscal_year_end": sub.get("fiscalYearEnd"), "state_of_incorporation": sub.get("stateOfIncorporation"),
           "annual": hist, "ltm": L, "balance": bal, "shares_out_mm": sh, "shares_source": shs, "warnings": []}
    stale = not shs.get("as_of") or not bal.get("as_of") or days(shs["as_of"], bal["as_of"]) > 100
    if not light or stale: cover_classes(rec, sub, cik, as_of, log)
    sa, ba = (rec.get("shares_source") or {}).get("as_of"), bal.get("as_of")
    if rec.get("shares_out_mm") and sa and ba and days(sa, ba) > 100:
        warn(rec, f"the share count ({rec['shares_out_mm']:,.1f}mm) is as of {sa}, more than 100 days before the latest balance sheet ({ba}): it is likely stale; check the latest 10-Q cover page")
    if not rec.get("shares_out_mm"): warn(rec, "no share count found in XBRL")
    debt_check(rec)
    try: rec["price"] = price_block(ticker.replace(".", "-"), mkt, as_of)
    except Exception as e: rec["price"] = None; rec.setdefault("notes", []).append(str(e))
    if light: rec.pop("annual")
    else: management_figures(rec, cik, as_of, log)
    for w in rec["warnings"]: log(f"  WARNING {ticker}: {w}")
    return rec

def warn(rec, msg): rec.setdefault("warnings", []).append(msg)

def latest_periodic(sub, as_of):
    """The latest 10-Q or 10-K filed on or before as_of: (filed, accession, primary document) or None."""
    r = sub["filings"]["recent"]
    rows = [(d, a, doc) for f, d, a, doc in zip(r["form"], r["filingDate"], r["accessionNumber"], r["primaryDocument"]) if f in ("10-Q", "10-K", "10-KT") and (not as_of or d <= as_of)]
    return max(rows) if rows else None

def instance_cover(cik, acc):
    """Cover-page share counts from a filing's XBRL instance, by share class: [(class member or None, shares, as_of)], and the
    instance's URL. The company facts API drops facts that carry a dimension, so a company that tags its cover count by class
    (most dual-class and Up-C issuers) has no current count there; the instance has every class."""
    base = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc.replace('-', '')}"
    items = [i["name"] for i in sec_json(f"{base}/index.json")["directory"]["item"]]
    inst = [n for n in items if n.endswith("_htm.xml")] or [n for n in items if n.endswith(".xml") and not re.search(r"_(cal|def|lab|pre)\.xml$|FilingSummary", n)]
    if not inst: return [], None
    url = f"{base}/{inst[0]}"; x = get(url, headers={"User-Agent": sec_ua()}).text
    ctx = {}
    for m in re.finditer(r'<(?:xbrli:)?context\b[^>]*\bid="([^"]+)"[^>]*>(.*?)</(?:xbrli:)?context>', x, re.S):
        mem = re.findall(r'<xbrldi:explicitMember[^>]*dimension="([^"]+)"[^>]*>\s*([^<\s]+)', m.group(2))
        inst_d = re.search(r"<(?:xbrli:)?instant>\s*([^<\s]+)", m.group(2))
        ctx[m.group(1)] = (mem, inst_d.group(1) if inst_d else None)
    out = []
    for m in re.finditer(r'<dei:EntityCommonStockSharesOutstanding\b[^>]*contextRef="([^"]+)"[^>]*>\s*([\d.]+)\s*<', x):
        mem, d = ctx.get(m.group(1), ([], None))
        cls = next((v for dim, v in mem if "ClassOfStock" in dim), None) if mem else None
        if mem and not cls: continue                      # some other dimension (a co-registrant): not this issuer's shares
        out.append((cls, float(m.group(2)), d))
    return out, url

def upc_class(classes, nci, equity_parent, tol=0.10):
    """(class, shares, NCI fraction) for the share class that marks an Up-C, or None: with two or more classes and NCI on the
    books, a class other than the largest whose fraction of all shares is within tol of NCI / (NCI + parent equity)."""
    total = sum(v for _, v in classes)
    if len(classes) < 2 or not total or nci <= 0 or not equity_parent or nci + equity_parent <= 0: return None
    f = nci / (nci + equity_parent)
    for c, v in sorted(classes, key=lambda x: x[1])[:-1]:
        if abs(v / total - f) <= tol: return c, v, f
    return None

def cover_classes(rec, sub, cik, as_of, log=print):
    """Shares outstanding from the latest periodic filing's cover page, every class summed, replacing a stale or single-class
    count from the company facts. An Up-C (a public holding company whose operating units are held partly by pre-IPO owners,
    who also hold non-economic Class B/V shares, one per unit) is recognized by its own figures: a share class whose fraction
    of the total is within 10 points of the noncontrolling interest's fraction of total book equity. The units are exchangeable
    1:1, so the shares are counted as converted and that NCI is not deducted (it would be counted twice)."""
    lp = latest_periodic(sub, as_of)
    if not lp: return
    try: rows, url = instance_cover(cik, lp[1])
    except Exception as e: log(f"  cover page of {lp[1]} not read: {e}"); return
    if not rows: return
    d = max(r[2] or "" for r in rows); rows = [r for r in rows if (r[2] or "") == d]
    total = sum(v for _, v, _ in rows) / 1e6
    if not total: return
    old, olds = rec.get("shares_out_mm"), rec.get("shares_source") or {}
    classes = [(c or "common", v / 1e6) for c, v, _ in rows]
    rec["shares_out_mm"] = total
    rec["shares_source"] = {"tag": "dei:EntityCommonStockSharesOutstanding", "as_of": d, "accn": lp[1], "form": "10-Q/10-K cover", "filed": lp[0],
                            "basis": "shares on the latest cover page" + (", all classes: " + ", ".join(f"{c.split(':')[-1]} {v:,.1f}" for c, v in classes) if len(classes) > 1 else ""),
                            "classes": classes, "url": url}
    if old and abs(old / total - 1) > 0.05:
        log(f"  shares: cover page of {lp[0]} gives {total:,.1f}mm (company facts had {old:,.1f}mm as of {olds.get('as_of')})")
    B = rec["balance"]; nci, eq = B.get("nci") or 0, B.get("equity_parent")
    hit = upc_class(classes, nci, eq)
    if hit:
        c, v, f_nci = hit; B["nci_book"] = nci; B["nci"] = 0
        B.setdefault("notes", []).append(f"Up-C: {c.split(':')[-1]} ({v:,.1f}mm, {v / total:.0%} of all shares) matches the noncontrolling interest's {f_nci:.0%} of book equity: "
                                         f"those holders own exchangeable units, counted here as converted shares; book NCI of {nci:,.1f} not deducted")
        rec["shares_source"]["basis"] += "; as-converted (Up-C units exchangeable 1:1)"
        log(f"  Up-C: {c.split(':')[-1]} {v:,.1f}mm counted as converted; book NCI {nci:,.1f} not deducted")

def debt_check(rec):
    """A debt figure the income statement contradicts: LTM interest above 25% of reported debt means a debt line was missed.
    Interest below 0.5% of revenue is ignored (lease, commitment-fee and other noise on a company with little debt)."""
    B, LV = rec["balance"], rec["ltm"]["values"]; i = LV.get("interest") or 0; d = B.get("debt") or 0
    if i <= 0 or i <= 0.25 * d or i < 0.005 * (LV.get("revenue") or 0): return
    rate = f"{i / d:.0%} implied rate" if d > 0 else "no debt recorded"
    warn(rec, f"debt of {d:,.1f} cannot carry LTM interest of {i:,.1f} ({rate}): a debt line item was likely missed; check the balance sheet and set debt on the Assumptions tab")

def management_figures(rec, cik, as_of, log=print):
    """Management's LTM Adjusted EBITDA from the earnings releases filed by as_of (earnings_release.py). Finding none is a data
    warning, never silent: the management case is then not built and every analysis rests on reported EBITDA.
    An as-converted share count in the release above the cover-page count, with NCI still on the balance sheet, is an Up-C the
    cover page did not reveal: the exchangeable units are counted as shares and their book NCI is not deducted."""
    import earnings_release
    rev = (rec.get("ltm") or {}).get("values", {}).get("revenue")
    try: got = earnings_release.find(cik, as_of, revenue=rev, log=log)
    except Exception as e: got = {"ltm_adj_ebitda": None, "reason": f"earnings releases not read ({type(e).__name__}: {e})", "searched": []}
    if not got.get("ltm_adj_ebitda"):
        rec["management_search"] = got
        warn(rec, f"no management Adjusted EBITDA found in the earnings releases filed by {as_of} ({got.get('reason')}; searched {len(got.get('searched') or [])} release(s)): "
                  "the management case is not built and every analysis rests on reported EBITDA, which a banker would not use; supply the figure by hand if the company reports one")
        return
    rec["management"] = got
    m = got["ltm_adj_ebitda"]; log(f"  management LTM Adjusted EBITDA {m['value']:,.1f} ({m['method']})" + ("; after noncontrolling interests" if got.get("nci_basis") else ""))
    ac = (got.get("as_converted_shares") or {}).get("value"); B = rec["balance"]
    if ac and rec.get("shares_out_mm") and (B.get("nci") or 0) > 0 and ac > rec["shares_out_mm"] * 1.05:
        rec["shares_source"] = {"basis": f"fully diluted shares on an as-converted basis (Class A plus units exchangeable 1:1), from the earnings release: \"{got['as_converted_shares']['quote']}\"; cover-page count was {rec['shares_out_mm']:.1f}",
                                "form": got["source"]["form"], "accn": got["source"]["accn"], "filed": got["source"]["filed"], "as_of": got["source"]["filed"], "tag": "earnings release"}
        rec["shares_out_mm"] = ac; B["nci_book"] = B.get("nci"); B["nci"] = 0
        B.setdefault("notes", []).append(f"Up-C: book noncontrolling interest of {B['nci_book']:,.1f} is the exchangeable units already counted in the as-converted shares; not deducted")
        log(f"  Up-C: {ac:.1f}mm as-converted shares; book NCI {B['nci_book']:,.1f} not deducted")

def sic_candidates(sic, tmap, exclude_cik):
    r = get("https://www.sec.gov/cgi-bin/browse-edgar", params={"action": "getcompany", "SIC": sic, "type": "10-K", "owner": "include", "count": 100}, headers={"User-Agent": sec_ua()})
    ciks = {int(c) for c in re.findall(r"CIK=(\d{10})", r.text)}
    by_cik = {}
    for t, (c, name) in tmap.items():
        if c in ciks and c != exclude_cik and "-" not in t and len(t) <= 5: by_cik.setdefault(c, t)  # first listed ticker; skips preferred/warrant lines
    return [(t, c) for c, t in by_cik.items()]

def pick_peers(target, cands, mkt, as_of, max_peers, log):
    rev0 = target["ltm"]["values"].get("revenue") or 0; scored = []
    for t, c in cands[:30]:
        try: p = company(t, c, mkt, as_of, light=True, log=log)
        except Exception as e: log(f"  skip {t}: {e}"); continue
        rev = p["ltm"]["values"].get("revenue"); eb = p["ltm"]["values"].get("ebit")
        if not rev or not p.get("price") or not p.get("shares_out_mm") or rev0 <= 0: log(f"  skip {t}: missing revenue, price or shares"); continue
        ratio = rev / rev0
        if not 0.2 <= ratio <= 5: log(f"  skip {t}: revenue {ratio:.2f}x the target's"); continue
        scored.append((abs(math.log(ratio)), t, p)); log(f"  candidate {t} {p['name'][:40]} revenue {ratio:.2f}x")
    scored.sort(key=lambda x: x[0]); return [p for _, _, p in scored[:max_peers]]

def analyst_targets(path, as_of, window_days=120):
    """Research analyst price targets from a JSON file the user supplies (no free public source has them): a list of
    {firm, date, target, source}, or {"items": [...], "source": ...}. Only targets published on or before the cutoff, within
    window_days of it, the latest per firm, are kept; each must say where it was published."""
    raw = json.loads(Path(path).read_text()); items = raw["items"] if isinstance(raw, dict) else raw
    lo = (datetime.date.fromisoformat(as_of) - datetime.timedelta(days=window_days)).isoformat(); latest = {}
    for it in items:
        if not it.get("source"): raise SystemExit(f"--targets: {it.get('firm')} {it.get('date')} gives no source")
        if lo <= it["date"] <= as_of and (it["firm"] not in latest or it["date"] > latest[it["firm"]]["date"]): latest[it["firm"]] = it
    kept = sorted(latest.values(), key=lambda x: x["date"])
    return {"items": kept, "window": [lo, as_of], "dropped": len(items) - len(kept),
            "basis": f"{len(kept)} price targets published {kept[0]['date'] if kept else lo} to {kept[-1]['date'] if kept else as_of} (latest per firm, {window_days} days to {as_of}), from {(str(path) if not isinstance(raw, dict) else raw.get('source', str(path))).rstrip('.')}."}

def text_peers(tgt, tmap, cik, mkt, as_of, max_peers, log=print):
    """Peers ranked by the similarity of their 10-K business descriptions to the target's (peer_text.py), from listed companies
    in the target's SIC code widened to its group and major group, sized 0.1x-20x the target's revenue. The most similar
    candidates are fetched in order; one without positive LTM EBITDA, a price or a share count is passed over."""
    import peer_text
    rev = tgt["ltm"]["values"].get("revenue")
    if not rev or rev <= 0 or not tgt.get("sic"): return [], None
    try:
        U = peer_text.universe(tgt["sic"], tmap, cik, rev, as_of, log); R = peer_text.rank(cik, U, as_of, log)
    except Exception as e: log(f"text-ranked peers failed ({type(e).__name__}: {e})"); return [], None
    scope = {c: sc for _, c, _, sc in U}; chosen, sims = [], []
    for sim, t, c in R:
        if len(chosen) >= max_peers or sim <= 0: break
        try: p = company(t, c, mkt, as_of, light=True, log=log)
        except Exception as e: log(f"  skip {t}: {e}"); continue
        v = p["ltm"]["values"]; eb = (v.get("ebit") or 0) + (v.get("da") or 0) + (v.get("sbc") or 0)
        if not p.get("price") or not p.get("shares_out_mm") or not v.get("revenue") or eb <= 0: log(f"  skip {t}: missing price, shares or revenue, or EBITDA not positive"); continue
        p["similarity"] = sim; chosen.append(p); sims.append(sim); log(f"  peer {t} {p['name'][:40]} similarity {sim:.3f} ({scope.get(c)})")
    scopes = sorted({scope.get(p["cik"]) for p in chosen})
    basis = (f"the {len(chosen)} listed companies whose latest 10-K business description (Item 1) is most similar to the target's (TF-IDF cosine, "
             f"{min(sims) if sims else 0:.2f}-{max(sims) if sims else 0:.2f}), from {len(U)} candidates in {'; '.join(s for s in scopes if s)} with revenue 0.1x-20x the target's; text-based industry peers after Hoberg and Phillips (2016)")
    return chosen, basis

def sic_peers(tgt, tmap, cik, mkt, as_of, max_peers, log=print):
    """The earlier rule, kept as the fallback when 10-K text is unavailable: same SIC, revenue 0.2x-5x, closest by revenue."""
    cands = sic_candidates(tgt["sic"], tmap, cik); log(f"SIC {tgt['sic']}: {len(cands)} listed candidates")
    chosen = pick_peers(tgt, cands, mkt, as_of, max_peers, log); basis = f"same SIC code ({tgt['sic']} {tgt['sic_description']}), revenue within 0.2x-5x of the target's, closest {max_peers} by revenue"
    if len(chosen) < 3 and tgt.get("sic"):          # thin set: widen to the SIC industry group (same first three digits)
        seen = {c for _, c in cands}; more = []
        for d in range(10):
            code = f"{str(tgt['sic'])[:3]}{d}"
            if code == str(tgt["sic"]): continue
            try: more += [(t, c) for t, c in sic_candidates(code, tmap, cik) if c not in seen]
            except Exception as e: log(f"  SIC {code}: {e}")
        log(f"only {len(chosen)} peers in SIC {tgt['sic']}; widening to SIC {str(tgt['sic'])[:3]}x: {len(more)} more candidates")
        chosen = sorted(chosen + pick_peers(tgt, more, mkt, as_of, max_peers - len(chosen), log), key=lambda p: abs(math.log(p["ltm"]["values"]["revenue"] / tgt["ltm"]["values"]["revenue"])))
        basis = f"SIC industry group {str(tgt['sic'])[:3]}x (own code {tgt['sic']} {tgt['sic_description']} had fewer than three), revenue within 0.2x-5x of the target's, closest {max_peers} by revenue"
    return chosen, basis

def run(ticker, out, peers=None, max_peers=6, as_of=None, log=print, cik=None, precedents=True, precedent_file=None, targets_file=None, precedent_years=10):
    as_of = as_of or datetime.date.today().isoformat(); ticker = ticker.upper()
    tmap = ticker_map()
    if cik: cik = int(cik)
    elif ticker in tmap: cik, _ = tmap[ticker]
    else: raise SystemExit(f"{ticker} is not in the SEC ticker list (company_tickers.json); give --cik for a delisted company")
    mkt, msrc = closes("^GSPC", years_back(as_of, BETA_YEARS)); log(f"S&P 500 history: {len(mkt)} days ({msrc})")
    tgt = company(ticker, cik, mkt, as_of); log(f"{ticker} CIK {cik} {tgt['name']} SIC {tgt['sic']} {tgt['sic_description']}")
    if peers:
        chosen = []
        for t in peers:
            t = t.strip().upper()
            if t not in tmap: log(f"  peer {t} not in the SEC ticker list; skipped"); continue
            chosen.append(company(t, tmap[t][0], mkt, as_of, light=True))
        basis = "named by the user (--peers)"
    else:
        chosen, basis = text_peers(tgt, tmap, cik, mkt, as_of, max_peers, log)
        if len(chosen) < 3:
            log(f"text-ranked peers: {len(chosen)}; falling back to the SIC-and-size rule")
            chosen, basis = sic_peers(tgt, tmap, cik, mkt, as_of, max_peers, log)
    doc = {"schema": SCHEMAS["company"], "as_of": as_of, "units": "$ in millions, shares in millions, per-share in $", "target": tgt,
           "peers": chosen, "peer_basis": basis, "market": {"risk_free": risk_free(as_of), "long_rate": long_rate(as_of), "credit_yields": credit_yields(as_of), "index": "S&P 500 (^GSPC)"}}
    deals, pbasis = [], None
    if precedents:
        import precedent_deals
        B = tgt["balance"]; ev = (tgt.get("price") or {}).get("last", 0) * (tgt.get("shares_out_mm") or 0) + B["debt"] - B["cash"] + (B.get("nci") or 0)
        try: deals, pbasis = precedent_deals.find(tgt, chosen, as_of, precedent_years, min_ev=0.1 * ev if ev > 0 else None, log=log)
        except Exception as e: log(f"precedent search failed ({type(e).__name__}: {e}); no precedent transactions analysis")
    if precedent_file:
        import precedent_deals
        named = precedent_deals.manual(precedent_file, as_of); deals = named + [d for d in deals if d["cik"] not in {x.get("cik") for x in named}]
        pbasis = (pbasis + "; plus " if pbasis else "") + f"{len(named)} deal(s) named by the user ({precedent_file})"
    doc["precedents"] = deals; doc["precedent_basis"] = pbasis
    if targets_file: doc["analyst_targets"] = analyst_targets(targets_file, as_of); log(f"analyst targets: {doc['analyst_targets']['basis']}")
    p = save(doc, Path(out) / "company.json"); log(f"wrote {p} ({len(chosen)} peers)"); return doc

if __name__ == "__main__":
    ap = argparse.ArgumentParser(); ap.add_argument("ticker"); ap.add_argument("out"); ap.add_argument("--peers", default=None); ap.add_argument("--max-peers", type=int, default=6); ap.add_argument("--as-of", default=None); ap.add_argument("--cik", default=None)
    ap.add_argument("--no-precedents", action="store_true"); ap.add_argument("--precedent-deals"); ap.add_argument("--targets")
    a = ap.parse_args(); run(a.ticker, a.out, a.peers.split(",") if a.peers else None, a.max_peers, a.as_of, cik=a.cik, precedents=not a.no_precedents, precedent_file=a.precedent_deals, targets_file=a.targets)
