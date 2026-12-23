#!/usr/bin/env python3
"""Turn Nordnet stock trades, crypto conversions and manually listed trades
into a TradingView Pine v6 indicator.

Any combination of sources feeds one output (``trades.pine``); a source is
included only when its argument is given:

* Nordnet stock/ETF trades (``--nordnet``) — each instrument's ISIN is resolved
  to a TradingView ticker (cached, editable).
* Crypto EUR<->{BTC,ETH,SOL} conversions (``--crypto``) — each shown on the
  Kraken EUR chart at its EUR price and on the Binance USDT chart at
  ``EUR price * (USD per EUR)`` using the ``--rates`` series (required with
  ``--crypto``). Conversions filled in the same minute on the same coin and
  side are bundled into one order, and orders worth less than
  ``--min-crypto-eur`` (default 100) are dropped as dust.
* Manually listed trades (``--manual``) — each row names its TradingView
  symbol, exact timestamp, side, price and a freeform amount used as the label.

The script draws one marker per candle per side at the volume-weighted average
price: green for buys, red for sells, with the summed volume labelled below
(buys) / above (sells) the candle. On stock charts, yellow lines connect each
sell to the buys it consumes in FIFO order; crypto charts have too many trades
for the lines to be readable. Manual trades are drawn individually, on the
candle containing their timestamp, and are not connected: their amounts are
freeform.

Usage:
    python3 pinefy.py --nordnet events.csv
    python3 pinefy.py --crypto ledger.csv --rates eurusd.csv
    python3 pinefy.py --nordnet events.csv --crypto ledger.csv --rates eurusd.csv
    python3 pinefy.py --manual manual.csv
    # flags: --no-network (cache only), --refresh, --insecure, --output,
    #        --cache, --adjustments, --min-crypto-eur

The ISIN -> ticker cache lives in ``.pinefy_ticker_cache.json``. Hand-edited
mappings always win and are never overwritten; a ``null`` value marks an ISIN
known to have no TradingView listing so it is not queried again.

Corporate actions (splits, spin-offs) live in ``.pinefy_adjustments.json``
(hand-edited): per TradingView ticker, a list of dated events with ``price`` and
``qty`` multipliers applied to trades before the ex-date, plus an optional
``gives`` leg that draws the shares received on the receiving chart.
"""
from __future__ import annotations

import argparse
import bisect
import csv
import datetime
import json
import math
import os
import re
import shutil
import subprocess
import sys
import urllib.request
from collections import deque
from dataclasses import dataclass, field, replace
from typing import Deque, Dict, List, Optional, Sequence, Tuple

# --- constants -------------------------------------------------------------

DEFAULT_OUTPUT = "trades.pine"
DEFAULT_CACHE = ".pinefy_ticker_cache.json"
DEFAULT_ADJUSTMENTS = ".pinefy_adjustments.json"

# Crypto orders worth less than this in EUR are dropped: network fees,
# exchange inactivity fees and other dust that would otherwise draw a marker
# indistinguishable from a real trade. Applied after partial fills are bundled
# back into orders, so it judges orders rather than individual fills.
DEFAULT_MIN_CRYPTO_EUR = 100.0

# Quantities at or below this are float rounding residue, not shares or coins.
QTY_EPSILON = 1e-8

BUY = "OSTO"
SELL = "MYYNTI"
TRADE_TYPES = (BUY, SELL)

# Nordnet event types that change a chart's historical prices. A split is
# booked as a pair (shares out, shares in); a spin-off and a bonus issue are
# booked as share dividends.
CORPORATE_ACTIONS = ("SPLIT AP JÄTTÖ", "SPLIT AP OTTO", "OSINKO AP JÄTTÖ",
                     "RAHASTOANTI AP JÄTTÖ")

# Crypto: coin -> (Kraken EUR ticker, Binance USDT ticker). The EUR ticker gets
# the native EUR price; the USDT ticker gets EUR price * (USD per EUR) rate.
CRYPTO_TICKERS = {
    "BTC": ("KRAKEN:BTCEUR", "BINANCE:BTCUSDT"),
    "ETH": ("KRAKEN:ETHEUR", "BINANCE:ETHUSDT"),
    "SOL": ("KRAKEN:SOLEUR", "BINANCE:SOLUSDT"),
}

# Charts whose sells are not connected to their buys: with this many trades the
# lines would bury the candles.
UNCONNECTED_TICKERS = frozenset(
    ticker for pair in CRYPTO_TICKERS.values() for ticker in pair)

# Extra tickerids that reuse another ticker's markers, folded into the same
# guard (cheaper than emitting the day buckets twice). The Binance USDT charts
# have the deepest volume but only a short history, so their markers are shown
# on the matching Coinbase USD chart as well.
TICKER_ALIASES = {usdt: (f"COINBASE:{coin}USD",)
                  for coin, (_eur, usdt) in CRYPTO_TICKERS.items()}

# TradingView exchange codes in the user's chosen priority order.
EXCHANGE_PRIORITY = ("XETR", "OMXHEX", "NASDAQ", "NYSE", "CBOE")

# Order for US securities (see is_us_isin): US exchanges first. Nordnet quotes
# their trade prices in USD even when the trade settles in EUR, so only a USD
# chart lines up with the markers. US-listed ETFs come back from the search as
# "AMEX" or "NYSE Arca".
US_EXCHANGE_PRIORITY = ("NASDAQ", "NYSE", "AMEX", "NYSE Arca", "CBOE",
                        "XETR", "OMXHEX")

# The symbol-search endpoint's `exchange` field is sometimes a display name
# rather than the exchange code TradingView charts actually use in tickerids
# (what `ticker.standard()` returns), e.g. NYSE Arca-routed ETFs come back
# tagged "NYSE Arca" but trade under "BATS" on the chart.
EXCHANGE_ALIASES = {
    "NYSE Arca": "BATS",
}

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
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_EVENT_KEYS = {"date", "price", "qty", "gives", "note"}
_GIVES_KEYS = {"ticker", "qty", "cost"}
_MANUAL_COLUMNS = ("symbol", "timestamp", "type", "price", "amount",
                   "note")
_MANUAL_TYPES = ("BUY", "SELL")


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
class CorporateAction:
    """A split / spin-off / bonus-issue row from the Nordnet export."""
    isin: str
    ymd: int
    name: str
    text: str  # the export's Tapahtumateksti, e.g. "SPIN OFF TKA -> TKMS 20 : 1"


@dataclass
class CryptoTrade:
    """A EUR<->crypto conversion; price is EUR per coin.

    ``eur_value`` is the EUR leg exactly as the ledger books it — not
    ``qty * eur_price``, whose rounding could flip a conversion sitting on the
    dust threshold. ``minute`` is the execution timestamp truncated to the
    minute, the key that groups partial fills back into one order."""
    coin: str
    ymd: int
    is_buy: bool
    qty: float        # coin amount
    eur_price: float  # EUR per coin
    eur_value: float  # EUR leg of the conversion
    minute: str       # 'YYYY-MM-DD HH:MM' (UTC)


@dataclass
class PricedTrade:
    """Source-agnostic trade already resolved to one TradingView ticker."""
    ticker: str
    ymd: int
    is_buy: bool
    qty: float
    price: float


@dataclass
class ManualTrade:
    """A manually listed trade, drawn at its exact timestamp.

    ``amount`` is freeform label text, so these trades cannot be summed into
    day buckets. ``ymd`` is the date in the timestamp's own UTC offset."""
    ticker: str
    time_ms: int  # Unix time in milliseconds
    ymd: int
    is_buy: bool
    price: float
    amount: str
    note: str = ""  # free text; not used in the output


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


def read_corporate_actions(path: str) -> List[CorporateAction]:
    """Collect corporate-action rows, one per (ISIN, trade date).

    Splits appear as two rows (shares out, shares in), so rows are
    de-duplicated on (ISIN, date) and the first row's text wins."""
    seen: Dict[Tuple[str, int], CorporateAction] = {}
    with open(path, encoding="utf-16", newline="") as f:
        reader = csv.DictReader(f, delimiter="\t")
        for row in reader:
            kind = (row.get("Tapahtumatyyppi") or "").strip()
            if kind not in CORPORATE_ACTIONS:
                continue
            isin = (row.get("ISIN") or "").strip()
            if not isin:
                continue
            try:
                ymd = _to_ymd(row["Kauppapäivä"])
            except (KeyError, ValueError):
                continue
            seen.setdefault((isin, ymd), CorporateAction(
                isin=isin,
                ymd=ymd,
                name=(row.get("Arvopaperi") or "").strip(),
                text=(row.get("Tapahtumateksti") or "").strip(),
            ))
    return list(seen.values())


def read_manual_trades(path: str) -> List[ManualTrade]:
    """Read the hand-written trade CSV.

    Anything malformed raises ``ValueError``: a typo must stop the run rather
    than quietly drop a marker."""
    trades: List[ManualTrade] = []
    with open(path, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if tuple(reader.fieldnames or ()) != _MANUAL_COLUMNS:
            raise ValueError(f"{path}: header must be "
                             f"{','.join(_MANUAL_COLUMNS)}")
        for row in reader:
            where = f"{path}: line {reader.line_num}"
            if None in row or None in row.values():
                raise ValueError(f"{where}: expected {len(_MANUAL_COLUMNS)} "
                                 "columns (quote values containing commas)")
            trades.append(_parse_manual_row(where, row))
    return trades


def _parse_manual_row(where: str, row: Dict[str, str]) -> ManualTrade:
    ticker = row["symbol"].strip()
    amount = row["amount"].strip()
    if not ticker or not amount:
        raise ValueError(f"{where}: symbol and amount must not be empty")
    try:
        when = datetime.datetime.fromisoformat(row["timestamp"].strip())
    except ValueError as exc:
        raise ValueError(f"{where}: bad timestamp: {exc}") from exc
    if when.tzinfo is None:
        raise ValueError(f"{where}: timestamp must have a UTC offset, "
                         "e.g. 2025-04-11T09:14:00+03:00")
    kind = row["type"].strip()
    if kind not in _MANUAL_TYPES:
        raise ValueError(f"{where}: type must be {' or '.join(_MANUAL_TYPES)}")
    try:
        price = float(row["price"])
    except ValueError as exc:
        raise ValueError(f"{where}: bad price: {exc}") from exc
    if not math.isfinite(price) or price <= 0:
        raise ValueError(f"{where}: price must be > 0")
    return ManualTrade(ticker=ticker, time_ms=int(when.timestamp() * 1000),
                       ymd=_to_ymd(when.date().isoformat()),
                       is_buy=(kind == "BUY"), price=price, amount=amount,
                       note=row["note"].strip())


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


def is_us_isin(isin: str) -> bool:
    """True for securities issued in the US, by the ISIN's country prefix."""
    return isin.startswith("US")


def pick_ticker(candidates: List[dict], isin: str = "") -> Optional[str]:
    """Choose a 'EXCHANGE:SYMBOL' by exchange priority, else the first result.

    A US ``isin`` uses the US-first order, anything else the default order.
    Candidates flagged ``found_by_isin == False`` are dropped when any row
    carries the flag (the endpoint occasionally returns loose text matches).
    """
    usable = [c for c in candidates if c.get("found_by_isin") is not False]
    if not usable:
        usable = candidates
    if not usable:
        return None

    priority = US_EXCHANGE_PRIORITY if is_us_isin(isin) else EXCHANGE_PRIORITY

    def rank(index_cand: tuple) -> tuple:
        index, cand = index_cand
        try:
            prio = priority.index(cand.get("exchange", ""))
        except ValueError:
            prio = len(priority)
        return (prio, index)

    _, chosen = min(enumerate(usable), key=rank)
    exchange = chosen.get("exchange", "")
    exchange = EXCHANGE_ALIASES.get(exchange, exchange)
    symbol = chosen.get("symbol", "")
    if not symbol:
        return None
    return f"{exchange}:{symbol}" if exchange else symbol


@dataclass
class Resolution:
    mapping: Dict[str, str] = field(default_factory=dict)   # isin -> ticker
    unresolved: List[tuple] = field(default_factory=list)   # (isin, name)
    cross_currency: List[tuple] = field(default_factory=list)  # (isin, ticker, cur)


def resolve_all(isins: List[Tuple[str, str]], cache: Dict[str, Optional[str]],
                *, use_network: bool, refresh: bool,
                insecure: bool) -> Resolution:
    """Resolve every distinct ISIN to a ticker, updating ``cache`` in place.

    Takes ``(isin, name)`` pairs so corporate-action instruments — which may
    never appear in a trade row — are resolved alongside traded ones."""
    res = Resolution()
    # ISIN -> name for reporting; first seen wins.
    meta: Dict[str, str] = {}
    for isin, name in isins:
        meta.setdefault(isin, name)

    for isin in dict.fromkeys(i for i, _ in isins):
        name = meta.get(isin, "")
        cached = cache.get(isin, "__missing__")
        need_lookup = refresh or cached == "__missing__"

        if need_lookup and use_network:
            try:
                candidates = search_tradingview(isin, insecure=insecure)
                ticker = pick_ticker(candidates, isin)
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
    """Note a chart whose currency differs from the trade prices' currency."""
    expected = "USD" if is_us_isin(isin) else "EUR"
    if ticker and currency and currency != expected:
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


def fifo_pairs(by_day: Dict[int, DayBucket]) -> List[Tuple[int, int]]:
    """Match one ticker's sells to its buys in FIFO order.

    Returns the distinct (buy day, sell day) pairs, ordered by sell day and
    then buy day. A day's buys count as made before its sells; as FIFO always
    consumes the oldest shares, the order within a day only matters when more
    is sold than was held. Any quantity sold beyond the known holdings has no
    corresponding buy and is left unmatched."""
    pairs: List[Tuple[int, int]] = []
    lots: Deque[Tuple[int, float]] = deque()  # (buy day, quantity left)
    for ymd in sorted(by_day):
        bucket = by_day[ymd]
        if bucket.buy_qty > 0:
            lots.append((ymd, bucket.buy_qty))
        left = bucket.sell_qty
        while lots and left > QTY_EPSILON:
            buy_ymd, available = lots.popleft()
            pairs.append((buy_ymd, ymd))
            if available - left > QTY_EPSILON:
                lots.appendleft((buy_ymd, available - left))
            left -= available
    return pairs


# --- adjustments (corporate actions) ----------------------------------------

@dataclass
class Gives:
    """Shares received from a corporate action, drawn on the receiving chart.

    ``cost`` is the per-share cost basis carved out of the parent position,
    in the receiving chart's currency."""
    ticker: str
    qty: float
    cost: float


@dataclass
class Adjustment:
    """One corporate action on one ticker's price series.

    ``price`` and ``qty`` are multipliers for trades dated strictly before the
    ex-date: a split sets both, a spin-off only ``price`` (the number of parent
    shares held does not change)."""
    ymd: int  # ex-date as YYYYMMDD
    price: float = 1.0
    qty: float = 1.0
    gives: Optional[Gives] = None
    note: str = ""  # free text; provenance for how the factor was derived


# Hand-edited shape: {ticker: [Adjustment, ...]}
Adjustments = Dict[str, List[Adjustment]]


def load_adjustments(path: str) -> Adjustments:
    """Read the hand-edited corporate-action file; missing file means none.

    Anything malformed raises ``ValueError``: a subtly wrong hand-edit must
    stop the run rather than quietly draw wrong markers."""
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except FileNotFoundError:
        return {}
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path}: invalid JSON: {exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError(f"{path}: top level must be an object of "
                         "ticker -> [events]")
    out: Adjustments = {}
    for ticker, events in raw.items():
        if not isinstance(events, list):
            raise ValueError(f"{path}: {ticker}: value must be a list of events")
        out[str(ticker)] = [_parse_event(path, str(ticker), e) for e in events]
    return out


def _parse_event(path: str, ticker: str, raw: object) -> Adjustment:
    if not isinstance(raw, dict):
        raise ValueError(f"{path}: {ticker}: each event must be an object")
    date = str(raw.get("date", ""))
    where = f"{path}: {ticker} {date or '<no date>'}"
    unknown = set(raw) - _EVENT_KEYS
    if unknown:
        raise ValueError(f"{where}: unknown field(s): "
                         f"{', '.join(sorted(unknown))}")
    note = raw.get("note", "")
    if not isinstance(note, str):
        raise ValueError(f"{where}: note must be a string")
    return Adjustment(
        ymd=_parse_ex_date(where, date),
        price=_factor(where, "price", raw.get("price", 1.0)),
        qty=_factor(where, "qty", raw.get("qty", 1.0)),
        gives=_parse_gives(where, raw.get("gives")),
        note=note,
    )


def _parse_ex_date(where: str, date: str) -> int:
    """Validate a zero-padded YYYY-MM-DD ex-date and return it as YYYYMMDD."""
    if not _DATE_RE.fullmatch(date):
        raise ValueError(f"{where}: date must be YYYY-MM-DD")
    try:
        datetime.date(int(date[:4]), int(date[5:7]), int(date[8:]))
    except ValueError as exc:
        raise ValueError(f"{where}: date is not a real date: {exc}") from exc
    return _to_ymd(date)


def _number(where: str, field: str, value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{where}: {field} must be a number")
    return float(value)


def _factor(where: str, field: str, value: object) -> float:
    number = _number(where, field, value)
    if number <= 0:
        raise ValueError(f"{where}: {field} must be > 0")
    return number


def _parse_gives(where: str, raw: object) -> Optional[Gives]:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError(f"{where}: gives must be an object")
    unknown = set(raw) - _GIVES_KEYS
    if unknown:
        raise ValueError(f"{where}: gives has unknown field(s): "
                         f"{', '.join(sorted(unknown))}")
    ticker = raw.get("ticker", "")
    if not isinstance(ticker, str) or not ticker:
        raise ValueError(f"{where}: gives.ticker must be a non-empty string")
    cost = _number(where, "gives.cost", raw.get("cost"))
    if cost < 0:
        raise ValueError(f"{where}: gives.cost must be >= 0")
    return Gives(ticker=ticker, qty=_factor(where, "gives.qty",
                                            raw.get("qty")), cost=cost)


def received_trades(adj: Adjustments) -> List[PricedTrade]:
    """Synthetic buy markers for shares received from corporate actions.

    Emitted before ``apply_adjustments`` so a later event on the receiving
    chart scales them like any real trade."""
    out: List[PricedTrade] = []
    for events in adj.values():
        for event in events:
            if event.gives:
                out.append(PricedTrade(ticker=event.gives.ticker,
                                       ymd=event.ymd, is_buy=True,
                                       qty=event.gives.qty,
                                       price=event.gives.cost))
    return out


def _factors_after(adj: Adjustments, ticker: str,
                   ymd: int) -> Tuple[float, float]:
    """Combined (price, qty) multipliers of the events after ``ymd``."""
    price_factor = 1.0
    qty_factor = 1.0
    for event in adj.get(ticker, []):
        if event.ymd > ymd:
            price_factor *= event.price
            qty_factor *= event.qty
    return price_factor, qty_factor


def adjust_manual_trades(trades: List[ManualTrade],
                         adj: Adjustments) -> List[ManualTrade]:
    """Scale manual trade prices like ``apply_adjustments``. The freeform
    amount is left as written."""
    return [replace(t, price=t.price * _factors_after(adj, t.ticker, t.ymd)[0])
            for t in trades]


def apply_adjustments(priced: List[PricedTrade],
                      adj: Adjustments) -> List[PricedTrade]:
    """Scale each trade by the corporate actions that happened after it.

    An event dated D applies to trades strictly before D — a trade on the
    ex-date already prints at the new price. Factors multiply, so the order of
    events within a ticker does not matter."""
    out: List[PricedTrade] = []
    for p in priced:
        price_factor, qty_factor = _factors_after(adj, p.ticker, p.ymd)
        if price_factor == 1.0 and qty_factor == 1.0:
            out.append(p)
        else:
            out.append(PricedTrade(ticker=p.ticker, ymd=p.ymd,
                                   is_buy=p.is_buy, qty=p.qty * qty_factor,
                                   price=p.price * price_factor))
    return out


def _ymd_to_iso(ymd: int) -> str:
    """20251020 -> '2025-10-20'."""
    return f"{ymd // 10000:04d}-{ymd // 100 % 100:02d}-{ymd % 100:02d}"


def _acknowledged(adj: Adjustments, ticker: str, ymd: int) -> bool:
    """True when the file already accounts for this chart's event on this date.

    A spin-off is booked against the CHILD instrument, so an entry on the
    parent acknowledges it through its ``gives.ticker``. The broker's free
    text is deliberately not parsed — the formats disagree between events."""
    for key, events in adj.items():
        for event in events:
            if event.ymd != ymd:
                continue
            if key == ticker:
                return True
            if event.gives and event.gives.ticker == ticker:
                return True
    return False


def report_unadjusted(actions: List[CorporateAction],
                      cache: Dict[str, Optional[str]],
                      adj: Adjustments) -> None:
    """Warn about corporate actions that have no adjustment configured.

    An ISIN cached as ``None`` is skipped: it has no chart, so no marker can
    be wrong. An ISIN absent from the cache was never looked up (for instance
    under ``--no-network``) and is reported by ISIN and name."""
    rows: List[Tuple[str, CorporateAction]] = []
    for action in sorted(actions, key=lambda a: (a.ymd, a.isin)):
        if action.isin in cache and cache[action.isin] is None:
            continue
        ticker = cache.get(action.isin)
        if ticker and _acknowledged(adj, ticker, action.ymd):
            continue
        rows.append((ticker or f"{action.isin} ({action.name})", action))
    if not rows:
        return
    width = max(len(label) for label, _ in rows)
    print("\nCorporate actions with no adjustment configured — add an entry "
          "to the adjustments file:", file=sys.stderr)
    for label, action in rows:
        print(f"  ! {label:<{width}}  {_ymd_to_iso(action.ymd)}  {action.text}",
              file=sys.stderr)


def adjustment_summary(priced: List[PricedTrade], adj: Adjustments,
                       received: List[PricedTrade]) -> List[str]:
    """Human-readable lines describing what the adjustments did.

    Counts are of trades, before aggregation into per-day markers. The factors
    are only spelled out when a ticker has a single event; with several, the
    per-trade product differs by date and a single figure would mislead."""
    lines: List[str] = []
    for ticker in sorted(adj):
        events = adj[ticker]
        n = sum(1 for p in priced
                if p.ticker == ticker and any(
                    e.ymd > p.ymd and (e.price != 1.0 or e.qty != 1.0)
                    for e in events))
        if not n:
            continue
        detail = ""
        if len(events) == 1:
            parts = []
            if events[0].price != 1.0:
                parts.append(f"x{events[0].price:g} price")
            if events[0].qty != 1.0:
                parts.append(f"x{events[0].qty:g} qty")
            if parts:
                detail = f" ({', '.join(parts)})"
        lines.append(f"Adjusted {n} trade(s) on {ticker}{detail}.")
    if received:
        tickers = ", ".join(sorted({p.ticker for p in received}))
        lines.append(f"Added {len(received)} trade(s) from corporate "
                     f"actions: {tickers}.")
    return lines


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
                when = row["aika (UTC)"]
                ymd = _to_ymd(when[:10])
            except (KeyError, ValueError):
                continue
            if coin_amt <= 0:
                continue
            trades.append(CryptoTrade(coin=coin, ymd=ymd, is_buy=is_buy,
                                      qty=coin_amt, eur_price=eur / coin_amt,
                                      eur_value=eur, minute=when[:16]))
    return trades


def bundle_crypto_trades(trades: List[CryptoTrade]) -> List[CryptoTrade]:
    """Merge conversions filled in the same minute on the same coin and side.

    Exchanges book one order as several partial fills seconds apart, so a
    single order can arrive as a dozen tiny rows. Grouping them back together
    is what makes the EUR threshold judge orders rather than fills.

    Buys and sells stay apart: they are opposite orders, and netting them would
    distort both the merged price and the drop decision. The merged price is
    the order's volume-weighted average. Markers are unaffected — a day bucket
    already sums ``qty`` and ``price * qty``, and a bundle sums to the same.
    """
    merged: Dict[Tuple[str, str, bool], CryptoTrade] = {}
    for t in trades:
        key = (t.minute, t.coin, t.is_buy)
        first = merged.get(key)
        if first is None:
            merged[key] = CryptoTrade(**vars(t))
            continue
        first.qty += t.qty
        first.eur_value += t.eur_value
        first.eur_price = first.eur_value / first.qty
    return list(merged.values())


def drop_crypto_dust(trades: List[CryptoTrade],
                     min_eur: float) -> Tuple[List[CryptoTrade], int]:
    """Split off conversions worth less than ``min_eur``, returning the ones
    kept and how many were dropped.

    The comparison is on the EUR leg as booked, so a trade worth exactly the
    threshold is kept. A non-positive ``min_eur`` disables the filter.
    """
    if min_eur <= 0:
        return trades, 0
    kept = [t for t in trades if t.eur_value >= min_eur]
    return kept, len(trades) - len(kept)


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


def _pine_string(text: str) -> str:
    """Quote text as a Pine string literal (which must fit on one line)."""
    text = " ".join(text.split())
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _symbol_guard(ticker: str) -> str:
    """Pine condition: this is the first bar of a chart showing ``ticker``."""
    tickerids = (ticker,) + TICKER_ALIASES.get(ticker, ())
    symbols = [t.split(":", 1)[1] if ":" in t else t for t in tickerids]
    matches = [f"syminfo.ticker == {_pine_string(s)}" for s in symbols]
    return f"if barstate.isfirst and ({' or '.join(matches)})"


def _manual_block(ticker: str, trades: List[ManualTrade]) -> str:
    """One top-level `if` block loading a symbol's manual trades."""
    lines = [_symbol_guard(ticker)]
    for t in sorted(trades, key=lambda t: t.time_ms):
        lines.append(f"    addManual({t.time_ms}, {str(t.is_buy).lower()}, "
                     f"{_num(t.price)}, {_pine_string(t.amount)})")
    return "\n".join(lines)


def _symbol_block(ticker: str, by_day: Dict[int, DayBucket]) -> str:
    """One top-level `if barstate.isfirst and <symbol matches>` block loading a
    symbol's day buckets. Kept un-nested (one `if` per symbol) so no single
    branch grows large enough to hit Pine's per-branch limit (CE10205)."""
    days = sorted(by_day)
    ymds = [str(d) for d in days]
    buy_q = [_num(by_day[d].buy_qty) for d in days]
    buy_pv = [_num(by_day[d].buy_pv) for d in days]
    sell_q = [_num(by_day[d].sell_qty) for d in days]
    sell_pv = [_num(by_day[d].sell_pv) for d in days]
    index = {d: i for i, d in enumerate(days)}
    pairs = [] if ticker in UNCONNECTED_TICKERS else fifo_pairs(by_day)
    lines = [
        _symbol_guard(ticker),
        _pine_array("gYmd", ymds, "int"),
        _pine_array("gBuyQ", buy_q, "float"),
        _pine_array("gBuyPV", buy_pv, "float"),
        _pine_array("gSellQ", sell_q, "float"),
        _pine_array("gSellPV", sell_pv, "float"),
        _pine_array("gPairBuy", [str(index[b]) for b, _ in pairs], "int"),
        _pine_array("gPairSell", [str(index[s]) for _, s in pairs], "int"),
    ]
    return "\n".join(lines)


PINE_TEMPLATE = '''//@version=6
// Generated by pinefy.py — do not edit by hand; regenerate from the Nordnet
// stock export, the crypto ledger (transaktiot.csv) and the manual trade
// list. One marker per candle per side at the volume-weighted average price:
// green = buys, red = sells. On stock charts, yellow lines connect each sell to
// the buys it consumes in FIFO order. Manual trades each get their own
// unconnected line.
indicator("Trades {gen_date}", overlay=true, max_lines_count=500, max_labels_count=500)

// Half-width of each marker in whole bars (1 = one bar to each side, spanning
// the candle and slightly into its neighbours).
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

// FIFO matches between the days above, as indices into gYmd: the shares sold
// on day gPairSell[k] include shares bought on day gPairBuy[k]. Empty on
// crypto charts.
var array<int> gPairBuy  = array.new<int>()
var array<int> gPairSell = array.new<int>()

// Manual trades for the current chart symbol: exact time, side, price, label.
var array<int>    gManTime  = array.new<int>()
var array<bool>   gManBuy   = array.new<bool>()
var array<float>  gManPrice = array.new<float>()
var array<string> gManText  = array.new<string>()

addManual(int t, bool isBuy, float price, string txt) =>
    array.push(gManTime, t)
    array.push(gManBuy, isBuy)
    array.push(gManPrice, price)
    array.push(gManText, txt)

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
hasManual = array.size(gManTime) > 0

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

// Open time of every bar, indexed by bar_index. Markers are drawn with
// xloc.bar_time: drawings placed with xloc.bar_index may only be a limited
// number of bars back from the bar that creates them (RE10026), which old
// trades on intraday charts exceed.
var array<int> barTimes = array.new<int>()
if (hasData or hasManual) and array.size(barTimes) < 100000
    array.push(barTimes, time)

// Open time of bar `i`; past the recorded bars it is extrapolated by the
// chart timeframe (the marker's right edge may extend beyond the last bar).
barTimeAt(int i) =>
    int n = array.size(barTimes)
    int t = 0
    if i < n
        t := array.get(barTimes, math.max(i, 0))
    else
        t := array.get(barTimes, n - 1) + (i - n + 1) * timeframe.in_seconds() * 1000
    t

markerColor(bool isBuy) =>
    isBuy ? color.new(color.green, 0) : color.new(color.red, 0)

// One centered marker line at `price`, on bar `ob`.
drawLine(int ob, float price, bool isBuy) =>
    int xl = math.max(ob - markerBars, 0)
    line.new(barTimeAt(xl), price, barTimeAt(ob + markerBars), price,
         xloc=xloc.bar_time, color=markerColor(isBuy), width=2)

// A label below (buys) / above (sells) bar `ob`.
drawLabel(int ob, string txt, bool isBuy) =>
    label.new(barTimeAt(ob), na, txt, xloc=xloc.bar_time,
         yloc=isBuy ? yloc.belowbar : yloc.abovebar,
         style=isBuy ? label.style_label_up : label.style_label_down,
         color=markerColor(isBuy), textcolor=color.white, size=size.small)

// A line at the VWAP + a total-volume label, on bar `ob`.
drawMarker(int ob, float vwap, float qty, bool isBuy) =>
    drawLine(ob, vwap, isBuy)
    drawLabel(ob, str.tostring(qty, "#.####"), isBuy)

// A line from the buy marker on bar `bb` to the sell marker on bar `sb`.
drawConnector(int bb, float buyPrice, int sb, float sellPrice) =>
    line.new(barTimeAt(bb), buyPrice, barTimeAt(sb), sellPrice,
         xloc=xloc.bar_time, color=color.yellow, width=1)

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
        // bar of each gYmd day; na when the day precedes the chart's history
        array<int> dayBar = array.new<int>(array.size(gYmd), na)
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
                array.set(dayBar, i, ob)
                if array.get(gBuyQ, i) > 0
                    acc(mBuyQ, ob, array.get(gBuyQ, i))
                    acc(mBuyPV, ob, array.get(gBuyPV, i))
                if array.get(gSellQ, i) > 0
                    acc(mSelQ, ob, array.get(gSellQ, i))
                    acc(mSelPV, ob, array.get(gSellPV, i))
        // Connectors go first: past max_lines_count the oldest drawings are
        // removed, so markers outlive connectors. Days sharing a candle share
        // a marker, so each pair of candles is connected only once.
        if array.size(gPairBuy) > 0
            map<string, bool> connected = map.new<string, bool>()
            for k = 0 to array.size(gPairBuy) - 1
                int bb = array.get(dayBar, array.get(gPairBuy, k))
                int sb = array.get(dayBar, array.get(gPairSell, k))
                if not na(bb) and not na(sb)
                    string pairKey = str.tostring(bb) + "-" + str.tostring(sb)
                    if not map.contains(connected, pairKey)
                        map.put(connected, pairKey, true)
                        drawConnector(bb, map.get(mBuyPV, bb) / map.get(mBuyQ, bb),
                             sb, map.get(mSelPV, sb) / map.get(mSelQ, sb))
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

// Manual trades: placed on the last bar opening at or before the exact
// trade time, which is right on every timeframe and for sessions that open on
// the previous calendar day. Each gets its own price line; the labels of
// same-side trades sharing a candle are stacked into one.
drawManual(bool isBuy) =>
    map<int, string> mText = map.new<int, string>()
    for i = 0 to array.size(gManTime) - 1
        int t = array.get(gManTime, i)
        if array.get(gManBuy, i) == isBuy and array.get(barTimes, 0) <= t
            int ob = array.binary_search_leftmost(barTimes, t)
            string txt = array.get(gManText, i)
            drawLine(ob, array.get(gManPrice, i), isBuy)
            map.put(mText, ob, map.contains(mText, ob) ? map.get(mText, ob) + "\\n" + txt : txt)
    array<int> mk = map.keys(mText)
    if array.size(mk) > 0
        for j = 0 to array.size(mk) - 1
            int ob = array.get(mk, j)
            drawLabel(ob, map.get(mText, ob), isBuy)

var bool manualDrawn = false
if hasManual and barstate.islast and not manualDrawn
    manualDrawn := true
    drawManual(true)
    drawManual(false)
'''


def generate_pine(buckets: Buckets,
                  manual: Sequence[ManualTrade] = ()) -> str:
    by_ticker: Dict[str, List[ManualTrade]] = {}
    for t in manual:
        by_ticker.setdefault(t.ticker, []).append(t)
    parts = [_symbol_block(ticker, buckets[ticker])
             for ticker in sorted(buckets)]
    parts += [_manual_block(ticker, by_ticker[ticker])
              for ticker in sorted(by_ticker)]
    blocks = "\n".join(parts) or "// no resolved symbols\nint _ignore = 0"
    gen_date = datetime.date.today().isoformat()
    return PINE_TEMPLATE.format(symbol_blocks=blocks, gen_date=gen_date)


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


def _stock_priced(args: argparse.Namespace,
                  adj: Adjustments) -> List[PricedTrade]:
    """Read + resolve Nordnet stock trades from --nordnet, and report any
    corporate action that has no adjustment configured."""
    trades = read_trades(args.nordnet)
    actions = read_corporate_actions(args.nordnet)
    print(f"Read {len(trades)} stock trade(s) from {args.nordnet}.")
    cache = load_cache(args.cache)
    isins = [(t.isin, t.name) for t in trades]
    isins += [(a.isin, a.name) for a in actions]
    res = resolve_all(isins, cache, use_network=not args.no_network,
                      refresh=args.refresh, insecure=args.insecure)
    save_cache(args.cache, cache)
    priced = stock_priced_trades(trades, res.mapping)
    print(f"  resolved {len(res.mapping)} ISIN(s).")
    # An ISIN with no trades (corporate-action-only, e.g. an untraded
    # instrument on the other side of a spin-off) has nothing "omitted" —
    # it is reported separately by report_unadjusted below.
    traded_isins = {t.isin for t in trades}
    res.unresolved = [pair for pair in res.unresolved
                      if pair[0] in traded_isins]
    _report_stocks(res)
    report_unadjusted(actions, cache, adj)
    return priced


def _crypto_priced(args: argparse.Namespace) -> List[PricedTrade]:
    """Read crypto conversions from --crypto, bundle partial fills into
    orders, drop dust, and fan out to EUR/USDT tickers using --rates."""
    cryptos = parse_crypto_trades(args.crypto)
    print(f"Read {len(cryptos)} EUR<->crypto trade(s) from {args.crypto}.")
    cryptos = bundle_crypto_trades(cryptos)
    print(f"  bundled into {len(cryptos)} order(s) by minute.")
    cryptos, dropped = drop_crypto_dust(cryptos, args.min_crypto_eur)
    if dropped:
        print(f"  dropped {dropped} order(s) under "
              f"{args.min_crypto_eur:.2f} EUR.")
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
    ap.add_argument("--crypto", help="custom crypto ledger (crypto "
                    "omitted if not given; requires --rates)")
    ap.add_argument("--rates",
                    help="USD-per-EUR daily CSV; required with --crypto")
    ap.add_argument("--manual",
                    help="CSV of manually listed trades, with columns "
                         f"{','.join(_MANUAL_COLUMNS)}")
    ap.add_argument("--min-crypto-eur", type=float,
                    default=DEFAULT_MIN_CRYPTO_EUR,
                    help=f"drop crypto orders worth less than this many EUR "
                         f"at the time of the trade (default: "
                         f"{DEFAULT_MIN_CRYPTO_EUR:g}; 0 keeps everything)")
    ap.add_argument("--output", default=DEFAULT_OUTPUT, help="Pine script path")
    ap.add_argument("--cache", default=DEFAULT_CACHE, help="ISIN->ticker cache")
    ap.add_argument("--adjustments",
                    help=f"corporate action adjustments JSON "
                         f"(default: {DEFAULT_ADJUSTMENTS})")
    ap.add_argument("--no-network", action="store_true",
                    help="use only the existing cache; do not query TradingView")
    ap.add_argument("--refresh", action="store_true",
                    help="re-resolve every ISIN, overwriting cached lookups")
    ap.add_argument("--insecure", action="store_true",
                    help="disable TLS verification (for intercepting proxies)")
    args = ap.parse_args(argv)

    if not args.nordnet and not args.crypto and not args.manual:
        ap.error("nothing to do: give --nordnet, --crypto and/or --manual")
    if args.crypto and not args.rates:
        ap.error("--rates is required when --crypto is given")
    if args.min_crypto_eur < 0:
        ap.error("--min-crypto-eur must be >= 0")
    for flag, path in (("--nordnet", args.nordnet),
                       ("--crypto", args.crypto),
                       ("--rates", args.rates),
                       ("--manual", args.manual),
                       ("--adjustments", args.adjustments)):
        if path and not os.path.exists(path):
            ap.error(f"{flag}: file not found: {path}")

    try:
        adj = load_adjustments(args.adjustments or DEFAULT_ADJUSTMENTS)
        manual = read_manual_trades(args.manual) if args.manual else []
    except ValueError as exc:
        ap.error(str(exc))

    priced: List[PricedTrade] = []
    if args.nordnet:
        priced += _stock_priced(args, adj)
    if args.crypto:
        priced += _crypto_priced(args)
    if args.manual:
        print(f"Read {len(manual)} manual trade(s) from {args.manual}.")
    received = received_trades(adj)
    priced += received
    for line in adjustment_summary(priced, adj, received):
        print(line)
    priced = apply_adjustments(priced, adj)
    buckets = aggregate(priced)
    pine = generate_pine(buckets, adjust_manual_trades(manual, adj))
    with open(args.output, "w", encoding="utf-8") as f:
        f.write(pine)

    n_days = sum(len(d) for d in buckets.values())
    symbols = set(buckets) | {t.ticker for t in manual}
    print(f"\nWrote {args.output}: {len(symbols)} chart symbol(s), "
          f"{n_days} candle-day bucket(s), {len(manual)} manual trade(s).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
