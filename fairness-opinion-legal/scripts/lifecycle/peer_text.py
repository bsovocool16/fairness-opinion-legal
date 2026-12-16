"""Peer candidates by what the companies say they do: the business section (Item 1) of each candidate's latest 10-K, compared
with the target's by TF-IDF cosine similarity. This is the idea behind Hoberg and Phillips's text-based industry classification
(Journal of Political Economy, 2016): firms whose product descriptions use the same distinctive words are in the same market,
which an SIC code, assigned once at registration, often misses.

  universe(target_sic, tmap, exclude_cik, revenue, as_of) -> [(ticker, cik, revenue)]   listed companies in the target's SIC
        code, widened to its three-digit group and then its two-digit major group until enough are found, with revenue between
        0.1x and 20x the target's (size from the XBRL frames API: one call for every filer's annual revenue)
  rank(target_cik, cands, as_of) -> [(similarity, ticker, cik)]   best first, each candidate's 10-K filed on or before as_of

Why these choices, none tuned on a deal:
  - The universe is every listed filer in the code. EDGAR's company list by SIC is paged (100 a page); the earlier rule read one
    page and kept the first 30, which for a crowded code like 7389 meant companies whose names begin with "A".
  - The size band is wide (0.1x to 20x) because advisors pick peers by business line and routinely include the large-cap
    leaders (an insurance broker's peers are Aon and Marsh; a surgical-facility operator's are HCA and Tenet). Similarity, not
    size, orders the candidates.
  - Words used by more than a quarter of the candidate documents carry no information about the market and are dropped, as in
    Hoberg and Phillips. Only the first 1.5 MB of each 10-K is read (HTTP range request): Item 1 comes first.
Fetched 10-K text is cached under $PEER_TEXT_CACHE (default ~/.cache/autoproxy/peer_text) by accession number."""
import os, re, math, json, datetime, collections, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent)); sys.path.insert(1, str(Path(__file__).resolve().parent.parent))
from common import sec_json, get, sec_ua

BAND = (0.1, 20.0)
MIN_UNIVERSE = 15          # widen the SIC scope until at least this many candidates are in the size band
MAX_RANKED = 80            # at most this many 10-Ks read per target (closest SIC scope first)
RANGE_BYTES = 1_500_000
REV_TAGS = ("Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax", "RevenueFromContractWithCustomerIncludingAssessedTax", "SalesRevenueNet", "RevenuesNetOfInterestExpense")
STOP = set("""a about above across after again against all also although among an and any are as at be because been before being below between both but by
can could did do does doing during each either et etc few for from further had has have having he her here hers him his how however i if in into is it its
itself may might more most much must my no nor not of off on once only or other our ours ourselves out over own per same shall she should so some such than that
the their theirs them themselves then there these they this those through thus to too under until up upon us very via was we were what when where whether which
while who whom why will with within without would you your inc corporation company companies llc ltd plc corp co group holdings business businesses year years
fiscal annual report form item part including include includes included certain approximately million billion percent based new also well use used using
provide provides provided providing services service products product customers customer operations operating market markets industry including various
significant related due primarily generally currently future believe expect continue continued one two three first second third total december june march
september states united u s federal state law laws regulation regulations sec exchange act""".split())

def cache_dir():
    d = Path(os.environ.get("PEER_TEXT_CACHE") or Path.home() / ".cache" / "autoproxy" / "peer_text"); d.mkdir(parents=True, exist_ok=True); return d

_SIC = None
def sic_codes():
    """Every SIC code the SEC assigns (its published list)."""
    global _SIC
    if _SIC is None:
        p = cache_dir() / "sic_codes.json"
        if p.exists(): _SIC = json.loads(p.read_text())
        else:
            t = get("https://www.sec.gov/search-filings/standard-industrial-classification-sic-code-list", headers={"User-Agent": sec_ua()}).text
            _SIC = sorted(set(re.findall(r"<td[^>]*>\s*(\d{4})\s*</td>", t))); p.write_text(json.dumps(_SIC))
    return _SIC

def ciks_in_sic(sic):
    """Every CIK EDGAR lists under one SIC code (all pages)."""
    p = cache_dir() / f"sic_{sic}.json"
    if p.exists() and (datetime.datetime.now().timestamp() - p.stat().st_mtime) < 7 * 86400: return set(json.loads(p.read_text()))
    out, start = set(), 0
    while True:
        r = get("https://www.sec.gov/cgi-bin/browse-edgar", params={"action": "getcompany", "SIC": sic, "type": "10-K", "owner": "include", "count": 100, "start": start}, headers={"User-Agent": sec_ua()})
        got = {int(c) for c in re.findall(r"CIK=(\d{10})", r.text)}
        if not got - out: break
        out |= got; start += 100
        if len(got) < 100 or start > 3000: break
    p.write_text(json.dumps(sorted(out))); return out

def revenue_frame(as_of):
    """{cik: annual revenue $mm} from the XBRL frames API for the calendar year that was fully reported 120 days before as_of
    (so that the figures were filed before the cutoff). Used only for the coarse size band."""
    cy = (datetime.date.fromisoformat(as_of) - datetime.timedelta(days=120)).year - 1
    p = cache_dir() / f"rev_CY{cy}.json"
    if p.exists(): return {int(k): v for k, v in json.loads(p.read_text()).items()}, cy
    out = {}
    for tag in reversed(REV_TAGS):            # earlier tags win
        try: j = sec_json(f"https://data.sec.gov/api/xbrl/frames/us-gaap/{tag}/USD/CY{cy}.json")
        except Exception: continue
        for d in j.get("data", []): out[int(d["cik"])] = d["val"] / 1e6
    p.write_text(json.dumps(out)); return out, cy

def universe(target_sic, tmap, exclude_cik, revenue, as_of, log=print):
    """Listed candidates in the size band, closest SIC scope first: [(ticker, cik, revenue, scope)]."""
    revs, cy = revenue_frame(as_of); sic = str(target_sic or ""); codes = sic_codes()
    listed = {}
    for t, (c, _) in tmap.items():
        if c != exclude_cik and "-" not in t and len(t) <= 5: listed.setdefault(c, t)
    out, seen = [], set()
    scopes = [("SIC " + sic, [sic]), (f"SIC group {sic[:3]}x", [c for c in codes if c[:3] == sic[:3] and c != sic]),
              (f"SIC major group {sic[:2]}xx", [c for c in codes if c[:2] == sic[:2] and c[:3] != sic[:3]])]
    for name, cs in scopes:
        for code in cs:
            try: cik_set = ciks_in_sic(code)
            except Exception as e: log(f"  SIC {code}: {e}"); continue
            for c in cik_set:
                if c in seen or c not in listed: continue
                seen.add(c); rv = revs.get(c)
                if rv and revenue and BAND[0] <= rv / revenue <= BAND[1]: out.append((listed[c], c, rv, name))
        n = len(out); log(f"  peer universe through {name}: {n} listed companies with CY{cy} revenue {BAND[0]}x-{BAND[1]:.0f}x the target's")
        if n >= MIN_UNIVERSE: break
    return out[:MAX_RANKED] if len(out) <= MAX_RANKED else sorted(out, key=lambda x: ({s: i for i, (s, _) in enumerate(scopes)}[x[3]], abs(math.log(x[2] / revenue))))[:MAX_RANKED]

def latest_10k(cik, as_of):
    sub = sec_json(f"https://data.sec.gov/submissions/CIK{int(cik):010d}.json"); r = sub["filings"]["recent"]
    rows = [(d, a, doc) for f, d, a, doc in zip(r["form"], r["filingDate"], r["accessionNumber"], r["primaryDocument"]) if f in ("10-K", "10-KT", "20-F", "40-F") and d <= as_of]
    return max(rows) if rows else None

def business_text(cik, as_of):
    """Item 1 (Business) of the latest 10-K filed on or before as_of, as plain text; None if not found."""
    from edgar_precedents import html_to_text
    k = latest_10k(cik, as_of)
    if not k: return None
    p = cache_dir() / f"{k[1]}.txt"
    if p.exists(): return p.read_text() or None
    url = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{k[1].replace('-', '')}/{k[2]}"
    try: html = get(url, headers={"User-Agent": sec_ua(), "Range": f"bytes=0-{RANGE_BYTES - 1}"}).text
    except Exception: return None
    html = re.sub(r"(?is)<ix:header>.*?</ix:header>", " ", html)
    text = html_to_text(html)
    starts = [m.end() for m in re.finditer(r"(?im)^\W*item\s*1\s*[.:\-–—]?\s*\W*business\b", text)]
    s = next((x for x in starts if len(text) - x > 5000 and not re.search(r"(?i)item\s*1a", text[x:x + 300])), starts[-1] if starts else 0)
    e = re.search(r"(?im)^\W*item\s*1a\s*[.:\-–—]?\s*\W*risk factors", text[s:])
    body = text[s:s + (e.start() if e else 60000)][:60000]
    p.write_text(body); return body or None

def tokens(text):
    return [w for w in re.findall(r"[a-z][a-z\-]{2,}", text.lower()) if w not in STOP and not w.endswith("-")]

def rank(target_cik, cands, as_of, log=print):
    """[(similarity, ticker, cik)] best first. cands: [(ticker, cik, ...)]."""
    tt = business_text(target_cik, as_of)
    if not tt: log("  target's 10-K business section not found: no text ranking"); return []
    docs = {}
    for c in cands:
        try: t = business_text(c[1], as_of)
        except Exception as e: log(f"  {c[0]}: 10-K not read ({e})"); t = None
        if t and len(t) > 2000: docs[c[1]] = (c[0], collections.Counter(tokens(t)))
    T = collections.Counter(tokens(tt)); N = len(docs) + 1
    df = collections.Counter(w for _, cnt in docs.values() for w in cnt); df.update(T.keys())
    keep = {w for w, n in df.items() if 2 <= n <= max(2, 0.25 * N)} | {w for w in T if df[w] == 1 and False}
    def vec(cnt):
        v = {w: (1 + math.log(n)) * math.log(N / df[w]) for w, n in cnt.items() if w in keep}
        z = math.sqrt(sum(x * x for x in v.values())) or 1.0; return {w: x / z for w, x in v.items()}
    tv = vec(T); out = []
    for cik, (tk, cnt) in docs.items():
        v = vec(cnt); out.append((round(sum(x * v.get(w, 0) for w, x in tv.items()), 4), tk, cik))
    return sorted(out, reverse=True)
