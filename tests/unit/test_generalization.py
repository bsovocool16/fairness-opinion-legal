"""The parts rewritten after the 2026-12 held-out validation showed the pipeline was shaped to Utz: the earnings-release reader,
the cover-page share count and Up-C test, the debt check, the base EBITDA case and text-ranked peers. No network: each parser
runs on excerpts in the shape EDGAR's html_to_text produces, written after the four validation deals' own releases."""
import sys
from conftest import SCRIPTS
if str(SCRIPTS / "lifecycle") not in sys.path: sys.path.insert(0, str(SCRIPTS / "lifecycle"))
import earnings_release as ER, fetch_company as FC, peer_text as PT, build_model as BM

# --- earnings releases ---------------------------------------------------------------------------------------------------
Q2_THOUSANDS = """The following table reconciles adjusted EBITDA to net income (loss):
| For the Three Months Ended June 30, | For the Six Months Ended June 30, |
| (in thousands, except percentages) | 2026 | 2025 | 2026 | 2025 |
| Net income (loss) | $(56,040) | $(4,191) | $(63,520) | $10,016 |
| Interest expense, net | 47,012 | 31,940 | 89,120 | 62,051 |
| Depreciation and amortization | 50,110 | 40,016 | 97,202 | 80,140 |
| Adjusted EBITDA | $116,740 | $85,512 | $253,988 | $199,307 |
| Adjusted EBITDA margin | 23.7% | 22.6% | 24.8% | 25.2% |
"""
Q4_THOUSANDS = """| For the Three Months Ended December 31, | For the Years Ended December 31, |
| (in thousands, except percentages) | 2025 | 2024 | 2025 | 2024 |
| Net income (loss) | $(12,000) | $5,000 | $(40,000) | $20,000 |
| Adjusted EBITDA | $69,645 | $63,160 | $341,472 | $312,485 |
"""
MILLIONS_NCI = """(Dollars in millions, except per share amounts, shares in thousands)
| Three Months Ended June 30, | Six Months Ended June 30, |
| 2026 | 2025 | 2026 | 2025 |
| Income (loss) before income taxes | $32.3 | $43.8 | $29.0 | $43.5 |
| Net income attributable to non-controlling interests | (44.7) | (47.4) | (78.5) | (84.8) |
| Depreciation and amortization | 39.3 | 40.3 | 77.8 | 76.6 |
| Adjusted EBITDA (3) | $125.2 | $129.0 | $227.5 | $232.9 |
"""
SEGMENTS_FIRST = """| Three Months Ended June 30, | Six Months Ended June 30, |
| 2026 | 2025 | 2026 | 2025 |
| Merchant Solutions: |
| Revenues | $175,778 | $163,230 | $337,564 | $314,920 |
| Adjusted EBITDA | $30,887 | $27,749 | $58,627 | $53,454 |
some text
| (in thousands) | Three Months Ended June 30, | Six Months Ended June 30, |
| 2026 | 2025 | 2026 | 2025 |
| Net income | $9,863 | $10,879 | $19,623 | $19,147 |
| Adjusted EBITDA | $59,395 | $56,050 | $117,489 | $107,344 |
"""
TTM_COLUMN = """| FY 2025 | 2026 |
| (dollars in millions) | Q1 | Q2 | Q3 | Q4 | FY 2025 | Q1 | TTM |
| Adjusted EBITDA | $45.1 | $48.7 | $60.3 | $62.4 | $216.5 | $47.9 | $219.3 |
"""

def test_stated_ltm_sentences_and_rows():
    for text, v in (("trailing twelve months Adjusted EBITDA of $219.3 million", 219.3), ("Net Leverage Calculation LTM Adj. EBITDA (Q2 2026)2 $235.3 Net Leverage Ratio 3.82x", 235.3),
                    ("Adjusted EBITDA for the trailing twelve months was $1.2 billion", 1200.0)):
        got = ER.parse(text, revenue=3000)["stated"]
        assert got and abs(got["value"] - v) < 0.01, text
    assert abs(ER.parse(TTM_COLUMN, revenue=1448)["stated"]["value"] - 219.3) < 0.01

def test_rolled_ltm_from_ytd_and_prior_fiscal_year():
    latest, q4 = ER.parse(Q2_THOUSANDS, revenue=1738), ER.parse(Q4_THOUSANDS, revenue=1738)
    assert latest["periods"][6][:2] == (253.988, 199.307) and not latest["stated"]
    got = ER.ltm_from(latest, [("2026-05-04", ER.parse("no tables here", 1738)), ("2026-02-26", q4)])
    assert abs(got["value"] - (341.472 + 253.988 - 199.307)) < 1e-6 and got["method"].startswith("rolled")

def test_fourth_quarter_release_is_its_own_ltm():
    got = ER.ltm_from(ER.parse(Q4_THOUSANDS, revenue=1738), [])
    assert abs(got["value"] - 341.472) < 1e-6 and got["method"].startswith("fiscal year")

def test_units_ignore_share_counts_and_nci_basis_is_seen():
    r = ER.parse(MILLIONS_NCI, revenue=3366)
    assert r["periods"][6][0] == 227.5 and r["nci"]                    # dollars in millions, not "shares in thousands"

def test_reconciliation_beats_segment_table():
    assert ER.parse(SEGMENTS_FIRST, revenue=1000)["periods"][6][0] == 117.489

def test_implausible_value_is_rejected():
    assert 6 not in ER.parse(Q2_THOUSANDS.replace("(in thousands, except percentages)", "(in millions)"), revenue=1738)["periods"]  # 253,988mm > revenue
    assert ER.ltm_from(ER.parse("Adjusted EBITDA grew 37% this quarter.", 1738), []) is None

# --- shares, Up-C, debt --------------------------------------------------------------------------------------------------
def test_upc_class_matches_nci_fraction():
    # Baldwin, June 2026: Class B 42.7 of 139.5 (31%); NCI 536.7 / (536.7 + 884.4) = 38%
    hit = FC.upc_class([("us-gaap:CommonClassAMember", 96.8), ("us-gaap:CommonClassBMember", 42.7)], 536.7, 884.4)
    assert hit and hit[0].endswith("ClassBMember")
    assert FC.upc_class([("A", 96.8), ("B", 42.7)], 5.0, 884.4) is None        # a dual-class company with a small NCI
    assert FC.upc_class([("common", 130.9)], 1431.0, 1670.7) is None           # one class: surgical partnerships, not an Up-C

def test_debt_check_warns_when_interest_cannot_fit():
    rec = {"balance": {"debt": 16.1}, "ltm": {"values": {"interest": 137.1}}, "warnings": []}
    FC.debt_check(rec); assert rec["warnings"] and "interest" in rec["warnings"][0]
    rec = {"balance": {"debt": 2166.8}, "ltm": {"values": {"interest": 137.1}}, "warnings": []}
    FC.debt_check(rec); assert not rec["warnings"]
    rec = {"balance": {"debt": 0.0}, "ltm": {"values": {"interest": 0.8, "revenue": 600.0}}, "warnings": []}
    FC.debt_check(rec); assert not rec["warnings"]                                # immaterial interest on a debt-free company
    rec = {"balance": {"debt": 0.0}, "ltm": {"values": {"interest": 40.0, "revenue": 600.0}}, "warnings": []}
    FC.debt_check(rec); assert "no debt recorded" in rec["warnings"][0]

# --- base case, NCI basis, warnings ----------------------------------------------------------------------------------------
def test_base_case_is_management_when_available_and_nci_not_double_counted():
    t = {"ltm": {"values": {"sbc": 5}}, "management": {"ltm_adj_ebitda": {"value": 520.8}, "nci_basis": True}}
    co = {"target": t}
    assert BM.base_case(co) == "management" and BM.nci_after(t, "management") and not BM.nci_after(t, "reported")
    assert BM.base_case({"target": {"ltm": {"values": {"sbc": 5}}}}) == "reported"

def test_data_warnings_collect_target_and_peers():
    co = {"target": {"warnings": ["no management Adjusted EBITDA found"]}, "peers": [{"ticker": "XYZ", "warnings": ["stale share count"]}, {"ticker": "OK"}]}
    assert BM.data_warnings(co) == ["no management Adjusted EBITDA found", "peer XYZ: stale share count"]

# --- text-ranked peers ------------------------------------------------------------------------------------------------------
def test_tokens_drop_stopwords_and_boilerplate():
    assert PT.tokens("The Company provides merchant acquiring and payment processing services to customers") == ["merchant", "acquiring", "payment", "processing"]
