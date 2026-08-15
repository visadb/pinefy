# pinefy

Turn your brokerage and crypto trade history into a **TradingView Pine Script
v6 indicator** that marks every buy and sell on the matching chart.

`pinefy.py` reads your trades, resolves each instrument to a TradingView symbol,
and generates one `.pine` file. Apply that indicator to any of your charts and
it draws — for that symbol only — one marker per candle per side at the
**volume-weighted average price**: a green line for buys, red for sells, with
the total volume labelled below (buys) / above (sells) the candle.

No third-party packages — **Python 3 standard library only**.

## Sources

Give either or both; a source is included only when its argument is passed.

- **Nordnet stock/ETF export** (`--nordnet`): each instrument's ISIN is resolved
  to a TradingView ticker via TradingView's symbol search, disambiguated by a
  fixed exchange priority (`XETR → OMXHEX → NYSE → NASDAQ → CBOE`, else the best
  remaining listing). Resolved mappings are cached in an editable
  `.pinefy_ticker_cache.json`; hand-edits always win.
- **Crypto ledger** (`--crypto`, requires `--eur-usd-rates`):
  - EUR↔{BTC,ETH,SOL} conversions, each shown on the Kraken EUR chart at its
    EUR price and on the Binance USDT chart at `EUR price × (USD per EUR)` from
    the `--eur-usd-rates` daily series (as-of-previous lookup).
  - BTC↔alt conversions, shown on the BTC charts at the BTC amount's EUR price
    from the `--eur-btc-rates` series, and on the bare `ALTBTC` pair chart at
    the exact price the ledger booked. A swap of ETH or SOL also marks that
    coin's own charts at `BTC per coin × EUR per BTC`. Give
    `--eur-btc-rates` to include these at all: without it the BTC leg has no
    price, and the swaps are left out of the run (and counted in its summary).

  Partial fills of one order are bundled by minute, and orders under
  `--min-crypto-eur` (default 100) are dropped as dust — for a swap, the BTC
  leg's EUR value decides.

## Usage

```bash
# Stocks only
python3 pinefy.py --nordnet events.csv

# Crypto, EUR trades only
python3 pinefy.py --crypto ledger.csv --eur-usd-rates eurusd.csv

# Crypto, BTC↔alt swaps included
python3 pinefy.py --crypto ledger.csv --eur-usd-rates eurusd.csv \
    --eur-btc-rates eurbtc.json

# Both sources, into one indicator
python3 pinefy.py --nordnet events.csv --crypto ledger.csv \
    --eur-usd-rates eurusd.csv --eur-btc-rates eurbtc.json
```

Then paste `trades.pine` (default output) into TradingView's Pine editor and add
it to a chart. Its inputs: **Marker half-width (bars)**, **Label spacing (% of
price)**, and the **EUR trades** / **Alt swaps** toggles.

Other flags: `--no-network` (use only the cache), `--refresh` (re-resolve all
ISINs), `--insecure` (TLS-intercepting proxies), `--min-crypto-eur` (crypto dust
threshold in EUR, default 100; `0` keeps everything), `--adjustments`,
`--output`, `--cache`.

## Input file formats

### `--nordnet` — Nordnet stock/ETF transactions

This is the standard Nordnet transaction export. To produce it:

1. Go to <https://www.nordnet.fi/tapahtumat/>.
2. Filter to the transactions you want.
3. Click the **"Vie CSV-tiedostoon"** button to download the CSV.

The file is **UTF-16, tab-separated**, with a header row. pinefy reads the
columns below; the export contains more, which are ignored:

| Column | Meaning | Used for |
| --- | --- | --- |
| `Tapahtumatyyppi` | Event type | Only `OSTO` (buy) and `MYYNTI` (sell) rows are used; all others ignored |
| `ISIN` | Instrument ISIN | Resolved to a TradingView ticker |
| `Kauppapäivä` | Trade date, `YYYY-MM-DD` | Which candle |
| `Määrä` | Quantity | Volume label |
| `Kurssi` | Price per unit | Marker price |

Numbers use a comma decimal separator and spaces for thousands (e.g.
`1 234,56`), as in the Finnish export.

### `--crypto` — crypto conversion ledger

A **custom CSV format**. It must be **UTF-8, comma-separated**, with a header row containing at least these
columns (any others are ignored):

| Column | Meaning |
| --- | --- |
| `tyyppi` | Transaction type; only `CONVERSION` rows are considered |
| `aika (UTC)` | Timestamp; its date part (`YYYY-MM-DD…`) selects the candle |
| `maksettu` | Amount paid |
| `valuutta (maksettu)` | Currency paid |
| `vastaanotettu` | Amount received |
| `valuutta (vastaanotettu)` | Currency received |
| `kuvaus` | Free-text description |

A row becomes a trade when it converts **between EUR and one of BTC, ETH, SOL**
or **between BTC and any other coin**:

- **EUR buy** (paid EUR, received coin): `valuutta (maksettu)` = `EUR`,
  `valuutta (vastaanotettu)` ∈ {`BTC`,`ETH`,`SOL`}. Price =
  `maksettu / vastaanotettu` (EUR per coin); volume = the coin amount.
- **EUR sell** (paid coin, received EUR): the mirror. Price =
  `vastaanotettu / maksettu`; volume = the coin amount.
- **BTC swap** (one leg `BTC`, the other any non-stablecoin): drawn three
  times — on the BTC charts (volume = the BTC amount, price = EUR per BTC from
  `--eur-btc-rates`), on the bare `ALTBTC` chart (volume = the alt amount,
  price = BTC per alt from the row itself), and, when the alt is ETH or SOL, on
  that coin's own EUR/USDT/USD charts at the derived EUR price.

Everything else is ignored: non-`CONVERSION` rows, EUR↔alt conversions for
coins with no ticker here, and alt↔alt conversions with no BTC leg. BTC↔stable-
coin rows (`USDT`, `USDC`, `USD`, `DAI`, …) are skipped too — their pair chart
does not exist on any exchange — and counted in the run summary so the omission
is visible. Numbers use a `.` decimal separator (e.g. `1.05479099`).

#### Bundling and the dust threshold

Exchanges book one order as several partial fills seconds apart, so a single
order can arrive as a dozen tiny rows. Conversions sharing a **minute and pair
of currencies** are therefore merged into one order — priced at its
volume-weighted average — before anything is filtered. The direction is part of
the key: a buy and a sell are opposite orders, and netting them would distort
both the price and the drop decision.

Orders worth less than `--min-crypto-eur` (**default 100**) are then dropped as
dust: network transfer fees, exchange inactivity fees, forgotten refunds and
similar noise that would otherwise draw a marker indistinguishable from a real
trade. The comparison uses the EUR leg exactly as booked — or, for a swap with
no EUR leg, the BTC amount priced from `--eur-btc-rates` — so an order worth
exactly the threshold is kept. Pass `--min-crypto-eur 0` to keep everything.

Bundling only decides what survives — it does not move markers. A day bucket
already sums `qty` and `price × qty`, and a bundle sums to the same.

Example (header + one buy, one sell):

```csv
transaktion #,aika (UTC),tyyppi,maksettu,valuutta (maksettu),vastaanotettu,valuutta (vastaanotettu),kulu,valuutta (kulu),lähdelompakko,kohdelompakko,vaihtorahalompakko,lohkoketjun transaktio-id,kuvaus
1,2021-01-15 09:30:00+00:00,CONVERSION,1000.0,EUR,0.03,BTC,2.5,EUR,KRAKEN,KRAKEN,,,Kraken osto
2,2021-06-20 14:00:00+00:00,CONVERSION,0.5,ETH,1200.0,EUR,1.8,EUR,KRAKEN,KRAKEN,,,Kraken myynti
3,2017-03-04 11:05:00+00:00,CONVERSION,0.25,BTC,90.0,ZEC,0.001,BTC,POLONIEX,POLONIEX,,,ZEC-vaihto
```

### `--eur-usd-rates` — EUR/USD daily series (required with `--crypto`)

Used to price the Binance USDT charts as `EUR price × (USD per EUR)`. Download it
from
<https://www.macrotrends.net/2548/euro-dollar-exchange-rate-historical-chart>
(use the CSV download on that page). The file is **UTF-8**, with a
`"Date","Value"` header, `MM/DD/YYYY` dates, and USD-per-EUR values — e.g.:

```csv
"Date","Value"
"06/12/2026",1.1575
"06/15/2026",1.1442
```

Gaps (weekends/holidays) are fine; the most recent value on or before each trade
date is used.

### `--eur-btc-rates` — EUR/BTC series (optional; enables BTC↔alt swaps)

Gives the BTC leg of a swap its EUR price: the ledger row says how much BTC and
how much of the alt changed hands, but nothing about what either was worth. A
CoinGecko market-chart export supplies it — **UTF-8 JSON**, a list of
`[millisecond epoch, EUR per BTC]` pairs:

```json
[[1367107200000, 103.1862], [1367193600000, 110.3745]]
```

Fetch it from CoinGecko's
`/api/v3/coins/bitcoin/market_chart?vs_currency=eur&days=max` and keep the
`prices` array.

Lookups are **by timestamp, not by date** — such an export is daily for older
history but intraday for its recent tail, where a single day holds many
samples and the one in force at the trade's minute is the right price. The
most recent sample at or before that instant is used; a conversion older than
the whole series is dropped and counted in the run summary.

Leave the flag off and the swaps go with it — every BTC↔alt conversion is left
out, the `ALTBTC` charts disappear, and the BTC charts show only their EUR
trades. The run says how many it dropped, so the omission is never silent.

### `--adjustments` — corporate action adjustments (optional)

TradingView charts show *adjusted* history: a split or a spin-off rescales
every candle before the ex-date. Trades made before such an event were priced
on the old scale, so their markers float away from the candles unless they are
rescaled too. `.pinefy_adjustments.json` (hand-edited) supplies the factors,
keyed by TradingView ticker:

```json
{
  "XETR:TKA": [
    { "date": "2025-10-20", "price": 0.65,
      "gives": { "ticker": "XETR:TKMS", "qty": 6.7, "cost": 52.71 },
      "note": "SPIN OFF TKA -> TKMS 20:1" }
  ],
  "XETR:NVD": [
    { "date": "2024-06-10", "price": 0.1, "qty": 10, "note": "split 1 -> 10" }
  ]
}
```

| Field | Meaning |
| --- | --- |
| `date` | Ex-date, `YYYY-MM-DD`. Required. |
| `price` | Price multiplier for trades **before** the ex-date. Default `1.0`. |
| `qty` | Quantity multiplier for those trades. Default `1.0`. |
| `gives` | Optional: shares received, drawn as a buy marker on `ticker` at `cost` (per-share cost basis carved out of the parent). |
| `note` | Free text, ignored by the tool — record how the factor was derived. |

A trade **on** the ex-date is left alone: it already printed at the new price.
Several events on one ticker compound, so list order does not matter. An entry
with no `price`, `qty` or `gives` is legal and means "reviewed, nothing to
adjust" — use it to silence the warning below.

**Deriving the factors.** A split or bonus issue is just `price = 1 / ratio`
and `qty = ratio`. A spin-off needs the parent's last cum-date close and the
value that left the share:

```
value out per parent share = child shares per parent x child reference price
factor                     = (cum-date close - value out) / cum-date close
gives.cost                 = (1 - factor) x parent cost / gives.qty
```

**Unconfigured events are reported.** pinefy scans the Nordnet export for
splits, spin-offs and bonus issues and warns on stderr about any that no entry
covers, so a future corporate action cannot silently misplace your markers.
Spin-offs are booked against the *child* instrument, so an entry on the parent
acknowledges them through its `gives.ticker`.

## How markers merge

Trades are grouped per *period* — a day on intraday/daily charts, the whole bar
on weekly/monthly — and merged (total quantity, VWAP price). Intraday, a day's
trades land on the **middle candle of the day** (the ledger has no intraday
timestamps). The marker line is centered with `xloc.bar_index`, so it stays put
and scales with zoom.

Crypto markers also group by **counter currency**, so a day that sold BTC for
EUR and swapped BTC for ZEC draws two red lines at their own averages rather
than one blended one. A **swap's** label carries a second line naming the coin
on the other side: `← CUR` when the charted asset was received, `→ CUR` when it
was paid — on `BTCEUR`, `→ ZEC` for BTC sold into ZEC. Trades against EUR stay
a bare quantity; EUR is the default, and an arrow on every marker would only
make them bigger.

### Telling several markers on one candle apart

A busy day on `BTCEUR` can carry a dozen markers of the same side. Two things
keep it readable:

- **Colour.** Buys are green and sells red, but every swap takes a *shade* of
  its side picked by counter currency, and its price tick takes the same one —
  so a tick can be matched to its label. EUR trades keep the plain green/red.
  The generator assigns the shades, choosing them so that swaps sharing a
  candle land on different ones wherever the palette allows.
- **Spacing.** Labels of one candle and side stack outward from that side's
  outermost price, one step each. The step is **Label spacing (% of price)**,
  4 % by default — turn it down for a tighter column, up if the labels still
  touch on your chart. The price ticks never move; they mark real prices.

## The 500-drawing cap

TradingView draws at most 500 lines and 500 labels per chart and silently
discards the oldest beyond that. The script creates markers oldest first, so
what a busy chart loses is its earliest history, and two inputs — **EUR
trades** and **Alt swaps**, both on by default — hide either kind to bring the
rest back. pinefy warns on stderr for every chart over the cap, with the split
between the two kinds:

```
  ! KRAKEN:BTCEUR: 706 markers (245 EUR, 461 swap) — TradingView draws the
    newest 500; untick 'EUR trades' or 'Alt swaps' to see the rest.
```

## Inside the generated script

TradingView compiles a script under two size limits that a few thousand
markers run straight into: the main body may not exceed a certain size
(CE10295), and the whole script is capped at ~100 000 tokens — roughly one per
non-whitespace character (CE10117). The generator works within both:

- Every symbol's data sits in a `_loadN()` function, chunked to keep any one
  scope small, and the drawing pass is a function too. The main body only
  declares the arrays and calls them.
- Numbers are cut to **6 significant digits** — more than a marker's price or
  volume label can show — with no trailing `.0`.
- Dates are stored as a first date plus day-steps, and a column of nothing but
  zeros as a single `array.clear`.

Together those hold the real portfolio here (120 symbols, ~2 300 markers) at
about 73 000 tokens. If a future export overruns the limit anyway, the honest
lever is `--min-crypto-eur`: a higher floor means fewer, larger orders.

## Development

The tool is stdlib-only; testing and linting use `pytest`, `mypy`, and
`pycodestyle`:

```bash
pip install pytest mypy pycodestyle
pytest pinefy_test.py
mypy pinefy.py
pycodestyle pinefy.py pinefy_test.py
```

## Privacy

The generated `.pine` file, the `.pinefy_ticker_cache.json` and the
`.pinefy_adjustments.json` embed your actual trade prices, dates, volumes, holdings
and cost bases. They are git-ignored here — keep them out of any public
repository.
