#!/usr/bin/env python3
"""Precedent transactions from SEC EDGAR, for the selected precedent transactions analysis. Called by fetch_company.py.

  python3 precedent_deals.py <company.json> [--years 10]      adds "precedents" to company.json (for a re-run without a full fetch)

Free public data has no deal database, but every acquisition of a U.S. public company leaves a filing by the target: the merger
proxy (DEFM14A or, for a written consent, DEFM14C) or, for a tender offer, the Schedule 14D-9. So:

  1. EDGAR full-text search for those forms, filed in the lookback window and before the data cutoff, by companies in the
     target's and the peers' SIC codes (widened to their three-digit industry groups when fewer than three deals qualify).
  2. The consideration per share read from the filing's summary ("the right to receive $X.XX in cash"); a stock or mixed deal
     counts only where the filing states its implied value per share. Anything else is skipped, with the reason logged.
  3. The announcement date: the target's first DEFA14A / SC14D9C (the press release filed the day the deal was announced),
     else its 8-K with Item 1.01 (entry into the merger agreement), within 200 days before the proxy or 14D-9.
  4. The target's LTM revenue, EBIT, D&A and SBC, balance sheet and cover-page shares from XBRL as filed before that date
     (point in time, the same code as the peers). The model computes the transaction value and multiples from these.

Asset and private-company deals (a brand bought from a conglomerate) leave no such filing and are not found; name them with
--precedent-deals (a JSON list in the same shape) to add them. Every record carries the accession, form and quote it came from."""
import sys, re, json, argparse, datetime, statistics
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent)); sys.path.insert(1, str(Path(__file__).resolve().parents[1]))
from common import get, sec_json, sec_ua, load, save, mm

ADDBACKS = {"impairment": ["GoodwillImpairmentLoss", "GoodwillAndIntangibleAssetImpairment", "ImpairmentOfIntangibleAssetsExcludingGoodwill", "ImpairmentOfIntangibleAssetsIndefinitelivedExcludingGoodwill",
                            "ImpairmentOfIntangibleAssetsFinitelived", "ImpairmentOfLongLivedAssetsHeldForUse", "AssetImpairmentCharges", "TangibleAssetImpairmentCharges"],
            "restructuring": ["RestructuringCharges", "RestructuringAndRelatedCostIncurredCost", "RestructuringCosts"]}

def addback_ltm(facts, tag, fy_end, ending):
    """LTM of a charge reported only in some periods: fiscal year + YTD - prior YTD, a missing piece counting as zero
    (fetch_company.ltm needs a fiscal-year value, which a charge first taken this year does not have)."""
    from fetch_company import _units
    rows = [e for e in _units(facts, tag) if "start" in e]
    if not rows or not fy_end: return None
    D = lambda a, b: (datetime.date.fromisoformat(b) - datetime.date.fromisoformat(a)).days
    def pick(pred):
        xs = sorted((e for e in rows if pred(e)), key=lambda e: e.get("filed") or ""); return xs[-1]["val"] / 1e6 if xs else 0.0
    fy = pick(lambda e: abs(D(e["end"], fy_end)) <= 7 and 350 <= D(e["start"], e["end"]) <= 380)
    if not ending or ending <= fy_end: return fy
    cur = pick(lambda e: e["end"] == ending and abs(D(fy_end, e["start"])) <= 7)
    prior = pick(lambda e: abs(D(e["end"], ending) + 365) <= 10 and abs(D(e["start"], e["end"]) - D(fy_end, ending)) <= 12)
    return fy + cur - prior
FORMS = ("DEFM14A", "DEFM14C", "SC 14D9")
SPAC = re.compile(r"acquisition corp|merger (?:corp|sub)|\bspac\b|capital corp|blank check", re.I)
NUM = r"\$\s?(\d{1,4}(?:,\d{3})*(?:\.\d{1,4})?)"
# cash-per-share phrasings, most specific first; each must sit near "per share" / "each share" language
CASH = [rf"right to receive\s+(?:an amount in cash equal to\s+)?{NUM}(?:\s+per share)?\s+in cash",
        rf"converted into the right to receive\s+{NUM}",
        rf"{NUM}\s+per share(?: of [\w\s,.]+?)?,? (?:net to the (?:seller|holder)s? )?in cash",
        rf"offer price of\s+{NUM}", rf"at a price of\s+{NUM}\s+per share",
        rf"{NUM}\s+in cash,? without interest(?:,? (?:and less|subject to)[^.]{{0,80}})?(?:,? for each|,? per share)",
        rf"(?:merger|per share) consideration (?:of|equal to)\s+{NUM}"]
STOCK = re.compile(r"(\d+\.\d{2,6})\s+(?:of a share|shares?)\s+of\s+(?:[A-Z][\w.&,'’\- ]{1,60}?\s+)?(?:class [a-z] )?common stock", re.I)
IMPLIED = [rf"implied (?:per share )?(?:value|merger consideration|consideration)(?: per share)? of (?:approximately )?{NUM}(?:\s+per share)?",
           rf"(?:represent(?:s|ed|ing)?|valued at) (?:an implied value of )?(?:approximately )?{NUM}\s+per share"]

def _f(s): return float(s.replace(",", ""))

def search(sics, start, end, log=print):
    """[(cik, name, form, filed, acc, doc, sics)] for FORMS filed by companies in `sics`, start <= filed <= end."""
    out = []
    for form in FORMS:
        for pg in range(5):
            r = get("https://efts.sec.gov/LATEST/search-index", headers={"User-Agent": sec_ua()}, gap=0.2,
                    params={"q": '"per share"', "forms": form, "dateRange": "custom", "startdt": start, "enddt": end, "sics": ",".join(sics), "from": pg * 100})
            hs = r.json().get("hits", {}).get("hits", [])
            for h in hs:
                s = h["_source"]; acc, doc = h["_id"].split(":", 1)
                if (s.get("form") or "") != form: continue                  # amendments (/A) are left out; the original carries the terms
                out.append({"cik": int(s["ciks"][0]), "name": re.sub(r"\s*\(.*$", "", s["display_names"][0]).strip(), "form": form, "filed": s["file_date"],
                            "acc": acc, "doc": doc, "sics": s.get("sics") or []})
            if len(hs) < 100: break
    return out

def consideration(text):
    """(value per share, kind, quote) from a merger proxy or 14D-9, or (None, reason, quote)."""
    head = text[:250_000]
    for rx in CASH:
        for m in re.finditer(rx, head, re.I):
            ctx = head[max(0, m.start() - 300): m.end() + 300]
            if not re.search(r"per share|each (?:outstanding )?share|per company share|per \w+ share", ctx, re.I): continue
            v = _f(m.group(1))
            if not 0.5 <= v <= 2000: continue
            near = head[m.end(): m.end() + 250]
            if STOCK.search(near) or re.search(r"\band\s+(?:\d+\.\d+|one|a)\b[^.]{0,40}\bshares?\b", near[:120], re.I):   # cash plus stock
                for irx in IMPLIED:
                    im = re.search(irx, head, re.I)
                    if im: return _f(im.group(1)), "cash and stock (implied value stated in the filing)", _q(head, im)
                return None, "cash and stock; no implied value per share stated", _q(head, m)
            return v, "cash", _q(head, m)
    sm = STOCK.search(head)
    if sm:
        for irx in IMPLIED:
            im = re.search(irx, head, re.I)
            if im: return _f(im.group(1)), "stock (implied value stated in the filing)", _q(head, im)
        return None, "stock; no implied value per share stated", _q(head, sm)
    return None, "no consideration per share found", ""

def _q(t, m): return re.sub(r"\s+", " ", t[max(0, m.start() - 120): m.end() + 60]).strip()

def announced(cik, filed, log=print):
    """Announcement date: the earliest DEFA14A / SC14D9C (or 8-K Item 1.01) within 200 days before `filed`."""
    sub = sec_json(f"https://data.sec.gov/submissions/CIK{cik:010d}.json")
    rec = sub.get("filings", {}).get("recent", {}); rows = list(zip(rec.get("form", []), rec.get("filingDate", []), rec.get("items", []), rec.get("accessionNumber", [])))
    for f in sub.get("filings", {}).get("files", []):                      # older filings live in extra pages
        if f.get("filingFrom", "9999") <= filed:
            try:
                j = sec_json(f"https://data.sec.gov/submissions/{f['name']}")
                rows += list(zip(j.get("form", []), j.get("filingDate", []), j.get("items", []), j.get("accessionNumber", [])))
            except Exception: pass
    lo = (datetime.date.fromisoformat(filed) - datetime.timedelta(days=200)).isoformat()
    win = sorted((d, fm, it, a) for fm, d, it, a in rows if lo <= d <= filed)
    for d, fm, it, a in win:
        if fm in ("DEFA14A", "SC14D9C", "SC TO-C", "DEFA14C"): return d, f"first {fm} ({a})", sub
    for d, fm, it, a in win:
        if fm == "8-K" and "1.01" in (it or ""): return d, f"8-K Item 1.01 ({a})", sub
    return None, "no announcement filing found", sub

def deal_record(hit, cutoff, log=print):
    import fetch_company as F
    from edgar_precedents import fetch_doc
    cache = Path.home() / ".cache" / "fairness-opinion-legal" / "edgar" / f"{hit['acc']}.txt"      # filings never change once filed
    text = cache.read_text() if cache.exists() else fetch_doc(hit["cik"], hit["acc"], hit["doc"])
    if text and not cache.exists(): cache.parent.mkdir(parents=True, exist_ok=True); cache.write_text(text)
    if not text: return None, "filing text not fetched"
    price, kind, quote = consideration(text)
    if price is None: return None, kind
    ann, ann_basis, sub = announced(hit["cik"], hit["filed"], log)
    m = re.search(r"(?:Agreement and Plan of Merger|Merger Agreement|Agreement)[^.]{0,60}?dated(?: as of)? ((?:January|February|March|April|May|June|July|August|September|October|November|December) \d{1,2}, \d{4})", text[:200_000])
    if m:
        ad = datetime.datetime.strptime(m.group(1), "%B %d, %Y").date().isoformat()
        if ad <= hit["filed"]: ann, ann_basis = ad, f"merger agreement dated {m.group(1)} (the filing)"
    if not ann: return None, ann_basis
    if ann >= cutoff: return None, f"announced {ann}, not before the cutoff"
    acq = None
    for m in re.finditer(r"([A-Z][\w.,&'’\- ]{2,80}?),?\s*(?:a [\w\s-]{2,60}?)?\(\s*(?:the\s+)?[“\"](?:Parent|Acquiror|Buyer)[”\"]", text):
        cand = re.sub(r"\s+", " ", m.group(1)).strip(" ,"); cand = re.split(r"\b(?:among|with|by|and|than|of|to)\s+(?=[A-Z])", cand)[-1]; cand = re.sub(r"^(?:the )?Company, |^We understand that ", "", cand)
        if hit["name"].split()[0].lower() not in cand.lower(): acq = cand; break
    facts = F.point_in_time(sec_json(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{hit['cik']:010d}.json"), ann)
    if not facts.get("facts"): return None, "no XBRL company facts before the announcement"
    _, L, bal = F.financials(facts, years=1); sh, shs = F.shares_out(facts)
    v = L["values"]
    ending = (L["sources"].get("revenue") or {}).get("ending"); per = (L["sources"].get("revenue") or {}).get("period") or ""
    fy_end = per[10:20] if per.startswith("FY ending") else per.split("..")[-1][:10]
    for key, groups in ADDBACKS.items():     # non-cash and one-off charges a deal multiple is quoted before; the largest tag in each group (tags overlap)
        best = (0.0, None)
        for tag in groups:
            x = addback_ltm(facts, tag, fy_end, ending)
            if x and x > best[0]: best = (x, tag)
        v[key] = round(best[0], 3); L["sources"][key] = best[1]
    if not v.get("revenue") or v.get("ebit") is None or not sh: return None, "LTM revenue, EBIT or shares missing in XBRL"
    return {"target": F.name_as_of(sub, ann), "cik": hit["cik"], "acquirer": acq, "announced": ann, "announced_basis": ann_basis,
            "offer_price": price, "consideration": kind, "quote": quote, "source": {"form": hit["form"], "acc": hit["acc"], "doc": hit["doc"], "filed": hit["filed"]},
            "shares_out_mm": sh, "shares_source": shs, "balance": bal, "ltm": L, "sic": hit["sics"][0] if hit["sics"] else None}, "ok"

def transaction_ev(d):
    b = d["balance"]; return d["offer_price"] * d["shares_out_mm"] + (b.get("debt") or 0) - (b.get("cash") or 0) + (b.get("nci") or 0) + (b.get("preferred") or 0)

def find(target, peers, as_of, years=10, min_ev=None, log=print):
    """Precedent deals for the target as of the cutoff. Returns (deals, basis)."""
    cut = datetime.date.fromisoformat(as_of); start = cut.replace(year=cut.year - years).isoformat(); end = (cut - datetime.timedelta(days=1)).isoformat()
    exclude = {int(target["cik"])} | {int(p["cik"]) for p in peers if p.get("cik")}
    codes = sorted({str(x["sic"]) for x in [target] + list(peers) if x.get("sic")})
    tried = set()
    def run(sics):
        hits = {}
        for h in search(sics, start, end, log):
            if h["cik"] in exclude or h["cik"] in tried or SPAC.search(h["name"]): continue
            if h["cik"] not in hits or h["filed"] < hits[h["cik"]]["filed"]: hits[h["cik"]] = h
        got = []
        tried.update(hits)
        for h in sorted(hits.values(), key=lambda h: h["filed"]):
            try: d, why = deal_record(h, as_of, log)
            except Exception as e: d, why = None, f"{type(e).__name__}: {e}"
            if not d: log(f"  precedent skipped: {h['name']} ({h['form']} {h['filed']}): {why}"); continue
            ev = transaction_ev(d)
            if min_ev and ev < min_ev: log(f"  precedent skipped: {d['target']} transaction value {ev:,.0f} below {min_ev:,.0f}"); continue
            log(f"  precedent: {d['announced']} {d['target']} by {d['acquirer'] or '?'} at ${d['offer_price']:,.2f} ({d['consideration']}); TV {ev:,.0f}")
            got.append(d)
        return got
    deals = run(codes); basis = f"acquisitions of U.S. public companies in SIC {', '.join(codes)} (the target's and the peers' codes) announced {start} to {end}, from the targets' merger proxies and Schedule 14D-9s on EDGAR"
    if len(deals) < 3:
        groups = sorted({c[:3] for c in codes}); wide = sorted({f"{g}{i}" for g in groups for i in range(10)} - set(codes))
        log(f"only {len(deals)} precedent(s) in SIC {', '.join(codes)}; widening to {', '.join(g + 'x' for g in groups)}")
        deals += run(wide); basis = basis.replace(f"SIC {', '.join(codes)} (the target's and the peers' codes)", f"SIC industry groups {', '.join(g + 'x' for g in groups)} (the target's and the peers')")
    deals.sort(key=lambda d: d["announced"], reverse=True)
    return deals, basis

def manual(path, as_of):
    """Deals named by the user: a JSON list of records in the shape find() writes; each must be announced before the cutoff."""
    rows = load(path); out = []
    for d in rows:
        if (d.get("announced") or "9999") >= as_of: raise SystemExit(f"--precedent-deals: {d.get('target')} announced {d.get('announced')}, not before the cutoff {as_of}")
        out.append({**d, "named_by_user": True})
    return out

if __name__ == "__main__":
    ap = argparse.ArgumentParser(); ap.add_argument("company"); ap.add_argument("--years", type=int, default=10); a = ap.parse_args()
    co = load(a.company); t = co["target"]
    ev = t["price"]["last"] * t["shares_out_mm"] + t["balance"]["debt"] - t["balance"]["cash"] + (t["balance"].get("nci") or 0)
    deals, basis = find(t, co["peers"], co["as_of"], a.years, min_ev=0.1 * ev)
    co["precedents"] = deals; co["precedent_basis"] = basis; save(co, a.company); print(f"{len(deals)} precedents written to {a.company}")
