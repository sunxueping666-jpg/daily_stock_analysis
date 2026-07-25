# -*- coding: utf-8 -*-

from bot.services.telegram_lightweight_analysis import (
    build_market_snapshot,
    parse_tencent_bars,
)


def _payload():
    rows = []
    for index in range(25):
        close = 8.0 + index * 0.05
        rows.append(
            [
                f"2026-06-{index + 1:02d}",
                f"{close - 0.02:.2f}",
                f"{close:.2f}",
                f"{close + 0.03:.2f}",
                f"{close - 0.04:.2f}",
                str(1000 + index * 10),
            ]
        )
    return {"data": {"sh601229": {"qfqday": rows}}}


def test_parse_tencent_bars_and_build_snapshot():
    bars = parse_tencent_bars(_payload(), "sh601229")
    snapshot = build_market_snapshot("601229", bars)

    assert len(bars) == 25
    assert snapshot["code"] == "601229"
    assert snapshot["trade_date"] == "2026-06-25"
    assert snapshot["close"] == 9.2
    assert snapshot["ma5"] > snapshot["ma10"] > snapshot["ma20"]
    assert snapshot["rsi14"] == 100.0
    assert snapshot["high20"] == 9.23
    assert snapshot["low20"] == 8.21


def test_parse_tencent_bars_rejects_short_history():
    payload = {"data": {"sh601229": {"qfqday": _payload()["data"]["sh601229"]["qfqday"][:5]}}}
    try:
        parse_tencent_bars(payload, "sh601229")
    except ValueError as exc:
        assert "数据不足" in str(exc)
    else:
        raise AssertionError("expected short Tencent history to be rejected")
