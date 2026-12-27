"""V3 双轨冲前三策略配置：支持零古巴防黑天鹅主号(alpha_no_cuba)与三核进攻冲锋号(alpha_tri_core)。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

COMPETITION_SLUG = "predicted-predictions-week-01"
WINDOW_START = datetime(2026, 12, 26, 23, 47, 0, tzinfo=timezone.utc)
WINDOW_END = datetime(2027, 1, 2, 23, 47, 0, tzinfo=timezone.utc)
WAVE2_START_TS = datetime(2027, 1, 1, 6, 0, 0, tzinfo=timezone.utc).timestamp()

# 平台与合规常量
ASSET_CLASS = "prediction"
TIME_IN_FORCE = "gtc"
TAKER_FEE_COEFF = 0.05  # 实测吃单费 = 0.05 * qty * p * (1 - p)；被动挂单 0 手续费
DAILY_RF_RATE = 0.000116

# 通用执行硬红线（无论何种风格均严守）
MAX_SINGLE_ORDER_FRAC = 0.18      # 单笔下单严格 <= 18% 权益（远低于平台 25% size_cap）
DEFEND_DEPLOY_FRAC = 0.45         # 稳居领跑防守态仓位上限
MIN_ORDER_QTY = 5.0               # 平台最小下单份数
MIN_ORDER_NOTIONAL_USD = 25.0     # 过滤极小碎单
MAX_OPEN_ORDERS = 60              # 远低于平台 200 未结委托上限
MIN_FILLS_TARGET = 15             # 合规成交目标（高于 >=10 门禁）
MIN_TAGGED_SHARE_TARGET = 0.95    # 合规标签占比目标（高于 >=80% 门禁）

# 默认保守兼容常量（供基础测试及回退引用）
MAX_SINGLE_EVENT_FRAC = 0.25
MAX_CLUSTER_FRAC = 0.45
MAX_TOTAL_DEPLOY_FRAC = 0.96

# 盘口质量与异常熔断红线
MAX_ENTRY_SPREAD = 0.035          # 拒绝宽点差枯竭盘口
MAX_24H_SHOCK_ABS = 0.20          # 单日涨跌幅超 20% 视为异动/争议熔断
MIN_24H_VOLUME_USD = 15_000.0     # 最低 24h 成交量
MIN_NET_EDGE_PASSIVE = 0.0020     # 被动挂单最低净边际 (20 bps)
MIN_ANN_YIELD_CARRY = 0.15        # 最低年化收益率 15%

# 双边无风险套利门槛（含双边吃单费后仍稳赚）
ARB_MAX_COMBINED_COST = 0.992

# 止盈轮动、止损保护与零费被动做市参数
EARLY_TAKE_PROFIT_BID = 0.988     # 中风险核心持仓提前收敛至 0.988+ 时被动止盈轮动
EARLY_TP_MIN_CAPTURE = 0.86       # 至少兑现 86% 初始理论收益
STOP_LOSS_DROP_FRAC = 0.12        # 核心持仓相对 avg_cost 跌超 12% 触发止损
MM_STOP_LOSS_DROP_FRAC = 0.05     # 做市库存跌超 5% 触发硬止损（严控 γ=10 日回撤）
MM_ADVERSE_BREAKEVEN_FRAC = 0.03  # 做市库存浮亏达 3% 时卖单降至保本被动离场
STOP_LOSS_CONFIRM_TICKS = 2       # 防薄盘口毛刺：连续 2 个周期确认才触发止损
DAILY_DD_FREEZE_FRAC = -0.025     # 当日浮亏达 -2.5% 冻结新增中风险仓位
FINAL_LOCK_SEC = 600              # 截稿前 10 分钟清空未成交挂单并锁仓合规
REPRICE_COOLDOWN_SEC = 45         # 单合约挂单改价冷却（45s 紧跟盘口同时防止刷单）
ULTRA_SAFE_CROSS_PRICE = 0.990    # 极高确定性短债微跨门槛
ULTRA_SAFE_WAIT_SEC = 900         # 极高确定性短债超时阈值
ALPHA_CROSS_WAIT_SEC = 360        # 非纯被动模式超时轻跨阈值
ALPHA_CROSS_MIN_NET_EDGE = 0.015  # 超时轻跨最低扣费后净优势 (1.5%)
ALPHA_CROSS_MAX_SPREAD = 0.006    # 仅允许窄点差（<=0.6¢）轻跨，彻底杜绝宽点差自损
LEGACY_CUBA_PASSIVE_WAIT_SEC = 900  # A号清古巴旧仓：先零费挂卖 15 分钟，未成再市价清零
LEGACY_BOND_PASSIVE_WAIT_SEC = 900  # A号清 0.990+ 死债：先零费挂卖 15 分钟，未成且亏<=2跳直接解锁现金
UTC_SPLIT_GUARD_MIN = 15          # UTC 00:00 切段前 15 分钟若当日大赚 >= +2% 暂缓新开仓

# 零费被动双边做市（Spread Harvester）精选高流动低方差白名单（含 0.001 高频换手标与 0.01 宽点差标）
# 注：含 CUBA 主题标会在零古巴轨道(Desk A)自动被 excluded_themes 过滤
MM_WHITELIST: dict[str, str] = {
    "will-the-us-invade-cuba-in-2026": "NO",
    "miguel-daz-canel-out-as-leader-of-cuba-by-december-31-113-682": "NO",
    "will-the-fed-increase-interest-rates-by-25-bps-after-the-january-2027-meeting-20260729233815506": "YES",
    "will-there-be-no-change-in-fed-interest-rates-after-the-january-2027-meeting-20260729233815505": "NO",
    "will-satoshi-move-any-bitcoin-by-june-30-2027": "NO",
    "will-jean-luc-mlenchon-win-the-2027-french-presidential-election": "NO",
    "israel-x-iran-ceasefire-continues-through-january-31-2027": "YES",
}

# 经核查存在结算规则争议、主观裁决或高方差赌博风险的硬排除清单
TOXIC_SLUGS: frozenset[str] = frozenset({
    "will-ai-chip-export-licensing-become-law-this-year",
    "will-export-control-chip-security-become-law-this-year",
    "will-4-jensen-huang-affairs-be-reported-by-december-31",
    "houthis-capture-taiz-city-by-december-31",
    "will-nicols-maduro-be-the-leader-of-venezuela-end-of-2026",
})


@dataclass(frozen=True)
class AnchorSpec:
    side: str          # "YES" or "NO"
    fair_prob: float   # 外部信息核验后的保守真实胜率
    target_frac: float # 目标权益占比（受当前 Profile 单事件/主题硬上限约束）
    priority: int      # 优先级（越小越优先）
    risk_tier: str     # "alpha" | "bond"


@dataclass(frozen=True)
class StrategyProfile:
    name: str
    max_single_event_frac: float
    max_cluster_frac: float
    max_total_deploy_frac: float
    excluded_themes: frozenset[str]
    anchors: dict[str, AnchorSpec]
    mm_budget_frac: float
    recycle_legacy: bool
    passive_only: bool = True
    mm_per_symbol_frac: float = 0.08
    mm_cluster_cap_frac: float = 0.14


# 轨道 A（主号 cedarbrook-desk）：零古巴风险 + AI/伊朗主线 + 22% 零费做市激活闲置现金 + Wave-2
PROFILE_ALPHA_NO_CUBA = StrategyProfile(
    name="alpha_no_cuba",
    max_single_event_frac=0.25,
    max_cluster_frac=0.52,
    max_total_deploy_frac=0.96,
    excluded_themes=frozenset({"CUBA"}),
    mm_budget_frac=0.22,
    recycle_legacy=True,
    passive_only=True,
    mm_per_symbol_frac=0.06,
    mm_cluster_cap_frac=0.10,
    anchors={
        "will-openai-have-the-best-ai-model-at-the-end-of-december-2026": AnchorSpec("YES", 0.955, 0.25, 1, "alpha"),
        "will-google-have-the-best-ai-model-at-the-end-of-december-2026": AnchorSpec("NO", 0.968, 0.25, 2, "alpha"),
        "us-x-iran-effective-ceasefire-continues-through-december-31-20261130": AnchorSpec("YES", 0.925, 0.25, 3, "alpha"),
        "israel-x-iran-ceasefire-continues-through-december-31-415": AnchorSpec("YES", 0.968, 0.20, 4, "alpha"),
        "israel-x-iran-ceasefire-continues-through-december-28": AnchorSpec("YES", 0.986, 0.07, 5, "alpha"),
    },
)

# 轨道 B（二号 alderline-desk）：三核持有 + 14% 零费做市激活闲置现金 + Wave-2
PROFILE_ALPHA_TRI_CORE = StrategyProfile(
    name="alpha_tri_core",
    max_single_event_frac=0.25,
    max_cluster_frac=0.36,
    max_total_deploy_frac=0.96,
    excluded_themes=frozenset(),
    mm_budget_frac=0.14,
    recycle_legacy=False,
    passive_only=True,
    mm_per_symbol_frac=0.05,
    mm_cluster_cap_frac=0.08,
    anchors={
        "us-x-iran-effective-ceasefire-continues-through-december-31-20261130": AnchorSpec("YES", 0.925, 0.25, 1, "alpha"),
        "us-strike-on-cuba-by-december-31": AnchorSpec("NO", 0.915, 0.25, 2, "alpha"),
        "will-openai-have-the-best-ai-model-at-the-end-of-december-2026": AnchorSpec("YES", 0.955, 0.25, 3, "alpha"),
        "will-google-have-the-best-ai-model-at-the-end-of-december-2026": AnchorSpec("NO", 0.968, 0.25, 4, "alpha"),
        "israel-x-iran-ceasefire-continues-through-december-31-415": AnchorSpec("YES", 0.968, 0.11, 5, "alpha"),
        "miguel-daz-canel-out-as-leader-of-cuba-by-december-31-113-682": AnchorSpec("NO", 0.960, 0.07, 6, "alpha"),
    },
)

# 轨道 C（科学旗舰号 lindenline-desk）：纯 0% 吃单费 + 主动双边零费做市 + 客观预言机定量错价(Ornn/Crypto) + Carry/Wave-2
# 专为 γ=10 打造：消除首日吃单与点差浮亏，客观预言机错价单标最高 24%，非预言机核心锚点严控 <=14%
PROFILE_ALPHA_QUANT_MM = StrategyProfile(
    name="alpha_quant_mm",
    max_single_event_frac=0.24,
    max_cluster_frac=0.30,
    max_total_deploy_frac=0.96,
    excluded_themes=frozenset(),
    mm_budget_frac=0.44,
    recycle_legacy=False,
    passive_only=True,
    mm_per_symbol_frac=0.09,
    mm_cluster_cap_frac=0.14,
    anchors={
        "us-x-iran-effective-ceasefire-continues-through-december-31-20261130": AnchorSpec("YES", 0.925, 0.12, 2, "alpha"),
        "will-google-have-the-best-ai-model-at-the-end-of-december-2026": AnchorSpec("NO", 0.968, 0.14, 3, "alpha"),
        "will-openai-have-the-best-ai-model-at-the-end-of-december-2026": AnchorSpec("YES", 0.955, 0.10, 4, "alpha"),
        "israel-x-iran-ceasefire-continues-through-december-31-415": AnchorSpec("YES", 0.968, 0.08, 5, "alpha"),
        "israel-x-iran-ceasefire-continues-through-december-28": AnchorSpec("YES", 0.986, 0.06, 6, "alpha"),
    },
)

PROFILES: dict[str, StrategyProfile] = {
    "alpha_no_cuba": PROFILE_ALPHA_NO_CUBA,
    "alpha_tri_core": PROFILE_ALPHA_TRI_CORE,
    "alpha_quant_mm": PROFILE_ALPHA_QUANT_MM,
}

# 向后兼容默认锚点引用
RESEARCH_ANCHORS: dict[str, AnchorSpec] = PROFILE_ALPHA_NO_CUBA.anchors


def get_profile(name: str | None) -> StrategyProfile:
    key = (name or "alpha_no_cuba").strip().lower()
    if key not in PROFILES:
        raise ValueError(f"Unknown strategy profile: {key} (expected one of {sorted(PROFILES)})")
    return PROFILES[key]


def classify_theme(slug: str, question: str = "", event_slug: str = "") -> str:
    """将二元合约映射到相关性主题集群，用于主题集中度风控与反古巴隔离。"""
    text = f"{slug} {question} {event_slug}".lower()
    if any(k in text for k in ("cuba", "diaz-canel", "daz-canel", "havana")):
        return "CUBA"
    if any(k in text for k in ("iran", "hormuz", "tehran")):
        return "IRAN"
    if any(k in text for k in ("best-ai-model", "best ai model", "lmarena", "openai", "google-have-the-best-ai")):
        return "AI_LEADERBOARD"
    if any(k in text for k in ("ornn", "h200", "b200", "rental-price")):
        return "COMPUTE_ORNN"
    if any(k in text for k in ("bitcoin", "btc", "satoshi")):
        return "CRYPTO_BTC"
    if any(k in text for k in ("ethereum", "eth-")):
        return "CRYPTO_ETH"
    if any(k in text for k in ("solana", "sol-")):
        return "CRYPTO_SOL"
    if any(k in text for k in ("ukraine", "russia", "putin")):
        return "RUSSIA_UKRAINE"
    if any(k in text for k in ("hegseth", "trump-out", "presidential-nominee", "president-before")):
        return "US_POLITICS"
    if any(k in text for k in ("clarity-act", "chip-security", "export-licensing", "become-law")):
        return "US_LEGISLATION"
    if any(k in text for k in ("jensen-huang", "nvidia")):
        return "NVIDIA_JENSEN"
    if any(k in text for k in ("xi-jinping", "china")):
        return "CHINA"
    if any(k in text for k in ("maduro", "venezuela")):
        return "VENEZUELA"
    if any(k in text for k in ("houthi", "taiz", "yemen")):
        return "YEMEN"
    if any(k in text for k in ("fed-decision", "fed interest rates", "fomc")):
        return "FED_RATES"
    if any(k in text for k in ("french-presidential", "france")):
        return "FRANCE_ELECTION"
    if any(k in text for k in ("launch-a-token", "airdrop", "variational")):
        return "CRYPTO_TOKEN"
    if "jesus-christ" in text:
        return "MISC_TAIL"
    if any(k in text for k in ("real-madrid", "premier-league", "nba", "nfl", "nhl", "corners", "championship")):
        return "SPORTS"
    return f"EVT_{event_slug or slug}"[:36].upper()
