"""定量定价模块：加密货币障碍/数字期权定价、费率模型、盘口取整与凯利仓位。"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_DOWN, ROUND_UP
import math
import re

from .config import TAKER_FEE_COEFF

# 解析加密货币价格门槛合约（如 "Will Bitcoin dip to $35,000 by December 31, 2026?"）
ASSET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("BTC", re.compile(r"\b(bitcoin|btc)\b", re.IGNORECASE)),
    ("ETH", re.compile(r"\b(ethereum|eth)\b", re.IGNORECASE)),
    ("SOL", re.compile(r"\b(solana|sol)\b", re.IGNORECASE)),
    ("XRP", re.compile(r"\b(xrp|ripple)\b", re.IGNORECASE)),
]

STRIKE_RE = re.compile(r"\$\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*([kKmM])?")
DIP_RE = re.compile(r"\b(dip\s+to|drop\s+to|fall\s+to|below|under|hit\s+or\s+fall)\b", re.IGNORECASE)
REACH_RE = re.compile(r"\b(reach|hit|surge\s+to|rise\s+to|above|over|exceed)\b", re.IGNORECASE)
BARRIER_RE = re.compile(r"\b(dip\s+to|drop\s+to|fall\s+to|reach|hit|touch)\b", re.IGNORECASE)


@dataclass(frozen=True)
class CryptoContractSpec:
    asset: str          # "BTC" | "ETH" | "SOL" | "XRP"
    strike: float       # 目标行权/障碍价格（USD）
    direction: str      # "down" | "up"
    payoff_type: str    # "barrier"（触及即YES）| "digital"（到期高于/低于即YES）


def parse_crypto_contract(question: str, description: str = "") -> CryptoContractSpec | None:
    """从合约标题与结算规则中提取加密货币资产、价格门槛与障碍/数字期权结构。"""
    asset = None
    for code, pat in ASSET_PATTERNS:
        if pat.search(question):
            asset = code
            break
    if not asset:
        return None

    m = STRIKE_RE.search(question)
    if not m:
        return None
    raw_num = float(m.group(1).replace(",", ""))
    suffix = (m.group(2) or "").lower()
    if suffix == "k":
        raw_num *= 1_000.0
    elif suffix == "m":
        raw_num *= 1_000_000.0
    if raw_num <= 0.0:
        return None

    q_lower = question.lower()
    d_lower = description.lower()
    if DIP_RE.search(q_lower):
        direction = "down"
    elif REACH_RE.search(q_lower):
        direction = "up"
    else:
        return None

    is_barrier = bool(BARRIER_RE.search(q_lower)) or ("1 minute candle" in d_lower) or ("at any point" in d_lower)
    payoff_type = "barrier" if is_barrier else "digital"
    return CryptoContractSpec(asset=asset, strike=raw_num, direction=direction, payoff_type=payoff_type)


def norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def gbm_barrier_touch_prob(spot: float, barrier: float, t_years: float, sigma: float, drift: float = 0.0) -> float:
    """几何布朗运动首次触及障碍概率（精确反射原理公式）。"""
    if spot <= 0.0 or barrier <= 0.0:
        return 0.5
    if t_years <= 0.0:
        return 0.0
    sigma = max(0.05, sigma)
    mu = drift - 0.5 * sigma * sigma
    st = sigma * math.sqrt(t_years)
    if barrier < spot:
        # 下行障碍：P(min_{0<=s<=T} S_s <= barrier)
        b = math.log(barrier / spot)  # < 0
        term1 = norm_cdf((b - mu * t_years) / st)
        expo = max(-700.0, min(700.0, 2.0 * mu * b / (sigma * sigma)))
        term2 = math.exp(expo) * norm_cdf((b + mu * t_years) / st)
        return max(0.0, min(1.0, term1 + term2))
    if barrier > spot:
        # 上行障碍：P(max_{0<=s<=T} S_s >= barrier)
        b = math.log(barrier / spot)  # > 0
        term1 = norm_cdf((-b + mu * t_years) / st)
        expo = max(-700.0, min(700.0, 2.0 * mu * b / (sigma * sigma)))
        term2 = math.exp(expo) * norm_cdf((-b - mu * t_years) / st)
        return max(0.0, min(1.0, term1 + term2))
    return 1.0


def bs_digital_prob(spot: float, strike: float, t_years: float, sigma: float, direction: str, drift: float = 0.0) -> float:
    """Black-Scholes 欧式二元数字期权到期概率。"""
    if spot <= 0.0 or strike <= 0.0:
        return 0.5
    if t_years <= 0.0:
        return (1.0 if spot <= strike else 0.0) if direction == "down" else (1.0 if spot >= strike else 0.0)
    sigma = max(0.05, sigma)
    st = sigma * math.sqrt(t_years)
    d2 = (math.log(spot / strike) + (drift - 0.5 * sigma * sigma) * t_years) / st
    p_up = norm_cdf(d2)
    return max(0.0, min(1.0, 1.0 - p_up if direction == "down" else p_up))


def fair_yes_prob_crypto(
    spec: CryptoContractSpec,
    spot: float,
    t_years: float,
    realized_vol: float,
    implied_vol: float | None = None,
) -> float:
    """综合已实现波动率与期权隐含波动率，加入厚尾保守系数计算 YES 理论概率。"""
    base_vol = realized_vol
    if implied_vol is not None and implied_vol > 0.05:
        base_vol = max(realized_vol, implied_vol)
    # 加密货币存在跳跃厚尾，对障碍/极端行权价加 12% 保守波动率缓冲
    eff_vol = min(2.2, max(0.25, base_vol * 1.12))

    if spec.payoff_type == "barrier":
        if spec.direction == "down" and spot <= spec.strike:
            return 1.0
        if spec.direction == "up" and spot >= spec.strike:
            return 1.0
        p = gbm_barrier_touch_prob(spot, spec.strike, t_years, eff_vol)
        # 叠加极小尾部跳跃下限，避免过度自信
        return max(0.0005, min(0.9995, p))
    return max(0.0005, min(0.9995, bs_digital_prob(spot, spec.strike, t_years, eff_vol, spec.direction)))


def taker_fee_per_share(price: float) -> float:
    """predicted.gg 预测市场实测吃单手续费：0.05 * p * (1 - p) 每份。"""
    p = max(0.0, min(1.0, price))
    return TAKER_FEE_COEFF * p * (1.0 - p)


def taker_fee_rate_of_notional(price: float) -> float:
    """吃单费占名义投入金额比例：0.05 * (1 - p)。"""
    p = max(0.001, min(0.999, price))
    return TAKER_FEE_COEFF * (1.0 - p)


def quantize_price(price: float, tick: str | float, round_up: bool = False) -> str:
    """按合约 price_increment 精确量化价格，返回无科学计数法的十进制字符串。"""
    d_tick = Decimal(str(tick))
    d_px = Decimal(str(price))
    rounding = ROUND_UP if round_up else ROUND_DOWN
    q = (d_px / d_tick).to_integral_value(rounding=rounding) * d_tick
    # 严格限制在 (0, 1) 合法开区间内
    lo = d_tick
    hi = Decimal("1") - d_tick
    if q < lo:
        q = lo
    if q > hi:
        q = hi
    return format(q.normalize(), "f")


def passive_buy_price(best_bid: float, best_ask: float, tick: str | float, max_price: float) -> str | None:
    """计算严格低于 best_ask 且不低于 best_bid 的零手续费被动限价买单价格。"""
    d_tick = Decimal(str(tick))
    d_bid = Decimal(str(best_bid))
    d_ask = Decimal(str(best_ask))
    d_max = Decimal(str(max_price))
    # 若市场买一价已高于我方合理买价上限，直接放弃，不挂无成交希望的远端死单
    if d_max < d_bid:
        return None
    # 若点差 >= 2 tick，优先挂 best_bid + 1 tick 抢占队列第一档；否则挂 best_bid
    candidate = d_bid + d_tick if (d_ask - d_bid) >= (d_tick * 2) else d_bid
    # 绝不能 >= best_ask（否则变吃单扣 5%*p*(1-p) 手续费）
    strict_cap = min(d_ask - d_tick, d_max)
    if candidate > strict_cap:
        candidate = strict_cap
    q = (candidate / d_tick).to_integral_value(rounding=ROUND_DOWN) * d_tick
    if q < d_bid or q < d_tick or q >= d_ask or q > d_max:
        return None
    return format(q.normalize(), "f")


def passive_sell_price(best_bid: float, best_ask: float, tick: str | float, min_price: float) -> str | None:
    """计算严格高于 best_bid 的零手续费被动限价卖单价格。"""
    d_tick = Decimal(str(tick))
    d_bid = Decimal(str(best_bid))
    d_ask = Decimal(str(best_ask))
    d_min = Decimal(str(min_price))
    candidate = d_ask - d_tick if (d_ask - d_bid) >= (d_tick * 2) else d_ask
    strict_floor = max(d_bid + d_tick, d_min)
    if candidate < strict_floor:
        candidate = strict_floor
    q = (candidate / d_tick).to_integral_value(rounding=ROUND_UP) * d_tick
    if q > (Decimal("1") - d_tick) or q <= d_bid or q < d_min:
        return None
    return format(q.normalize(), "f")


def fractional_kelly_binary(fair_prob: float, entry_price: float, fraction: float = 0.25) -> float:
    """二元合约分数凯利仓位比例：f* = fraction * (p - c) / (1 - c)。"""
    if entry_price <= 0.0 or entry_price >= 1.0:
        return 0.0
    edge = fair_prob - entry_price
    if edge <= 0.0:
        return 0.0
    full_kelly = edge / (1.0 - entry_price)
    return max(0.0, min(1.0, fraction * full_kelly))


def compute_mppm(daily_returns: list[float], daily_rfs: list[float], gamma: float = 10.0) -> float:
    """按官方公式计算年化 MPPM(gamma=10)。"""
    if not daily_returns or len(daily_returns) != len(daily_rfs):
        return 0.0
    terms = []
    for r, rf in zip(daily_returns, daily_rfs):
        if 1.0 + r <= 0.0:
            return -100.0
        terms.append(((1.0 + r) / (1.0 + rf)) ** (1.0 - gamma))
    avg = sum(terms) / len(terms)
    val = (365.0 / (1.0 - gamma)) * math.log(avg)
    return max(-100.0, val)
