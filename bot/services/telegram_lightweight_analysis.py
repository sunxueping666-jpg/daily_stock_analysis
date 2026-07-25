# -*- coding: utf-8 -*-
"""Memory-conscious A-share analysis for small Telegram deployments.

The regular analysis pipeline remains the default.  This module deliberately
uses only the Python standard library so a 512 MB webhook instance can answer
Telegram requests without importing the full pandas/akshare/LiteLLM stack.
"""

from __future__ import annotations

import json
import logging
import math
import os
import threading
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional

logger = logging.getLogger(__name__)

_TENCENT_KLINE_URL = (
    "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
    "?param={symbol},day,,,80,qfq"
)
_DEEPSEEK_CHAT_URL = "https://api.deepseek.com/chat/completions"
_TELEGRAM_SEND_URL = "https://api.telegram.org/bot{token}/sendMessage"
_MAX_TELEGRAM_MESSAGE_LENGTH = 4000


@dataclass(frozen=True)
class DailyBar:
    trade_date: str
    open: float
    close: float
    high: float
    low: float
    volume: float


def _request_json(
    url: str,
    *,
    method: str = "GET",
    headers: Optional[Dict[str, str]] = None,
    payload: Optional[Dict[str, Any]] = None,
    timeout: float = 30,
) -> Dict[str, Any]:
    body = None
    request_headers = {"User-Agent": "daily-stock-analysis-telegram/1.0"}
    request_headers.update(headers or {})
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request_headers.setdefault("Content-Type", "application/json")

    request = urllib.request.Request(
        url,
        data=body,
        headers=request_headers,
        method=method,
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        raw = response.read().decode("utf-8")
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("HTTP 接口未返回 JSON 对象")
    return parsed


def _tencent_symbol(code: str) -> str:
    if len(code) != 6 or not code.isdigit():
        raise ValueError("轻量分析当前仅支持 6 位 A 股代码")
    return ("sh" if code.startswith(("5", "6", "9")) else "sz") + code


def parse_tencent_bars(payload: Dict[str, Any], symbol: str) -> List[DailyBar]:
    """Parse Tencent's qfq daily K-line response."""
    stock_payload = (payload.get("data") or {}).get(symbol) or {}
    rows = stock_payload.get("qfqday") or stock_payload.get("day") or []
    bars: List[DailyBar] = []
    for row in rows:
        if not isinstance(row, list) or len(row) < 6:
            continue
        try:
            bars.append(
                DailyBar(
                    trade_date=str(row[0]),
                    open=float(row[1]),
                    close=float(row[2]),
                    high=float(row[3]),
                    low=float(row[4]),
                    volume=float(row[5]),
                )
            )
        except (TypeError, ValueError):
            continue
    if len(bars) < 20:
        raise ValueError(f"腾讯日线数据不足：仅 {len(bars)} 条")
    return bars


def fetch_daily_bars(code: str) -> List[DailyBar]:
    symbol = _tencent_symbol(code)
    payload = _request_json(_TENCENT_KLINE_URL.format(symbol=symbol), timeout=20)
    return parse_tencent_bars(payload, symbol)


def _mean(values: Iterable[float]) -> float:
    items = list(values)
    return sum(items) / len(items)


def _rsi(closes: List[float], period: int = 14) -> float:
    deltas = [current - previous for previous, current in zip(closes, closes[1:])]
    recent = deltas[-period:]
    gains = [max(delta, 0.0) for delta in recent]
    losses = [max(-delta, 0.0) for delta in recent]
    average_gain = _mean(gains)
    average_loss = _mean(losses)
    if math.isclose(average_loss, 0.0):
        return 100.0 if average_gain > 0 else 50.0
    relative_strength = average_gain / average_loss
    return 100.0 - (100.0 / (1.0 + relative_strength))


def build_market_snapshot(code: str, bars: List[DailyBar]) -> Dict[str, Any]:
    closes = [bar.close for bar in bars]
    latest = bars[-1]
    previous = bars[-2]
    recent_20 = bars[-20:]
    average_volume_5 = _mean(bar.volume for bar in bars[-6:-1])
    return {
        "code": code,
        "trade_date": latest.trade_date,
        "open": latest.open,
        "close": latest.close,
        "high": latest.high,
        "low": latest.low,
        "change_pct": (latest.close / previous.close - 1.0) * 100.0,
        "ma5": _mean(closes[-5:]),
        "ma10": _mean(closes[-10:]),
        "ma20": _mean(closes[-20:]),
        "rsi14": _rsi(closes),
        "high20": max(bar.high for bar in recent_20),
        "low20": min(bar.low for bar in recent_20),
        "volume_ratio_5": (
            latest.volume / average_volume_5 if average_volume_5 > 0 else 0.0
        ),
    }


def _analysis_prompt(snapshot: Dict[str, Any]) -> str:
    return f"""你是谨慎的A股研究助手。仅根据下列已验证行情数据，生成简洁中文分析。
股票代码：{snapshot['code']}
数据日期：{snapshot['trade_date']}
开盘/最高/最低/收盘：{snapshot['open']:.2f}/{snapshot['high']:.2f}/{snapshot['low']:.2f}/{snapshot['close']:.2f}
当日涨跌：{snapshot['change_pct']:.2f}%
MA5/MA10/MA20：{snapshot['ma5']:.2f}/{snapshot['ma10']:.2f}/{snapshot['ma20']:.2f}
RSI14：{snapshot['rsi14']:.1f}
20日最高/最低：{snapshot['high20']:.2f}/{snapshot['low20']:.2f}
当日成交量/前5日均量：{snapshot['volume_ratio_5']:.2f}

要求：
1. 明确标注数据日期；不得声称掌握未提供的新闻、资金流或盘中数据。
2. 依次给出趋势判断、关键支撑/压力、未持有者的条件策略、已持有者的持有/减仓/止损条件。
3. 给出高开不追的放弃条件，避免无条件“买入”。
4. 使用纯文本，控制在900个中文字符内；结尾注明“仅供研究参考，不构成投资建议”。
"""


def call_deepseek(snapshot: Dict[str, Any]) -> str:
    api_key = os.getenv("DEEPSEEK_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("DEEPSEEK_API_KEY 未配置")
    configured_model = os.getenv(
        "LITELLM_MODEL", "deepseek/deepseek-v4-flash"
    ).strip()
    model = configured_model.split("/", 1)[-1]
    payload = {
        "model": model,
        "messages": [
            {
                "role": "system",
                "content": "你是基于给定数据做条件式判断的A股分析助手。",
            },
            {"role": "user", "content": _analysis_prompt(snapshot)},
        ],
        "temperature": 0.2,
        "max_tokens": 1200,
    }
    result = _request_json(
        _DEEPSEEK_CHAT_URL,
        method="POST",
        headers={"Authorization": f"Bearer {api_key}"},
        payload=payload,
        timeout=90,
    )
    choices = result.get("choices") or []
    if not choices:
        raise RuntimeError("DeepSeek 未返回分析结果")
    content = ((choices[0].get("message") or {}).get("content") or "").strip()
    if not content:
        raise RuntimeError("DeepSeek 返回了空分析")
    return content


def _split_telegram_text(text: str) -> List[str]:
    if len(text) <= _MAX_TELEGRAM_MESSAGE_LENGTH:
        return [text]
    chunks: List[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= _MAX_TELEGRAM_MESSAGE_LENGTH:
            chunks.append(remaining)
            break
        split_at = remaining.rfind("\n", 0, _MAX_TELEGRAM_MESSAGE_LENGTH)
        if split_at < _MAX_TELEGRAM_MESSAGE_LENGTH // 2:
            split_at = _MAX_TELEGRAM_MESSAGE_LENGTH
        chunks.append(remaining[:split_at])
        remaining = remaining[split_at:].lstrip("\n")
    return chunks


def send_telegram_text(chat_id: str, text: str) -> None:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN 未配置")
    url = _TELEGRAM_SEND_URL.format(token=urllib.parse.quote(token, safe=":"))
    for chunk in _split_telegram_text(text):
        result = _request_json(
            url,
            method="POST",
            payload={"chat_id": chat_id, "text": chunk},
            timeout=30,
        )
        if result.get("ok") is not True:
            raise RuntimeError("Telegram sendMessage 返回失败")


def run_lightweight_analysis(code: str, chat_id: str) -> None:
    """Fetch, analyze, and send one A-share report to Telegram."""
    try:
        bars = fetch_daily_bars(code)
        snapshot = build_market_snapshot(code, bars)
        report = call_deepseek(snapshot)
        heading = f"📊 {code} 轻量分析（数据日 {snapshot['trade_date']}）\n\n"
        send_telegram_text(chat_id, heading + report)
        logger.info(
            "[TelegramLightweightAnalysis] 分析并发送成功: code=%s date=%s",
            code,
            snapshot["trade_date"],
        )
    except Exception as exc:
        logger.exception(
            "[TelegramLightweightAnalysis] 分析失败: code=%s error=%s",
            code,
            exc,
        )
        try:
            send_telegram_text(
                chat_id,
                f"❌ {code} 分析失败：{str(exc)[:180]}\n请稍后重试。",
            )
        except Exception:
            logger.exception("[TelegramLightweightAnalysis] 失败通知发送失败")


def start_lightweight_analysis(code: str, chat_id: str) -> threading.Thread:
    worker = threading.Thread(
        target=run_lightweight_analysis,
        args=(code, chat_id),
        name=f"telegram-lightweight-{code}",
        daemon=True,
    )
    worker.start()
    return worker
