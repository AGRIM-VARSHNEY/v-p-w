# Undercurrent

The money flows under the price, read straight from the official publishers that record them.

Oil-tanker trackers show traders where physical barrels are going before the price reflects it.
Undercurrent does the same for the money system, using only official, verifiable releases.

The page opens on **this week's fast data**: Fed liquidity, the Treasury's cash, repo, SOFR against the Fed's
band, futures positioning and the latest auction, each with an age badge; a panel listing every new release
and revision since the previous run; and a chart of how old every source is. Below that is an
**interactive world map** with seven layers, each tab showing its data age. Click any country for everything
the data says about it; drag to pan, use the buttons, pinch or Ctrl/⌘-scroll to zoom.

| Map layer | What it shows |
|---|---|
| Gold shipments | Swiss gold exports by destination and India's gold imports by origin, as flow lines (latest month or 12 months) |
| Crude oil | Crude imports of China, India, the U.S., Japan and South Korea by origin |
| Central-bank gold | Official gold holdings and 12-month change by country |
| Who holds U.S. debt | Treasury holdings by country and their change |
| IMF & World Bank lending | IMF credit outstanding, World Bank agreements signed, World Bank net flows |
| Bank exposure | Which countries' banks have lent to a chosen borrower (BIS) |
| Euro-area TARGET | Each euro-area central bank's claim on or liability to the Eurosystem |

Below the map, the full charts:

| Section | What it tracks | Why traders watch it | Publisher |
|---|---|---|---|
| **Dollar plumbing** | Fed balance sheet, bank reserves, Treasury cash account (TGA), overnight reverse repo, Standing Repo Facility, SOFR vs the Fed's rate band, discount window, dollar swap lines | Liquidity leaving or entering the banking system; funding stress shows up here first | Federal Reserve (H.4.1), NY Fed, U.S. Treasury |
| **Who buys U.S. debt** | Foreign holdings by country (TIC), Treasuries held at the NY Fed for foreign central banks (weekly), every note/bond auction's bidder split | Foreign demand for Treasuries and how well auctions are absorbed | U.S. Treasury, Federal Reserve |
| **Gold** | Central-bank gold holdings by country, Swiss gold exports by destination, India's gold imports by origin, COMEX positioning, GLD ETF holdings | Who is accumulating physical gold and where it is shipped | IMF, UN Comtrade, CFTC, SPDR issuer |
| **Oil** | Crude imports of the five largest importers by origin, with the year-earlier comparison | Where crude is actually bought, from customs records | UN Comtrade |
| **Lending to countries** | IMF credit outstanding by member, every World Bank loan/credit signed, World Bank net flows, which countries' banks are exposed to each borrower | Sovereign stress, bailouts, contagion paths | IMF, World Bank, BIS |
| **Banks** | Every FDIC-insured bank's call report: deposits, uninsured share, Home Loan Bank borrowing, unrealized securities losses (banks above and below $100bn), and which $10bn+ banks gained or lost deposits | Deposit flight and paper losses are how bank runs start | FDIC |
| **Prices** | Treasury yields (daily), the Fed's dollar indexes (daily), gold, Brent, WTI, copper and silver (monthly averages) | Context for every flow: is the flow moving with the price, or ahead of it? | Federal Reserve (H.15, H.10), IMF |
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
- **Map joins use codes, not guesses.** Each record is placed using the country code its publisher ships
  (IMF/Comtrade alpha-3, BIS/ECB/World Bank alpha-2). The only name-based join is Treasury's TIC table,
  written out as an explicit list in `undercurrent/geo.py`. Institutions (BIS, IMF, ECB), regional loans and
  codes such as Comtrade's "Other Asia, nes" are listed as not placed rather than pinned to a country.
- **Flow lines are labelled for what they are:** they join the two countries named in a customs record; they
  are not shipping routes.
- **Cross-publisher checks.** The Treasury's TGA balance (Daily Treasury Statement) is compared with the
  Fed's H.4.1 figure for the same Wednesday, the NY Fed's ON RRP results with the H.4.1 line, and the customs
  value per ounce of Swiss gold exports (measured weights only) with the IMF's gold price. Differences are
  reported, never "corrected".
- **Caveats sit next to the numbers they qualify:** customs records shipments, not purchases (vaulting); crude
  origin is as declared to customs; Standing Repo use clusters at month-ends (shown from the dates themselves).
- **Readings are facts, not calls.** The "What the data says" list is computed from the data (changes,
  ranks, percentiles). It contains no forecasts or recommendations.

## Run it

Python 3.10+, standard library only (plus `openpyxl` to read the GLD spreadsheet).

```bash
cd undercurrent
pip install -r requirements.txt
python -m undercurrent build          # fetch everything, record history, write dist/index.html (exit 1 if a source failed)
open dist/index.html                  # self-contained page: data embedded, works offline
```

Other commands:

```bash
python -m undercurrent build --public            # withhold sources whose terms forbid redistribution
python -m undercurrent build --only cot,tga_daily  # fetch a subset while debugging
python -m undercurrent render                    # recompute readings and re-render from dist/snapshot.json (no network)
python -m undercurrent render --public --to share  # shareable copy with restricted sources stripped
python -m undercurrent history export 'cot/gold/*' --as-known-on 2026-11-20 --csv gold_cot.csv  # point-in-time data
python -m pytest -q tests                        # offline tests; fixtures are trimmed real responses
```

A first build makes about 130 requests and takes 10 to 12 minutes, almost all of it UN Comtrade's public
endpoint, which allows one month per request and rate-limits hard. Months at least four months old are
then cached in `.cache/` and re-used for up to 35 days (`--no-cache` to disable); each re-used response keeps
its original retrieval time and SHA-256 and is marked as cached on the page.

### Do the flows lead prices?

`undercurrent/research.py` tests whether each flow signal leads its price: Fed net liquidity → 10-year
yield and the dollar; foreign official custody → 10-year yield; bank reserves → 2-year yield; funds'
futures positioning in gold, WTI, copper and silver → the price. Each signal is used only after its
publisher releases it, windows do not overlap, correlation is Spearman, p-values come from 2,000 shuffles,
and a result counts only if it survives a Bonferroni correction for the number of tests. The page shows
the result whatever it is, including "no evidence". It uses today's vintage of the data; the point-in-time
history replaces that as it accumulates.

### History and backtesting

Every build records what is new or revised since earlier runs in `history/` (one small gzipped JSON-lines
file per run, plus a manifest with each response's SHA-256). Values that merely drop out of a fetch window
are not treated as deletions. Replaying the files gives every value a publisher has shown for each period
and when this tool first saw it, so `history export --as-known-on DATE` returns the data exactly as it was
known on that date: no look-ahead from later revisions. The page's "Since the last run" panel lists new
releases and revisions. `history ingest SNAPSHOT.json` records an existing snapshot as a run.

### When something breaks

A source that errors, returns nothing, or returns less than half the observations of the previous run
(usually a format change at the publisher) is marked failed, shown as unavailable on the page, kept out of
history, and makes `build` exit with status 1. Stale data and disagreeing cross-checks are warnings
(`dist/health.json`, `dist/health.md`). In GitHub Actions they appear as annotations on the run.

### Automatic refresh

`.github/workflows/undercurrent.yml` runs the tests on every push that touches this folder, and on
weekdays (and on demand) runs a live `--public` build. It appends history to the `undercurrent-history`
branch (created on the first run), uploads the dashboard as a workflow artifact, and opens a GitHub issue
labelled `undercurrent-health` when a source fails, comments on it while the failure lasts, and closes it
when everything recovers. GitHub emails you for new issues and comments on your repository by default.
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
| `gold_trade`, `oil_trade` | `comtradeapi.un.org/public/v1/preview` (HS 7108 gold; HS 2709 crude) | monthly (China and Korea crude: annual, see below) |
| `countries` | `api.worldbank.org/v2/country` (ISO codes, capital coordinates) | reference |
| `yields`, `dollar` | `www.federalreserve.gov/datadownload` (H.15 Treasury constant maturities; H.10 daily indexes) | daily |
| `commodity_prices` | `api.imf.org` (IMF.RES PCPS: gold, Brent, WTI, copper, silver; USD) | monthly averages |
| `fdic_banks` | `api.fdic.gov/banks/financials` (call reports, summed by the API; $10bn+ banks individually) | quarterly |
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
  during development. Bank-level data comes from FDIC call reports instead, which are quarterly.
- **EIA (daily oil prices, weekly U.S. inventories)** needs a free key passed in the URL; not included here.
  Oil prices come from the IMF's monthly averages.
- **U.S. Census trade data** (e.g. monthly U.S. gold imports) now requires a free API key; not included.
- **Oil.** Live tanker positions need AIS data, which is commercial (Kpler offers a connector, but its cargo
  volumes are model estimates). Customs records via UN Comtrade are used instead. China reports crude imports
  to Comtrade only annually and South Korea's monthly data runs about a year behind, so both are shown as
  calendar-year totals, labelled as such. EIA's weekly U.S. petroleum data (free key) would be a good addition.
- **TIC custody attribution.** Holdings are assigned to the custody country, not necessarily the owner's
  (Treasury's own caveat, shown on the dashboard).

## Map geometry

`site/vendor/` holds Natural Earth 1:110m country shapes (via the `world-atlas` npm package) and the ISO 3166
code table (via `i18n-iso-countries`), with versions and SHA-256 recorded in `site/vendor/manifest.json`.
Regenerate with `python tools/vendor_geo.py`. Shapes that cross the antimeridian are split so the flat
Equal Earth projection draws them correctly. Places too small for the 1:110m map (Singapore, Hong Kong,
Luxembourg, the Cayman Islands…) are marked at their capital using World Bank coordinates.

## Layout

```
undercurrent/
  undercurrent/
    http.py        fetch + provenance record (URL, time, status, bytes, SHA-256)
    model.py       publishers and licences; Dataset; staleness rules
    sources/       one module per publisher
    derive.py      net liquidity, cross-checks, COT percentiles, factual readings
    geo.py         joins every dataset to ISO country codes for the map
    history.py     point-in-time store: new and revised observations per run, as-known-on export
    build.py       runs every source, writes snapshot.json and the self-contained index.html
  site/index.html  map + dashboard template (the build embeds the snapshot and map geometry into it)
  site/vendor/     map geometry and ISO code table, pinned and hashed
  tools/           vendor_geo.py regenerates site/vendor; health_issue.py manages the health issue
  tests/           offline tests with trimmed real responses
```

Not investment advice. The dashboard shows what official sources published; decisions are yours.
