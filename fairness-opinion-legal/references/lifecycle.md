# Ticker to proxy: stages, interfaces and drafting conventions

`skills/ticker-to-proxy` runs `scripts/lifecycle/ticker_to_proxy.py`, which chains seven stages. Each stage reads only JSON
files and workbook cells written by earlier stages, and writes its own files under `<deal>/lifecycle/`. A stage can be re-run
alone (`ticker_to_proxy.py stage <name> <deal>`), tested alone, or replaced, as long as its output keeps the schema.

```
ticker ─ fetch ─► company.json ─ terms ─► deal_terms.json ─ model ─► model.xlsx ─(LibreOffice recalc)─► valuation.json
                                                                       │                                   │
                                                                     check ─► model_check.json            deck ─► board_book.pdf, deck.json
                                                                                                               │
                                                     handoff ◄─ opinion_letter.txt, letter.json ◄─ letter ◄────┘
                                                        │
             facts.json, inputs/book.pdf, inputs/book.txt, inputs/opinion_letter.txt, deck_analyses.json
                                                        │
                       precedent-search ─► shell-builder ─► section-draft ─► redline        (the existing pipeline)
```

## Files and schemas

| file | schema | written by | key fields |
|---|---|---|---|
| `company.json` | `company/1` | fetch | `target` and each of `peers`: `name`, `ticker`, `cik`, `sic`, `annual[]` (target only: `fy`, `period_end`, `revenue`, `ebit`, `da`, `capex`, `nwc`, `interest`, `pretax`, `tax`, `net_income`, `sources`), `ltm.values`, `balance` (`cash`, `debt`, `nci`, `preferred`, `as_of`), `shares_out_mm`, `price` (`last`, `date`, `high_52w`, `low_52w`, `avg_30d`, `history_1y`, `beta_raw`); `market.risk_free`, `market.long_rate`, `market.credit_yields` (`grid[]` of `rating`, `yield`, `date`, `series`); `peer_basis`; `synthetic` for the fixture |
| `deal_terms.json` | `deal_terms/1` | terms | `target`, `ticker`, `advisor`, `addressee`, `buyer`, `buyer_type`, `consideration`, `unaffected_price`, `unaffected_date`, `offer_price`, `premium`, `opinion_date`, `regime`, `codename`, `hypothetical: true` |
| `valuation.json` | `valuation/1` | model | `ranges` (`trading_range`, `premiums`, `comps`, `dcf_pgr`, `dcf_exit`, `lbo`, each `low`/`high` per share); `cells` (every output as `{value, cell}`, the cell being the workbook address it was read from); `errors`; `flags`; `assumption_basis` |
| `model_check.json` | list | check | `{rule, cell, detail}` per finding; empty when the model passes |
| `deck.json` | `deck/1` | deck | `pptx`, `pdf`, `house_style`, `pages[]` (`page`, `title`, `analysis`), `analyses` |
| `letter.json` | `letter/1` | letter | `offer_vs_ranges[]`, `supported`, `written`, `forced`, `markers` (the `[bracketed]` items left for the reviewer) |
| `manifest.json` | – | every stage | `stages.<name>.status` ok, stopped or failed, with time and detail |

Units throughout: $ in millions, shares in millions, per-share figures in dollars.

The rule that keeps the documents consistent: **no number downstream of the model is computed in Python.** The deck and the
letter read `valuation.json`, which holds values read back from the recalculated workbook. Change an assumption in Excel,
run `stage revalue`, and the book follows.

## Drafting conventions the model follows (and `check_model.py` enforces)

These are the conventions a bank analyst is held to. They are what lets a reviewer trust a model without re-deriving it.

| rule | convention | why |
|---|---|---|
| C1 | **Blue** font for every typed number (an input or a reported figure); **black** for a formula on the same tab; **green** for a formula that pulls from another tab. Never a formula in blue. | A reviewer can see at a glance what was assumed versus computed, and which cells to change. |
| C2 | **No numbers typed inside formulas** (`=B5*1.05` is the classic error). Only structural constants pass: 0, 1, 2, 3 and 4 (quartile arguments), 0.5 (mid-year), 12 (months), 365 (days). | A buried hardcode silently survives every change to the inputs. |
| C3 | Typed numbers live only on the **input tabs**: Assumptions, Historicals, Comps (each peer's market data) and WACC (peer betas). The DCF, LBO, Sensitivity and Summary tabs are all formulas. | One place to change each assumption. |
| C4 | Every tab states its **units** under the title. | Mixed units are the most common silent error. |
| C5 | After recalculation, **no error values** (`#DIV/0!`, `#REF!`, `#NAME?`, `#VALUE!`, `#N/A`, `#NUM!`, LibreOffice `Err:5xx`). | |
| C6 | **No orphan inputs**: every input on Assumptions feeds some formula. | An input nobody reads is a trap for the next person who changes it. |

Other conventions the builder applies (not machine-checked):

- Each input carries its **source or basis** in the column beside it: the XBRL tag and filing for reported figures, the method for derived defaults (e.g. "3-year average EBITDA margin"), "judgment input" for the rest.
- **Historicals** show the reported figures; **margins and percentages** are formulas under them, so the 3-year averages on the Assumptions tab are live references a reviewer can trace.
- **DCF:** unlevered free cash flow = EBIT less taxes on EBIT, plus D&A, less capex, less the increase in net working capital. Stock-based compensation is treated as a cash cost (not added back). A **stub period** prorates the first projection year from the valuation date, and the **mid-year convention** is an on/off input. Both terminal value methods are shown, each with the **implied** figure of the other (perpetuity → implied exit multiple; exit multiple → implied perpetuity growth) as a cross-check.
- **Projection anchor:** year one starts from the latest **LTM** revenue (not the last fiscal year), with only the rest of the year grown at the year-2 rate, so results reported since the 10-K are not thrown away. The **EBITDA margin** defaults to the LTM margin, held flat, when margins have been rising (LTM at or above the last fiscal year, which is at or above the 3-year average); otherwise to the 3-year average. The basis column says which rule applied.
- **Exit multiple reference:** beside the exit multiple input, the Assumptions tab shows the target's own EV / LTM EBITDA at the unaffected price and the peer median (green links to Comps), so a reviewer sees at once when the peers trade well below the target.
- **Betas and discount-rate judgment calls:** peer and target betas are 5-year weekly against the S&P 500, adjusted
  0.67 x raw + 0.33 on the WACC tab (the weight is an Assumptions input), and unlevered with a 0.30 debt beta for a company above
  3.0x debt / LTM EBITDA (treated as high yield; both are inputs). The target's own unlevered beta sits beside the peer median, and
  "Beta source" on Assumptions picks one. On the richest EBITDA case the model also builds `cases/<case>+own_beta`, `+long_rf`
  (20-year Treasury, or the 30-year when FRED is unreachable), `+erp_high` (6.5%) and `+combined`, each one change from the base
  WACC, shown on the book page "Discount Rate: Judgment Calls".
- **Cost of debt:** the market yield for the target's **implied rating**, not its book rate. LTM interest over debt is what the
  existing debt costs after swaps and older coupons; a valuation needs the cost of new debt. No ratings are public in XBRL, so the
  rating comes from S&P's anchor matrix at the bucket level: financial risk from total debt / credit EBITDA (steps 1.5x, 2x, 3x, 4x, 5x)
  and business risk from scale (LTM revenue: satisfactory at $5bn and above, fair at $1bn-5bn, weak below), with EBITDA / interest
  below 1.5x overriding to CCC. Credit EBITDA is management's Adjusted EBITDA less stock compensation where the earnings release gives
  it (agencies treat SBC as a cost), else EBIT + D&A, so the rating does not change with the EBITDA case. The yield is the ICE BofA
  index effective yield for that rating on the as-of date (FRED, `market.credit_yields`). The WACC tab shows the inputs, the rating,
  the whole yield grid and the book rate. Without FRED the model falls back to the book rate. The `+lower_rating` case uses the next weaker bucket's yield.
- **EBITDA judgment calls:** the base case is reported EBITDA (EBIT + D&A, stock-based compensation a cash cost). Where the data
  supports it, the model stage also builds each alternative as its own workbook under `lifecycle/cases/<case>/`: `ex_sbc` (SBC
  added back, for the target and every peer, as a bank's "not burdened by stock-based compensation" EBITDA) and `management`
  (the target's LTM Adjusted EBITDA as its latest earnings release states it, read by `earnings_release.py`; the add-backs beyond
  SBC are LTM only, so the margin is the LTM margin held flat; peers stay on the SBC-added-back basis, since their adjusted figures
  are not fetched). Each case is recalculated and checked like the base model; `valuation.json["cases"]` carries its ranges, and the
  book adds an "EBITDA Definition: Judgment Calls" page. The letter and the proxy pipeline use the base case.
- **Up-C share count:** when the earnings release gives fully diluted shares "on an as-converted basis" above the XBRL count and the
  balance sheet carries noncontrolling interest, the exchangeable units are counted as shares and the book NCI is not deducted
  (deducting it as well double counts the units). The Assumptions tab cites the release.
- **Reverse DCF:** under the DCF value, the DCF tab solves for the perpetuity growth rate and exit multiple the unaffected price implies on the same projected cash flows and midpoint WACC (`rdcf_g`, `rdcf_x` in `valuation.json`). The book's DCF page and the far-from-market flag quote them.
- **WACC:** CAPM cost of equity with the peer median **unlevered beta** (Hamada), relevered at a target debt-to-capitalization; risk-free rate is the 10-year Treasury.
- **Sensitivity grids** are explicit formulas, not Excel data tables, so they compute in any spreadsheet program. The center cell equals the DCF tab's midpoint value; the tests assert it.
- **Signs:** costs and uses of cash are negative in the cash flow build ("Less: ..."), so every subtotal is a plain sum.
- **Summary** (football field) carries each analysis's low and high per share and the offer price; the chart is driven by those cells.

## Board-book house styles

`stage deck --house-style <key>` (also on `run`) picks the book's look from `references/house-styles/<key>.json`. The default,
`auto`, uses the profile whose `match` list names the advisor in `deal_terms.json`, and otherwise `default` (the lifecycle's own
generic look). Profiles: `goldman`, `perella`, `jpm`, `jefferies`, `citi`, `evercore` and `default`.

Each bank profile is read from that bank's board presentations filed as SC 13E-3 (c) exhibits (four to seven decks per bank,
2019–2026; `references/house-styles/research/` holds the readings, the comparison and the list of filings). A profile sets the
page size, typefaces, palette, title treatment (rule, accent bar, or Evercore's section-name title over a page subtitle), the
confidentiality legend, footer and page-number position, table header and median-row fills, number spacing (Goldman's
`$ 45.14` / `7.9 x`), whether there is a contents page and how section dividers look, the cover, and the football field
(bar colors by method, where the reference-only rows sit and how they are labeled, label blocks, a commentary column, and
the color, dash and label position of the offer and unaffected-price lines). Where a bank uses several templates, the profile
follows the one its `template` field names.
Table density and type scale, header rules and underlines, a list-style contents page (size, pitch, indent, colors, numeral
column), cover and divider placement, and the football field's column headers, two-tier labels, numbered circles, description
column position, implied EV / LTM EBITDA column, value axis and rotated reference label are profile settings too. `comps`
chooses the peer statistics shown, where the Company's row sits, or a bar chart of peers by EV / LTM EBITDA.
`stage deck --advisor "<name>"` sets the advisor in `deal_terms.json` before the book is built (re-run `letter` and `handoff`
afterwards). `research/DIFFERENCES.md` lists what still differs from each bank's filed books, page by page.

Fixed in every style: no logo, wordmark or proprietary typeface (a standard face stands in); the ILLUSTRATIVE stamp and the
hypothetical-transaction disclaimer on every page; and a Disclaimer page stating the materials were not prepared, reviewed
or approved by the advisor, and that only the layout conventions follow its public filings. Page titles keep the names the
book classifier recognizes, so every style hands off the same analyses (the tests run each style through `handoff`).

To add a bank: copy a profile, set `match` to words from the advisor's legal name, and fill the fields from its filed decks.

## Limits, stated in the outputs

- Projections are derived from reported history, not management's; they are labeled illustrative on the model, the book and in the letter's review list.
- **Selected precedent transactions** come from EDGAR (`precedent_deals.py`): the merger proxies (DEFM14A/C) and Schedule 14D-9s
  filed in the last ten years, before the cutoff, by companies in the target's and the peers' SIC codes (widened to the three-digit
  groups when fewer than three deals qualify); the consideration per share is read from the filing (a stock or mixed deal only
  where the filing states its implied value), the announcement date from the merger agreement's date, and the target's LTM
  figures, balance sheet and shares from XBRL as filed before announcement. Deals below 10% of the target's enterprise value are
  dropped. LTM EBITDA adds back impairment and restructuring charges (largest tag in each group, LTM even when the charge is new
  this year) and, outside the reported case, SBC; it is still GAAP-derived, not the adjusted EBITDA the acquirer saw, so
  distressed targets show high multiples. Asset and private deals leave no filing: add them with `--precedent-deals deals.json`.
  `--no-precedents` skips the search. The model's Precedents tab is an input tab; the selected range is the 25th-75th percentile.
- **Analyst price targets** have no free public feed (Yahoo's analyst modules need a session cookie this pipeline does not use),
  so they come only from `--targets targets.json`: a list of `{firm, date, target, source}`. Targets dated after the cutoff or
  more than 120 days before it are dropped, and only the latest per firm is kept. Without the file the book names no targets.
  Shown undiscounted, for reference only, on the Research tab and the football field.
- **Illustrative future share price** (FuturePrice tab, reference only): EV / NTM EBITDA multiples from the target's own
  multiple at the unaffected price and at its one-year median closing price (the same NTM EBITDA; historical consensus is not
  public), applied to NTM EBITDA at each of the next three fiscal year ends, less net debt rolled forward with levered free cash
  flow, per current share, discounted to the valuation date at the cost of equity. The range is the low and high across the six.
- The letter counts precedents among the core analyses for its "below most ranges" test; trading range, future price and targets
  are reference items and do not count.
- Shares are basic shares from the latest 10-Q/10-K cover page, not fully diluted; when the XBRL company facts carry no single cover count (more than one share class), the latest diluted weighted average.
- Peers come from the target's SIC code (widened to the three-digit industry group when fewer than three qualify). SIC codes are coarse: the model flags a target that trades outside its peers' interquartile range, a set of fewer than three, and comps or DCF midpoints more than 30% from the market price.
- The premiums paid range is a judgment input, not a premiums study.
- The LBO charges interest on the opening debt throughout (no circularity); it is a screen of a sponsor's ability to pay, not a financing model.
