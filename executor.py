"""Order execution and account state.

Single-position mode is enforced here: no new entry is submitted while any
position or pending order exists. Margin mode is ISOLATION and leverage is the
verified maximum for the symbol/tier before the order is placed.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from typing import Any, Optional

from bitunix_rest import (
    PLACE_ORDER,
    BitunixAPIError,
    BitunixREST,
)
from config import Config
from strategy import Signal
from symbol_scanner import EligibleSymbol, as_list, dec

log = logging.getLogger(__name__)


@dataclass
class AccountState:
    available: Decimal = Decimal("0")
    positions: list[dict[str, Any]] = field(default_factory=list)
    pending_orders: list[dict[str, Any]] = field(default_factory=list)
    source: str = "paper"
    updated_at: float = 0.0

    @property
    def has_position(self) -> bool:
        return any(dec(p.get("qty")) > 0 for p in self.positions)

    @property
    def has_pending_entry(self) -> bool:
        return bool(self.pending_orders)


@dataclass
class ExecutionResult:
    executed: bool
    dry_run: bool
    reason: str
    order: Optional[dict[str, Any]] = None
    order_handled: bool = False


class Executor:
    def __init__(self, rest: BitunixREST, cfg: Config, state: AccountState):
        self.rest = rest
        self.cfg = cfg
        self.state = state
        self._log_lock = asyncio.Lock()
        self._dry_run_cooldown: dict[str, float] = {}
        self._closed_positions: set[str] = set()

    # -- state -------------------------------------------------------------
    async def refresh_state(self) -> AccountState:
        if self.cfg.is_paper:
            self.state.available = self.cfg.paper_balance
            self.state.positions = []
            self.state.pending_orders = []
            self.state.source = "paper"
            self.state.updated_at = time.time()
            return self.state

        account, positions, orders = await asyncio.gather(
            self.rest.get_single_account(),
            self.rest.get_pending_positions(),
            self.rest.get_pending_orders(),
        )
        self.state.available = dec(account.get("available"))
        self.state.positions = [
            p for p in as_list(positions) if isinstance(p, dict) and dec(p.get("qty")) > 0
        ]
        self.state.pending_orders = [
            o for o in as_list(orders) if isinstance(o, dict)
        ]
        self.state.source = "live"
        self.state.updated_at = time.time()
        return self.state

    async def has_exposure(self) -> bool:
        if self.cfg.is_paper:
            return False
        return self.state.has_position or self.state.has_pending_entry

    # -- telemetry ---------------------------------------------------------
    async def log_event(self, event: str, payload: dict[str, Any]) -> None:
        record = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "event": event,
            **payload,
        }
        line = json.dumps(record, default=str, separators=(",", ":"))
        async with self._log_lock:
            try:
                self.cfg.trades_file.parent.mkdir(parents=True, exist_ok=True)
                with self.cfg.trades_file.open("a", encoding="utf-8") as handle:
                    handle.write(line + "\n")
            except OSError as exc:
                log.warning("could not write trades file %s: %s", self.cfg.trades_file, exc)
        log.info("telemetry %s", line)

    async def record_position_close(self, position: dict[str, Any], source: str) -> None:
        position_id = str(position.get("positionId") or position.get("id") or "")
        if position_id and position_id in self._closed_positions:
            return
        if position_id:
            self._closed_positions.add(position_id)
        realized = dec(position.get("realizedPNL"))
        outcome = "WIN" if realized > 0 else "LOSS" if realized < 0 else "BREAKEVEN"
        await self.log_event(
            "position_close",
            {
                "source": source,
                "positionId": position_id,
                "symbol": position.get("symbol"),
                "side": position.get("side"),
                "qty": position.get("qty"),
                "realizedPNL": str(realized),
                "outcome": outcome,
                "marginMode": position.get("marginMode"),
                "leverage": position.get("leverage"),
            },
        )

    # -- execution ---------------------------------------------------------
    def _price_with_side_guard(
        self,
        candidate: EligibleSymbol,
        side: str,
        entry: Decimal,
        price: Decimal,
        *,
        is_take_profit: bool,
    ) -> tuple[Decimal, str]:
        spec = candidate.spec
        tick = spec.price_tick
        # Round the target away from entry and the stop away from entry so
        # tick rounding never shrinks the intended distance.
        rounding = (
            ROUND_CEILING
            if (side == "BUY") == is_take_profit
            else ROUND_FLOOR
        )
        rounded = spec.round_price(price, rounding)

        if side == "BUY":
            if is_take_profit and rounded <= entry:
                rounded = spec.round_price(entry + tick, ROUND_CEILING)
            if not is_take_profit and rounded >= entry:
                rounded = spec.round_price(entry - tick, ROUND_FLOOR)
        else:
            if is_take_profit and rounded >= entry:
                rounded = spec.round_price(entry - tick, ROUND_FLOOR)
            if not is_take_profit and rounded <= entry:
                rounded = spec.round_price(entry + tick, ROUND_CEILING)
        if rounded <= 0:
            rounded = tick
        return rounded, rounding

    async def execute(self, signal: Signal, candidate: EligibleSymbol) -> ExecutionResult:
        if not signal.is_entry:
            return ExecutionResult(False, self.cfg.dry_run, "not an entry signal")

        if await self.has_exposure():
            return ExecutionResult(
                False, self.cfg.dry_run, "position or pending order already exists"
            )

        available = self.state.available
        if available <= 0:
            return ExecutionResult(False, self.cfg.dry_run, "available balance is zero")

        entry = signal.entry or candidate.price
        leverage = max(1, min(candidate.leverage, candidate.spec.max_leverage))
        raw_qty = available * self.cfg.balance_buffer * Decimal(leverage) / entry
        qty = candidate.spec.round_qty(raw_qty)
        if candidate.spec.max_market_order_volume > 0:
            qty = min(qty, candidate.spec.round_qty(candidate.spec.max_market_order_volume))
        if qty <= 0 or qty < candidate.spec.min_trade_volume:
            return ExecutionResult(
                False,
                self.cfg.dry_run,
                f"qty {qty} below minimum {candidate.spec.min_trade_volume}",
            )

        side = "BUY" if signal.action == "LONG" else "SELL"
        tp, tp_rounding = self._price_with_side_guard(
            candidate, side, entry, signal.take_profit or entry, is_take_profit=True
        )
        sl, sl_rounding = self._price_with_side_guard(
            candidate, side, entry, signal.stop or entry, is_take_profit=False
        )

        stop_distance = abs(entry - sl)
        tp_distance = abs(tp - entry)
        if stop_distance <= 0:
            return ExecutionResult(False, self.cfg.dry_run, "rounded stop equals entry")
        cost_pct = (
            Decimal(2) * self.cfg.taker_fee_rate
            + (signal.spread_bps or Decimal("0")) / Decimal(10000)
        )
        if stop_distance / entry < cost_pct * self.cfg.min_stop_cost_multiple:
            return ExecutionResult(
                False,
                self.cfg.dry_run,
                (
                    f"stop {stop_distance / entry:.4%} too tight versus "
                    f"fees+spread {cost_pct:.4%}"
                ),
            )
        if tp_distance < stop_distance * self.cfg.min_rr_after_rounding:
            return ExecutionResult(
                False,
                self.cfg.dry_run,
                (
                    f"rounded R:R {tp_distance / stop_distance:.2f} "
                    f"< {self.cfg.min_rr_after_rounding}"
                ),
            )

        client_id = "bxa" + uuid.uuid4().hex[:20]
        order: dict[str, Any] = {
            "symbol": candidate.spec.symbol,
            "qty": candidate.spec.qty_str(qty),
            "side": side,
            "tradeSide": "OPEN",
            "orderType": "MARKET",
            "clientId": client_id,
            "tpPrice": candidate.spec.price_str(tp, tp_rounding),
            "tpStopType": self.cfg.tp_stop_type,
            "tpOrderType": self.cfg.tp_order_type,
            "slPrice": candidate.spec.price_str(sl, sl_rounding),
            "slStopType": self.cfg.sl_stop_type,
            "slOrderType": self.cfg.sl_order_type,
        }

        setup_previews: list[dict[str, Any]] = []
        if self.cfg.has_credentials:
            current: dict[str, Any] | None
            try:
                current = await self.rest.get_leverage_margin_mode(candidate.spec.symbol)
            except BitunixAPIError as exc:
                log.warning("could not query leverage/margin mode: %s", exc)
                current = None
            if current is None:
                if not self.cfg.dry_run:
                    return ExecutionResult(
                        False,
                        False,
                        "could not verify leverage/margin mode; refusing to order",
                    )
            else:
                current_mode = str(current.get("marginMode", ""))
                current_leverage = int(dec(current.get("leverage")))
                if current_mode != self.cfg.margin_mode:
                    setup_previews.append(
                        self.rest.signed_preview(
                            "POST",
                            "/api/v1/futures/account/change_margin_mode",
                            body={
                                "marginMode": self.cfg.margin_mode,
                                "symbol": candidate.spec.symbol,
                                "marginCoin": self.cfg.margin_coin,
                            },
                        )
                    )
                    if not self.cfg.dry_run:
                        await self.rest.change_margin_mode(
                            candidate.spec.symbol, self.cfg.margin_mode
                        )
                if current_leverage != leverage:
                    setup_previews.append(
                        self.rest.signed_preview(
                            "POST",
                            "/api/v1/futures/account/change_leverage",
                            body={
                                "marginCoin": self.cfg.margin_coin,
                                "symbol": candidate.spec.symbol,
                                "leverage": leverage,
                            },
                        )
                    )
                    if not self.cfg.dry_run:
                        await self.rest.change_leverage(candidate.spec.symbol, leverage)

        preview = self.rest.signed_preview("POST", PLACE_ORDER, body=order)

        if self.cfg.dry_run:
            now = time.monotonic()
            last = self._dry_run_cooldown.get(candidate.spec.symbol, 0.0)
            if now - last < 300:
                return ExecutionResult(False, True, "dry-run cooldown for this symbol", order)
            self._dry_run_cooldown[candidate.spec.symbol] = now
            for item in setup_previews:
                log.info("DRY-RUN setup request %s", json.dumps(item, indent=2))
            log.info("DRY-RUN PLACE_ORDER payload %s", json.dumps(preview, indent=2))
            await self.log_event(
                "dry_run_order",
                {
                    "symbol": candidate.spec.symbol,
                    "action": signal.action,
                    "qty": order["qty"],
                    "leverage": leverage,
                    "entry": str(entry),
                    "tpPrice": order["tpPrice"],
                    "slPrice": order["slPrice"],
                    "payload": preview,
                },
            )
            return ExecutionResult(
                False, True, "dry-run: signed order logged", order, order_handled=True
            )

        try:
            result = await self.rest.place_order(order)
        except BitunixAPIError as exc:
            log.error("place_order failed: %s", exc)
            await self.log_event(
                "order_rejected",
                {"symbol": candidate.spec.symbol, "error": str(exc), "order": order},
            )
            return ExecutionResult(False, False, f"place_order failed: {exc}", order)

        log.info("order placed: %s", result)
        await self.log_event(
            "order_submitted",
            {
                "symbol": candidate.spec.symbol,
                "action": signal.action,
                "qty": order["qty"],
                "leverage": leverage,
                "tpPrice": order["tpPrice"],
                "slPrice": order["slPrice"],
                "response": result,
            },
        )
        await self.refresh_state()
        return ExecutionResult(True, False, "order submitted", order, order_handled=True)

    async def flash_close(self, position_id: str) -> bool:
        preview = self.rest.signed_preview(
            "POST", "/api/v1/futures/trade/flash_close_position", body={"positionId": position_id}
        )
        if self.cfg.dry_run or self.cfg.is_paper:
            log.info("DRY-RUN FLASH_CLOSE %s", json.dumps(preview, indent=2))
            return False
        await self.rest.flash_close_position(position_id)
        await self.refresh_state()
        return True
