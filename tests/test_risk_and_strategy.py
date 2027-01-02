"""V3 启动前硬风控断言与双轨冲前三策略测试套件。"""

from __future__ import annotations

from datetime import datetime, timezone
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from bot.api import BinaryMarket, CryptoVolSnapshot, Position, PredictedClient, SideBook, VenueOrderError, max_safe_usd_for_vwap_slip
from bot.config import (
    MAX_SINGLE_ORDER_FRAC,
    PROFILE_ALPHA_CLEAN_FORTRESS,
    PROFILE_ALPHA_CLEAN_SPRINT,
    PROFILE_ALPHA_CONVEX_BARBELL,
    PROFILE_ALPHA_NO_CUBA,
    PROFILE_ALPHA_QUANT_MM,
    PROFILE_ALPHA_STRIKER_BREAKOUT,
    PROFILE_ALPHA_STRIKER_CORRIDOR,
    PROFILE_ALPHA_TRI_CORE,
    PROFILE_ALPHA_VWAP_CORE,
    PROFILE_ALPHA_VWAP_NO_CUBA,
    TOXIC_SLUGS,
    classify_theme,
)
from bot.pricing import (
    fair_yes_prob_crypto,
    fair_yes_prob_ornn_monthly_avg,
    gbm_barrier_touch_prob,
    parse_crypto_contract,
    parse_ornn_avg_contract,
    passive_buy_price,
    taker_fee_per_share,
)
from bot.runner import check_paginated_compliance
from bot.strategy import detect_dual_leg_arbs, determine_regime, enforce_risk_caps_and_plan, evaluate_opportunities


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
    yes_bids: tuple[tuple[float, float], ...] = (),
    no_bids: tuple[tuple[float, float], ...] = (),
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
        yes=SideBook(f"{slug.upper()}_YES.POLYMARKET", f"tok_y_{slug}", tick, 5.0, y_bid, 5000.0, y_ask, 5000.0, 10000.0, 10000.0, bids=yes_bids),
        no=SideBook(f"{slug.upper()}_NO.POLYMARKET", f"tok_n_{slug}", tick, 5.0, n_bid, 5000.0, n_ask, 5000.0, 10000.0, 10000.0, bids=no_bids),
    )


class TestHardRiskAssertionsV3(unittest.TestCase):
    def setUp(self) -> None:
        self.now_ts = datetime(2026, 12, 27, 9, 0, 0, tzinfo=timezone.utc).timestamp()

    def test_profile_a_zero_cuba_and_legacy_recycle(self) -> None:
        """硬断言：轨道 A (alpha_no_cuba) 严禁新开古巴仓，且自动零费回收遗留古巴与低效死债。"""
        m_cuba = make_market("us-strike-on-cuba-by-december-31", "US strike on Cuba by December 31?", 0.130, 0.133, 0.867, 0.870)
        m_ai = make_market("will-openai-have-the-best-ai-model-at-the-end-of-december-2026", "Will OpenAI have the best AI model end of Dec 2026?", 0.905, 0.912, 0.088, 0.095)
        m_putin = make_market("putin-out-before-2027-346", "Putin out before 2027?", 0.002, 0.003, 0.997, 0.998)
        opps = evaluate_opportunities([m_cuba, m_ai, m_putin], {}, self.now_ts, "DEPLOY", profile=PROFILE_ALPHA_NO_CUBA)
        self.assertTrue(all(o.theme != "CUBA" for o in opps))
        self.assertEqual([o.slug for o in opps], [m_ai.slug])

        positions = {
            m_cuba.no.symbol: Position(m_cuba.no.symbol, 5000.0, "5000", 0.871, 4355.0, 0.867, 4335.0, -20.0),
            m_putin.no.symbol: Position(m_putin.no.symbol, 4500.0, "4500", 0.998, 4491.0, 0.997, 4486.5, -4.5),
            # 极微碎股 (< min_qty=5) 应跳过，不发无效卖单
            m_cuba.yes.symbol: Position(m_cuba.yes.symbol, 1.1, "1.1", 0.13, 0.143, 0.13, 0.143, 0.0),
        }
        state_a: dict = {}
        acts = enforce_risk_caps_and_plan(
            equity=100_000.0,
            cash=90_000.0,
            positions=positions,
            open_orders=[],
            markets=[m_cuba, m_ai, m_putin],
            opportunities=opps,
            crypto_snaps={},
            regime="DEPLOY",
            window_fills=20,
            state=state_a,
            now_ts=self.now_ts,
            profile=PROFILE_ALPHA_NO_CUBA,
        )
        # 古巴旧仓与普京 0.998 死债必须挂被动卖单无损换现，碎股 1.1 跳过
        self.assertTrue(any(a.kind == "SELL_LIMIT" and a.symbol == m_cuba.no.symbol and float(a.limit_price) > 0.867 for a in acts))
        self.assertTrue(any(a.kind == "SELL_LIMIT" and a.symbol == m_putin.no.symbol and a.limit_price == "0.998" for a in acts))
        self.assertFalse(any(a.symbol == m_cuba.yes.symbol for a in acts))
        # OpenAI 买单严守单笔 <= 18% size_cap
        buy_ai = [a for a in acts if a.kind == "BUY_LIMIT" and a.symbol == m_ai.yes.symbol]
        self.assertEqual(len(buy_ai), 1)
        self.assertLessEqual(buy_ai[0].qty * float(buy_ai[0].limit_price), 100_000.0 * MAX_SINGLE_ORDER_FRAC + 1e-6)
        # 15 分钟后死债未成且买一距均价 <= 2 ticks，应自动解锁换现
        acts_later = enforce_risk_caps_and_plan(
            equity=100_000.0,
            cash=90_000.0,
            positions={m_putin.no.symbol: positions[m_putin.no.symbol]},
            open_orders=[{"id": "so1", "symbol": m_putin.no.symbol, "side": "sell", "qty": "4500", "filled_qty": "0", "limit_price": "0.998"}],
            markets=[m_putin],
            opportunities=[],
            crypto_snaps={},
            regime="DEPLOY",
            window_fills=20,
            state=state_a,
            now_ts=self.now_ts + 950.0,
            profile=PROFILE_ALPHA_NO_CUBA,
        )
        self.assertTrue(any(a.kind == "SELL_LIMIT" and a.limit_price == "0.997" and a.reason == "legacy_bond_timeout_fast_unlock" for a in acts_later))

    def test_profile_b_tri_core_cluster_and_order_caps(self) -> None:
        """硬断言：轨道 B (alpha_tri_core) 三核重仓严守单笔 <=18%、单事件 <=25%、单集群 <=36%。"""
        markets = [
            make_market("us-x-iran-effective-ceasefire-continues-through-december-31-20261130", "US x Iran ceasefire Dec 31?", 0.86, 0.88, 0.12, 0.14, tick="0.01"),
            make_market("israel-x-iran-ceasefire-continues-through-december-31-415", "Israel x Iran ceasefire Dec 31?", 0.94, 0.95, 0.05, 0.06, tick="0.01"),
            make_market("us-strike-on-cuba-by-december-31", "US strike on Cuba by Dec 31?", 0.130, 0.133, 0.867, 0.870),
            make_market("miguel-daz-canel-out-as-leader-of-cuba-by-december-31-113-682", "Diaz-Canel out by Dec 31?", 0.060, 0.065, 0.935, 0.940),
            make_market("will-openai-have-the-best-ai-model-at-the-end-of-december-2026", "OpenAI best AI model Dec 2026?", 0.905, 0.912, 0.088, 0.095),
            # Dec 28 非锚点合约严禁被 Wave-2 误触发抢占伊朗集群上限
            make_market("israel-x-iran-ceasefire-continues-through-december-28", "Israel x Iran Dec 28?", 0.973, 0.976, 0.024, 0.027, end_iso="2026-12-29T04:59:00Z"),
        ]
        opps = evaluate_opportunities(markets, {}, self.now_ts, "DEPLOY", profile=PROFILE_ALPHA_TRI_CORE)
        self.assertTrue(all(o.slug != "israel-x-iran-ceasefire-continues-through-december-28" for o in opps))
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
            profile=PROFILE_ALPHA_TRI_CORE,
        )
        by_cluster: dict[str, float] = {}
        for act in actions:
            notional = act.qty * float(act.limit_price)
            self.assertLessEqual(notional, 100_000.0 * MAX_SINGLE_ORDER_FRAC + 1e-6)
            by_cluster[act.theme] = by_cluster.get(act.theme, 0.0) + notional
        for th, usd in by_cluster.items():
            self.assertLessEqual(usd, 100_000.0 * PROFILE_ALPHA_TRI_CORE.max_cluster_frac + 1e-6, f"{th} exceeded cluster cap")
        self.assertGreater(sum(by_cluster.values()), 65_000.0)

    def test_zero_fee_mm_sleeve_bid_and_take_spread(self) -> None:
        """硬断言：零费做市引擎 1-tick 动态跟价、增量库存补挂卖单、主题限额且 Desk A 零古巴隔离。"""
        m_fed = make_market(
            "will-the-fed-increase-interest-rates-by-25-bps-after-the-january-2027-meeting-20260729233815506",
            "Will the Fed increase interest rates by 25 bps after the January 2027 meeting?",
            0.90, 0.91, 0.09, 0.10,
            end_iso="2027-01-28T04:59:00Z",
            tick="0.01",
            vol_24h=230_000.0,
        )
        m_invade = make_market(
            "will-the-us-invade-cuba-in-2026",
            "Will the US invade Cuba in 2026?",
            0.047, 0.053, 0.947, 0.953,
            end_iso="2027-01-01T04:59:00Z",
            tick="0.001",
            vol_24h=550_000.0,
        )
        # Desk C (alpha_quant_mm) 应挂买一(0.90)与多tick买一+1(0.948)，严守 0% 费不跨卖一
        acts_buy = enforce_risk_caps_and_plan(
            equity=100_000.0,
            cash=90_000.0,
            positions={},
            open_orders=[],
            markets=[m_fed, m_invade],
            opportunities=[],
            crypto_snaps={},
            regime="DEPLOY",
            window_fills=20,
            state={},
            now_ts=self.now_ts,
            profile=PROFILE_ALPHA_QUANT_MM,
        )
        by_sym = {a.symbol: a for a in acts_buy if a.reason == "mm_zero_fee_passive_bid"}
        self.assertEqual(by_sym[m_fed.yes.symbol].limit_price, "0.9")
        self.assertEqual(by_sym[m_invade.no.symbol].limit_price, "0.948")

        # Desk A (alpha_no_cuba) 绝不对古巴做市
        acts_a = enforce_risk_caps_and_plan(
            equity=100_000.0,
            cash=90_000.0,
            positions={},
            open_orders=[],
            markets=[m_fed, m_invade],
            opportunities=[],
            crypto_snaps={},
            regime="DEPLOY",
            window_fills=20,
            state={},
            now_ts=self.now_ts,
            profile=PROFILE_ALPHA_NO_CUBA,
        )
        self.assertFalse(any(a.symbol == m_invade.no.symbol for a in acts_a))

        # 1-tick 改价验证：旧单挂 0.89 落后买一 0.90 仅 1 tick 时必须追涨改价；盘口回踩我方已有 0.91 挂单时绝不逃跑撤单
        acts_reprice = enforce_risk_caps_and_plan(
            equity=100_000.0,
            cash=90_000.0,
            positions={},
            open_orders=[{"id": "mm1", "symbol": m_fed.yes.symbol, "side": "buy", "qty": "4000", "filled_qty": "0", "limit_price": "0.89"}],
            markets=[m_fed],
            opportunities=[],
            crypto_snaps={},
            regime="DEPLOY",
            window_fills=20,
            state={},
            now_ts=self.now_ts,
            profile=PROFILE_ALPHA_QUANT_MM,
        )
        self.assertTrue(any(a.kind == "CANCEL" and a.order_id == "mm1" and a.reason == "mm_reprice_1tick" for a in acts_reprice))

        acts_hold_on_dip = enforce_risk_caps_and_plan(
            equity=100_000.0,
            cash=90_000.0,
            positions={},
            open_orders=[{"id": "mm2", "symbol": m_fed.yes.symbol, "side": "buy", "qty": "4000", "filled_qty": "0", "limit_price": "0.91"}],
            markets=[m_fed],
            opportunities=[],
            crypto_snaps={},
            regime="DEPLOY",
            window_fills=20,
            state={},
            now_ts=self.now_ts,
            profile=PROFILE_ALPHA_QUANT_MM,
        )
        self.assertFalse(any(a.kind == "CANCEL" and a.order_id == "mm2" for a in acts_hold_on_dip))

        # 增量库存补挂卖单验证：已有 500 份卖单、总持仓增至 4000 份，应自动为剩余 3500 份补挂 0.91 零费卖单
        pos = {m_fed.yes.symbol: Position(m_fed.yes.symbol, 4000.0, "4000", 0.90, 3600.0, 0.90, 3600.0, 0.0)}
        acts_sell = enforce_risk_caps_and_plan(
            equity=100_000.0,
            cash=46_000.0,
            positions=pos,
            open_orders=[{"id": "s1", "symbol": m_fed.yes.symbol, "side": "sell", "qty": "500", "filled_qty": "0", "limit_price": "0.91"}],
            markets=[m_fed],
            opportunities=[],
            crypto_snaps={},
            regime="DEPLOY",
            window_fills=20,
            state={},
            now_ts=self.now_ts,
            profile=PROFILE_ALPHA_QUANT_MM,
        )
        mm_sells = [a for a in acts_sell if a.kind == "SELL_LIMIT" and a.symbol == m_fed.yes.symbol]
        self.assertEqual(len(mm_sells), 1)
        self.assertEqual(mm_sells[0].limit_price, "0.91")
        self.assertAlmostEqual(mm_sells[0].qty, 3500.0, places=2)

    def test_toxic_disputed_and_wide_spread_excluded(self) -> None:
        """硬断言：争议芯片法案、模糊事件、宽点差与单日暴跌合约全部拦截。"""
        markets = [
            make_market("will-ai-chip-export-licensing-become-law-this-year", "Will AI-chip export licensing become law this year?", 0.118, 0.134, 0.866, 0.882, one_day_change=-0.427),
            make_market("will-export-control-chip-security-become-law-this-year", "Will Export-control chip security become law this year?", 0.111, 0.119, 0.881, 0.889, one_day_change=-0.57),
            make_market("will-4-jensen-huang-affairs-be-reported-by-december-31", "Will 4 Jensen Huang affairs be reported by December 31?", 0.71, 0.72, 0.28, 0.29),
            make_market("houthis-capture-taiz-city-by-december-31", "Houthis capture Taiz city by December 31?", 0.652, 0.665, 0.335, 0.348),
            make_market("will-nicols-maduro-be-the-leader-of-venezuela-end-of-2026", "Will Maduro be leader of Venezuela end of 2026?", 0.993, 0.995, 0.005, 0.007),
            make_market("wide-spread-test", "Some event?", 0.01, 0.08, 0.92, 0.99),
        ]
        opps = evaluate_opportunities(markets, {}, self.now_ts, "DEPLOY", profile=PROFILE_ALPHA_TRI_CORE)
        self.assertEqual(opps, [])
        self.assertIn("will-ai-chip-export-licensing-become-law-this-year", TOXIC_SLUGS)

    def test_crypto_barrier_pricing_and_stop_loss(self) -> None:
        """硬断言：BTC 障碍期权精确定价识别显著错价，跌近障碍触发量化止损。"""
        q = "Will Bitcoin dip to $42,000 by December 31, 2026?"
        spec = parse_crypto_contract(q, "Binance 1 minute candle Low <= $42,000")
        self.assertIsNotNone(spec)
        assert spec is not None
        p_yes = fair_yes_prob_crypto(spec, 49639.0, 4.5 / 365.0, 0.75, 0.65)
        self.assertLess(p_yes, 0.08)

        # 若盘口错误定价 NO=0.89/0.90，定量定价应立即捕捉
        m = make_market("btc-dip-42k", q, 0.10, 0.11, 0.89, 0.90, desc="Binance 1 minute candle")
        snaps = {"BTC": CryptoVolSnapshot(spot=49639.0, realized_vol_30d=0.75, implied_vol_atm=0.65)}
        opps = evaluate_opportunities([m], snaps, self.now_ts, "DEPLOY", profile=PROFILE_ALPHA_TRI_CORE)
        self.assertEqual(len(opps), 1)
        self.assertEqual(opps[0].side, "NO")

        # 若 BTC 暴跌至 $42,800，定量止损触发平仓
        danger = {"BTC": CryptoVolSnapshot(spot=42800.0, realized_vol_30d=0.95, implied_vol_atm=0.95)}
        pos = {m.no.symbol: Position(m.no.symbol, 5000.0, "5000", 0.90, 4500.0, 0.80, 4000.0, -500.0)}
        acts = enforce_risk_caps_and_plan(
            equity=100_000.0,
            cash=95_000.0,
            positions=pos,
            open_orders=[],
            markets=[m],
            opportunities=[],
            crypto_snaps=danger,
            regime="DEPLOY",
            window_fills=15,
            state={},
            now_ts=self.now_ts,
            profile=PROFILE_ALPHA_TRI_CORE,
        )
        self.assertTrue(any(a.kind == "SELL_MARKET" and a.symbol == m.no.symbol for a in acts))

    def test_passive_limit_and_no_same_price_loop_and_2tick_stop(self) -> None:
        """硬断言：紧贴问价 0 费挂单、严禁同价循环撤挂、双确认止损与双边套利。"""
        self.assertEqual(passive_buy_price(0.905, 0.912, "0.001", 0.950), "0.911")
        self.assertAlmostEqual(taker_fee_per_share(0.8455) * 5813.95, 37.97374175, places=4)
        self.assertEqual(len(detect_dual_leg_arbs([make_market("arb", "Arb?", 0.45, 0.46, 0.49, 0.50)], self.now_ts)), 1)

        m_ai = make_market("will-openai-have-the-best-ai-model-at-the-end-of-december-2026", "OpenAI best AI model?", 0.905, 0.912, 0.088, 0.095)
        opps = evaluate_opportunities([m_ai], {}, self.now_ts, "DEPLOY", profile=PROFILE_ALPHA_TRI_CORE)
        # passive_only 模式下在途 0 费挂单严禁循环撤挂；尚有补仓空间时仅追加第二笔 0.911 被动单，满仓时静默
        same_acts = enforce_risk_caps_and_plan(
            equity=100_000.0,
            cash=90_000.0,
            positions={},
            open_orders=[{"id": "o1", "symbol": m_ai.yes.symbol, "side": "buy", "qty": "8000", "filled_qty": "0", "limit_price": "0.911"}],
            markets=[m_ai],
            opportunities=opps,
            crypto_snaps={},
            regime="DEPLOY",
            window_fills=5,
            state={"first_quoted_at": {m_ai.yes.symbol: self.now_ts - 1000}},
            now_ts=self.now_ts,
            profile=PROFILE_ALPHA_TRI_CORE,
        )
        self.assertFalse(any(a.kind == "CANCEL" for a in same_acts))
        self.assertEqual(len(same_acts), 1)
        self.assertEqual(same_acts[0].kind, "BUY_LIMIT")
        self.assertEqual(same_acts[0].limit_price, "0.911")

        full_acts = enforce_risk_caps_and_plan(
            equity=100_000.0,
            cash=90_000.0,
            positions={},
            open_orders=[
                {"id": "o1", "symbol": m_ai.yes.symbol, "side": "buy", "qty": "19700", "filled_qty": "0", "limit_price": "0.911"},
                {"id": "o2", "symbol": m_ai.yes.symbol, "side": "buy", "qty": "7900", "filled_qty": "0", "limit_price": "0.911"},
            ],
            markets=[m_ai],
            opportunities=opps,
            crypto_snaps={},
            regime="DEPLOY",
            window_fills=5,
            state={"first_quoted_at": {m_ai.yes.symbol: self.now_ts - 1000}},
            now_ts=self.now_ts,
            profile=PROFILE_ALPHA_TRI_CORE,
        )
        self.assertEqual(full_acts, [])

    def test_ornn_h200_oracle_pricing_and_priority(self) -> None:
        """硬断言：Ornn OCPI-H200 官方已结算日度序列精确闭式定价，精准捕捉 +5%+ 客观错价。"""
        q = "Will the average Ornn H200 rental price in December 2026 be above $5.50?"
        spec = parse_ornn_avg_contract(q)
        self.assertIsNotNone(spec)
        assert spec is not None
        vals = [
            6.76, 6.69, 6.44, 6.07, 5.97, 5.92, 5.81, 6.14, 6.54, 6.55,
            5.97, 5.61, 5.73, 5.65, 5.20, 5.04, 4.95, 4.94, 5.00, 5.21,
            4.63, 5.01, 4.99, 4.63, 4.57, 4.60,
        ]
        p_yes = fair_yes_prob_ornn_monthly_avg(spec, vals)
        self.assertIsNotNone(p_yes)
        assert p_yes is not None
        self.assertLess(p_yes, 0.11)  # 客观保守 P(NO) > 89%

        m_h200 = make_market("h200-average-rental-price-in-december-2026-above-5pt50", q, 0.142, 0.146, 0.854, 0.858, vol_24h=66_000.0)
        hist = {"H200": [(f"2026-12-{i+1:02d}", v) for i, v in enumerate(vals)]}
        opps = evaluate_opportunities([m_h200], {}, self.now_ts, "DEPLOY", profile=PROFILE_ALPHA_QUANT_MM, ornn_histories=hist)
        self.assertEqual(len(opps), 1)
        self.assertEqual(opps[0].side, "NO")
        self.assertEqual(opps[0].priority, 1)
        self.assertEqual(opps[0].theme, "COMPUTE_ORNN")

        # 闲置 MM 买单占满预算时，高优先级 Ornn 预言机错价应自动撤回闲置 MM 买单让路并挂满单笔上限
        m_fed = make_market(
            "will-the-fed-increase-interest-rates-by-25-bps-after-the-january-2027-meeting-20260729233815506",
            "Will the Fed increase interest rates by 25 bps?",
            0.90, 0.91, 0.09, 0.10, end_iso="2027-01-28T04:59:00Z", tick="0.01", vol_24h=200_000.0,
        )
        acts = enforce_risk_caps_and_plan(
            equity=100_000.0,
            cash=96_000.0,
            positions={},
            open_orders=[{"id": "mm_idle", "symbol": m_fed.yes.symbol, "side": "buy", "qty": "100000", "filled_qty": "0", "limit_price": "0.9"}],
            markets=[m_h200, m_fed],
            opportunities=opps,
            crypto_snaps={},
            regime="DEPLOY",
            window_fills=20,
            state={},
            now_ts=self.now_ts,
            profile=PROFILE_ALPHA_QUANT_MM,
            ornn_histories=hist,
        )
        self.assertTrue(any(a.kind == "CANCEL" and a.order_id == "mm_idle" and a.reason == "mm_yield_to_oracle" for a in acts))
        self.assertTrue(any(a.kind == "BUY_LIMIT" and a.symbol == m_h200.no.symbol and a.qty * float(a.limit_price) >= 15_000.0 for a in acts))

    def test_vwap_depth_shield_caps_thin_books_and_allows_deep_books(self) -> None:
        """硬断言：V6 CLOB VWAP 深度硬盾严格限制薄盘口规模（杜绝 -7%/-22% 估值悬崖），同时放行深盘口并拦截薄盘变薄旧单。"""
        # 1. 薄盘口（买一仅 $900，下一档直接跌 10%）：1.0% 滑点安全上限必须 < $1,100
        thin_bids = ((0.90, 1000.0), (0.80, 10000.0))
        thin_cap = max_safe_usd_for_vwap_slip(thin_bids, 0.010, safety_factor=0.85)
        self.assertGreater(thin_cap, 750.0)
        self.assertLess(thin_cap, 1000.0)

        # 2. 深盘口（如 US Invade Cuba，$50k 在 0.3% 内）：放行全额单笔上限
        deep_bids = ((0.938, 1000.0), (0.936, 40000.0), (0.932, 20000.0))
        deep_cap = max_safe_usd_for_vwap_slip(deep_bids, 0.010, safety_factor=0.85)
        self.assertGreater(deep_cap, 45_000.0)

        # 3. 策略集成测试：薄盘 US_X_IRAN 严禁超过薄盘 VWAP 上限，深盘 US_INVADE_CUBA 正常部署至单笔上限 18%
        m_thin_iran = make_market(
            "us-x-iran-effective-ceasefire-continues-through-december-31-20261130",
            "US x Iran ceasefire Dec 31?",
            0.89, 0.90, 0.10, 0.11, tick="0.01",
            yes_bids=((0.89, 1200.0), (0.75, 20000.0)),
        )
        m_deep_cuba = make_market(
            "will-the-us-invade-cuba-in-2026",
            "Will the U.S. invade Cuba in 2026?",
            0.057, 0.062, 0.938, 0.943, tick="0.001", vol_24h=570_000.0,
            no_bids=deep_bids,
        )
        m_hasina = make_market(
            "will-sheikh-hasina-return-to-bangladesh-by-december-31",
            "Will Sheikh Hasina return to Bangladesh by Dec 31?",
            0.29, 0.31, 0.69, 0.71, tick="0.01",
            no_bids=((0.68, 40.0), (0.65, 200.0)),
        )
        opps_d = evaluate_opportunities([m_thin_iran, m_deep_cuba, m_hasina], {}, self.now_ts, "DEPLOY", profile=PROFILE_ALPHA_VWAP_CORE)
        self.assertTrue(all(o.slug != m_hasina.slug for o in opps_d))
        acts_d = enforce_risk_caps_and_plan(
            equity=100_000.0,
            cash=100_000.0,
            positions={},
            open_orders=[],
            markets=[m_thin_iran, m_deep_cuba, m_hasina],
            opportunities=opps_d,
            crypto_snaps={},
            regime="DEPLOY",
            window_fills=20,
            state={},
            now_ts=self.now_ts,
            profile=PROFILE_ALPHA_VWAP_CORE,
        )
        iran_buys = [a for a in acts_d if a.symbol == m_thin_iran.yes.symbol and a.kind == "BUY_LIMIT"]
        cuba_buys = [a for a in acts_d if a.symbol == m_deep_cuba.no.symbol and a.kind == "BUY_LIMIT"]
        self.assertEqual(len(iran_buys), 1)
        self.assertLess(iran_buys[0].qty * float(iran_buys[0].limit_price), 1200.0)
        self.assertEqual(len(cuba_buys), 1)
        self.assertGreater(cuba_buys[0].qty * float(cuba_buys[0].limit_price), 17_000.0)

        # 4. 盘口变薄时在途超额买单必须自动撤销 (vwap_depth_thinned)
        acts_thin_cancel = enforce_risk_caps_and_plan(
            equity=100_000.0,
            cash=90_000.0,
            positions={},
            open_orders=[{"id": "big_thin", "symbol": m_thin_iran.yes.symbol, "side": "buy", "qty": "10000", "filled_qty": "0", "limit_price": "0.89"}],
            markets=[m_thin_iran],
            opportunities=opps_d,
            crypto_snaps={},
            regime="DEPLOY",
            window_fills=20,
            state={},
            now_ts=self.now_ts,
            profile=PROFILE_ALPHA_VWAP_CORE,
        )
        self.assertTrue(any(a.kind == "CANCEL" and a.order_id == "big_thin" and a.reason == "vwap_depth_thinned" for a in acts_thin_cancel))

        # 5. 轨道 E (alpha_vwap_no_cuba) 严格零古巴敞口 + 双边保守波动率杜绝高 RV 虚增 YES 伪优势 + 止损后 6h 冷却防拉锯
        m_btc_shock = make_market(
            "will-bitcoin-dip-to-47pt5k-in-december-2026",
            "Will Bitcoin dip to $47,500 in December?",
            0.89, 0.90, 0.10, 0.11, tick="0.01", vol_24h=60_000.0, one_day_change=0.32,
            desc="Binance 1 minute candle Low",
            yes_bids=((0.89, 15000.0), (0.88, 10000.0)),
        )
        # 现货仅距 47500 约 0.5% 且 IV=59% 即使按低波下界仍 >92%，应捕捉；若现货涨回 48400 则低波下界 <75% 自动拒绝防虚增
        btc_near = {"BTC": CryptoVolSnapshot(spot=47650.0, realized_vol_30d=0.89, implied_vol_atm=0.59)}
        opps_e = evaluate_opportunities([m_thin_iran, m_deep_cuba, m_btc_shock], btc_near, self.now_ts, "DEPLOY", profile=PROFILE_ALPHA_VWAP_NO_CUBA)
        self.assertTrue(all(o.theme != "CUBA" for o in opps_e))
        self.assertTrue(any(o.slug == m_btc_shock.slug and o.side == "YES" for o in opps_e))

        btc_far = {"BTC": CryptoVolSnapshot(spot=48400.0, realized_vol_30d=0.89, implied_vol_atm=0.59)}
        m_btc_trap = make_market(
            "will-bitcoin-dip-to-47pt5k-in-december-2026",
            "Will Bitcoin dip to $47,500 in December?",
            0.74, 0.75, 0.25, 0.26, tick="0.01", vol_24h=60_000.0, one_day_change=0.25,
            desc="Binance 1 minute candle Low",
            yes_bids=((0.74, 15000.0),),
        )
        opps_trap = evaluate_opportunities([m_btc_trap], btc_far, self.now_ts, "DEPLOY", profile=PROFILE_ALPHA_VWAP_NO_CUBA)
        self.assertEqual(opps_trap, [])

        # 止损冷却期内严禁立刻重买并撤销挂单
        acts_cd = enforce_risk_caps_and_plan(
            equity=100_000.0, cash=90_000.0, positions={},
            open_orders=[{"id": "o_cd", "symbol": m_btc_shock.yes.symbol, "side": "buy", "qty": "500", "filled_qty": "0", "limit_price": "0.89"}],
            markets=[m_btc_shock], opportunities=opps_e, crypto_snaps=btc_near,
            regime="DEPLOY", window_fills=20,
            state={"stopped_until": {m_btc_shock.yes.symbol: self.now_ts + 3600.0}},
            now_ts=self.now_ts, profile=PROFILE_ALPHA_VWAP_NO_CUBA,
        )
        self.assertTrue(any(a.kind == "CANCEL" and a.order_id == "o_cd" and a.reason == "stop_loss_cooldown" for a in acts_cd))
        self.assertFalse(any(a.kind == "BUY_LIMIT" and a.symbol == m_btc_shock.yes.symbol for a in acts_cd))

    def test_v9_close_only_stop_mm_disable_and_convex_barbell(self) -> None:
        """硬断言 V9：close_only 双确认兜底止损 + 禁用 MM 自动撤买单并保本下调卖单 + 防接飞刀 + 轨道 F/G 行为正确。"""
        # 1. close_only 持仓薄盘口 VWAP 虚标(0.60)严禁误斩；仅真实崩盘跌穿 0.22 连续三周期才触发紧急止损
        st: dict = {}
        pos_vwap_glitch = Position("CLOSE_ONLY_AI_YES.POLYMARKET", 1000.0, "1000", 0.90, 900.0, 0.59, 590.0, -310.0)
        for step in range(4):
            ag = enforce_risk_caps_and_plan(
                equity=99_000.0, cash=90_000.0, positions={pos_vwap_glitch.symbol: pos_vwap_glitch}, open_orders=[],
                markets=[], opportunities=[], crypto_snaps={}, regime="DEPLOY", window_fills=20,
                state=st, now_ts=self.now_ts + step * 60.0, profile=PROFILE_ALPHA_VWAP_NO_CUBA,
            )
            self.assertEqual(ag, [])
        pos_co = Position("CLOSE_ONLY_AI_YES.POLYMARKET", 1000.0, "1000", 0.90, 900.0, 0.18, 180.0, -720.0)
        a1 = enforce_risk_caps_and_plan(
            equity=99_000.0, cash=90_000.0, positions={pos_co.symbol: pos_co}, open_orders=[],
            markets=[], opportunities=[], crypto_snaps={}, regime="DEPLOY", window_fills=20,
            state=st, now_ts=self.now_ts + 300.0, profile=PROFILE_ALPHA_VWAP_NO_CUBA,
        )
        self.assertEqual(a1, [])
        a2 = enforce_risk_caps_and_plan(
            equity=99_000.0, cash=90_000.0, positions={pos_co.symbol: pos_co}, open_orders=[],
            markets=[], opportunities=[], crypto_snaps={}, regime="DEPLOY", window_fills=20,
            state=st, now_ts=self.now_ts + 360.0, profile=PROFILE_ALPHA_VWAP_NO_CUBA,
        )
        self.assertEqual(a2, [])
        a3 = enforce_risk_caps_and_plan(
            equity=99_000.0, cash=90_000.0, positions={pos_co.symbol: pos_co}, open_orders=[],
            markets=[], opportunities=[], crypto_snaps={}, regime="DEPLOY", window_fills=20,
            state=st, now_ts=self.now_ts + 420.0, profile=PROFILE_ALPHA_VWAP_NO_CUBA,
        )
        self.assertTrue(any(a.kind == "SELL_MARKET" and "close_only_emergency_stop" in a.reason for a in a3))

        # 2. Desk E (mm_budget_frac=0) 撤销在途 MM 买单，并将 Fed 0.900001 的 0.91 卖单精准下调至 0.90 保本离场
        m_fed = make_market(
            "will-the-fed-increase-interest-rates-by-25-bps-after-the-january-2027-meeting-20260729233815506",
            "Fed +25 bps?", 0.86, 0.87, 0.13, 0.14, end_iso="2027-01-28T04:59:00Z", tick="0.01", vol_24h=300_000.0,
        )
        pos_fed = Position(m_fed.yes.symbol, 8000.0, "8000", 0.900001, 7200.01, 0.86, 6880.0, -320.0)
        acts_mm = enforce_risk_caps_and_plan(
            equity=99_000.0, cash=50_000.0, positions={pos_fed.symbol: pos_fed},
            open_orders=[
                {"id": "mm_buy_1", "symbol": m_fed.yes.symbol, "side": "buy", "qty": "1000", "filled_qty": "0", "limit_price": "0.86"},
                {"id": "mm_sell_1", "symbol": m_fed.yes.symbol, "side": "sell", "qty": "8000", "filled_qty": "0", "limit_price": "0.91"},
            ],
            markets=[m_fed], opportunities=[], crypto_snaps={}, regime="DEPLOY", window_fills=20,
            state={}, now_ts=self.now_ts, profile=PROFILE_ALPHA_VWAP_NO_CUBA,
        )
        self.assertTrue(any(a.kind == "CANCEL" and a.order_id == "mm_buy_1" and a.reason == "mm_disabled" for a in acts_mm))
        self.assertTrue(any(a.kind == "SELL_LIMIT" and a.symbol == m_fed.yes.symbol and a.limit_price == "0.9" for a in acts_mm))

        # 3. 轨道 G (alpha_convex_barbell) 正确生成非对称凸性买单且低价期权不触发 12% 误止损，大赚 +$35k 切入 DEFEND_LEAD
        m_btc52 = make_market(
            "will-bitcoin-reach-52pt5k-in-december-2026", "Will Bitcoin reach $52,500 in December?",
            0.17, 0.18, 0.82, 0.83, tick="0.01", vol_24h=75_000.0, desc="Binance 1 minute candle High",
            yes_bids=((0.17, 500.0),),
        )
        m_h200 = make_market(
            "h200-average-rental-price-in-december-2026-above-5pt50",
            "Will the average Ornn H200 rental price in December 2026 be above $5.50?",
            0.023, 0.024, 0.976, 0.977, tick="0.001", vol_24h=70_000.0,
            yes_bids=((0.023, 70.0),),
        )
        opps_g = evaluate_opportunities([m_btc52, m_h200], {}, self.now_ts, "DEPLOY", profile=PROFILE_ALPHA_CONVEX_BARBELL)
        self.assertEqual(len(opps_g), 2)
        self.assertTrue(all(o.risk_tier == "convex" and o.side == "YES" for o in opps_g))
        pos_cvx = Position(m_btc52.yes.symbol, 50000.0, "50000", 0.20, 10000.0, 0.17, 8500.0, -1500.0)
        acts_g = enforce_risk_caps_and_plan(
            equity=98_500.0, cash=88_500.0, positions={pos_cvx.symbol: pos_cvx}, open_orders=[],
            markets=[m_btc52, m_h200], opportunities=opps_g, crypto_snaps={}, regime="DEPLOY", window_fills=20,
            state={}, now_ts=self.now_ts, profile=PROFILE_ALPHA_CONVEX_BARBELL,
        )
        self.assertFalse(any(a.kind == "SELL_MARKET" for a in acts_g))
        self.assertEqual(determine_regime(self.now_ts, 136_000.0, 100_000.0, {}), "DEFEND_LEAD")

        # 4. 轨道 F (alpha_clean_sprint) 启用新 Dec 31 深盘锚点（含 xAI NO）且 0% MM
        m_xai = make_market(
            "will-xai-have-the-best-ai-model-at-the-end-of-december-2026",
            "Will xAI have the best AI model at the end of December 2026?",
            0.011, 0.013, 0.987, 0.989, tick="0.001", vol_24h=115_000.0,
            no_bids=((0.987, 25000.0),),
        )
        opps_f = evaluate_opportunities([m_xai], {}, self.now_ts, "DEPLOY", profile=PROFILE_ALPHA_CLEAN_SPRINT)
        self.assertEqual(len(opps_f), 1)
        self.assertEqual(opps_f[0].side, "NO")

        # 5. 近障碍高 Gamma 过滤 & 深虚值安全 carry & 量化止损防单跳洗盘
        m_btc50 = make_market(
            "will-bitcoin-reach-50k-in-december-2026",
            "Will Bitcoin reach $50,000 in December?",
            0.83, 0.85, 0.15, 0.17, tick="0.01", vol_24h=200_000.0,
            yes_bids=((0.83, 20000.0),),
            end_iso="2026-12-28T15:00:00Z",
        )
        m_btc45 = make_market(
            "will-bitcoin-dip-to-45k-in-december-2026",
            "Will Bitcoin dip to $45,000 in December?",
            0.023, 0.026, 0.974, 0.977, tick="0.001", vol_24h=200_000.0,
            no_bids=((0.974, 20000.0),),
            end_iso="2026-12-28T15:00:00Z",
        )
        snaps_near = {"BTC": CryptoVolSnapshot(spot=49769.0, realized_vol_30d=0.55, implied_vol_atm=0.55)}
        opps_near = evaluate_opportunities([m_btc50, m_btc45], snaps_near, self.now_ts, "DEPLOY", profile=PROFILE_ALPHA_CLEAN_SPRINT)
        self.assertEqual([o.slug for o in opps_near], ["will-bitcoin-dip-to-45k-in-december-2026"])
        self.assertEqual(opps_near[0].side, "NO")

        # BTC 小幅回撤导致 fair=0.79 vs bid=0.83 (gap=0.04 < 0.06) 不得触发市价洗盘止损
        pos_50 = {m_btc50.yes.symbol: Position(m_btc50.yes.symbol, 5000.0, "5000", 0.86, 4300.0, 0.83, 4150.0, -150.0)}
        snaps_tick = {"BTC": CryptoVolSnapshot(spot=49580.0, realized_vol_30d=0.55, implied_vol_atm=0.55)}
        st_tick: dict = {}
        acts_no_whipsaw = enforce_risk_caps_and_plan(
            equity=99_000.0, cash=94_000.0, positions=pos_50, open_orders=[],
            markets=[m_btc50], opportunities=[], crypto_snaps=snaps_tick, regime="DEPLOY", window_fills=20,
            state=st_tick, now_ts=self.now_ts, profile=PROFILE_ALPHA_CLEAN_SPRINT,
        )
        self.assertFalse(any(a.kind == "SELL_MARKET" for a in acts_no_whipsaw))

        # 真正跌破 6¢+ 负偏（gap 约 0.11 < 0.25）需双周期确认才止损
        snaps_drop = {"BTC": CryptoVolSnapshot(spot=49400.0, realized_vol_30d=0.55, implied_vol_atm=0.55)}
        acts_drop1 = enforce_risk_caps_and_plan(
            equity=99_000.0, cash=94_000.0, positions=pos_50, open_orders=[],
            markets=[m_btc50], opportunities=[], crypto_snaps=snaps_drop, regime="DEPLOY", window_fills=20,
            state=st_tick, now_ts=self.now_ts + 60, profile=PROFILE_ALPHA_CLEAN_SPRINT,
        )
        self.assertFalse(any(a.kind == "SELL_MARKET" for a in acts_drop1))
        acts_drop2 = enforce_risk_caps_and_plan(
            equity=99_000.0, cash=94_000.0, positions=pos_50, open_orders=[],
            markets=[m_btc50], opportunities=[], crypto_snaps=snaps_drop, regime="DEPLOY", window_fills=20,
            state=st_tick, now_ts=self.now_ts + 120, profile=PROFILE_ALPHA_CLEAN_SPRINT,
        )
        self.assertTrue(any(a.kind == "SELL_MARKET" and a.symbol == m_btc50.yes.symbol for a in acts_drop2))

    def test_v10_post_midnight_strikers_gate_and_catalyst_band(self) -> None:
        """硬断言 V10：午夜门禁前 0 委托 + 0.30-0.96 催化区间 + 跨窗催化锚点 + 禁用近障碍量化洗盘止损。"""
        pre_midnight_ts = datetime(2026, 12, 30, 23, 45, 0, tzinfo=timezone.utc).timestamp()
        post_midnight_ts = datetime(2026, 12, 31, 0, 5, 0, tzinfo=timezone.utc).timestamp()

        m_eu = make_market(
            "eu-country-blames-russia-for-new-sabotage-attack-by-december-31-2026-20261119",
            "EU country blames Russia for new sabotage attack by December 31, 2026?",
            0.34, 0.38, 0.62, 0.66, tick="0.01", vol_24h=70_000.0,
            yes_bids=((0.34, 5000.0),), no_bids=((0.62, 5000.0),),
            end_iso="2027-01-01T04:59:00Z",
        )
        m_cuba_jan5 = make_market(
            "us-x-cuba-effective-ceasefire-continues-through-january-5-2027",
            "US x Cuba effective ceasefire continues through January 5, 2027?",
            0.79, 0.81, 0.19, 0.21, tick="0.01", vol_24h=95_000.0,
            yes_bids=((0.79, 12000.0),),
            end_iso="2027-01-06T04:59:00Z",
        )
        m_btc475 = make_market(
            "will-bitcoin-dip-to-47pt5k-in-december-2026-from-december-24",
            "Will Bitcoin dip to $47,500 in December?",
            0.14, 0.16, 0.84, 0.86, tick="0.01", vol_24h=130_000.0,
            yes_bids=((0.14, 5000.0),), no_bids=((0.84, 15000.0),),
            end_iso="2027-01-01T05:00:00Z",
        )
        m_dead_50 = make_market(
            "will-bitcoin-reach-50k-in-december-2026-from-december-28",
            "Will Bitcoin reach $50,000 in December?",
            0.998, 0.999, 0.001, 0.002, tick="0.001", vol_24h=140_000.0,
            yes_bids=((0.998, 15000.0),), no_bids=((0.001, 5000.0),),
            end_iso="2027-01-01T05:00:00Z",
        )
        snaps = {"BTC": CryptoVolSnapshot(spot=50010.0, realized_vol_30d=0.55, implied_vol_atm=0.55)}
        mkts = [m_eu, m_cuba_jan5, m_btc475, m_dead_50]

        # 1. 午夜门禁前（23:45Z）严格返回空机会与空动作
        for prof in (PROFILE_ALPHA_STRIKER_BREAKOUT, PROFILE_ALPHA_STRIKER_CORRIDOR):
            self.assertEqual(evaluate_opportunities(mkts, snaps, pre_midnight_ts, "DEPLOY", profile=prof), [])
            acts_pre = enforce_risk_caps_and_plan(
                equity=100_000.0, cash=100_000.0, positions={}, open_orders=[],
                markets=mkts, opportunities=[], crypto_snaps=snaps, regime="DEPLOY", window_fills=0,
                state={}, now_ts=pre_midnight_ts, profile=prof,
            )
            self.assertEqual(acts_pre, [])

        # 2. 午夜门禁后（00:05Z）：Breakout 买 EU NO + BTC dip 47.5k NO；Corridor 买 EU YES + BTC dip 47.5k YES；跨窗 Cuba Jan5 与已敲出死合约严禁买入
        opps_h = evaluate_opportunities(mkts, snaps, post_midnight_ts, "DEPLOY", profile=PROFILE_ALPHA_STRIKER_BREAKOUT)
        by_slug_h = {o.slug: o for o in opps_h}
        self.assertEqual(by_slug_h[m_eu.slug].side, "NO")
        self.assertNotIn(m_cuba_jan5.slug, by_slug_h)
        self.assertEqual(by_slug_h[m_btc475.slug].side, "NO")
        self.assertNotIn(m_dead_50.slug, by_slug_h)

        opps_i = evaluate_opportunities(mkts, snaps, post_midnight_ts, "DEPLOY", profile=PROFILE_ALPHA_STRIKER_CORRIDOR)
        by_slug_i = {o.slug: o for o in opps_i}
        self.assertEqual(by_slug_i[m_eu.slug].side, "NO")
        self.assertNotIn(m_cuba_jan5.slug, by_slug_i)
        self.assertEqual(by_slug_i[m_btc475.slug].side, "YES")
        self.assertNotIn(m_dead_50.slug, by_slug_i)

        # 2b. V10.6 跨窗薄盘虚跌自救：Desk H 处于 DD_FREEZE 时仍立即零费挂 0.80 卖单，15 分钟后仍虚跌则按买一深度分批解锁
        m_cuba_jan5_thin = make_market(
            "us-x-cuba-effective-ceasefire-continues-through-january-5-2027",
            "US x Cuba effective ceasefire continues through January 5, 2027?",
            0.79, 0.80, 0.20, 0.21, tick="0.01", vol_24h=95_000.0,
            yes_bids=((0.79, 650.0), (0.78, 1600.0)),
            end_iso="2027-01-06T04:59:00Z",
        )
        m_cuba_jan5_thin.yes.bid_size = 650.0
        pos_jan5 = {
            m_cuba_jan5_thin.yes.symbol: Position(
                m_cuba_jan5_thin.yes.symbol, 13000.0, "13000", 0.8007, 10409.1, 0.446, 5798.0, -4611.1
            ),
            # 碎股 (<$25 成本) 严禁触发 2d 止损刷单
            m_btc475.yes.symbol: Position(
                m_btc475.yes.symbol, 12.72, "12.72", 0.604, 7.68, 0.30, 3.82, -3.86
            ),
        }
        st_rescue: dict = {}
        acts_r1 = enforce_risk_caps_and_plan(
            equity=94_500.0, cash=76_900.0, positions=pos_jan5, open_orders=[],
            markets=[m_cuba_jan5_thin, m_btc475], opportunities=[], crypto_snaps=snaps,
            regime="DD_FREEZE", window_fills=38, state=st_rescue, now_ts=post_midnight_ts,
            profile=PROFILE_ALPHA_STRIKER_BREAKOUT,
        )
        self.assertTrue(any(a.kind == "SELL_LIMIT" and a.symbol == m_cuba_jan5_thin.yes.symbol and a.limit_price == "0.8" for a in acts_r1))
        self.assertFalse(any(a.symbol == m_btc475.yes.symbol and "stop_loss" in a.reason for a in acts_r1))

        acts_r2 = enforce_risk_caps_and_plan(
            equity=94_500.0, cash=76_900.0, positions=pos_jan5,
            open_orders=[{"id": "s_j5", "symbol": m_cuba_jan5_thin.yes.symbol, "side": "sell", "qty": "13000", "filled_qty": "0", "limit_price": "0.8"}],
            markets=[m_cuba_jan5_thin, m_btc475], opportunities=[], crypto_snaps=snaps,
            regime="DD_FREEZE", window_fills=38, state=st_rescue, now_ts=post_midnight_ts + 400.0,
            profile=PROFILE_ALPHA_STRIKER_BREAKOUT,
        )
        self.assertTrue(any(a.kind == "SELL_LIMIT" and a.symbol == m_cuba_jan5_thin.yes.symbol and a.limit_price == "0.78" and a.qty == 2250.0 and a.reason == "legacy_vwap_cliff_tranche_unlock" for a in acts_r2))
        self.assertTrue(any(a.kind == "SELL_LIMIT" and a.symbol == m_cuba_jan5_thin.yes.symbol and a.limit_price == "0.8" and a.qty == 10750.0 and a.reason == "legacy_zero_fee_passive_recycle" for a in acts_r2))

        # 2c. V10.8 宽点差下挫场景（0.72/0.77, mark=0.228）：压至卖一前 1 跳 0.76 抢跑并允许 85% 成本线（0.72）扫盘出清
        m_cuba_jan5_drop = make_market(
            "us-x-cuba-effective-ceasefire-continues-through-january-5-2027",
            "US x Cuba effective ceasefire continues through January 5, 2027?",
            0.72, 0.77, 0.23, 0.28, tick="0.01", vol_24h=95_000.0,
            yes_bids=((0.72, 1200.0), (0.71, 400.0)),
            end_iso="2027-01-06T04:59:00Z",
        )
        pos_jan5_drop = {
            m_cuba_jan5_drop.yes.symbol: Position(
                m_cuba_jan5_drop.yes.symbol, 10000.0, "10000", 0.8007, 8007.0, 0.228, 2280.0, -5727.0
            ),
        }
        st_drop: dict = {}
        acts_d1 = enforce_risk_caps_and_plan(
            equity=93_200.0, cash=79_200.0, positions=pos_jan5_drop,
            open_orders=[{"id": "s_old", "symbol": m_cuba_jan5_drop.yes.symbol, "side": "sell", "qty": "10000", "filled_qty": "0", "limit_price": "0.78"}],
            markets=[m_cuba_jan5_drop], opportunities=[], crypto_snaps=snaps,
            regime="DD_FREEZE", window_fills=50, state=st_drop, now_ts=post_midnight_ts,
            profile=PROFILE_ALPHA_STRIKER_BREAKOUT,
        )
        self.assertTrue(any(a.kind == "CANCEL" and a.reason == "legacy_reprice_front_ask" for a in acts_d1))
        self.assertTrue(any(a.kind == "SELL_LIMIT" and a.limit_price == "0.76" and a.qty == 10000.0 for a in acts_d1))
        acts_d2 = enforce_risk_caps_and_plan(
            equity=93_200.0, cash=79_200.0, positions=pos_jan5_drop,
            open_orders=[{"id": "s_new", "symbol": m_cuba_jan5_drop.yes.symbol, "side": "sell", "qty": "10000", "filled_qty": "0", "limit_price": "0.76"}],
            markets=[m_cuba_jan5_drop], opportunities=[], crypto_snaps=snaps,
            regime="DD_FREEZE", window_fills=50, state=st_drop, now_ts=post_midnight_ts + 400.0,
            profile=PROFILE_ALPHA_STRIKER_BREAKOUT,
        )
        self.assertTrue(any(a.kind == "SELL_LIMIT" and a.limit_price == "0.71" and a.qty == 1600.0 and a.reason == "legacy_vwap_cliff_tranche_unlock" for a in acts_d2))
        self.assertTrue(any(a.kind == "SELL_LIMIT" and a.limit_price == "0.76" and a.qty == 8400.0 and a.reason == "legacy_zero_fee_passive_recycle" for a in acts_d2))

        # 凸性档死合约硬拦截（0.001/0.002 已敲出期权绝不误买） + H 轨突破 BTC 52.5k 催化实仓不受薄买单压扁
        m_dead_cvx = make_market(
            "will-bitcoin-reach-55k-in-december-2026",
            "Will Bitcoin reach $55,000 in December?",
            0.001, 0.002, 0.998, 0.999, tick="0.001", vol_24h=120_000.0,
            yes_bids=((0.001, 500.0),), end_iso="2027-01-01T05:00:00Z",
        )
        self.assertEqual(evaluate_opportunities([m_dead_cvx], snaps, post_midnight_ts, "DEPLOY", profile=PROFILE_ALPHA_STRIKER_BREAKOUT), [])

        m_btc525 = make_market(
            "will-bitcoin-reach-52pt5k-in-december-2026",
            "Will Bitcoin reach $52,500 in December?",
            0.391, 0.398, 0.602, 0.609, tick="0.001", vol_24h=150_000.0,
            yes_bids=((0.391, 400.0),), end_iso="2027-01-01T05:00:00Z",
        )
        m_btc55_live = make_market(
            "will-bitcoin-reach-55k-in-december-2026",
            "Will Bitcoin reach $55,000 in December?",
            0.058, 0.062, 0.938, 0.942, tick="0.001", vol_24h=120_000.0,
            yes_bids=((0.058, 500.0),), end_iso="2027-01-01T05:00:00Z",
        )
        opps_prio = evaluate_opportunities([m_btc55_live, m_eu, m_btc525], snaps, post_midnight_ts, "DEPLOY", profile=PROFILE_ALPHA_STRIKER_BREAKOUT)
        self.assertEqual(
            [o.slug for o in opps_prio],
            [m_eu.slug, m_btc525.slug, m_btc55_live.slug],
        )
        opps_525 = [o for o in opps_prio if o.slug == m_btc525.slug]
        self.assertEqual(len(opps_525), 1)
        self.assertEqual(opps_525[0].side, "YES")
        acts_525 = enforce_risk_caps_and_plan(
            equity=100_000.0, cash=95_000.0, positions={}, open_orders=[],
            markets=[m_btc525], opportunities=opps_525, crypto_snaps=snaps, regime="DEPLOY", window_fills=20,
            state={}, now_ts=post_midnight_ts, profile=PROFILE_ALPHA_STRIKER_BREAKOUT,
        )
        buys_525 = [a for a in acts_525 if a.kind == "BUY_LIMIT" and a.symbol == m_btc525.yes.symbol]
        self.assertEqual(len(buys_525), 1)
        self.assertGreater(buys_525[0].qty * buys_525[0].est_price, 10_000.0)

        # 3. 锋线轨道显式锚点禁用 2c 加密量化洗盘止损（BTC 回撤不触发 SELL_MARKET）
        pos_475 = {m_btc475.no.symbol: Position(m_btc475.no.symbol, 5000.0, "5000", 0.85, 4250.0, 0.84, 4200.0, -50.0)}
        snaps_dip = {"BTC": CryptoVolSnapshot(spot=48900.0, realized_vol_30d=0.55, implied_vol_atm=0.55)}
        acts_hold = enforce_risk_caps_and_plan(
            equity=100_000.0, cash=95_000.0, positions=pos_475, open_orders=[],
            markets=[m_btc475], opportunities=[], crypto_snaps=snaps_dip, regime="DEPLOY", window_fills=20,
            state={}, now_ts=post_midnight_ts, profile=PROFILE_ALPHA_STRIKER_BREAKOUT,
        )
        self.assertFalse(any(a.kind == "SELL_MARKET" for a in acts_hold))

        # 4. 堡垒轨道 J (alpha_clean_fortress)：午夜前空仓、拦截 0.88 Wave-2 赌单、放行 0.975 安全债与深买盘 BTC $42.5k NO
        post_j_ts = datetime(2026, 12, 31, 0, 7, 0, tzinfo=timezone.utc).timestamp()
        m_w2_risky = make_market(
            "wave2-risky-88", "Some risky Jan 2 event?",
            0.875, 0.885, 0.115, 0.125, tick="0.001", vol_24h=80_000.0,
            yes_bids=((0.875, 10000.0),), end_iso="2027-01-02T12:00:00Z",
        )
        m_w2_safe = make_market(
            "wave2-safe-975", "Some ultra safe Jan 2 event?",
            0.973, 0.977, 0.023, 0.027, tick="0.001", vol_24h=80_000.0,
            yes_bids=((0.973, 10000.0),), end_iso="2027-01-02T12:00:00Z",
        )
        m_btc425 = make_market(
            "will-bitcoin-dip-to-42pt5k-in-december-2026-from-december-5",
            "Will Bitcoin dip to $42,500 in December?",
            0.010, 0.012, 0.988, 0.990, tick="0.001", vol_24h=62_000.0,
            no_bids=((0.988, 25000.0),), end_iso="2027-01-01T05:00:00Z",
        )
        self.assertEqual(evaluate_opportunities([m_w2_risky, m_w2_safe, m_btc425], snaps, pre_midnight_ts, "DEPLOY", profile=PROFILE_ALPHA_CLEAN_FORTRESS), [])
        opps_j = evaluate_opportunities([m_w2_risky, m_w2_safe, m_btc425], snaps, post_j_ts, "DEPLOY", profile=PROFILE_ALPHA_CLEAN_FORTRESS)
        slugs_j = {o.slug: o.side for o in opps_j}
        self.assertNotIn("wave2-risky-88", slugs_j)
        self.assertNotIn("will-bitcoin-reach-55000-by-december-31-2026-from-december-9", PROFILE_ALPHA_CLEAN_FORTRESS.anchors)
        self.assertNotIn("us-x-cuba-effective-ceasefire-continues-through-december-31-2026", PROFILE_ALPHA_CLEAN_FORTRESS.anchors)
        self.assertEqual(slugs_j.get("wave2-safe-975"), "YES")
        self.assertEqual(slugs_j.get(m_btc425.slug), "NO")

    def test_v10_9_legacy_floor_pullup_and_fortress_bonds(self) -> None:
        """硬断言 V10.9：旧仓回收严格守住 85% 成本底价并立即拉回低价挂单 + 堡垒 J 放行 17:00Z/05:00Z 深盘安全债且不误触发 30d 高波止损。"""
        post_j_ts = datetime(2026, 12, 31, 5, 30, 0, tzinfo=timezone.utc).timestamp()

        # 1. Section 2b：avg_cost=0.80 遭遇薄盘虚跌(mark=0.10)且盘口跌至 0.55/0.56 时，必须立即撤掉 0.55 卖单并拉回 >=0.68
        m_cuba_j5 = make_market(
            "us-x-cuba-effective-ceasefire-continues-through-january-5-2027",
            "US x Cuba ceasefire Jan 5?",
            0.55, 0.56, 0.44, 0.45, tick="0.01", vol_24h=80_000.0,
            yes_bids=((0.55, 25.0), (0.50, 100.0)), end_iso="2027-01-06T04:59:00Z",
        )
        pos_cuba = {m_cuba_j5.yes.symbol: Position(m_cuba_j5.yes.symbol, 8554.0, "8554", 0.80, 6843.2, 0.10, 855.4, -5987.8)}
        open_low = [{"id": "low_sell_55", "symbol": m_cuba_j5.yes.symbol, "side": "sell", "qty": "8554", "filled_qty": "0", "limit_price": "0.55"}]
        # 即使在 120s 冷却期内，低于 85% 成本底价的挂单也必须立即撤改拉回
        st_pull = {"last_reprice_at": {f"{m_cuba_j5.yes.symbol}:legacy_sell": post_j_ts - 10.0}}
        acts_pull = enforce_risk_caps_and_plan(
            equity=93_000.0, cash=80_000.0, positions=pos_cuba, open_orders=open_low,
            markets=[m_cuba_j5], opportunities=[], crypto_snaps={}, regime="DD_FREEZE", window_fills=59,
            state=st_pull, now_ts=post_j_ts, profile=PROFILE_ALPHA_STRIKER_BREAKOUT,
        )
        self.assertTrue(any(a.kind == "CANCEL" and a.order_id == "low_sell_55" for a in acts_pull))
        sells_pull = [a for a in acts_pull if a.kind == "SELL_LIMIT" and a.symbol == m_cuba_j5.yes.symbol]
        self.assertEqual(len(sells_pull), 1)
        self.assertGreaterEqual(float(sells_pull[0].limit_price or "0"), 0.68)

        # 2. 堡垒轨道 J：放行 OpenAI YES / Google NO / ETH $1800 NO / BTC dip $47.5k NO，且 30d 90.7% 历史高波不误止损
        m_oai = make_market(
            "will-openai-have-the-best-ai-model-at-the-end-of-december-2026",
            "Will OpenAI have the best AI model at the end of December 2026?",
            0.972, 0.978, 0.022, 0.028, tick="0.001", vol_24h=250_000.0,
            yes_bids=((0.972, 16000.0),), end_iso="2027-01-01T04:59:00Z",
        )
        m_eth = make_market(
            "will-ethereum-reach-1800-in-december-2026",
            "Will Ethereum reach $1,800 in December?",
            0.023, 0.025, 0.975, 0.977, tick="0.001", vol_24h=100_000.0,
            no_bids=((0.975, 9000.0),), end_iso="2027-01-01T05:00:00Z",
        )
        m_btc475_j = make_market(
            "will-bitcoin-dip-to-47pt5k-in-december-2026-from-december-24",
            "Will Bitcoin dip to $47,500 in December?",
            0.020, 0.022, 0.978, 0.980, tick="0.001", vol_24h=200_000.0,
            no_bids=((0.978, 20000.0),), end_iso="2027-01-01T05:00:00Z",
        )
        snaps_hi_rv = {
            "BTC": CryptoVolSnapshot(spot=51220.0, realized_vol_30d=0.907, implied_vol_atm=0.574),
            "ETH": CryptoVolSnapshot(spot=1645.0, realized_vol_30d=0.779, implied_vol_atm=0.631),
        }
        opps_j2 = evaluate_opportunities([m_oai, m_eth, m_btc475_j], snaps_hi_rv, post_j_ts, "DEPLOY", profile=PROFILE_ALPHA_CLEAN_FORTRESS)
        by_slug_j2 = {o.slug: o.side for o in opps_j2}
        self.assertEqual(by_slug_j2.get(m_oai.slug), "YES")
        self.assertEqual(by_slug_j2.get(m_eth.slug), "NO")
        self.assertEqual(by_slug_j2.get(m_btc475_j.slug), "NO")

        pos_j_475 = {m_btc475_j.no.symbol: Position(m_btc475_j.no.symbol, 10000.0, "10000", 0.979, 9790.0, 0.978, 9780.0, -10.0)}
        acts_j_hold = enforce_risk_caps_and_plan(
            equity=99_650.0, cash=60_000.0, positions=pos_j_475, open_orders=[],
            markets=[m_btc475_j], opportunities=[], crypto_snaps=snaps_hi_rv, regime="DEPLOY", window_fills=107,
            state={}, now_ts=post_j_ts, profile=PROFILE_ALPHA_CLEAN_FORTRESS,
        )
        self.assertFalse(any(a.kind == "SELL_MARKET" for a in acts_j_hold))

        # 3. V10.10 独立日回撤冻结线：锋线轨道 H/I 允许日内 -10% 催化波动不冻结，堡垒 J 严守 -2.5% 冻结
        self.assertEqual(
            determine_regime(post_j_ts, 93_900.0, 100_000.0, {}, dd_freeze_frac=PROFILE_ALPHA_STRIKER_BREAKOUT.dd_freeze_frac),
            "DEPLOY",
        )
        self.assertEqual(
            determine_regime(post_j_ts, 93_900.0, 100_000.0, {}, dd_freeze_frac=PROFILE_ALPHA_CLEAN_FORTRESS.dd_freeze_frac),
            "DD_FREEZE",
        )

        # 4. V10.11 跨窗 BTC $52k (Dec 28 - Jan 3) 正交分轨：堡垒 J 严禁碰跨窗，H 轨做多 YES 冲提前触碰结算，I 轨做空 NO 吃时间衰减/回落
        m_btc52k_j3 = make_market(
            "will-bitcoin-reach-52k-december-28-january-3-2027",
            "Will Bitcoin reach $52,000 December 28-January 3?",
            0.78, 0.79, 0.21, 0.22, tick="0.01", vol_24h=62_000.0,
            yes_bids=((0.77, 800.0), (0.76, 8900.0)),
            no_bids=((0.21, 700.0), (0.20, 8300.0)),
            end_iso="2027-01-04T05:00:00Z",
        )
        self.assertEqual(evaluate_opportunities([m_btc52k_j3], snaps_hi_rv, post_j_ts, "DEPLOY", profile=PROFILE_ALPHA_CLEAN_FORTRESS), [])
        opps_h_52 = evaluate_opportunities([m_btc52k_j3], snaps_hi_rv, post_j_ts, "DEPLOY", profile=PROFILE_ALPHA_STRIKER_BREAKOUT)
        self.assertEqual([(o.slug, o.side) for o in opps_h_52], [(m_btc52k_j3.slug, "YES")])
        opps_i_52 = evaluate_opportunities([m_btc52k_j3], snaps_hi_rv, post_j_ts, "DEPLOY", profile=PROFILE_ALPHA_STRIKER_CORRIDOR)
        self.assertEqual([(o.slug, o.side) for o in opps_i_52], [(m_btc52k_j3.slug, "NO")])

        # 5. V10.13 方案 B：凸性赢家超额 VWAP 零费减仓解锁 + Wave-2 绝不绕过 VWAP 硬盾（防止薄盘 1/1 停火冲破切段估值）
        m_btc52k_win = make_market(
            "will-bitcoin-reach-52k-december-28-january-3-2027",
            "Will Bitcoin reach $52,000 December 28-January 3?",
            0.65, 0.66, 0.34, 0.35, tick="0.01", vol_24h=55_000.0,
            no_bids=((0.34, 700.0), (0.33, 3600.0), (0.32, 4700.0), (0.16, 12000.0)),
            end_iso="2027-01-04T05:00:00Z",
        )
        m_iran_j1 = make_market(
            "israel-x-iran-ceasefire-continues-through-january-1-2027",
            "Israel x Iran ceasefire continues through January 1, 2027?",
            0.88, 0.90, 0.10, 0.12, tick="0.01", vol_24h=85_000.0,
            yes_bids=((0.88, 760.0), (0.87, 400.0), (0.85, 1144.0), (0.50, 20000.0)),
            end_iso="2027-01-02T04:59:00Z",
        )
        pos_i_excess = {
            m_btc52k_win.no.symbol: Position(m_btc52k_win.no.symbol, 21142.0, "21142", 0.2524, 5336.0, 0.2319, 4902.0, -434.0),
        }
        open_i_bad = [
            {"id": "bad_iran_18k", "symbol": m_iran_j1.yes.symbol, "side": "buy", "qty": "18414", "filled_qty": "0", "limit_price": "0.89"},
            {"id": "bad_btc52_add", "symbol": m_btc52k_win.no.symbol, "side": "buy", "qty": "2960", "filled_qty": "0", "limit_price": "0.32"},
        ]
        opps_i_v13 = evaluate_opportunities([m_btc52k_win, m_iran_j1], snaps_hi_rv, post_j_ts, "DEPLOY", profile=PROFILE_ALPHA_STRIKER_CORRIDOR)
        acts_i_v13 = enforce_risk_caps_and_plan(
            equity=96_250.0, cash=77_000.0, positions=pos_i_excess, open_orders=open_i_bad,
            markets=[m_btc52k_win, m_iran_j1], opportunities=opps_i_v13, crypto_snaps=snaps_hi_rv,
            regime="DEPLOY", window_fills=200, state={}, now_ts=post_j_ts,
            profile=PROFILE_ALPHA_STRIKER_CORRIDOR,
        )
        self.assertTrue(any(a.kind == "CANCEL" and a.order_id == "bad_iran_18k" and a.reason in ("vwap_depth_thinned", "no_longer_qualified") for a in acts_i_v13))
        self.assertFalse(any(a.kind == "BUY_LIMIT" and a.symbol == m_iran_j1.yes.symbol for a in acts_i_v13))
        self.assertTrue(any(a.kind == "CANCEL" and a.order_id == "bad_btc52_add" and a.reason in ("target_cap_already_filled", "no_longer_qualified") for a in acts_i_v13))
        trim_sells = [a for a in acts_i_v13 if a.kind == "SELL_LIMIT" and a.symbol == m_btc52k_win.no.symbol and "convex_vwap_excess_trim" in a.reason]
        self.assertEqual(len(trim_sells), 1)
        self.assertEqual(trim_sells[0].limit_price, "0.35")
        self.assertGreater(trim_sells[0].qty, 10_000.0)
        self.assertLess(trim_sells[0].qty, 14_000.0)

        # 6. V10.15：7-tick 0.001 深盘零费做市（买一+1 tick 队首 0.914，卖一-1 tick 队首 0.919）+ 赛前自动避让（在启用 MM 的 QuantMM 轨道校验）
        m_manu = make_market(
            "will-manchester-united-be-relegated-from-premier-league-2026-27",
            "Will Manchester United be relegated from the Premier League?",
            0.080, 0.087, 0.913, 0.920, tick="0.001", vol_24h=55_000.0,
            no_bids=((0.913, 40000.0), (0.910, 80000.0)),
            end_iso="2027-07-01T03:59:00Z",
        )
        acts_manu_buy = enforce_risk_caps_and_plan(
            equity=98_000.0, cash=78_000.0, positions={}, open_orders=[],
            markets=[m_manu], opportunities=[], crypto_snaps={},
            regime="DEPLOY", window_fills=200, state={}, now_ts=post_j_ts,
            profile=PROFILE_ALPHA_QUANT_MM,
        )
        manu_buys = [a for a in acts_manu_buy if a.symbol == m_manu.no.symbol and a.reason == "mm_zero_fee_passive_bid"]
        self.assertEqual(len(manu_buys), 1)
        self.assertEqual(manu_buys[0].limit_price, "0.914")
        acts_manu_sell = enforce_risk_caps_and_plan(
            equity=98_000.0, cash=65_000.0,
            positions={m_manu.no.symbol: Position(m_manu.no.symbol, 5000.0, "5000", 0.914, 4570.0, 0.913, 4565.0, -5.0)},
            open_orders=[], markets=[m_manu], opportunities=[], crypto_snaps={},
            regime="DEPLOY", window_fills=200, state={}, now_ts=post_j_ts,
            profile=PROFILE_ALPHA_QUANT_MM,
        )
        manu_sells = [a for a in acts_manu_sell if a.kind == "SELL_LIMIT" and a.symbol == m_manu.no.symbol]
        self.assertEqual(len(manu_sells), 1)
        self.assertEqual(manu_sells[0].limit_price, "0.919")
        pre_match_ts = datetime(2027, 1, 2, 10, 45, 0, tzinfo=timezone.utc).timestamp()
        acts_manu_blocked = enforce_risk_caps_and_plan(
            equity=98_000.0, cash=78_000.0, positions={}, open_orders=[],
            markets=[m_manu], opportunities=[], crypto_snaps={},
            regime="DEPLOY", window_fills=200, state={}, now_ts=pre_match_ts,
            profile=PROFILE_ALPHA_QUANT_MM,
        )
        self.assertFalse(any(a.symbol == m_manu.no.symbol and a.kind == "BUY_LIMIT" for a in acts_manu_blocked))

        # 7. V10.22/V10.23：伊朗 1/2 停火严禁接飞刀 + Split 8 冲榜双轨（F 战时升级/BTC下破 vs I 辟谣修复）均正确发单且堡垒 J 严格隔离
        m_iran_j2 = make_market(
            "israel-x-iran-ceasefire-continues-through-january-2-2027",
            "Israel x Iran ceasefire continues through January 2, 2027?",
            0.38, 0.40, 0.60, 0.62, tick="0.01", vol_24h=2_100_000.0,
            yes_bids=((0.38, 6000.0), (0.37, 15000.0), (0.36, 6000.0)),
            end_iso="2027-01-03T04:59:00Z",
        )
        self.assertEqual(evaluate_opportunities([m_iran_j2], {}, post_j_ts, "DEPLOY", profile=PROFILE_ALPHA_CLEAN_FORTRESS), [])
        self.assertEqual(evaluate_opportunities([m_iran_j2], {}, post_j_ts, "DEPLOY", profile=PROFILE_ALPHA_STRIKER_CORRIDOR), [])

        split8_ts = datetime(2027, 1, 2, 13, 55, 0, tzinfo=timezone.utc).timestamp()
        m_khamenei = make_market(
            "iran-leadership-change-by-january-31-2027",
            "Iran leadership change by January 31, 2027?",
            0.668, 0.677, 0.323, 0.332, tick="0.001", vol_24h=2_850_000.0,
            yes_bids=((0.668, 12000.0), (0.660, 15000.0)),
            no_bids=((0.323, 12000.0), (0.315, 15000.0)),
            end_iso="2027-02-01T04:59:00Z",
        )
        m_regime_mar = make_market(
            "will-the-iranian-regime-fall-by-march-31-2027",
            "Will the Iranian regime fall by March 31, 2027?",
            0.057, 0.059, 0.941, 0.943, tick="0.001", vol_24h=815_000.0,
            yes_bids=((0.057, 120000.0), (0.055, 120000.0)),
            end_iso="2027-04-01T03:59:00Z",
        )
        m_btc46 = make_market(
            "will-bitcoin-dip-to-46k-december-28-january-3-2027",
            "Will Bitcoin dip to $46,000 December 28-January 3?",
            0.68, 0.69, 0.31, 0.32, tick="0.01", vol_24h=89_000.0,
            yes_bids=((0.68, 4500.0), (0.66, 4500.0)),
            no_bids=((0.31, 4500.0), (0.29, 4500.0)),
            end_iso="2027-01-04T05:00:00Z",
        )
        self.assertEqual(evaluate_opportunities([m_khamenei, m_regime_mar, m_btc46], {}, split8_ts, "DEPLOY", profile=PROFILE_ALPHA_CLEAN_FORTRESS), [])
        opps_f8 = evaluate_opportunities([m_khamenei, m_regime_mar, m_btc46], {}, split8_ts, "DEPLOY", profile=PROFILE_ALPHA_CLEAN_SPRINT)
        self.assertEqual({(o.slug, o.side) for o in opps_f8}, {
            ("iran-leadership-change-by-january-31-2027", "YES"),
            ("will-the-iranian-regime-fall-by-march-31-2027", "YES"),
            ("will-bitcoin-dip-to-46k-december-28-january-3-2027", "YES"),
        })
        opps_i8 = evaluate_opportunities([m_khamenei, m_regime_mar, m_btc46], {}, split8_ts, "DEPLOY", profile=PROFILE_ALPHA_STRIKER_CORRIDOR)
        self.assertEqual({(o.slug, o.side) for o in opps_i8}, {
            ("iran-leadership-change-by-january-31-2027", "NO"),
            ("will-bitcoin-dip-to-46k-december-28-january-3-2027", "NO"),
        })
        # V10.25 关键回归测试：上涨突破追价时严禁被 reprice_chase_bid 无限饿死，必须直接升级 upgrade_smart_cross 吃卖一防逆向选择
        st_v25 = {
            "first_quoted_at": {m_btc46.yes.symbol: split8_ts - 90.0},
            "last_reprice_at": {m_btc46.yes.symbol: split8_ts - 95.0},
        }
        acts_v25 = enforce_risk_caps_and_plan(
            equity=100_000.0,
            cash=95_000.0,
            positions={},
            open_orders=[{
                "id": "ord_chase_46k",
                "symbol": m_btc46.yes.symbol,
                "side": "buy",
                "qty": "4000",
                "filled_qty": "0",
                "limit_price": "0.65",
            }],
            markets=[m_btc46],
            opportunities=[o for o in opps_f8 if o.slug == "will-bitcoin-dip-to-46k-december-28-january-3-2027"],
            crypto_snaps={},
            regime="DEPLOY",
            window_fills=500,
            state=st_v25,
            now_ts=split8_ts,
            profile=PROFILE_ALPHA_CLEAN_SPRINT,
        )
        self.assertTrue(any(a.kind == "CANCEL" and a.reason == "upgrade_smart_cross" for a in acts_v25))
        self.assertTrue(any(a.kind == "BUY_LIMIT" and a.reason == "alpha_timeout_smart_cross" and a.limit_price == "0.69" for a in acts_v25))
        self.assertFalse(any(a.reason == "reprice_chase_bid" for a in acts_v25))

    def test_paginated_compliance_and_sandbox_entrypoint(self) -> None:
        """硬断言：全量分页标签无截断 + 卖单 0.01 步长向下取整 + main.py 双次输出字节级一致。"""
        orders = [{"id": f"o{i}", "client_order_id": f"mf1.deadbeef.{i}", "status": "filled"} for i in range(320)]
        self.assertEqual(check_paginated_compliance(orders, "deadbeef")["tagged_share"], 1.0)

        from bot.runner import compute_async_vol_cap_limits
        now_vcap = datetime(2026, 12, 31, 6, 0, 0, tzinfo=timezone.utc).timestamp()
        async_limits = compute_async_vol_cap_limits(
            [
                {"status": "rejected", "reason": "volume_cap", "symbol": "SYM_NO", "side": "buy", "qty": "23550.62", "updated_at": "2026-12-31T05:51:01Z"},
                {"status": "rejected", "reason": "volume_cap", "symbol": "SYM_OLD", "side": "buy", "qty": "1000", "updated_at": "2026-12-31T01:00:00Z"},
                {"status": "rejected", "reason": "no_quote", "symbol": "SYM_NQ", "side": "sell", "qty": "500", "updated_at": "2026-12-31T05:55:00Z"},
            ],
            now_vcap,
        )
        self.assertEqual(async_limits, {("SYM_NO", "buy"): 10597.77})

        # 验证 5 位小数卖单自动截断至 0.01 步长，杜绝 HTTP 422 拒绝
        # 同时验证 V10.17 欧式定点收盘价数字期权（含 "1 minute candle closing at 12:00 ... final Close"）绝不误判为已触及障碍(p=1.0)
        from bot.pricing import parse_crypto_contract, fair_side_prob_crypto
        spec_dig = parse_crypto_contract(
            "Will the price of Bitcoin be above $48,000 on January 1?",
            'This market will resolve to "Yes" if the Binance 1 minute candle for BTC/USDT closing at 12:00 in the ET timezone (noon) has a final "Close" price higher than $48,000.',
        )
        self.assertIsNotNone(spec_dig)
        assert spec_dig is not None
        self.assertEqual(spec_dig.payoff_type, "digital")
        p_dig = fair_side_prob_crypto(spec_dig, "YES", 49139.0, 1.0 / 365.0, 0.65, 0.65)
        self.assertLess(p_dig, 0.80)
        self.assertGreater(p_dig, 0.65)

        sent_payloads: list[dict] = []
        pc = PredictedClient(api_key="dummy")
        pc.post = lambda _p, payload: (sent_payloads.append(payload) or {"order": {"status": "accepted"}})  # type: ignore[method-assign]
        pc.place_prediction_order(
            client_order_id_fn=lambda: "mf1.deadbeef.1",
            symbol="US_STRIKE_ON_CUBA_BY_DECEMBER_31_NO.POLYMARKET",
            side="sell",
            order_type="limit",
            qty=8126.82313,
            equity=100_000.0,
            est_price=0.878,
            limit_price="0.878",
            exact_qty_text="8126.82313",
        )
        self.assertEqual(sent_payloads[0]["qty"], "8126.82")

        # 验证 SELL_MARKET 在线路边界自动转为可成交限价卖单（防 predicted.gg no_quote 异步拒单）
        mkt_sell_payloads: list[dict] = []
        pc_ms = PredictedClient(api_key="dummy")
        pc_ms.post = lambda _p, payload: (mkt_sell_payloads.append(payload) or {"order": {"status": "accepted"}})  # type: ignore[method-assign]
        pc_ms.place_prediction_order(
            client_order_id_fn=lambda: "mf1.deadbeef.9",
            symbol="WILL_BITCOIN_REACH_52PT5K_IN_DECEMBER_2026_YES.POLYMARKET",
            side="sell",
            order_type="market",
            qty=100.0,
            equity=100_000.0,
            est_price=0.50,
        )
        self.assertEqual(mkt_sell_payloads[0]["type"], "limit")
        self.assertEqual(mkt_sell_payloads[0]["limit_price"], "0.47")

        # 验证 volume_cap 无 max_qty 时自动折半重试，以及 max_qty=0 时回传明确 reject_reasons
        vcap_qtys: list[str] = []
        pc_v1 = PredictedClient(api_key="dummy")

        def _fake_post_halve(_p: str, payload: dict) -> dict:
            vcap_qtys.append(payload["qty"])
            if len(vcap_qtys) == 1:
                raise VenueOrderError(422, "order_rejected", "vol cap", {"reason": "volume_cap"})
            return {"order": {"status": "accepted", "qty": payload["qty"]}}

        pc_v1.post = _fake_post_halve  # type: ignore[method-assign]
        rej_v1: list[str] = []
        res_v1 = pc_v1.place_prediction_order(
            client_order_id_fn=lambda: "mf1.deadbeef.2",
            symbol="WILL_BITCOIN_REACH_52PT5K_IN_DECEMBER_2026_YES.POLYMARKET",
            side="buy",
            order_type="limit",
            qty=2000.0,
            equity=100_000.0,
            est_price=0.40,
            limit_price="0.4",
            reject_reasons=rej_v1,
        )
        self.assertIsNotNone(res_v1)
        self.assertEqual(vcap_qtys, ["2000.00", "1000.00"])
        self.assertEqual(rej_v1, [])

        pc_v2 = PredictedClient(api_key="dummy")

        def _fake_post_full(_p: str, _payload: dict) -> dict:
            raise VenueOrderError(422, "order_rejected", "vol cap full", {"reason": "volume_cap", "max_qty": "0"})

        pc_v2.post = _fake_post_full  # type: ignore[method-assign]
        rej_v2: list[str] = []
        res_v2 = pc_v2.place_prediction_order(
            client_order_id_fn=lambda: "mf1.deadbeef.3",
            symbol="WILL_BITCOIN_REACH_52PT5K_IN_DECEMBER_2026_YES.POLYMARKET",
            side="buy",
            order_type="limit",
            qty=2000.0,
            equity=100_000.0,
            est_price=0.40,
            limit_price="0.4",
            reject_reasons=rej_v2,
        )
        self.assertIsNone(res_v2)
        self.assertTrue(any("volume_cap_full" in r for r in rej_v2))

        repo_root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as d2:
            for out_dir in (d1, d2):
                env = os.environ.copy()
                env["MAKEFUN_BOT_DIR"] = str(repo_root)
                env["MAKEFUN_OUTPUT_DIR"] = out_dir
                r = subprocess.run(["python3", str(repo_root / "main.py")], env=env, capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual((Path(d1) / "PREDICTED.json").read_bytes(), (Path(d2) / "PREDICTED.json").read_bytes())


if __name__ == "__main__":
    unittest.main()
