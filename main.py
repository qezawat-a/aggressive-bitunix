"""Entry point: REST polling signal loop + WebSocket monitor in one asyncio app.

Examples
--------
    python main.py --scan-only          # startup symbol report, then exit
    python main.py --once              # one full poll/evaluate cycle
    python main.py                     # continuous paper/dry-run loop
    DRY_RUN=false python main.py       # live orders (only with credentials)
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import signal
import time
from collections import Counter
from dataclasses import replace
from decimal import Decimal
from typing import Any

from bitunix_rest import BitunixREST
from bitunix_ws import BitunixWebSocket
from config import Config
from executor import AccountState, Executor
from strategy import Signal, Strategy
from symbol_scanner import EligibleSymbol, SymbolScanner, as_list, dec

log = logging.getLogger("agent")


def configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-8s %(name)-22s %(message)s",
        force=True,
    )
    logging.getLogger("websockets").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)


def _upsert(rows: list[dict[str, Any]], key: str, item: dict[str, Any]) -> None:
    value = item.get(key)
    for index, row in enumerate(rows):
        if row.get(key) == value:
            rows[index] = item
            return
    rows.append(item)


def _counts_text(counter: Counter[str]) -> str:
    return ", ".join(f"{name}={count}" for name, count in counter.most_common()) or "none"


class Agent:
    def __init__(self, cfg: Config, top_n: int | None = None):
        self.cfg = cfg
        self.top_n = top_n
        self.rest = BitunixREST(cfg)
        self.scanner = SymbolScanner(self.rest, cfg)
        self.strategy = Strategy(self.rest, cfg)
        self.state = AccountState(available=cfg.paper_balance)
        self.executor = Executor(self.rest, cfg, self.state)
        self.stop = asyncio.Event()
        self.eligible: list[EligibleSymbol] = []
        self._cursor = 0
        self.gate_counts: Counter[str] = Counter()
        self.public_ws: BitunixWebSocket | None = None
        self.private_ws: BitunixWebSocket | None = None
        self.public_cache: dict[str, Any] = {}

    # -- websocket handlers ------------------------------------------------
    async def on_public(self, message: dict[str, Any]) -> None:
        channel = str(message.get("ch", ""))
        if channel.startswith("market_kline") or channel.startswith("depth"):
            self.public_cache[channel] = message
            log.debug("public %s update", channel)

    async def on_private(self, message: dict[str, Any]) -> None:
        channel = str(message.get("ch", ""))
        data = message.get("data")
        items = data if isinstance(data, list) else [data] if isinstance(data, dict) else []

        for item in items:
            if not isinstance(item, dict):
                continue
            if channel == "balance":
                if str(item.get("coin", "")).upper() == self.cfg.margin_coin.upper():
                    self.state.available = dec(item.get("available"))
                    log.info("balance update: available=%s", self.state.available)
            elif channel == "position":
                event = str(item.get("event", "")).upper()
                qty = dec(item.get("qty"))
                if event == "CLOSE" or qty <= 0:
                    await self.executor.record_position_close(item, "ws:position")
                    position_id = item.get("positionId")
                    self.state.positions = [
                        p for p in self.state.positions if p.get("positionId") != position_id
                    ]
                    log.info("position closed: %s", item.get("symbol"))
                else:
                    _upsert(self.state.positions, "positionId", item)
                    log.info(
                        "position %s %s qty=%s pnl=%s",
                        event,
                        item.get("symbol"),
                        item.get("qty"),
                        item.get("unrealizedPNL"),
                    )
            elif channel == "order":
                event = str(item.get("event", "")).upper()
                status = str(item.get("orderStatus", "")).upper()
                if event == "CLOSE" or status in {
                    "FILLED",
                    "CANCELED",
                    "PART_FILLED_CANCELED",
                }:
                    self.state.pending_orders = [
                        o
                        for o in self.state.pending_orders
                        if o.get("orderId") != item.get("orderId")
                    ]
                else:
                    _upsert(self.state.pending_orders, "orderId", item)
                log.info(
                    "order %s %s status=%s", event, item.get("symbol"), status
                )
            elif channel == "tpsl":
                log.info(
                    "tpsl %s %s status=%s",
                    item.get("event"),
                    item.get("symbol"),
                    item.get("status"),
                )
                if str(item.get("status", "")).upper() == "FILLED":
                    await self.executor.log_event(
                        "tpsl_triggered",
                        {
                            "positionId": item.get("positionId"),
                            "orderId": item.get("orderId"),
                            "symbol": item.get("symbol"),
                            "side": item.get("side"),
                            "tpPrice": item.get("tpPrice"),
                            "slPrice": item.get("slPrice"),
                        },
                    )

    async def reconcile(self) -> None:
        try:
            await self.executor.refresh_state()
            log.info(
                "reconciled via REST: available=%s positions=%d pending=%d",
                self.state.available,
                len(self.state.positions),
                len(self.state.pending_orders),
            )
        except Exception:
            log.exception("REST reconciliation failed")

    # -- startup -----------------------------------------------------------
    async def scan_symbols(self, *, report: bool = True) -> None:
        balance = await self.scanner.get_available_balance()
        result = await self.scanner.scan(balance)
        # The scanner ranks by affordable notional for the report. For actual
        # evaluation, prefer symbols whose maximum leverage still leaves room
        # for a noise-sized stop inside the liquidation distance.
        self.eligible = sorted(
            result.eligible,
            key=lambda c: (
                Decimal(1) / Decimal(max(1, c.leverage)) - c.maintenance_margin_rate,
                c.notional,
            ),
            reverse=True,
        )
        if report:
            print(self.scanner.format_report(result, top=self.top_n))
        else:
            log.info(
                "scan refreshed: available=%s %s (%s), %d eligible",
                result.balance.available,
                self.cfg.margin_coin,
                result.balance.source,
                len(result.eligible),
            )
        if self.eligible and self.public_ws is not None:
            await self.public_ws.set_public_symbol(self.eligible[0].spec.symbol)

    # -- REST polling loop -------------------------------------------------
    async def trading_loop(self, max_cycles: int | None = None) -> None:
        cycles = 0
        next_scan = (
            time.monotonic() + self.cfg.scan_refresh_seconds if self.eligible else 0.0
        )
        while not self.stop.is_set():
            if max_cycles is not None and cycles >= max_cycles:
                return
            cycles += 1

            try:
                await self.executor.refresh_state()
            except Exception:
                log.exception("account refresh failed")
                await self._sleep_or_stop(self.cfg.poll_interval_seconds)
                continue

            now = time.monotonic()
            if now >= next_scan or not self.eligible:
                try:
                    await self.scan_symbols(report=False)
                    next_scan = now + self.cfg.scan_refresh_seconds
                except Exception:
                    log.exception("symbol scan failed")
                    await self._sleep_or_stop(self.cfg.poll_interval_seconds)
                    continue

            if await self.executor.has_exposure():
                log.info(
                    "exposure open (positions=%d pending=%d); monitoring only",
                    len(self.state.positions),
                    len(self.state.pending_orders),
                )
                await self._sleep_or_stop(self.cfg.poll_interval_seconds)
                continue

            if not self.eligible:
                log.warning("no eligible symbols at current balance")
                await self._sleep_or_stop(self.cfg.poll_interval_seconds)
                continue

            total = len(self.eligible)
            start = self._cursor % total
            ordered = [self.eligible[(start + i) % total] for i in range(total)]
            log.info(
                "cycle %d: available=%s %s (%s), max_spread=%s bps, evaluating %d of %d symbols",
                cycles,
                self.state.available,
                self.cfg.margin_coin,
                self.state.source,
                self.cfg.max_spread_bps,
                min(self.cfg.max_symbols_per_cycle, total),
                total,
            )
            cycle_counts: Counter[str] = Counter()
            evaluated = 0
            for candidate in ordered:
                if self.stop.is_set() or evaluated >= self.cfg.max_symbols_per_cycle:
                    break
                evaluated += 1
                try:
                    signal: Signal = await self.strategy.evaluate(candidate)
                except Exception:
                    cycle_counts["error"] += 1
                    log.exception("strategy failed for %s", candidate.spec.symbol)
                    continue
                gate = signal.failed_gate or ("entry" if signal.is_entry else "unknown")
                cycle_counts[gate] += 1
                log.info(
                    "signal %-12s %-4s gate=%-14s %s",
                    candidate.spec.symbol,
                    signal.action,
                    gate,
                    signal.reason,
                )
                if not signal.is_entry:
                    continue
                if self.public_ws is not None:
                    await self.public_ws.set_public_symbol(candidate.spec.symbol)
                try:
                    result = await self.executor.execute(signal, candidate)
                except Exception:
                    log.exception("execution failed for %s", candidate.spec.symbol)
                    continue
                log.info(
                    "execution %s dry_run=%s: %s",
                    candidate.spec.symbol,
                    result.dry_run,
                    result.reason,
                )
                if result.order_handled:
                    break
            self.gate_counts.update(cycle_counts)
            log.info(
                "gate summary: %s | cumulative: %s",
                _counts_text(cycle_counts),
                _counts_text(self.gate_counts),
            )
            self._cursor = (start + evaluated) % total

            await self._sleep_or_stop(self.cfg.poll_interval_seconds)

    async def _sleep_or_stop(self, seconds: float) -> None:
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self.stop.wait(), timeout=seconds)

    # -- app ---------------------------------------------------------------
    async def run(self, *, once: bool = False, minutes: float | None = None) -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError):
                loop.add_signal_handler(sig, self.stop.set)

        log.info(
            "starting: dry_run=%s paper=%s margin_coin=%s balance=%s max_spread=%sbps",
            self.cfg.dry_run,
            self.cfg.is_paper,
            self.cfg.margin_coin,
            self.cfg.paper_balance if self.cfg.is_paper else "live",
            self.cfg.max_spread_bps,
        )
        if self.cfg.is_paper:
            log.warning(
                "no API credentials: PAPER mode with live public market data; "
                "private channels and live orders are disabled"
            )

        try:
            await self.scan_symbols(report=True)
        except Exception:
            log.exception("initial symbol scan failed; the trading loop will retry")

        self.public_ws = BitunixWebSocket(
            self.cfg.public_ws_url,
            self.cfg,
            private=False,
            on_message=self.on_public,
            name="public",
        )
        await self.public_ws.start()

        if self.cfg.has_credentials:
            self.private_ws = BitunixWebSocket(
                self.cfg.private_ws_url,
                self.cfg,
                private=True,
                on_message=self.on_private,
                on_reconnect=self.reconcile,
                name="private",
            )
            await self.private_ws.subscribe_private()
            await self.private_ws.start()

        timer: asyncio.Task[None] | None = None
        if minutes:
            async def _timer() -> None:
                await asyncio.sleep(minutes * 60)
                self.stop.set()

            timer = asyncio.create_task(_timer())

        try:
            await self.trading_loop(max_cycles=1 if once else None)
        finally:
            if timer is not None:
                timer.cancel()
            if self.private_ws is not None:
                await self.private_ws.stop()
            if self.public_ws is not None:
                await self.public_ws.stop()
            await self.rest.aclose()


PROFILES: dict[str, dict[str, Any]] = {
    "conservative": {},
    "balanced": {
        "max_spread_bps": Decimal("12"),
        "volume_multiplier": Decimal("1.0"),
        "max_symbols_per_cycle": 30,
    },
    "aggressive": {
        "max_spread_bps": Decimal("20"),
        "volume_multiplier": Decimal("0.8"),
        "max_symbols_per_cycle": 50,
        "require_prior_cross": False,
        "min_top_book_usdt": Decimal("5"),
    },
}


def apply_overrides(cfg: Config, args: argparse.Namespace) -> Config:
    changes: dict[str, Any] = dict(PROFILES.get(args.profile, {}))
    if args.max_spread_bps is not None:
        changes["max_spread_bps"] = Decimal(str(args.max_spread_bps))
    if args.max_symbols is not None:
        changes["max_symbols_per_cycle"] = args.max_symbols
    if args.no_prior_cross:
        changes["require_prior_cross"] = False
    return replace(cfg, **changes) if changes else cfg


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Bitunix Futures trading agent")
    parser.add_argument("--once", action="store_true", help="run one poll/evaluate cycle")
    parser.add_argument("--scan-only", action="store_true", help="print the symbol scan and exit")
    parser.add_argument("--minutes", type=float, default=None, help="stop after N minutes")
    parser.add_argument(
        "--top",
        type=int,
        default=None,
        help="show only the top N symbols in the scan report (0 or omitted = all)",
    )
    parser.add_argument(
        "--profile",
        choices=sorted(PROFILES),
        default="conservative",
        help="entry-gate preset (default: conservative)",
    )
    parser.add_argument(
        "--max-spread-bps",
        type=float,
        default=None,
        help="override MAX_SPREAD_BPS for this run",
    )
    parser.add_argument(
        "--max-symbols",
        type=int,
        default=None,
        help="override MAX_SYMBOLS_PER_CYCLE for this run",
    )
    parser.add_argument(
        "--no-prior-cross",
        action="store_true",
        help="trigger on reclaim/breakout without requiring the previous candle to cross the EMA",
    )
    parser.add_argument("--log-level", default=None, help="override LOG_LEVEL")
    return parser


async def async_main(cfg: Config, args: argparse.Namespace) -> None:
    if args.scan_only:
        rest = BitunixREST(cfg)
        try:
            scanner = SymbolScanner(rest, cfg)
            balance = await scanner.get_available_balance()
            print(scanner.format_report(await scanner.scan(balance), top=args.top))
        finally:
            await rest.aclose()
        return

    agent = Agent(cfg, top_n=args.top)
    await agent.run(once=args.once, minutes=args.minutes)


def main() -> None:
    args = build_parser().parse_args()
    cfg = apply_overrides(Config.from_env(), args)
    configure_logging(args.log_level or cfg.log_level)
    log.info(
        "profile=%s max_spread=%sbps max_symbols=%d prior_cross=%s",
        args.profile,
        cfg.max_spread_bps,
        cfg.max_symbols_per_cycle,
        cfg.require_prior_cross,
    )
    try:
        asyncio.run(async_main(cfg, args))
    except KeyboardInterrupt:
        pass


# Vercel's Python runtime looks for an ASGI/WSGI object named ``app`` in this
# module. The dashboard is deployed there; the trading worker is not.
try:
    from dashboard import app  # noqa: F401
except ImportError:
    pass


if __name__ == "__main__":
    main()
