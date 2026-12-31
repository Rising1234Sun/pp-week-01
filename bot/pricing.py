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


@dataclass(frozen=True)
class OrnnAvgContractSpec:
    gpu: str            # "H200" | "B200" | "H100"
    year: int           # 2026
    month: int          # 12
    threshold: float    # 5.50
    direction: str      # "above" | "below"


ORNN_AVG_RE = re.compile(
    r"average\s+ornn\s+(h200|b200|h100)\s+rental\s+price\s+in\s+"
    r"(january|february|march|april|may|june|july|august|september|october|november|december)\s+"
    r"(20\d{2})\s+be\s+(above|below)\s+\$\s*([0-9]+(?:\.[0-9]+)?)",
    re.IGNORECASE,
)

MONTH_MAP = {
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
    "july": 7, "august": 8, "september": 9, "october": 10, "november": 11, "december": 12,
}


def parse_ornn_avg_contract(question: str) -> OrnnAvgContractSpec | None:
    """解析 Ornn GPU 月均租金指数合约（如 H200 December 2026 above $5.50）。"""
    m = ORNN_AVG_RE.search(question)
    if not m:
        return None
    return OrnnAvgContractSpec(
        gpu=m.group(1).upper(),
        month=MONTH_MAP[m.group(2).lower()],
        year=int(m.group(3)),
        direction=m.group(4).lower(),
        threshold=float(m.group(5)),
    )


def _days_in_month(year: int, month: int) -> int:
    if month == 12:
        return 31
    if month in (4, 6, 9, 11):
        return 30
    if month == 2:
        return 29 if (year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)) else 28
    return 31


def fair_yes_prob_ornn_monthly_avg(
    spec: OrnnAvgContractSpec,
    settled_daily_values: list[float],
) -> float | None:
    """基于 Ornn 官方已结算日度序列与随机游走和精确闭式分布计算月均高于/低于阈值的理论胜率。"""
    if len(settled_daily_values) < 10:
        return None
    total_days = _days_in_month(spec.year, spec.month)
    n = len(settled_daily_values)
    s_n = sum(settled_daily_values)
    rem = total_days - n
    # 结算规则按四舍五入至美分后严格大于 threshold（即均值 >= threshold + 0.005）
    req_sum_above = total_days * (spec.threshold + 0.005)
    if rem <= 0:
        is_above = round(s_n / total_days, 2) > spec.threshold
        p_above = 0.9995 if is_above else 0.0005
        return p_above if spec.direction == "above" else (1.0 - p_above)

    diffs = [settled_daily_values[i] - settled_daily_values[i - 1] for i in range(1, n)]
    emp_std = math.sqrt(sum(d * d for d in diffs) / max(1, len(diffs)))
    # 保守零漂移 + 1.10x 厚尾波动率缓冲，严防高估胜率
    sigma_eff = max(0.22, emp_std * 1.10)
    last_val = settled_daily_values[-1]
    mean_rem = rem * last_val
    # 精确解析方差：Var(sum_{k=1..m} X_{n+k}) = sigma^2 * m(m+1)(2m+1)/6
    sum_sq = rem * (rem + 1) * (2 * rem + 1) / 6.0
    sd_rem = sigma_eff * math.sqrt(sum_sq)
    z = (req_sum_above - s_n - mean_rem) / max(1e-9, sd_rem)
    p_above = max(0.0005, min(0.9995, 1.0 - norm_cdf(z)))
    return p_above if spec.direction == "above" else (1.0 - p_above)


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

    is_single_close_digital = (
        ("closing at" in d_lower)
        or ('final "close" price' in d_lower)
        or ("final close price" in d_lower)
    )
    is_barrier = (
        bool(BARRIER_RE.search(q_lower))
        or ("at any point" in d_lower)
        or ("any 1 minute candle" in d_lower)
        or (
            not is_single_close_digital
            and ("1 minute candle" in d_lower)
            and any(k in d_lower for k in ('"h"', '"l"', "high price", "low price", "reaches", "dips"))
        )
    )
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
    """综合已实现波动率与期权隐含波动率，加入厚尾保守系数计算 YES 理论概率（偏高波上界，用于 NO 侧保守评估）。"""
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


def fair_side_prob_crypto(
    spec: CryptoContractSpec,
    side: str,
    spot: float,
    t_years: float,
    realized_vol: float,
    implied_vol: float | None = None,
) -> float:
    """双边保守概率下界：买 YES（做多波动率）取低波下界，买 NO（做空波动率）取高波上界，杜绝高 RV 虚增 YES 伪优势。"""
    vols = [realized_vol]
    if implied_vol is not None and implied_vol > 0.05:
        vols.append(implied_vol)
    vol_hi = min(2.2, max(0.25, max(vols) * 1.12))
    vol_lo = min(2.2, max(0.20, min(vols) * 0.92))

    if spec.payoff_type == "barrier":
        if (spec.direction == "down" and spot <= spec.strike) or (spec.direction == "up" and spot >= spec.strike):
            return 1.0 if side == "YES" else 0.0
        p_yes_lo = max(0.0005, min(0.9995, gbm_barrier_touch_prob(spot, spec.strike, t_years, vol_lo)))
        p_yes_hi = max(0.0005, min(0.9995, gbm_barrier_touch_prob(spot, spec.strike, t_years, vol_hi)))
        return p_yes_lo if side == "YES" else (1.0 - p_yes_hi)

    p_lo = max(0.0005, min(0.9995, bs_digital_prob(spot, spec.strike, t_years, vol_lo, spec.direction)))
    p_hi = max(0.0005, min(0.9995, bs_digital_prob(spot, spec.strike, t_years, vol_hi, spec.direction)))
    if side == "YES":
        return min(p_lo, p_hi)
    return min(1.0 - p_lo, 1.0 - p_hi)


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
    """计算紧贴问价下方（best_ask - 1 tick）的零手续费被动限价买单价格，最大化成交率且杜绝踏空。"""
    d_tick = Decimal(str(tick))
    d_bid = Decimal(str(best_bid))
    d_ask = Decimal(str(best_ask))
    d_max = Decimal(str(max_price))
    # 若市场买一价已高于我方合理买价上限，直接放弃，不挂无成交希望的远端死单
    if d_max < d_bid:
        return None
    # 紧贴 best_ask 下方 1 tick 抢占全盘买一最优先队列（仍严格 < best_ask 享 0% Maker 手续费）
    strict_cap = min(d_ask - d_tick, d_max)
    candidate = max(d_bid, strict_cap) if strict_cap >= d_bid else strict_cap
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
