"""Tests for pinefy.py — Nordnet trades -> TradingView Pine v6 markers."""
import io
import json
import os
import sys
import tempfile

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


def _priced(ticker: str, ymd: int, is_buy: bool, qty: float, price: float,
            counter: str = "") -> "pinefy.PricedTrade":
    return pinefy.PricedTrade(ticker=ticker, ymd=ymd, is_buy=is_buy,
                              qty=qty, price=price, counter=counter)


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
    day = pinefy.aggregate(priced)["OMXHEX:AAA"][(20260102, "")]
    assert day.buy_qty == 4000.0
    # VWAP = (1000*7 + 3000*8) / 4000 = 7.75
    assert abs(day.buy_pv / day.buy_qty - 7.75) < 1e-9
    assert day.sell_qty == 0.0


def test_aggregate_separates_sides_same_day() -> None:
    priced = [
        _priced("X:Y", 20260105, True, 100, 10.0),
        _priced("X:Y", 20260105, False, 50, 12.0),
    ]
    day = pinefy.aggregate(priced)["X:Y"][(20260105, "")]
    assert day.buy_qty == 100.0 and day.sell_qty == 50.0
    assert abs(day.sell_pv / day.sell_qty - 12.0) < 1e-9


def test_aggregate_separates_counter_currencies_same_day_and_side() -> None:
    """A day that sold BTC for EUR and swapped BTC for ZEC keeps the two at
    their own VWAPs instead of blending them into one line."""
    priced = [
        _priced("KRAKEN:BTCEUR", 20260105, False, 1.0, 60000.0, "EUR"),
        _priced("KRAKEN:BTCEUR", 20260105, False, 2.0, 51000.0, "ZEC"),
    ]
    by_key = pinefy.aggregate(priced)["KRAKEN:BTCEUR"]
    assert sorted(by_key) == [(20260105, "EUR"), (20260105, "ZEC")]
    assert by_key[(20260105, "EUR")].sell_qty == 1.0
    assert by_key[(20260105, "ZEC")].sell_pv == 102000.0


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
    assert '_m("OMXHEX:REAKTOR", "REAKTOR")' in src


def test_generate_pine_embeds_data_as_strings() -> None:
    # Data is embedded as split strings, not array.from literals, to stay under
    # Pine's per-branch bytecode limit (CE10205).
    src = pinefy.generate_pine(_sample_buckets())
    assert ":= array.from(" not in src
    # dates are a start plus steps: 20260102 then +1
    assert '_d(gYmd, "20260102,1")' in src
    assert "_f(g" in src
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


def test_cli_requires_eur_usd_rates_when_crypto_given(capsys) -> None:
    _expect_exit(["--crypto", "some.csv"])
    assert "--eur-usd-rates is required" in capsys.readouterr().err


def test_cli_runs_without_eur_btc_rates_and_says_what_it_left_out(capsys):
    """The EUR/BTC series is optional: without it the BTC leg of a swap has no
    price, so those conversions are left out — and counted, since silently
    dropping two thirds of the ledger would be the wrong kind of quiet."""
    crypto = _crypto_csv(
        _crow("CONVERSION", "500.0", "ZEC", "2.5", "BTC"),
        _crow("CONVERSION", "225.0", "EUR", "1.05", "BTC"),
    )
    rates = _rates_csv()
    fd, out = tempfile.mkstemp(suffix=".pine")
    os.close(fd)
    try:
        assert pinefy.main(["--crypto", crypto, "--eur-usd-rates", rates,
                            "--output", out]) == 0
        src = open(out, encoding="utf-8").read()
        captured = capsys.readouterr()
    finally:
        for path in (crypto, rates, out):
            os.unlink(path)
    assert "left out 1 BTC swap(s): no --eur-btc-rates given" in captured.out
    assert "2 crypto marker(s), 0 from BTC swaps" in captured.out
    assert "ZECBTC" not in src            # the swap drew nothing at all
    assert '_m("KRAKEN:BTCEUR", "BTCEUR")' in src   # the EUR buy still did


def test_cli_errors_on_missing_given_file() -> None:
    _expect_exit(["--nordnet", "/nonexistent/definitely/missing.csv"])
    _expect_exit(["--crypto", "c.csv", "--eur-usd-rates", "r.csv",
                  "--eur-btc-rates", "/nonexistent/missing.json"])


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


_MINUTE_MS = 1781510580000  # 2026-06-15 08:03:00 UTC


def _btc_rates() -> list:
    # (ms_epoch, eur_per_btc): 2026-06-15 at 08:00 and at 12:00 UTC
    return [(1781510400000, 50000.0), (1781524800000, 60000.0)]


def test_btc_rate_asof_carries_the_last_sample_forward() -> None:
    r = _btc_rates()
    assert pinefy.btc_rate_asof(r, 1781510400000) == 50000.0   # exact
    assert pinefy.btc_rate_asof(r, _MINUTE_MS) == 50000.0      # 08:03
    assert pinefy.btc_rate_asof(r, 1781524800000) == 60000.0   # 12:00
    assert pinefy.btc_rate_asof(r, 1781600000000) == 60000.0   # after the end


def test_btc_rate_asof_before_the_series_is_none() -> None:
    assert pinefy.btc_rate_asof(_btc_rates(), 1577836800000) is None


def _write_btc_rates(obj: object) -> str:
    fd, path = tempfile.mkstemp(suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(obj, f)
    return path


def test_load_eur_btc_rates_sorts_and_coerces() -> None:
    path = _write_btc_rates([[1781524800000, 60000], [1781510400000, 50000.5]])
    rates = pinefy.load_eur_btc_rates(path)
    os.unlink(path)
    assert rates == [(1781510400000, 50000.5), (1781524800000, 60000.0)]


def test_load_eur_btc_rates_rejects_a_file_with_no_pairs() -> None:
    path = _write_btc_rates({"prices": [[1, 2]]})
    try:
        pinefy.load_eur_btc_rates(path)
    except ValueError as exc:
        assert "must be a list" in str(exc)
    else:
        raise AssertionError("expected ValueError")
    finally:
        os.unlink(path)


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
    convs, skipped = pinefy.parse_conversions(path)
    os.unlink(path)
    assert len(convs) == 1 and skipped == 0
    c = convs[0]
    assert c.paid_cur == "EUR" and c.paid_qty == 225.0
    assert c.recv_cur == "BTC" and c.recv_qty == 1.05
    assert c.ymd == 20260615


def test_parse_crypto_includes_siirtokulu_rows() -> None:
    """Transfer fees are no longer special-cased on their description; the
    EUR-value threshold removes them along with every other dust row."""
    path = _crypto_csv(
        _crow("CONVERSION", "0.0005", "BTC", "0.12", "EUR",
              desc="Eka Kraken-osto talteen (siirtokulu)"),
        _crow("CONVERSION", "100.0", "EUR", "1.0", "SOL", desc="Kraken vaihto"),
    )
    convs, _ = pinefy.parse_conversions(path)
    os.unlink(path)
    assert [c.paid_cur for c in convs] == ["BTC", "EUR"]


def test_parse_crypto_records_minute_and_epoch() -> None:
    path = _crypto_csv(_crow("CONVERSION", "2.0", "ETH", "5000.0", "EUR",
                             when="2026-06-15 08:03:47+00:00"))
    convs, _ = pinefy.parse_conversions(path)
    os.unlink(path)
    assert convs[0].minute == "2026-06-15 08:03"
    # the seconds survive in epoch_ms: the EUR/BTC series is intraday
    assert convs[0].epoch_ms == 1781510627000


def test_parse_crypto_sell() -> None:
    path = _crypto_csv(_crow("CONVERSION", "2.0", "ETH", "5000.0", "EUR"))
    convs, _ = pinefy.parse_conversions(path)
    os.unlink(path)
    assert convs[0].paid_cur == "ETH" and convs[0].paid_qty == 2.0
    assert convs[0].recv_cur == "EUR" and convs[0].recv_qty == 5000.0


def test_parse_crypto_keeps_btc_swaps() -> None:
    path = _crypto_csv(
        _crow("CONVERSION", "1.0", "BTC", "20.0", "ETH"),
        _crow("CONVERSION", "500.0", "ZEC", "2.5", "BTC"),
    )
    convs, skipped = pinefy.parse_conversions(path)
    os.unlink(path)
    assert skipped == 0
    assert [(c.paid_cur, c.recv_cur) for c in convs] == [("BTC", "ETH"),
                                                         ("ZEC", "BTC")]


def test_parse_crypto_skips_stablecoin_swaps_and_counts_them() -> None:
    """USDTBTC / USDBTC match no real chart, so those rows are dropped —
    loudly, since they are trades that simply cannot be drawn."""
    path = _crypto_csv(
        _crow("CONVERSION", "10000.0", "USDT", "0.2", "BTC"),
        _crow("CONVERSION", "0.1", "BTC", "5000.0", "USD"),
        _crow("CONVERSION", "500.0", "ZEC", "2.5", "BTC"),   # kept
    )
    convs, skipped = pinefy.parse_conversions(path)
    os.unlink(path)
    assert skipped == 2
    assert [c.paid_cur for c in convs] == ["ZEC"]


def test_parse_crypto_filters_rows_with_no_chart() -> None:
    path = _crypto_csv(
        _crow("CONVERSION", "100.0", "EUR", "50.0", "ADA"),  # EUR<->alt
        _crow("MINING_INCOME", "0", "EUR", "0.1", "BTC"),    # not a conversion
        _crow("CONVERSION", "10.0", "USDT", "9.0", "EUR"),   # EUR<->stablecoin
        _crow("CONVERSION", "5.0", "XRP", "20.0", "ADA"),    # no BTC leg
        _crow("CONVERSION", "0", "EUR", "1.0", "SOL"),       # zero leg
        _crow("CONVERSION", "100.0", "EUR", "1.0", "SOL"),   # kept
    )
    convs, skipped = pinefy.parse_conversions(path)
    os.unlink(path)
    assert skipped == 0
    assert [(c.paid_qty, c.recv_cur) for c in convs] == [(100.0, "SOL")]


def test_parse_crypto_keeps_dust() -> None:
    path = _crypto_csv(_crow("CONVERSION", "0.0005", "BTC", "0.12", "EUR"))
    convs, _ = pinefy.parse_conversions(path)
    os.unlink(path)
    assert len(convs) == 1 and convs[0].paid_qty == 0.0005


# --- crypto: bundling into orders ------------------------------------------

def _ct(eur: float, qty: float, *, coin: str = "BTC", is_buy: bool = False,
        minute: str = "2026-06-15 08:03", ymd: int = 20260615
        ) -> "pinefy.Conversion":
    """A EUR<->coin conversion of ``eur`` EUR for ``qty`` coin, already
    valued (``value_conversions`` would set the same figure)."""
    paid_cur, paid_qty = ("EUR", eur) if is_buy else (coin, qty)
    recv_cur, recv_qty = (coin, qty) if is_buy else ("EUR", eur)
    return pinefy.Conversion(ymd=ymd, minute=minute,
                             epoch_ms=_MINUTE_MS, paid_cur=paid_cur,
                             paid_qty=paid_qty, recv_cur=recv_cur,
                             recv_qty=recv_qty, eur_value=eur)


def _swap(btc: float, alt_qty: float, *, alt: str = "ZEC",
          btc_in: bool = True, minute: str = "2026-06-15 08:03",
          epoch_ms: int = _MINUTE_MS, eur_value: float = 0.0
          ) -> "pinefy.Conversion":
    """A BTC<->alt swap: ``btc`` BTC against ``alt_qty`` of ``alt``."""
    paid_cur, paid_qty = (alt, alt_qty) if btc_in else ("BTC", btc)
    recv_cur, recv_qty = ("BTC", btc) if btc_in else (alt, alt_qty)
    return pinefy.Conversion(ymd=20260615, minute=minute, epoch_ms=epoch_ms,
                             paid_cur=paid_cur, paid_qty=paid_qty,
                             recv_cur=recv_cur, recv_qty=recv_qty,
                             eur_value=eur_value)


def test_bundle_merges_same_minute_pair_and_direction() -> None:
    bundles = pinefy.bundle_conversions([_ct(6.0, 0.0001), _ct(6.0, 0.0002)])
    assert len(bundles) == 1
    assert bundles[0].recv_qty == 12.0                  # the EUR leg
    assert abs(bundles[0].paid_qty - 0.0003) < 1e-12    # the coin leg


def test_bundle_merges_swap_fills() -> None:
    bundles = pinefy.bundle_conversions([_swap(0.5, 100.0), _swap(1.5, 300.0)])
    assert len(bundles) == 1
    assert bundles[0].recv_qty == 2.0 and bundles[0].paid_qty == 400.0


def test_bundle_keeps_opposite_directions_apart() -> None:
    bundles = pinefy.bundle_conversions([_ct(6.0, 1.0, is_buy=True),
                                         _ct(6.0, 1.0, is_buy=False)])
    assert len(bundles) == 2


def test_bundle_keeps_different_minutes_pairs_and_coins_apart() -> None:
    bundles = pinefy.bundle_conversions([
        _ct(6.0, 1.0, minute="2026-06-15 08:03"),
        _ct(6.0, 1.0, minute="2026-06-15 08:04"),
        _ct(6.0, 1.0, coin="ETH"),
        _swap(1.0, 100.0),
        _swap(1.0, 100.0, alt="XMR"),
    ])
    assert len(bundles) == 5


# --- crypto: EUR valuation -------------------------------------------------

def test_value_conversions_takes_the_eur_leg_as_booked() -> None:
    buy = pinefy.Conversion(ymd=20260615, minute="2026-06-15 08:03",
                            epoch_ms=_MINUTE_MS, paid_cur="EUR",
                            paid_qty=225.0, recv_cur="BTC", recv_qty=1.05)
    valued, unpriced = pinefy.value_conversions([buy], _btc_rates())
    assert unpriced == 0
    assert valued[0].eur_value == 225.0


def test_value_conversions_prices_a_swap_from_the_btc_series() -> None:
    """The BTC leg is valued at the sample in force at the execution minute —
    12:00's 60 000, not 08:00's 50 000."""
    swap = _swap(2.0, 400.0, epoch_ms=_MINUTE_MS + 4 * 3600 * 1000)
    valued, unpriced = pinefy.value_conversions([swap], _btc_rates())
    assert unpriced == 0
    assert valued[0].eur_value == 120000.0


def test_value_conversions_drops_swaps_before_the_series_starts() -> None:
    old = _swap(2.0, 400.0, epoch_ms=1577836800000)  # 2020-01-01
    valued, unpriced = pinefy.value_conversions([old], _btc_rates())
    assert valued == [] and unpriced == 1


# --- crypto: dust threshold ------------------------------------------------

def test_drop_dust_removes_bundles_below_threshold() -> None:
    kept, dropped = pinefy.drop_conversion_dust(
        [_ct(9.99, 1.0), _ct(50.0, 1.0)], 20.0)
    assert dropped == 1
    assert [c.eur_value for c in kept] == [50.0]


def test_drop_dust_keeps_a_bundle_exactly_at_the_threshold() -> None:
    kept, dropped = pinefy.drop_conversion_dust([_ct(20.0, 1.0)], 20.0)
    assert dropped == 0 and len(kept) == 1


def test_drop_dust_judges_swaps_on_their_valued_btc_leg() -> None:
    kept, dropped = pinefy.drop_conversion_dust(
        [_swap(0.0002, 1.0, eur_value=12.0),
         _swap(1.0, 500.0, eur_value=60000.0)], 20.0)
    assert dropped == 1
    assert [c.eur_value for c in kept] == [60000.0]


def test_drop_dust_removes_small_buys_as_well_as_sells() -> None:
    kept, dropped = pinefy.drop_conversion_dust(
        [_ct(1.0, 1.0, is_buy=True), _ct(1.0, 1.0, is_buy=False)], 20.0)
    assert dropped == 2 and kept == []


def test_drop_dust_disabled_by_zero_threshold() -> None:
    convs = [_ct(0.01, 1.0)]
    kept, dropped = pinefy.drop_conversion_dust(convs, 0.0)
    assert dropped == 0 and kept == convs


def _rates_csv() -> str:
    fd, path = tempfile.mkstemp(suffix=".csv")
    with os.fdopen(fd, "w", encoding="utf-8-sig") as f:
        f.write('"Date","Value"\n"06/15/2026",1.2\n')
    return path


def _btc_rates_json() -> str:
    return _write_btc_rates([[1781510400000, 50000.0],
                             [1781524800000, 60000.0]])


def test_default_crypto_threshold_is_100_eur() -> None:
    """Pins the shipped default on its own, so the end-to-end test below can
    pass an explicit threshold and stay readable when the default moves."""
    assert pinefy.DEFAULT_MIN_CRYPTO_EUR == 100.0


def _crypto_argv(crypto: str, rates: str, btc: str, out: str,
                 *extra: str) -> list:
    return ["--crypto", crypto, "--eur-usd-rates", rates,
            "--eur-btc-rates", btc, "--output", out, *extra]


def test_cli_uses_the_default_threshold_when_flag_omitted(capsys) -> None:
    crypto = _crypto_csv(_crow("CONVERSION", "0.0002", "BTC", "50.0", "EUR"))
    rates, btc = _rates_csv(), _btc_rates_json()
    fd, out = tempfile.mkstemp(suffix=".pine")
    os.close(fd)
    try:
        assert pinefy.main(_crypto_argv(crypto, rates, btc, out)) == 0
        captured = capsys.readouterr()
    finally:
        for path in (crypto, rates, btc, out):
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
    rates, btc = _rates_csv(), _btc_rates_json()
    fd, out = tempfile.mkstemp(suffix=".pine")
    os.close(fd)
    try:
        assert pinefy.main(_crypto_argv(crypto, rates, btc, out,
                                        "--min-crypto-eur", "20")) == 0
        captured = capsys.readouterr()
    finally:
        for path in (crypto, rates, btc, out):
            os.unlink(path)
    assert "4 chartable conversion(s)" in captured.out
    assert "bundled into 2 order(s)" in captured.out
    assert "dropped 1 order(s) under 20.00 EUR" in captured.out


def test_cli_reports_skipped_stablecoin_rows(capsys) -> None:
    crypto = _crypto_csv(
        _crow("CONVERSION", "10000.0", "USDT", "0.2", "BTC"),
        _crow("CONVERSION", "225.0", "EUR", "1.05", "BTC"),
    )
    rates, btc = _rates_csv(), _btc_rates_json()
    fd, out = tempfile.mkstemp(suffix=".pine")
    os.close(fd)
    try:
        assert pinefy.main(_crypto_argv(crypto, rates, btc, out)) == 0
        captured = capsys.readouterr()
    finally:
        for path in (crypto, rates, btc, out):
            os.unlink(path)
    assert "skipped 1 BTC<->stablecoin row(s)" in captured.out


def test_cli_draws_swaps_on_the_btc_and_pair_charts(capsys) -> None:
    """End to end: a BTC<->ZEC swap priced from the EUR/BTC series lands on
    the BTC charts and on the bare pair chart."""
    crypto = _crypto_csv(
        _crow("CONVERSION", "500.0", "ZEC", "2.5", "BTC",
              when="2026-06-15 12:30:00+00:00"))
    rates, btc = _rates_csv(), _btc_rates_json()
    fd, out = tempfile.mkstemp(suffix=".pine")
    os.close(fd)
    try:
        assert pinefy.main(_crypto_argv(crypto, rates, btc, out)) == 0
        src = open(out, encoding="utf-8").read()
        captured = capsys.readouterr()
    finally:
        for path in (crypto, rates, btc, out):
            os.unlink(path)
    assert "3 crypto marker(s), 3 from BTC swaps" in captured.out
    assert '_m("KRAKEN:BTCEUR", "BTCEUR")' in src
    assert '    if syminfo.ticker == "ZECBTC"' in src
    assert '_s(gCtrName, "ZEC")' in src   # on the BTC charts
    assert '_s(gCtrName, "BTC")' in src   # on the pair chart


def test_cli_min_crypto_eur_zero_keeps_everything(capsys) -> None:
    crypto = _crypto_csv(
        _crow("CONVERSION", "0.00012", "BTC", "3.67", "EUR",
              when="2026-06-15 14:29:39+00:00"))
    rates, btc = _rates_csv(), _btc_rates_json()
    fd, out = tempfile.mkstemp(suffix=".pine")
    os.close(fd)
    try:
        assert pinefy.main(_crypto_argv(crypto, rates, btc, out,
                                        "--min-crypto-eur", "0")) == 0
        captured = capsys.readouterr()
    finally:
        for path in (crypto, rates, btc, out):
            os.unlink(path)
    assert "dropped" not in captured.out


def test_cli_rejects_negative_min_crypto_eur(capsys) -> None:
    _expect_exit(["--crypto", "x.csv", "--eur-usd-rates", "y.csv",
                  "--eur-btc-rates", "z.json", "--min-crypto-eur", "-1"])
    # Assert on the message, so this cannot pass merely because argparse
    # rejected an unrecognised flag.
    assert "--min-crypto-eur must be >= 0" in capsys.readouterr().err


def test_bundling_rescues_slices_of_one_larger_order() -> None:
    """Three fills of one order clear the threshold together, though each
    would be dropped on its own."""
    slices = [_ct(8.0, 1.0), _ct(8.0, 1.0), _ct(8.0, 1.0)]
    # The pipeline's order: bundle, then value the merged legs, then judge.
    valued, _ = pinefy.value_conversions(
        pinefy.bundle_conversions(slices), _btc_rates())
    kept, dropped = pinefy.drop_conversion_dust(valued, 20.0)
    assert dropped == 0
    assert [c.eur_value for c in kept] == [24.0]


# --- crypto: fan-out to charts ---------------------------------------------

def test_priced_trades_fan_out_to_eur_and_usdt() -> None:
    c = _ct(100000.0, 1.0, is_buy=True)
    priced = pinefy.conversion_priced_trades([c], _rates())
    by = {p.ticker: p for p in priced}
    assert by["KRAKEN:BTCEUR"].price == 100000.0
    # USDT price = EUR price * rate(20260615)=1.20
    assert by["BINANCE:BTCUSDT"].price == 120000.0
    assert by["KRAKEN:BTCEUR"].qty == 1.0 and by["KRAKEN:BTCEUR"].is_buy
    assert by["KRAKEN:BTCEUR"].counter == "EUR"


def test_priced_trades_skip_usdt_without_rate() -> None:
    c = _ct(2000.0, 2.0, coin="ETH", ymd=20200101)
    priced = pinefy.conversion_priced_trades([c], _rates())
    assert [p.ticker for p in priced] == ["KRAKEN:ETHEUR"]


def test_swap_marks_btc_charts_at_the_valued_eur_price() -> None:
    """Bought 2 BTC for 500 ZEC, the BTC valued at 120 000 EUR: the BTC
    charts show 2 BTC at 60 000 EUR, counter ZEC."""
    swap = _swap(2.0, 500.0, eur_value=120000.0)
    priced = pinefy.conversion_priced_trades([swap], _rates())
    by = {p.ticker: p for p in priced}
    assert by["KRAKEN:BTCEUR"].price == 60000.0
    assert by["KRAKEN:BTCEUR"].qty == 2.0
    assert by["KRAKEN:BTCEUR"].is_buy is True
    assert by["KRAKEN:BTCEUR"].counter == "ZEC"
    assert by["BINANCE:BTCUSDT"].price == 72000.0


def test_swap_marks_the_pair_chart_at_the_exact_ledger_price() -> None:
    swap = _swap(2.0, 500.0, eur_value=120000.0)
    pair = [p for p in pinefy.conversion_priced_trades([swap], _rates())
            if p.ticker == "ZECBTC"]
    assert len(pair) == 1
    # 2 BTC for 500 ZEC = 0.004 BTC per ZEC; the alt was paid, so it is a sell
    assert pair[0].price == 0.004
    assert pair[0].qty == 500.0
    assert pair[0].is_buy is False
    assert pair[0].counter == "BTC"


def test_eth_swap_also_marks_ethereums_own_charts() -> None:
    """Paid 2 BTC (valued 120 000 EUR) for 40 ETH: ETH cost 0.05 BTC = 3 000
    EUR apiece, and the ETH charts are the ones that show it."""
    swap = _swap(2.0, 40.0, alt="ETH", btc_in=False, eur_value=120000.0)
    by = {p.ticker: p for p in pinefy.conversion_priced_trades([swap],
                                                               _rates())}
    assert by["KRAKEN:ETHEUR"].price == 3000.0
    assert by["KRAKEN:ETHEUR"].qty == 40.0
    assert by["KRAKEN:ETHEUR"].is_buy is True
    assert by["KRAKEN:ETHEUR"].counter == "BTC"
    assert by["BINANCE:ETHUSDT"].price == 3600.0
    assert by["ETHBTC"].price == 0.05


def test_swap_of_an_unknown_alt_marks_only_btc_and_the_pair() -> None:
    swap = _swap(1.0, 250.0, alt="XMR", eur_value=60000.0)
    tickers = sorted(p.ticker for p
                     in pinefy.conversion_priced_trades([swap], _rates()))
    assert tickers == ["BINANCE:BTCUSDT", "KRAKEN:BTCEUR", "XMRBTC"]


def test_generate_pine_includes_crypto_guards_and_format() -> None:
    priced = [
        _priced("KRAKEN:BTCEUR", 20260615, False, 1.05, 60000.0),
        _priced("BINANCE:BTCUSDT", 20260615, False, 1.05, 66000.0),
    ]
    src = pinefy.generate_pine(pinefy.aggregate(priced))
    assert '_m("KRAKEN:BTCEUR", "BTCEUR")' in src
    # the USDT markers show on the Coinbase USD chart too, via the same guard
    assert ('    if _m("BINANCE:BTCUSDT", "BTCUSDT") or '
            'syminfo.tickerid == "COINBASE:BTCUSD"') in src
    assert src.count('_d(gYmd, ') == 2
    # adaptive decimal formatting for the volume label
    assert 'str.tostring(qty, "#.####")' in src


def test_generate_pine_keeps_the_embedded_data_out_of_the_main_body() -> None:
    """Pine caps how large the main body may be (CE10295) and 120 symbols of
    inline data blows past it, so every block lives inside a loader function
    and the main body only calls them."""
    priced = [_priced(f"EX{i}:SYM{i}", 20260101, True, 1.0, 1.0)
              for i in range(20)]
    src = pinefy.generate_pine(pinefy.aggregate(priced))
    fills = [ln for ln in src.splitlines()
             if ln.lstrip().startswith(("_d(g", "_f(g", "_i(g", "_s(g",
                                        "array.clear(g"))]
    assert len(fills) == 20 * 7
    assert all(ln.startswith(" " * 8) for ln in fills)
    # 20 tiny symbols fit one loader, which the main body simply calls
    assert "_load0() =>" in src and "_load1() =>" not in src
    assert "if barstate.isfirst\n    _load0()\n" in src


def test_generate_pine_gives_a_busy_symbol_its_own_loader() -> None:
    """Loaders are capped by size, not by symbol count: Pine limits how large
    a single scope may be, and one busy chart is tens of kB of data."""
    priced = [_priced("EX:BIG", 20200000 + i, True, 1.0, 1.0)
              for i in range(3000)]
    priced += [_priced("EX:SMALL", 20260101, True, 1.0, 1.0)]
    src = pinefy.generate_pine(pinefy.aggregate(priced))
    first = src.split("_load0() =>")[1].split("_load1() =>")[0]
    assert first.count("    if _m(") == 1            # BIG, on its own
    assert '"EX:BIG"' in first
    assert '"EX:SMALL"' in src.split("_load1() =>")[1]


def test_generate_pine_pair_chart_matches_by_bare_symbol_only() -> None:
    src = pinefy.generate_pine(pinefy.aggregate(
        [_priced("ZECBTC", 20260615, False, 500.0, 0.004, "BTC")]))
    assert '    if syminfo.ticker == "ZECBTC"' in src
    assert "_m(" not in src.split("_load0() =>")[1].split("hasData")[0]


def test_generate_pine_keeps_tiny_alt_prices() -> None:
    """Alt/BTC prices run to 1e-8, and the price*qty sums they produce are
    small too; six decimals would flatten a marker's VWAP towards zero."""
    src = pinefy.generate_pine(pinefy.aggregate(
        [_priced("SCBTC", 20260615, False, 4881.0, 9.987373e-08, "BTC")]))
    assert '_f(gSellPV, "0.000487484")' in src
    assert pinefy._num(9.987373e-08) == "0.0000000998737"


def test_generate_pine_indexes_counter_currencies_per_symbol() -> None:
    priced = [
        _priced("KRAKEN:BTCEUR", 20260615, False, 1.0, 60000.0, "EUR"),
        _priced("KRAKEN:BTCEUR", 20260615, False, 2.0, 51000.0, "ZEC"),
        _priced("KRAKEN:BTCEUR", 20260616, True, 1.0, 61000.0, "EUR"),
    ]
    src = pinefy.generate_pine(pinefy.aggregate(priced))
    assert '_s(gCtrName, "EUR,ZEC")' in src
    assert '_d(gYmd, "20260615,0,1")' in src
    assert '_i(gCtr, "0,1,0")' in src


def test_generate_pine_stock_symbol_has_one_empty_counter() -> None:
    src = pinefy.generate_pine(_sample_buckets())
    assert '_s(gCtrName, "")' in src
    # an all-zero column costs one line, not a string of zeros
    assert "array.clear(gCtr)" in src


def test_generate_pine_labels_a_swap_with_an_arrow() -> None:
    src = pinefy.generate_pine(_sample_buckets())
    # received -> '<-', paid -> '->'
    assert 'txt := txt + "\\n" + (isBuy ? "← " : "→ ") + ctr' in src


def test_generate_pine_leaves_eur_markers_unlabelled() -> None:
    """EUR is the default counterparty; an arrow line on every marker would
    only make them bigger. Stock markers have no counter at all."""
    src = pinefy.generate_pine(_sample_buckets())
    assert 'if ctr != "" and ctr != "EUR"' in src


def test_generate_pine_stacks_labels_on_a_busy_candle() -> None:
    """Several markers of one side can land on one candle; each label steps
    clear of the wick so they do not print on top of each other."""
    src = pinefy.generate_pine(_sample_buckets())
    assert 'labelGap = input.float(4.0, "Label spacing (% of price)"' in src
    assert "float step = labelGap / 100 * (1 + slot)" in src
    assert "float y = base * (isBuy ? 1 - step : 1 + step)" in src
    assert "yloc=yloc.price" in src
    # the slot is per bar AND per side, counted as the markers are drawn
    assert "slot := _slot(slotBuy, ob)" in src
    assert "slot := _slot(slotSel, ob)" in src
    # every label of a bar and side hangs off that side's outermost price,
    # so they stack evenly however their own prices fall
    assert "map<int, float> baseBuy = map.new<int, float>()" in src
    assert "base := map.get(baseSel, ob)" in src
    # no series is read at a computed offset — Pine cannot size the history
    # buffer for that, and these markers reach back a decade
    assert "low[off]" not in src and "ta.atr" not in src


def test_generate_pine_shades_swap_markers_by_counter_currency() -> None:
    """Ticks and labels share a colour, so a candle with several swaps still
    says which tick is which. Greens for buys, reds for sells, EUR plain."""
    src = pinefy.generate_pine(_sample_buckets())
    assert "var array<color> swapBuys" in src
    assert "var array<color> swapSells" in src
    assert 'bool swap = ctr != "" and ctr != "EUR"' in src
    assert "out := array.get(swapBuys, c % array.size(swapBuys))" in src
    assert "out := array.get(swapSells, c % array.size(swapSells))" in src
    # the price tick and the label are drawn with that one colour
    assert "color col = _markerColor(isBuy, ctr, c)" in src
    assert "color=col, width=2" in src                    # the tick
    assert "color=col, textcolor=color.white" in src      # the label


def test_counter_order_keeps_same_candle_swaps_on_different_shades() -> None:
    """A swap's shade is its index into the palette, so the index is chosen,
    not just counted: two swaps on one candle and side must not collide, even
    when they are the first and the thirteenth currency the symbol ever saw.
    """
    priced = []
    for i in range(pinefy.SWAP_SHADES):          # C0..C11, a day each
        priced.append(_priced("KRAKEN:BTCEUR", 20260601 + i, False, 1.0,
                              60000.0, f"C{i}"))
    # C12 appears last but shares a candle with C0, whose shade it would
    # otherwise take (12 % 12 == 0)
    priced.append(_priced("KRAKEN:BTCEUR", 20260620, False, 1.0, 60000.0,
                          "C12"))
    priced.append(_priced("KRAKEN:BTCEUR", 20260620, False, 2.0, 61000.0,
                          "C0"))
    names = pinefy._order_counters(pinefy.aggregate(priced)["KRAKEN:BTCEUR"])
    assert sorted(names) == sorted(f"C{i}" for i in range(13))
    shades = [names.index(n) % pinefy.SWAP_SHADES for n in ("C0", "C12")]
    assert shades[0] != shades[1]


def test_counter_order_is_first_appearance_when_nothing_clashes() -> None:
    priced = [_priced("KRAKEN:BTCEUR", 20260615, False, 1.0, 60000.0, "EUR"),
              _priced("KRAKEN:BTCEUR", 20260616, False, 1.0, 60000.0, "ZEC")]
    names = pinefy._order_counters(pinefy.aggregate(priced)["KRAKEN:BTCEUR"])
    assert names == ["EUR", "ZEC"]


def test_generate_pine_has_eur_and_swap_toggles() -> None:
    src = pinefy.generate_pine(_sample_buckets())
    assert 'showEur  = input.bool(true, "EUR trades"' in src
    assert 'showSwap = input.bool(true, "Alt swaps"' in src
    # a stock marker carries no counter currency and is never toggled off
    assert 'cname == "" ? true : (cname == "EUR" ? showEur : showSwap)' in src


def test_generate_pine_keys_markers_by_bar_and_counter() -> None:
    src = pinefy.generate_pine(_sample_buckets())
    assert f"ctrStride = {pinefy.COUNTER_STRIDE}" in src
    assert "_keyOf(int ob, int c) => ob * ctrStride + c" in src
    # buys and sells are interleaved oldest-first, so an over-cap chart loses
    # its oldest markers rather than one whole side
    assert "while bi < nb or si < ns" in src


def test_symbol_block_rejects_more_counters_than_the_key_allows() -> None:
    by_key = {(20260615, f"C{i}"): pinefy.DayBucket(buy_qty=1.0, buy_pv=1.0)
              for i in range(pinefy.COUNTER_STRIDE)}
    try:
        pinefy._symbol_block("KRAKEN:BTCEUR", by_key)
    except ValueError as exc:
        assert "counter currencies exceeds" in str(exc)
    else:
        raise AssertionError("expected ValueError")


# --- the 500-drawing cap ---------------------------------------------------

def test_report_overflow_warns_with_the_eur_swap_split(capsys) -> None:
    priced = [_priced("KRAKEN:BTCEUR", 20200101 + i, False, 1.0, 1.0, "EUR")
              for i in range(300)]
    priced += [_priced("KRAKEN:BTCEUR", 20200101 + i, True, 1.0, 1.0, "ZEC")
               for i in range(300)]
    pinefy.report_overflow(pinefy.aggregate(priced))
    err = capsys.readouterr().err
    assert "KRAKEN:BTCEUR: 600 markers (300 EUR, 300 swap)" in err
    assert f"newest {pinefy.MAX_DRAWINGS}" in err


def test_report_overflow_is_silent_under_the_cap(capsys) -> None:
    priced = [_priced("KRAKEN:ETHEUR", 20200101 + i, True, 1.0, 1.0, "EUR")
              for i in range(10)]
    pinefy.report_overflow(pinefy.aggregate(priced))
    assert capsys.readouterr().err == ""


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
    assert '_f(gBuyQ, "2000")' in src
    assert '_f(gBuyPV, "7740")' in src
