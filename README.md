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
- **Crypto ledger** (`--transaktiot`, requires `--rates`): EUR↔{BTC,ETH,SOL}
  conversions, each shown on the Kraken EUR chart at its EUR price and on the
  Binance USDT chart at `EUR price × (USD per EUR)` from the `--rates` daily
  series (as-of-previous lookup).

## Usage

```bash
# Stocks only
python3 pinefy.py --nordnet events.csv

# Crypto only (rates required)
python3 pinefy.py --transaktiot ledger.csv --rates eurusd.csv

# Both, into one indicator
python3 pinefy.py --nordnet events.csv --transaktiot ledger.csv --rates eurusd.csv
```

Then paste `trades.pine` (default output) into TradingView's Pine editor and add
it to a chart. Adjust the **Marker half-width (bars)** input to taste.

Other flags: `--no-network` (use only the cache), `--refresh` (re-resolve all
ISINs), `--insecure` (TLS-intercepting proxies), `--output`, `--cache`.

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
