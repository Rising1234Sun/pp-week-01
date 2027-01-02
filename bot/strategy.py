"""V3 核心策略引擎：双轨冲前三配置 + 加密障碍期权定量定价 + 零费被动做市吃点差 + 旧仓无损回收 + 榜单风控状态机。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import math
from typing import Any

from .api import BinaryMarket, CryptoVolSnapshot, Position, SideBook, max_safe_usd_for_vwap_slip
from .config import (
    ALPHA_CROSS_MAX_SPREAD,
    ALPHA_CROSS_MIN_NET_EDGE,
    ALPHA_CROSS_WAIT_SEC,
    ARB_MAX_COMBINED_COST,
    DAILY_DD_FREEZE_FRAC,
    DEFEND_DEPLOY_FRAC,
    EARLY_TAKE_PROFIT_BID,
    EARLY_TP_MIN_CAPTURE,
    FINAL_LOCK_SEC,
    LEGACY_BOND_PASSIVE_WAIT_SEC,
    LEGACY_CUBA_PASSIVE_WAIT_SEC,
    MAX_24H_SHOCK_ABS,
    MAX_ENTRY_SPREAD,
    MAX_OPEN_ORDERS,
    MAX_SINGLE_ORDER_FRAC,
    MIN_24H_VOLUME_USD,
    MIN_ANN_YIELD_CARRY,
    MIN_FILLS_TARGET,
    MIN_NET_EDGE_PASSIVE,
    MIN_ORDER_NOTIONAL_USD,
    MIN_ORDER_QTY,
    MM_ADVERSE_BREAKEVEN_FRAC,
    MM_STOP_LOSS_DROP_FRAC,
    MM_WHITELIST,
    PROFILE_ALPHA_NO_CUBA,
    REPRICE_COOLDOWN_SEC,
    STOP_LOSS_CONFIRM_TICKS,
    STOP_LOSS_DROP_FRAC,
    StrategyProfile,
    TOXIC_SLUGS,
    ULTRA_SAFE_CROSS_PRICE,
    ULTRA_SAFE_WAIT_SEC,
    UTC_SPLIT_GUARD_MIN,
    WAVE2_START_TS,
    WINDOW_END,
    classify_theme,
)
from .pricing import (
    fair_side_prob_crypto,
    fair_yes_prob_crypto,
    fair_yes_prob_ornn_monthly_avg,
    fractional_kelly_binary,
    parse_crypto_contract,
    parse_ornn_avg_contract,
    passive_buy_price,
    passive_sell_price,
    quantize_price,
    taker_fee_per_share,
    taker_fee_rate_of_notional,
)


@dataclass
class Opportunity:
    slug: str
    question: str
    theme: str
    side: str               # "YES" | "NO"
    symbol: str
    price_increment: str
    best_bid: float
    best_ask: float
    passive_price: float
    fair_prob: float
    edge: float
    ann_yield: float
    days_left: float
    target_frac: float
    priority: int
    risk_tier: str          # "arb" | "quant_crypto" | "alpha" | "bond" | "wave2"
    source: str


@dataclass
class PlannedAction:
    kind: str               # "BUY_LIMIT" | "BUY_MARKET" | "SELL_LIMIT" | "SELL_MARKET" | "CANCEL"
    symbol: str
    reason: str
    qty: float = 0.0
    limit_price: str | None = None
    est_price: float = 0.5
    order_id: str | None = None
    exact_qty_text: str | None = None
    theme: str = ""
    slug: str = ""


def determine_regime(
    now_ts: float,
    equity: float,
    day_open_equity: float,
    lb_summary: dict[str, Any],
    dd_freeze_frac: float = DAILY_DD_FREEZE_FRAC,
) -> str:
    """榜单真值与 UTC 切段感知状态机：FINAL_LOCK / DEFEND_LEAD / DD_FREEZE / DEPLOY。"""
    window_end_ts = WINDOW_END.timestamp()
    sec_left = window_end_ts - now_ts
    if sec_left <= FINAL_LOCK_SEC:
        return "FINAL_LOCK"

    day_ret = (equity - day_open_equity) / day_open_equity if day_open_equity > 0 else 0.0
    if day_ret <= dd_freeze_frac:
        return "DD_FREEZE"

    # UTC 00:00 切段防回撤守卫：当日大赚 >= +2% 时，切段前 15 分钟暂缓新开中风险仓
    now_dt = datetime.fromtimestamp(now_ts, tz=timezone.utc)
    if day_ret >= 0.020 and now_dt.hour == 23 and now_dt.minute >= (60 - UTC_SPLIT_GUARD_MIN):
        return "DD_FREEZE"

    own_rank = lb_summary.get("own_rank")
    own_mppm = lb_summary.get("own_mppm") or 0.0
    p2_mppm = (lb_summary.get("p2") or {}).get("mppm") or 0.0
    top_profit = float(lb_summary.get("live_top_max_profit") or 0.0)
    own_profit = equity - 100_000.0
    # 若杠杆/凸性轨道一击大胜（盈利 >= +$35,000）直接切入防守态锁住盈利，杜绝盈利回吐
    if own_profit >= 35_000.0:
        return "DEFEND_LEAD"
    # 严防滞后 dev 榜误锁：必须官方排名 #1 且实时净利领先第二名/榜首 >= 15% 且盈利 > $10,000 才切入防守锁盈
    if own_rank == 1 and own_mppm > max(4.0, p2_mppm * 1.15) and own_profit > max(10_000.0, top_profit * 1.10):
        return "DEFEND_LEAD"
    if sec_left <= 12 * 3600 and own_profit > 12_000.0 and own_rank is not None and own_rank <= 2:
        return "DEFEND_LEAD"
    return "DEPLOY"


def detect_dual_leg_arbs(markets: list[BinaryMarket], now_ts: float) -> list[tuple[BinaryMarket, float, float]]:
    """策略 C1：扫描同事件 YES+NO 含吃单费后的无风险双买套利（ask_Y + ask_N + fees < 0.992）。"""
    window_end_ts = WINDOW_END.timestamp()
    found: list[tuple[BinaryMarket, float, float]] = []
    for m in markets:
        if m.slug in TOXIC_SLUGS:
            continue
        if m.end_ts <= 0 or m.end_ts > window_end_ts:
            continue
        ya, na = m.yes.best_ask, m.no.best_ask
        if ya is None or na is None:
            continue
        total_cost = ya + na + taker_fee_per_share(ya) + taker_fee_per_share(na)
        if total_cost < ARB_MAX_COMBINED_COST and min(m.yes.ask_size, m.no.ask_size) >= MIN_ORDER_QTY:
            found.append((m, total_cost, 1.0 - total_cost))
    found.sort(key=lambda x: -x[2])
    return found


def evaluate_opportunities(
    markets: list[BinaryMarket],
    crypto_snaps: dict[str, CryptoVolSnapshot],
    now_ts: float,
    regime: str,
    profile: StrategyProfile = PROFILE_ALPHA_NO_CUBA,
    ornn_histories: dict[str, list[tuple[str, float]]] | None = None,
) -> list[Opportunity]:
    """融合策略 A1(加密障碍期权) + 策略 A2(Ornn 官方算力指数实时闭式定价) + 策略 B(轨道主线 + Wave-2)。"""
    if profile.start_after_ts > 0.0 and now_ts < profile.start_after_ts:
        return []
    window_end_ts = WINDOW_END.timestamp()
    opps: list[Opportunity] = []
    ornn_map = ornn_histories or {}

    for m in markets:
        if m.slug in TOXIC_SLUGS:
            continue
        is_explicit_post_win = (
            profile.allow_post_window_catalysts
            and m.slug in profile.anchors
            and m.end_ts <= window_end_ts + 95.0 * 86400.0
        )
        if m.end_ts <= now_ts + 1800.0 or (m.end_ts > window_end_ts and not is_explicit_post_win):
            continue
        if m.volume_24h < MIN_24H_VOLUME_USD:
            continue

        theme = classify_theme(m.slug, m.question, m.event_slug)
        if theme in profile.excluded_themes:
            continue

        days_left = max(0.25, (m.end_ts - now_ts) / 86400.0)
        t_years = days_left / 365.0

        # 0-pre. 显式非对称正 EV 凸性/催化锚点（优先于通用加密/Ornn 拦截与 24h 异动熔断）
        explicit_anchor = profile.anchors.get(m.slug)
        if explicit_anchor is not None and explicit_anchor.risk_tier in ("convex", "catalyst"):
            if regime == "DEPLOY":
                sb = m.yes if explicit_anchor.side == "YES" else m.no
                opp = _build_opp_from_side(
                    m=m,
                    theme=theme,
                    side=explicit_anchor.side,
                    sb=sb,
                    fair_prob=explicit_anchor.fair_prob,
                    days_left=days_left,
                    base_cap=min(explicit_anchor.target_frac, profile.max_single_event_frac),
                    max_event_cap=profile.max_single_event_frac,
                    priority=explicit_anchor.priority,
                    risk_tier=explicit_anchor.risk_tier,
                    source=f"{profile.name}_{explicit_anchor.risk_tier}",
                    min_edge=0.008,
                    min_ann_yield=0.50 if explicit_anchor.risk_tier == "catalyst" else 1.00,
                    max_spread=profile.max_entry_spread,
                )
                if opp is not None:
                    opps.append(opp)
            continue

        # 0. 策略 A2：Ornn 官方 GPU 月均租金指数实时闭式定量定价（客观预言机直通，不受主观事件 24h 振幅拦截）
        ospec = parse_ornn_avg_contract(m.question)
        if ospec is not None and ospec.gpu in ornn_map:
            ym_prefix = f"{ospec.year:04d}-{ospec.month:02d}-"
            month_vals = [v for d, v in ornn_map[ospec.gpu] if d.startswith(ym_prefix)]
            p_yes_ornn = fair_yes_prob_ornn_monthly_avg(ospec, month_vals)
            if p_yes_ornn is not None:
                for side, sb, fair_p in (("YES", m.yes, p_yes_ornn), ("NO", m.no, 1.0 - p_yes_ornn)):
                    opp = _build_opp_from_side(
                        m=m,
                        theme=theme,
                        side=side,
                        sb=sb,
                        fair_prob=fair_p,
                        days_left=days_left,
                        base_cap=min(0.24, profile.max_single_event_frac),
                        max_event_cap=profile.max_single_event_frac,
                        priority=1,
                        risk_tier="quant_oracle",
                        source=f"ornn_{ospec.gpu}_n{len(month_vals)}_last{month_vals[-1]:.2f}",
                        min_edge=0.025,
                        min_ann_yield=1.50,
                    )
                    if opp is not None:
                        opps.append(opp)
                continue

        # 1. 策略 A1：加密货币价格门槛合约实时 Black-Scholes / 障碍期权定量定价（双边保守波动率下界，杜绝高 RV 虚增 YES 伪优势）
        # 硬隔离近障碍高 Gamma 噪声（距障碍 <4.5% 且 fair<0.96 严禁入场，杜绝 $170 波动洗盘）；若已在 profile.anchors 显式配置则交由第 2 节处理
        cspec = parse_crypto_contract(m.question, m.description)
        if cspec is not None and m.slug not in profile.anchors and cspec.asset in crypto_snaps:
            snap = crypto_snaps[cspec.asset]
            barrier_dist = abs(math.log(cspec.strike / max(snap.spot, 1e-9))) if cspec.payoff_type == "barrier" else 1.0
            for side, sb in (("YES", m.yes), ("NO", m.no)):
                fair_p = fair_side_prob_crypto(cspec, side, snap.spot, t_years, snap.realized_vol_30d, snap.implied_vol_atm)
                if cspec.payoff_type == "barrier" and fair_p < 0.96 and barrier_dist < 0.045:
                    continue
                is_ultra_safe = fair_p >= 0.995 and profile.allow_crypto_bond_filler
                is_deep_otm_carry = (not is_ultra_safe) and fair_p >= 0.985 and barrier_dist >= 0.07
                if is_ultra_safe:
                    c_cap, c_prio, c_tier, c_edge, c_ann = 0.18, 9, "bond", 0.003, 0.35
                elif is_deep_otm_carry:
                    c_cap, c_prio, c_tier, c_edge, c_ann = 0.14, 3, "alpha", 0.006, 0.80
                else:
                    c_cap, c_prio, c_tier, c_edge, c_ann = 0.20, (2 if fair_p >= 0.94 else 6), "quant_crypto", 0.015, 1.20
                opp = _build_opp_from_side(
                    m=m,
                    theme=theme,
                    side=side,
                    sb=sb,
                    fair_prob=fair_p,
                    days_left=days_left,
                    base_cap=min(c_cap, profile.max_single_event_frac),
                    max_event_cap=profile.max_single_event_frac,
                    priority=c_prio,
                    risk_tier=c_tier,
                    source=f"bs_{cspec.payoff_type}_{cspec.asset}_S{snap.spot:.0f}_K{cspec.strike:.0f}",
                    min_edge=c_edge,
                    min_ann_yield=c_ann,
                )
                if opp is not None:
                    opps.append(opp)
            continue

        # 非客观预言机的主观/地缘合约仍严格执行 24h 异动熔断（防突发争议与情绪踩踏）
        if m.one_day_change is not None and abs(m.one_day_change) > MAX_24H_SHOCK_ABS:
            continue

        # 2. 策略 B1：当前轨道（A 零古巴 / B 三核重仓）核定高 EV 核心锚点
        anchor = profile.anchors.get(m.slug)
        if anchor is not None:
            if regime in ("DEFEND_LEAD", "DD_FREEZE") and anchor.risk_tier != "bond":
                continue
            sb = m.yes if anchor.side == "YES" else m.no
            opp = _build_opp_from_side(
                m=m,
                theme=theme,
                side=anchor.side,
                sb=sb,
                fair_prob=anchor.fair_prob,
                days_left=days_left,
                base_cap=min(anchor.target_frac, profile.max_single_event_frac),
                max_event_cap=profile.max_single_event_frac,
                priority=anchor.priority,
                risk_tier=anchor.risk_tier,
                source=f"{profile.name}_anchor",
                min_edge=MIN_NET_EDGE_PASSIVE,
                min_ann_yield=MIN_ANN_YIELD_CARRY,
                max_spread=profile.max_entry_spread,
            )
            if opp is not None:
                opps.append(opp)
            continue

        # 3. 策略 B2（Wave-2 自动接力）：仅针对 12/31 之后到期（1/1–1/2 窗口内）的高流动合约接力复利
        # 严格限定 m.end_ts > WAVE2_START_TS，绝不抢占 12/31 核心锚点的主题预算
        if m.volume_24h >= 25_000.0 and m.end_ts > WAVE2_START_TS and days_left <= 3.2:
            for side, sb in (("YES", m.yes), ("NO", m.no)):
                if sb.best_bid is None or sb.best_ask is None:
                    continue
                mid = 0.5 * (sb.best_bid + sb.best_ask)
                spread = sb.best_ask - sb.best_bid
                if max(0.86, profile.wave2_min_mid) <= mid <= 0.992 and spread <= 0.025:
                    if regime in ("DEFEND_LEAD", "DD_FREEZE") and mid < 0.985:
                        continue
                    fair_p = 1.0 - (1.0 - mid) * 0.65
                    opp = _build_opp_from_side(
                        m=m,
                        theme=theme,
                        side=side,
                        sb=sb,
                        fair_prob=fair_p,
                        days_left=days_left,
                        base_cap=min(0.18, profile.max_single_event_frac),
                        max_event_cap=profile.max_single_event_frac,
                        priority=15,
                        risk_tier="wave2",
                        source="wave2_auto_carry",
                        min_edge=0.004,
                        min_ann_yield=0.80,
                    )
                    if opp is not None:
                        opps.append(opp)

    opps.sort(key=lambda o: (o.priority, -o.ann_yield))
    return opps


def _build_opp_from_side(
    *,
    m: BinaryMarket,
    theme: str,
    side: str,
    sb: SideBook,
    fair_prob: float,
    days_left: float,
    base_cap: float,
    max_event_cap: float,
    priority: int,
    risk_tier: str,
    source: str,
    min_edge: float,
    min_ann_yield: float,
    max_spread: float = MAX_ENTRY_SPREAD,
) -> Opportunity | None:
    if sb.best_bid is None or sb.best_ask is None:
        return None
    spread = sb.best_ask - sb.best_bid
    if spread > max_spread or spread < 0.0:
        return None
    if risk_tier == "convex":
        if fair_prob < 0.05 or sb.best_ask > 0.35 or sb.best_bid < 0.015 or sb.best_ask < 0.018:
            return None
        max_entry = min(0.35, fair_prob * 0.80)
        px_str = passive_buy_price(sb.best_bid, sb.best_ask, sb.price_increment, max_price=max_entry)
        if px_str is None:
            return None
        p_entry = float(px_str)
        edge = fair_prob - p_entry
        if edge < min_edge or fair_prob < p_entry * 1.25:
            return None
        yld = (1.0 - p_entry) / max(1e-6, p_entry)
        ann_yld = yld * (365.0 / days_left)
        target_frac = min(base_cap, max_event_cap)
        return Opportunity(
            slug=m.slug,
            question=m.question,
            theme=theme,
            side=side,
            symbol=sb.symbol,
            price_increment=sb.price_increment,
            best_bid=sb.best_bid,
            best_ask=sb.best_ask,
            passive_price=p_entry,
            fair_prob=fair_prob,
            edge=edge,
            ann_yield=ann_yld,
            days_left=days_left,
            target_frac=target_frac,
            priority=priority,
            risk_tier=risk_tier,
            source=source,
        )

    if risk_tier == "catalyst":
        if fair_prob < 0.30 or sb.best_ask > 0.970:
            return None
        max_entry = fair_prob - min_edge
        px_str = passive_buy_price(sb.best_bid, sb.best_ask, sb.price_increment, max_price=max_entry)
        if px_str is None:
            return None
        p_entry = float(px_str)
        edge = fair_prob - p_entry
        if edge < min_edge:
            return None
        yld = (1.0 - p_entry) / max(1e-6, p_entry)
        ann_yld = yld * (365.0 / days_left)
        if ann_yld < min_ann_yield:
            return None
        target_frac = min(base_cap, max_event_cap)
        return Opportunity(
            slug=m.slug,
            question=m.question,
            theme=theme,
            side=side,
            symbol=sb.symbol,
            price_increment=sb.price_increment,
            best_bid=sb.best_bid,
            best_ask=sb.best_ask,
            passive_price=p_entry,
            fair_prob=fair_prob,
            edge=edge,
            ann_yield=ann_yld,
            days_left=days_left,
            target_frac=target_frac,
            priority=priority,
            risk_tier=risk_tier,
            source=source,
        )

    if fair_prob < 0.86:
        return None

    max_entry = fair_prob - min_edge
    px_str = passive_buy_price(sb.best_bid, sb.best_ask, sb.price_increment, max_price=max_entry)
    if px_str is None:
        return None
    p_entry = float(px_str)
    edge = fair_prob - p_entry
    if edge < min_edge:
        return None

    yld = (1.0 - p_entry) / p_entry
    ann_yld = yld * (365.0 / days_left)
    if ann_yld < min_ann_yield:
        return None

    # 1/2 凯利（进攻冲前三）并严格封顶在轨道配置的 base_cap 与 max_event_cap 内
    kelly_frac = fractional_kelly_binary(fair_prob, p_entry, fraction=0.50)
    target_frac = min(base_cap, max_event_cap, max(kelly_frac, base_cap if edge >= 0.025 else kelly_frac))
    if target_frac <= 0.005:
        return None

    return Opportunity(
        slug=m.slug,
        question=m.question,
        theme=theme,
        side=side,
        symbol=sb.symbol,
        price_increment=sb.price_increment,
        best_bid=sb.best_bid,
        best_ask=sb.best_ask,
        passive_price=p_entry,
        fair_prob=fair_prob,
        edge=edge,
        ann_yield=ann_yld,
        days_left=days_left,
        target_frac=target_frac,
        priority=priority,
        risk_tier=risk_tier,
        source=source,
    )


def _mm_target_bid_price(sb: SideBook) -> str | None:
    """计算零费做市买单价：>=3 tick 盘口挂买一+1 tick 抢占队首并留足 >=2 tick 利润空间；1-2 tick 挂买一保完整点差，严格 < best_ask。"""
    if sb.best_bid is None or sb.best_ask is None:
        return None
    tick_f = float(sb.price_increment)
    spread = sb.best_ask - sb.best_bid
    if spread >= (3.0 * tick_f - 1e-9):
        cap = round(sb.best_bid + tick_f, 6)
    else:
        cap = sb.best_bid
    return passive_buy_price(sb.best_bid, sb.best_ask, sb.price_increment, max_price=cap)


def _anchor_passive_buy_price(opp: Opportunity, passive_only: bool) -> str | None:
    """计算核心锚点零费买单价：严格 < best_ask（0% Maker 手续费），紧贴盘口上方抢占首笔回踩成交。"""
    cap = min(0.35, opp.fair_prob * 0.80) if opp.risk_tier == "convex" else (opp.fair_prob - MIN_NET_EDGE_PASSIVE)
    return passive_buy_price(opp.best_bid, opp.best_ask, opp.price_increment, max_price=cap)


def _vwap_depth_cap_usd(sb: SideBook | None, max_slip_frac: float, safety_factor: float = 0.85) -> float | None:
    """若已获取实时 CLOB 买盘深度，返回维持清算 VWAP 滑点 <= max_slip_frac 的最大安全仓位(USD)。"""
    if sb is None or not sb.bids:
        return None
    return max_safe_usd_for_vwap_slip(sb.bids, max_slip_frac, safety_factor=safety_factor)


def _eval_smart_cross(
    *,
    opp: Opportunity,
    opp_sb: SideBook | None,
    profile: StrategyProfile,
    equity: float,
    waited: float,
    cur_max_lp: float,
    need_fast_compliance_fills: bool,
    last_cross_ts: float,
    now_ts: float,
    chasing_up: bool = False,
) -> tuple[bool, bool, bool, str, float]:
    """评估在途买单是否符合智能轻跨条件（含突破追价直跨，杜绝上涨行情无限被动追价错失主升浪）。"""
    q_ask = quantize_price(opp.best_ask, opp.price_increment, round_up=True)
    q_ask_f = float(q_ask)
    if profile.passive_only or q_ask_f <= cur_max_lp + 1e-9:
        return False, False, False, q_ask, q_ask_f

    taker_f = taker_fee_per_share(q_ask_f)
    net_cross_edge = opp.fair_prob - q_ask_f - taker_f
    spread = opp.best_ask - opp.best_bid
    cross_ready = (now_ts - last_cross_ts) >= REPRICE_COOLDOWN_SEC

    allow_bond_cross = (
        opp.best_ask >= ULTRA_SAFE_CROSS_PRICE
        and net_cross_edge >= 0.0008
        and (waited >= ULTRA_SAFE_WAIT_SEC or need_fast_compliance_fills)
    )

    vcap_cross = None if opp.risk_tier == "convex" else _vwap_depth_cap_usd(opp_sb, 0.035)
    min_cross_depth = min(equity * 0.05, max(MIN_ORDER_NOTIONAL_USD * 4.0, equity * opp.target_frac * 0.45))
    min_wait_cat = 60.0 if chasing_up else float(ALPHA_CROSS_WAIT_SEC)

    allow_alpha_cross = (
        cross_ready
        and opp.risk_tier in ("alpha", "catalyst", "convex", "quant_crypto", "wave2")
        and waited >= (min_wait_cat if opp.risk_tier in ("catalyst", "convex") else float(ALPHA_CROSS_WAIT_SEC))
        and spread <= ((0.020 if opp.risk_tier == "catalyst" else (0.015 if opp.risk_tier == "convex" else ALPHA_CROSS_MAX_SPREAD)) + 1e-9)
        and net_cross_edge >= (0.025 if opp.risk_tier in ("catalyst", "convex") else ALPHA_CROSS_MIN_NET_EDGE)
        and net_cross_edge >= (2.0 if opp.risk_tier in ("catalyst", "convex") else 2.5) * taker_f
        and (vcap_cross is None or vcap_cross >= min_cross_depth)
    )
    allow_convex_cross = (
        cross_ready
        and opp.risk_tier == "convex"
        and waited >= min_wait_cat
        and spread <= 0.025 + 1e-9
        and q_ask_f <= min(0.35, opp.fair_prob * 0.85) + 1e-9
        and net_cross_edge >= max(0.045, 2.0 * taker_f)
    )
    return allow_bond_cross, allow_alpha_cross, allow_convex_cross, q_ask, q_ask_f


def enforce_risk_caps_and_plan(
    *,
    equity: float,
    cash: float,
    positions: dict[str, Position],
    open_orders: list[dict[str, Any]],
    markets: list[BinaryMarket],
    opportunities: list[Opportunity],
    crypto_snaps: dict[str, CryptoVolSnapshot],
    regime: str,
    window_fills: int,
    state: dict[str, Any],
    now_ts: float,
    profile: StrategyProfile = PROFILE_ALPHA_NO_CUBA,
    ornn_histories: dict[str, list[tuple[str, float]]] | None = None,
) -> list[PlannedAction]:
    """综合风险核算、旧仓零费回收、双确认止损、提前止盈、双边套利、核心部署与零费做市吃点差。"""
    actions: list[PlannedAction] = []
    market_by_sym: dict[str, tuple[BinaryMarket, SideBook, str]] = {}
    market_by_slug: dict[str, BinaryMarket] = {}
    for m in markets:
        market_by_slug[m.slug] = m
        market_by_sym[m.yes.symbol] = (m, m.yes, "YES")
        market_by_sym[m.no.symbol] = (m, m.no, "NO")

    # 1. FINAL_LOCK：截稿前 10 分钟撤销全部未成交挂单，锁定合规
    if regime == "FINAL_LOCK":
        for o in open_orders:
            oid = str(o.get("id") or "")
            if oid:
                actions.append(PlannedAction(kind="CANCEL", symbol=str(o.get("symbol") or ""), reason="final_lock_cancel", order_id=oid))
        return actions

    # 1b. 午夜切段门禁：未到配置开仓时刻前严禁产生任何委托，锁死前序切段 0% 回撤
    if profile.start_after_ts > 0.0 and now_ts < profile.start_after_ts:
        return []

    opp_by_sym = {o.symbol: o for o in opportunities}
    mm_symbols: dict[str, tuple[BinaryMarket, SideBook]] = {}
    for slug, mm_side in MM_WHITELIST.items():
        if slug in profile.anchors:
            continue
        m_obj = market_by_slug.get(slug)
        if not m_obj:
            continue
        th = classify_theme(m_obj.slug, m_obj.question, m_obj.event_slug)
        if th in profile.excluded_themes:
            continue
        sb_obj = m_obj.yes if mm_side == "YES" else m_obj.no
        if sb_obj.symbol not in opp_by_sym:
            mm_symbols[sb_obj.symbol] = (m_obj, sb_obj)

    open_sell_orders_by_sym: dict[str, list[dict[str, Any]]] = {}
    for o in open_orders:
        if o.get("side") == "sell":
            sym_s = str(o.get("symbol") or "")
            pos_s = positions.get(sym_s)
            if pos_s is None or pos_s.qty <= 0.0:
                oid_s = str(o.get("id") or "")
                if oid_s:
                    actions.append(PlannedAction(kind="CANCEL", symbol=sym_s, reason="orphan_sell_no_position", order_id=oid_s))
                continue
            open_sell_orders_by_sym.setdefault(sym_s, []).append(o)

    stop_strikes: dict[str, int] = state.setdefault("stop_strikes", {})
    stopped_until: dict[str, float] = state.setdefault("stopped_until", {})
    legacy_exit_started: dict[str, float] = state.setdefault("legacy_exit_started", {})
    reprice_ts_map: dict[str, float] = state.setdefault("last_reprice_at", {})
    first_quoted_map: dict[str, float] = state.setdefault("first_quoted_at", {})

    # 2. 持仓巡检：close_only 紧急止损兜底 / 遗留旧仓回收 / 做市库存止盈卖单 / 双确认止损 / 提前收敛止盈
    for sym, pos in positions.items():
        if pos.qty <= 0.0:
            continue
        info = market_by_sym.get(sym)
        if not info:
            # 平台切为 close_only 或外盘暂缺时，pos.mark_price 含大仓位薄盘口清算 VWAP 虚跌（如真实价 0.87 虚标 0.59）
            # 仅当真实崩盘归零前兆（mark <= min(0.22, avg_cost * 0.25)）且连续 3 周期确认时才市价止损，严防薄盘口误斩赢家
            if pos.avg_cost >= 0.45 and pos.mark_price is not None and pos.mark_price <= min(0.22, pos.avg_cost * 0.25):
                stop_strikes[sym] = int(stop_strikes.get(sym, 0)) + 1
                if stop_strikes[sym] >= (STOP_LOSS_CONFIRM_TICKS + 1):
                    stop_strikes[sym] = 0
                    stopped_until[sym] = now_ts + 6 * 3600.0
                    for so in open_sell_orders_by_sym.get(sym, []):
                        if so.get("id"):
                            actions.append(PlannedAction(kind="CANCEL", symbol=sym, reason="close_only_stop_cancel", order_id=str(so["id"])))
                    actions.append(
                        PlannedAction(
                            kind="SELL_MARKET",
                            symbol=sym,
                            reason=f"close_only_emergency_stop_avg_{pos.avg_cost:.3f}_mk_{pos.mark_price:.3f}",
                            qty=pos.qty,
                            est_price=pos.mark_price,
                            exact_qty_text=pos.qty_text,
                        )
                    )
            else:
                stop_strikes[sym] = 0
            continue
        m, sb, side_name = info
        if sb.best_bid is None or sb.best_ask is None:
            continue
        theme = classify_theme(m.slug, m.question, m.event_slug)
        has_open_sell = bool(open_sell_orders_by_sym.get(sym))
        mid_px = 0.5 * (sb.best_bid + sb.best_ask)

        # 2a. 做市白名单库存管理：支持增量补挂、1-tick 紧跟动态改价、逆向保本退出与 5% 双确认硬止损
        if sym in mm_symbols:
            min_sell_q = max(MIN_ORDER_QTY, sb.min_qty)
            if pos.qty < min_sell_q:
                continue
            if pos.avg_cost > 0.0 and mid_px <= pos.avg_cost * (1.0 - MM_STOP_LOSS_DROP_FRAC):
                stop_strikes[sym] = int(stop_strikes.get(sym, 0)) + 1
                if stop_strikes[sym] >= STOP_LOSS_CONFIRM_TICKS:
                    stop_strikes[sym] = 0
                    for so in open_sell_orders_by_sym.get(sym, []):
                        if so.get("id"):
                            actions.append(PlannedAction(kind="CANCEL", symbol=sym, reason="mm_stop_cancel_sell", order_id=str(so["id"])))
                    actions.append(
                        PlannedAction(
                            kind="SELL_MARKET",
                            symbol=sym,
                            reason=f"mm_stop_loss_avg_{pos.avg_cost:.3f}_mid_{mid_px:.3f}",
                            qty=pos.qty,
                            est_price=sb.best_bid,
                            exact_qty_text=pos.qty_text,
                        )
                    )
                    continue
            else:
                stop_strikes[sym] = 0

            tick_f = float(sb.price_increment)
            # 逆向选择保护：若买盘中价跌破均价 3%，将止盈目标降至保本附近优先回收现金（扣除浮点微误差防 0.900001 向上进位至 0.91）
            if pos.avg_cost > 0.0 and mid_px <= pos.avg_cost * (1.0 - MM_ADVERSE_BREAKEVEN_FRAC):
                min_tp = max(pos.avg_cost - 1e-4, sb.best_bid + tick_f)
            else:
                min_spread_step = 0.002 if tick_f <= 0.001 else 0.004
                min_tp = max(pos.avg_cost + max(tick_f, min_spread_step) - 1e-4, sb.best_bid + tick_f)
            sell_px = passive_sell_price(sb.best_bid, sb.best_ask, sb.price_increment, min_price=min_tp)
            if not sell_px:
                continue
            sell_px_f = float(sell_px)
            open_sells = open_sell_orders_by_sym.get(sym, [])
            open_sell_qty = sum(max(0.0, float(so.get("qty") or 0.0) - float(so.get("filled_qty") or 0.0)) for so in open_sells)

            need_replace_sell = False
            for so in open_sells:
                so_lp = float(so.get("limit_price") or 0.0)
                # 仅在目标止盈价下移（如逆向降价离场）时改低卖单；买一上涨触及我方在途卖单时绝不撤单，让其 0 费成交落袋！
                if (so_lp - sell_px_f) >= (tick_f - 1e-9) and (now_ts - reprice_ts_map.get(f"{sym}:sell", 0.0)) >= REPRICE_COOLDOWN_SEC:
                    need_replace_sell = True

            if need_replace_sell or (len(open_sells) >= 4 and (pos.qty - open_sell_qty) >= min_sell_q):
                for so in open_sells:
                    if so.get("id"):
                        actions.append(PlannedAction(kind="CANCEL", symbol=sym, reason="mm_reprice_or_consolidate_sell", order_id=str(so["id"])))
                actions.append(
                    PlannedAction(
                        kind="SELL_LIMIT",
                        symbol=sym,
                        reason=f"mm_zero_fee_take_spread_avg_{pos.avg_cost:.3f}",
                        qty=pos.qty,
                        limit_price=sell_px,
                        est_price=sell_px_f,
                        exact_qty_text=pos.qty_text,
                    )
                )
                reprice_ts_map[f"{sym}:sell"] = now_ts
            elif (pos.qty - open_sell_qty) >= min_sell_q:
                delta_qty = pos.qty - open_sell_qty
                actions.append(
                    PlannedAction(
                        kind="SELL_LIMIT",
                        symbol=sym,
                        reason=f"mm_zero_fee_take_spread_avg_{pos.avg_cost:.3f}",
                        qty=delta_qty,
                        limit_price=sell_px,
                        est_price=sell_px_f,
                    )
                )
                reprice_ts_map[f"{sym}:sell"] = now_ts
            continue

        # 2b. 轨道 A 遗留非目标旧仓回收（古巴隔离清零 + 0.990+ 死债零费换现，15分钟未成自动解锁）
        is_excluded = theme in profile.excluded_themes
        is_non_target_legacy = profile.recycle_legacy and (sym not in opp_by_sym) and (m.slug not in profile.anchors)
        if is_excluded or is_non_target_legacy:
            # 跳过低于平台最小下单份数的极微碎股（如 1.1 股），避免反复触发 min_qty 拒绝
            if pos.qty < max(MIN_ORDER_QTY, sb.min_qty):
                continue
            start_ts = legacy_exit_started.setdefault(sym, now_ts)
            # 若属于硬隔离主题（如 A 号的古巴旧仓）等待超过 15 分钟仍未被动成交，果断市价清空实现真正 0% 敞口
            if is_excluded and (now_ts - start_ts) >= LEGACY_CUBA_PASSIVE_WAIT_SEC:
                for so in open_sell_orders_by_sym.get(sym, []):
                    if so.get("id"):
                        actions.append(PlannedAction(kind="CANCEL", symbol=sym, reason="excluded_force_exit_cancel", order_id=str(so["id"])))
                actions.append(
                    PlannedAction(
                        kind="SELL_MARKET",
                        symbol=sym,
                        reason=f"excluded_theme_{theme}_clean_exit",
                        qty=pos.qty,
                        est_price=sb.best_bid,
                        exact_qty_text=pos.qty_text,
                    )
                )
                continue

            # 若属于低效死债（avg>=0.990）被动挂卖 15 分钟仍排队未成，且买一距均价 <= 2 ticks（损 <0.25% 换 +10% 主线），直接买一解锁现金
            if (
                not is_excluded
                and pos.avg_cost >= 0.990
                and (now_ts - start_ts) >= LEGACY_BOND_PASSIVE_WAIT_SEC
                and sb.best_bid >= pos.avg_cost - 0.002
            ):
                already_at_bid = any(float(so.get("limit_price") or 1.0) <= sb.best_bid + 1e-9 for so in open_sell_orders_by_sym.get(sym, []))
                if not already_at_bid:
                    for so in open_sell_orders_by_sym.get(sym, []):
                        if so.get("id"):
                            actions.append(PlannedAction(kind="CANCEL", symbol=sym, reason="legacy_bond_timeout_cancel", order_id=str(so["id"])))
                    actions.append(
                        PlannedAction(
                            kind="SELL_LIMIT",
                            symbol=sym,
                            reason="legacy_bond_timeout_fast_unlock",
                            qty=pos.qty,
                            limit_price=quantize_price(sb.best_bid, sb.price_increment, round_up=False),
                            est_price=sb.best_bid,
                            exact_qty_text=pos.qty_text,
                        )
                    )
                continue

            # 跨窗/薄盘遗留仓若遭遇严重清算 VWAP 虚跌（如 real bid=0.72 但 mark=0.228），先在卖一前 1 跳零费抢跑出货；
            # 若 6 分钟未出清且买一 >= 成本 85%，按前 4 档买盘深度分批吃单并立即为剩余全量补挂卖一前 1 跳零费出清
            tick_l = float(sb.price_increment)
            open_sells_l = open_sell_orders_by_sym.get(sym, [])
            open_sell_qty_l = sum(max(0.0, float(so.get("qty") or 0.0) - float(so.get("filled_qty") or 0.0)) for so in open_sells_l)
            has_vwap_cliff = pos.mark_price is not None and pos.mark_price < sb.best_bid * 0.85
            floor_px_l = max(pos.avg_cost * (0.85 if has_vwap_cliff else 1.0), sb.best_bid + tick_l)
            target_passive_px = passive_sell_price(sb.best_bid, sb.best_ask, sb.price_increment, min_price=floor_px_l)

            if (
                not is_excluded
                and (now_ts - start_ts) >= 360.0
                and pos.mark_price is not None
                and sb.best_bid >= pos.avg_cost * 0.85
                and pos.mark_price < sb.best_bid * 0.82
            ):
                for so in open_sells_l:
                    if so.get("id"):
                        actions.append(PlannedAction(kind="CANCEL", symbol=sym, reason="legacy_vwap_cliff_tranche_cancel", order_id=str(so["id"])))
                min_acc_bid = max(pos.avg_cost * 0.85, sb.best_bid - 3.0 * tick_l - 1e-9)
                elig_bids = [(p, q) for p, q in (sb.bids or ()) if p >= min_acc_bid and q > 0.0]
                if elig_bids:
                    tranche_px_val = min(p for p, _ in elig_bids)
                    avail_bid_qty = sum(q for _, q in elig_bids)
                else:
                    tranche_px_val = sb.best_bid
                    avail_bid_qty = sb.bid_size
                tranche_qty = min(pos.qty, max(MIN_ORDER_QTY, sb.min_qty, avail_bid_qty))
                tranche_lp = quantize_price(tranche_px_val, sb.price_increment, round_up=False)
                actions.append(
                    PlannedAction(
                        kind="SELL_LIMIT",
                        symbol=sym,
                        reason="legacy_vwap_cliff_tranche_unlock",
                        qty=tranche_qty,
                        limit_price=tranche_lp,
                        est_price=float(tranche_lp),
                    )
                )
                rem_after = pos.qty - tranche_qty
                if rem_after >= max(MIN_ORDER_QTY, sb.min_qty) and target_passive_px:
                    actions.append(
                        PlannedAction(
                            kind="SELL_LIMIT",
                            symbol=sym,
                            reason="legacy_zero_fee_passive_recycle",
                            qty=rem_after,
                            limit_price=target_passive_px,
                            est_price=float(target_passive_px),
                        )
                    )
                legacy_exit_started[sym] = now_ts
                reprice_ts_map[f"{sym}:legacy_sell"] = now_ts
                continue

            # 若严重虚跌旧仓已有卖单低于 85% 成本底价则立即拉回底价，或滞后于最新卖一前 1 跳且过冷却则下调至队首零费价
            if has_vwap_cliff and target_passive_px and open_sells_l:
                tp_f = float(target_passive_px)
                below_floor = any(float(so.get("limit_price") or 0.0) < floor_px_l - 1e-9 for so in open_sells_l)
                above_front = any(float(so.get("limit_price") or 0.0) > tp_f + 1e-9 for so in open_sells_l)
                if below_floor or (above_front and (now_ts - reprice_ts_map.get(f"{sym}:legacy_sell", 0.0)) >= 120.0):
                    for so in open_sells_l:
                        if so.get("id"):
                            actions.append(PlannedAction(kind="CANCEL", symbol=sym, reason="legacy_reprice_front_ask", order_id=str(so["id"])))
                    actions.append(
                        PlannedAction(
                            kind="SELL_LIMIT",
                            symbol=sym,
                            reason="legacy_zero_fee_passive_recycle",
                            qty=pos.qty,
                            limit_price=target_passive_px,
                            est_price=tp_f,
                            exact_qty_text=pos.qty_text,
                        )
                    )
                    reprice_ts_map[f"{sym}:legacy_sell"] = now_ts
                    continue

            uncovered_l = pos.qty - open_sell_qty_l
            if not has_open_sell and pos.avg_cost >= 0.990 and sb.best_bid >= pos.avg_cost:
                # 若买一价已 >= 均价（如 Trump 0.998），直接买一落袋瞬间解锁现金（费用 < 0.01%）
                actions.append(
                    PlannedAction(
                        kind="SELL_LIMIT",
                        symbol=sym,
                        reason="legacy_bond_breakeven_instant_unlock",
                        qty=pos.qty,
                        limit_price=quantize_price(sb.best_bid, sb.price_increment, round_up=False),
                        est_price=sb.best_bid,
                        exact_qty_text=pos.qty_text,
                    )
                )
            elif uncovered_l >= max(MIN_ORDER_QTY, sb.min_qty) and len(open_sells_l) < 3 and target_passive_px:
                # 挂在卖一/卖一前 1 跳（严格 > 买一，0% 手续费无损换现；分批拆单未成时自动为剩余仓位补挂，杜绝闲置）
                actions.append(
                    PlannedAction(
                        kind="SELL_LIMIT",
                        symbol=sym,
                        reason="legacy_zero_fee_passive_recycle",
                        qty=uncovered_l,
                        limit_price=target_passive_px,
                        est_price=float(target_passive_px),
                        exact_qty_text=(pos.qty_text if not has_open_sell else None),
                    )
                )
            continue

        # 2c-bis. Ornn 官方算力指数实时量化止损（仅保护高胜率主仓 avg>=0.45；防单周期噪声，需 >=5¢ 负偏且双确认，>=25¢ 崩盘立即止损）
        skip_quant_stop = profile.disable_quant_stop_on_anchors and (m.slug in profile.anchors)
        ospec = parse_ornn_avg_contract(m.question)
        if not skip_quant_stop and pos.cost_basis >= MIN_ORDER_NOTIONAL_USD and pos.avg_cost >= 0.45 and ospec is not None and ornn_histories and ospec.gpu in ornn_histories:
            ym_prefix = f"{ospec.year:04d}-{ospec.month:02d}-"
            mvals = [v for d, v in ornn_histories[ospec.gpu] if d.startswith(ym_prefix)]
            p_yes_o = fair_yes_prob_ornn_monthly_avg(ospec, mvals)
            if p_yes_o is not None:
                fair_side_o = p_yes_o if side_name == "YES" else (1.0 - p_yes_o)
                ornn_gap = sb.best_bid - fair_side_o
                if ornn_gap >= 0.050:
                    okey = f"{sym}:ornn"
                    stop_strikes[okey] = int(stop_strikes.get(okey, 0)) + 1
                    if ornn_gap >= 0.250 or stop_strikes[okey] >= STOP_LOSS_CONFIRM_TICKS:
                        stop_strikes[okey] = 0
                        stopped_until[sym] = now_ts + 6 * 3600.0
                        actions.append(
                            PlannedAction(
                                kind="SELL_MARKET",
                                symbol=sym,
                                reason=f"ornn_quant_stop_fair_{fair_side_o:.3f}_bid_{sb.best_bid:.3f}",
                                qty=pos.qty,
                                est_price=sb.best_bid,
                                exact_qty_text=pos.qty_text,
                            )
                        )
                        continue
                else:
                    stop_strikes[f"{sym}:ornn"] = 0

        # 2c. 加密货币实时障碍逼近预警止损（仅保护高胜率主仓 avg>=0.45；防微小波动市价洗盘，需 >=6¢ 负偏且双确认，>=25¢ 暴跌立即止损）
        cspec = parse_crypto_contract(m.question, m.description)
        if not skip_quant_stop and pos.cost_basis >= MIN_ORDER_NOTIONAL_USD and pos.avg_cost >= 0.45 and cspec is not None and cspec.asset in crypto_snaps:
            snap = crypto_snaps[cspec.asset]
            days_left = max(0.05, (m.end_ts - now_ts) / 86400.0)
            fair_side = fair_side_prob_crypto(cspec, side_name, snap.spot, days_left / 365.0, snap.realized_vol_30d, snap.implied_vol_atm)
            crypto_gap = sb.best_bid - fair_side
            if crypto_gap >= 0.060:
                ckey = f"{sym}:crypto"
                stop_strikes[ckey] = int(stop_strikes.get(ckey, 0)) + 1
                if crypto_gap >= 0.250 or stop_strikes[ckey] >= STOP_LOSS_CONFIRM_TICKS:
                    stop_strikes[ckey] = 0
                    stopped_until[sym] = now_ts + 6 * 3600.0
                    actions.append(
                        PlannedAction(
                            kind="SELL_MARKET",
                            symbol=sym,
                            reason=f"crypto_quant_stop_fair_{fair_side:.3f}_bid_{sb.best_bid:.3f}",
                            qty=pos.qty,
                            est_price=sb.best_bid,
                            exact_qty_text=pos.qty_text,
                        )
                    )
                    continue
            else:
                stop_strikes[f"{sym}:crypto"] = 0

        # 2d. 突发基本面恶化双确认止损（低价凸性期权 avg<0.45 与 <$25 碎股不按噪点止损；启用禁用量化洗盘的催化锚点放宽至 -55% 防日内针刺误止损）
        is_catalyst_anchor = m.slug in profile.anchors and profile.anchors[m.slug].risk_tier == "catalyst"
        sl_drop_frac = (0.55 if profile.disable_quant_stop_on_anchors else 0.30) if is_catalyst_anchor else STOP_LOSS_DROP_FRAC
        if pos.cost_basis >= MIN_ORDER_NOTIONAL_USD and pos.avg_cost >= 0.45 and mid_px <= pos.avg_cost * (1.0 - sl_drop_frac):
            stop_strikes[sym] = int(stop_strikes.get(sym, 0)) + 1
            if stop_strikes[sym] >= STOP_LOSS_CONFIRM_TICKS:
                stop_strikes[sym] = 0
                stopped_until[sym] = now_ts + 6 * 3600.0
                actions.append(
                    PlannedAction(
                        kind="SELL_MARKET",
                        symbol=sym,
                        reason=f"stop_loss_confirmed_avg_{pos.avg_cost:.3f}_mid_{mid_px:.3f}",
                        qty=pos.qty,
                        est_price=sb.best_bid,
                        exact_qty_text=pos.qty_text,
                    )
                )
                continue
        else:
            stop_strikes[sym] = 0

        # 2e-pre. 凸性赢家 VWAP 超额减仓解锁（如 BTC $52k NO 均价 0.252 涨至买一 0.34 但超买盘深度致 mark 虚跌）：
        # 零费被动减掉超出 5% 滑点安全深度的超额份数，即刻落袋现金盈利并消除 UTC 00:00 切段清算 VWAP 悬崖，保留核心底仓博翻倍
        if (
            pos.avg_cost > 0.0
            and pos.avg_cost < 0.40
            and pos.mark_price is not None
            and sb.best_bid >= pos.avg_cost * 1.25
            and pos.mark_price < sb.best_bid * 0.92
        ):
            safe_usd_5 = _vwap_depth_cap_usd(sb, 0.05, safety_factor=1.0)
            if safe_usd_5 is not None and safe_usd_5 > 0.0:
                # 保留至少 50% 凸性核心底仓继续博弈翻倍，仅对超出部分做 0 费被动减仓解锁现金与 VWAP 标价
                safe_sh = max(500.0, pos.qty * 0.50, safe_usd_5 / max(0.01, sb.best_bid))
                excess_sh = pos.qty - safe_sh
                open_sells_c = open_sell_orders_by_sym.get(sym, [])
                open_sell_qty_c = sum(max(0.0, float(so.get("qty") or 0.0) - float(so.get("filled_qty") or 0.0)) for so in open_sells_c)
                if excess_sh >= max(MIN_ORDER_QTY, sb.min_qty) and (excess_sh * sb.best_ask) >= MIN_ORDER_NOTIONAL_USD:
                    trim_px = passive_sell_price(sb.best_bid, sb.best_ask, sb.price_increment, min_price=round(sb.best_bid + float(sb.price_increment), 6))
                    if trim_px and (not has_open_sell or open_sell_qty_c > excess_sh * 1.15):
                        for so in open_sells_c:
                            if so.get("id"):
                                actions.append(PlannedAction(kind="CANCEL", symbol=sym, reason="convex_vwap_trim_resize", order_id=str(so["id"])))
                        actions.append(
                            PlannedAction(
                                kind="SELL_LIMIT",
                                symbol=sym,
                                reason=f"convex_vwap_excess_trim_avg_{pos.avg_cost:.3f}_bid_{sb.best_bid:.3f}",
                                qty=excess_sh,
                                limit_price=trim_px,
                                est_price=float(trim_px),
                            )
                        )
                        continue

        # 2e. 提前收敛零费被动止盈轮动（含低价凸性期权翻数倍涨至 0.72+ 时落袋锁利）
        if pos.avg_cost > 0.0 and pos.avg_cost < 0.35 and sb.best_bid >= 0.72 and not has_open_sell:
            sell_px = passive_sell_price(sb.best_bid, sb.best_ask, sb.price_increment, min_price=sb.best_bid + float(sb.price_increment))
            if sell_px:
                actions.append(
                    PlannedAction(
                        kind="SELL_LIMIT",
                        symbol=sym,
                        reason=f"convex_home_run_tp_avg_{pos.avg_cost:.3f}_bid_{sb.best_bid:.3f}",
                        qty=pos.qty,
                        limit_price=sell_px,
                        est_price=float(sell_px),
                        exact_qty_text=pos.qty_text,
                    )
                )
        elif pos.avg_cost > 0.0 and pos.avg_cost < 0.95 and sb.best_bid >= EARLY_TAKE_PROFIT_BID:
            captured = (sb.best_bid - pos.avg_cost) / max(1e-6, 1.0 - pos.avg_cost)
            if captured >= EARLY_TP_MIN_CAPTURE and not has_open_sell:
                sell_px = passive_sell_price(sb.best_bid, sb.best_ask, sb.price_increment, min_price=EARLY_TAKE_PROFIT_BID)
                if sell_px:
                    actions.append(
                        PlannedAction(
                            kind="SELL_LIMIT",
                            symbol=sym,
                            reason=f"early_tp_passive_captured_{captured:.2f}",
                            qty=pos.qty,
                            limit_price=sell_px,
                            est_price=float(sell_px),
                            exact_qty_text=pos.qty_text,
                        )
                    )

    # 3. 统计全部在持与在途买单敞口
    event_exposure: dict[str, float] = {}
    cluster_exposure: dict[str, float] = {}
    mm_cluster_exposure: dict[str, float] = {}
    mm_exposure = 0.0
    total_deployed = 0.0

    for sym, pos in positions.items():
        val = max(pos.market_value, pos.cost_basis)
        total_deployed += val
        info = market_by_sym.get(sym)
        if info:
            m = info[0]
            th = classify_theme(m.slug, m.question, m.event_slug)
            event_exposure[m.slug] = event_exposure.get(m.slug, 0.0) + val
            cluster_exposure[th] = cluster_exposure.get(th, 0.0) + val
        else:
            th = classify_theme(sym, sym, sym)
            event_exposure[sym] = event_exposure.get(sym, 0.0) + val
            cluster_exposure[th] = cluster_exposure.get(th, 0.0) + val
        if sym in mm_symbols:
            mm_exposure += val
            mm_cluster_exposure[th] = mm_cluster_exposure.get(th, 0.0) + val

    open_buy_orders_by_sym: dict[str, list[dict[str, Any]]] = {}
    kept_open_count = 0
    for o in open_orders:
        if o.get("side") != "buy":
            kept_open_count += 1
            continue
        sym = str(o.get("symbol") or "")
        oid = str(o.get("id") or "")
        rem_qty = max(0.0, float(o.get("qty") or 0.0) - float(o.get("filled_qty") or 0.0))
        lp = float(o.get("limit_price") or 0.0)
        opp = opp_by_sym.get(sym)
        is_mm = sym in mm_symbols

        should_cancel = False
        cancel_reason = ""
        if opp is None and not is_mm:
            should_cancel = True
            cancel_reason = "no_longer_qualified"
        elif now_ts < float(stopped_until.get(sym, 0.0)):
            should_cancel = True
            cancel_reason = "stop_loss_cooldown"
        elif is_mm:
            m_mm, sb_mm = mm_symbols[sym]
            tick_mm = float(sb_mm.price_increment)
            target_mm_str = _mm_target_bid_price(sb_mm)
            mm_vcap = _vwap_depth_cap_usd(sb_mm, profile.max_vwap_slip_bond, safety_factor=0.80)
            held_mm_usd = positions[sym].cost_basis if sym in positions else 0.0
            if profile.mm_budget_frac <= 0.0:
                should_cancel = True
                cancel_reason = "mm_disabled"
            elif regime != "DEPLOY" or target_mm_str is None:
                should_cancel = True
                cancel_reason = "mm_pause_regime"
            elif mm_vcap is not None and (held_mm_usd + rem_qty * lp) > max(mm_vcap * 1.65, MIN_ORDER_NOTIONAL_USD):
                should_cancel = True
                cancel_reason = "vwap_depth_thinned"
            # 仅当盘口向上远离我方挂单时才追涨改价；盘口回踩我方已有 0 费挂单时绝不逃跑，直接等 0 费成交！
            elif (float(target_mm_str) - lp) >= (tick_mm - 1e-9) and (now_ts - reprice_ts_map.get(sym, 0.0)) >= REPRICE_COOLDOWN_SEC:
                should_cancel = True
                cancel_reason = "mm_reprice_1tick"
        else:
            assert opp is not None
            tick = float(opp.price_increment)
            desired_str = _anchor_passive_buy_price(opp, profile.passive_only)
            desired_px = float(desired_str) if desired_str else opp.passive_price
            reprice_step = tick if tick >= 0.01 else (2.0 * tick)
            last_rp = reprice_ts_map.get(sym, 0.0)
            opp_sb = market_by_sym[sym][1] if sym in market_by_sym else None
            opp_in_win = (market_by_sym[sym][0].end_ts <= WINDOW_END.timestamp()) if sym in market_by_sym else False
            opp_slip = profile.max_vwap_slip_bond if opp.risk_tier == "bond" else profile.max_vwap_slip_alpha
            opp_vcap = None if (opp.risk_tier == "convex" or (profile.bypass_vwap_cap and opp_in_win and opp.risk_tier == "catalyst")) else _vwap_depth_cap_usd(opp_sb, opp_slip)
            held_pos = positions.get(sym)
            held_opp_usd = held_pos.cost_basis if held_pos else 0.0
            falling_knife = (
                opp.risk_tier == "alpha"
                and held_pos is not None
                and held_pos.avg_cost >= 0.45
                and opp.best_bid <= held_pos.avg_cost * 0.93
            )
            if falling_knife:
                should_cancel = True
                cancel_reason = "anchor_falling_knife"
            elif held_opp_usd >= equity * min(opp.target_frac, profile.max_single_event_frac):
                should_cancel = True
                cancel_reason = "target_cap_already_filled"
            elif (held_opp_usd + rem_qty * lp) > max(MIN_ORDER_NOTIONAL_USD, equity * min(opp.target_frac, profile.max_single_event_frac) * 1.35):
                should_cancel = True
                cancel_reason = "order_oversized_vs_target"
            elif lp > opp.fair_prob - MIN_NET_EDGE_PASSIVE:
                should_cancel = True
                cancel_reason = "above_fair_cap"
            elif opp_vcap is not None and (held_opp_usd + rem_qty * lp) > max(opp_vcap * 1.65, MIN_ORDER_NOTIONAL_USD):
                should_cancel = True
                cancel_reason = "vwap_depth_thinned"
            # 已挂出的 0 费 Maker 买单，当卖一向下回踩至 lp 时会以 0% 费自动成交，绝不撤单逃跑；仅向上追价
            # V10.25 关键修复：若上涨突破追价时已满足智能轻跨条件，跳过被动 reprice_chase_bid 直接交由第 5 节执行 upgrade_smart_cross，杜绝赢家盘口无限被动追空（逆向选择）
            elif (desired_px - lp) >= (reprice_step - 1e-9) and (now_ts - last_rp) >= REPRICE_COOLDOWN_SEC:
                waited_c = now_ts - first_quoted_map.get(sym, now_ts)
                b_ok, a_ok, c_ok, _, _ = _eval_smart_cross(
                    opp=opp,
                    opp_sb=opp_sb,
                    profile=profile,
                    equity=equity,
                    waited=waited_c,
                    cur_max_lp=lp,
                    need_fast_compliance_fills=(window_fills < MIN_FILLS_TARGET),
                    last_cross_ts=reprice_ts_map.get(f"{sym}:cross", 0.0),
                    now_ts=now_ts,
                    chasing_up=True,
                )
                if not (b_ok or a_ok or c_ok):
                    should_cancel = True
                    cancel_reason = "reprice_chase_bid"
            elif not profile.passive_only and lp >= opp.best_ask and opp.best_ask < ULTRA_SAFE_CROSS_PRICE and (opp.fair_prob - opp.best_ask - taker_fee_per_share(opp.best_ask)) < ALPHA_CROSS_MIN_NET_EDGE:
                should_cancel = True
                cancel_reason = "would_cross_low_edge"

        if should_cancel and oid:
            actions.append(PlannedAction(kind="CANCEL", symbol=sym, reason=cancel_reason, order_id=oid))
            reprice_ts_map[sym] = now_ts
        else:
            kept_open_count += 1
            open_buy_orders_by_sym.setdefault(sym, []).append(o)
            res_usd = rem_qty * lp
            total_deployed += res_usd
            if is_mm:
                m_mm = mm_symbols[sym][0]
                th_mm = classify_theme(m_mm.slug, m_mm.question, m_mm.event_slug)
                mm_exposure += res_usd
                mm_cluster_exposure[th_mm] = mm_cluster_exposure.get(th_mm, 0.0) + res_usd
            if opp:
                event_exposure[opp.slug] = event_exposure.get(opp.slug, 0.0) + res_usd
                cluster_exposure[opp.theme] = cluster_exposure.get(opp.theme, 0.0) + res_usd

    # 4. 策略 C1：双边无风险套利优先
    arbs = detect_dual_leg_arbs(markets, now_ts)
    max_deploy_usd = equity * (DEFEND_DEPLOY_FRAC if regime == "DEFEND_LEAD" else profile.max_total_deploy_frac)
    avail_cash = max(0.0, min(cash - equity * 0.02, max_deploy_usd - total_deployed))

    # 4b. 客观预言机/定量套利优先级抢占：若高优先级 quant_oracle/quant_crypto 缺资金，先撤回尚未成交的闲置 MM 买单让路（受 VWAP 深度硬盾约束）
    oracle_shortfall = 0.0
    for opp in opportunities:
        if opp.risk_tier in ("quant_oracle", "quant_crypto"):
            cap_usd = equity * min(opp.target_frac, profile.max_single_event_frac)
            opp_sb = market_by_sym[opp.symbol][1] if opp.symbol in market_by_sym else None
            opp_vcap = _vwap_depth_cap_usd(opp_sb, profile.max_vwap_slip_alpha)
            if opp_vcap is not None:
                cap_usd = min(cap_usd, opp_vcap)
            room = min(cap_usd - event_exposure.get(opp.slug, 0.0), equity * profile.max_cluster_frac - cluster_exposure.get(opp.theme, 0.0))
            if room > MIN_ORDER_NOTIONAL_USD:
                oracle_shortfall += room
    if oracle_shortfall > avail_cash + 1000.0:
        need_free = oracle_shortfall - avail_cash
        for mm_sym in sorted(mm_symbols.keys(), key=lambda s: mm_symbols[s][0].volume_24h):
            if need_free <= 0.0:
                break
            for mo in list(open_buy_orders_by_sym.get(mm_sym, [])):
                oid = str(mo.get("id") or "")
                if not oid:
                    continue
                rem_q = max(0.0, float(mo.get("qty") or 0.0) - float(mo.get("filled_qty") or 0.0))
                res_u = rem_q * float(mo.get("limit_price") or 0.0)
                actions.append(PlannedAction(kind="CANCEL", symbol=mm_sym, reason="mm_yield_to_oracle", order_id=oid))
                open_buy_orders_by_sym[mm_sym].remove(mo)
                total_deployed = max(0.0, total_deployed - res_u)
                mm_exposure = max(0.0, mm_exposure - res_u)
                avail_cash = max(0.0, min(cash - equity * 0.02, max_deploy_usd - total_deployed))
                kept_open_count = max(0, kept_open_count - 1)
                need_free -= res_u
                if need_free <= 0.0:
                    break

    for m, combined_cost, edge_arb in arbs:
        if kept_open_count + 2 > MAX_OPEN_ORDERS:
            break
        ev_room = equity * profile.max_single_event_frac - event_exposure.get(m.slug, 0.0)
        budget = min(ev_room, avail_cash, equity * MAX_SINGLE_ORDER_FRAC)
        if budget < MIN_ORDER_NOTIONAL_USD * 2:
            continue
        arb_qty = min(budget / combined_cost, m.yes.ask_size, m.no.ask_size)
        if arb_qty < MIN_ORDER_QTY:
            continue
        for sb_leg in (m.yes, m.no):
            actions.append(
                PlannedAction(
                    kind="BUY_MARKET",
                    symbol=sb_leg.symbol,
                    reason=f"dual_leg_arb_edge_{edge_arb:.4f}",
                    qty=arb_qty,
                    est_price=sb_leg.best_ask or 0.5,
                    theme=classify_theme(m.slug, m.question, m.event_slug),
                    slug=m.slug,
                )
            )
        spent = arb_qty * combined_cost
        event_exposure[m.slug] = event_exposure.get(m.slug, 0.0) + spent
        total_deployed += spent
        avail_cash = max(0.0, avail_cash - spent)
        kept_open_count += 2

    # 5. 核心高 EV 仓位部署（优先覆盖尚无在途买单的合约，严防已挂单合约拆单/volume_cap 抢占共享 IP 限频配额）
    need_fast_compliance_fills = window_fills < MIN_FILLS_TARGET
    ordered_opps = sorted(
        opportunities,
        key=lambda x: (1 if open_buy_orders_by_sym.get(x.symbol) else 0),
    )
    for opp in ordered_opps:
        if kept_open_count >= MAX_OPEN_ORDERS:
            break
        if now_ts < float(stopped_until.get(opp.symbol, 0.0)):
            continue

        existing_open = open_buy_orders_by_sym.get(opp.symbol, [])
        held_pos_new = positions.get(opp.symbol)
        if (
            opp.risk_tier == "alpha"
            and held_pos_new is not None
            and held_pos_new.avg_cost >= 0.45
            and opp.best_bid <= held_pos_new.avg_cost * 0.93
        ):
            continue
        single_event_cap_usd = equity * min(opp.target_frac, profile.max_single_event_frac)
        opp_sb = market_by_sym[opp.symbol][1] if opp.symbol in market_by_sym else None
        opp_in_win = (market_by_sym[opp.symbol][0].end_ts <= WINDOW_END.timestamp()) if opp.symbol in market_by_sym else False
        opp_slip = profile.max_vwap_slip_bond if opp.risk_tier == "bond" else profile.max_vwap_slip_alpha
        opp_vcap = None if (opp.risk_tier == "convex" or (profile.bypass_vwap_cap and opp_in_win and opp.risk_tier == "catalyst")) else _vwap_depth_cap_usd(opp_sb, opp_slip)
        if opp_vcap is not None:
            single_event_cap_usd = min(single_event_cap_usd, opp_vcap)
        cluster_cap_usd = equity * profile.max_cluster_frac
        event_room = single_event_cap_usd - event_exposure.get(opp.slug, 0.0)
        cluster_room = cluster_cap_usd - cluster_exposure.get(opp.theme, 0.0)
        total_room = max_deploy_usd - total_deployed
        order_cap = equity * MAX_SINGLE_ORDER_FRAC
        topup_usd = min(event_room, cluster_room, total_room, avail_cash, order_cap)

        if existing_open:
            first_q = first_quoted_map.get(opp.symbol, now_ts)
            waited = now_ts - first_q
            cur_max_lp = max(float(o.get("limit_price") or 0.0) for o in existing_open)
            desired_px_s = _anchor_passive_buy_price(opp, profile.passive_only)
            tick_s = float(opp.price_increment)
            reprice_step_s = tick_s if tick_s >= 0.01 else (2.0 * tick_s)
            chasing_up_s = (desired_px_s is not None) and ((float(desired_px_s) - cur_max_lp) >= (reprice_step_s - 1e-9))

            allow_bond_cross, allow_alpha_cross, allow_convex_cross, q_ask, q_ask_f = _eval_smart_cross(
                opp=opp,
                opp_sb=opp_sb,
                profile=profile,
                equity=equity,
                waited=waited,
                cur_max_lp=cur_max_lp,
                need_fast_compliance_fills=need_fast_compliance_fills,
                last_cross_ts=reprice_ts_map.get(f"{opp.symbol}:cross", 0.0),
                now_ts=now_ts,
                chasing_up=chasing_up_s,
            )
            if allow_bond_cross or allow_alpha_cross or allow_convex_cross:
                rem_total = sum(max(0.0, float(o.get("qty") or 0) - float(o.get("filled_qty") or 0)) for o in existing_open)
                if rem_total < MIN_ORDER_QTY or (rem_total * q_ask_f) < MIN_ORDER_NOTIONAL_USD:
                    continue
                for o in existing_open:
                    if o.get("id"):
                        actions.append(PlannedAction(kind="CANCEL", symbol=opp.symbol, reason="upgrade_smart_cross", order_id=str(o["id"])))
                cap_qty = (equity * MAX_SINGLE_ORDER_FRAC) / q_ask_f
                fill_qty = min(rem_total, cap_qty)
                actions.append(
                    PlannedAction(
                        kind="BUY_LIMIT",
                        symbol=opp.symbol,
                        reason="alpha_timeout_smart_cross" if (allow_alpha_cross or allow_convex_cross) else "ultra_safe_low_fee_cross",
                        qty=fill_qty,
                        limit_price=q_ask,
                        est_price=q_ask_f,
                        theme=opp.theme,
                        slug=opp.slug,
                    )
                )
                first_quoted_map[opp.symbol] = now_ts
                reprice_ts_map[opp.symbol] = now_ts
                reprice_ts_map[f"{opp.symbol}:cross"] = now_ts
                continue

            # 凸性单受 volume_cap 限制时仅维持 1 笔队首单，避免重复刷单；其余主线允许最多 2 笔拆单补满
            max_parallel = 1 if opp.risk_tier == "convex" else 2
            if len(existing_open) >= max_parallel or topup_usd < max(1000.0, equity * 0.02):
                continue

        if avail_cash < MIN_ORDER_NOTIONAL_USD or total_deployed >= max_deploy_usd - MIN_ORDER_NOTIONAL_USD:
            continue

        alloc_usd = topup_usd
        if alloc_usd < MIN_ORDER_NOTIONAL_USD:
            continue

        use_ultra_safe_cross = (
            not profile.passive_only
            and need_fast_compliance_fills
            and opp.best_ask >= ULTRA_SAFE_CROSS_PRICE
            and taker_fee_rate_of_notional(opp.best_ask) <= 0.0006
            and (opp.fair_prob - opp.best_ask - taker_fee_per_share(opp.best_ask)) >= 0.0008
            and (opp.best_ask - opp.best_bid) <= 0.002
        )
        if use_ultra_safe_cross:
            lp_str = quantize_price(opp.best_ask, opp.price_increment, round_up=True)
            entry_px = float(lp_str)
            qty = alloc_usd / entry_px
            reason = f"{opp.source}_compliance_bond_cross"
        else:
            lp_str = _anchor_passive_buy_price(opp, profile.passive_only)
            if lp_str is None:
                continue
            entry_px = float(lp_str)
            qty = alloc_usd / entry_px
            reason = f"{opp.source}_passive_maker_edge_{opp.edge:.4f}"

        if qty < MIN_ORDER_QTY:
            continue

        actions.append(
            PlannedAction(
                kind="BUY_LIMIT",
                symbol=opp.symbol,
                reason=reason,
                qty=qty,
                limit_price=lp_str,
                est_price=entry_px,
                theme=opp.theme,
                slug=opp.slug,
            )
        )
        first_quoted_map.setdefault(opp.symbol, now_ts)
        reprice_ts_map[opp.symbol] = now_ts
        event_exposure[opp.slug] = event_exposure.get(opp.slug, 0.0) + alloc_usd
        cluster_exposure[opp.theme] = cluster_exposure.get(opp.theme, 0.0) + alloc_usd
        total_deployed += alloc_usd
        avail_cash = max(0.0, avail_cash - alloc_usd)
        kept_open_count += 1

    # 6. 零费被动双边做市引擎（MM Engine V4）：高流动低方差标的 1-tick 紧跟买一接货 + 0 费挂卖收割点差
    if regime == "DEPLOY" and profile.mm_budget_frac > 0.0:
        mm_cap_usd = equity * profile.mm_budget_frac
        per_mm_cap = equity * profile.mm_per_symbol_frac
        cluster_mm_cap = equity * profile.mm_cluster_cap_frac
        # 优先分配给 0.001 高频多档深盘口（零费成交率远高于 0.01 单档僵持盘口），再按 24h 成交量降序
        def _mm_sort_key(kv: tuple[str, tuple[BinaryMarket, SideBook]]) -> tuple[int, float]:
            m_i, sb_i = kv[1]
            tick_i = float(sb_i.price_increment)
            sp_i = (sb_i.best_ask - sb_i.best_bid) if (sb_i.best_bid is not None and sb_i.best_ask is not None) else 0.0
            is_fast_multi_tick = 0 if (tick_i <= 0.001 and sp_i >= 2.0 * tick_i - 1e-9) else 1
            return (is_fast_multi_tick, -m_i.volume_24h)

        ordered_mm = sorted(mm_symbols.items(), key=_mm_sort_key)
        for sym, (m_mm, sb_mm) in ordered_mm:
            if kept_open_count >= MAX_OPEN_ORDERS:
                break
            if mm_exposure >= mm_cap_usd - MIN_ORDER_NOTIONAL_USD or avail_cash < MIN_ORDER_NOTIONAL_USD:
                break
            if sym in open_buy_orders_by_sym:
                continue
            # 库存感知保护：若已有半仓以上未出货库存，暂停加买，等卖单兑现点差后再轮转
            held_mv = positions[sym].market_value if sym in positions else 0.0
            if held_mv >= per_mm_cap * 0.50:
                continue
            if sb_mm.best_bid is None or sb_mm.best_ask is None:
                continue
            if m_mm.volume_24h < 40_000.0:
                continue
            if "manchester-united" in m_mm.slug and now_ts >= datetime(2027, 1, 2, 10, 30, 0, tzinfo=timezone.utc).timestamp():
                continue
            if m_mm.one_day_change is not None and abs(m_mm.one_day_change) > 0.12:
                continue
            spread = sb_mm.best_ask - sb_mm.best_bid
            mid = 0.5 * (sb_mm.best_bid + sb_mm.best_ask)
            min_sp = 0.001 if (float(sb_mm.price_increment) <= 0.001 and m_mm.volume_24h >= 50_000.0) else 0.004
            if not (0.75 <= mid <= 0.970 and min_sp <= spread <= 0.025):
                continue
            lp_mm = _mm_target_bid_price(sb_mm)
            if lp_mm is None:
                continue
            th_mm = classify_theme(m_mm.slug, m_mm.question, m_mm.event_slug)
            mm_vcap = _vwap_depth_cap_usd(sb_mm, profile.max_vwap_slip_bond, safety_factor=0.80)
            eff_per_mm_cap = min(per_mm_cap, mm_vcap) if mm_vcap is not None else per_mm_cap
            sym_room = eff_per_mm_cap - held_mv
            th_room = cluster_mm_cap - mm_cluster_exposure.get(th_mm, 0.0)
            mm_alloc = min(sym_room, th_room, mm_cap_usd - mm_exposure, avail_cash, equity * MAX_SINGLE_ORDER_FRAC)
            if mm_alloc < MIN_ORDER_NOTIONAL_USD:
                continue
            mm_qty = mm_alloc / float(lp_mm)
            if mm_qty < MIN_ORDER_QTY:
                continue
            actions.append(
                PlannedAction(
                    kind="BUY_LIMIT",
                    symbol=sym,
                    reason="mm_zero_fee_passive_bid",
                    qty=mm_qty,
                    limit_price=lp_mm,
                    est_price=float(lp_mm),
                    theme=th_mm,
                    slug=m_mm.slug,
                )
            )
            reprice_ts_map[sym] = now_ts
            mm_exposure += mm_alloc
            mm_cluster_exposure[th_mm] = mm_cluster_exposure.get(th_mm, 0.0) + mm_alloc
            avail_cash = max(0.0, avail_cash - mm_alloc)
            kept_open_count += 1

    return actions
