"""Tests for pinefy.py — Nordnet trades -> TradingView Pine v6 markers."""
import io
import json
import os
import sys
import tempfile

import pytest

import pinefy


# --- CSV parsing -----------------------------------------------------------

HEADER = "\t".join([
    "Id", "Kirjauspäivä", "Kauppapäivä", "Maksupäivä", "Salkku",
    "Tapahtumatyyppi", "Arvopaperi", "ISIN", "Määrä", "Kurssi", "Korko",
    "Kokonaiskulut", "Valuutta", "Summa", "Tapahtumateksti",
])


def _row(**over: str) -> str:
    cells = {
        "Id": "1", "Kirjauspäivä": "2026-01-02", "Kauppapäivä": "2026-01-02",
        "Maksupäivä": "2026-01-04", "Salkku": "1", "Tapahtumatyyppi": "OSTO",
        "Arvopaperi": "Reaktor Group", "ISIN": "FI4000603105", "Määrä": "1000",
        "Kurssi": "7,74", "Korko": "0", "Kokonaiskulut": "5,42",
        "Valuutta": "EUR", "Summa": "7734,58", "Tapahtumateksti": "",
    }
    cells.update(over)
    order = HEADER.split("\t")
    return "\t".join(cells[c] for c in order)


def _csv(*rows: str) -> str:
    return "\r\n".join([HEADER, *rows]) + "\r\n"


def _write_utf16(text: str) -> str:
    fd, path = tempfile.mkstemp(suffix=".csv")
    with os.fdopen(fd, "wb") as f:
        f.write(text.encode("utf-16"))
    return path


def test_read_trades_parses_buy() -> None:
    path = _write_utf16(_csv(_row()))
    trades = pinefy.read_trades(path)
    os.unlink(path)
    assert len(trades) == 1
    t = trades[0]
    assert t.isin == "FI4000603105"
    assert t.side == "OSTO"
    assert t.is_buy is True
    assert t.qty == 1000.0
    assert t.price == 7.74
    assert t.ymd == 20260102
    assert t.name == "Reaktor Group"


def test_read_trades_comma_decimals_and_sell() -> None:
    path = _write_utf16(_csv(
        _row(Tapahtumatyyppi="MYYNTI", Määrä="944", Kurssi="7,6054"),
    ))
    trades = pinefy.read_trades(path)
    os.unlink(path)
    assert trades[0].is_buy is False
    assert trades[0].qty == 944.0
    assert abs(trades[0].price - 7.6054) < 1e-9


def test_read_trades_ignores_non_trade_rows() -> None:
    path = _write_utf16(_csv(
        _row(Tapahtumatyyppi="OSINKO"),
        _row(Tapahtumatyyppi="NOSTO", ISIN=""),
        _row(Tapahtumatyyppi="TALLETUS"),
        _row(Tapahtumatyyppi="OSTO"),
        _row(Tapahtumatyyppi="MYYNTI"),
    ))
    trades = pinefy.read_trades(path)
    os.unlink(path)
    assert {t.side for t in trades} == {"OSTO", "MYYNTI"}
    assert len(trades) == 2


def test_read_trades_skips_rows_without_isin() -> None:
    path = _write_utf16(_csv(_row(ISIN="")))
    trades = pinefy.read_trades(path)
    os.unlink(path)
    assert trades == []


# --- ticker picker ---------------------------------------------------------

def _cand(exchange: str, symbol: str, currency: str = "EUR",
          found: bool = True) -> dict:
    return {"exchange": exchange, "symbol": symbol,
            "currency_code": currency, "found_by_isin": found}


def test_pick_prefers_xetra_over_nasdaq() -> None:
    cands = [_cand("NASDAQ", "NVDA", "USD"), _cand("XETR", "NVD")]
    assert pinefy.pick_ticker(cands) == "XETR:NVD"


def test_pick_uses_omxhex_when_no_xetra() -> None:
    # Reaktor: Frankfurt floor first, Helsinki second -> Helsinki wins.
    cands = [_cand("FWB", "32C"), _cand("OMXHEX", "REAKTOR")]
    assert pinefy.pick_ticker(cands) == "OMXHEX:REAKTOR"


def test_pick_full_priority_order() -> None:
    cands = [_cand("CBOE", "A"), _cand("NASDAQ", "B"), _cand("NYSE", "C")]
    assert pinefy.pick_ticker(cands) == "NASDAQ:B"


def test_pick_us_isin_prefers_us_exchange_over_xetra() -> None:
    cands = [_cand("XETR", "CCC3"), _cand("NYSE", "KO", "USD")]
    assert pinefy.pick_ticker(cands, "US1912161007") == "NYSE:KO"


def test_pick_us_isin_prefers_nasdaq_over_nyse() -> None:
    cands = [_cand("NYSE", "A", "USD"), _cand("NASDAQ", "B", "USD")]
    assert pinefy.pick_ticker(cands, "US30303M1027") == "NASDAQ:B"


def test_pick_us_isin_falls_back_to_xetra() -> None:
    cands = [_cand("FWB", "A"), _cand("XETR", "B")]
    assert pinefy.pick_ticker(cands, "US30303M1027") == "XETR:B"


def test_pick_non_us_isin_prefers_xetra() -> None:
    cands = [_cand("NASDAQ", "A", "USD"), _cand("XETR", "B")]
    assert pinefy.pick_ticker(cands, "IE00B3YLTY66") == "XETR:B"


def test_cross_currency_expects_usd_for_us_isin() -> None:
    res = pinefy.Resolution()
    pinefy._record_currency(res, "US30303M1027", "NASDAQ:META", "USD")
    pinefy._record_currency(res, "IE00B3YLTY66", "XETR:SPYI", "EUR")
    assert res.cross_currency == []
    pinefy._record_currency(res, "US30303M1027", "XETR:FB2A", "EUR")
    pinefy._record_currency(res, "IE00B3YLTY66", "LSE:SPYI", "USD")
    assert [r[1] for r in res.cross_currency] == ["XETR:FB2A", "LSE:SPYI"]


def test_pick_falls_back_to_first_when_no_priority_match() -> None:
    cands = [_cand("LSE", "EIMI", "USD"), _cand("Euronext Amsterdam", "EMIM")]
    assert pinefy.pick_ticker(cands) == "LSE:EIMI"


def test_pick_empty_returns_none() -> None:
    assert pinefy.pick_ticker([]) is None


def test_pick_ignores_non_isin_matches_when_flag_present() -> None:
    cands = [_cand("XETR", "WRONG", found=False), _cand("OMXHEX", "RIGHT")]
    assert pinefy.pick_ticker(cands) == "OMXHEX:RIGHT"


# --- aggregation -----------------------------------------------------------

def _t(isin: str, side: str, qty: float, price: float, ymd: int) -> "pinefy.Trade":
    return pinefy.Trade(isin=isin, name="X", side=side,
                        is_buy=(side == "OSTO"), qty=qty, price=price, ymd=ymd)


def _priced(ticker: str, ymd: int, is_buy: bool, qty: float,
            price: float) -> "pinefy.PricedTrade":
    return pinefy.PricedTrade(ticker=ticker, ymd=ymd, is_buy=is_buy,
                              qty=qty, price=price)


def test_stock_priced_trades_maps_ticker_and_drops_unmapped() -> None:
    trades = [_t("FI1", "OSTO", 10, 5.0, 20260101),
              _t("NOPE", "OSTO", 1, 1.0, 20260101)]
    priced = pinefy.stock_priced_trades(trades, {"FI1": "OMXHEX:AAA"})
    assert len(priced) == 1
    assert priced[0].ticker == "OMXHEX:AAA"
    assert priced[0].qty == 10 and priced[0].price == 5.0


def test_aggregate_vwap_multiple_buys_same_day() -> None:
    priced = [
        _priced("OMXHEX:AAA", 20260102, True, 1000, 7.0),
        _priced("OMXHEX:AAA", 20260102, True, 3000, 8.0),
    ]
    day = pinefy.aggregate(priced)["OMXHEX:AAA"][20260102]
    assert day.buy_qty == 4000.0
    # VWAP = (1000*7 + 3000*8) / 4000 = 7.75
    assert abs(day.buy_pv / day.buy_qty - 7.75) < 1e-9
    assert day.sell_qty == 0.0


def test_aggregate_separates_sides_same_day() -> None:
    priced = [
        _priced("X:Y", 20260105, True, 100, 10.0),
        _priced("X:Y", 20260105, False, 50, 12.0),
    ]
    day = pinefy.aggregate(priced)["X:Y"][20260105]
    assert day.buy_qty == 100.0 and day.sell_qty == 50.0
    assert abs(day.sell_pv / day.sell_qty - 12.0) < 1e-9


def test_aggregate_empty() -> None:
    assert pinefy.aggregate([]) == {}


# --- FIFO matching ---------------------------------------------------------

def _pairs(*trades: tuple) -> list:
    """FIFO pairs of (ymd, is_buy, qty) trades on one ticker."""
    buckets = pinefy.aggregate(
        [_priced("X", ymd, is_buy, qty, 1.0) for ymd, is_buy, qty in trades])
    return pinefy.fifo_pairs(buckets["X"])


def test_fifo_sell_consumes_oldest_buys_first() -> None:
    assert _pairs((1, True, 10), (2, True, 10), (3, True, 10),
                  (4, False, 15)) == [(1, 4), (2, 4)]


def test_fifo_buy_is_split_over_several_sells() -> None:
    assert _pairs((1, True, 10), (2, False, 4), (3, True, 5),
                  (4, False, 8)) == [(1, 2), (1, 4), (3, 4)]


def test_fifo_exactly_consumed_buy_is_not_reused() -> None:
    # 0.1 + 0.2 != 0.3 in floats; the residue must not create a match.
    assert _pairs((1, True, 0.1), (2, True, 0.2), (3, False, 0.3),
                  (4, True, 1), (5, False, 1)) == [(1, 3), (2, 3), (4, 5)]


def test_fifo_same_day_buy_and_sell() -> None:
    assert _pairs((1, False, 5), (1, True, 5)) == [(1, 1)]


def test_fifo_oversold_quantity_does_not_match_later_buys() -> None:
    assert _pairs((1, True, 5), (2, False, 8), (3, True, 5),
                  (4, False, 5)) == [(1, 2), (3, 4)]


def test_fifo_without_sells_is_empty() -> None:
    assert _pairs((1, True, 5)) == []


# --- pine generation -------------------------------------------------------

def _sample_buckets() -> dict:
    priced = [
        _priced("OMXHEX:REAKTOR", 20260102, True, 1000, 7.0),
        _priced("OMXHEX:REAKTOR", 20260103, False, 500, 9.0),
    ]
    return pinefy.aggregate(priced)


def test_generate_pine_header_and_guards() -> None:
    src = pinefy.generate_pine(_sample_buckets())
    assert "//@version=6" in src
    assert "indicator(" in src and "overlay=true" in src
    assert "max_lines_count" in src and "max_labels_count" in src
    assert 'syminfo.ticker == "REAKTOR"' in src


def test_generate_pine_embeds_data_as_strings() -> None:
    # Data is embedded as split strings, not array.from literals, to stay under
    # Pine's per-branch bytecode limit (CE10205).
    src = pinefy.generate_pine(_sample_buckets())
    assert ":= array.from(" not in src
    assert '_toInts("20260102,20260103")' in src
    assert "_toFloats(" in src
    assert "line.new" in src and "label.new" in src


def test_generate_pine_marker_is_centered_and_tunable() -> None:
    src = pinefy.generate_pine(_sample_buckets())
    # bar_time placement (bar_index placement fails far back: RE10026),
    # using recorded bar times so the line stays centered on the candle
    assert "xloc=xloc.bar_time" in src and "xloc=xloc.bar_index" not in src
    assert "array.push(barTimes, time)" in src
    assert "ob - markerBars" in src and "ob + markerBars" in src
    # tunable width via integer input
    assert "input.int(" in src and "markerBars" in src


def test_generate_pine_merges_per_period() -> None:
    src = pinefy.generate_pine(_sample_buckets())
    # period-aware merging: intraday -> first candle of day; weekly/monthly ->
    # the whole candle; boundaries recorded from real bar times.
    assert "timeframe.isintraday" in src
    assert "periodYmd" in src and "periodFirst" in src and "periodLast" in src
    # marker placed on the middle bar of the period
    assert "(fb + lb) / 2" in src
    assert "map.new<int, float>()" in src
    assert "drawMarker(" in src


def test_generate_pine_has_both_colors() -> None:
    src = pinefy.generate_pine(_sample_buckets())
    assert "color.green" in src or "#" in src
    assert "color.red" in src or "#" in src


def test_generate_pine_connects_sells_to_buys() -> None:
    src = pinefy.generate_pine(_sample_buckets())
    # indices into gYmd
    assert 'gPairBuy := _toInts("0")' in src
    assert 'gPairSell := _toInts("1")' in src
    assert "color=color.yellow" in src
    # connectors are drawn first, so the line limit removes them first
    assert src.index("  drawConnector(bb") < src.index("  drawMarker(ob")


@pytest.mark.parametrize("ticker", ["KRAKEN:BTCEUR", "BINANCE:ETHUSDT"])
def test_generate_pine_does_not_connect_crypto(ticker) -> None:
    src = pinefy.generate_pine(pinefy.aggregate([
        _priced(ticker, 20260102, True, 1, 7.0),
        _priced(ticker, 20260103, False, 1, 9.0)]))
    assert '_toInts("20260102,20260103")' in src
    assert "gPairBuy := array.new<int>()" in src
    assert "gPairSell := array.new<int>()" in src


def test_generate_pine_without_sells_has_no_pairs() -> None:
    src = pinefy.generate_pine(
        pinefy.aggregate([_priced("X:Y", 20260102, True, 1, 7.0)]))
    assert "gPairBuy := array.new<int>()" in src


def test_generate_pine_empty_is_valid_stub() -> None:
    src = pinefy.generate_pine({})
    assert "//@version=6" in src
    assert "indicator(" in src


# --- cache round trip ------------------------------------------------------

def test_cache_round_trip() -> None:
    fd, path = tempfile.mkstemp(suffix=".json")
    os.close(fd)
    pinefy.save_cache(path, {"FI1": "OMXHEX:REAKTOR", "US1": None})
    loaded = pinefy.load_cache(path)
    os.unlink(path)
    assert loaded["FI1"] == "OMXHEX:REAKTOR"
    assert loaded["US1"] is None


def test_load_cache_missing_file_returns_empty() -> None:
    assert pinefy.load_cache("/nonexistent/definitely/missing.json") == {}


# --- CLI argument validation -----------------------------------------------

def _expect_exit(argv: list) -> None:
    try:
        pinefy.main(argv)
    except SystemExit as e:
        assert e.code not in (0, None)
        return
    raise AssertionError("expected SystemExit")


def test_cli_requires_at_least_one_source() -> None:
    _expect_exit([])


def test_cli_requires_rates_when_crypto_given() -> None:
    _expect_exit(["--crypto", "some.csv"])


def test_cli_errors_on_missing_given_file() -> None:
    _expect_exit(["--nordnet", "/nonexistent/definitely/missing.csv"])


# --- crypto: rate lookup ---------------------------------------------------

def _rates() -> list:
    # (ymd, usd_per_eur), date-sorted
    return [(20260612, 1.10), (20260615, 1.20), (20260616, 1.25)]


def test_rate_asof_exact_and_carry_back() -> None:
    r = _rates()
    assert pinefy.rate_asof(r, 20260615) == 1.20      # exact
    assert pinefy.rate_asof(r, 20260614) == 1.10      # Sun -> prior Fri
    assert pinefy.rate_asof(r, 20260612) == 1.10


def test_rate_asof_after_last_carries_forward() -> None:
    assert pinefy.rate_asof(_rates(), 20270101) == 1.25


def test_rate_asof_before_first_is_none() -> None:
    assert pinefy.rate_asof(_rates(), 20200101) is None


def test_load_rates_parses_us_dates() -> None:
    fd, path = tempfile.mkstemp(suffix=".csv")
    with os.fdopen(fd, "w", encoding="utf-8-sig") as f:
        f.write('"Date","Value"\n"06/15/2026",1.2\n"06/12/2026",1.1\n')
    rates = pinefy.load_rates(path)
    os.unlink(path)
    assert rates == [(20260612, 1.1), (20260615, 1.2)]  # sorted ascending


# --- crypto: parsing -------------------------------------------------------

CRYPTO_HEADER = ",".join([
    "transaktion #", "aika (UTC)", "tyyppi", "maksettu", "valuutta (maksettu)",
    "vastaanotettu", "valuutta (vastaanotettu)", "kulu", "valuutta (kulu)",
    "lähdelompakko", "kohdelompakko", "vaihtorahalompakko",
    "lohkoketjun transaktio-id", "kuvaus",
])


def _crow(t: str, paid: str, pc: str, recv: str, rc: str,
          when: str = "2026-06-15 08:00:00+00:00", desc: str = "desc") -> str:
    cells = ["1", when, t, paid, pc, recv, rc, "0", "EUR",
             "null", "null", "", "", desc]
    return ",".join(cells)


def _crypto_csv(*rows: str) -> str:
    fd, path = tempfile.mkstemp(suffix=".csv")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("\n".join([CRYPTO_HEADER, *rows]) + "\n")
    return path


def test_parse_crypto_buy() -> None:
    path = _crypto_csv(_crow("CONVERSION", "225.0", "EUR", "1.05", "BTC"))
    trades = pinefy.parse_crypto_trades(path)
    os.unlink(path)
    assert len(trades) == 1
    c = trades[0]
    assert c.coin == "BTC" and c.is_buy is True
    assert c.qty == 1.05
    assert abs(c.eur_price - 225.0 / 1.05) < 1e-9
    assert c.ymd == 20260615


def test_parse_crypto_includes_siirtokulu_rows() -> None:
    """Transfer fees are no longer special-cased on their description; the
    EUR-value threshold removes them along with every other dust row."""
    path = _crypto_csv(
        _crow("CONVERSION", "0.0005", "BTC", "0.12", "EUR",
              desc="Eka Kraken-osto talteen (siirtokulu)"),
        _crow("CONVERSION", "100.0", "EUR", "1.0", "SOL", desc="Kraken vaihto"),
    )
    trades = pinefy.parse_crypto_trades(path)
    os.unlink(path)
    assert [t.coin for t in trades] == ["BTC", "SOL"]


def test_parse_crypto_records_eur_value_and_minute() -> None:
    path = _crypto_csv(_crow("CONVERSION", "2.0", "ETH", "5000.0", "EUR",
                             when="2026-06-15 08:03:47+00:00"))
    trades = pinefy.parse_crypto_trades(path)
    os.unlink(path)
    assert trades[0].eur_value == 5000.0
    assert trades[0].minute == "2026-06-15 08:03"


def test_parse_crypto_sell() -> None:
    path = _crypto_csv(_crow("CONVERSION", "2.0", "ETH", "5000.0", "EUR"))
    trades = pinefy.parse_crypto_trades(path)
    os.unlink(path)
    assert trades[0].coin == "ETH" and trades[0].is_buy is False
    assert trades[0].qty == 2.0
    assert trades[0].eur_price == 2500.0


def test_parse_crypto_filters_non_eur_and_non_conversion_and_coin() -> None:
    path = _crypto_csv(
        _crow("CONVERSION", "1.0", "BTC", "20.0", "ETH"),   # crypto<->crypto
        _crow("CONVERSION", "100.0", "EUR", "50.0", "ADA"),  # unsupported coin
        _crow("MINING_INCOME", "0", "EUR", "0.1", "BTC"),    # not a conversion
        _crow("CONVERSION", "10.0", "USDT", "9.0", "EUR"),   # USDT not crypto
        _crow("CONVERSION", "100.0", "EUR", "1.0", "SOL"),   # kept
    )
    trades = pinefy.parse_crypto_trades(path)
    os.unlink(path)
    assert [t.coin for t in trades] == ["SOL"]


def test_parse_crypto_keeps_dust() -> None:
    path = _crypto_csv(_crow("CONVERSION", "0.0005", "BTC", "0.12", "EUR"))
    trades = pinefy.parse_crypto_trades(path)
    os.unlink(path)
    assert len(trades) == 1 and trades[0].qty == 0.0005


# --- crypto: bundling into orders ------------------------------------------

def _ct(eur: float, qty: float, *, coin: str = "BTC", is_buy: bool = False,
        minute: str = "2026-06-15 08:03", ymd: int = 20260615
        ) -> "pinefy.CryptoTrade":
    return pinefy.CryptoTrade(coin=coin, ymd=ymd, is_buy=is_buy, qty=qty,
                              eur_price=eur / qty, eur_value=eur,
                              minute=minute)


def test_bundle_merges_same_minute_coin_and_side() -> None:
    bundles = pinefy.bundle_crypto_trades([_ct(6.0, 0.0001), _ct(6.0, 0.0002)])
    assert len(bundles) == 1
    assert bundles[0].eur_value == 12.0
    assert abs(bundles[0].qty - 0.0003) < 1e-12


def test_bundle_prices_the_order_at_its_vwap() -> None:
    # 10 EUR for 1 coin + 30 EUR for 1 coin -> 40 EUR for 2 coins = 20/coin.
    bundles = pinefy.bundle_crypto_trades([_ct(10.0, 1.0), _ct(30.0, 1.0)])
    assert bundles[0].eur_price == 20.0


def test_bundle_keeps_opposite_sides_apart() -> None:
    bundles = pinefy.bundle_crypto_trades([_ct(6.0, 1.0, is_buy=True),
                                           _ct(6.0, 1.0, is_buy=False)])
    assert len(bundles) == 2


def test_bundle_keeps_different_minutes_and_coins_apart() -> None:
    bundles = pinefy.bundle_crypto_trades([
        _ct(6.0, 1.0, minute="2026-06-15 08:03"),
        _ct(6.0, 1.0, minute="2026-06-15 08:04"),
        _ct(6.0, 1.0, coin="ETH"),
    ])
    assert len(bundles) == 3


# --- crypto: dust threshold ------------------------------------------------

def test_drop_dust_removes_bundles_below_threshold() -> None:
    kept, dropped = pinefy.drop_crypto_dust([_ct(9.99, 1.0), _ct(50.0, 1.0)],
                                            20.0)
    assert dropped == 1
    assert [t.eur_value for t in kept] == [50.0]


def test_drop_dust_keeps_a_bundle_exactly_at_the_threshold() -> None:
    kept, dropped = pinefy.drop_crypto_dust([_ct(20.0, 1.0)], 20.0)
    assert dropped == 0 and len(kept) == 1


def test_drop_dust_removes_small_buys_as_well_as_sells() -> None:
    kept, dropped = pinefy.drop_crypto_dust([_ct(1.0, 1.0, is_buy=True),
                                             _ct(1.0, 1.0, is_buy=False)], 20.0)
    assert dropped == 2 and kept == []


def test_drop_dust_disabled_by_zero_threshold() -> None:
    trades = [_ct(0.01, 1.0)]
    kept, dropped = pinefy.drop_crypto_dust(trades, 0.0)
    assert dropped == 0 and kept == trades


def _rates_csv() -> str:
    fd, path = tempfile.mkstemp(suffix=".csv")
    with os.fdopen(fd, "w", encoding="utf-8-sig") as f:
        f.write('"Date","Value"\n"06/15/2026",1.2\n')
    return path


def test_default_crypto_threshold_is_100_eur() -> None:
    """Pins the shipped default on its own, so the end-to-end test below can
    pass an explicit threshold and stay readable when the default moves."""
    assert pinefy.DEFAULT_MIN_CRYPTO_EUR == 100.0


def test_cli_uses_the_default_threshold_when_flag_omitted(capsys) -> None:
    crypto = _crypto_csv(_crow("CONVERSION", "0.0002", "BTC", "50.0", "EUR"))
    rates = _rates_csv()
    fd, out = tempfile.mkstemp(suffix=".pine")
    os.close(fd)
    try:
        assert pinefy.main(["--crypto", crypto, "--rates", rates,
                            "--output", out]) == 0
        captured = capsys.readouterr()
    finally:
        for path in (crypto, rates, out):
            os.unlink(path)
    assert "dropped 1 order(s) under 100.00 EUR" in captured.out


def test_cli_bundles_by_minute_then_drops_dust(capsys) -> None:
    """End to end: three fills of one order survive together, a lone dust
    sell does not."""
    crypto = _crypto_csv(
        # One 24 EUR order, booked as three fills seconds apart -> kept.
        _crow("CONVERSION", "0.0001", "BTC", "8.0", "EUR",
              when="2026-06-15 08:03:01+00:00"),
        _crow("CONVERSION", "0.0001", "BTC", "8.0", "EUR",
              when="2026-06-15 08:03:29+00:00"),
        _crow("CONVERSION", "0.0001", "BTC", "8.0", "EUR",
              when="2026-06-15 08:03:58+00:00"),
        # A standalone inactivity fee -> dropped.
        _crow("CONVERSION", "0.00012", "BTC", "3.67", "EUR",
              when="2026-06-15 14:29:39+00:00", desc="HitBTC inactivity fee"),
    )
    rates = _rates_csv()
    fd, out = tempfile.mkstemp(suffix=".pine")
    os.close(fd)
    try:
        assert pinefy.main(["--crypto", crypto, "--rates", rates,
                            "--min-crypto-eur", "20", "--output", out]) == 0
        captured = capsys.readouterr()
    finally:
        for path in (crypto, rates, out):
            os.unlink(path)
    assert "4 EUR<->crypto trade(s)" in captured.out
    assert "bundled into 2 order(s)" in captured.out
    assert "dropped 1 order(s) under 20.00 EUR" in captured.out


def test_cli_min_crypto_eur_zero_keeps_everything(capsys) -> None:
    crypto = _crypto_csv(
        _crow("CONVERSION", "0.00012", "BTC", "3.67", "EUR",
              when="2026-06-15 14:29:39+00:00"))
    rates = _rates_csv()
    fd, out = tempfile.mkstemp(suffix=".pine")
    os.close(fd)
    try:
        assert pinefy.main(["--crypto", crypto, "--rates", rates,
                            "--min-crypto-eur", "0", "--output", out]) == 0
        captured = capsys.readouterr()
    finally:
        for path in (crypto, rates, out):
            os.unlink(path)
    assert "dropped" not in captured.out


def test_cli_rejects_negative_min_crypto_eur(capsys) -> None:
    _expect_exit(["--crypto", "x.csv", "--rates", "y.csv",
                  "--min-crypto-eur", "-1"])
    # Assert on the message, so this cannot pass merely because argparse
    # rejected an unrecognised flag.
    assert "--min-crypto-eur must be >= 0" in capsys.readouterr().err


def test_bundling_rescues_slices_of_one_larger_order() -> None:
    """Three fills of one order clear the threshold together, though each
    would be dropped on its own."""
    slices = [_ct(8.0, 1.0), _ct(8.0, 1.0), _ct(8.0, 1.0)]
    kept, dropped = pinefy.drop_crypto_dust(
        pinefy.bundle_crypto_trades(slices), 20.0)
    assert dropped == 0
    assert [t.eur_value for t in kept] == [24.0]


# --- crypto: two-ticker fan-out --------------------------------------------

def test_crypto_priced_trades_fans_out_to_eur_and_usdt() -> None:
    c = pinefy.CryptoTrade(coin="BTC", ymd=20260615, is_buy=True,
                           qty=1.0, eur_price=100000.0, eur_value=100000.0,
                           minute="2026-06-15 08:00")
    priced = pinefy.crypto_priced_trades([c], _rates())
    by = {p.ticker: p for p in priced}
    assert by["KRAKEN:BTCEUR"].price == 100000.0
    # USDT price = EUR price * rate(20260615)=1.20
    assert by["BINANCE:BTCUSDT"].price == 120000.0
    assert by["KRAKEN:BTCEUR"].qty == 1.0 and by["KRAKEN:BTCEUR"].is_buy


def test_crypto_priced_trades_skips_usdt_without_rate() -> None:
    c = pinefy.CryptoTrade(coin="ETH", ymd=20200101, is_buy=False,
                           qty=2.0, eur_price=1000.0, eur_value=2000.0,
                           minute="2020-01-01 00:00")
    priced = pinefy.crypto_priced_trades([c], _rates())
    assert [p.ticker for p in priced] == ["KRAKEN:ETHEUR"]


def test_generate_pine_includes_crypto_guards_and_format() -> None:
    priced = [
        _priced("KRAKEN:BTCEUR", 20260615, False, 1.05, 60000.0),
        _priced("BINANCE:BTCUSDT", 20260615, False, 1.05, 66000.0),
    ]
    src = pinefy.generate_pine(pinefy.aggregate(priced))
    assert 'syminfo.ticker == "BTCEUR"' in src
    assert 'syminfo.ticker == "BTCUSDT"' in src
    # the USDT markers show on the Coinbase USD chart too, via the same guard
    assert ('if barstate.isfirst and (syminfo.ticker == "BTCUSDT" or '
            'syminfo.ticker == "BTCUSD")') in src
    assert src.count('gYmd := _toInts') == 2
    # adaptive decimal formatting for the volume label
    assert 'str.tostring(qty, "#.####")' in src


# --- adjustments: loading --------------------------------------------------

def _write_adj(obj: object) -> str:
    fd, path = tempfile.mkstemp(suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(obj, f)
    return path


def _adj_error(obj: object) -> str:
    """Load a bad adjustments file; return the error message it raised."""
    path = _write_adj(obj)
    try:
        pinefy.load_adjustments(path)
    except ValueError as exc:
        return str(exc)
    finally:
        os.unlink(path)
    raise AssertionError("expected ValueError")


def test_load_adjustments_factors_default_to_one() -> None:
    path = _write_adj({"XETR:TKA": [{"date": "2025-10-20"}]})
    adj = pinefy.load_adjustments(path)
    os.unlink(path)
    e = adj["XETR:TKA"][0]
    assert e.ymd == 20251020
    assert e.price == 1.0 and e.qty == 1.0
    assert e.gives is None and e.note == ""


def test_load_adjustments_full_entry() -> None:
    path = _write_adj({"XETR:TKA": [{
        "date": "2025-10-20", "price": 0.65,
        "gives": {"ticker": "XETR:TKMS", "qty": 6.7, "cost": 52.71},
        "note": "SPIN OFF TKA -> TKMS 20:1",
    }]})
    adj = pinefy.load_adjustments(path)
    os.unlink(path)
    e = adj["XETR:TKA"][0]
    assert e.price == 0.65 and e.qty == 1.0
    assert e.note == "SPIN OFF TKA -> TKMS 20:1"
    assert e.gives is not None
    assert e.gives.ticker == "XETR:TKMS"
    assert e.gives.qty == 6.7 and e.gives.cost == 52.71


def test_load_adjustments_split_sets_both_factors() -> None:
    path = _write_adj({"XETR:NVD": [
        {"date": "2024-06-10", "price": 0.1, "qty": 10},
    ]})
    adj = pinefy.load_adjustments(path)
    os.unlink(path)
    assert adj["XETR:NVD"][0].price == 0.1
    assert adj["XETR:NVD"][0].qty == 10.0


def test_load_adjustments_missing_file_returns_empty() -> None:
    assert pinefy.load_adjustments("/nonexistent/definitely/missing.json") == {}


def test_load_adjustments_zero_cost_is_allowed() -> None:
    path = _write_adj({"A:B": [{
        "date": "2025-01-02",
        "gives": {"ticker": "C:D", "qty": 1.0, "cost": 0},
    }]})
    adj = pinefy.load_adjustments(path)
    os.unlink(path)
    assert adj["A:B"][0].gives is not None
    assert adj["A:B"][0].gives.cost == 0.0


def test_load_adjustments_rejects_bad_date() -> None:
    assert "date" in _adj_error({"A:B": [{"date": "20-10-2025"}]})
    assert "date" in _adj_error({"A:B": [{"date": "2025-13-01"}]})
    assert "date" in _adj_error({"A:B": [{"date": "2025-1-5"}]})
    assert "date" in _adj_error({"A:B": [{}]})


def test_load_adjustments_rejects_non_positive_factors() -> None:
    assert "price" in _adj_error({"A:B": [{"date": "2025-01-02", "price": 0}]})
    assert "qty" in _adj_error({"A:B": [{"date": "2025-01-02", "qty": -1}]})


def test_load_adjustments_rejects_unknown_fields() -> None:
    msg = _adj_error({"A:B": [{"date": "2025-01-02", "prcie": 0.5}]})
    assert "prcie" in msg
    msg = _adj_error({"A:B": [{
        "date": "2025-01-02",
        "gives": {"ticker": "C:D", "qty": 1, "cost": 1, "extra": 2},
    }]})
    assert "extra" in msg


def test_load_adjustments_rejects_bad_gives() -> None:
    assert "ticker" in _adj_error({"A:B": [{
        "date": "2025-01-02", "gives": {"qty": 1, "cost": 1}}]})
    assert "cost" in _adj_error({"A:B": [{
        "date": "2025-01-02",
        "gives": {"ticker": "C:D", "qty": 1, "cost": -1}}]})


def test_load_adjustments_rejects_null_gives_ticker() -> None:
    # A null hand-edit must not silently become the string "None".
    msg = _adj_error({"A:B": [{
        "date": "2025-01-02",
        "gives": {"ticker": None, "qty": 1, "cost": 1}}]})
    assert "ticker" in msg


def test_load_adjustments_rejects_non_string_note() -> None:
    msg = _adj_error({"A:B": [{"date": "2025-01-02", "note": 5}]})
    assert "note" in msg


def test_load_adjustments_rejects_malformed_json() -> None:
    fd, path = tempfile.mkstemp(suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("{not json")
    try:
        pinefy.load_adjustments(path)
        raise AssertionError("expected ValueError")
    except ValueError as exc:
        assert "JSON" in str(exc)
    finally:
        os.unlink(path)


def test_load_adjustments_rejects_wrong_shapes() -> None:
    assert "object" in _adj_error(["not", "a", "dict"])
    assert "list" in _adj_error({"A:B": {"date": "2025-01-02"}})


# --- adjustments: application ----------------------------------------------

def _adj(ymd: int, price: float = 1.0, qty: float = 1.0,
         gives: "pinefy.Gives | None" = None) -> "pinefy.Adjustment":
    return pinefy.Adjustment(ymd=ymd, price=price, qty=qty, gives=gives)


def test_apply_scales_trades_before_the_ex_date() -> None:
    adj = {"XETR:TKA": [_adj(20251020, price=0.65)]}
    priced = [_priced("XETR:TKA", 20250226, True, 134, 7.53)]
    out = pinefy.apply_adjustments(priced, adj)
    assert abs(out[0].price - 7.53 * 0.65) < 1e-9
    assert out[0].qty == 134.0          # spin-off leaves the share count alone
    assert out[0].ymd == 20250226 and out[0].is_buy is True


def test_apply_leaves_the_ex_date_and_later_alone() -> None:
    adj = {"X:Y": [_adj(20251020, price=0.5)]}
    priced = [_priced("X:Y", 20251020, True, 1, 100.0),   # on the ex-date
              _priced("X:Y", 20251021, True, 1, 100.0)]   # after it
    out = pinefy.apply_adjustments(priced, adj)
    assert [p.price for p in out] == [100.0, 100.0]


def test_apply_scales_quantity_for_a_split() -> None:
    adj = {"XETR:NVD": [_adj(20240610, price=0.1, qty=10)]}
    priced = [_priced("XETR:NVD", 20240223, True, 2, 807.86)]
    out = pinefy.apply_adjustments(priced, adj)
    assert abs(out[0].price - 80.786) < 1e-9
    assert abs(out[0].qty - 20.0) < 1e-9
    # price x qty is preserved: still the cash actually spent
    assert abs(out[0].price * out[0].qty - 807.86 * 2) < 1e-6


def test_apply_compounds_events_regardless_of_order() -> None:
    early = _adj(20240610, price=0.1, qty=10)
    late = _adj(20250101, price=0.5, qty=2)
    trade = [_priced("X:Y", 20240101, True, 3, 100.0)]
    forward = pinefy.apply_adjustments(trade, {"X:Y": [early, late]})
    reverse = pinefy.apply_adjustments(trade, {"X:Y": [late, early]})
    assert abs(forward[0].price - 5.0) < 1e-9
    assert abs(forward[0].qty - 60.0) < 1e-9
    assert reverse[0].price == forward[0].price
    assert reverse[0].qty == forward[0].qty


def test_apply_leaves_other_tickers_untouched() -> None:
    adj = {"X:Y": [_adj(20251020, price=0.5)]}
    priced = [_priced("A:B", 20250101, True, 10, 20.0)]
    out = pinefy.apply_adjustments(priced, adj)
    assert out[0].price == 20.0 and out[0].qty == 10.0


def test_apply_with_no_adjustments_is_identity() -> None:
    priced = [_priced("X:Y", 20250101, True, 10, 20.0)]
    assert pinefy.apply_adjustments(priced, {}) == priced


def test_received_trades_makes_a_buy_on_the_receiving_chart() -> None:
    gives = pinefy.Gives(ticker="XETR:TKMS", qty=6.7, cost=52.71)
    adj = {"XETR:TKA": [_adj(20251020, price=0.65, gives=gives)]}
    out = pinefy.received_trades(adj)
    assert len(out) == 1
    assert out[0].ticker == "XETR:TKMS"
    assert out[0].ymd == 20251020
    assert out[0].is_buy is True
    assert out[0].qty == 6.7 and out[0].price == 52.71


def test_received_trades_ignores_events_without_a_gives_leg() -> None:
    assert pinefy.received_trades({"X:Y": [_adj(20251020, price=0.5)]}) == []


def test_received_leg_is_not_scaled_by_its_own_event() -> None:
    gives = pinefy.Gives(ticker="XETR:TKMS", qty=6.7, cost=52.71)
    adj = {"XETR:TKA": [_adj(20251020, price=0.65, gives=gives)]}
    out = pinefy.apply_adjustments(pinefy.received_trades(adj), adj)
    assert out[0].price == 52.71 and out[0].qty == 6.7


def test_received_leg_is_scaled_by_a_later_event_on_its_own_chart() -> None:
    gives = pinefy.Gives(ticker="C:D", qty=10.0, cost=50.0)
    adj = {
        "A:B": [_adj(20250101, price=0.5, gives=gives)],
        "C:D": [_adj(20260101, price=0.25, qty=4)],   # later split on the child
    }
    out = pinefy.apply_adjustments(pinefy.received_trades(adj), adj)
    assert abs(out[0].price - 12.5) < 1e-9
    assert abs(out[0].qty - 40.0) < 1e-9


# --- corporate action rows -------------------------------------------------

def test_read_corporate_actions_collects_the_four_types() -> None:
    path = _write_utf16(_csv(
        _row(Tapahtumatyyppi="SPLIT AP JÄTTÖ", ISIN="US67066G1040",
             Kauppapäivä="2024-06-10", Arvopaperi="NVIDIA",
             Tapahtumateksti="Split 1 NVDA -> 10 NVDA"),
        _row(Tapahtumatyyppi="OSINKO AP JÄTTÖ", ISIN="DE000TKMS001",
             Kauppapäivä="2025-10-20", Arvopaperi="TKMS AG + Co KGaA",
             Tapahtumateksti="SPIN OFF TKA -> TKMS 20 : 1"),
        _row(Tapahtumatyyppi="RAHASTOANTI AP JÄTTÖ", ISIN="FI4000603105",
             Kauppapäivä="2026-06-01", Arvopaperi="Reaktor Group",
             Tapahtumateksti="REAKTOR BONUS ISSUE 1:15"),
    ))
    actions = pinefy.read_corporate_actions(path)
    os.unlink(path)
    assert {a.isin for a in actions} == {
        "US67066G1040", "DE000TKMS001", "FI4000603105"}
    by_isin = {a.isin: a for a in actions}
    assert by_isin["DE000TKMS001"].ymd == 20251020
    assert by_isin["DE000TKMS001"].name == "TKMS AG + Co KGaA"
    assert by_isin["DE000TKMS001"].text == "SPIN OFF TKA -> TKMS 20 : 1"


def test_read_corporate_actions_dedupes_the_paired_split_rows() -> None:
    # A split is booked twice: shares out, shares in. One event, one warning.
    path = _write_utf16(_csv(
        _row(Tapahtumatyyppi="SPLIT AP JÄTTÖ", ISIN="US88160R1014",
             Kauppapäivä="2022-08-25", Määrä="3",
             Tapahtumateksti="FORWARD SPLIT TSLA 1 -> 3"),
        _row(Tapahtumatyyppi="SPLIT AP OTTO", ISIN="US88160R1014",
             Kauppapäivä="2022-08-25", Määrä="1",
             Tapahtumateksti="FORWARD SPLIT TSLA 1 -> 3"),
    ))
    actions = pinefy.read_corporate_actions(path)
    os.unlink(path)
    assert len(actions) == 1
    assert actions[0].text == "FORWARD SPLIT TSLA 1 -> 3"


def test_read_corporate_actions_ignores_trades_and_cash_rows() -> None:
    path = _write_utf16(_csv(
        _row(Tapahtumatyyppi="OSTO"),
        _row(Tapahtumatyyppi="MYYNTI"),
        _row(Tapahtumatyyppi="OSINKO"),
        _row(Tapahtumatyyppi="TALLETUS"),
        _row(Tapahtumatyyppi="DESIM. ULOSKIRJ. KÄT",
             Tapahtumateksti="FRACTIONAL ADJUSTMENT"),
    ))
    actions = pinefy.read_corporate_actions(path)
    os.unlink(path)
    assert actions == []


def test_read_corporate_actions_keeps_same_isin_on_different_dates() -> None:
    path = _write_utf16(_csv(
        _row(Tapahtumatyyppi="SPLIT AP JÄTTÖ", Kauppapäivä="2022-08-25"),
        _row(Tapahtumatyyppi="SPLIT AP JÄTTÖ", Kauppapäivä="2024-06-10"),
    ))
    actions = pinefy.read_corporate_actions(path)
    os.unlink(path)
    assert sorted(a.ymd for a in actions) == [20220825, 20240610]


# --- corporate action warning ----------------------------------------------

def _action(isin: str, ymd: int, name: str = "Thing",
            text: str = "EVENT") -> "pinefy.CorporateAction":
    return pinefy.CorporateAction(isin=isin, ymd=ymd, name=name, text=text)


def _warn(actions: list, cache: dict, adj: dict) -> str:
    """Capture what report_unadjusted writes to stderr."""
    buf = io.StringIO()
    real, sys.stderr = sys.stderr, buf
    try:
        pinefy.report_unadjusted(actions, cache, adj)
    finally:
        sys.stderr = real
    return buf.getvalue()


def test_warns_about_an_unconfigured_action() -> None:
    out = _warn([_action("US67066G1040", 20240610,
                         text="Split 1 NVDA -> 10 NVDA")],
                {"US67066G1040": "XETR:NVD"}, {})
    assert "XETR:NVD" in out
    assert "2024-06-10" in out
    assert "Split 1 NVDA -> 10 NVDA" in out


def test_no_warning_when_the_ticker_itself_is_configured() -> None:
    adj = {"XETR:NVD": [pinefy.Adjustment(ymd=20240610, price=0.1, qty=10)]}
    out = _warn([_action("US67066G1040", 20240610)],
                {"US67066G1040": "XETR:NVD"}, adj)
    assert out == ""


def test_parent_gives_leg_acknowledges_the_child_row() -> None:
    # The spin-off is booked against TKMS, but the entry lives on TKA.
    gives = pinefy.Gives(ticker="XETR:TKMS", qty=6.7, cost=52.71)
    adj = {"XETR:TKA": [pinefy.Adjustment(ymd=20251020, price=0.65,
                                          gives=gives)]}
    out = _warn([_action("DE000TKMS001", 20251020)],
                {"DE000TKMS001": "XETR:TKMS"}, adj)
    assert out == ""


def test_empty_entry_acknowledges_without_adjusting() -> None:
    adj = {"XETR:TKMS": [pinefy.Adjustment(ymd=20251020)]}
    out = _warn([_action("DE000TKMS001", 20251020)],
                {"DE000TKMS001": "XETR:TKMS"}, adj)
    assert out == ""


def test_entry_on_a_different_date_does_not_acknowledge() -> None:
    adj = {"XETR:NVD": [pinefy.Adjustment(ymd=20210101, price=0.5)]}
    out = _warn([_action("US67066G1040", 20240610)],
                {"US67066G1040": "XETR:NVD"}, adj)
    assert "XETR:NVD" in out


def test_isin_known_to_have_no_listing_is_silent() -> None:
    out = _warn([_action("FI0008804463", 20240610)],
                {"FI0008804463": None}, {})
    assert out == ""


def test_isin_absent_from_the_cache_is_reported_by_isin_and_name() -> None:
    out = _warn([_action("US83444M1018", 20240329, name="Solventum")],
                {}, {})
    assert "US83444M1018" in out
    assert "Solventum" in out


def test_no_warning_block_when_everything_is_configured() -> None:
    assert _warn([], {}, {}) == ""


# --- adjustments: CLI wiring -----------------------------------------------

def test_unresolved_report_omits_untraded_corporate_action_isins(capsys) -> None:
    # Solventum never traded — it only appears via a spin-off row — so it
    # has nothing "omitted"; it must stay out of the Unresolved list while
    # still showing up in the corporate-action warning.
    nordnet = _write_utf16(_csv(
        _row(),
        _row(Tapahtumatyyppi="OSINKO AP JÄTTÖ", ISIN="US83444M1018",
             Kauppapäivä="2024-03-29", Arvopaperi="Solventum",
             Tapahtumateksti="SPIN OFF MMM -> SOLV"),
    ))
    cache = _write_adj({"FI4000603105": "OMXHEX:REAKTOR"})
    fd, out = tempfile.mkstemp(suffix=".pine")
    os.close(fd)
    try:
        assert pinefy.main(["--nordnet", nordnet, "--no-network",
                            "--cache", cache, "--output", out]) == 0
        captured = capsys.readouterr()
    finally:
        for path in (nordnet, cache, out):
            os.unlink(path)
    assert "US83444M1018" not in captured.out
    assert "US83444M1018" in captured.err
    assert "Solventum" in captured.err


def test_adjustment_summary_reports_counts_and_factors() -> None:
    adj = {
        "XETR:NVD": [pinefy.Adjustment(ymd=20240610, price=0.1, qty=10)],
        "XETR:TKA": [pinefy.Adjustment(ymd=20251020, price=0.65)],
    }
    priced = [
        _priced("XETR:NVD", 20240223, True, 2, 807.86),    # before -> counted
        _priced("XETR:NVD", 20250404, False, 17, 97.87),   # after -> not
        _priced("XETR:TKA", 20250226, True, 134, 7.53),    # before -> counted
    ]
    lines = pinefy.adjustment_summary(priced, adj, [])
    assert "Adjusted 1 trade(s) on XETR:NVD (x0.1 price, x10 qty)." in lines
    assert "Adjusted 1 trade(s) on XETR:TKA (x0.65 price)." in lines


def test_adjustment_summary_reports_received_legs() -> None:
    received = [_priced("XETR:TKMS", 20251020, True, 6.7, 52.71)]
    lines = pinefy.adjustment_summary(received, {}, received)
    assert "Added 1 trade(s) from corporate actions: XETR:TKMS." in lines


def test_adjustment_summary_is_silent_when_nothing_applies() -> None:
    adj = {"XETR:NVD": [pinefy.Adjustment(ymd=20240610, price=0.1)]}
    priced = [_priced("XETR:NVD", 20250404, False, 17, 97.87)]
    assert pinefy.adjustment_summary(priced, adj, []) == []


def test_adjustment_summary_ignores_an_acknowledgement_only_entry() -> None:
    # An event with no price/qty/gives is the documented "reviewed, nothing
    # to adjust" idiom; apply_adjustments leaves such trades untouched, so
    # they must not be reported as adjusted.
    adj = {"XETR:TKMS": [pinefy.Adjustment(ymd=20251020)]}
    priced = [_priced("XETR:TKMS", 20250101, True, 10, 5.0)]
    assert pinefy.adjustment_summary(priced, adj, []) == []


def test_cli_errors_on_missing_given_adjustments_file() -> None:
    nordnet = _write_utf16(_csv(_row()))
    try:
        _expect_exit(["--nordnet", nordnet, "--no-network",
                      "--adjustments", "/nonexistent/missing.json"])
    finally:
        os.unlink(nordnet)


def test_cli_errors_on_a_malformed_adjustments_file() -> None:
    nordnet = _write_utf16(_csv(_row()))
    bad = _write_adj({"A:B": [{"date": "not-a-date"}]})
    try:
        _expect_exit(["--nordnet", nordnet, "--no-network",
                      "--adjustments", bad])
    finally:
        os.unlink(nordnet)
        os.unlink(bad)


def test_end_to_end_adjusts_the_embedded_pine_data() -> None:
    nordnet = _write_utf16(_csv(_row()))          # 1000 @ 7,74 on 2026-01-02
    cache = _write_adj({"FI4000603105": "OMXHEX:REAKTOR"})
    adjustments = _write_adj({"OMXHEX:REAKTOR": [
        {"date": "2026-06-01", "price": 0.5, "qty": 2},
    ]})
    fd, out = tempfile.mkstemp(suffix=".pine")
    os.close(fd)
    try:
        assert pinefy.main(["--nordnet", nordnet, "--no-network",
                            "--cache", cache, "--adjustments", adjustments,
                            "--output", out]) == 0
        with open(out, encoding="utf-8") as f:
            src = f.read()
    finally:
        for path in (nordnet, cache, adjustments, out):
            os.unlink(path)
    # qty 1000 x 2 = 2000; price 7.74 x 0.5 = 3.87; pv = 3.87 x 2000 = 7740
    assert '_toFloats("2000.0")' in src
    assert '_toFloats("7740.0")' in src


# --- manual trades ----------------------------------------------------------

MANUAL_HEADER = "symbol,timestamp,type,price,amount,note"


def _manual_csv(tmp_path, *rows: str, header: str = MANUAL_HEADER) -> str:
    path = tmp_path / "manual.csv"
    path.write_text("\n".join((header,) + rows) + "\n", encoding="utf-8")
    return str(path)


def test_read_manual_trades(tmp_path) -> None:
    path = _manual_csv(
        tmp_path,
        'OANDA:XAUEUR,2025-04-11T00:14:00+03:00,BUY,2938.08,5x20g,"Kauppa, nouto"')
    assert pinefy.read_manual_trades(path) == [pinefy.ManualTrade(
        ticker="OANDA:XAUEUR", time_ms=1744319640000, ymd=20250411,
        is_buy=True, price=2938.08, amount="5x20g", note="Kauppa, nouto")]


@pytest.mark.parametrize("row, message", [
    ("X:Y,2025-04-11T09:14:00,BUY,1.0,a,", "UTC offset"),
    ("X:Y,yesterday,BUY,1.0,a,", "bad timestamp"),
    ("X:Y,2025-04-11T09:14:00Z,OSTO,1.0,a,", "type must be BUY or SELL"),
    ("X:Y,2025-04-11T09:14:00Z,,1.0,a,", "type must be BUY or SELL"),
    ("X:Y,2025-04-11T09:14:00Z,BUY,abc,a,", "bad price"),
    ("X:Y,2025-04-11T09:14:00Z,BUY,nan,a,", "price must be > 0"),
    ("X:Y,2025-04-11T09:14:00Z,BUY,0,a,", "price must be > 0"),
    ("X:Y,2025-04-11T09:14:00Z,BUY,2938,08,a,", "expected 6 columns"),
    ("X:Y,2025-04-11T09:14:00Z,BUY,1.0,a", "expected 6 columns"),
    (",2025-04-11T09:14:00Z,BUY,1.0,a,", "must not be empty"),
    ("X:Y,2025-04-11T09:14:00Z,BUY,1.0,,", "must not be empty"),
])
def test_read_manual_trades_rejects_bad_rows(tmp_path, row, message) -> None:
    with pytest.raises(ValueError, match=f"line 2: .*{message}"):
        pinefy.read_manual_trades(_manual_csv(tmp_path, row))


def test_read_manual_trades_sell(tmp_path) -> None:
    path = _manual_csv(tmp_path, "X:Y,2025-04-11T09:14:00Z,SELL,1.0,a,")
    assert [t.is_buy for t in pinefy.read_manual_trades(path)] == [False]


def test_read_manual_trades_requires_the_header(tmp_path) -> None:
    path = _manual_csv(tmp_path, header="X:Y,2025-04-11T09:14:00Z,BUY,1.0,a,")
    with pytest.raises(ValueError, match="header must be"):
        pinefy.read_manual_trades(path)


def _manual(amount: str = "a", time_ms: int = 1000,
            ymd: int = 20250411, is_buy: bool = True) -> "pinefy.ManualTrade":
    return pinefy.ManualTrade(ticker="OANDA:XAUEUR", time_ms=time_ms, ymd=ymd,
                              is_buy=is_buy, price=100.0, amount=amount)


def test_generate_pine_embeds_manual_trades_in_time_order() -> None:
    pine = pinefy.generate_pine({}, [_manual("b", 2000, is_buy=False), _manual("a", 1000)])
    assert ('if barstate.isfirst and (syminfo.ticker == "XAUEUR")\n'
            '    addManual(1000, true, 100.0, "a")\n'
            '    addManual(2000, false, 100.0, "b")\n') in pine
    assert "_ignore" not in pine


def test_generate_pine_escapes_manual_labels() -> None:
    pine = pinefy.generate_pine({}, [_manual('1" {x} \\ \n y')])
    assert 'addManual(1000, true, 100.0, "1\\" {x} \\\\ y")' in pine
    # The label separator is a Pine escape, not a raw line break.
    assert '+ "\\n" + txt' in pine


def test_adjust_manual_trades_scales_only_the_price() -> None:
    adj = {"OANDA:XAUEUR": [_adj(20250501, price=0.5, qty=2.0)]}
    before, after = pinefy.adjust_manual_trades(
        [_manual("5x20g"), _manual("5x20g", ymd=20250501)], adj)
    assert (before.price, before.amount) == (50.0, "5x20g")
    assert after.price == 100.0


def test_cli_manual_only(tmp_path) -> None:
    path = _manual_csv(tmp_path,
                       "OANDA:XAUEUR,2025-04-11T09:14:00+03:00,BUY,2938.08,5x20g,n")
    out = tmp_path / "out.pine"
    assert pinefy.main(["--manual", path, "--output", str(out)]) == 0
    assert 'addManual(1744352040000, true, 2938.08, "5x20g")' in out.read_text()


def test_cli_errors_on_a_malformed_manual_file(tmp_path) -> None:
    _expect_exit(["--manual", _manual_csv(tmp_path, "X:Y,nope,BUY,1.0,a,")])
