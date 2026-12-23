import pathlib
import sys
import tempfile
import unittest
from dataclasses import replace
from decimal import Decimal

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from bitunix_rest import BitunixREST, generate_signature, sort_params  # noqa: E402
from config import Config  # noqa: E402
from executor import AccountState, Executor  # noqa: E402
from strategy import (  # noqa: E402
    Candle,
    Signal,
    atr,
    best_bid_ask,
    ema_series,
    target_distance,
    vwap,
)
from symbol_scanner import (  # noqa: E402
    BalanceSnapshot,
    EligibleSymbol,
    ScanResult,
    SymbolScanner,
    SymbolSpec,
)


class SigningTests(unittest.TestCase):
    def test_sort_params(self):
        self.assertEqual(
            sort_params({"symbol": "BTCUSDT", "limit": 5}),
            "limit5symbolBTCUSDT",
        )

    def test_signature_vector(self):
        # Regression vector: nonce/timestamp fixed, double SHA-256 as documented.
        actual = generate_signature(
            "test-key",
            "test-secret",
            "abc123",
            "1700000000000",
            "symbolBTCUSDT",
            '{"qty":"0.001"}',
        )
        self.assertEqual(
            actual,
            "3d94be6ad0da3c8f4ef17bb2df75339f49f8189be28807245135ce0b1f75eba4",
        )


class SizingTests(unittest.TestCase):
    def test_round_qty_floor(self):
        spec = SymbolSpec(
            symbol="BTCUSDT",
            base="BTC",
            quote="USDT",
            min_trade_volume=Decimal("0.001"),
            max_leverage=125,
            min_leverage=1,
            qty_step=Decimal("0.001"),
            price_tick=Decimal("0.1"),
            max_market_order_volume=Decimal("100"),
            symbol_status="OPEN",
            api_supported=True,
        )
        self.assertEqual(spec.round_qty(Decimal("1.23456")), Decimal("1.234"))
        self.assertEqual(spec.round_qty(Decimal("0.0009")), Decimal("0"))
        self.assertEqual(spec.qty_str(Decimal("1.2")), "1.200")

    def test_scan_report_top_limit(self):
        cfg = Config()
        scanner = SymbolScanner(BitunixREST(cfg), cfg)
        spec = SymbolSpec(
            symbol="AAAAUSDT",
            base="AAAA",
            quote="USDT",
            min_trade_volume=Decimal("1"),
            max_leverage=10,
            min_leverage=1,
            qty_step=Decimal("1"),
            price_tick=Decimal("0.01"),
            max_market_order_volume=Decimal("1000"),
            symbol_status="OPEN",
            api_supported=True,
        )
        second = replace(spec, symbol="BBBBUSDT")
        eligible = [
            EligibleSymbol(spec, Decimal("1"), 10, Decimal("10"), Decimal("10")),
            EligibleSymbol(second, Decimal("2"), 10, Decimal("20"), Decimal("10")),
        ]
        result = ScanResult(
            balance=BalanceSnapshot(Decimal("0.09"), "paper"),
            eligible=eligible,
            total_contracts=2,
            usdt_contracts=2,
        )
        report = scanner.format_report(result, top=1)
        self.assertIn("showing           : top 1 of 2 eligible", report)
        self.assertIn("AAAAUSDT", report)
        self.assertNotIn("BBBBUSDT", report)
        self.assertIn("1 more eligible symbols", report)


class IndicatorTests(unittest.TestCase):
    def test_ema(self):
        series = ema_series([Decimal(x) for x in (1, 2, 3, 4, 5)], 3)
        self.assertIsNone(series[1])
        self.assertEqual(series[2], Decimal("2"))
        self.assertEqual(series[3], Decimal("3"))
        self.assertEqual(series[4], Decimal("4"))

    def test_target_distance_respects_net_roi(self):
        cfg = Config()
        # 2R = 2.0, but 10x with 5bps spread needs 1.17% for 10% net ROI.
        self.assertEqual(
            target_distance(
                Decimal("100"), Decimal("0.2"), 10, Decimal("5"), cfg
            ),
            Decimal("1.17"),
        )
        # 2R dominates when the stop is wide.
        self.assertEqual(
            target_distance(
                Decimal("100"), Decimal("2"), 10, Decimal("5"), cfg
            ),
            Decimal("4"),
        )

    def test_atr_vwap_depth(self):
        candles = [
            Candle(1, Decimal("100"), Decimal("110"), Decimal("90"), Decimal("100"), Decimal("2"), Decimal("200")),
            Candle(2, Decimal("100"), Decimal("120"), Decimal("100"), Decimal("110"), Decimal("3"), Decimal("330")),
        ]
        self.assertEqual(atr(candles, 1), Decimal("20"))
        self.assertEqual(vwap(candles, 10), Decimal("106"))

        bid, ask, bid_qty, ask_qty = best_bid_ask(
            {"bids": [["99.5", "2"]], "asks": [["100.5", "3"]]}
        )
        self.assertEqual((bid, ask), (Decimal("99.5"), Decimal("100.5")))
        self.assertEqual((bid_qty, ask_qty), (Decimal("2"), Decimal("3")))


class DryRunExecutionTests(unittest.IsolatedAsyncioTestCase):
    async def test_dry_run_logs_order_without_sending(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = replace(
                Config(),
                dry_run=True,
                trades_file=pathlib.Path(tmp) / "trades.jsonl",
            )
            rest = BitunixREST(cfg)
            state = AccountState(available=Decimal("0.09"))
            executor = Executor(rest, cfg, state)
            spec = SymbolSpec(
                symbol="TESTUSDT",
                base="TEST",
                quote="USDT",
                min_trade_volume=Decimal("0.001"),
                max_leverage=10,
                min_leverage=1,
                qty_step=Decimal("0.001"),
                price_tick=Decimal("0.01"),
                max_market_order_volume=Decimal("100"),
                symbol_status="OPEN",
                api_supported=True,
            )
            candidate = EligibleSymbol(
                spec=spec,
                price=Decimal("1.00"),
                leverage=10,
                affordable_notional=Decimal("0.864"),
                qty=Decimal("0.864"),
                maintenance_margin_rate=Decimal("0.01"),
            )
            signal = Signal(
                symbol="TESTUSDT",
                action="LONG",
                reason="test",
                entry=Decimal("1.00"),
                stop=Decimal("0.99"),
                take_profit=Decimal("1.02"),
                leverage=10,
            )
            result = await executor.execute(signal, candidate)
            self.assertTrue(result.dry_run)
            self.assertFalse(result.executed)
            assert result.order is not None
            self.assertEqual(result.order["side"], "BUY")
            self.assertEqual(result.order["qty"], "0.864")
            self.assertGreater(Decimal(result.order["tpPrice"]), Decimal("1.00"))
            self.assertLess(Decimal(result.order["slPrice"]), Decimal("1.00"))
            log_text = cfg.trades_file.read_text()
            self.assertIn('"event":"dry_run_order"', log_text)
            await rest.aclose()


if __name__ == "__main__":
    unittest.main()
