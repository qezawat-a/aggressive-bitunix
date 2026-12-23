"""Signal generation from REST-polled candles and top-of-book depth.

The bot stays flat unless every gate agrees:

1. tight spread and enough top-of-book liquidity,
2. 15m EMA trend aligned with the 15m VWAP bias,
3. 5m momentum reclaim with volume confirmation,
4. a stop wide enough for normal noise but safely inside the isolated
   liquidation distance for the chosen leverage/tier.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Optional

from bitunix_rest import BitunixREST
from config import Config
from symbol_scanner import EligibleSymbol, as_list, dec

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Candle:
    time: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    base_volume: Decimal
    quote_volume: Decimal

    @classmethod
    def from_api(cls, row: dict[str, Any]) -> "Candle":
        return cls(
            time=int(dec(row.get("time"))),
            open=dec(row.get("open")),
            high=dec(row.get("high")),
            low=dec(row.get("low")),
            close=dec(row.get("close")),
            base_volume=dec(row.get("baseVol")),
            quote_volume=dec(row.get("quoteVol")),
        )


@dataclass
class Signal:
    symbol: str
    action: str  # LONG | SHORT | HOLD
    reason: str
    entry: Optional[Decimal] = None
    stop: Optional[Decimal] = None
    take_profit: Optional[Decimal] = None
    leverage: int = 0
    qty_hint: Optional[Decimal] = None
    atr: Optional[Decimal] = None
    spread_bps: Optional[Decimal] = None
    liquidation_distance_pct: Optional[Decimal] = None
    stop_distance_pct: Optional[Decimal] = None
    checks: dict[str, Any] = field(default_factory=dict)
    failed_gate: str = ""

    @property
    def is_entry(self) -> bool:
        return self.action in {"LONG", "SHORT"}


def parse_candles(data: Any) -> list[Candle]:
    rows = [row for row in as_list(data) if isinstance(row, dict)]
    candles = [Candle.from_api(row) for row in rows]
    candles.sort(key=lambda candle: candle.time)
    return candles


def ema_series(values: list[Decimal], period: int) -> list[Optional[Decimal]]:
    if period <= 0 or len(values) < period:
        return [None] * len(values)
    multiplier = Decimal(2) / Decimal(period + 1)
    out: list[Optional[Decimal]] = [None] * len(values)
    seed = sum(values[:period]) / Decimal(period)
    out[period - 1] = seed
    previous = seed
    for index in range(period, len(values)):
        previous = (values[index] - previous) * multiplier + previous
        out[index] = previous
    return out


def atr(candles: list[Candle], period: int) -> Optional[Decimal]:
    if len(candles) < period + 1:
        return None
    true_ranges: list[Decimal] = []
    for index in range(1, len(candles)):
        high, low = candles[index].high, candles[index].low
        prev_close = candles[index - 1].close
        true_ranges.append(
            max(high - low, abs(high - prev_close), abs(low - prev_close))
        )
    window = true_ranges[-period:]
    return sum(window) / Decimal(len(window))


def vwap(candles: list[Candle], lookback: int) -> Optional[Decimal]:
    window = candles[-lookback:] if lookback > 0 else candles
    base = sum((c.base_volume for c in window), Decimal("0"))
    quote = sum((c.quote_volume for c in window), Decimal("0"))
    if base <= 0:
        return None
    return quote / base


def target_distance(
    entry: Decimal,
    stop_distance: Decimal,
    leverage: int,
    spread_bps: Decimal,
    cfg: Config,
) -> Decimal:
    """TP distance: at least RR * stop, and at least a net ROI after costs."""
    cost_pct = Decimal(2) * cfg.taker_fee_rate + spread_bps / Decimal(10000)
    min_pct = cost_pct + cfg.min_tp_net_roi / Decimal(max(1, leverage))
    return max(stop_distance * cfg.take_profit_rr, entry * min_pct)


def best_bid_ask(depth: Any) -> tuple[Optional[Decimal], Optional[Decimal], Decimal, Decimal]:
    if not isinstance(depth, dict):
        return None, None, Decimal("0"), Decimal("0")

    def levels(raw: Any) -> list[tuple[Decimal, Decimal]]:
        parsed: list[tuple[Decimal, Decimal]] = []
        for level in raw or []:
            if isinstance(level, (list, tuple)) and len(level) >= 2:
                parsed.append((dec(level[0]), dec(level[1])))
        return parsed

    bids = levels(depth.get("bids"))
    asks = levels(depth.get("asks"))
    best_bid = max((p for p, _ in bids), default=None)
    best_ask = min((p for p, _ in asks), default=None)
    bid_qty = next((q for p, q in bids if p == best_bid), Decimal("0"))
    ask_qty = next((q for p, q in asks if p == best_ask), Decimal("0"))
    return best_bid, best_ask, bid_qty, ask_qty


class Strategy:
    def __init__(self, rest: BitunixREST, cfg: Config):
        self.rest = rest
        self.cfg = cfg

    async def evaluate(self, candidate: EligibleSymbol) -> Signal:
        spec = candidate.spec
        symbol = spec.symbol
        k15, k5, depth = await asyncio.gather(
            self.rest.get_klines(symbol, "15m", self.cfg.kline_limit),
            self.rest.get_klines(symbol, "5m", self.cfg.kline_limit),
            self.rest.get_depth(symbol, "5"),
        )
        candles15, candles5 = parse_candles(k15), parse_candles(k5)

        minimum = max(self.cfg.ema_slow, self.cfg.atr_period + 2) + 2
        if len(candles15) < minimum or len(candles5) < minimum:
            return Signal(symbol, "HOLD", "not enough closed candles", failed_gate="candles")

        bid, ask, bid_qty, ask_qty = best_bid_ask(depth)
        if bid is None or ask is None or ask <= bid or bid <= 0:
            return Signal(symbol, "HOLD", "order book unavailable or crossed", failed_gate="book")

        mid = (bid + ask) / Decimal(2)
        spread_bps = (ask - bid) / mid * Decimal(10000)
        top_liquidity = min(bid * bid_qty, ask * ask_qty)

        closes15 = [c.close for c in candles15]
        ema_fast15 = ema_series(closes15, self.cfg.ema_fast)[-1]
        ema_slow15 = ema_series(closes15, self.cfg.ema_slow)[-1]
        vwap15 = vwap(candles15, self.cfg.vwap_lookback)
        close15 = closes15[-1]

        long_trend = bool(
            ema_fast15 is not None
            and ema_slow15 is not None
            and vwap15 is not None
            and ema_fast15 > ema_slow15
            and close15 > vwap15
        )
        short_trend = bool(
            ema_fast15 is not None
            and ema_slow15 is not None
            and vwap15 is not None
            and ema_fast15 < ema_slow15
            and close15 < vwap15
        )

        closes5 = [c.close for c in candles5]
        ema5 = ema_series(closes5, self.cfg.ema_fast)
        current, previous = candles5[-1], candles5[-2]
        current_ema, previous_ema = ema5[-1], ema5[-2]
        volume_window = candles5[-1 - self.cfg.volume_lookback : -1]
        average_volume = (
            sum((c.base_volume for c in volume_window), Decimal("0"))
            / Decimal(len(volume_window))
            if volume_window
            else Decimal("0")
        )
        volume_ok = average_volume > 0 and current.base_volume > average_volume * self.cfg.volume_multiplier

        long_trigger = bool(
            current_ema is not None
            and previous_ema is not None
            and current.close > current_ema
            and (not self.cfg.require_prior_cross or previous.close <= previous_ema)
            and current.close > previous.high
            and volume_ok
        )
        short_trigger = bool(
            current_ema is not None
            and previous_ema is not None
            and current.close < current_ema
            and (not self.cfg.require_prior_cross or previous.close >= previous_ema)
            and current.close < previous.low
            and volume_ok
        )

        checks = {
            "spread_bps": spread_bps,
            "top_liquidity_usdt": top_liquidity,
            "long_trend": long_trend,
            "short_trend": short_trend,
            "long_trigger": long_trigger,
            "short_trigger": short_trigger,
            "volume_ok": volume_ok,
        }

        if spread_bps > self.cfg.max_spread_bps:
            return Signal(
                symbol,
                "HOLD",
                f"spread {spread_bps:.2f}bps too wide",
                checks=checks,
                failed_gate="spread",
            )
        if top_liquidity < self.cfg.min_top_book_usdt:
            return Signal(
                symbol,
                "HOLD",
                f"top-of-book liquidity {top_liquidity:.2f} USDT too thin",
                checks=checks,
                failed_gate="liquidity",
            )

        if long_trend and long_trigger:
            action = "LONG"
            entry = ask
        elif short_trend and short_trigger:
            action = "SHORT"
            entry = bid
        else:
            return Signal(
                symbol,
                "HOLD",
                "no aligned 15m trend + 5m reclaim trigger",
                spread_bps=spread_bps,
                checks=checks,
                failed_gate="trend_trigger",
            )

        atr5 = atr(candles5, self.cfg.atr_period)
        if atr5 is None or atr5 <= 0:
            return Signal(symbol, "HOLD", "ATR unavailable", checks=checks, failed_gate="atr")

        stop_distance = max(atr5 * self.cfg.atr_stop_mult, entry * self.cfg.min_stop_pct)
        stop_distance = min(stop_distance, entry * self.cfg.max_stop_pct)
        stop_distance_pct = stop_distance / entry

        leverage = max(1, candidate.leverage)
        maintenance = candidate.maintenance_margin_rate
        liquidation_fraction = (
            Decimal(1) / Decimal(leverage)
            - maintenance
            - Decimal(2) * self.cfg.taker_fee_rate
        )
        checks["liquidation_fraction"] = liquidation_fraction

        if liquidation_fraction <= 0:
            return Signal(
                symbol,
                "HOLD",
                "maintenance margin + fees consume the isolated margin at this leverage",
                checks=checks,
                failed_gate="liquidation",
            )
        if stop_distance_pct > liquidation_fraction * self.cfg.max_stop_to_liq_fraction:
            return Signal(
                symbol,
                "HOLD",
                (
                    f"stop {stop_distance_pct:.4%} is not safely inside liquidation "
                    f"distance {liquidation_fraction:.4%}"
                ),
                spread_bps=spread_bps,
                checks=checks,
                failed_gate="liquidation",
            )

        tp_distance = target_distance(
            entry, stop_distance, leverage, spread_bps, self.cfg
        )
        if action == "LONG":
            stop = entry - stop_distance
            take_profit = entry + tp_distance
        else:
            stop = entry + stop_distance
            take_profit = entry - tp_distance

        if stop <= 0 or take_profit <= 0:
            return Signal(
                symbol,
                "HOLD",
                "computed stop/target is not positive",
                checks=checks,
                failed_gate="invalid_prices",
            )

        return Signal(
            symbol=symbol,
            action=action,
            reason="15m trend + VWAP alignment, 5m reclaim with volume",
            entry=entry,
            stop=stop,
            take_profit=take_profit,
            leverage=leverage,
            qty_hint=candidate.qty,
            atr=atr5,
            spread_bps=spread_bps,
            liquidation_distance_pct=liquidation_fraction,
            stop_distance_pct=stop_distance_pct,
            checks=checks,
            failed_gate="entry",
        )
