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
MM_STOP_LOSS_DROP_FRAC = 0.06     # 做市库存跌超 6% 触发止损
STOP_LOSS_CONFIRM_TICKS = 2       # 防薄盘口毛刺：连续 2 个周期确认才触发止损
DAILY_DD_FREEZE_FRAC = -0.025     # 当日浮亏达 -2.5% 冻结新增中风险仓位
FINAL_LOCK_SEC = 600              # 截稿前 10 分钟清空未成交挂单并锁仓合规
REPRICE_COOLDOWN_SEC = 90         # 单合约挂单改价冷却，防止刷单
ULTRA_SAFE_CROSS_PRICE = 0.990    # 极高确定性短债微跨门槛
ULTRA_SAFE_WAIT_SEC = 900         # 极高确定性短债超时阈值
ALPHA_CROSS_WAIT_SEC = 360        # 核心 Alpha 合约贴问价排队 6 分钟未成则轻跨一档防踏空
ALPHA_CROSS_MIN_NET_EDGE = 0.015  # 超时轻跨最低扣费后净优势 (1.5%)
ALPHA_CROSS_MAX_SPREAD = 0.015    # 超时轻跨最大点差
LEGACY_CUBA_PASSIVE_WAIT_SEC = 900  # A号清古巴旧仓：先零费挂卖 15 分钟，未成再市价清零
LEGACY_BOND_PASSIVE_WAIT_SEC = 900  # A号清 0.990+ 死债：先零费挂卖 15 分钟，未成且亏<=2跳直接解锁现金
UTC_SPLIT_GUARD_MIN = 15          # UTC 00:00 切段前 15 分钟若当日大赚 >= +2% 暂缓新开仓

# 零费被动做市（Spread Capture）精选高流动独立白名单（与伊朗/古巴/AI核心主题100%零相关）
MM_WHITELIST: dict[str, str] = {
    "will-the-fed-increase-interest-rates-by-25-bps-after-the-january-2027-meeting-20260729233815506": "YES",
    "will-satoshi-move-any-bitcoin-by-june-30-2027": "NO",
    "will-jean-luc-mlenchon-win-the-2027-french-presidential-election": "NO",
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


# 轨道 A（主号 cedarbrook-desk）：零古巴风险 + AI(25%-45%) + 伊朗(50%) + 零费做市/Wave-2(8%)
# 若古巴突发黑天鹅前 5 全爆仓，本号零伤直接夺冠；OpenAI 轮换下架时自动由 Google NO 顶满 25% 承接 AI 仓位
PROFILE_ALPHA_NO_CUBA = StrategyProfile(
    name="alpha_no_cuba",
    max_single_event_frac=0.25,
    max_cluster_frac=0.52,
    max_total_deploy_frac=0.96,
    excluded_themes=frozenset({"CUBA"}),
    mm_budget_frac=0.08,
    recycle_legacy=True,
    anchors={
        # AI 榜单集群（45%上限）：LMArena GPT-6.3 Astra 领先 +23~30 Elo，12/31 17:00Z 率先结算
        "will-openai-have-the-best-ai-model-at-the-end-of-december-2026": AnchorSpec("YES", 0.955, 0.25, 1, "alpha"),
        "will-google-have-the-best-ai-model-at-the-end-of-december-2026": AnchorSpec("NO", 0.968, 0.25, 2, "alpha"),
        # 伊朗停火集群（52%上限）：Dec 28 明日率先结算释放现金，Dec 31 20:29Z 全部落袋进入 48h Wave-2
        "us-x-iran-effective-ceasefire-continues-through-december-31-20261130": AnchorSpec("YES", 0.925, 0.25, 3, "alpha"),
        "israel-x-iran-ceasefire-continues-through-december-31-415": AnchorSpec("YES", 0.968, 0.20, 4, "alpha"),
        "israel-x-iran-ceasefire-continues-through-december-28": AnchorSpec("YES", 0.986, 0.07, 5, "alpha"),
    },
)

# 轨道 B（冲锋二号 alderline-desk）：三核不相关重仓（伊朗35% + 古巴32% + AI25%）+ 零费做市(8%) + 54h Wave-2 复利
# OpenAI 轮换下架时自动由 Google NO 承接 25% AI 仓位（AI 集群封顶 36%），消除资金闲置
PROFILE_ALPHA_TRI_CORE = StrategyProfile(
    name="alpha_tri_core",
    max_single_event_frac=0.25,
    max_cluster_frac=0.36,
    max_total_deploy_frac=0.96,
    excluded_themes=frozenset(),
    mm_budget_frac=0.08,
    recycle_legacy=False,
    anchors={
        "us-x-iran-effective-ceasefire-continues-through-december-31-20261130": AnchorSpec("YES", 0.925, 0.25, 1, "alpha"),
        "us-strike-on-cuba-by-december-31": AnchorSpec("NO", 0.915, 0.25, 2, "alpha"),
        "will-openai-have-the-best-ai-model-at-the-end-of-december-2026": AnchorSpec("YES", 0.955, 0.25, 3, "alpha"),
        "will-google-have-the-best-ai-model-at-the-end-of-december-2026": AnchorSpec("NO", 0.968, 0.25, 4, "alpha"),
        "israel-x-iran-ceasefire-continues-through-december-31-415": AnchorSpec("YES", 0.968, 0.11, 5, "alpha"),
        "miguel-daz-canel-out-as-leader-of-cuba-by-december-31-113-682": AnchorSpec("NO", 0.960, 0.07, 6, "alpha"),
    },
)

PROFILES: dict[str, StrategyProfile] = {
    "alpha_no_cuba": PROFILE_ALPHA_NO_CUBA,
    "alpha_tri_core": PROFILE_ALPHA_TRI_CORE,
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
