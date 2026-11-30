# Undercurrent

The money flows under the price, read straight from the official publishers that record them.

Oil-tanker trackers show traders where physical barrels are going before the price reflects it.
Undercurrent does the same for the money system, using only official, verifiable releases:

| Section | What it tracks | Why traders watch it | Publisher |
|---|---|---|---|
| **Dollar plumbing** | Fed balance sheet, bank reserves, Treasury cash account (TGA), overnight reverse repo, Standing Repo Facility, SOFR vs the Fed's rate band, discount window, dollar swap lines | Liquidity leaving or entering the banking system; funding stress shows up here first | Federal Reserve (H.4.1), NY Fed, U.S. Treasury |
| **Who buys U.S. debt** | Foreign holdings by country (TIC), Treasuries held at the NY Fed for foreign central banks (weekly), every note/bond auction's bidder split | Foreign demand for Treasuries and how well auctions are absorbed | U.S. Treasury, Federal Reserve |
| **Gold** | Central-bank gold holdings by country, Swiss gold exports by destination, India's gold imports by origin, COMEX positioning, GLD ETF holdings | Who is accumulating physical gold and where it is shipped | IMF, UN Comtrade, CFTC, SPDR issuer |
| **Lending to countries** | IMF credit outstanding by member, every World Bank loan/credit signed, World Bank net flows, which countries' banks are exposed to each borrower | Sovereign stress, bailouts, contagion paths | IMF, World Bank, BIS |
| **Euro-area flows** | TARGET balances by national central bank since 2008 | Money moving between euro-area banking systems (capital flight shows here) | ECB |
| **Positioning** | Net positions of managed money, swap dealers and producers in gold, silver, copper, WTI crude, with 3-year percentile | Crowded trades | CFTC |

## The rule: no assumptions

This is enforced in code, not left to discipline:

- **Every value comes from a publisher response.** Each dataset keeps the exact request URL, retrieval
  time (UTC), HTTP status, byte count and SHA-256 of the raw response. The dashboard's *Sources & checks*
  section lists all of them, so any number can be re-fetched and compared.
- **No estimates, interpolation, forward-fill or proxies.** If a value was not published (for example a
  confidential BIS cell), it is shown as not published. If a source fails, its panel says so and shows
  nothing in its place.
- **Derived numbers are same-date arithmetic only**, with the formula printed next to them
  (e.g. net liquidity = H.4.1 total assets − TGA − ON RRP, all Wednesday levels from one release).
  The only conversion constant is the exact troy-ounce definition (1 oz = 31.1034768 g).
- **Labels are the publishers'.** Series identifiers, country names and BIS dimension labels are read
  from the publishers' code lists, not retyped.
- **Publishers' own flags are kept.** UN Comtrade marks some weights as estimated; those are labelled
  "est." and rankings use the customs value instead. ECB provisional/estimated observation flags are kept.
- **Staleness is detected.** Each dataset has the window its release normally arrives in; anything older
  is flagged *stale* rather than presented as current.
- **Cross-publisher checks.** The Treasury's TGA balance (Daily Treasury Statement) is compared with the
  Fed's H.4.1 figure for the same Wednesday, and the NY Fed's ON RRP results with the H.4.1 line. Differences
  are reported, never "corrected".
- **Readings are facts, not calls.** The "What the data says" list is computed from the data (changes,
  ranks, percentiles). It contains no forecasts or recommendations.

## Run it

Python 3.10+, standard library only (plus `openpyxl` to read the GLD spreadsheet).

```bash
cd undercurrent
pip install -r requirements.txt
python -m undercurrent build          # fetch everything, write dist/snapshot.json and dist/index.html
open dist/index.html                  # self-contained page: data embedded, works offline
```

Other commands:

```bash
python -m undercurrent build --public            # withhold sources whose terms forbid redistribution
python -m undercurrent build --only cot,tga_daily  # fetch a subset while debugging
python -m undercurrent render                    # recompute readings and re-render from dist/snapshot.json (no network)
python -m undercurrent render --public --to share  # shareable copy with restricted sources stripped
python -m pytest -q tests                        # offline tests; fixtures are trimmed real responses
```

A full build makes about 60 requests and takes 5 to 7 minutes, almost all of it UN Comtrade's public
endpoint, which allows one month per request and rate-limits to roughly one request every few seconds.

### Automatic refresh

`.github/workflows/undercurrent.yml` runs the tests on every push that touches this folder, and on
weekdays (and on demand) runs a live `--public` build and uploads the dashboard as a workflow artifact.
To publish it on GitHub Pages, enable Pages with *GitHub Actions* as the source and set the repository
variable `UNDERCURRENT_PAGES=true`. Scheduled runs only fire on the default branch.

## Sources and endpoints

| Dataset id | Endpoint | Cadence |
|---|---|---|
| `tga_daily`, `coupon_auctions` | `api.fiscaldata.treasury.gov` (DTS operating cash balance; auctions_query) | daily; per auction |
| `on_rrp`, `srf`, `sofr`, `effr` | `markets.newyorkfed.org/api` (rp/results, rp/reverserepo/propositions, rates) | daily |
| `fed_balance_sheet` | `www.federalreserve.gov/datadownload` (H.4.1 packages, discovered each run) | weekly |
| `tic_holders` | `ticdata.treasury.gov/.../slt_table5.txt` | monthly |
| `cot` | `publicreporting.cftc.gov` dataset `72hh-3qpy` (Disaggregated, futures only) | weekly |
| `cb_gold`, `imf_credit` | `api.imf.org/external/sdmx/3.0` (IL `RGV_REVS`; FA `CLIMF_USD`/`CLIMF_XDR`) | monthly |
| `bis_claims` | `stats.bis.org/api/v2` (`WS_CBS_PUB`, ultimate-risk basis) | quarterly |
| `target2` | `data-api.ecb.europa.eu` (`TGB`) | monthly |
| `gold_trade` | `comtradeapi.un.org/public/v1/preview` (HS 7108) | monthly |
| `wb_lending`, `wb_net_flows` | `financesonefiles.worldbank.org` (DS00047, DS00001, DS00044) | monthly / fiscal year |
| `gld` | `api.spdrgoldshares.com` historical archive | daily — **not redistributable**, withheld by `--public` |

Licence summaries per publisher are in `undercurrent/model.py` and on the dashboard. U.S. federal data is
public domain; IMF, BIS, ECB, NY Fed and World Bank (CC BY 4.0) allow reuse with attribution; UN Comtrade's
public preview requires attribution (check its terms before commercial use). The SPDR file states that
redistribution needs written consent, so it is excluded from public builds.

## Known gaps (stated, not papered over)

- **Treasury auction results lag in FiscalData.** The auctions dataset lists recent auctions before their
  results are loaded; those rows are skipped and the dataset is flagged stale until results arrive.
- **Fed H.8 (weekly commercial-bank balance sheets)** returned empty files from the Data Download Program
  during development, so bank-level deposits and loans are not yet included.
- **U.S. Census trade data** (e.g. monthly U.S. gold imports) now requires a free API key; not included.
- **Oil.** The tanker-tracking idea needs AIS ship data, which is commercial. EIA's weekly petroleum data is
  official and free with a key; it would be the natural next module.
- **TIC custody attribution.** Holdings are assigned to the custody country, not necessarily the owner's
  (Treasury's own caveat, shown on the dashboard).

## Layout

```
undercurrent/
  undercurrent/
    http.py        fetch + provenance record (URL, time, status, bytes, SHA-256)
    model.py       publishers and licences; Dataset; staleness rules
    sources/       one module per publisher
    derive.py      net liquidity, cross-checks, COT percentiles, factual readings
    build.py       runs every source, writes snapshot.json and the self-contained index.html
  site/index.html  dashboard template (the build embeds the snapshot into it)
  tests/           offline tests with trimmed real responses
```

Not investment advice. The dashboard shows what official sources published; decisions are yours.
