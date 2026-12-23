"""Runtime configuration loaded from environment / .env.

Defaults are deliberately conservative: DRY_RUN is on unless the environment
explicitly says otherwise, and without API credentials the bot runs in paper
mode against live public market data.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")


def _str(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def _bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "y", "on"}


def _int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _dec(name: str, default: str) -> Decimal:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return Decimal(default)
    try:
        return Decimal(raw.strip())
    except InvalidOperation:
        return Decimal(default)


def _margin_mode() -> str:
    raw = _str("MARGIN_MODE", "ISOLATION").upper()
    return "ISOLATION" if raw in {"ISOLATED", "ISOLATION"} else raw


@dataclass(frozen=True)
class Config:
    # --- credentials / mode -------------------------------------------------
    api_key: str = ""
    secret_key: str = ""
    dry_run: bool = True
    margin_coin: str = "USDT"
    paper_balance: Decimal = Decimal("0.09")

    # --- endpoints (verified against the official docs) ---------------------
    rest_base_url: str = "https://fapi.bitunix.com"
    public_ws_url: str = "wss://fapi.bitunix.com/public/"
    private_ws_url: str = "wss://fapi.bitunix.com/private/"

    # --- sizing / risk ------------------------------------------------------
    balance_buffer: Decimal = Decimal("0.96")  # keep ~4% for taker fees
    margin_mode: str = "ISOLATION"             # docs enum: ISOLATION | CROSS
    leverage_cap: int = 0                      # 0 => each symbol's maxLeverage
    tp_stop_type: str = "MARK_PRICE"           # MARK_PRICE | LAST_PRICE
    sl_stop_type: str = "MARK_PRICE"
    tp_order_type: str = "MARKET"              # MARKET | LIMIT
    sl_order_type: str = "MARKET"
    max_spread_bps: Decimal = Decimal("8")
    min_top_book_usdt: Decimal = Decimal("10")
    require_prior_cross: bool = True
    min_stop_pct: Decimal = Decimal("0.0025")
    max_stop_pct: Decimal = Decimal("0.03")
    atr_stop_mult: Decimal = Decimal("1.2")
    max_stop_to_liq_fraction: Decimal = Decimal("0.45")
    take_profit_rr: Decimal = Decimal("2.0")
    taker_fee_rate: Decimal = Decimal("0.0006")
    min_rr_after_rounding: Decimal = Decimal("1.5")
    min_stop_cost_multiple: Decimal = Decimal("1.5")

    # --- indicators ---------------------------------------------------------
    kline_limit: int = 100
    ema_fast: int = 20
    ema_slow: int = 50
    atr_period: int = 14
    volume_multiplier: Decimal = Decimal("1.2")
    volume_lookback: int = 20
    vwap_lookback: int = 50

    # --- loops --------------------------------------------------------------
    poll_interval_seconds: int = 20
    scan_refresh_seconds: int = 300
    max_symbols_per_cycle: int = 8
    ws_ping_interval_seconds: int = 5
    ws_max_backoff_seconds: int = 30
    http_timeout_seconds: int = 20
    tier_lookup_concurrency: int = 4

    # --- misc ---------------------------------------------------------------
    symbol_whitelist: tuple[str, ...] = ()
    trades_file: Path = BASE_DIR / "trades.jsonl"
    log_level: str = "INFO"

    @property
    def has_credentials(self) -> bool:
        return bool(self.api_key and self.secret_key)

    @property
    def is_paper(self) -> bool:
        """Paper mode = no credentials, so private endpoints are unavailable."""
        return not self.has_credentials

    @classmethod
    def from_env(cls) -> "Config":
        symbols = tuple(
            s.strip().upper()
            for s in _str("SYMBOLS").split(",")
            if s.strip()
        )
        return cls(
            api_key=_str("BITUNIX_API_KEY"),
            secret_key=_str("BITUNIX_SECRET_KEY"),
            dry_run=_bool("DRY_RUN", True),
            margin_coin=_str("MARGIN_COIN", "USDT"),
            paper_balance=_dec("PAPER_BALANCE", "0.09"),
            rest_base_url=_str("BITUNIX_REST_URL", "https://fapi.bitunix.com").rstrip("/"),
            public_ws_url=_str("BITUNIX_PUBLIC_WS", "wss://fapi.bitunix.com/public/"),
            private_ws_url=_str("BITUNIX_PRIVATE_WS", "wss://fapi.bitunix.com/private/"),
            balance_buffer=_dec("BALANCE_BUFFER", "0.96"),
            margin_mode=_margin_mode(),
            leverage_cap=_int("LEVERAGE_CAP", 0),
            tp_stop_type=_str("TP_STOP_TYPE", "MARK_PRICE").upper(),
            sl_stop_type=_str("SL_STOP_TYPE", "MARK_PRICE").upper(),
            tp_order_type=_str("TP_ORDER_TYPE", "MARKET").upper(),
            sl_order_type=_str("SL_ORDER_TYPE", "MARKET").upper(),
            max_spread_bps=_dec("MAX_SPREAD_BPS", "8"),
            min_top_book_usdt=_dec("MIN_TOP_BOOK_USDT", "10"),
            require_prior_cross=_bool("REQUIRE_PRIOR_CROSS", True),
            min_stop_pct=_dec("MIN_STOP_PCT", "0.0025"),
            max_stop_pct=_dec("MAX_STOP_PCT", "0.03"),
            atr_stop_mult=_dec("ATR_STOP_MULT", "1.2"),
            max_stop_to_liq_fraction=_dec("MAX_STOP_TO_LIQ_FRACTION", "0.45"),
            take_profit_rr=_dec("TAKE_PROFIT_RR", "2.0"),
            taker_fee_rate=_dec("TAKER_FEE_RATE", "0.0006"),
            min_rr_after_rounding=_dec("MIN_RR_AFTER_ROUNDING", "1.5"),
            min_stop_cost_multiple=_dec("MIN_STOP_COST_MULTIPLE", "1.5"),
            kline_limit=_int("KLINE_LIMIT", 100),
            ema_fast=_int("EMA_FAST", 20),
            ema_slow=_int("EMA_SLOW", 50),
            atr_period=_int("ATR_PERIOD", 14),
            volume_multiplier=_dec("VOLUME_MULTIPLIER", "1.2"),
            volume_lookback=_int("VOLUME_LOOKBACK", 20),
            vwap_lookback=_int("VWAP_LOOKBACK", 50),
            poll_interval_seconds=_int("POLL_INTERVAL_SECONDS", 20),
            scan_refresh_seconds=_int("SCAN_REFRESH_SECONDS", 300),
            max_symbols_per_cycle=_int("MAX_SYMBOLS_PER_CYCLE", 8),
            ws_ping_interval_seconds=_int("WS_PING_INTERVAL_SECONDS", 5),
            ws_max_backoff_seconds=_int("WS_MAX_BACKOFF_SECONDS", 30),
            http_timeout_seconds=_int("HTTP_TIMEOUT_SECONDS", 20),
            tier_lookup_concurrency=_int("TIER_LOOKUP_CONCURRENCY", 4),
            symbol_whitelist=symbols,
            trades_file=Path(_str("TRADES_FILE", str(BASE_DIR / "trades.jsonl"))).expanduser(),
            log_level=_str("LOG_LEVEL", "INFO").upper(),
        )
