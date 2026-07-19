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
  `.pinefy_ticker_cache` (JSON); hand-edits always win.
- **Crypto ledger** (`--crypto`, requires `--rates`): EUR↔{BTC,ETH,SOL}
  conversions, each shown on the Kraken EUR chart at its EUR price and on the
  Binance USDT chart at `EUR price × (USD per EUR)` from the `--rates` daily
  series (as-of-previous lookup).

## Usage

```bash
# Stocks only
python3 pinefy.py --nordnet events.csv

# Crypto only (rates required)
python3 pinefy.py --crypto ledger.csv --rates eurusd.csv

# Both, into one indicator
python3 pinefy.py --nordnet events.csv --crypto ledger.csv --rates eurusd.csv
```

Then paste `trades.pine` (default output) into TradingView's Pine editor and add
it to a chart. Adjust the **Marker half-width (bars)** input to taste.

Other flags: `--no-network` (use only the cache), `--refresh` (re-resolve all
ISINs), `--insecure` (TLS-intercepting proxies), `--output`, `--cache`.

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
crypto↔crypto or USD/USDT conversions. Rows whose `kuvaus` contains
`(siirtokulu)` are skipped as transfer-fee dust. Numbers use a `.` decimal
separator (e.g. `1.05479099`).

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

## How markers merge

Trades are grouped per *period* — a day on intraday/daily charts, the whole bar
on weekly/monthly — and merged (total quantity, VWAP price). Intraday, a day's
trades land on the **middle candle of the day** (the ledger has no intraday
timestamps). The marker line is centered with `xloc.bar_index`, so it stays put
and scales with zoom.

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

The generated `.pine` file and the `.pinefy_ticker_cache` embed your actual
trade prices, dates, volumes, and holdings. They are git-ignored here — keep
them out of any public repository.
