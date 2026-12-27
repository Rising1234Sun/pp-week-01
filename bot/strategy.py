"""核心策略引擎：跨市场定量错价(A) + 分散短到期收益篮子(B) + 零费被动做市/套利/轮动(C) + 榜单风控状态机(D)。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import time
from typing import Any

from .api import BinaryMarket, CryptoVolSnapshot, Position, SideBook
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
    MAX_24H_SHOCK_ABS,
    MAX_CLUSTER_FRAC,
    MAX_ENTRY_SPREAD,
    MAX_OPEN_ORDERS,
    MAX_SINGLE_EVENT_FRAC,
    MAX_SINGLE_ORDER_FRAC,
    MAX_TOTAL_DEPLOY_FRAC,
    MIN_24H_VOLUME_USD,
    MIN_ANN_YIELD_CARRY,
    MIN_FILLS_TARGET,
    MIN_NET_EDGE_PASSIVE,
    MIN_ORDER_NOTIONAL_USD,
    MIN_ORDER_QTY,
    REPRICE_COOLDOWN_SEC,
    RESEARCH_ANCHORS,
    STOP_LOSS_CONFIRM_TICKS,
    STOP_LOSS_DROP_FRAC,
    TOXIC_SLUGS,
    ULTRA_SAFE_CROSS_PRICE,
    ULTRA_SAFE_WAIT_SEC,
    UTC_SPLIT_GUARD_MIN,
    WINDOW_END,
    classify_theme,
)
from .pricing import (
    fair_yes_prob_crypto,
    fractional_kelly_binary,
    parse_crypto_contract,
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
    edge: float             # fair_prob - passive_price
    ann_yield: float        # 年化到期收益
    days_left: float
    target_frac: float      # 目标权益占比（执行层二次硬校验 <= 8%）
    priority: int
    risk_tier: str          # "arb" | "quant_crypto" | "alpha" | "bond" | "wave2"
    source: str             # 信号来源说明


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
) -> str:
    """榜单与剩余时间感知状态机：FINAL_LOCK / DEFEND_LEAD / DD_FREEZE / DEPLOY。"""
    window_end_ts = WINDOW_END.timestamp()
    sec_left = window_end_ts - now_ts
    if sec_left <= FINAL_LOCK_SEC:
        return "FINAL_LOCK"

    day_ret = (equity - day_open_equity) / day_open_equity if day_open_equity > 0 else 0.0
    if day_ret <= DAILY_DD_FREEZE_FRAC:
        return "DD_FREEZE"

    # UTC 00:00 切段防回撤守卫：当日已有显著浮盈 (>= +1.5%) 时，切段前 15 分钟暂缓新开中风险仓
    now_dt = datetime.fromtimestamp(now_ts, tz=timezone.utc)
    if day_ret >= 0.015 and now_dt.hour == 23 and now_dt.minute >= (60 - UTC_SPLIT_GUARD_MIN):
        return "DD_FREEZE"

    own_rank = lb_summary.get("own_rank")
    own_mppm = lb_summary.get("own_mppm") or 0.0
    p2_mppm = (lb_summary.get("p2") or {}).get("mppm") or 0.0
    top_profit = float(lb_summary.get("live_top_max_profit") or 0.0)
    own_profit = equity - 100_000.0
    # 严防滞后 dev 榜误锁：必须同时满足官方排名 #1 且实时净利显著领先真实榜首，才切入防守锁盈
    if own_rank == 1 and own_mppm > max(2.0, p2_mppm * 1.15) and own_profit > max(4_000.0, top_profit * 1.10):
        return "DEFEND_LEAD"
    if sec_left <= 18 * 3600 and own_profit > 3_500.0 and own_rank is not None and own_rank <= 3:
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
) -> list[Opportunity]:
    """融合策略 A（加密期权定量定价）与策略 B（短到期高确定性分散篮子 + Wave-2 自动发现）。"""
    window_end_ts = WINDOW_END.timestamp()
    opps: list[Opportunity] = []

    for m in markets:
        # 1. 硬排除：争议合约、非赛期内到期、流动性枯竭或 24h 暴跌异动
        if m.slug in TOXIC_SLUGS:
            continue
        if m.end_ts <= now_ts + 1800.0 or m.end_ts > window_end_ts:
            continue
        if m.volume_24h < MIN_24H_VOLUME_USD:
            continue
        if m.one_day_change is not None and abs(m.one_day_change) > MAX_24H_SHOCK_ABS:
            continue

        days_left = max(0.25, (m.end_ts - now_ts) / 86400.0)
        t_years = days_left / 365.0
        theme = classify_theme(m.slug, m.question, m.event_slug)

        # 2. 策略 A：加密货币价格门槛合约实时定量定价（Black-Scholes / 障碍期权）
        cspec = parse_crypto_contract(m.question, m.description)
        if cspec is not None and cspec.asset in crypto_snaps:
            snap = crypto_snaps[cspec.asset]
            p_yes = fair_yes_prob_crypto(cspec, snap.spot, t_years, snap.realized_vol_30d, snap.implied_vol_atm)
            candidates = [("YES", m.yes, p_yes), ("NO", m.no, 1.0 - p_yes)]
            for side, sb, fair_p in candidates:
                opp = _build_opp_from_side(
                    m=m,
                    theme=theme,
                    side=side,
                    sb=sb,
                    fair_prob=fair_p,
                    days_left=days_left,
                    base_cap=MAX_SINGLE_EVENT_FRAC,
                    priority=2 if fair_p >= 0.985 else 8,
                    risk_tier="quant_crypto",
                    source=f"bs_{cspec.payoff_type}_{cspec.asset}_S{snap.spot:.0f}_K{cspec.strike:.0f}",
                    min_edge=0.002 if fair_p >= 0.99 else 0.03,
                )
                if opp is not None:
                    opps.append(opp)
            continue

        # 3. 策略 B1：经外部真值核验的赛期内锚定机会
        anchor = RESEARCH_ANCHORS.get(m.slug)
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
                base_cap=min(anchor.target_frac, MAX_SINGLE_EVENT_FRAC),
                priority=anchor.priority,
                risk_tier=anchor.risk_tier,
                source="research_anchor",
                min_edge=MIN_NET_EDGE_PASSIVE,
            )
            if opp is not None:
                opps.append(opp)
            continue

        # 4. 策略 B2（Wave-2 自动发现）：赛期内新上架的高流动性极高胜率短到期合约（1月1-2日接力）
        if m.volume_24h >= 30_000.0 and days_left <= 4.5:
            for side, sb in (("YES", m.yes), ("NO", m.no)):
                if sb.best_bid is None or sb.best_ask is None:
                    continue
                mid = 0.5 * (sb.best_bid + sb.best_ask)
                spread = sb.best_ask - sb.best_bid
                if 0.94 <= mid <= 0.996 and spread <= 0.020:
                    if regime in ("DEFEND_LEAD", "DD_FREEZE") and mid < 0.985:
                        continue
                    # 极保守收缩估计：只假设剩余尾部概率存在 35% 过度定价（典型长期偏好偏差）
                    fair_p = 1.0 - (1.0 - mid) * 0.65
                    opp = _build_opp_from_side(
                        m=m,
                        theme=theme,
                        side=side,
                        sb=sb,
                        fair_prob=fair_p,
                        days_left=days_left,
                        base_cap=0.055,
                        priority=25,
                        risk_tier="bond" if mid >= 0.985 else "wave2",
                        source="wave2_auto_carry",
                        min_edge=0.0015,
                    )
                    if opp is not None:
                        opps.append(opp)

    # 按优先级、风险层与年化净收益排序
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
    priority: int,
    risk_tier: str,
    source: str,
    min_edge: float,
) -> Opportunity | None:
    if sb.best_bid is None or sb.best_ask is None:
        return None
    spread = sb.best_ask - sb.best_bid
    if spread > MAX_ENTRY_SPREAD or spread < 0.0:
        return None
    # 拒绝过低胜率彩票（防止 gamma=10 暴击）
    if fair_prob < 0.88:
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
    if ann_yld < MIN_ANN_YIELD_CARRY:
        return None

    # 1/4 Kelly 与硬上限取最小值
    kelly_frac = fractional_kelly_binary(fair_prob, p_entry, fraction=0.25)
    # 对于极高确定性短债（>=0.992），凯利分数会接近满仓，由 base_cap 和 8% 单事件硬上限精确封顶
    target_frac = min(base_cap, MAX_SINGLE_EVENT_FRAC, max(kelly_frac, base_cap if fair_prob >= 0.99 else kelly_frac))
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
) -> list[PlannedAction]:
    """综合风险核算、止盈止损、被动挂单改价、双边套利与新仓部署，输出全部待执行动作。"""
    actions: list[PlannedAction] = []
    market_by_sym: dict[str, tuple[BinaryMarket, SideBook, str]] = {}
    for m in markets:
        market_by_sym[m.yes.symbol] = (m, m.yes, "YES")
        market_by_sym[m.no.symbol] = (m, m.no, "NO")

    # 1. FINAL_LOCK 阶段：截稿前 10 分钟清空全部未成交挂单，锁死合规状态
    if regime == "FINAL_LOCK":
        for o in open_orders:
            oid = str(o.get("id") or "")
            if oid:
                actions.append(PlannedAction(kind="CANCEL", symbol=str(o.get("symbol") or ""), reason="final_lock_cancel", order_id=oid))
        return actions

    # 2. 持仓风控巡检：止损保护（防突发黑天鹅砸穿 gamma=10）与提前收敛被动止盈轮动
    held_sell_syms: set[str] = {str(o.get("symbol")) for o in open_orders if o.get("side") == "sell"}
    for sym, pos in positions.items():
        if pos.qty <= 0.0:
            continue
        info = market_by_sym.get(sym)
        if not info:
            continue
        m, sb, side_name = info
        if sb.best_bid is None or sb.best_ask is None:
            continue

        # 2a. 加密货币实时障碍逼近预警止损
        cspec = parse_crypto_contract(m.question, m.description)
        if cspec is not None and cspec.asset in crypto_snaps:
            snap = crypto_snaps[cspec.asset]
            days_left = max(0.05, (m.end_ts - now_ts) / 86400.0)
            p_yes = fair_yes_prob_crypto(cspec, snap.spot, days_left / 365.0, snap.realized_vol_30d, snap.implied_vol_atm)
            fair_side = p_yes if side_name == "YES" else (1.0 - p_yes)
            if fair_side < sb.best_bid - 0.015:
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

        # 2b. 突发基本面恶化止损：防薄盘口毛刺，须连续 2 个轮询周期确认中间价跌破 avg_cost 12% 才执行市价止损
        stop_strikes: dict[str, int] = state.setdefault("stop_strikes", {})
        mid_px = 0.5 * (sb.best_bid + sb.best_ask)
        if pos.avg_cost > 0.0 and mid_px <= pos.avg_cost * (1.0 - STOP_LOSS_DROP_FRAC):
            stop_strikes[sym] = int(stop_strikes.get(sym, 0)) + 1
            if stop_strikes[sym] >= STOP_LOSS_CONFIRM_TICKS:
                stop_strikes[sym] = 0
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

        # 2c. 策略 C3 提前收敛零费止盈轮动：中风险持仓(avg_cost < 0.95)已涨至 >=0.985 兑现 >=82% 收益
        if pos.avg_cost > 0.0 and pos.avg_cost < 0.95 and sb.best_bid >= EARLY_TAKE_PROFIT_BID:
            captured = (sb.best_bid - pos.avg_cost) / max(1e-6, 1.0 - pos.avg_cost)
            if captured >= EARLY_TP_MIN_CAPTURE and sym not in held_sell_syms:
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

    # 3. 统计当前全部已占用敞口（按单事件 slug 与按主题 cluster 双重核算，含在途买单！）
    event_exposure: dict[str, float] = {}
    cluster_exposure: dict[str, float] = {}
    sym_exposure: dict[str, float] = {}
    total_deployed = 0.0

    for sym, pos in positions.items():
        val = max(pos.market_value, pos.cost_basis)
        total_deployed += val
        sym_exposure[sym] = sym_exposure.get(sym, 0.0) + val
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

    # 检查现有挂单：过期/偏离盘口过远/超出目标的买单先撤单释放资金
    opp_by_sym = {o.symbol: o for o in opportunities}
    open_buy_orders_by_sym: dict[str, list[dict[str, Any]]] = {}
    reprice_ts_map: dict[str, float] = state.setdefault("last_reprice_at", {})
    first_quoted_map: dict[str, float] = state.setdefault("first_quoted_at", {})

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

        should_cancel = False
        cancel_reason = ""
        if opp is None:
            should_cancel = True
            cancel_reason = "no_longer_qualified"
        else:
            tick = float(opp.price_increment)
            reprice_step = tick if tick >= 0.01 else (2.0 * tick)
            last_rp = reprice_ts_map.get(sym, 0.0)
            # 若挂单价高于最新合理价（含风险边际）或落后盘口超过步长且已过冷却期 -> 撤单重挂
            if lp > opp.fair_prob - MIN_NET_EDGE_PASSIVE:
                should_cancel = True
                cancel_reason = "above_fair_cap"
            elif (opp.passive_price - lp) >= (reprice_step - 1e-9) and (now_ts - last_rp) >= REPRICE_COOLDOWN_SEC:
                should_cancel = True
                cancel_reason = "reprice_chase_bid"
            elif lp >= opp.best_ask and opp.best_ask < ULTRA_SAFE_CROSS_PRICE:
                should_cancel = True
                cancel_reason = "would_cross_ask"

        if should_cancel and oid:
            actions.append(PlannedAction(kind="CANCEL", symbol=sym, reason=cancel_reason, order_id=oid))
            reprice_ts_map[sym] = now_ts
        else:
            kept_open_count += 1
            open_buy_orders_by_sym.setdefault(sym, []).append(o)
            res_usd = rem_qty * lp
            total_deployed += res_usd
            sym_exposure[sym] = sym_exposure.get(sym, 0.0) + res_usd
            if opp:
                event_exposure[opp.slug] = event_exposure.get(opp.slug, 0.0) + res_usd
                cluster_exposure[opp.theme] = cluster_exposure.get(opp.theme, 0.0) + res_usd

    # 4. 策略 C1：双边无风险套利优先（不受方向性风险约束，仍受单事件 <=8% 和单笔 <=18% 约束）
    arbs = detect_dual_leg_arbs(markets, now_ts)
    max_deploy_usd = equity * (DEFEND_DEPLOY_FRAC if regime == "DEFEND_LEAD" else MAX_TOTAL_DEPLOY_FRAC)
    avail_cash = max(0.0, cash - equity * 0.03)
    for m, combined_cost, edge_arb in arbs:
        if kept_open_count + 2 > MAX_OPEN_ORDERS:
            break
        ev_room = equity * MAX_SINGLE_EVENT_FRAC - event_exposure.get(m.slug, 0.0)
        budget = min(ev_room, avail_cash, max_deploy_usd - total_deployed, equity * MAX_SINGLE_ORDER_FRAC)
        if budget < MIN_ORDER_NOTIONAL_USD * 2:
            continue
        arb_qty = min(budget / combined_cost, m.yes.ask_size, m.no.ask_size)
        if arb_qty < MIN_ORDER_QTY:
            continue
        actions.append(
            PlannedAction(
                kind="BUY_MARKET",
                symbol=m.yes.symbol,
                reason=f"dual_leg_arb_edge_{edge_arb:.4f}",
                qty=arb_qty,
                est_price=m.yes.best_ask or 0.5,
                theme=classify_theme(m.slug, m.question, m.event_slug),
                slug=m.slug,
            )
        )
        actions.append(
            PlannedAction(
                kind="BUY_MARKET",
                symbol=m.no.symbol,
                reason=f"dual_leg_arb_edge_{edge_arb:.4f}",
                qty=arb_qty,
                est_price=m.no.best_ask or 0.5,
                theme=classify_theme(m.slug, m.question, m.event_slug),
                slug=m.slug,
            )
        )
        spent = arb_qty * combined_cost
        event_exposure[m.slug] = event_exposure.get(m.slug, 0.0) + spent
        total_deployed += spent
        avail_cash -= spent
        kept_open_count += 2

    # 5. 策略 A + B + C2：按优先级分配剩余额度，严格执行单事件 <=8%、主题 <=15%、单笔 <=18% 硬上限
    need_fast_compliance_fills = window_fills < MIN_FILLS_TARGET
    for opp in opportunities:
        if kept_open_count >= MAX_OPEN_ORDERS:
            break
        if avail_cash < MIN_ORDER_NOTIONAL_USD or total_deployed >= max_deploy_usd - MIN_ORDER_NOTIONAL_USD:
            break

        # 若该合约已有未撤买单，避免重复叠单；检查是否需要“防踏空超时轻跨”且严禁同价位撤单重挂
        existing_open = open_buy_orders_by_sym.get(opp.symbol, [])
        if existing_open:
            first_q = first_quoted_map.get(opp.symbol, now_ts)
            waited = now_ts - first_q
            cur_max_lp = max(float(o.get("limit_price") or 0.0) for o in existing_open)
            q_ask = quantize_price(opp.best_ask, opp.price_increment, round_up=True)
            q_ask_f = float(q_ask)
            taker_f = taker_fee_per_share(q_ask_f)
            net_cross_edge = opp.fair_prob - q_ask_f - taker_f

            # 条件 1：极安全短债等待超时或凑合规成交（必须严格抬价 q_ask > cur_max_lp，杜绝同价位循环撤挂！）
            allow_bond_cross = (
                opp.best_ask >= ULTRA_SAFE_CROSS_PRICE
                and net_cross_edge >= 0.0008
                and q_ask_f > cur_max_lp + 1e-9
                and (waited >= ULTRA_SAFE_WAIT_SEC or need_fast_compliance_fills)
            )
            # 条件 2：高净边际 Alpha 合约贴问价排队超 8 分钟仍几乎未成 -> 切片轻跨一档防踏空/逆向选择
            allow_alpha_cross = (
                opp.risk_tier in ("alpha", "quant_crypto")
                and waited >= ALPHA_CROSS_WAIT_SEC
                and (opp.best_ask - opp.best_bid) <= ALPHA_CROSS_MAX_SPREAD + 1e-9
                and net_cross_edge >= ALPHA_CROSS_MIN_NET_EDGE
                and net_cross_edge >= 2.5 * taker_f
                and q_ask_f > cur_max_lp + 1e-9
                and (now_ts - reprice_ts_map.get(opp.symbol, 0.0)) >= REPRICE_COOLDOWN_SEC
            )
            if allow_bond_cross or allow_alpha_cross:
                rem_total = sum(max(0.0, float(o.get("qty") or 0) - float(o.get("filled_qty") or 0)) for o in existing_open)
                for o in existing_open:
                    if o.get("id"):
                        actions.append(PlannedAction(kind="CANCEL", symbol=opp.symbol, reason="upgrade_smart_cross", order_id=str(o["id"])))
                if rem_total >= MIN_ORDER_QTY:
                    cap_qty = (equity * MAX_SINGLE_ORDER_FRAC) / q_ask_f
                    fill_qty = min(rem_total, cap_qty)
                    actions.append(
                        PlannedAction(
                            kind="BUY_LIMIT",
                            symbol=opp.symbol,
                            reason="alpha_timeout_smart_cross" if allow_alpha_cross else "ultra_safe_low_fee_cross",
                            qty=fill_qty,
                            limit_price=q_ask,
                            est_price=q_ask_f,
                            theme=opp.theme,
                            slug=opp.slug,
                        )
                    )
                    first_quoted_map[opp.symbol] = now_ts
                    reprice_ts_map[opp.symbol] = now_ts
            continue

        # 精确三重硬风控约束核算
        single_event_cap_usd = equity * min(opp.target_frac, MAX_SINGLE_EVENT_FRAC)
        cluster_cap_usd = equity * MAX_CLUSTER_FRAC
        event_room = single_event_cap_usd - event_exposure.get(opp.slug, 0.0)
        cluster_room = cluster_cap_usd - cluster_exposure.get(opp.theme, 0.0)
        total_room = max_deploy_usd - total_deployed
        order_cap = equity * MAX_SINGLE_ORDER_FRAC

        alloc_usd = min(event_room, cluster_room, total_room, avail_cash, order_cap)
        if alloc_usd < MIN_ORDER_NOTIONAL_USD:
            continue

        # 优先零手续费被动限价买单（strictly < best_ask）
        use_ultra_safe_cross = (
            need_fast_compliance_fills
            and opp.best_ask >= ULTRA_SAFE_CROSS_PRICE
            and taker_fee_rate_of_notional(opp.best_ask) <= 0.0006
            and (opp.fair_prob - opp.best_ask - taker_fee_per_share(opp.best_ask)) >= 0.0008
            and (opp.best_ask - opp.best_bid) <= 0.002
        )
        if use_ultra_safe_cross:
            lp_str = quantize_price(opp.best_ask, opp.price_increment, round_up=True)
            entry_px = float(lp_str)
            # 对极安全债券若凑合规笔数，拆成合适单笔，但仍全额受 8% 事件/15% 集群约束
            qty = alloc_usd / entry_px
            reason = f"{opp.source}_compliance_bond_cross"
        else:
            entry_px = opp.passive_price
            lp_str = passive_buy_price(opp.best_bid, opp.best_ask, opp.price_increment, max_price=opp.fair_prob - MIN_NET_EDGE_PASSIVE)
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
        avail_cash -= alloc_usd
        kept_open_count += 1

    return actions
