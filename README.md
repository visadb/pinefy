# pinefy

Turn your brokerage and crypto trade history into a **TradingView Pine Script
v6 indicator** that marks every buy and sell on the matching chart.

`pinefy.py` reads your trades, resolves each instrument to a TradingView symbol,
and generates one `.pine` file. Apply that indicator to any of your charts and
it draws — for that symbol only — one marker per candle per side at the
**volume-weighted average price**: a green line for buys, red for sells, with
the total volume labelled below (buys) / above (sells) the candle. On stock
charts, yellow lines connect each sell to the buys it consumes in FIFO order.

No third-party packages — **Python 3 standard library only**.

## Sources

Give any combination; a source is included only when its argument is passed.

- **Nordnet stock/ETF export** (`--nordnet`): each instrument's ISIN is resolved
  to a TradingView ticker via TradingView's symbol search, disambiguated by a
  fixed exchange priority (`XETR → OMXHEX → NASDAQ → NYSE → CBOE`, else the best
  remaining listing). US securities (ISIN starting with `US`) look at the US
  exchanges first (`NASDAQ → NYSE → AMEX → NYSE Arca → CBOE → XETR → OMXHEX`),
  because Nordnet quotes their trade prices in USD. Resolved mappings are cached in an editable
  `.pinefy_ticker_cache.json`; hand-edits always win.
- **Crypto ledger** (`--crypto`, requires `--rates`): EUR↔{BTC,ETH,SOL}
  conversions, each shown on the Kraken EUR chart at its EUR price and on the
  Binance USDT chart at `EUR price × (USD per EUR)` from the `--rates` daily
  series (as-of-previous lookup). Partial fills of one order are bundled by
  minute, and orders under `--min-crypto-eur` (default 100) are dropped as dust.
- **Manual trades** (`--manual`): a hand-written CSV for anything else, such
  as physical gold. Each row names its TradingView symbol, exact time, side,
  price and label text.

## Usage

```bash
# Stocks only
python3 pinefy.py --nordnet events.csv

# Crypto only (rates required)
python3 pinefy.py --crypto ledger.csv --rates eurusd.csv

# Manual trades only
python3 pinefy.py --manual manual.csv

# All, into one indicator
python3 pinefy.py --nordnet events.csv --crypto ledger.csv --rates eurusd.csv \
    --manual manual.csv
```

Then paste `trades.pine` (default output) into TradingView's Pine editor and add
it to a chart. Adjust the **Marker half-width (bars)** input to taste.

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

A row becomes a trade only when it converts **between EUR and one of BTC, ETH,
or SOL**:

- **Buy** (paid EUR, received coin): `valuutta (maksettu)` = `EUR`,
  `valuutta (vastaanotettu)` ∈ {`BTC`,`ETH`,`SOL`}. Price =
  `maksettu / vastaanotettu` (EUR per coin); volume = the coin amount.
- **Sell** (paid coin, received EUR): the mirror. Price =
  `vastaanotettu / maksettu`; volume = the coin amount.

Everything else is ignored: non-`CONVERSION` rows, other coins, and
crypto↔crypto or USD/USDT conversions. Numbers use a `.` decimal separator
(e.g. `1.05479099`).

#### Bundling and the dust threshold

Exchanges book one order as several partial fills seconds apart, so a single
order can arrive as a dozen tiny rows. Conversions sharing a **minute, coin and
side** are therefore merged into one order — priced at its volume-weighted
average — before anything is filtered. Buys and sells stay apart: they are
opposite orders, and netting them would distort both the price and the drop
decision.

Orders worth less than `--min-crypto-eur` (**default 100**) are then dropped as
dust: network transfer fees, exchange inactivity fees, forgotten refunds and
similar noise that would otherwise draw a marker indistinguishable from a real
trade. The comparison uses the EUR leg exactly as booked, so an order worth
exactly the threshold is kept. Pass `--min-crypto-eur 0` to keep everything.

Bundling only decides what survives — it does not move markers. A day bucket
already sums `qty` and `price × qty`, and a bundle sums to the same.

Example (header + one buy, one sell):

```csv
transaktion #,aika (UTC),tyyppi,maksettu,valuutta (maksettu),vastaanotettu,valuutta (vastaanotettu),kulu,valuutta (kulu),lähdelompakko,kohdelompakko,vaihtorahalompakko,lohkoketjun transaktio-id,kuvaus
1,2021-01-15 09:30:00+00:00,CONVERSION,1000.0,EUR,0.03,BTC,2.5,EUR,KRAKEN,KRAKEN,,,Kraken osto
2,2021-06-20 14:00:00+00:00,CONVERSION,0.5,ETH,1200.0,EUR,1.8,EUR,KRAKEN,KRAKEN,,,Kraken myynti
```

### `--rates` — EUR/USD daily series (required with `--crypto`)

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

### `--manual` — manually listed trades

**UTF-8, comma-separated**, with exactly this header row.

| Column | Meaning |
| --- | --- |
| `symbol` | TradingView symbol, e.g. `OANDA:XAUEUR` (gold, EUR per ounce) |
| `timestamp` | ISO 8601 time with a UTC offset, e.g. `2025-04-11T09:14:00+03:00` |
| `type` | `BUY` or `SELL` |
| `price` | Price in the chart's own unit and currency, `.` as decimal separator |
| `amount` | Freeform text, shown as the marker's label |
| `note` | Freeform text, ignored by the tool; may be empty |

```csv
symbol,timestamp,type,price,amount,note
OANDA:XAUEUR,2024-03-01T12:00:00+02:00,BUY,1900.50,1x50g,"Bought at a shop, in cash"
```

Quote values that contain commas. A malformed row stops the run with an error.
`--adjustments` factors scale the price but leave `amount` as written.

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
  "NASDAQ:NVDA": [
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

Manual trades are placed by their exact timestamp instead, on the candle that
contains it. Each keeps its own price line, and the labels of same-side
trades sharing a candle are stacked into one.

## How sells connect to buys

On stock and ETF charts, a thin yellow line runs from each sell marker to the marker of every buy it
consumes, oldest buys first (FIFO). One sell can consume several buys, and one
buy can be split over several sells. Quantities are matched per chart symbol
after corporate action adjustments, so splits do not break the matching.

- Crypto trades are not connected: there are so many that the lines would bury
  the candles.
- A quantity sold beyond the known holdings stays unconnected, as does a sell
  whose buy precedes the chart's loaded history.
- Manual trades are not connected, because their `amount` is freeform text.
- TradingView keeps at most about 500 lines per indicator. Past that, the
  connecting lines of the oldest sells disappear first, before any marker.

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
