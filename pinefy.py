#!/usr/bin/env python3
"""Turn Nordnet stock trades and crypto conversions into a TradingView Pine v6
indicator.

Either or both sources feed one output (``trades.pine``); a source is included
only when its argument is given:

* Nordnet stock/ETF trades (``--nordnet``) — each instrument's ISIN is resolved
  to a TradingView ticker (cached, editable).
* Crypto conversions (``--crypto``, requires ``--eur-usd-rates``):

  - EUR<->{BTC,ETH,SOL} — shown on the Kraken EUR chart at its EUR price and
    on the Binance USDT chart at ``EUR price * (USD per EUR)`` using the
    ``--eur-usd-rates`` series.
  - BTC<->alt — shown on the BTC charts at the BTC amount's EUR price from the
    ``--eur-btc-rates`` series, and on the bare ``ALTBTC`` pair chart at the
    exact ledger price. A swap of ETH or SOL also marks that coin's own
    charts. Without ``--eur-btc-rates`` there is no price for the BTC leg, so
    these are left out of the run and counted in its summary.
    BTC<->stablecoin rows are skipped: their pair chart does not exist.

  Conversions filled in the same minute between the same pair of currencies
  are bundled into one order, and orders worth less than ``--min-crypto-eur``
  (default 100) are dropped as dust.

The script draws one marker per candle per side per counter-currency at the
volume-weighted average price: green for buys, red for sells, with the summed
volume labelled below (buys) / above (sells) the candle. A swap's label carries
a second line naming the coin on the other side — ``<- CUR`` when the charted
asset was received, ``-> CUR`` when it was paid; a trade against EUR says
nothing, EUR being the default.

Usage:
    python3 pinefy.py --nordnet events.csv
    python3 pinefy.py --crypto ledger.csv --eur-usd-rates eurusd.csv \\
        --eur-btc-rates eurbtc.json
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
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

# --- constants -------------------------------------------------------------

DEFAULT_OUTPUT = "trades.pine"
DEFAULT_CACHE = ".pinefy_ticker_cache.json"
DEFAULT_ADJUSTMENTS = ".pinefy_adjustments.json"

# Crypto orders worth less than this in EUR are dropped: network fees,
# exchange inactivity fees and other dust that would otherwise draw a marker
# indistinguishable from a real trade. Applied after partial fills are bundled
# back into orders, so it judges orders rather than individual fills.
DEFAULT_MIN_CRYPTO_EUR = 100.0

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

# Extra tickerids that reuse another ticker's markers, folded into the same
# guard (cheaper than emitting the day buckets twice). The Binance USDT charts
# have the deepest volume but only a short history, so their markers are shown
# on the matching Coinbase USD chart as well.
TICKER_ALIASES = {usdt: (f"COINBASE:{coin}USD",)
                  for coin, (_eur, usdt) in CRYPTO_TICKERS.items()}

# A BTC<->stablecoin conversion is a EUR/USD trade in disguise: its pair chart
# (USDTBTC, USDBTC) does not exist anywhere, so the row is skipped rather than
# emitted as a block no chart will ever match.
STABLECOINS = frozenset(("USDT", "USDC", "USD", "BUSD", "DAI", "TUSD", "EURT",
                         "USDP", "FDUSD", "PYUSD", "EURC"))

# Pine's per-chart ceiling on lines and labels (see max_lines_count /
# max_labels_count in the generated script). Markers past it are dropped by
# TradingView, oldest first.
MAX_DRAWINGS = 500

# Marker keys in the generated script pack the counter-currency index into the
# low digits of the bar index, so a symbol may carry at most this many
# distinct counter currencies.
COUNTER_STRIDE = 1000

# Shades a swap marker can take, by counter currency: greens for buys, reds
# for sells, so a candle carrying several swaps still says which price tick
# belongs to which label. Trades against EUR keep the plain green / red.
# Mid-to-dark tones only — the label prints white text on them.
SWAP_BUY_SHADES = ("#00C853", "#2E7D32", "#00897B", "#7CB342", "#33691E",
                   "#00BFA5", "#558B2F", "#009688", "#43A047", "#006064",
                   "#1B5E20", "#4CAF50")
SWAP_SELL_SHADES = ("#E53935", "#B71C1C", "#C2185B", "#E64A19", "#AD1457",
                    "#D81B60", "#F4511E", "#880E4F", "#FF3D00", "#C62828",
                    "#7F0000", "#EF5350")
SWAP_SHADES = len(SWAP_BUY_SHADES)

# Significant digits kept in the embedded numbers. A marker shows a price and
# a volume; six digits is more than either can display, and every digit past
# them is one more token against Pine's script-wide limit (CE10117).
SIGNIFICANT_DIGITS = 6

# How much embedded data one loader function in the generated script may hold.
# The data cannot sit in the main body — a hundred-odd symbols of it overruns
# Pine's main-body size limit (CE10295) — and one function for all of it would
# be no better, so the loaders are chunked. By bytes rather than by symbol
# count, because symbols differ by two orders of magnitude: a busy chart is
# 30 kB of data on its own, a quiet one 200 bytes. A symbol larger than the
# budget still gets a loader to itself; it cannot be split further.
LOADER_BUDGET_BYTES = 12000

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
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_EVENT_KEYS = {"date", "price", "qty", "gives", "note"}
_GIVES_KEYS = {"ticker", "qty", "cost"}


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
class Conversion:
    """One CONVERSION row — ``paid_qty`` of ``paid_cur`` out, ``recv_qty`` of
    ``recv_cur`` in — or a bundle of the same-minute fills of one order.

    ``eur_value`` is what the conversion was worth in EUR: the EUR leg exactly
    as the ledger books it — not ``qty * price``, whose rounding could flip a
    conversion sitting on the dust threshold — or, for a BTC<->alt swap with no
    EUR leg, the BTC amount priced from the EUR/BTC series. ``value_conversions``
    fills it in; the dust filter and the BTC-chart price both read it.

    ``minute`` is the execution timestamp truncated to the minute, the key that
    groups partial fills back into one order; ``epoch_ms`` is that same instant
    in milliseconds, for the intraday EUR/BTC lookup."""
    ymd: int
    minute: str       # 'YYYY-MM-DD HH:MM' (UTC)
    epoch_ms: int
    paid_cur: str
    paid_qty: float
    recv_cur: str
    recv_qty: float
    eur_value: float = 0.0


@dataclass
class PricedTrade:
    """Source-agnostic trade already resolved to one TradingView ticker.

    ``counter`` is the currency on the other side of the trade — ``EUR`` or an
    alt for crypto, empty for stocks. Markers are grouped by it, and it is what
    the label's second line names."""
    ticker: str
    ymd: int
    is_buy: bool
    qty: float
    price: float
    counter: str = ""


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


# Aggregated shape: {ticker: {(ymd, counter): DayBucket}}. The counter
# currency is part of the key so a day that sold BTC for both EUR and an alt
# draws a marker per counterparty rather than one blended average.
Buckets = Dict[str, Dict[Tuple[int, str], DayBucket]]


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
    """Group priced trades into {ticker: {(ymd, counter): DayBucket}}."""
    buckets: Buckets = {}
    for p in priced:
        by_key = buckets.setdefault(p.ticker, {})
        key = (p.ymd, p.counter)
        by_key.setdefault(key, DayBucket()).add(p.is_buy, p.qty, p.price)
    return buckets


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


def apply_adjustments(priced: List[PricedTrade],
                      adj: Adjustments) -> List[PricedTrade]:
    """Scale each trade by the corporate actions that happened after it.

    An event dated D applies to trades strictly before D — a trade on the
    ex-date already prints at the new price. Factors multiply, so the order of
    events within a ticker does not matter."""
    out: List[PricedTrade] = []
    for p in priced:
        price_factor = 1.0
        qty_factor = 1.0
        for event in adj.get(p.ticker, []):
            if event.ymd > p.ymd:
                price_factor *= event.price
                qty_factor *= event.qty
        if price_factor == 1.0 and qty_factor == 1.0:
            out.append(p)
        else:
            out.append(PricedTrade(ticker=p.ticker, ymd=p.ymd,
                                   is_buy=p.is_buy, qty=p.qty * qty_factor,
                                   price=p.price * price_factor,
                                   counter=p.counter))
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


# --- crypto (transaktiot.csv) + the EUR/USD and EUR/BTC series -------------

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


def load_eur_btc_rates(path: str) -> List[Tuple[int, float]]:
    """Load the CoinGecko EUR-per-BTC series — a JSON list of
    ``[ms_epoch, eur_per_btc]`` pairs — sorted ascending by timestamp.

    Anything malformed raises ``ValueError``: without this series two thirds of
    the ledger has no price, so a wrong file must stop the run rather than
    quietly halve the markers."""
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path}: invalid JSON: {exc}") from exc
    if not isinstance(raw, list):
        raise ValueError(f"{path}: top level must be a list of "
                         "[ms_epoch, eur_per_btc] pairs")
    rates: List[Tuple[int, float]] = []
    for item in raw:
        if not isinstance(item, list) or len(item) != 2:
            continue
        if any(isinstance(x, bool) or not isinstance(x, (int, float))
               for x in item):
            continue
        rates.append((int(item[0]), float(item[1])))
    if not rates:
        raise ValueError(f"{path}: no [ms_epoch, eur_per_btc] pairs found")
    rates.sort()
    return rates


def btc_rate_asof(rates: List[Tuple[int, float]],
                  epoch_ms: int) -> Optional[float]:
    """EUR-per-BTC at the latest sample <= ``epoch_ms`` (carry forward), or
    None if the instant precedes the whole series.

    Looked up by timestamp rather than by date: the series is daily for the
    older history but intraday for its recent tail, where a day holds several
    samples and the closest one to the trade is the right one."""
    idx = bisect.bisect_right(rates, epoch_ms, key=lambda r: r[0])
    return rates[idx - 1][1] if idx > 0 else None


def _epoch_ms(when: str) -> int:
    """'2015-05-18 08:38:00+00:00' -> milliseconds since the epoch."""
    stamp = datetime.datetime.fromisoformat(when.strip())
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=datetime.timezone.utc)
    return int(stamp.timestamp() * 1000)


def _chartable(paid_cur: str, recv_cur: str) -> Optional[bool]:
    """True for a conversion pinefy can chart, False for a BTC<->stablecoin
    row (skipped, but worth counting), None for one with no chart at all."""
    if paid_cur == "EUR" or recv_cur == "EUR":
        other = recv_cur if paid_cur == "EUR" else paid_cur
        return True if other in CRYPTO_TICKERS else None
    if paid_cur == "BTC" or recv_cur == "BTC":
        other = recv_cur if paid_cur == "BTC" else paid_cur
        return other not in STABLECOINS
    return None


def parse_conversions(path: str) -> Tuple[List[Conversion], int]:
    """Read the chartable CONVERSION rows of transaktiot.csv.

    Chartable means EUR<->{BTC,ETH,SOL} or BTC<->alt. Returns the conversions
    and the number of BTC<->stablecoin rows skipped along the way."""
    convs: List[Conversion] = []
    skipped = 0
    with open(path, encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            if (row.get("tyyppi") or "").strip() != "CONVERSION":
                continue
            paid_cur = (row.get("valuutta (maksettu)") or "").strip()
            recv_cur = (row.get("valuutta (vastaanotettu)") or "").strip()
            chartable = _chartable(paid_cur, recv_cur)
            if chartable is None:
                continue
            if not chartable:
                skipped += 1
                continue
            try:
                paid_qty = _to_float(row["maksettu"])
                recv_qty = _to_float(row["vastaanotettu"])
                when = row["aika (UTC)"]
                ymd = _to_ymd(when[:10])
                epoch_ms = _epoch_ms(when)
            except (KeyError, ValueError):
                continue
            if paid_qty <= 0 or recv_qty <= 0:
                continue
            convs.append(Conversion(ymd=ymd, minute=when[:16],
                                    epoch_ms=epoch_ms, paid_cur=paid_cur,
                                    paid_qty=paid_qty, recv_cur=recv_cur,
                                    recv_qty=recv_qty))
    return convs, skipped


def bundle_conversions(convs: List[Conversion]) -> List[Conversion]:
    """Merge conversions filled in the same minute between the same pair of
    currencies.

    Exchanges book one order as several partial fills seconds apart, so a
    single order can arrive as a dozen tiny rows. Grouping them back together
    is what makes the EUR threshold judge orders rather than fills.

    The direction is part of the key: a buy and a sell of the same pair are
    opposite orders, and netting them would distort both the merged price and
    the drop decision. Markers are unaffected — a day bucket already sums
    ``qty`` and ``price * qty``, and a bundle sums to the same."""
    merged: Dict[Tuple[str, str, str], Conversion] = {}
    for c in convs:
        key = (c.minute, c.paid_cur, c.recv_cur)
        first = merged.get(key)
        if first is None:
            merged[key] = Conversion(**vars(c))
            continue
        first.paid_qty += c.paid_qty
        first.recv_qty += c.recv_qty
    return list(merged.values())


def value_conversions(convs: List[Conversion],
                      btc_rates: List[Tuple[int, float]]
                      ) -> Tuple[List[Conversion], int]:
    """Fill in each conversion's EUR value, dropping the swaps that cannot be
    priced, and return them with a count of the drops.

    A conversion with a EUR leg is worth exactly that leg. A BTC<->alt swap has
    none, so its BTC amount is priced from the EUR/BTC series as of the
    execution minute; a swap older than the whole series has no price and is
    dropped, and so is every swap when the series is empty — that is how a run
    without ``--eur-btc-rates`` leaves the swaps out. Run this after bundling,
    so the value describes the whole order.
    """
    kept: List[Conversion] = []
    unpriced = 0
    for c in convs:
        if c.paid_cur == "EUR":
            c.eur_value = c.paid_qty
        elif c.recv_cur == "EUR":
            c.eur_value = c.recv_qty
        else:
            btc_qty = c.recv_qty if c.recv_cur == "BTC" else c.paid_qty
            rate = btc_rate_asof(btc_rates, c.epoch_ms)
            if rate is None:
                unpriced += 1
                continue
            c.eur_value = btc_qty * rate
        kept.append(c)
    return kept, unpriced


def drop_conversion_dust(convs: List[Conversion],
                         min_eur: float) -> Tuple[List[Conversion], int]:
    """Split off conversions worth less than ``min_eur``, returning the ones
    kept and how many were dropped.

    A conversion worth exactly the threshold is kept. A non-positive
    ``min_eur`` disables the filter."""
    if min_eur <= 0:
        return convs, 0
    kept = [c for c in convs if c.eur_value >= min_eur]
    return kept, len(convs) - len(kept)


def _swap_legs(c: Conversion) -> Tuple[float, float, str, bool]:
    """A BTC<->alt swap as (BTC amount, alt amount, alt, BTC was received)."""
    if c.recv_cur == "BTC":
        return c.recv_qty, c.paid_qty, c.paid_cur, True
    return c.paid_qty, c.recv_qty, c.recv_cur, False


def _coin_markers(priced: List[PricedTrade], coin: str, ymd: int,
                  is_buy: bool, qty: float, eur_price: float, counter: str,
                  usd_rates: List[Tuple[int, float]]) -> None:
    """Append a known coin's EUR-chart marker and, when a USD-per-EUR rate
    covers the date, its USDT-chart marker at the converted price."""
    eur_ticker, usdt_ticker = CRYPTO_TICKERS[coin]
    priced.append(PricedTrade(ticker=eur_ticker, ymd=ymd, is_buy=is_buy,
                              qty=qty, price=eur_price, counter=counter))
    rate = rate_asof(usd_rates, ymd)
    if rate is not None:
        priced.append(PricedTrade(ticker=usdt_ticker, ymd=ymd, is_buy=is_buy,
                                  qty=qty, price=eur_price * rate,
                                  counter=counter))


def conversion_priced_trades(convs: List[Conversion],
                             usd_rates: List[Tuple[int, float]]
                             ) -> List[PricedTrade]:
    """Fan out every conversion to the charts it belongs on.

    A EUR conversion marks the coin's Kraken EUR and Binance USDT charts, as
    before. A BTC<->alt swap marks three things: the BTC charts, at the BTC
    amount and the EUR price the swap was valued at; the bare ``ALTBTC`` pair
    chart, at the exact price the ledger booked; and — for the alts that have
    their own tickers — that coin's charts at the derived EUR price."""
    priced: List[PricedTrade] = []
    for c in convs:
        if c.paid_cur == "EUR" or c.recv_cur == "EUR":
            is_buy = c.paid_cur == "EUR"
            coin = c.recv_cur if is_buy else c.paid_cur
            qty = c.recv_qty if is_buy else c.paid_qty
            _coin_markers(priced, coin, c.ymd, is_buy, qty,
                          c.eur_value / qty, "EUR", usd_rates)
            continue
        btc_qty, alt_qty, alt, btc_in = _swap_legs(c)
        eur_per_btc = c.eur_value / btc_qty
        alt_in_btc = btc_qty / alt_qty
        _coin_markers(priced, "BTC", c.ymd, btc_in, btc_qty, eur_per_btc,
                      alt, usd_rates)
        priced.append(PricedTrade(ticker=f"{alt}BTC", ymd=c.ymd,
                                  is_buy=not btc_in, qty=alt_qty,
                                  price=alt_in_btc, counter="BTC"))
        if alt in CRYPTO_TICKERS:
            _coin_markers(priced, alt, c.ymd, not btc_in, alt_qty,
                          alt_in_btc * eur_per_btc, "BTC", usd_rates)
    return priced


# --- Pine v6 generation ----------------------------------------------------

def _num(x: float) -> str:
    """Shortest plain-decimal literal keeping SIGNIFICANT_DIGITS of ``x``.

    Every character of the generated script counts against Pine's token budget
    (CE10117) and the embedded data is most of the script, so literals are cut
    to the precision a marker can actually show: no exponent (Pine's
    ``str.tonumber`` reads plain decimals), no trailing zeros, no trailing
    ``.0``. Small values keep their significant digits rather than a fixed
    number of decimals — alt/BTC prices run down to 1e-8."""
    if x == 0:
        return "0"
    decimals = SIGNIFICANT_DIGITS - 1 - int(math.floor(math.log10(abs(x))))
    s = f"{x:.{max(decimals, 0)}f}"
    return s.rstrip("0").rstrip(".") if "." in s else s


def _ymd_deltas(ymds: List[int]) -> List[str]:
    """A date column as its first date followed by day-number steps.

    The dates are sorted and mostly a few days apart, so ``20161028,1,2`` costs
    a third of what three full dates would. The script sums them back up."""
    out = [str(ymds[0])]
    out += [str(b - a) for a, b in zip(ymds, ymds[1:])]
    return out


def _pine_array(name: str, values: List[str], fn: str) -> str:
    # Embed as a single comma-joined string literal split at runtime, not
    # array.from(...): hundreds of literals per branch would exceed Pine's
    # per-`if`-branch bytecode limit (CE10205). The array is filled in place
    # rather than assigned, because a Pine function may not assign to a global.
    # An all-zero column is emitted as a bare clear: the reader treats a short
    # array as zeros, which is what most symbols' counter column is.
    if all(v == "0" for v in values):
        return f"        array.clear({name})"
    return f'        {fn}({name}, "{",".join(values)}")'


def _order_counters(by_key: Dict[Tuple[int, str], DayBucket]) -> List[str]:
    """Order a symbol's counter currencies for the name table.

    The order is also the shade order — a swap marker's colour is its index
    into a palette of ``SWAP_SHADES`` — so counters that share a candle and a
    side are pushed onto different shades wherever the palette allows. That is
    what lets a busy day's price ticks be told apart. EUR draws in the plain
    colour and constrains nothing.

    Ties keep first-appearance order, so the output stays stable between runs.
    """
    candles: Dict[Tuple[int, bool], set] = {}
    order: List[str] = []
    for (ymd, counter), bucket in sorted(by_key.items()):
        if counter not in order:
            order.append(counter)
        for is_buy, qty in ((True, bucket.buy_qty), (False, bucket.sell_qty)):
            if qty > 0:
                candles.setdefault((ymd, is_buy), set()).add(counter)
    clash: Dict[str, set] = {name: set() for name in order}
    for members in candles.values():
        for name in members:
            clash[name] |= {other for other in members
                            if other != name and other not in ("", "EUR")}
    slots: Dict[str, int] = {}
    taken: set = set()
    rank = {name: i for i, name in enumerate(order)}
    busiest = sorted(order, key=lambda n: (-len(clash[n]), rank[n]))
    for name in busiest:
        used = {slots[o] % SWAP_SHADES for o in clash[name] if o in slots}
        free = [p for p in range(len(order)) if p not in taken]
        slots[name] = next((p for p in free if p % SWAP_SHADES not in used),
                           free[0])
        taken.add(slots[name])
    return [name for name, _ in sorted(slots.items(), key=lambda kv: kv[1])]


def _symbol_block(ticker: str, by_key: Dict[Tuple[int, str], DayBucket]) -> str:
    """One top-level `if barstate.isfirst and <symbol matches>` block loading a
    symbol's day buckets, as one branch of a loader function. Kept un-nested
    (one `if` per symbol) so no single branch grows large enough to hit Pine's
    per-branch limit (CE10205).

    Each row carries the index of its counter currency into the per-symbol name
    table, which is what the label's second line names and what the EUR/swap
    toggles filter on. A pair chart is matched by bare symbol only: `ALTBTC`
    has no exchange, so the markers show on whichever one you open."""
    symbol = ticker.split(":", 1)[1] if ":" in ticker else ticker
    keys = sorted(by_key)
    names = _order_counters(by_key)
    if len(names) >= COUNTER_STRIDE:
        raise ValueError(f"{ticker}: {len(names)} counter currencies exceeds "
                         f"the {COUNTER_STRIDE - 1} the marker key allows")
    index = {name: str(i) for i, name in enumerate(names)}
    ymds = _ymd_deltas([ymd for ymd, _counter in keys])
    ctrs = [index[counter] for _ymd, counter in keys]
    buy_q = [_num(by_key[k].buy_qty) for k in keys]
    buy_pv = [_num(by_key[k].buy_pv) for k in keys]
    sell_q = [_num(by_key[k].sell_qty) for k in keys]
    sell_pv = [_num(by_key[k].sell_pv) for k in keys]
    if ":" in ticker:
        guard = f'_m("{ticker}", "{symbol}")'
        for alias in TICKER_ALIASES.get(ticker, ()):
            guard += f' or syminfo.tickerid == "{alias}"'
    else:
        guard = f'syminfo.ticker == "{symbol}"'
    lines = [
        f"    if {guard}",
        f'        _d(gYmd, "{",".join(ymds)}")',
        _pine_array("gCtr", ctrs, "_i"),
        _pine_array("gBuyQ", buy_q, "_f"),
        _pine_array("gBuyPV", buy_pv, "_f"),
        _pine_array("gSellQ", sell_q, "_f"),
        _pine_array("gSellPV", sell_pv, "_f"),
        f'        _s(gCtrName, "{",".join(names)}")',
    ]
    return "\n".join(lines)


PINE_TEMPLATE = '''//@version=6
// Generated by pinefy.py — do not edit by hand; regenerate from the Nordnet
// stock export and the crypto ledger (transaktiot.csv). One marker per candle
// per side at the volume-weighted average price: green = buys, red = sells.
indicator("Trades", overlay=true, max_lines_count=500, max_labels_count=500)

// Half-width of each marker in whole bars (bar_index is integer, so 1 = one bar
// to each side, spanning the candle and slightly into its neighbours).
markerBars = input.int(1, "Marker half-width (bars)", minval=1, maxval=10)

// One candle can carry several markers of the same side — a EUR sale and two
// alt swaps, say — and anchored at the bar they would print on top of each
// other. Each label steps this much further from the candle, as a percentage
// of the price so the spacing looks the same at 600 and at 60000.
labelGap = input.float(4.0, "Label spacing (% of price)", minval=0.0,
     step=0.5)

// Crypto charts carry two kinds of marker: trades against EUR and swaps
// against another coin. A busy chart can hold more of both than TradingView
// will draw (see the cap below), so either kind can be hidden.
showEur  = input.bool(true, "EUR trades", group="Crypto markers")
showSwap = input.bool(true, "Alt swaps",  group="Crypto markers")

// --- embedded trade data (per-symbol, per-day buckets) --------------------
// Parallel arrays for the CURRENT chart symbol only, filled on the first bar.
// Data is embedded as comma-joined strings and parsed at runtime (an inline
// array.from() of hundreds of literals would exceed Pine's per-branch limit).
// gCtr indexes gCtrName, the symbol's counter currencies ("EUR", "ZEC", ...);
// stock symbols carry a single empty name and draw no second label line.
var array<int>    gYmd     = array.new<int>()
var array<int>    gCtr     = array.new<int>()
var array<float>  gBuyQ    = array.new<float>()
var array<float>  gBuyPV   = array.new<float>()
var array<float>  gSellQ   = array.new<float>()
var array<float>  gSellPV  = array.new<float>()
var array<string> gCtrName = array.new<string>()

// Loading helpers. The names are one letter because the loaders below call
// them thousands of times and Pine caps the whole script's token count
// (CE10117): _f floats, _i ints, _d dates, _s strings, _m symbol match.
// The arrays are filled in place, never reassigned — the loaders are
// functions, and a Pine function may not assign to a global.
_f(array<float> dst, string s) =>
    array.clear(dst)
    parts = str.split(s, ",")
    for i = 0 to array.size(parts) - 1
        array.push(dst, str.tonumber(array.get(parts, i)))

_i(array<int> dst, string s) =>
    array.clear(dst)
    parts = str.split(s, ",")
    for i = 0 to array.size(parts) - 1
        array.push(dst, int(str.tonumber(array.get(parts, i))))

// Dates arrive as the first YYYYMMDD followed by steps, which is a third of
// the characters that spelling every date out would cost.
_d(array<int> dst, string s) =>
    array.clear(dst)
    parts = str.split(s, ",")
    int ymd = 0
    for i = 0 to array.size(parts) - 1
        ymd += int(str.tonumber(array.get(parts, i)))
        array.push(dst, ymd)

_s(array<string> dst, string s) =>
    array.clear(dst)
    parts = str.split(s, ",")
    for i = 0 to array.size(parts) - 1
        array.push(dst, array.get(parts, i))

_m(string tid, string sym) =>
    syminfo.tickerid == tid or syminfo.ticker == sym

// A column of nothing but zeros is emitted as an empty array, so reads past
// the end mean zero rather than an error.
_at(array<float> a, int i) =>
    array.size(a) > i ? array.get(a, i) : 0.0

_ai(array<int> a, int i) =>
    array.size(a) > i ? array.get(a, i) : 0

// The per-symbol data lives in functions, in chunks: all of it inline would
// overrun the main body's size limit (CE10295), and one un-nested `if` per
// symbol keeps any single branch under the per-branch limit (CE10205).
{symbol_loaders}

if barstate.isfirst
{loader_calls}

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

// Markers are keyed by bar AND counter currency, packed into one int so the
// accumulator maps stay single-keyed. The stride matches COUNTER_STRIDE in
// pinefy.py, which refuses to emit more counters than it leaves room for.
ctrStride = {counter_stride}

_ctrName(int i) =>
    array.size(gCtrName) > i ? array.get(gCtrName, i) : ""

_keyOf(int ob, int c) => ob * ctrStride + c
_keyBar(int k) => int(math.floor(k / ctrStride))
_keyCtr(int k) => k % ctrStride

// Trades against EUR are the plain green / red. A swap takes a shade of the
// same side's colour, picked by counter currency, so a candle holding several
// swaps says which price tick belongs to which label.
var array<color> swapBuys  = array.from({swap_buys})
var array<color> swapSells = array.from({swap_sells})

_markerColor(bool isBuy, string ctr, int c) =>
    bool swap = ctr != "" and ctr != "EUR"
    color out = isBuy ? color.new(color.green, 0) : color.new(color.red, 0)
    if swap and isBuy
        out := array.get(swapBuys, c % array.size(swapBuys))
    if swap and not isBuy
        out := array.get(swapSells, c % array.size(swapSells))
    out

// One centered marker line at the VWAP + a total-volume label, on bar `ob`.
// A swap adds a second label line naming the coin on the other side: the
// charted asset was received ("<- ZEC") or paid ("-> ZEC"). Trades against
// EUR say nothing — that is the default, and a line on every marker only
// makes them bigger.
//
// `slot` is how many markers of this side already sit on this candle and
// `base` is that side's outermost price there, so the labels of a busy day
// read as an evenly spaced column instead of one illegible pile. The price
// ticks stay put — they mark real prices, and their colour says which label
// belongs to which.
drawMarker(int ob, float vwap, float qty, bool isBuy, string ctr, int c, int slot, float base) =>
    int xl = math.max(ob - markerBars, 0)
    color col = _markerColor(isBuy, ctr, c)
    line.new(xl, vwap, ob + markerBars, vwap, xloc=xloc.bar_index,
         color=col, width=2)
    string txt = str.tostring(qty, "#.####")
    if ctr != "" and ctr != "EUR"
        txt := txt + "\\n" + (isBuy ? "← " : "→ ") + ctr
    float step = labelGap / 100 * (1 + slot)
    float y = base * (isBuy ? 1 - step : 1 + step)
    label.new(ob, y, txt, yloc=yloc.price,
         style=isBuy ? label.style_label_up : label.style_label_down,
         color=col, textcolor=color.white, size=size.small)

acc(m, k, v) =>
    map.put(m, k, (na(map.get(m, k)) ? 0.0 : map.get(m, k)) + v)

// How many markers of one side already sit on a bar, counting this one.
_slot(m, ob) =>
    int n = na(map.get(m, ob)) ? 0 : map.get(m, ob)
    map.put(m, ob, n + 1)
    n

// Each period's trades are merged: total quantity, VWAP price (Σpv / Σqty).
// A function, again to keep the main body under its size limit (CE10295).
_drawAll() =>
    int np = array.size(periodYmd)
    if np > 0
        map<int, float> mBuyQ  = map.new<int, float>()
        map<int, float> mBuyPV = map.new<int, float>()
        map<int, float> mSelQ  = map.new<int, float>()
        map<int, float> mSelPV = map.new<int, float>()
        int pj = 0
        for i = 0 to array.size(gYmd) - 1
            int y = array.get(gYmd, i)
            int c = _ai(gCtr, i)
            string cname = _ctrName(c)
            // A stock marker (no counter currency) is never toggled off.
            bool shown = cname == "" ? true : (cname == "EUR" ? showEur : showSwap)
            // advance to the last period whose start is <= this trade date
            // (if/break, since Pine's `and` does not short-circuit the index)
            while pj + 1 < np
                if array.get(periodYmd, pj + 1) <= y
                    pj += 1
                else
                    break
            if shown and array.get(periodYmd, pj) <= y
                int fb = array.get(periodFirst, pj)
                int lb = array.get(periodLast, pj)
                int ob = int(math.round((fb + lb) / 2))
                int k = _keyOf(ob, c)
                float bq = _at(gBuyQ, i)
                float sq = _at(gSellQ, i)
                if bq > 0
                    acc(mBuyQ, k, bq)
                    acc(mBuyPV, k, _at(gBuyPV, i))
                if sq > 0
                    acc(mSelQ, k, sq)
                    acc(mSelPV, k, _at(gSellPV, i))
        // Buys and sells are drawn in one interleaved pass, oldest bar first:
        // rows arrive date-sorted, so when a chart holds more markers than
        // TradingView keeps, what it discards is the oldest history rather
        // than every marker of one side.
        array<int> bk = map.keys(mBuyQ)
        array<int> sk = map.keys(mSelQ)
        map<int, int> slotBuy = map.new<int, int>()
        map<int, int> slotSel = map.new<int, int>()
        int nb = array.size(bk)
        int ns = array.size(sk)
        // Per bar, the outermost price of each side: every label of that bar
        // and side hangs off it, so they stack evenly however their own
        // prices happen to fall.
        map<int, float> baseBuy = map.new<int, float>()
        map<int, float> baseSel = map.new<int, float>()
        for j = 0 to nb - 1
            int kk = array.get(bk, j)
            float p = map.get(mBuyPV, kk) / map.get(mBuyQ, kk)
            float cur = map.get(baseBuy, _keyBar(kk))
            if na(cur) or p < cur
                map.put(baseBuy, _keyBar(kk), p)
        for j = 0 to ns - 1
            int kk = array.get(sk, j)
            float p = map.get(mSelPV, kk) / map.get(mSelQ, kk)
            float cur = map.get(baseSel, _keyBar(kk))
            if na(cur) or p > cur
                map.put(baseSel, _keyBar(kk), p)
        int bi = 0
        int si = 0
        while bi < nb or si < ns
            bool takeBuy = si >= ns
            if bi < nb and si < ns
                takeBuy := _keyBar(array.get(bk, bi)) <= _keyBar(array.get(sk, si))
            int k = takeBuy ? array.get(bk, bi) : array.get(sk, si)
            float q = takeBuy ? map.get(mBuyQ, k) : map.get(mSelQ, k)
            float pv = takeBuy ? map.get(mBuyPV, k) : map.get(mSelPV, k)
            int ob = _keyBar(k)
            int c = _keyCtr(k)
            int slot = 0
            float base = 0.0
            if takeBuy
                slot := _slot(slotBuy, ob)
                base := map.get(baseBuy, ob)
            else
                slot := _slot(slotSel, ob)
                base := map.get(baseSel, ob)
            drawMarker(ob, pv / q, q, takeBuy, _ctrName(c), c, slot, base)
            if takeBuy
                bi += 1
            else
                si += 1

// Draw once, after all history is loaded and the period boundaries are known.
var bool drawn = false
if hasData and barstate.islast and not drawn
    drawn := true
    _drawAll()
'''


def _loader_chunks(buckets: Buckets) -> List[List[str]]:
    """Group the symbol blocks into loader-function bodies of bounded size."""
    chunks: List[List[str]] = []
    used = 0
    for ticker in sorted(buckets):
        block = _symbol_block(ticker, buckets[ticker])
        if not chunks or used + len(block) > LOADER_BUDGET_BYTES:
            chunks.append([])
            used = 0
        chunks[-1].append(block)
        used += len(block)
    return chunks


def generate_pine(buckets: Buckets) -> str:
    chunks = _loader_chunks(buckets)
    loaders = [f"_load{n}() =>\n" + "\n".join(chunk)
               for n, chunk in enumerate(chunks)]
    calls = [f"    _load{n}()" for n in range(len(chunks))]
    if not chunks:
        loaders = ["_load0() =>\n    // no resolved symbols\n"
                   "    int _ignore = 0"]
        calls = ["    _load0()"]
    return PINE_TEMPLATE.format(symbol_loaders="\n\n".join(loaders),
                                loader_calls="\n".join(calls),
                                counter_stride=COUNTER_STRIDE,
                                swap_buys=", ".join(SWAP_BUY_SHADES),
                                swap_sells=", ".join(SWAP_SELL_SHADES))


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


def _crypto_priced(args: argparse.Namespace,
                   btc_rates: List[Tuple[int, float]]) -> List[PricedTrade]:
    """Read conversions from --crypto, bundle partial fills into orders, drop
    dust, and fan out to every chart they belong on."""
    convs, stablecoin = parse_conversions(args.crypto)
    print(f"Read {len(convs)} chartable conversion(s) from {args.crypto}.")
    if stablecoin:
        print(f"  skipped {stablecoin} BTC<->stablecoin row(s).")
    convs = bundle_conversions(convs)
    print(f"  bundled into {len(convs)} order(s) by minute.")
    convs, unpriced = value_conversions(convs, btc_rates)
    if unpriced and args.eur_btc_rates:
        print(f"  skipped {unpriced} swap(s) predating the EUR/BTC series.")
    elif unpriced:
        print(f"  left out {unpriced} BTC swap(s): no --eur-btc-rates given.")
    convs, dropped = drop_conversion_dust(convs, args.min_crypto_eur)
    if dropped:
        print(f"  dropped {dropped} order(s) under "
              f"{args.min_crypto_eur:.2f} EUR.")
    priced = conversion_priced_trades(convs, load_rates(args.eur_usd_rates))
    swaps = sum(1 for p in priced if p.counter != "EUR")
    print(f"  {len(priced)} crypto marker(s), {swaps} from BTC swaps.")
    return priced


def report_overflow(buckets: Buckets) -> None:
    """Warn about charts holding more markers than TradingView will draw.

    Pine keeps the most recently created drawings, and the script creates them
    oldest first, so the ones lost are the oldest — invisibly. Naming the
    EUR/swap split says which toggle brings the chart back under the cap."""
    for ticker in sorted(buckets):
        eur = swap = 0
        for (_ymd, counter), bucket in buckets[ticker].items():
            markers = 1 if bucket.buy_qty > 0 else 0
            markers += 1 if bucket.sell_qty > 0 else 0
            if counter in ("", "EUR"):
                eur += markers
            else:
                swap += markers
        if eur + swap > MAX_DRAWINGS:
            print(f"  ! {ticker}: {eur + swap} markers ({eur} EUR, {swap} "
                  f"swap) — TradingView draws the newest {MAX_DRAWINGS}; "
                  "untick 'EUR trades' or 'Alt swaps' to see the rest.",
                  file=sys.stderr)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--nordnet", help="Nordnet stock CSV export (stocks omitted "
                    "if not given)")
    ap.add_argument("--crypto", help="custom crypto ledger (crypto omitted if "
                    "not given; requires --eur-usd-rates)")
    ap.add_argument("--eur-usd-rates",
                    help="USD-per-EUR daily CSV; required with --crypto")
    ap.add_argument("--eur-btc-rates",
                    help="EUR-per-BTC CoinGecko JSON ([ms_epoch, rate] "
                         "pairs); BTC<->alt swaps are left out without it")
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

    if not args.nordnet and not args.crypto:
        ap.error("nothing to do: give --nordnet and/or --crypto")
    if args.crypto and not args.eur_usd_rates:
        ap.error("--eur-usd-rates is required when --crypto is given")
    if args.min_crypto_eur < 0:
        ap.error("--min-crypto-eur must be >= 0")
    for flag, path in (("--nordnet", args.nordnet),
                       ("--crypto", args.crypto),
                       ("--eur-usd-rates", args.eur_usd_rates),
                       ("--eur-btc-rates", args.eur_btc_rates),
                       ("--adjustments", args.adjustments)):
        if path and not os.path.exists(path):
            ap.error(f"{flag}: file not found: {path}")

    btc_rates: List[Tuple[int, float]] = []
    try:
        adj = load_adjustments(args.adjustments or DEFAULT_ADJUSTMENTS)
        if args.eur_btc_rates:
            btc_rates = load_eur_btc_rates(args.eur_btc_rates)
    except ValueError as exc:
        ap.error(str(exc))

    priced: List[PricedTrade] = []
    if args.nordnet:
        priced += _stock_priced(args, adj)
    if args.crypto:
        priced += _crypto_priced(args, btc_rates)
    received = received_trades(adj)
    priced += received
    for line in adjustment_summary(priced, adj, received):
        print(line)
    priced = apply_adjustments(priced, adj)
    buckets = aggregate(priced)
    report_overflow(buckets)
    pine = generate_pine(buckets)
    with open(args.output, "w", encoding="utf-8") as f:
        f.write(pine)

    n_days = sum(len(d) for d in buckets.values())
    print(f"\nWrote {args.output}: {len(buckets)} chart symbol(s), "
          f"{n_days} candle-day bucket(s).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
