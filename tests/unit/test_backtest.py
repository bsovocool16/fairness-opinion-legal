"""Held-out backtest harness (scripts/backtest): record parsers, point-in-time fetch filters, leakage audit, scoring math.
No network: every parser runs on short excerpts written in the shape EDGAR's html_to_text produces."""
import json, sys
from pathlib import Path
import pytest
from conftest import SCRIPTS
for p in (SCRIPTS / "backtest", SCRIPTS / "lifecycle"):
    if str(p) not in sys.path: sys.path.insert(0, str(p))
import record as R, score as S, backtest as BT, fetch_company as FC

SECTION = """Opinion of Example Bank LLC to the Special Committee
Selected Public Companies Analysis
Example Bank reviewed the selected companies listed below.
The Selected Companies considered by Example Bank were:
| Selected Companies | Enterprise Value / 2027E Adjusted EBITDA |
| Alpha Foods, Inc. | 7.3x |
| The Beta Company | 9.2x |
Example Bank noted that the low, high and median multiples for the Selected Companies were 7.3x, 9.2x, and 8.2x, respectively. Example Bank applied the multiple range of 6.6x to 8.6x to the Company's 2027E Adjusted EBITDA. This analysis indicated an approximate implied per share equity value reference range, rounded to the nearest $0.05, of $5.70 to $9.00, as compared to the consideration of $14.25.
Discounted Cash Flow Analysis
Example Bank applied perpetuity growth rates of 1.5% to 2.5% and discount rates of 7.9% to 8.5%. This analysis indicated an approximate implied per share equity value reference range of $10.60 to $14.80.
Historical Trading Prices
Example Bank noted that the low and high intra-day prices were as follows:
| Subject | Low | High |
| Class A Common Stock | $6.78 | $14.67 |
All-Cash Premia
Application of a range of premia of 30% to 50% to the closing price would indicate an illustrative potential range of prices, rounded to the nearest $0.05, of $9.35 to $10.80.
Equity Research
The range of undiscounted price targets was $8.00 per share to $15.00 per share, for reference only.
"""

PROXY = """Summary of the Projections
The following table presents a summary of the Projections:
| ($ in millions) | Q2- Q42026E | 2027E | 2028E | 2029E |
| Net Sales | $1,123 | $1,541 | $1,609 | $1,673 |
| Adjusted EBITDA (1)(2) | $180 | $246 | $263 | $283 |
(2) Last Twelve Months Adjusted EBITDA for the period ended March 29, 2026 was $219.
Summary Consolidated Statements of Operations and Comprehensive Income (Loss)
| (Audited) Fiscal Years Ended December 28, 2025 | December 29, 2024 | (in millions) |
| Net Sales | $1,438.8 | $1,409.2 |
| Income from operations | $19.5 | $58.9 |
| Net income (loss) | $(7.7) | $30.7 |
| Net income (loss) attributable to controlling interest | $0.8 | $15.9 |
Annex A- 40
Table of Contents
July 20, 2026
Special Committee of the Board of Directors
You have requested our opinion. The consideration is fair, from a financial point of view, to such holders.
Very truly yours,
EXAMPLE BANK LLC
/s/ Example Bank LLC
Annex B- 4
Table of Contents
Annex C
"""

def test_section_parse_ranges_params_peers():
    t = R.parse_section(SECTION); A = t["analyses"]
    assert (A["comps"]["range"]["low"], A["comps"]["range"]["high"]) == (5.70, 9.00)   # the "nearest $0.05" is not read as a bound
    assert A["comps"]["peers"] == ["Alpha Foods, Inc.", "The Beta Company"]           # the header row is not a peer
    assert A["comps"]["params"]["multiple_applied"] == [6.6, 8.6] and A["comps"]["params"]["peer_low_high_median"] == [7.3, 9.2, 8.2]
    assert A["dcf"]["params"] == {"discount_rate": [0.079, 0.085], "perpetuity_growth": [0.015, 0.025]} and A["dcf"]["method"] == "pgr"
    assert (A["trading_range"]["range"]["low"], A["trading_range"]["range"]["high"]) == (6.78, 14.67)
    assert A["premiums"]["params"]["premium"] == [0.30, 0.50] and A["premiums"]["range"]["low"] == 9.35
    assert A["targets"]["range"]["high"] == 15.0 and A["targets"]["reference_only"]

def test_projections_historicals_letter():
    pj = R.projections(PROXY)
    assert pj["years"] == ["stub 2026", "2027", "2028", "2029"] and pj["rows"]["Adjusted EBITDA"] == [180, 246, 263, 283] and pj["ltm_adj_ebitda"] == 219
    h = R.historicals(PROXY)
    assert h[2025] == {"revenue": 1438.8, "ebit": 19.5, "net_income": -7.7, "net_income_parent": 0.8}
    lt = R.letter(PROXY, ["Example Bank"])
    assert lt.startswith("July 20, 2026") and lt.rstrip().endswith("/s/ Example Bank LLC") and "Annex" not in lt

def test_point_in_time_drops_later_filings():
    facts = {"cik": 1, "facts": {"us-gaap": {"Revenues": {"units": {"USD": [{"end": "2025-12-31", "val": 1, "filed": "2026-02-20"}, {"end": "2025-12-31", "val": 2, "filed": "2026-08-01"}]}},
                                             "Later": {"units": {"USD": [{"end": "2026-06-30", "val": 3, "filed": "2026-08-01"}]}}}}}
    pit = FC.point_in_time(facts, "2026-07-20")
    assert [e["val"] for e in pit["facts"]["us-gaap"]["Revenues"]["units"]["USD"]] == [1] and "Later" not in pit["facts"]["us-gaap"]
    assert FC.point_in_time(facts, None) is facts

def test_name_as_of_and_history_window():
    sub = {"name": "NEW ROYAL HOLDCO I INC.", "formerNames": [{"name": "GOLDEN ENTERTAINMENT, INC.", "from": "2015-07-31T00:00:00.000Z", "to": "2026-04-30T00:00:00.000Z"}]}
    assert FC.name_as_of(sub, "2025-11-01") == "GOLDEN ENTERTAINMENT, INC." and FC.name_as_of(sub, "2026-06-01") == "NEW ROYAL HOLDCO I INC."
    assert FC.years_back(None) == 2 and FC.years_back("2000-01-01") > 20

def test_cached_chart(tmp_path, monkeypatch):
    (tmp_path / "yahoo_ABC.json").write_text(json.dumps({"chart": {"result": [{"timestamp": [1784553000], "indicators": {"quote": [{"close": [7.45]}]}}]}}))
    monkeypatch.setenv("PRICE_CACHE", str(tmp_path))
    assert FC.yahoo_closes("ABC")[0][1] == 7.45

def test_range_metrics():
    assert S.iou((1, 3), (2, 4)) == round(1 / 3, 4) and S.iou((1, 2), (3, 4)) == 0 and S.iou((1, 2), (1, 2)) == 1
    assert [S.side(5, (6, 7)), S.side(6.5, (6, 7)), S.side(8, (6, 7))] == ["below", "within", "above"]
    assert S.jaccard(["The Marzetti Company", "B&G Foods, Inc."], ["MARZETTI CO", "B&G FOODS INC", "Post Holdings, Inc."]) == round(2 / 3, 4)

def _blind(tmp_path, filed="2026-05-06", hist_end="2026-07-20", precedent_date="2025-01-01", acc="0000000000-26-000001"):
    lc = tmp_path / "blind" / "lifecycle"; lc.mkdir(parents=True)
    co = {"as_of": "2026-07-20", "target": {"ticker": "ABC", "annual": [{"sources": {"revenue": {"filed": filed}}}], "price": {"date": "2026-07-20", "history_1y": [["2026-07-20", 7.45]]}},
          "peers": [{"ticker": "XYZ", "price": {"date": hist_end, "history_1y": [[hist_end, 10]]}}], "market": {"risk_free": {"date": "2026-07-20"}}}
    (lc / "company.json").write_text(json.dumps(co))
    (lc / "deal_terms.json").write_text(json.dumps({"unaffected_date": "2026-07-20"}))
    (tmp_path / "blind" / "precedents").mkdir()
    (tmp_path / "blind" / "precedents" / "results.json").write_text(json.dumps([{"acc": acc, "date": precedent_date}]))
    return {"cutoff": "2026-07-20", "opinion_date": "2026-07-20", "unaffected_date": "2026-07-20", "record": {"proxy": {"acc": "0001193125-26-411198"}},
            "announced": "2026-07-21", "drafter_training_cutoff": "2026-06-30"}

def test_audit_passes_clean_run(tmp_path):
    r = BT.audit(_blind(tmp_path), tmp_path)
    assert r["passed"], r["failures"]

@pytest.mark.parametrize("kw,needle", [({"filed": "2026-08-01"}, "filed 2026-08-01"), ({"hist_end": "2026-07-21"}, "price history"),
                                       ({"precedent_date": "2026-08-24"}, "not before the opinion"), ({"acc": "0001193125-26-411198"}, "deal's own filing")])
def test_audit_catches_leaks(tmp_path, kw, needle):
    r = BT.audit(_blind(tmp_path, **kw), tmp_path)
    assert not r["passed"] and any(needle in f for f in r["failures"]), r["failures"]

def test_audit_warns_on_memorization_risk(tmp_path):
    spec = _blind(tmp_path); spec["announced"] = "2026-03-01"
    assert any("training cutoff" in w for w in BT.audit(spec, tmp_path)["warnings"])

def test_spec_rejects_cutoff_after_opinion(tmp_path):
    p = tmp_path / "s.json"; base = json.loads((SCRIPTS.parent / "examples" / "backtest" / "utz.json").read_text())
    base["cutoff"] = "2026-07-22"; p.write_text(json.dumps(base))
    with pytest.raises(SystemExit): BT.load_spec(p)
    assert BT.load_spec(SCRIPTS.parent / "examples" / "backtest" / "utz.json")["cik"] == 1739566

def test_bundled_price_cache_stops_at_cutoff():
    import datetime
    j = json.loads((SCRIPTS.parent / "examples" / "backtest" / "utz-prices" / "yahoo_UTZ.json").read_text())
    last = datetime.datetime.fromtimestamp(j["chart"]["result"][0]["timestamp"][-1], datetime.timezone.utc).date().isoformat()
    assert last <= "2026-07-20"

def test_bundled_targets_are_pre_cutoff_and_cited():
    spec = BT.load_spec(SCRIPTS.parent / "examples" / "backtest" / "utz.json"); A = spec["assisted"]["targets"]
    assert A["source_filed"] <= spec["cutoff"]
    raw = json.loads((Path(spec["_dir"]) / A["file"]).read_text())
    assert all(it["date"] < spec["cutoff"] and it["source"] for it in raw["items"])
    got = FC.analyst_targets(Path(spec["_dir"]) / A["file"], spec["cutoff"])
    assert {it["firm"]: it["target"] for it in got["items"]} == {"RBC Capital Markets": 15.0, "BTIG": 10.0, "Barclays": 10.0, "UBS": 8.0}
    assert ".." not in got["basis"]

def test_assisted_refuses_targets_after_cutoff(tmp_path, monkeypatch):
    spec = BT.load_spec(SCRIPTS.parent / "examples" / "backtest" / "utz.json")
    late = tmp_path / "t.json"; late.write_text(json.dumps([{"firm": "Late", "date": "2026-07-21", "target": 14.25, "source": "x"}]))
    spec["assisted"]["targets"]["file"] = str(late)
    monkeypatch.setattr(BT.subprocess, "run", lambda *a, **k: pytest.fail("ran the lifecycle"))
    with pytest.raises(SystemExit, match="after the cutoff"): BT.blind(spec, tmp_path, assisted=True)

# ---- EBITDA judgment cases and the earnings release ---------------------------------------------------------------------
import earnings_release as ER, build_model as BM

RELEASE = """Net debt of $780.3 million resulting in a Net Leverage Ratio of 3.6x based on trailing twelve months Adjusted EBITDA of $219.3 million.
| Average Weighted Basic Shares Outstanding on an As-Converted Basis | 143.7 |
| Fully Diluted Shares on an As-Converted Basis | 143.9 |
"""
def test_release_parse():
    got = ER.parse(RELEASE)
    assert got["stated"]["value"] == 219.3 and got["shares"]["value"] == 143.9
    assert ER.parse("| Last 52-Weeks Adjusted EBITDA | $216.5 |")["stated"]["value"] == 216.5
    assert ER.parse("trailing twelve months Adjusted EBITDA of $1.2 billion")["stated"]["value"] == 1200
    q = ER.parse("Adjusted EBITDA increased 6.2% to $47.9 million")                     # a quarter is not the LTM
    assert not q["stated"] and not q["periods"] and ER.ltm_from(q, []) is None

def test_ebitda_cases():
    v = {"ebit": 21.6, "da": 86.2, "sbc": 16.7}
    assert round(BM.ebitda_of(v, "reported"), 1) == 107.8 and round(BM.ebitda_of(v, "ex_sbc"), 1) == 124.5 and BM.ebitda_of({"da": 1}, "reported") is None
    co = {"target": {"ltm": {"values": v}}}
    assert BM.available_cases(co) == ["reported", "ex_sbc"]
    co["target"]["management"] = {"ltm_adj_ebitda": {"value": 219.3}}
    assert BM.available_cases(co) == ["reported", "ex_sbc", "management"]
    assert BM.available_cases({"target": {"ltm": {"values": {"ebit": 1, "da": 1}}}}) == ["reported"]

def test_adjusted_beta_and_wacc_cases():
    assert round(FC.adjusted_beta(0.19), 4) == 0.4573 and FC.adjusted_beta(None) is None
    co = {"target": {"price": {"beta_raw": 0.19}}, "market": {"long_rate": {"rate": 0.052}}}
    assert BM.available_wacc_cases(co) == ["own_beta", "long_rf", "erp_high", "combined"]
    assert BM.available_wacc_cases({"target": {"price": {}}, "market": {}}) == ["erp_high"]
    assert BM.case_label("management+erp_high").startswith(BM.CASES["management"]) and "6.5%" in BM.case_label("management+erp_high")

def _credit_co(rev, ebit, da, sbc, interest, debt, adj=None):
    grid = [{"rating": r, "yield": y, "date": "2026-07-20", "series": f"S{r}"} for r, y in
            (("AA", 0.048), ("A", 0.050), ("BBB", 0.054), ("BB", 0.061), ("B", 0.072), ("CCC", 0.11))]
    t = {"ltm": {"values": {"revenue": rev, "ebit": ebit, "da": da, "sbc": sbc, "interest": interest}}, "balance": {"debt": debt}, "price": {}}
    if adj: t["management"] = {"ltm_adj_ebitda": {"value": adj}}
    return {"target": t, "market": {"credit_yields": {"grid": grid}}}

def test_credit_rating_from_leverage_scale_and_coverage():
    # fair business risk ($1-5bn revenue), 4.15x on management EBITDA less SBC: aggressive -> BB
    cr = BM.credit_rating(_credit_co(1400, 50, 60, 16, 42, 842, adj=219))
    assert cr["rating"] == "BB" and cr["yield"] == 0.061 and cr["lower"] == "B" and cr["lower_yield"] == 0.072 and round(cr["lev"], 2) == 4.15
    assert cr["biz"] == "fair" and "less" in cr["ebitda_basis"]
    # the same leverage at a weak (sub-$1bn) business is one bucket lower; low leverage at scale is investment grade
    assert BM.credit_rating(_credit_co(800, 50, 60, 16, 42, 842, adj=219))["rating"] == "B"
    assert BM.credit_rating(_credit_co(9000, 1500, 300, 0, 100, 1800))["rating"] == "A"
    # interest coverage below 1.5x is CCC whatever the leverage; no market grid means no rating (book rate fallback)
    assert BM.credit_rating(_credit_co(2000, 30, 20, 0, 40, 100))["rating"] == "CCC"
    co = _credit_co(1400, 50, 60, 16, 42, 842, adj=219); co["market"] = {}
    assert BM.credit_rating(co) is None
    assert "lower_rating" not in BM.available_wacc_cases({**co, "target": {**co["target"], "price": {"beta_raw": 0.2}}})

def test_wacc_cases_include_lower_rating_with_market_yields():
    co = _credit_co(1400, 50, 60, 16, 42, 842, adj=219); co["target"]["price"] = {"beta_raw": 0.19}; co["market"]["long_rate"] = {"rate": 0.052}
    assert BM.available_wacc_cases(co) == ["own_beta", "long_rf", "erp_high", "lower_rating", "combined"]
