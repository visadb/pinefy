#!/usr/bin/env python3
"""Turn Nordnet stock trades and crypto conversions into a TradingView Pine v6
indicator.

Either or both sources feed one output (``trades.pine``); a source is included
only when its argument is given:

* Nordnet stock/ETF trades (``--nordnet``) — each instrument's ISIN is resolved
  to a TradingView ticker (cached, editable).
* Crypto EUR<->{BTC,ETH,SOL} conversions (``--transaktiot``) — each shown on the
  Kraken EUR chart at its EUR price and on the Binance USDT chart at
  ``EUR price * (USD per EUR)`` using the ``--rates`` series (required with
  ``--transaktiot``).

The script draws one marker per candle per side at the volume-weighted average
price: green for buys, red for sells, with the summed volume labelled below
(buys) / above (sells) the candle.

Usage:
    python3 pinefy.py --nordnet events.csv
    python3 pinefy.py --transaktiot ledger.csv --rates eurusd.csv
    python3 pinefy.py --nordnet events.csv --transaktiot ledger.csv --rates eurusd.csv
    # flags: --no-network (cache only), --refresh, --insecure, --output, --cache

The ISIN -> ticker cache lives in ``.pinefy_ticker_cache`` (JSON). Hand-edited
mappings always win and are never overwritten; a ``null`` value marks an ISIN
known to have no TradingView listing so it is not queried again.
"""
from __future__ import annotations

import argparse
import bisect
import csv
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.request
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

# --- constants -------------------------------------------------------------

DEFAULT_OUTPUT = "trades.pine"
DEFAULT_CACHE = ".pinefy_ticker_cache"

BUY = "OSTO"
SELL = "MYYNTI"
TRADE_TYPES = (BUY, SELL)

# Crypto: coin -> (Kraken EUR ticker, Binance USDT ticker). The EUR ticker gets
# the native EUR price; the USDT ticker gets EUR price * (USD per EUR) rate.
CRYPTO_TICKERS = {
    "BTC": ("KRAKEN:BTCEUR", "BINANCE:BTCUSDT"),
    "ETH": ("KRAKEN:ETHEUR", "BINANCE:ETHUSDT"),
    "SOL": ("KRAKEN:SOLEUR", "BINANCE:SOLUSDT"),
}

# TradingView exchange codes in the user's chosen priority order.
EXCHANGE_PRIORITY = ("XETR", "OMXHEX", "NYSE", "NASDAQ", "CBOE")

SEARCH_URL = (
    "https://symbol-search.tradingview.com/symbol_search/"
    "?text={isin}&type=&exchange=&lang=en"
)
_HTTP_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"),
    "Origin": "https://www.tradingview.com",
    "Referer": "https://www.tradingview.com/",
    "Accept": "application/json",
}

_TAG_RE = re.compile(r"<[^>]+>")


# --- data model ------------------------------------------------------------

@dataclass
class Trade:
    """A Nordnet stock/ETF trade row."""
    isin: str
    name: str
    side: str
    is_buy: bool
    qty: float
    price: float
    ymd: int  # trade date as YYYYMMDD


@dataclass
class CryptoTrade:
    """A EUR<->crypto conversion; price is EUR per coin."""
    coin: str
    ymd: int
    is_buy: bool
    qty: float        # coin amount
    eur_price: float  # EUR per coin


@dataclass
class PricedTrade:
    """Source-agnostic trade already resolved to one TradingView ticker."""
    ticker: str
    ymd: int
    is_buy: bool
    qty: float
    price: float


@dataclass
class DayBucket:
    """Per-day, per-side accumulator. ``pv`` is sum(price*qty) so the
    volume-weighted average price is ``pv / qty`` and buckets are additive."""
    buy_qty: float = 0.0
    buy_pv: float = 0.0
    sell_qty: float = 0.0
    sell_pv: float = 0.0

    def add(self, is_buy: bool, qty: float, price: float) -> None:
        if is_buy:
            self.buy_qty += qty
            self.buy_pv += price * qty
        else:
            self.sell_qty += qty
            self.sell_pv += price * qty


# Aggregated shape: {ticker: {ymd: DayBucket}}
Buckets = Dict[str, Dict[int, DayBucket]]


# --- CSV parsing -----------------------------------------------------------

def _to_float(raw: str) -> float:
    """Parse a Nordnet number: comma decimal separator, spaces as grouping."""
    cleaned = raw.strip().replace("\xa0", "").replace(" ", "").replace(",", ".")
    return float(cleaned)


def _to_ymd(iso_date: str) -> int:
    """'2026-07-13' -> 20260713."""
    return int(iso_date.strip().replace("-", ""))


def read_trades(path: str) -> List[Trade]:
    """Read OSTO/MYYNTI rows from a Nordnet UTF-16 TSV export."""
    trades: List[Trade] = []
    with open(path, encoding="utf-16", newline="") as f:
        reader = csv.DictReader(f, delimiter="\t")
        for row in reader:
            side = (row.get("Tapahtumatyyppi") or "").strip()
            if side not in TRADE_TYPES:
                continue
            isin = (row.get("ISIN") or "").strip()
            if not isin:
                continue
            try:
                qty = _to_float(row["Määrä"])
                price = _to_float(row["Kurssi"])
                ymd = _to_ymd(row["Kauppapäivä"])
            except (KeyError, ValueError):
                continue
            trades.append(Trade(
                isin=isin,
                name=(row.get("Arvopaperi") or "").strip(),
                side=side,
                is_buy=(side == BUY),
                qty=qty,
                price=price,
                ymd=ymd,
            ))
    return trades


# --- ISIN -> ticker resolution ---------------------------------------------

def _http_get(url: str, insecure: bool) -> str:
    """Fetch a URL as text. Prefer curl (passes TradingView's Cloudflare /
    TLS fingerprinting); fall back to urllib where curl is unavailable."""
    curl = shutil.which("curl")
    if curl:
        cmd = [curl, "-s", "--max-time", "30"]
        if insecure:
            cmd.append("-k")
        for key, value in _HTTP_HEADERS.items():
            cmd += ["-H", f"{key}: {value}"]
        cmd.append(url)
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            raise OSError(f"curl failed ({result.returncode}): {result.stderr.strip()}")
        return result.stdout
    req = urllib.request.Request(url, headers=_HTTP_HEADERS)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read().decode("utf-8")


def search_tradingview(isin: str, insecure: bool = False) -> List[dict]:
    """Return TradingView symbol-search candidates for an ISIN."""
    raw = _http_get(SEARCH_URL.format(isin=isin), insecure=insecure)
    data = json.loads(raw)
    if isinstance(data, dict):
        data = data.get("symbols", [])
    candidates: List[dict] = []
    for item in data:
        candidates.append({
            "exchange": item.get("exchange", ""),
            "symbol": _TAG_RE.sub("", item.get("symbol", "")),
            "currency_code": item.get("currency_code", ""),
            "found_by_isin": item.get("found_by_isin"),
            "description": _TAG_RE.sub("", item.get("description", "")),
        })
    return candidates


def pick_ticker(candidates: List[dict]) -> Optional[str]:
    """Choose a 'EXCHANGE:SYMBOL' by exchange priority, else the first result.

    Candidates flagged ``found_by_isin == False`` are dropped when any row
    carries the flag (the endpoint occasionally returns loose text matches).
    """
    usable = [c for c in candidates if c.get("found_by_isin") is not False]
    if not usable:
        usable = candidates
    if not usable:
        return None

    def rank(index_cand: tuple) -> tuple:
        index, cand = index_cand
        try:
            prio = EXCHANGE_PRIORITY.index(cand.get("exchange", ""))
        except ValueError:
            prio = len(EXCHANGE_PRIORITY)
        return (prio, index)

    _, chosen = min(enumerate(usable), key=rank)
    exchange = chosen.get("exchange", "")
    symbol = chosen.get("symbol", "")
    if not symbol:
        return None
    return f"{exchange}:{symbol}" if exchange else symbol


@dataclass
class Resolution:
    mapping: Dict[str, str] = field(default_factory=dict)   # isin -> ticker
    unresolved: List[tuple] = field(default_factory=list)   # (isin, name)
    cross_currency: List[tuple] = field(default_factory=list)  # (isin, ticker, cur)


def resolve_all(trades: List[Trade], cache: Dict[str, Optional[str]],
                *, use_network: bool, refresh: bool,
                insecure: bool) -> Resolution:
    """Resolve every distinct ISIN to a ticker, updating ``cache`` in place."""
    res = Resolution()
    # ISIN -> (name, traded currency) for reporting; first seen wins.
    meta: Dict[str, str] = {}
    for t in trades:
        meta.setdefault(t.isin, t.name)

    for isin in dict.fromkeys(t.isin for t in trades):
        name = meta.get(isin, "")
        cached = cache.get(isin, "__missing__")
        need_lookup = refresh or cached == "__missing__"

        if need_lookup and use_network:
            try:
                candidates = search_tradingview(isin, insecure=insecure)
                ticker = pick_ticker(candidates)
            except Exception as exc:  # network/parse failure: skip, report
                print(f"  ! {isin} ({name}): lookup failed: {exc}",
                      file=sys.stderr)
                ticker = None
                candidates = []
            cache[isin] = ticker
            cur = _currency_of(candidates, ticker)
            _record_currency(res, isin, ticker, cur)
        else:
            ticker = None if cached in ("__missing__", None) else cached

        if ticker:
            res.mapping[isin] = ticker
        else:
            res.unresolved.append((isin, name))
    return res


def _currency_of(candidates: List[dict], ticker: Optional[str]) -> str:
    if not ticker:
        return ""
    for c in candidates:
        exch = c.get("exchange", "")
        sym = c.get("symbol", "")
        if (f"{exch}:{sym}" == ticker) or sym == ticker:
            return c.get("currency_code", "") or ""
    return ""


def _record_currency(res: Resolution, isin: str, ticker: Optional[str],
                     currency: str) -> None:
    if ticker and currency and currency != "EUR":
        res.cross_currency.append((isin, ticker, currency))


# --- aggregation -----------------------------------------------------------

def stock_priced_trades(trades: List[Trade],
                        mapping: Dict[str, str]) -> List[PricedTrade]:
    """Resolve stock trades to tickers, dropping unmapped ISINs."""
    priced: List[PricedTrade] = []
    for t in trades:
        ticker = mapping.get(t.isin)
        if ticker:
            priced.append(PricedTrade(ticker=ticker, ymd=t.ymd,
                                      is_buy=t.is_buy, qty=t.qty, price=t.price))
    return priced


def aggregate(priced: List[PricedTrade]) -> Buckets:
    """Group priced trades into {ticker: {ymd: DayBucket}}."""
    buckets: Buckets = {}
    for p in priced:
        by_day = buckets.setdefault(p.ticker, {})
        by_day.setdefault(p.ymd, DayBucket()).add(p.is_buy, p.qty, p.price)
    return buckets


# --- crypto (transaktiot.csv) + EUR/USD rate -------------------------------

def _us_date_to_ymd(raw: str) -> int:
    """'06/15/2026' -> 20260615."""
    mm, dd, yyyy = raw.strip().split("/")
    return int(yyyy) * 10000 + int(mm) * 100 + int(dd)


def load_rates(path: str) -> List[Tuple[int, float]]:
    """Load the USD-per-EUR daily series, sorted ascending by date."""
    rates: List[Tuple[int, float]] = []
    with open(path, encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            try:
                rates.append((_us_date_to_ymd(row["Date"]),
                              _to_float(row["Value"])))
            except (KeyError, ValueError):
                continue
    rates.sort()
    return rates


def rate_asof(rates: List[Tuple[int, float]], ymd: int) -> Optional[float]:
    """USD-per-EUR on the latest date <= ymd (carry forward), or None if ymd
    precedes the whole series."""
    idx = bisect.bisect_right(rates, ymd, key=lambda r: r[0])
    return rates[idx - 1][1] if idx > 0 else None


def parse_crypto_trades(path: str) -> List[CryptoTrade]:
    """Read EUR<->{BTC,ETH,SOL} CONVERSION rows from transaktiot.csv."""
    trades: List[CryptoTrade] = []
    with open(path, encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            if (row.get("tyyppi") or "").strip() != "CONVERSION":
                continue
            # Skip transfer-fee dust (e.g. "... talteen (siirtokulu)").
            if "(siirtokulu)" in (row.get("kuvaus") or ""):
                continue
            paid_cur = (row.get("valuutta (maksettu)") or "").strip()
            recv_cur = (row.get("valuutta (vastaanotettu)") or "").strip()
            if paid_cur == "EUR" and recv_cur in CRYPTO_TICKERS:
                coin, is_buy = recv_cur, True
                eur_raw, coin_raw = row["maksettu"], row["vastaanotettu"]
            elif recv_cur == "EUR" and paid_cur in CRYPTO_TICKERS:
                coin, is_buy = paid_cur, False
                eur_raw, coin_raw = row["vastaanotettu"], row["maksettu"]
            else:
                continue
            try:
                eur = _to_float(eur_raw)
                coin_amt = _to_float(coin_raw)
                ymd = _to_ymd(row["aika (UTC)"][:10])
            except (KeyError, ValueError):
                continue
            if coin_amt <= 0:
                continue
            trades.append(CryptoTrade(coin=coin, ymd=ymd, is_buy=is_buy,
                                      qty=coin_amt, eur_price=eur / coin_amt))
    return trades


def crypto_priced_trades(cryptos: List[CryptoTrade],
                         rates: List[Tuple[int, float]]) -> List[PricedTrade]:
    """Fan out each conversion to its Kraken EUR and Binance USDT tickers.
    The USDT trade is skipped when no rate is available for its date."""
    priced: List[PricedTrade] = []
    for c in cryptos:
        eur_ticker, usdt_ticker = CRYPTO_TICKERS[c.coin]
        priced.append(PricedTrade(ticker=eur_ticker, ymd=c.ymd,
                                  is_buy=c.is_buy, qty=c.qty,
                                  price=c.eur_price))
        rate = rate_asof(rates, c.ymd)
        if rate is not None:
            priced.append(PricedTrade(ticker=usdt_ticker, ymd=c.ymd,
                                      is_buy=c.is_buy, qty=c.qty,
                                      price=c.eur_price * rate))
    return priced


# --- Pine v6 generation ----------------------------------------------------

def _num(x: float) -> str:
    """Compact numeric literal (trim trailing zeros, keep it a float)."""
    s = f"{x:.6f}".rstrip("0").rstrip(".")
    return s if "." in s else s + ".0"


def _pine_array(name: str, values: List[str], type_hint: str) -> str:
    # Embed as a single comma-joined string literal split at runtime, not
    # array.from(...): hundreds of literals per branch would exceed Pine's
    # per-`if`-branch bytecode limit (CE10205).
    if not values:
        return f"    {name} := array.new<{type_hint}>()"
    fn = "_toInts" if type_hint == "int" else "_toFloats"
    return f'    {name} := {fn}("{",".join(values)}")'


def _symbol_block(ticker: str, by_day: Dict[int, DayBucket]) -> str:
    """One top-level `if barstate.isfirst and <symbol matches>` block loading a
    symbol's day buckets. Kept un-nested (one `if` per symbol) so no single
    branch grows large enough to hit Pine's per-branch limit (CE10205)."""
    symbol = ticker.split(":", 1)[1] if ":" in ticker else ticker
    days = sorted(by_day)
    ymds = [str(d) for d in days]
    buy_q = [_num(by_day[d].buy_qty) for d in days]
    buy_pv = [_num(by_day[d].buy_pv) for d in days]
    sell_q = [_num(by_day[d].sell_qty) for d in days]
    sell_pv = [_num(by_day[d].sell_pv) for d in days]
    guard = (f'syminfo.tickerid == "{ticker}" or '
             f'syminfo.ticker == "{symbol}"')
    lines = [
        f"if barstate.isfirst and ({guard})",
        _pine_array("gYmd", ymds, "int"),
        _pine_array("gBuyQ", buy_q, "float"),
        _pine_array("gBuyPV", buy_pv, "float"),
        _pine_array("gSellQ", sell_q, "float"),
        _pine_array("gSellPV", sell_pv, "float"),
    ]
    return "\n".join(lines)


PINE_TEMPLATE = '''//@version=6
// Generated by pinefy.py — do not edit by hand; regenerate from the Nordnet
// stock export and the crypto ledger (transaktiot.csv). One marker per candle
// per side at the volume-weighted average price: green = buys, red = sells.
indicator("Nordnet + crypto trades", overlay=true, max_lines_count=500, max_labels_count=500)

// Half-width of each marker in whole bars (bar_index is integer, so 1 = one bar
// to each side, spanning the candle and slightly into its neighbours).
markerBars = input.int(1, "Marker half-width (bars)", minval=1, maxval=10)

// --- embedded trade data (per-symbol, per-day buckets) --------------------
// Parallel arrays for the CURRENT chart symbol only, filled on the first bar.
// Data is embedded as comma-joined strings and parsed at runtime (an inline
// array.from() of hundreds of literals would exceed Pine's per-branch limit).
var array<int>   gYmd    = array.new<int>()
var array<float> gBuyQ   = array.new<float>()
var array<float> gBuyPV  = array.new<float>()
var array<float> gSellQ  = array.new<float>()
var array<float> gSellPV = array.new<float>()

_toFloats(s) =>
    out = array.new<float>()
    parts = str.split(s, ",")
    for i = 0 to array.size(parts) - 1
        array.push(out, str.tonumber(array.get(parts, i)))
    out

_toInts(s) =>
    out = array.new<int>()
    parts = str.split(s, ",")
    for i = 0 to array.size(parts) - 1
        array.push(out, int(str.tonumber(array.get(parts, i))))
    out

// One un-nested `if barstate.isfirst and <match>` per symbol (see pinefy.py):
// a single combined branch would exceed Pine's per-branch limit (CE10205).
{symbol_blocks}

hasData = array.size(gYmd) > 0

barYmd() =>
    year(time) * 10000 + month(time) * 100 + dayofmonth(time)

// Record the first and last bar of every "period". A period is one DAY on
// intraday and daily charts (each daily bar is its own day), and the whole bar
// on weekly / monthly charts (one bar per week / month). A trade is drawn on
// the MIDDLE bar of the period whose date range contains the trade date, so
// trades merge per candle: intraday -> middle candle of the day (no intraday
// timestamps exist); daily/weekly/monthly -> the single candle (first == last).
var array<int> periodYmd   = array.new<int>()
var array<int> periodFirst = array.new<int>()
var array<int> periodLast  = array.new<int>()
int curYmd = barYmd()
newPeriod = timeframe.isintraday ? (barstate.isfirst or curYmd != curYmd[1]) : true
if hasData
    if newPeriod
        array.push(periodYmd, curYmd)
        array.push(periodFirst, bar_index)
        array.push(periodLast, bar_index)
    array.set(periodLast, array.size(periodLast) - 1, bar_index)

// One centered marker line at the VWAP + a total-volume label, on bar `ob`.
drawMarker(int ob, float vwap, float qty, bool isBuy) =>
    int xl = math.max(ob - markerBars, 0)
    color col = isBuy ? color.new(color.green, 0) : color.new(color.red, 0)
    line.new(xl, vwap, ob + markerBars, vwap, xloc=xloc.bar_index,
         color=col, width=2)
    label.new(ob, na, str.tostring(qty, "#.####"),
         yloc=isBuy ? yloc.belowbar : yloc.abovebar,
         style=isBuy ? label.style_label_up : label.style_label_down,
         color=col, textcolor=color.white, size=size.small)

acc(m, k, v) =>
    map.put(m, k, (na(map.get(m, k)) ? 0.0 : map.get(m, k)) + v)

// Draw once, after all history is loaded and the period boundaries are known.
// Each period's trades are merged: total quantity, VWAP price (Σpv / Σqty).
var bool drawn = false
if hasData and barstate.islast and not drawn
    drawn := true
    int np = array.size(periodYmd)
    if np > 0
        map<int, float> mBuyQ  = map.new<int, float>()
        map<int, float> mBuyPV = map.new<int, float>()
        map<int, float> mSelQ  = map.new<int, float>()
        map<int, float> mSelPV = map.new<int, float>()
        int pj = 0
        for i = 0 to array.size(gYmd) - 1
            int y = array.get(gYmd, i)
            // advance to the last period whose start is <= this trade date
            // (if/break, since Pine's `and` does not short-circuit the index)
            while pj + 1 < np
                if array.get(periodYmd, pj + 1) <= y
                    pj += 1
                else
                    break
            if array.get(periodYmd, pj) <= y
                int fb = array.get(periodFirst, pj)
                int lb = array.get(periodLast, pj)
                int ob = int(math.round((fb + lb) / 2))
                if array.get(gBuyQ, i) > 0
                    acc(mBuyQ, ob, array.get(gBuyQ, i))
                    acc(mBuyPV, ob, array.get(gBuyPV, i))
                if array.get(gSellQ, i) > 0
                    acc(mSelQ, ob, array.get(gSellQ, i))
                    acc(mSelPV, ob, array.get(gSellPV, i))
        array<int> bk = map.keys(mBuyQ)
        if array.size(bk) > 0
            for j = 0 to array.size(bk) - 1
                int ob = array.get(bk, j)
                float q = map.get(mBuyQ, ob)
                drawMarker(ob, map.get(mBuyPV, ob) / q, q, true)
        array<int> sk = map.keys(mSelQ)
        if array.size(sk) > 0
            for j = 0 to array.size(sk) - 1
                int ob = array.get(sk, j)
                float q = map.get(mSelQ, ob)
                drawMarker(ob, map.get(mSelPV, ob) / q, q, false)
'''


def generate_pine(buckets: Buckets) -> str:
    if buckets:
        blocks = "\n".join(
            _symbol_block(ticker, buckets[ticker])
            for ticker in sorted(buckets)
        )
    else:
        blocks = "// no resolved symbols\nint _ignore = 0"
    return PINE_TEMPLATE.format(symbol_blocks=blocks)


# --- cache -----------------------------------------------------------------

def load_cache(path: str) -> Dict[str, Optional[str]]:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}
    return {str(k): v for k, v in data.items()}


def save_cache(path: str, cache: Dict[str, Optional[str]]) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(cache, f, indent=2, ensure_ascii=False, sort_keys=True)
        f.write("\n")


# --- CLI -------------------------------------------------------------------

def _report_stocks(res: Resolution) -> None:
    if res.cross_currency:
        print("\nCross-currency mappings (trade price may not align with the "
              "chart; edit the cache if wrong):")
        for isin, ticker, cur in res.cross_currency:
            print(f"  {isin} -> {ticker} ({cur})")
    if res.unresolved:
        print(f"\nUnresolved ({len(res.unresolved)}) — omitted, add to cache "
              "manually to include:")
        for isin, name in res.unresolved:
            print(f"  {isin}  {name}")


def _stock_priced(args: argparse.Namespace) -> List[PricedTrade]:
    """Read + resolve Nordnet stock trades from --nordnet."""
    trades = read_trades(args.nordnet)
    print(f"Read {len(trades)} stock trade(s) from {args.nordnet}.")
    cache = load_cache(args.cache)
    res = resolve_all(trades, cache, use_network=not args.no_network,
                      refresh=args.refresh, insecure=args.insecure)
    save_cache(args.cache, cache)
    priced = stock_priced_trades(trades, res.mapping)
    print(f"  resolved {len(res.mapping)} ISIN(s).")
    _report_stocks(res)
    return priced


def _crypto_priced(args: argparse.Namespace) -> List[PricedTrade]:
    """Read crypto conversions from --transaktiot and fan out to EUR/USDT
    tickers using the --rates series."""
    cryptos = parse_crypto_trades(args.transaktiot)
    print(f"Read {len(cryptos)} EUR<->crypto trade(s) from {args.transaktiot}.")
    rates = load_rates(args.rates)
    priced = crypto_priced_trades(cryptos, rates)
    n_usdt = sum(1 for p in priced if p.ticker.startswith("BINANCE:"))
    print(f"  {n_usdt} USDT marker(s) via EUR/USD rate.")
    return priced


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--nordnet", help="Nordnet stock CSV export (stocks omitted "
                    "if not given)")
    ap.add_argument("--transaktiot", help="crypto ledger from verot.py (crypto "
                    "omitted if not given; requires --rates)")
    ap.add_argument("--rates",
                    help="USD-per-EUR daily CSV; required with --transaktiot")
    ap.add_argument("--output", default=DEFAULT_OUTPUT, help="Pine script path")
    ap.add_argument("--cache", default=DEFAULT_CACHE, help="ISIN->ticker cache")
    ap.add_argument("--no-network", action="store_true",
                    help="use only the existing cache; do not query TradingView")
    ap.add_argument("--refresh", action="store_true",
                    help="re-resolve every ISIN, overwriting cached lookups")
    ap.add_argument("--insecure", action="store_true",
                    help="disable TLS verification (for intercepting proxies)")
    args = ap.parse_args(argv)

    if not args.nordnet and not args.transaktiot:
        ap.error("nothing to do: give --nordnet and/or --transaktiot")
    if args.transaktiot and not args.rates:
        ap.error("--rates is required when --transaktiot is given")
    for flag, path in (("--nordnet", args.nordnet),
                       ("--transaktiot", args.transaktiot),
                       ("--rates", args.rates)):
        if path and not os.path.exists(path):
            ap.error(f"{flag}: file not found: {path}")

    priced: List[PricedTrade] = []
    if args.nordnet:
        priced += _stock_priced(args)
    if args.transaktiot:
        priced += _crypto_priced(args)
    buckets = aggregate(priced)
    pine = generate_pine(buckets)
    with open(args.output, "w", encoding="utf-8") as f:
        f.write(pine)

    n_days = sum(len(d) for d in buckets.values())
    print(f"\nWrote {args.output}: {len(buckets)} chart symbol(s), "
          f"{n_days} candle-day bucket(s).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
