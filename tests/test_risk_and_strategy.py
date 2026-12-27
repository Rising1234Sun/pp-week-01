"""启动前硬风控断言与核心定价/合规测试套件。"""

from __future__ import annotations

from datetime import datetime, timezone
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from bot.api import BinaryMarket, CryptoVolSnapshot, Position, SideBook
from bot.config import (
    MAX_CLUSTER_FRAC,
    MAX_SINGLE_EVENT_FRAC,
    MAX_SINGLE_ORDER_FRAC,
    TOXIC_SLUGS,
    classify_theme,
)
from bot.pricing import (
    fair_yes_prob_crypto,
    gbm_barrier_touch_prob,
    parse_crypto_contract,
    passive_buy_price,
    taker_fee_per_share,
)
from bot.runner import check_paginated_compliance
from bot.strategy import detect_dual_leg_arbs, enforce_risk_caps_and_plan, evaluate_opportunities


def make_market(
    slug: str,
    question: str,
    y_bid: float,
    y_ask: float,
    n_bid: float,
    n_ask: float,
    *,
    end_iso: str = "2027-01-01T04:59:00Z",
    vol_24h: float = 100_000.0,
    one_day_change: float | None = 0.01,
    tick: str = "0.001",
    desc: str = "",
) -> BinaryMarket:
    end_ts = datetime.fromisoformat(end_iso.replace("Z", "+00:00")).timestamp()
    return BinaryMarket(
        slug=slug,
        question=question,
        description=desc,
        event_slug=slug,
        end_ts=end_ts,
        end_iso=end_iso,
        volume_24h=vol_24h,
        liquidity=50_000.0,
        one_day_change=one_day_change,
        yes=SideBook(f"{slug.upper()}_YES.POLYMARKET", f"tok_y_{slug}", tick, 5.0, y_bid, 5000.0, y_ask, 5000.0, 10000.0, 10000.0),
        no=SideBook(f"{slug.upper()}_NO.POLYMARKET", f"tok_n_{slug}", tick, 5.0, n_bid, 5000.0, n_ask, 5000.0, 10000.0, 10000.0),
    )


class TestHardRiskAssertions(unittest.TestCase):
    def setUp(self) -> None:
        self.now_ts = datetime(2026, 12, 27, 8, 0, 0, tzinfo=timezone.utc).timestamp()

    def test_single_event_and_correlated_cluster_caps_enforced(self) -> None:
        """硬断言：单事件严禁超 8% 权益，高相关古巴主题集群严禁超 15% 权益。"""
        markets = [
            make_market("us-strike-on-cuba-by-december-31", "US strike on Cuba by December 31?", 0.130, 0.133, 0.867, 0.870),
            make_market("miguel-daz-canel-out-as-leader-of-cuba-by-december-31-113-682", "Miguel Diaz-Canel out as leader of Cuba by Dec 31?", 0.074, 0.080, 0.920, 0.926),
            make_market("will-the-us-invade-cuba-in-2026", "Will the U.S. invade Cuba in 2026?", 0.058, 0.061, 0.939, 0.942),
            make_market("cuba-leader-miguel-diaz-canel-in-us-custody-by-december-31", "Cuba leader Miguel Diaz-Canel in US custody by Dec 31?", 0.042, 0.045, 0.955, 0.958),
            make_market("cuban-regime-falls-in-2026", "Cuban regime falls by December 31, 2026?", 0.022, 0.024, 0.976, 0.978),
        ]
        opps = evaluate_opportunities(markets, {}, self.now_ts, "DEPLOY")
        actions = enforce_risk_caps_and_plan(
            equity=100_000.0,
            cash=100_000.0,
            positions={},
            open_orders=[],
            markets=markets,
            opportunities=opps,
            crypto_snaps={},
            regime="DEPLOY",
            window_fills=15,
            state={},
            now_ts=self.now_ts,
        )
        by_event: dict[str, float] = {}
        total_cuba = 0.0
        for act in actions:
            self.assertEqual(act.kind, "BUY_LIMIT")
            notional = act.qty * float(act.limit_price)
            # 单笔下单严格 <= 18%
            self.assertLessEqual(notional, 100_000.0 * MAX_SINGLE_ORDER_FRAC + 1e-6)
            by_event[act.slug] = by_event.get(act.slug, 0.0) + notional
            if classify_theme(act.slug) == "CUBA":
                total_cuba += notional
        for slug, usd in by_event.items():
            self.assertLessEqual(usd, 100_000.0 * MAX_SINGLE_EVENT_FRAC + 1e-6, f"{slug} exceeded 8% cap")
        self.assertLessEqual(total_cuba, 100_000.0 * MAX_CLUSTER_FRAC + 1e-6, "CUBA cluster exceeded 15% cap")
        self.assertGreater(total_cuba, 14_000.0)

    def test_toxic_disputed_and_wide_spread_excluded(self) -> None:
        """硬断言：争议芯片法案、模糊事件、宽点差与单日暴跌合约全部拦截。"""
        markets = [
            make_market("will-ai-chip-export-licensing-become-law-this-year", "Will AI-chip export licensing become law this year?", 0.118, 0.134, 0.866, 0.882, one_day_change=-0.427),
            make_market("will-export-control-chip-security-become-law-this-year", "Will Export-control chip security become law this year?", 0.111, 0.119, 0.881, 0.889, one_day_change=-0.57),
            make_market("will-4-jensen-huang-affairs-be-reported-by-december-31", "Will 4 Jensen Huang affairs be reported by December 31?", 0.71, 0.72, 0.28, 0.29),
            make_market("houthis-capture-taiz-city-by-december-31", "Houthis capture Taiz city by December 31?", 0.652, 0.665, 0.335, 0.348),
            make_market("will-nicols-maduro-be-the-leader-of-venezuela-end-of-2026", "Will Maduro be leader of Venezuela end of 2026?", 0.993, 0.995, 0.005, 0.007),
            # 宽点差垃圾盘口
            make_market("wide-spread-test", "Some event?", 0.01, 0.08, 0.92, 0.99),
            # 赛期外到期（不参与短期持仓）
            make_market("late-expiry-test", "Late event?", 0.02, 0.03, 0.97, 0.98, end_iso="2027-06-01T00:00:00Z"),
        ]
        opps = evaluate_opportunities(markets, {}, self.now_ts, "DEPLOY")
        self.assertEqual(opps, [], f"Expected all toxic/wide/late markets filtered, got {opps}")
        self.assertIn("will-ai-chip-export-licensing-become-law-this-year", TOXIC_SLUGS)

    def test_crypto_barrier_pricing_and_mispricing_detection(self) -> None:
        """硬断言：BTC 障碍期权精确定价识别 NO 错价，且跌近障碍时触发量化止损。"""
        q = "Will Bitcoin dip to $35,000 by December 31, 2026?"
        spec = parse_crypto_contract(q, "Binance 1 minute candle Low <= $35,000")
        self.assertIsNotNone(spec)
        assert spec is not None
        self.assertEqual((spec.asset, spec.strike, spec.direction, spec.payoff_type), ("BTC", 35000.0, "down", "barrier"))

        p_touch = gbm_barrier_touch_prob(49639.0, 35000.0, 4.9 / 365.0, 0.85)
        self.assertLess(p_touch, 0.001)
        p_yes = fair_yes_prob_crypto(spec, 49639.0, 4.9 / 365.0, 0.84, 0.62)
        self.assertLess(p_yes, 0.004)

        m = make_market("btc-dip-35k", q, 0.007, 0.008, 0.992, 0.993, desc="Binance 1 minute candle")
        snaps = {"BTC": CryptoVolSnapshot(spot=49639.0, realized_vol_30d=0.84, implied_vol_atm=0.62)}
        opps = evaluate_opportunities([m], snaps, self.now_ts, "DEPLOY")
        self.assertEqual(len(opps), 1)
        self.assertEqual(opps[0].side, "NO")
        self.assertLess(opps[0].passive_price, 0.993)

        # 若 BTC 暴跌至 $36,500，定量止损必须触发平仓
        danger_snaps = {"BTC": CryptoVolSnapshot(spot=36500.0, realized_vol_30d=0.95, implied_vol_atm=0.95)}
        pos = {m.no.symbol: Position(m.no.symbol, 5000.0, "5000", 0.992, 4960.0, 0.85, 4250.0, -710.0)}
        acts = enforce_risk_caps_and_plan(
            equity=100_000.0,
            cash=95_000.0,
            positions=pos,
            open_orders=[],
            markets=[m],
            opportunities=[],
            crypto_snaps=danger_snaps,
            regime="DEPLOY",
            window_fills=15,
            state={},
            now_ts=self.now_ts,
        )
        self.assertTrue(any(a.kind == "SELL_MARKET" and a.symbol == m.no.symbol for a in acts))

    def test_passive_limit_strictly_below_ask_and_quantized(self) -> None:
        """硬断言：被动买单紧贴问价下方 1 tick（保证 0 手续费且抢占买一）且对齐 price_increment。"""
        self.assertEqual(passive_buy_price(0.92, 0.94, "0.01", 0.955), "0.93")
        self.assertEqual(passive_buy_price(0.867, 0.870, "0.001", 0.908), "0.869")
        self.assertEqual(passive_buy_price(0.905, 0.912, "0.001", 0.950), "0.911")
        self.assertEqual(passive_buy_price(0.992, 0.993, "0.001", 0.997), "0.992")
        self.assertIsNone(passive_buy_price(0.992, 0.993, "0.001", 0.990))
        # 验证吃单费公式与实测 0.05*p*(1-p) 一致
        self.assertAlmostEqual(taker_fee_per_share(0.8455) * 5813.95, 37.97374175, places=4)

    def test_dual_leg_arbitrage_detection(self) -> None:
        """硬断言：当 ask(YES)+ask(NO)+双边费 < 0.992 时自动触发双买套利。"""
        m_arb = make_market("arb-test", "Will event X happen?", 0.45, 0.46, 0.49, 0.50)
        arbs = detect_dual_leg_arbs([m_arb], self.now_ts)
        self.assertEqual(len(arbs), 1)
        self.assertGreater(arbs[0][2], 0.01)

    def test_full_paginated_compliance_no_truncation(self) -> None:
        """硬断言：超过 250 条订单时全量分页核算标签占比准确无截断 Bug。"""
        orders = [{"id": f"o{i}", "client_order_id": f"mf1.deadbeef.{i}", "status": "filled"} for i in range(320)]
        orders.append({"id": "bind", "client_order_id": "mf1:h6rezy5yisnjj5neend3sr3bpvdx25thqkj2myww", "status": "accepted"})
        res = check_paginated_compliance(orders, "deadbeef")
        self.assertEqual(res["orders_accepted"], 320)
        self.assertEqual(res["tagged_orders"], 320)
        self.assertEqual(res["tagged_share"], 1.0)

    def test_avg_cost_stop_loss_and_early_take_profit_and_final_lock(self) -> None:
        """硬断言：防毛刺 2 周期确认止损、0.985 提前被动止盈、严禁同价撤挂及截稿清空挂单。"""
        m_drop = make_market("drop-evt", "Drop event?", 0.25, 0.26, 0.74, 0.75)
        m_tp = make_market("tp-evt", "Take profit event?", 0.011, 0.014, 0.986, 0.989)
        positions = {
            # avg_cost=0.88 (cost_basis=4400.0)，当前 mid=0.745 跌超 12% -> 首周期仅计 1 次不误卖，第 2 周期确认止损
            m_drop.no.symbol: Position(m_drop.no.symbol, 5000.0, "5000", 0.88, 4400.0, 0.74, 3700.0, -700.0),
            # avg_cost=0.90，当前 bid=0.986 兑现 86% 收益 -> 触发零费被动止盈挂单
            m_tp.no.symbol: Position(m_tp.no.symbol, 5000.0, "5000", 0.90, 4500.0, 0.986, 4930.0, 430.0),
        }
        st: dict = {}
        acts1 = enforce_risk_caps_and_plan(
            equity=100_000.0,
            cash=90_000.0,
            positions=positions,
            open_orders=[],
            markets=[m_drop, m_tp],
            opportunities=[],
            crypto_snaps={},
            regime="DEPLOY",
            window_fills=20,
            state=st,
            now_ts=self.now_ts,
        )
        # 第 1 个周期防薄盘口毛刺：不立即市价止损，但已挂出被动止盈
        self.assertFalse(any(a.kind == "SELL_MARKET" and a.symbol == m_drop.no.symbol for a in acts1))
        self.assertTrue(any(a.kind == "SELL_LIMIT" and a.symbol == m_tp.no.symbol and float(a.limit_price) > 0.986 for a in acts1))
        # 第 2 个周期持续跌破：确认触发市价止损
        acts2 = enforce_risk_caps_and_plan(
            equity=100_000.0,
            cash=90_000.0,
            positions=positions,
            open_orders=[],
            markets=[m_drop, m_tp],
            opportunities=[],
            crypto_snaps={},
            regime="DEPLOY",
            window_fills=20,
            state=st,
            now_ts=self.now_ts + 60,
        )
        self.assertTrue(any(a.kind == "SELL_MARKET" and a.symbol == m_drop.no.symbol for a in acts2))

        # 严禁同价位撤单重挂（修复 0.994 循环撤挂 Bug）
        m_btc = make_market("btc-dip-35k", "Will Bitcoin dip to $35,000 by December 31, 2026?", 0.006, 0.007, 0.993, 0.994, desc="Binance 1 minute candle")
        snaps = {"BTC": CryptoVolSnapshot(spot=49639.0, realized_vol_30d=0.84, implied_vol_atm=0.62)}
        btc_opps = evaluate_opportunities([m_btc], snaps, self.now_ts, "DEPLOY")
        same_px_acts = enforce_risk_caps_and_plan(
            equity=100_000.0,
            cash=92_000.0,
            positions={},
            open_orders=[{"id": "ord_btc", "symbol": m_btc.no.symbol, "side": "buy", "qty": "8000", "filled_qty": "55", "limit_price": "0.994"}],
            markets=[m_btc],
            opportunities=btc_opps,
            crypto_snaps=snaps,
            regime="DEPLOY",
            window_fills=7,
            state={"first_quoted_at": {m_btc.no.symbol: self.now_ts - 1200}},
            now_ts=self.now_ts,
        )
        self.assertEqual(same_px_acts, [], f"Must not cancel-replace at identical price 0.994, got {same_px_acts}")

        # 高边际 Alpha 合约挂单超时 8 分钟后应自动升级至 best_ask 轻跨防踏空
        m_ai = make_market("will-openai-have-the-best-ai-model-at-the-end-of-december-2026", "Will OpenAI have the best AI model at the end of December 2026?", 0.905, 0.912, 0.088, 0.095)
        ai_opps = evaluate_opportunities([m_ai], {}, self.now_ts, "DEPLOY")
        cross_acts = enforce_risk_caps_and_plan(
            equity=100_000.0,
            cash=92_000.0,
            positions={},
            open_orders=[{"id": "ord_ai", "symbol": m_ai.yes.symbol, "side": "buy", "qty": "8000", "filled_qty": "0", "limit_price": "0.911"}],
            markets=[m_ai],
            opportunities=ai_opps,
            crypto_snaps={},
            regime="DEPLOY",
            window_fills=20,
            state={"first_quoted_at": {m_ai.yes.symbol: self.now_ts - 600}, "last_reprice_at": {m_ai.yes.symbol: self.now_ts - 200}},
            now_ts=self.now_ts,
        )
        self.assertTrue(any(a.kind == "CANCEL" and a.order_id == "ord_ai" for a in cross_acts))
        self.assertTrue(any(a.kind == "BUY_LIMIT" and a.limit_price == "0.912" and a.reason == "alpha_timeout_smart_cross" for a in cross_acts))

        # FINAL_LOCK 模式必须撤销所有未成交挂单
        lock_acts = enforce_risk_caps_and_plan(
            equity=100_000.0,
            cash=90_000.0,
            positions={},
            open_orders=[{"id": "ord_1", "symbol": m_tp.no.symbol, "side": "buy", "qty": "100", "limit_price": "0.98"}],
            markets=[m_tp],
            opportunities=[],
            crypto_snaps={},
            regime="FINAL_LOCK",
            window_fills=20,
            state={},
            now_ts=self.now_ts,
        )
        self.assertEqual(len(lock_acts), 1)
        self.assertEqual(lock_acts[0].kind, "CANCEL")
        self.assertEqual(lock_acts[0].order_id, "ord_1")

    def test_sandbox_entrypoint_byte_identical(self) -> None:
        """硬断言：main.py 双次执行产出逐字节一致的 /output/PREDICTED.json。"""
        repo_root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as d2:
            for out_dir in (d1, d2):
                env = os.environ.copy()
                env["MAKEFUN_BOT_DIR"] = str(repo_root)
                env["MAKEFUN_OUTPUT_DIR"] = out_dir
                r = subprocess.run(["python3", str(repo_root / "main.py")], env=env, capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, r.stderr)
            b1 = (Path(d1) / "PREDICTED.json").read_bytes()
            b2 = (Path(d2) / "PREDICTED.json").read_bytes()
            self.assertEqual(b1, b2)
            self.assertGreater(len(b1), 100)


if __name__ == "__main__":
    unittest.main()
