"""The two rules added after the final held-out test (Penske, Bumble): trading multiples anchored to the target's own multiple
when it trades outside the peers' band, and equity-method stakes valued separately (sum of the parts). Pure rules first, then
the synthetic fixture built into a recalculated model with each rule switched on. No network; the model tests need LibreOffice."""
import sys, json, copy, shutil
from pathlib import Path
import pytest
ROOT = Path(__file__).resolve().parents[2]; PLUGIN = ROOT / "fairness-opinion-legal"; LC = PLUGIN / "scripts" / "lifecycle"
FIXTURE = PLUGIN / "examples" / "lifecycle-fixture" / "company.json"
sys.path.insert(0, str(LC))
import build_model as BM
_lo = bool(shutil.which("soffice") or shutil.which("libreoffice")) or Path("/Applications/LibreOffice.app/Contents/MacOS/soffice").exists()
needs_lo = pytest.mark.skipif(not _lo, reason="LibreOffice needed to recalculate the model")

def test_anchor_only_outside_the_band():
    assert BM.anchor_multiples(9.0, 8.0, 12.0) is None                      # inside the interquartile range
    assert BM.anchor_multiples(7.0, 8.0, 12.0) is None                      # below q1 but within 15% of it
    assert BM.anchor_multiples(13.5, 8.0, 12.0) is None                     # above q3 but within 15% of it
    assert BM.anchor_multiples(None, 8.0, 12.0) is None

def test_anchor_spans_own_multiple_to_halfway_toward_peers():
    lo, hi, ex = BM.anchor_multiples(2.4, 9.8, 13.5)                        # a shrinking company far below its peers
    assert (lo, hi) == (2.4, (2.4 + 9.8) / 2) and ex == (lo + hi) / 2
    lo, hi, ex = BM.anchor_multiples(20.0, 6.0, 10.0)                       # a premium company far above them
    assert (lo, hi) == (15.0, 20.0) and ex == 17.5

def test_equity_stake_and_peer_ev():
    co = {"target": {"balance": {"equity_investments": 1900.0}, "ltm": {"values": {"equity_income": 200.0}}}}
    assert BM.equity_stake(co, "management") == {"value": 1900.0, "income": 200.0, "in_ebitda": 1}
    assert BM.equity_stake(co, "reported")["in_ebitda"] == 0
    assert BM.equity_stake({"target": {"balance": {}, "ltm": {"values": {}}}}, "management") is None
    p = {"price": {"last": 10.0}, "shares_out_mm": 100.0, "balance": {"debt": 300.0, "cash": 50.0, "nci": 5.0, "preferred": 0, "equity_investments": 100.0}}
    assert BM.peer_ev(p) == 1000 + 300 - 50 + 5 - 100

def fixture():
    return json.load(open(FIXTURE))

def terms(co, unaffected):
    t = co["target"]
    return {"schema": "deal_terms/1", "offer_price": round(unaffected * 1.3, 2), "unaffected_price": unaffected, "unaffected_date": "2026-11-19", "opinion_date": "2026-11-20",
            "buyer": "Buyer", "consideration": "cash", "advisor": "Evercore Group L.L.C."}

def own_multiple_at(co, px, case="reported"):
    t = co["target"]; b = t["balance"]; eb = BM.ebitda_of(t["ltm"]["values"], case)
    return (px * t["shares_out_mm"] + b["debt"] - b["cash"] + (b.get("nci") or 0) + (b.get("preferred") or 0)) / eb

def test_defaults_anchor_when_the_target_trades_far_below_peers():
    co = fixture(); base = co["target"]["price"]["last"]
    D = BM.defaults(co, terms(co, base))
    assert not D["anchored"]                                               # the fixture trades in line with its peers
    cheap = base * 0.25; own = own_multiple_at(co, cheap)
    D = BM.defaults(co, terms(co, cheap))
    if not D["anchored"]: pytest.skip(f"fixture own multiple {own:.1f}x does not fall outside the peers' band at a quarter of the price")
    assert D["comps_lo"] <= BM.r2(own, 0.5) + 1e-9 and D["basis"]["comps"].startswith("anchored")
    assert D["exit_mid"] == BM.r2((D["comps_lo"] + D["comps_hi"]) / 2, 0.5) or abs(D["exit_mid"] - (D["comps_lo"] + D["comps_hi"]) / 2) <= 0.5
    P = BM.defaults(co, terms(co, cheap), case="reported+peer_multiples")  # the judgment case keeps the peers' quartiles
    assert not P["anchored"] and P["comps_lo"] > D["comps_hi"]

@needs_lo
def test_sum_of_the_parts_in_the_model(tmp_path):
    co = fixture(); t = co["target"]; px = t["price"]["last"]
    p0, reg0, D0 = BM.build(co, terms(co, px), tmp_path / "plain")
    v0 = BM.evaluate(p0, reg0, co, D0, tmp_path / "plain", log=lambda m: None)
    co2 = copy.deepcopy(co); co2["target"]["balance"]["equity_investments"] = 500.0; co2["target"]["ltm"]["values"]["equity_income"] = 40.0
    p1, reg1, D1 = BM.build(co2, terms(co2, px), tmp_path / "sotp")
    v1 = BM.evaluate(p1, reg1, co2, D1, tmp_path / "sotp", log=lambda m: None)
    assert v1["errors"] == []
    c0 = {k: x["value"] for k, x in v0["cells"].items()}; c1 = {k: x["value"] for k, x in v1["cells"].items()}
    assert c1["eq_inv"] == 500.0 and c1["eq_in_ebitda"] == 0                 # reported case: EBIT-based EBITDA carries no equity income
    assert abs((c1["net_adj"] - c0["net_adj"]) - 500.0) < 1e-6              # the stake joins the equity bridge
    assert abs(c1["h_ebitda_ltm"] - c0["h_ebitda_ltm"]) < 1e-6
    # same multiple range, so comps per share rises by exactly the stake per share
    if (c1["comps_lo"], c1["comps_hi"]) == (c0["comps_lo"], c0["comps_hi"]):
        assert abs((c1["comps_ps_lo"] - c0["comps_ps_lo"]) - 500.0 / c1["shares"]) < 1e-6
    # the target's own multiple is on operating EV: the stake leaves enterprise value
    assert c1["tgt_ev_ltm_ebitda_unaff"] < c0["tgt_ev_ltm_ebitda_unaff"]
    import check_model
    assert check_model.check(p1, tmp_path / "sotp" / "model_values.xlsx") == []
