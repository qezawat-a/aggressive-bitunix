"""Dynamic low-minimum symbol scanner.

The scan answers one question: with the available margin, this symbol's maximum
leverage and the exchange minimums, can we actually place a valid order?

    affordable_notional = available_balance * 0.96 * max_leverage

A symbol is eligible only when the rounded quantity is at least
``minTradeVolume`` (the API's minimum opening amount in base currency).
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR
from typing import Any, Iterable

from bitunix_rest import BitunixREST
from config import Config

log = logging.getLogger(__name__)


def as_list(data: Any) -> list[Any]:
    """Tolerate the envelope returning either a list or a wrapper object."""
    if data is None:
        return []
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("list", "rows", "symbols", "tradingPairs", "orderList", "positionList"):
            value = data.get(key)
            if isinstance(value, list):
                return value
        return [data]
    return []


def dec(value: Any, default: str = "0") -> Decimal:
    try:
        if value is None or value == "":
            return Decimal(default)
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return Decimal(default)


def step_from_precision(precision: Any, default: int = 8) -> Decimal:
    """The docs define the precision fields as a number of decimals.

    Some deployments return the step itself (e.g. ``0.001``) instead of a
    decimal count; values strictly between 0 and 1 are treated as a step.
    """
    value = dec(precision, str(default))
    if Decimal("0") < value < Decimal("1"):
        return value
    try:
        decimals = int(value)
    except (ValueError, InvalidOperation):
        decimals = default
    decimals = max(0, min(decimals, 18))
    return Decimal(1).scaleb(-decimals)


@dataclass(frozen=True)
class SymbolSpec:
    symbol: str
    base: str
    quote: str
    min_trade_volume: Decimal
    max_leverage: int
    min_leverage: int
    qty_step: Decimal
    price_tick: Decimal
    max_market_order_volume: Decimal
    symbol_status: str
    api_supported: bool

    @classmethod
    def from_api(cls, row: dict[str, Any]) -> "SymbolSpec":
        return cls(
            symbol=str(row.get("symbol", "")).upper(),
            base=str(row.get("base", "")),
            quote=str(row.get("quote", "")),
            min_trade_volume=dec(row.get("minTradeVolume")),
            max_leverage=int(dec(row.get("maxLeverage"), "0")),
            min_leverage=int(dec(row.get("minLeverage"), "1")),
            qty_step=step_from_precision(row.get("basePrecision"), 8),
            price_tick=step_from_precision(row.get("quotePrecision"), 8),
            max_market_order_volume=dec(row.get("maxMarketOrderVolume"), "0"),
            symbol_status=str(row.get("symbolStatus", "")).upper(),
            api_supported=bool(row.get("isApiSupported", False)),
        )

    @property
    def tradable(self) -> bool:
        return (
            self.symbol_status == "OPEN"
            and self.api_supported
            and self.max_leverage > 0
            and self.min_trade_volume > 0
            and self.qty_step > 0
        )

    def round_qty(self, qty: Decimal) -> Decimal:
        if qty <= 0 or self.qty_step <= 0:
            return Decimal("0")
        return (qty / self.qty_step).to_integral_value(rounding=ROUND_FLOOR) * self.qty_step

    def round_price(self, price: Decimal, rounding: str = ROUND_FLOOR) -> Decimal:
        if price <= 0 or self.price_tick <= 0:
            return Decimal("0")
        return (price / self.price_tick).to_integral_value(rounding=rounding) * self.price_tick

    @property
    def qty_decimals(self) -> int:
        return max(0, -self.qty_step.as_tuple().exponent)

    @property
    def price_decimals(self) -> int:
        return max(0, -self.price_tick.as_tuple().exponent)

    def qty_str(self, qty: Decimal) -> str:
        return f"{self.round_qty(qty):.{self.qty_decimals}f}"

    def price_str(self, price: Decimal, rounding: str = ROUND_FLOOR) -> str:
        return f"{self.round_price(price, rounding):.{self.price_decimals}f}"


@dataclass
class EligibleSymbol:
    spec: SymbolSpec
    price: Decimal
    leverage: int
    affordable_notional: Decimal
    qty: Decimal
    tier_level: int = 0
    maintenance_margin_rate: Decimal = Decimal("0.01")
    tier_note: str = ""

    @property
    def notional(self) -> Decimal:
        return self.qty * self.price

    @property
    def min_notional(self) -> Decimal:
        return self.spec.min_trade_volume * self.price


@dataclass
class BalanceSnapshot:
    available: Decimal
    source: str


@dataclass
class ScanResult:
    balance: BalanceSnapshot
    eligible: list[EligibleSymbol] = field(default_factory=list)
    total_contracts: int = 0
    usdt_contracts: int = 0
    rejected: int = 0


class SymbolScanner:
    def __init__(self, rest: BitunixREST, cfg: Config):
        self.rest = rest
        self.cfg = cfg

    async def get_available_balance(self) -> BalanceSnapshot:
        if self.cfg.is_paper:
            return BalanceSnapshot(self.cfg.paper_balance, "paper")
        account = await self.rest.get_single_account()
        return BalanceSnapshot(dec(account.get("available")), "live")

    async def _tier_for(
        self, spec: SymbolSpec, notional: Decimal
    ) -> tuple[int, Decimal, str, int]:
        if not self.cfg.has_credentials:
            return 0, Decimal("0.01"), "", 0
        try:
            tiers = as_list(await self.rest.get_position_tiers(spec.symbol))
        except Exception as exc:  # one symbol must not kill the whole scan
            log.warning("position tiers unavailable for %s: %s", spec.symbol, exc)
            return 0, Decimal("0.01"), "tier lookup failed; assumed 1% MMR", 0

        parsed: list[dict[str, Decimal]] = []
        for tier in tiers:
            if not isinstance(tier, dict):
                continue
            parsed.append(
                {
                    "level": dec(tier.get("level")),
                    "start": dec(tier.get("startValue")),
                    "end": dec(tier.get("endValue")),
                    "leverage": dec(tier.get("leverage")),
                    "mmr": dec(tier.get("maintenanceMarginRate")),
                }
            )
        if not parsed:
            return 0, Decimal("0.01"), "empty tier list; assumed 1% MMR", 0

        chosen = next(
            (t for t in parsed if t["start"] <= notional <= t["end"]),
            min(parsed, key=lambda t: t["start"]),
        )
        return (
            int(chosen["level"]),
            chosen["mmr"],
            "",
            int(chosen["leverage"]),
        )

    async def scan(self, balance: BalanceSnapshot | None = None) -> ScanResult:
        if balance is None:
            balance = await self.get_available_balance()

        pairs_raw, tickers_raw = await asyncio.gather(
            self.rest.get_trading_pairs(),
            self.rest.get_tickers(),
        )
        pairs = [p for p in as_list(pairs_raw) if isinstance(p, dict)]
        if isinstance(tickers_raw, dict) and "symbol" not in tickers_raw:
            tickers = {
                str(symbol).upper(): row
                for symbol, row in tickers_raw.items()
                if isinstance(row, dict)
            }
        else:
            tickers = {
                str(t.get("symbol", "")).upper(): t
                for t in as_list(tickers_raw)
                if isinstance(t, dict)
            }

        price_map: dict[str, Decimal] = {}
        for symbol, ticker in tickers.items():
            price = dec(ticker.get("lastPrice") or ticker.get("last"))
            if price > 0:
                price_map[symbol] = price

        specs: list[SymbolSpec] = []
        for row in pairs:
            spec = SymbolSpec.from_api(row)
            if spec.quote != self.cfg.margin_coin:
                continue
            if self.cfg.symbol_whitelist and spec.symbol not in self.cfg.symbol_whitelist:
                continue
            specs.append(spec)

        prelim: list[tuple[SymbolSpec, Decimal, int, Decimal, Decimal]] = []
        for spec in specs:
            price = price_map.get(spec.symbol, Decimal("0"))
            if not spec.tradable or price <= 0:
                continue
            leverage = spec.max_leverage
            if self.cfg.leverage_cap > 0:
                leverage = min(leverage, self.cfg.leverage_cap)
            if leverage <= 0:
                continue
            affordable = balance.available * self.cfg.balance_buffer * Decimal(leverage)
            qty = spec.round_qty(affordable / price)
            if qty <= 0 or qty < spec.min_trade_volume:
                continue
            if spec.max_market_order_volume > 0 and qty > spec.max_market_order_volume:
                qty = spec.round_qty(spec.max_market_order_volume)
            if qty <= 0 or qty < spec.min_trade_volume:
                continue
            prelim.append((spec, price, leverage, affordable, qty))

        semaphore = asyncio.Semaphore(max(1, self.cfg.tier_lookup_concurrency))

        async def build(item: tuple[SymbolSpec, Decimal, int, Decimal, Decimal]) -> EligibleSymbol:
            spec, price, leverage, affordable, qty = item
            async with semaphore:
                level, mmr, note, tier_leverage = await self._tier_for(spec, qty * price)
            # The tier can cap leverage below the symbol maximum. Recompute once
            # with the effective leverage so the sizing is honest.
            effective = leverage
            if tier_leverage > 0:
                effective = min(effective, tier_leverage)
            if effective != leverage:
                affordable = balance.available * self.cfg.balance_buffer * Decimal(effective)
                qty = spec.round_qty(affordable / price)
                if spec.max_market_order_volume > 0 and qty > spec.max_market_order_volume:
                    qty = spec.round_qty(spec.max_market_order_volume)
                if qty <= 0 or qty < spec.min_trade_volume:
                    return EligibleSymbol(
                        spec=spec,
                        price=price,
                        leverage=effective,
                        affordable_notional=affordable,
                        qty=Decimal("0"),
                        tier_level=level,
                        maintenance_margin_rate=mmr,
                        tier_note=note or "below minimum after tier leverage",
                    )
            return EligibleSymbol(
                spec=spec,
                price=price,
                leverage=effective,
                affordable_notional=affordable,
                qty=qty,
                tier_level=level,
                maintenance_margin_rate=mmr,
                tier_note=note,
            )

        built = await asyncio.gather(*(build(item) for item in prelim)) if prelim else []
        eligible = [item for item in built if item.qty >= item.spec.min_trade_volume and item.qty > 0]
        eligible.sort(key=lambda item: (item.notional, item.leverage), reverse=True)

        return ScanResult(
            balance=balance,
            eligible=eligible,
            total_contracts=len(pairs),
            usdt_contracts=len(specs),
            rejected=len(prelim) - len(eligible),
        )

    def format_report(self, result: ScanResult, top: int | None = None) -> str:
        shown = result.eligible if top is None or top <= 0 else result.eligible[:top]
        lines = [
            "",
            "=" * 100,
            "BITUNIX SYMBOL SCAN",
            "=" * 100,
            f"available balance : {result.balance.available} {self.cfg.margin_coin} "
            f"({result.balance.source})",
            f"buffer            : {self.cfg.balance_buffer} "
            f"(~{100 - self.cfg.balance_buffer * 100}% kept for taker fees)",
            f"max spread gate   : {self.cfg.max_spread_bps} bps",
            f"contracts         : {result.total_contracts} total, "
            f"{result.usdt_contracts} {self.cfg.margin_coin} pairs, "
            f"{len(result.eligible)} eligible, {result.rejected} rejected after sizing",
        ]
        if len(shown) < len(result.eligible):
            lines.append(f"showing           : top {len(shown)} of {len(result.eligible)} eligible")
        lines.extend(
            [
                "-" * 100,
                f"{'SYMBOL':<16}{'PRICE':>14}{'LEV':>6}{'MIN QTY':>14}"
                f"{'ORDER QTY':>16}{'NOTIONAL':>14}{'TIER':>6}{'MMR':>8}",
                "-" * 100,
            ]
        )
        if not result.eligible:
            lines.append(
                "No symbol is affordable/minimum-sized with this balance. "
                "Lower leverage cap or increase balance."
            )
        for item in shown:
            lines.append(
                f"{item.spec.symbol:<16}{item.price:>14.8g}{item.leverage:>6}"
                f"{item.spec.qty_str(item.spec.min_trade_volume):>14}"
                f"{item.spec.qty_str(item.qty):>16}"
                f"{item.notional:>14.6g}{item.tier_level:>6}"
                f"{item.maintenance_margin_rate:>8.4%}"
            )
            if item.tier_note:
                lines.append(f"    note: {item.tier_note}")
        if len(shown) < len(result.eligible):
            lines.append(
                f"... {len(result.eligible) - len(shown)} more eligible symbols "
                f"not shown (use --top 0 for all)"
            )
        lines.append("=" * 100)
        return "\n".join(lines)


def rank_candidates(items: Iterable[EligibleSymbol], limit: int) -> list[EligibleSymbol]:
    return list(items)[: max(0, limit)]
