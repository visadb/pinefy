"""Tests for pinefy.py — Nordnet trades -> TradingView Pine v6 markers."""
import io
import json
import os
import tempfile

import pinefy


# --- CSV parsing -----------------------------------------------------------

HEADER = "\t".join([
    "Id", "Kirjauspäivä", "Kauppapäivä", "Maksupäivä", "Salkku",
    "Tapahtumatyyppi", "Arvopaperi", "ISIN", "Määrä", "Kurssi", "Korko",
    "Kokonaiskulut", "Valuutta", "Summa",
])


def _row(**over: str) -> str:
    cells = {
        "Id": "1", "Kirjauspäivä": "2026-01-02", "Kauppapäivä": "2026-01-02",
        "Maksupäivä": "2026-01-04", "Salkku": "1", "Tapahtumatyyppi": "OSTO",
        "Arvopaperi": "Reaktor Group", "ISIN": "FI4000603105", "Määrä": "1000",
        "Kurssi": "7,74", "Korko": "0", "Kokonaiskulut": "5,42",
        "Valuutta": "EUR", "Summa": "7734,58",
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
    assert pinefy.pick_ticker(cands) == "NYSE:C"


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
    assert 'syminfo.tickerid == "OMXHEX:REAKTOR"' in src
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
    # xloc.bar_index keeps the line exactly centered on the candle
    assert "xloc.bar_index" in src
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


def test_cli_requires_rates_when_transaktiot_given() -> None:
    _expect_exit(["--transaktiot", "some.csv"])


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


def test_parse_crypto_excludes_siirtokulu_dust() -> None:
    path = _crypto_csv(
        _crow("CONVERSION", "0.0005", "BTC", "0.12", "EUR",
              desc="Eka Kraken-osto talteen (siirtokulu)"),
        _crow("CONVERSION", "100.0", "EUR", "1.0", "SOL", desc="Kraken vaihto"),
    )
    trades = pinefy.parse_crypto_trades(path)
    os.unlink(path)
    assert [t.coin for t in trades] == ["SOL"]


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


# --- crypto: two-ticker fan-out --------------------------------------------

def test_crypto_priced_trades_fans_out_to_eur_and_usdt() -> None:
    c = pinefy.CryptoTrade(coin="BTC", ymd=20260615, is_buy=True,
                           qty=1.0, eur_price=100000.0)
    priced = pinefy.crypto_priced_trades([c], _rates())
    by = {p.ticker: p for p in priced}
    assert by["KRAKEN:BTCEUR"].price == 100000.0
    # USDT price = EUR price * rate(20260615)=1.20
    assert by["BINANCE:BTCUSDT"].price == 120000.0
    assert by["KRAKEN:BTCEUR"].qty == 1.0 and by["KRAKEN:BTCEUR"].is_buy


def test_crypto_priced_trades_skips_usdt_without_rate() -> None:
    c = pinefy.CryptoTrade(coin="ETH", ymd=20200101, is_buy=False,
                           qty=2.0, eur_price=1000.0)
    priced = pinefy.crypto_priced_trades([c], _rates())
    assert [p.ticker for p in priced] == ["KRAKEN:ETHEUR"]


def test_generate_pine_includes_crypto_guards_and_format() -> None:
    priced = [
        _priced("KRAKEN:BTCEUR", 20260615, False, 1.05, 60000.0),
        _priced("BINANCE:BTCUSDT", 20260615, False, 1.05, 66000.0),
    ]
    src = pinefy.generate_pine(pinefy.aggregate(priced))
    assert 'syminfo.tickerid == "KRAKEN:BTCEUR"' in src
    assert 'syminfo.tickerid == "BINANCE:BTCUSDT"' in src
    # adaptive decimal formatting for the volume label
    assert 'str.tostring(qty, "#.####")' in src
