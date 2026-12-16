"""Management's non-GAAP figures from the target's earnings releases (8-K Item 2.02 exhibits) filed on or before the as-of date.
XBRL carries no non-GAAP measures, so the releases are the only public source of the Adjusted EBITDA a banker uses.

  find(cik, as_of, revenue=None) -> {"ltm_adj_ebitda": {value, quote, method, ...}, "as_converted_shares": {...},
                                     "nci_basis": bool, "source": {...}, "searched": [...]}
                                    or {"ltm_adj_ebitda": None, "searched": [...], "reason": "..."} when nothing usable is found

How the LTM figure is read, most direct first (each result carries the sentence or table row it came from):
  1. stated   the release states a trailing-twelve-month figure ("LTM Adj. EBITDA $235.3", a TTM column, "trailing twelve
              months Adjusted EBITDA of $219.3 million")
  2. fiscal   the latest release is the fourth-quarter release: its fiscal-year column is the LTM
  3. rolled   LTM = last fiscal year + current year-to-date - prior year-to-date, the same roll-forward the XBRL LTM uses
              (fetch_company.ltm): the year-to-date pair from the latest release's reconciliation table, the fiscal year from the
              latest fourth-quarter release before it
Tables are found by their "Adjusted EBITDA" row (also "Adj. EBITDA", "Consolidated Adjusted EBITDA"); where one release has
several (segment tables), the reconciliation table (the one with a net income or pre-tax income row) wins. Column periods
come from the header ("Three Months Ended", "Six Months Ended", "13 weeks", "Year Ended", "Fiscal 2025", "TTM"); units from
the header or the lines above it ("in thousands", "in millions"), else from a plausibility test against LTM revenue.

nci_basis is True when the reconciliation subtracts net income attributable to noncontrolling interests: management's
Adjusted EBITDA is then the company's share only, and the enterprise-value bridge must not deduct noncontrolling interest
again (build_model reads it).

Nothing found is never silent: the result says what was searched and why nothing was usable, and fetch_company records it
as a data warning that the model, the book and the backtest scorecard all show. The parsers take text, so the tests run
them without the network."""
import re, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent)); sys.path.insert(1, str(Path(__file__).resolve().parent.parent))

NUM = r"\(?\$?\s?\(?-?\d[\d,]*(?:\.\d+)?\)?\$?"
ADJ = r"(?:Consolidated\s+|Total\s+)?Adj(?:usted|\.)?\s+EBITDA"
LTM_WORDS = r"(?:LTM|TTM|L12M|trailing[- ]twelve[- ]months?|last[- ]twelve[- ]months?|trailing[- ]12[- ]months?|last[- ]12[- ]months?|trailing[- ]52[- ]weeks?|last[- ]52[- ]weeks?)"
STATED = [  # a sentence or a row that states the trailing figure outright
    rf"{LTM_WORDS}\s+{ADJ}\b(?:\s*\([^()$]{{0,20}}\)\s*\d?)?[^$\d|]{{0,40}}(?:of|was|totaled|totalled|were|is|:)?\s*(?:approximately\s+)?\$\s?(\d[\d,]*(?:\.\d+)?)\s*(billion|million|bn|mm|m)?\b",
    rf"{ADJ}\s+(?:for|over)\s+the\s+{LTM_WORDS}[^$\d|]{{0,30}}(?:of|was|totaled|totalled)?\s*(?:approximately\s+)?\$\s?(\d[\d,]*(?:\.\d+)?)\s*(billion|million|bn|mm|m)?\b",
    rf"(?im)^\|\s*{LTM_WORDS}\s+{ADJ}[^|]{{0,30}}\|\s*\$?\s?(\d[\d,]*(?:\.\d+)?)()",
]
SHARES = r"(?im)^\|\s*(?:Fully )?Diluted Shares[^|]{0,40}as[- ]converted basis[^|]{0,20}\|\s*(\d[\d,]*(?:\.\d+)?)\s*\|"
ROW = re.compile(rf"^\|\s*{ADJ}\s*(?:\(\s*\d\s*\)|\d)?\s*\|", re.I)
NOT_TOTAL = re.compile(r"margin|per share|%|related to|attributable to unconsolidated|growth|guidance|less\b|excluding", re.I)
PERIODS = [(3, r"three[- ]months?|quarter(?:s)?\s+ended|13[- ]weeks?|thirteen weeks|\bQ[1-4]\b"), (6, r"six[- ]months?|26[- ]weeks?|twenty-six weeks"),
           (9, r"nine[- ]months?|39[- ]weeks?|thirty-nine weeks"), (12, r"twelve[- ]months? ended|year(?:s)? ended|fiscal year|52[- ]weeks?|53[- ]weeks?|full[- ]year|\bFY\s?\d{2,4}\b")]
TTM_COL = re.compile(rf"\b{LTM_WORDS}\b", re.I)

def num(s):
    """'$116,740' -> 116740.0; '(22,115)' / '$(22.1)' / '22.1$' -> negative or positive as written; None if not a number."""
    s = s.strip().replace("$", "").replace(" ", "")
    if s in ("", "—", "-", "–", "nm", "NM", "n/a"): return None
    neg = s.startswith("(") and s.endswith(")")
    s = s.strip("()")
    if not re.fullmatch(r"-?\d[\d,]*(?:\.\d+)?", s): return None
    v = float(s.replace(",", "")); return -v if neg else v

def cells(line): return [c.strip() for c in line.strip().strip("|").split("|")]

def tables(text):
    """Pipe tables in html_to_text output: [(context lines above, table lines)]."""
    lines = text.splitlines(); out = []; i = 0
    while i < len(lines):
        if lines[i].lstrip().startswith("|"):
            j = i
            while j < len(lines) and lines[j].lstrip().startswith("|"): j += 1
            out.append((lines[max(0, i - 4):i], lines[i:j])); i = j
        else: i += 1
    return out

def scale_of(ctx):
    t = " ".join(ctx).lower()
    t = re.sub(r"(?:shares?|units?|share data|per[- ]share amounts?)[^,;)]{0,25}\bin (?:thousands|millions)|in (?:thousands|millions)[^,;)]{0,10}(?:of )?shares", " ", t)
    m = re.search(r"(?:dollars|\$|amounts?)\s*(?:are\s+)?in (thousands|millions|billions)", t)
    if m: return {"thousands": 0.001, "millions": 1.0, "billions": 1000.0}[m.group(1)]
    if re.search(r"in thousands|\$\s?000s?\b|\(000s?\)|thousands of", t): return 0.001
    if re.search(r"in millions|\$\s?mm\b|\$ in millions|millions of|\(\$m\)|\$m\b", t): return 1.0
    if re.search(r"in billions", t): return 1000.0
    return None

def header_periods(head):
    """Ordered period lengths (months) named in the header lines, one per column group, and whether a TTM column is named."""
    t = " | ".join(head); found = []
    for months, rx in PERIODS:
        for m in re.finditer(rx, t, re.I): found.append((m.start(), months))
    found.sort(); seq = []
    for _, mo in found:
        if not seq or seq[-1] != mo: seq.append(mo)
    return seq, bool(TTM_COL.search(t))

def table_reads(ctx, rows):
    """Adjusted EBITDA reads from one table: {"row": ..., "values": [...], "periods": [...], "ttm_col": bool, "scale": ..., "recon": bool, "nci": bool}."""
    out = []; first_num = None
    for k, line in enumerate(rows):
        cs = cells(line)
        if first_num is None and sum(num(c) is not None for c in cs[1:]) >= 1 and not re.fullmatch(r"(?:19|20)\d\d", cs[1] if len(cs) > 1 else ""):
            first_num = k
        if not ROW.match(line) or NOT_TOTAL.search(cs[0]): continue
        vals = [num(c) for c in cs[1:]]; vals = [v for v in vals if v is not None]
        if not vals: continue
        head = rows[:first_num if first_num is not None and first_num <= k else k]
        periods, ttm = header_periods(ctx[-2:] + head)
        years = [int(y) for h in head for y in re.findall(r"\b(20\d\d)\b", h)]
        body = " ".join(cells(r)[0] for r in rows).lower()
        out.append({"row": re.sub(r"\s+", " ", line.strip())[:200], "values": vals, "periods": periods, "ttm_col": ttm, "years": years,
                    "scale": scale_of(ctx + head), "recon": bool(re.search(r"net (?:income|loss|earnings)|income (?:\(loss\) )?before|loss before", body)),
                    "nci": bool(re.search(r"non-?controlling interests?|minority interests?", body)) and bool(re.search(r"attributable to non-?controlling|non-?controlling interests? (?:in|share)|minority interest", body)),
                    "head": " | ".join(h.strip() for h in head)[:200]})
    return out

def columns(read):
    """Map a table read to {months: (current, prior)} by its header: column groups in header order, two columns each (current
    year first, as releases print them, unless the header years run oldest first)."""
    v, P = read["values"], read["periods"]
    if read["ttm_col"]:
        return {"ttm": v[-1]}
    asc = len(read["years"]) >= 2 and read["years"][0] < read["years"][1]
    if not P: return {}
    if len(v) == 2 * len(P):
        out = {}
        for i, mo in enumerate(P):
            a, b = v[2 * i], v[2 * i + 1]
            out.setdefault(mo, (b, a) if asc else (a, b))
        return out
    if len(P) == 1 and len(v) >= 2:          # e.g. a summary table with a change column: | 47.9 | 45.1 | 6.2% |
        a, b = v[0], v[1]; return {P[0]: (b, a) if asc else (a, b)}
    if len(P) == 1 and len(v) == 1: return {P[0]: (v[0], None)}
    return {}

def plausible(x, revenue):
    """A positive figure between 0.5% and 105% of LTM revenue (when revenue is known): catches a units misread either way."""
    return x is not None and x > 0 and (revenue is None or revenue * 0.005 <= x <= revenue * 1.05)

def to_mm(x, scale, revenue):
    """Units: the stated scale when the table gives one, else the scale (thousands or millions) that makes the value plausible against LTM revenue."""
    if x is None: return None
    if scale is not None: return x * scale
    for s in (1.0, 0.001, 1e-6):
        if plausible(x * s, revenue): return x * s
    return x

def parse(text, revenue=None):
    """One release's reads: {"stated": {...} or None, "periods": {months: (cur, prior, scale, quote)}, "nci": bool, "shares": {...}}."""
    out = {"stated": None, "periods": {}, "nci": False}
    for rx in STATED:
        for m in re.finditer(rx, text, re.I):
            unit = (m.group(2) or "").lower()
            raw = float(m.group(1).replace(",", ""))
            v = raw * (1000 if unit in ("billion", "bn") else 1) if unit else to_mm(raw, None, revenue)
            if plausible(v, revenue):
                out["stated"] = {"value": round(v, 3), "quote": re.sub(r"\s+", " ", m.group(0)).strip()[:240], "method": "stated"}; break
        if out["stated"]: break
    reads = [r for ctx, rows in tables(text) for r in table_reads(ctx, rows)]
    reads.sort(key=lambda r: (not r["recon"],))          # reconciliation tables first; segment tables after
    for r in reads:
        if r["recon"] and r["nci"]: out["nci"] = True
        cols = columns(r)
        if "ttm" in cols:
            v = to_mm(cols["ttm"], r["scale"], revenue)
            if plausible(v, revenue) and not out["stated"]: out["stated"] = {"value": round(v, 3), "quote": f"{r['head']} … {r['row']}"[:240], "method": "stated (TTM column)"}
            continue
        for mo, (cur, prior) in cols.items():
            if mo in out["periods"]: continue
            c, p = to_mm(cur, r["scale"], revenue), to_mm(prior, r["scale"], revenue)
            c, p = (None if x is None else round(x, 6) for x in (c, p))
            if plausible(c, revenue): out["periods"][mo] = (c, p, f"{r['head']} … {r['row']}"[:240])
    m = re.search(SHARES, text)
    if m: out["shares"] = {"value": float(m.group(1).replace(",", "")), "quote": re.sub(r"\s+", " ", m.group(0)).strip()[:200]}
    return out

def ltm_from(latest, older):
    """LTM Adjusted EBITDA from the latest release's reads and older releases' reads [(filed, reads)], most direct method first."""
    if latest["stated"]: return dict(latest["stated"])
    P = latest["periods"]
    if 12 in P and not any(m in P for m in (6, 9)):
        c, _, q = P[12]; return {"value": round(c, 3), "quote": q, "method": "fiscal year (fourth-quarter release)"}
    ytd = max((m for m in P if m in (3, 6, 9)), default=None)
    if ytd is None: return None
    cur, prior, q = P[ytd]
    if prior is None: return None
    for filed, R in older:
        if 12 in R["periods"]:
            fy, _, fq = R["periods"][12]
            return {"value": round(fy + cur - prior, 3), "quote": f"FY {fq} | YTD {q}"[:400], "method": f"rolled: fiscal year {fy:,.1f} (release filed {filed}) + {ytd}-month YTD {cur:,.1f} - prior-year YTD {prior:,.1f}",
                    "fy": fy, "ytd": cur, "ytd_prior": prior, "ytd_months": ytd, "fy_filed": filed}
    return None

def releases(cik, as_of, n=6):
    """The n latest 8-K filings with Item 2.02 filed on or before as_of: [(filed, accession, primary document)]."""
    from common import sec_json
    sub = sec_json(f"https://data.sec.gov/submissions/CIK{int(cik):010d}.json"); r = sub["filings"]["recent"]
    rows = [(d, a, doc) for f, d, a, doc, it in zip(r["form"], r["filingDate"], r["accessionNumber"], r["primaryDocument"], r.get("items", [""] * len(r["form"])))
            if f == "8-K" and "2.02" in (it or "") and (not as_of or d <= as_of)]
    return sorted(rows, reverse=True)[:n]

def read_release(cik, acc, primary, revenue, log=print):
    """All exhibits of one release read and merged: [(doc, reads)] best first, and the merged reads."""
    from common import sec_json, get, sec_ua
    from edgar_precedents import html_to_text
    base = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc.replace('-', '')}"
    idx = sec_json(f"{base}/index.json")
    docs = [i["name"] for i in idx["directory"]["item"] if i["name"].lower().endswith((".htm", ".html")) and i["name"] != primary
            and not re.match(r"R\d+\.htm", i["name"]) and "index" not in i["name"].lower()]
    docs.sort(key=lambda n: (0 if re.search(r"ex-?99|press|release|earning", n, re.I) else 1, n))
    merged = {"stated": None, "periods": {}, "nci": False, "docs": []}
    for doc in docs[:4]:
        try: text = html_to_text(get(f"{base}/{doc}", headers={"User-Agent": sec_ua()}).text)
        except Exception as e: log(f"  earnings release {acc} {doc}: {e}"); continue
        got = parse(text, revenue); merged["docs"].append(doc)
        if got["stated"] and not merged["stated"]: merged["stated"] = {**got["stated"], "doc": doc}
        for mo, v in got["periods"].items(): merged["periods"].setdefault(mo, v)
        merged["nci"] = merged["nci"] or got["nci"]
        if got.get("shares") and not merged.get("shares"): merged["shares"] = got["shares"]
    return merged, base

def find(cik, as_of, revenue=None, log=print):
    rel = releases(cik, as_of); searched = []
    if not rel:
        return {"ltm_adj_ebitda": None, "searched": [], "reason": f"no 8-K with Item 2.02 (results of operations) filed on or before {as_of}"}
    reads = []
    for filed, acc, primary in rel:
        try: R, base = read_release(cik, acc, primary, revenue, log)
        except Exception as e: log(f"  earnings release {acc}: {e}"); continue
        reads.append((filed, acc, R, base)); searched.append({"filed": filed, "accn": acc, "docs": R["docs"], "found": sorted(str(k) for k in R["periods"]) + (["stated LTM"] if R["stated"] else [])})
        if len(reads) == 1 and (R["stated"] or (12 in R["periods"] and not any(m in R["periods"] for m in (6, 9)))): break
        if len(reads) > 1 and 12 in R["periods"]: break
    if not reads:
        return {"ltm_adj_ebitda": None, "searched": searched, "reason": "the earnings releases could not be fetched"}
    filed, acc, latest, base = reads[0]
    got = ltm_from(latest, [(f, R) for f, _, R, _ in reads[1:]])
    out = {"searched": searched, "nci_basis": latest["nci"]}
    if latest.get("shares"): out["as_converted_shares"] = latest["shares"]
    if not got:
        why = ("no Adjusted EBITDA row or statement in the latest release" if not latest["periods"] and not latest["stated"] else
               "the latest release gives year-to-date Adjusted EBITDA but no earlier fourth-quarter release with a fiscal-year figure was found")
        return {**out, "ltm_adj_ebitda": None, "reason": why}
    doc = latest.get("stated", {}).get("doc") if got["method"].startswith("stated") else None
    out["ltm_adj_ebitda"] = got
    out["source"] = {"form": "8-K (Item 2.02)", "accn": acc, "doc": doc or (latest["docs"][0] if latest["docs"] else None), "filed": filed, "url": f"{base}/{doc or (latest['docs'][0] if latest['docs'] else '')}"}
    return out
