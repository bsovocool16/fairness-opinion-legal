# Held-out backtest: protocol, metrics and first results

`scripts/backtest/backtest.py` runs the ticker-to-proxy lifecycle **blind** on a completed going-private deal, as of the day
before it became public, and then scores each stage against what was actually filed: the historical financials, the
management projections, the advisor's final board book, its fairness opinion letter, and the proxy's summary of its analyses.

```
spec.json ─► blind ─► <bt>/blind/        (the lifecycle, point-in-time; never reads sealed/)
          ─► seal  ─► <bt>/sealed/       (proxy, section, letter, projections, final book, truth.json)
          ─► audit ─► <bt>/audit.json    (leakage checks on blind/)
          ─► score ─► <bt>/scorecard.json, scorecard.md
```

`all` runs them in that order, so the filed record does not exist on disk until the blind run is finished.

## Choosing a held-out deal

A deal qualifies when:

1. **It is a completed Rule 13e-3 transaction with a cash price.** A Schedule 13E-3 must file every report the advisor gave the
   committee as exhibit (c), so the advisor's final board book is public, not only the proxy's summary of it.
2. **It was announced after the drafter model's training cutoff.** Otherwise the drafter may have read the filed section, and
   the section score measures recall rather than drafting. The spec records `drafter_training_cutoff`; the audit warns when
   the announcement is on or before it.
3. **It was not used in development.** DSGR and WTS are excluded. DSGR also has a real Schedule 13E-3 (filed 2026-09-01), so
   the DSGR dev runs are not a clean test of anything.
4. **A DCF is meaningful**: an operating company valued on EBITDA and cash flow, not a bank, insurer, REIT or pre-revenue biotech.
5. **The advisor has filed sections before the opinion date** (precedent search needs them).

Candidates found on 2026-11-23 by EDGAR full-text search of SC 13E3 and DEFM14A filings since June 2025:

| deal | advisor | announced | status | fit |
|---|---|---|---|---|
| **Utz Brands (UTZ)**, Intersnack, $14.25 | Citigroup Global Markets | 2026-07-21 | closed 2026-11-20 | **chosen**: after the training cutoff, final book has a text layer, rich projections table |
| Baldwin Insurance Group (BWIN), $32.50 | Ardea Partners, Perella Weinberg | 2026-09-14 (leak 2026-06-17) | vote pending | backup; two advisors, and a leak date tests the unaffected-date rule |
| Select Medical (SEM), Clearwater Analytics (CWAN), European Wax Center (EWCZ) | various | Dec 2025 to Mar 2026 | closed | before the training cutoff; Yahoo has already dropped their prices |
| Bowhead, Personalis | various | Aug 2026 | pending | insurer / loss-making: a DCF is not the right test |

## The held-out protocol (what the blind run may know)

| input | allowed | how it is enforced |
|---|---|---|
| Signing terms: offer price, buyer, advisor, addressee, regime, opinion date | yes; the advisor knew them when it opined | from the spec |
| XBRL financials | only facts **filed** on or before the cutoff; a later restatement is dropped | `fetch_company.point_in_time`; audit checks every `filed` date |
| Company name | as it stood on the cutoff (a company taken private is often renamed) | `name_as_of` (EDGAR former names) |
| Prices, 52-week range, beta, Treasury yield | closes up to the cutoff, two years for beta | `price_block`; audit checks every price date |
| Delisted target's prices | a cached chart, cut at the cutoff before it is committed | `PRICE_CACHE`, `examples/backtest/utz-prices/` |
| Precedents | the advisor's filed sections dated before the opinion; never the deal's own filings | `find_precedents(before=opinion date)`; audit checks dates and accession numbers |
| Peers (assisted mode only) | a list from a document **filed before the cutoff**, cited in the spec | `--assisted` refuses a source filed after the cutoff |
| Anything under `sealed/` | never | `all` seals after the blind run; audit fails if a filed range or the record's accession numbers appear in blind outputs |

**Auto** mode takes no judgment input at all. **Assisted** mode adds only what an analyst could have chosen before the
cutoff from public filings; for Utz, the compensation peer group in its own 2026 proxy statement (filed 2026-03-12).

Known residual leak: peer candidates come from today's SEC ticker list, so a peer delisted since the cutoff cannot be picked
(survivorship). The audit warns about it on every run.

## Metrics, stage by stage

| stage | metric | why |
|---|---|---|
| fetch | unaffected price; fiscal-year revenue, operating income and net income to the parent against the proxy's summary financials; LTM EBITDA against the advisor's LTM Adjusted EBITDA | did we read the company right |
| projections | absolute % error by year, revenue and EBITDA, against management's projections; CAGR of each | our projections are derived from history; this measures how far that is from management's plan |
| valuation | per analysis: IoU of our per-share range with the advisor's (overlap / union), midpoint error, and whether the offer sits below, within or above the range in both | IoU rewards both location and width; offer side is what the opinion turns on |
| valuation | WACC and perpetuity growth gap in basis points; exit and applied multiples; peer-set Jaccard by normalized name | where a range difference comes from |
| valuation | recall: share of the advisor's core (non-reference) analyses the pipeline builds | analyses we do not attempt score as misses |
| deck | analyses in our book against the advisor's final book: precision, recall | |
| letter | 6-word phrases (names and numbers masked) shared with the filed letter, each direction; required elements (date, fairness conclusion, reliance, no independent verification, fee, signature, "unaffiliated" holders for 13e-3) | |
| section | share of the filed section's phrases the draft carries; analyses presented precision and recall; length ratio | the same signals as `scoring.md`, run once `section-draft` has drafted on the blind folder |
| bottom line | both letters reach the same conclusion | necessary, not sufficient: see the Utz result |

## First results: Utz Brands (2026-11-23)

Audit passed on both runs. Full scorecards are in the project files (`backtest/utz/`).

| | auto | assisted (peers from Utz's 2026 proxy) |
|---|---|---|
| model stage | **stopped**: one SIC peer (Medifast), and the Comps tab's quartile formulas error with one peer | ran through handoff |
| peer Jaccard vs Citi | 0.00 | 0.67 (6 of Citi's 7; Post Holdings missing) |
| trading range, premiums IoU | 0.97, 0.97 | 0.97, 0.97 |
| comps, DCF ranges | negative | negative ($-5.44 to $-3.61; $-9.63 to $-1.63) vs Citi's $5.70-$9.00 and $10.60-$14.80 |
| revenue projections, mean abs error | 6.3% | 6.3% |
| EBITDA projections, mean abs error | 56% | 56% |
| deck analyses precision / recall | – | 0.80 / 0.57 (no precedents, price targets or future share price; an LBO Citi did not show) |
| letter: filed phrases carried / elements missing | – | 0.06 / "unaffiliated" holders |
| bottom line | – | agrees (fair), but only because the offer sits above every range, including the negative ones |

What the backtest found, in order of effect:

1. **Up-C structure.** Utz's Class A stock is 62.4% of the economic interest; the rest is Class V units held by the founders.
   The model takes Class A shares only (88.3 million) **and** subtracts the book noncontrolling interest ($628 million) for
   the units, so equity value goes negative. Citi values the whole company and takes 62.4%. The units should be counted as
   shares (or the NCI valued at market), not deducted at book value.
2. **Reported vs adjusted EBITDA.** LTM EBITDA from EBIT plus D&A is $108 million; Citi's LTM Adjusted EBITDA is $219 million
   (impairments, transformation costs, stock compensation added back). Every EBITDA-based number inherits the gap, and the
   target appears to trade at 19.1x where the market sees about 10x.
3. **SIC peers.** SIC 2090 had one usable peer. A pre-cutoff, leak-free peer source exists in every target's own proxy
   statement (the compensation peer group) and recovered six of Citi's seven peers here; it could be the automatic fallback.
4. **One peer stops the model** (`#VALUE!` and `#DIV/0!` in the Comps quartiles). The thin-peer flag fires, but the formulas
   should degrade rather than error.
5. **Analyses not built.** Precedent transactions, analyst price targets and future share price are in Citi's section; the
   lifecycle builds none of them (stated in `lifecycle.md`), so valuation recall is 0.67 at best.
6. **The 13e-3 letter** does not address fairness to the "unaffiliated" stockholders, which a 13e-3 opinion does.

## Second run: Up-C fix and EBITDA judgment calls (2026-11-23)

After the first run, the fetch reads management's LTM Adjusted EBITDA ($219.3 million) and the as-converted share count (143.9 million)
from Utz's Q1 2026 earnings release (8-K filed 2026-05-06, before the cutoff), counts the Up-C units as shares, and builds one model per
EBITDA definition. Assisted mode, audit passed:

| | reported (base) | SBC added back | management adjusted | Citi |
|---|---|---|---|---|
| LTM EBITDA ($mm) | 107.8 | 124.5 | 219.3 | 219 (adjusted) |
| comps $/share | 1.03 – 2.15 | 1.58 – 2.88 | **6.85 – 9.14** (IoU 0.63) | 5.70 – 9.00 |
| DCF $/share (perpetuity) | (1.55) – 3.36 | 0.72 – 8.57 | 15.49 – 42.39 | 10.60 – 14.80 |
| projected EBITDA vs management, mean abs error | 56% | 51% | **14%** | |

The EBITDA definition explains the comps gap almost entirely: on management's basis our comps range lands on Citi's. The DCF on the
same basis overshoots, because our WACC is 5.0% against Citi's 7.9%-8.5% (the model flags it); WACC is the next driver to examine.

## Third run: beta method and discount-rate judgment calls (2026-11-25)

The base WACC was 5.0% against Citi's 7.9%-8.5%. Most of the gap was the beta method, which is a fix rather than a judgment
call: we used raw two-year weekly betas, where banks use adjusted (Bloomberg/Blume, 0.67 x raw + 0.33) five-year weekly betas and
unlever high-yield issuers with a debt beta. The model now does all three: adjusted 5-year betas (computed on the WACC tab from the
typed raw beta), a 0.30 debt beta for companies above 3.0x debt / LTM EBITDA (a stand-in for ratings, which are not public data),
and the target's own unlevered beta beside the peer median. Peer median unlevered beta moved from 0.13 to **0.47** (Citi: 0.45);
Utz's own from 0.19 raw to 0.53 (Citi: 0.61).

The remaining inputs are judgment calls, so each is its own workbook on the management EBITDA case (`cases/management+<call>/`),
shown on the book page "Discount Rate: Judgment Calls". No alternative value is taken from Citi's book; each has a public,
pre-cutoff basis.

| | base | own beta | long-bond rf (30-year ^TYX) | ERP 6.5% | all three | Citi |
|---|---|---|---|---|---|---|
| WACC | 6.2% | 6.5% | 6.7% | 6.6% | 7.4% | 7.9% - 8.5% |
| DCF $/share (perpetuity) | 9.87 - 20.09 | 9.03 - 17.76 | 8.51 - 16.39 | 8.82 - 17.20 | 6.92 - 12.61 | 10.60 - 14.80 |
| DCF IoU | 0.41 | 0.48 | 0.53 | 0.50 | 0.26 | |

The base DCF moved from $15.49-$42.39 to $9.87-$20.09. The remaining ~80 bp at "all three" is the cost of debt (ours 5.0%, LTM
interest over debt; Citi 7.8%, an expected market yield) and leverage (35% vs about 40%). With all three calls the range undershoots
Citi's, so the projections and terminal assumptions, not the discount rate, are now the larger difference. FRED and treasury.gov were
unreachable from the cloud session, so the long-bond case used the 30-year yield; a 20-year (FRED DGS20) is used when reachable.

## Fourth run: cost of debt from an implied rating (2026-12-15)

Our pre-tax cost of debt was 5.0%, LTM interest over total debt; Citi used 7.8%, a market yield. The book rate understates what
Utz would pay on new debt (its term loan is swapped and its coupons were set earlier), so the model now prices debt at the market
yield for an implied rating, with rules fixed before scoring: S&P's anchor matrix at the bucket level, financial risk from debt /
credit EBITDA, business risk from scale, and ICE BofA effective yields by rating from FRED on the cutoff date. Utz: $842mm debt over
credit EBITDA of $203mm (management's $219mm less $16mm SBC) is 4.2x, "aggressive"; $1.4bn revenue is "fair" business risk; the
matrix gives BB, and the ICE BofA BB yield on 2026-07-20 was 5.90%. A new judgment case, `+lower_rating`, uses the B yield (7.14%).

| | base | own beta | long-bond rf | ERP 6.5% | rating one lower | all three equity inputs | Citi |
|---|---|---|---|---|---|---|---|
| pre-tax cost of debt | 5.9% | 5.9% | 5.9% | 5.9% | 7.1% | 5.9% | 7.8% |
| WACC | 6.5% | 6.8% | 6.8% | 6.8% | 6.8% | 7.5% | 7.9% - 8.5% |
| DCF $/share (perpetuity) | 9.15 - 18.08 | 8.39 - 16.09 | 8.24 - 15.71 | 8.20 - 15.61 | 8.27 - 15.79 | 6.71 - 12.14 | 10.60 - 14.80 |
| DCF IoU | 0.47 | 0.55 | 0.56 | 0.57 | 0.56 | 0.19 | |

The base WACC gap to Citi's midpoint narrowed from 195 bp to 172 bp, and the base DCF IoU rose from 0.41 to 0.47. The rules put Utz
one bucket above the yield Citi used: Citi's 7.8% is above even our B yield (7.14%), consistent with a B-area rating. We did not
move the thresholds to match, since one deal is not a calibration set. Scale is a crude stand-in for business risk; a deal with a
public rating in its own filings (a credit agreement or 10-K risk factor that names it) should use that instead.

## Running it

```
export EDGAR_UA="Name email"
python3 scripts/backtest/backtest.py all examples/backtest/utz.json <bt dir>                 # auto
python3 scripts/backtest/backtest.py blind examples/backtest/utz.json <bt dir> --assisted    # then audit, score
python3 scripts/backtest/backtest.py blind ... --precedents                                   # also the precedent search, before the opinion date
```

To score the proxy section, run `section-draft` on `<bt dir>/blind` (it is an ordinary deal folder after handoff), then
`score` again. A new held-out deal is a new spec: copy `examples/backtest/utz.json`, fill the signing terms and the record's
accession numbers and documents, and cache the target's prices if Yahoo no longer serves the ticker.

## Fourth run: precedents, analyst targets and future share price (2026-12-15)

The lifecycle now builds selected precedent transactions (from EDGAR), an illustrative future share price analysis and, when a
targets file is supplied, analyst price targets. Assisted mode, audit passed; results in the project's `backtest/utz/precedents-run/`.

| analysis | case | ours $/sh | Citi $/sh | IoU | multiple ours / Citi |
|---|---|---|---|---|---|
| precedents | reported | 7.02 – 13.76 | 10.15 – 13.15 | 0.45 | 16.5x – 25.5x / 10.4x – 12.4x |
| precedents | management | 18.28 – 32.00 | 10.15 – 13.15 | 0.00 | 15.5x – 24.5x / 10.4x – 12.4x |
| future price (reference) | management | 7.50 – 9.93 | 7.85 – 11.45 | 0.53 | 8.2x – 9.7x / 7.8x – 9.4x EV / NTM EBITDA |
| targets | – | not built | 8.00 – 15.00 | – | no leak-free dated source in this environment |

Valuation recall rises from 0.67 to 0.83 (5 of Citi's 6 core analyses); the deck misses only the targets page.

- **Future share price** lands close: our multiples (the target's own EV / NTM EBITDA at the unaffected and one-year median
  prices) bracket Citi's, and the remaining gap is our lower cost of equity (7.6% vs Citi's 9.8%).
- **Precedents** find 8 public food deals (2017-2025: AdvancePierre/Tyson, Inventure/Utz, Snyder's-Lance/Campbell, Blue Buffalo/
  General Mills, Pinnacle/Conagra, Sovos/Campbell, Whole Earth/Ozark, TreeHouse/Investindustrial). Two of them overlap Citi's
  nine (Snyder's-Lance, TreeHouse). The median is 19x LTM EBITDA vs Citi's 11.4x: GAAP EBITDA understates the adjusted figure for
  targets in a bad year (Sovos 38x, Whole Earth 23x), and Citi's set adds lower-multiple deals EDGAR's SIC filter cannot see
  (asset carve-outs such as Pringles, Planters and Skippy; WK Kellogg and Hostess in other SIC codes). The reported-case IoU of
  0.45 is a coincidence of two errors (high multiples on a low EBITDA), not a match.
- **Analyst targets**: the sources found by web search gave headline target changes without reliable dates, so no targets file was
  used; feeding the run Citi-window targets chosen with the answer in view would not be a blind test.

## Fifth run: analyst price targets from S&P Capital IQ news (2026-12-15)

Capital IQ Pro's broker estimate pages were no help: broker names need contributor entitlements, and a delisted company has
no current estimates. Its company news feed (MT Newswires, Dow Jones) carries dated headlines that name the firm and the new
target, e.g. "Price Target Cut to $8.00/Share From $8.50 by UBS". Every such headline dated before the cutoff went into
`examples/backtest/utz-targets.json` (8 headlines, Jan 14 to Jul 16, 2026), each with its wire, date and headline as the source;
nothing was left out to fit Citi's range. The spec passes the file as `assisted.targets`; `blind --assisted` refuses a file
that holds any target dated after the cutoff. The existing rule (latest per firm, 120 days to the cutoff, set in 0.6.0 before
any data was seen) keeps four: UBS $8.00 (Jul 16), Barclays $10.00 (Apr 15), BTIG $10.00 (Apr 14), RBC $15.00 (Apr 9).

| analysis | ours | Citi | IoU |
|---|---|---|---|
| targets | 8.00 – 15.00 (median 10.00, 4 firms) | 8.00 – 15.00 (median 10.50) | 1.00 |

Valuation recall goes to 1.00 (6 of 6). The median differs: Piper Sandler, Jefferies and Stephens also covered Utz, but no
pre-cutoff headline in the feed gives their targets, so Citi likely had one or two more. The range matching exactly is partly
luck (the high and low happen to be firms with headlines). On another deal the feed may miss the extreme targets; treat a
sparse feed as a reason to widen the window, not as a match. The source is a licensed terminal, so the pipeline still takes
targets only from a user-supplied file.

## Sixth run: making the pipeline generalize beyond Utz (2026-12-16)

The held-out check of 0.6.0 on Baldwin (BWIN, Perella), Paya/Priority (PRTH, Barclays) and Surgery Partners (SGRY, Moelis)
found that part of the Utz work did not travel. The Adjusted EBITDA reader only knew Utz's wording and found nothing on the
other three, without saying so; Baldwin's share count was from 2020 and its debt was read as $16mm against $137mm of interest;
SIC peers were poor everywhere; and the cost of capital was low on every deal. 0.7.0 fixes each with a general, documented
method (see lifecycle.md) and nothing tuned to a deal: a table-driven Adjusted EBITDA reader with an LTM roll-forward and a
data warning when it finds nothing; share counts summed over every class from the filing instance, with an Up-C test that
compares the class split to NCI; more debt tags and an interest-versus-debt check; management's Adjusted EBITDA as the base case
when found; 10-K text-similarity peers; and the published CRSP decile size premium in the cost of equity.

Each fix was scored on all four deals, auto mode, as the mean IoU of comps, precedents and DCF (an analysis the bank ran and
we did not build counts as 0):

| version | UTZ | BWIN | PRTH | SGRY | mean |
|---|---|---|---|---|---|
| 0.6.0 (frozen held-out run) | 0.29 | 0.05 | 0.01 | 0.38 | 0.19 |
| 0.7.0, all fixes (end to end) | 0.21 | 0.33 | 0.02 | 0.31 | 0.22 |

Stepwise, rescoring the frozen runs with one fix added at a time: EBITDA reader, shares and debt 0.175; plus the size premium
0.220; plus text peers 0.197. The assisted runs (UTZ, BWIN, SGRY with their proxy peer lists and targets) go from 0.13 to 0.26.
Read the per-deal changes with care. Utz fell because 0.6.0's comps leaned on one SIC peer and the target's own multiple,
which is circular and happened to land on Citi's range. Surgery Partners fell because its 0.6.0 DCF match (0.90) came from two
errors cancelling. The WACC gap to the bank narrowed on all four deals (UTZ -99bp, BWIN -123bp, PRTH -292bp, SGRY -257bp,
from -167 to -343bp before the size premium and the reader fixes).

Text peers are a mixed result and are kept for a stated reason. They lowered per-share IoU on UTZ and BWIN, but moved the comps
multiple midpoint closer to the bank's on three of four deals (BWIN 63% off to 25%, PRTH 111% to 44%, SGRY 10% to 5%) and
overlap a little more with the bank's list (Jaccard UTZ 0 to 0.08, BWIN 0 to 0.10). Paya/Priority stays near zero: high leverage
magnifies the multiple and WACC gaps, and the letter still says not fair. It was not chased, to avoid fitting one deal.

These four deals have now informed development, so they are no longer a clean test. Final validation needs a fresh held-out set
announced after the drafter's cutoff and not looked at during this work (candidates: PAG, BMBL).

## Seventh run: own-multiple anchoring and sum of the parts (2026-12-16)

The final held-out test of 0.7.0 on Penske (PAG, Moelis) and Bumble (BMBL, Goldman Sachs) averaged 0.12 and found two general
gaps. Bumble traded at 2.4x LTM EBITDA and we applied peer multiples of 6-13.5x, so every range sat far above a $6.05 offer that
Goldman found fair. Penske owns 28.9% of Penske Transportation Solutions; Moelis valued the dealerships and the stake separately,
and we applied one dealer multiple to EBITDA that included the stake's income. 0.8.0 adds two fixed rules (lifecycle.md):
selected multiples anchored to the target's own when it trades outside the peers' band, with a `+peer_multiples` case showing
the peers alone; and equity-method investments valued at carrying value beside cash, their income kept out of the EBITDA the
multiples apply to, for the target and its peers.

All six deals were re-run. A fresh fetch differs from last week's for reasons outside this change (EDGAR search returned no
precedents for Baldwin; one Surgery Partners text peer changed), so each new run was also rebuilt with the 0.7.0 model on the
same inputs. Mean IoU of comps, precedents and DCF, same inputs, old code then new:

| | UTZ | BWIN | PRTH | SGRY | PAG | BMBL | mean |
|---|---|---|---|---|---|---|---|
| auto | 0.21 → 0.21 | 0.25 → 0.25 | 0.02 → 0.11 | 0.10 → 0.10 | 0.24 → 0.30 | 0.00 → 0.00 | 0.14 → 0.16 |
| assisted | 0.37 → 0.37 | 0.19 → 0.19 | – | 0.13 → 0.13 | 0.00 → 0.38 | 0.00 → 0.26 | 0.14 → 0.27 |

Bumble assisted now reaches Goldman's conclusion (fair); Bumble auto and Priority Technology auto still do not. Bumble's DCF
moved from $17.72-21.52 to $7.22-10.62 (auto) and $5.92-9.38 (assisted) against Goldman's $4.78-7.12; the rest of the gap is
Goldman's risk-adjusted projections, which we do not model. All six deals informed this work, so none is a clean test now.
