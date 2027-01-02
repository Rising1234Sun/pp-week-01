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
REPRICE_COOLDOWN_SEC = 90         # 单合约挂单改价冷却（90s 快速跟价同时保护共享 IP 60单/10分钟限频桶）
ULTRA_SAFE_CROSS_PRICE = 0.990    # 极高确定性短债微跨门槛
ULTRA_SAFE_WAIT_SEC = 900         # 极高确定性短债超时阈值
ALPHA_CROSS_WAIT_SEC = 120        # 非纯被动模式超时轻跨阈值（2分钟未成即轻跨防踏空）
ALPHA_CROSS_MIN_NET_EDGE = 0.015  # 超时轻跨最低扣费后净优势 (1.5%)
ALPHA_CROSS_MAX_SPREAD = 0.006    # 仅允许窄点差（<=0.6¢）轻跨，彻底杜绝宽点差自损
LEGACY_CUBA_PASSIVE_WAIT_SEC = 900  # A号清古巴旧仓：先零费挂卖 15 分钟，未成再市价清零
LEGACY_BOND_PASSIVE_WAIT_SEC = 900  # A号清 0.990+ 死债：先零费挂卖 15 分钟，未成且亏<=2跳直接解锁现金
UTC_SPLIT_GUARD_MIN = 15          # UTC 00:00 切段前 15 分钟若当日大赚 >= +2% 暂缓新开仓

# 零费被动双边做市（Spread Harvester）精选深盘口低方差白名单（已剔除薄盘口 VWAP 陷阱）
# 注：含 CUBA 主题标会在零古巴轨道自动被 excluded_themes 过滤；全部标的受 CLOB VWAP 深度硬上限约束
MM_WHITELIST: dict[str, str] = {
    "will-the-us-invade-cuba-in-2026": "NO",
    "miguel-daz-canel-out-as-leader-of-cuba-by-december-31-113-682": "NO",
    "will-the-fed-increase-interest-rates-by-25-bps-after-the-january-2027-meeting-20260729233815506": "YES",
    "will-there-be-no-change-in-fed-interest-rates-after-the-january-2027-meeting-20260729233815505": "NO",
    "will-china-invade-taiwan-by-december-31-2027": "NO",
    "will-china-invade-taiwan-by-june-30-2027": "NO",
    "will-manchester-united-be-relegated-from-premier-league-2026-27": "NO",
    "will-trump-veto-the-chip-export-bill": "NO",
    "will-john-mcentee-win-the-2028-us-presidential-election": "NO",
    "will-kamala-harris-win-the-2028-us-presidential-election": "NO",
    "will-franois-hollande-win-the-2027-french-presidential-election": "NO",
    "will-jean-luc-mlenchon-win-the-2027-french-presidential-election": "NO",
    "will-jon-ossoff-win-the-2028-us-presidential-election": "NO",
}

# 经核查存在结算规则争议、主观裁决、高方差赌博或极薄盘口风险的硬排除清单
TOXIC_SLUGS: frozenset[str] = frozenset({
    "will-ai-chip-export-licensing-become-law-this-year",
    "will-export-control-chip-security-become-law-this-year",
    "will-4-jensen-huang-affairs-be-reported-by-december-31",
    "houthis-capture-taiz-city-by-december-31",
    "will-nicols-maduro-be-the-leader-of-venezuela-end-of-2026",
    "will-sheikh-hasina-return-to-bangladesh-by-december-31",
})


@dataclass(frozen=True)
class AnchorSpec:
    side: str          # "YES" or "NO"
    fair_prob: float   # 外部信息核验后的保守真实胜率
    target_frac: float # 目标权益占比（受当前 Profile 单事件/主题硬上限约束）
    priority: int      # 优先级（越小越优先）
    risk_tier: str     # "alpha" | "bond" | "catalyst" | "convex"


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
    max_vwap_slip_alpha: float = 0.010
    max_vwap_slip_bond: float = 0.005
    allow_crypto_bond_filler: bool = False
    start_after_ts: float = 0.0
    allow_post_window_catalysts: bool = False
    max_entry_spread: float = MAX_ENTRY_SPREAD
    disable_quant_stop_on_anchors: bool = False
    wave2_min_mid: float = 0.86
    bypass_vwap_cap: bool = False
    dd_freeze_frac: float = DAILY_DD_FREEZE_FRAC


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

# 轨道 D（V6 深盘口 VWAP 免疫旗舰号 mapleline-desk）：
# 专为 predicted.gg 买盘清算 VWAP 估值与 γ=10 打造：硬锁单标 VWAP 滑点 <=1.0%(核心)/<=0.5%(债与MM)，杜绝任何薄盘口首日浮亏悬崖！
PROFILE_ALPHA_VWAP_CORE = StrategyProfile(
    name="alpha_vwap_core",
    max_single_event_frac=0.25,
    max_cluster_frac=0.58,
    max_total_deploy_frac=0.96,
    excluded_themes=frozenset(),
    mm_budget_frac=0.24,
    recycle_legacy=False,
    passive_only=True,
    mm_per_symbol_frac=0.08,
    mm_cluster_cap_frac=0.14,
    max_vwap_slip_alpha=0.010,
    max_vwap_slip_bond=0.005,
    allow_crypto_bond_filler=False,
    anchors={
        "us-strike-on-cuba-by-december-31": AnchorSpec("NO", 0.935, 0.25, 2, "alpha"),
        "will-the-us-invade-cuba-in-2026": AnchorSpec("NO", 0.968, 0.25, 3, "alpha"),
        "israel-x-iran-ceasefire-continues-through-december-31-415": AnchorSpec("YES", 0.968, 0.18, 4, "alpha"),
        "miguel-daz-canel-out-as-leader-of-cuba-by-december-31-113-682": AnchorSpec("NO", 0.968, 0.08, 5, "alpha"),
        "will-google-have-the-best-ai-model-at-the-end-of-december-2026": AnchorSpec("NO", 0.968, 0.14, 6, "alpha"),
        "will-openai-have-the-best-ai-model-at-the-end-of-december-2026": AnchorSpec("YES", 0.955, 0.14, 6, "alpha"),
        "us-x-iran-effective-ceasefire-continues-through-december-31-20261130": AnchorSpec("YES", 0.925, 0.12, 7, "alpha"),
    },
)

# 轨道 E（V9 零古巴 VWAP 免疫旗舰主号 spruceline-desk）：
# 0% 古巴敞口 + 全盘 CLOB VWAP 深度硬盾 + 停用远期 MM 杂音（仅被动回收现有 MM 库存）+ 12/31 高胜率深盘满载 + Wave-2 接力
PROFILE_ALPHA_VWAP_NO_CUBA = StrategyProfile(
    name="alpha_vwap_no_cuba",
    max_single_event_frac=0.24,
    max_cluster_frac=0.36,
    max_total_deploy_frac=0.96,
    excluded_themes=frozenset({"CUBA"}),
    mm_budget_frac=0.0,
    recycle_legacy=False,
    passive_only=True,
    mm_per_symbol_frac=0.08,
    mm_cluster_cap_frac=0.14,
    max_vwap_slip_alpha=0.010,
    max_vwap_slip_bond=0.005,
    allow_crypto_bond_filler=True,
    anchors={
        "israel-x-iran-ceasefire-continues-through-december-31-415": AnchorSpec("YES", 0.988, 0.24, 2, "alpha"),
        "will-xai-have-the-best-ai-model-at-the-end-of-december-2026": AnchorSpec("NO", 0.996, 0.18, 3, "alpha"),
        "will-anthropic-have-the-best-ai-model-at-the-end-of-december-2026": AnchorSpec("NO", 0.9975, 0.14, 4, "alpha"),
        "us-x-iran-effective-ceasefire-continues-through-december-31-20261130": AnchorSpec("YES", 0.925, 0.10, 5, "alpha"),
        "will-openai-have-the-best-ai-model-at-the-end-of-december-2026": AnchorSpec("YES", 0.935, 0.08, 6, "alpha"),
        "will-google-have-the-best-ai-model-at-the-end-of-december-2026": AnchorSpec("NO", 0.930, 0.06, 6, "alpha"),
        "russia-x-ukraine-ceasefire-by-december-31-2026": AnchorSpec("NO", 0.9985, 0.12, 10, "bond"),
        "bab-el-mandeb-strait-effectively-closed-by-december-31-983-117-222-252": AnchorSpec("NO", 0.9988, 0.10, 11, "bond"),
        "will-delcy-rodrguez-be-the-leader-of-venezuela-end-of-2026": AnchorSpec("NO", 0.9985, 0.10, 11, "bond"),
        "will-the-us-invade-iran-before-2027": AnchorSpec("NO", 0.9988, 0.10, 12, "bond"),
    },
)

# 轨道 F（V10.23 收官段定量冲突/波动冲刺号 birchline-core）：
# 100% 现金轻装切入 Split 8：Black-Scholes 战时波动率 BTC 下破障碍错价 + 伊朗战局/领导层催化 + 霍尔木兹协议 NO 错价，全仓受 CLOB VWAP 深度约束
PROFILE_ALPHA_CLEAN_SPRINT = StrategyProfile(
    name="alpha_clean_sprint",
    max_single_event_frac=0.22,
    max_cluster_frac=0.48,
    max_total_deploy_frac=0.90,
    excluded_themes=frozenset(),
    mm_budget_frac=0.0,
    recycle_legacy=False,
    passive_only=False,
    mm_per_symbol_frac=0.0,
    mm_cluster_cap_frac=0.0,
    max_vwap_slip_alpha=0.030,
    max_vwap_slip_bond=0.004,
    allow_crypto_bond_filler=False,
    allow_post_window_catalysts=True,
    max_entry_spread=0.035,
    disable_quant_stop_on_anchors=True,
    wave2_min_mid=0.965,
    dd_freeze_frac=-0.15,
    anchors={
        "iran-leadership-change-by-january-31-2027": AnchorSpec("YES", 0.78, 0.12, 1, "catalyst"),
        "will-the-iranian-regime-fall-by-march-31-2027": AnchorSpec("YES", 0.14, 0.025, 1, "convex"),
        "will-bitcoin-dip-to-46k-december-28-january-3-2027": AnchorSpec("YES", 0.77, 0.08, 1, "catalyst"),
        "will-bitcoin-dip-to-42pt5k-in-january-2027": AnchorSpec("YES", 0.69, 0.14, 2, "catalyst"),
        "will-bitcoin-dip-to-40k-in-january-2027": AnchorSpec("YES", 0.49, 0.10, 2, "catalyst"),
        "will-bitcoin-dip-to-44k-december-28-january-3-2027": AnchorSpec("YES", 0.28, 0.035, 2, "convex"),
        "us-iran-hormuz-agreement-by-january-31-2027": AnchorSpec("NO", 0.985, 0.12, 3, "catalyst"),
        "israel-x-iran-ceasefire-continues-through-december-31-415": AnchorSpec("YES", 0.988, 0.20, 4, "alpha"),
        "will-the-us-invade-cuba-in-2026": AnchorSpec("NO", 0.982, 0.14, 4, "alpha"),
        "cuban-regime-falls-in-2026": AnchorSpec("NO", 0.993, 0.12, 4, "alpha"),
        "miguel-daz-canel-out-as-leader-of-cuba-by-december-31-113-682": AnchorSpec("NO", 0.978, 0.08, 4, "alpha"),
        "will-bitcoin-dip-to-42pt5k-in-december-2026-from-december-5": AnchorSpec("NO", 0.998, 0.16, 4, "alpha"),
        "will-xai-have-the-best-ai-model-at-the-end-of-december-2026": AnchorSpec("NO", 0.996, 0.15, 5, "alpha"),
        "will-anthropic-have-the-best-ai-model-at-the-end-of-december-2026": AnchorSpec("NO", 0.9975, 0.10, 6, "alpha"),
        "will-openai-have-the-best-ai-model-at-the-end-of-december-2026": AnchorSpec("YES", 0.935, 0.05, 7, "alpha"),
        "us-announces-end-of-iranian-blockade-by-december-31-2026-20260727171803489-375-949-645-919-269-157-255-857": AnchorSpec("NO", 0.9985, 0.12, 8, "bond"),
        "strait-of-hormuz-traffic-returns-to-normal-by-december-31": AnchorSpec("NO", 0.9992, 0.10, 9, "bond"),
        "russia-x-ukraine-ceasefire-by-december-31-2026": AnchorSpec("NO", 0.9985, 0.10, 10, "bond"),
        "bab-el-mandeb-strait-effectively-closed-by-december-31-983-117-222-252": AnchorSpec("NO", 0.9988, 0.08, 11, "bond"),
        "elon-musk-of-tweets-december-25-january-1-2027-220-239": AnchorSpec("NO", 0.9995, 0.06, 8, "bond"),
    },
)

# 轨道 G（V9 科学杠铃冲前三号 hemlockline-desk）：
# 50% 深盘 12/31 确定性底仓 + 50% 数学正 EV 非对称尾部（BTC 89% 实际波动率 vs 57% 隐含波动率 + Ornn H200 均值反弹 + AI/古巴反向对冲）
PROFILE_ALPHA_CONVEX_BARBELL = StrategyProfile(
    name="alpha_convex_barbell",
    max_single_event_frac=0.22,
    max_cluster_frac=0.45,
    max_total_deploy_frac=0.96,
    excluded_themes=frozenset(),
    mm_budget_frac=0.0,
    recycle_legacy=False,
    passive_only=True,
    mm_per_symbol_frac=0.0,
    mm_cluster_cap_frac=0.0,
    max_vwap_slip_alpha=0.010,
    max_vwap_slip_bond=0.005,
    allow_crypto_bond_filler=False,
    anchors={
        "will-bitcoin-reach-52pt5k-in-december-2026": AnchorSpec("YES", 0.32, 0.18, 1, "convex"),
        "will-google-have-the-best-ai-model-at-the-end-of-december-2026": AnchorSpec("YES", 0.22, 0.12, 2, "convex"),
        "will-the-us-invade-cuba-in-2026": AnchorSpec("YES", 0.075, 0.08, 3, "convex"),
        "will-bitcoin-reach-55k-in-december-2026": AnchorSpec("YES", 0.10, 0.06, 4, "convex"),
        "h200-average-rental-price-in-december-2026-above-5pt50": AnchorSpec("YES", 0.10, 0.06, 4, "convex"),
        "israel-x-iran-ceasefire-continues-through-december-31-415": AnchorSpec("YES", 0.988, 0.18, 6, "alpha"),
        "will-xai-have-the-best-ai-model-at-the-end-of-december-2026": AnchorSpec("NO", 0.996, 0.16, 7, "alpha"),
        "will-anthropic-have-the-best-ai-model-at-the-end-of-december-2026": AnchorSpec("NO", 0.9975, 0.16, 8, "alpha"),
    },
)

# 轨道 H（V10 午夜后净分切段突破锋线号 mapleline-desk）：
# 严格 2026-12-31 00:02Z 后开仓（前 5 段锁死 0% 回撤），押注 BTC 上破 $50k/$52.5k + EU 破坏条款 NO + 美古/以伊停火收敛
PROFILE_ALPHA_STRIKER_BREAKOUT = StrategyProfile(
    name="alpha_striker_breakout",
    max_single_event_frac=0.20,
    max_cluster_frac=0.44,
    max_total_deploy_frac=0.96,
    excluded_themes=frozenset(),
    mm_budget_frac=0.0,
    recycle_legacy=True,
    passive_only=False,
    mm_per_symbol_frac=0.0,
    mm_cluster_cap_frac=0.0,
    max_vwap_slip_alpha=0.032,
    max_vwap_slip_bond=0.006,
    allow_crypto_bond_filler=False,
    start_after_ts=datetime(2026, 12, 31, 0, 2, 0, tzinfo=timezone.utc).timestamp(),
    allow_post_window_catalysts=True,
    max_entry_spread=0.048,
    disable_quant_stop_on_anchors=True,
    wave2_min_mid=0.965,
    bypass_vwap_cap=True,
    dd_freeze_frac=-0.10,
    anchors={
        "will-bitcoin-reach-52k-december-28-january-3-2027": AnchorSpec("YES", 0.91, 0.14, 1, "catalyst"),
        "eu-country-blames-russia-for-new-sabotage-attack-by-december-31-2026-20261119": AnchorSpec("NO", 0.85, 0.15, 1, "catalyst"),
        "will-bitcoin-reach-52pt5k-in-december-2026": AnchorSpec("YES", 0.635, 0.15, 2, "catalyst"),
        "israel-x-iran-ceasefire-continues-through-january-3-2027": AnchorSpec("YES", 0.90, 0.06, 2, "catalyst"),
        "cuban-regime-falls-by-january-31-2027": AnchorSpec("NO", 0.985, 0.16, 2, "catalyst"),
        "miguel-diaz-canel-out-as-leader-of-cuba-by-january-31-2027": AnchorSpec("NO", 0.92, 0.08, 3, "catalyst"),
        "will-bitcoin-dip-to-47pt5k-in-december-2026-from-december-24": AnchorSpec("NO", 0.980, 0.16, 3, "catalyst"),
        "will-openai-have-the-best-ai-model-at-the-end-of-december-2026": AnchorSpec("YES", 0.993, 0.11, 3, "alpha"),
        "will-google-have-the-best-ai-model-at-the-end-of-december-2026": AnchorSpec("NO", 0.993, 0.11, 3, "alpha"),
        "will-the-us-invade-cuba-in-2026": AnchorSpec("NO", 0.994, 0.14, 5, "catalyst"),
        "cuba-leader-miguel-diaz-canel-in-us-custody-by-december-31": AnchorSpec("NO", 0.996, 0.10, 6, "catalyst"),
        "us-x-cuba-effective-ceasefire-continues-through-december-31-2026": AnchorSpec("YES", 0.88, 0.01, 7, "catalyst"),
        "will-bitcoin-dip-to-45k-in-december-2026-from-december-23": AnchorSpec("NO", 0.998, 0.10, 7, "alpha"),
        "will-bitcoin-reach-55k-in-december-2026": AnchorSpec("YES", 0.155, 0.05, 8, "convex"),
        "elon-musk-of-tweets-december-25-january-1-2027-220-239": AnchorSpec("NO", 0.9995, 0.06, 8, "bond"),
        "will-the-iranian-regime-fall-by-the-end-of-2026": AnchorSpec("NO", 0.9996, 0.05, 9, "bond"),
        "strait-of-hormuz-traffic-returns-to-normal-by-december-31": AnchorSpec("NO", 0.9995, 0.05, 9, "bond"),
    },
)

# 轨道 I（V10.23 互补均值回归/辟谣修复引擎 rowanline-alpha）：
# 停用低效远期 2027 做市（既有仓位自动零费回笼现金），集中布局「伊朗高层生还辟谣 + BTC 恐慌修复均值回归」与 F 号形成正交互补
PROFILE_ALPHA_STRIKER_CORRIDOR = StrategyProfile(
    name="alpha_striker_corridor",
    max_single_event_frac=0.20,
    max_cluster_frac=0.48,
    max_total_deploy_frac=0.92,
    excluded_themes=frozenset(),
    mm_budget_frac=0.0,
    recycle_legacy=True,
    passive_only=False,
    mm_per_symbol_frac=0.0,
    mm_cluster_cap_frac=0.0,
    max_vwap_slip_alpha=0.030,
    max_vwap_slip_bond=0.008,
    allow_crypto_bond_filler=False,
    start_after_ts=datetime(2026, 12, 31, 0, 4, 0, tzinfo=timezone.utc).timestamp(),
    allow_post_window_catalysts=True,
    max_entry_spread=0.048,
    disable_quant_stop_on_anchors=True,
    wave2_min_mid=0.965,
    bypass_vwap_cap=False,
    dd_freeze_frac=-0.15,
    anchors={
        "iran-leadership-change-by-january-31-2027": AnchorSpec("NO", 0.44, 0.10, 1, "catalyst"),
        "will-bitcoin-dip-to-40k-in-january-2027": AnchorSpec("NO", 0.67, 0.10, 1, "catalyst"),
        "will-bitcoin-dip-to-42pt5k-in-january-2027": AnchorSpec("NO", 0.48, 0.08, 2, "catalyst"),
        "will-bitcoin-dip-to-44k-december-28-january-3-2027": AnchorSpec("NO", 0.86, 0.05, 2, "catalyst"),
        "will-bitcoin-dip-to-46k-december-28-january-3-2027": AnchorSpec("NO", 0.36, 0.025, 2, "catalyst"),
        "iran-leadership-change-by-march-31-2027": AnchorSpec("NO", 0.35, 0.04, 3, "catalyst"),
        "will-bitcoin-reach-52k-december-28-january-3-2027": AnchorSpec("NO", 0.42, 0.028, 3, "convex"),
        "will-bitcoin-reach-52pt5k-in-december-2026": AnchorSpec("NO", 0.78, 0.20, 4, "catalyst"),
        "eu-country-blames-russia-for-new-sabotage-attack-by-december-31-2026-20261119": AnchorSpec("NO", 0.85, 0.16, 4, "catalyst"),
        "will-bitcoin-dip-to-47pt5k-in-december-2026-from-december-24": AnchorSpec("YES", 0.28, 0.025, 4, "convex"),
        "will-bitcoin-reach-55k-in-december-2026": AnchorSpec("NO", 0.985, 0.16, 4, "catalyst"),
        "will-openai-have-the-best-ai-model-at-the-end-of-december-2026": AnchorSpec("YES", 0.993, 0.11, 5, "alpha"),
        "will-google-have-the-best-ai-model-at-the-end-of-december-2026": AnchorSpec("NO", 0.993, 0.11, 5, "alpha"),
        "will-ethereum-reach-1800-in-december-2026": AnchorSpec("NO", 0.996, 0.10, 5, "alpha"),
        "will-the-us-invade-cuba-in-2026": AnchorSpec("NO", 0.994, 0.10, 5, "alpha"),
        "elon-musk-of-tweets-december-25-january-1-2027-220-239": AnchorSpec("NO", 0.9995, 0.06, 8, "bond"),
    },
)

# 轨道 J（V10.1 午夜后零回撤深盘堡垒号 willowline-core）：
# 严格 2026-12-31 00:06Z 后开仓（前 5 段 0% 回撤），0% 彩票/0% 争议合约，100% 深买盘 12/31 确定性收敛 + >=0.965 Wave-2 守榜前 10–15
PROFILE_ALPHA_CLEAN_FORTRESS = StrategyProfile(
    name="alpha_clean_fortress",
    max_single_event_frac=0.18,
    max_cluster_frac=0.36,
    max_total_deploy_frac=0.95,
    excluded_themes=frozenset(),
    mm_budget_frac=0.0,
    recycle_legacy=False,
    passive_only=False,
    mm_per_symbol_frac=0.0,
    mm_cluster_cap_frac=0.0,
    max_vwap_slip_alpha=0.006,
    max_vwap_slip_bond=0.003,
    allow_crypto_bond_filler=False,
    start_after_ts=datetime(2026, 12, 31, 0, 6, 0, tzinfo=timezone.utc).timestamp(),
    allow_post_window_catalysts=False,
    max_entry_spread=0.025,
    disable_quant_stop_on_anchors=True,
    wave2_min_mid=0.965,
    anchors={
        "will-openai-have-the-best-ai-model-at-the-end-of-december-2026": AnchorSpec("YES", 0.993, 0.09, 1, "alpha"),
        "will-google-have-the-best-ai-model-at-the-end-of-december-2026": AnchorSpec("NO", 0.993, 0.09, 1, "alpha"),
        "will-ethereum-reach-1800-in-december-2026": AnchorSpec("NO", 0.996, 0.08, 2, "alpha"),
        "will-bitcoin-dip-to-47pt5k-in-december-2026-from-december-24": AnchorSpec("NO", 0.994, 0.10, 2, "alpha"),
        "cuba-leader-miguel-diaz-canel-in-us-custody-by-december-31": AnchorSpec("NO", 0.996, 0.06, 3, "alpha"),
        "will-the-us-invade-cuba-in-2026": AnchorSpec("NO", 0.995, 0.12, 3, "alpha"),
        "miguel-daz-canel-out-as-leader-of-cuba-by-december-31-113-682": AnchorSpec("NO", 0.995, 0.10, 4, "alpha"),
        "will-bitcoin-dip-to-45k-in-december-2026-from-december-23": AnchorSpec("NO", 0.998, 0.10, 4, "alpha"),
        "will-bitcoin-dip-to-42pt5k-in-december-2026-from-december-5": AnchorSpec("NO", 0.998, 0.10, 5, "alpha"),
        "will-bitcoin-reach-57pt5k-in-december-2026": AnchorSpec("NO", 0.999, 0.10, 5, "bond"),
        "will-the-iranian-regime-fall-by-the-end-of-2026": AnchorSpec("NO", 0.9996, 0.10, 6, "bond"),
        "us-announces-end-of-iranian-blockade-by-december-31-2026-20260727171803489-375-949-645-919-269-157-255-857": AnchorSpec("NO", 0.9985, 0.08, 6, "bond"),
        "cuban-regime-falls-in-2026": AnchorSpec("NO", 0.9988, 0.10, 7, "bond"),
        "strait-of-hormuz-traffic-returns-to-normal-by-december-31": AnchorSpec("NO", 0.9992, 0.10, 8, "bond"),
        "elon-musk-of-tweets-december-25-january-1-2027-220-239": AnchorSpec("NO", 0.9995, 0.06, 8, "bond"),
        "elon-musk-of-tweets-december-25-january-1-2027-200-219": AnchorSpec("NO", 0.9995, 0.06, 9, "bond"),
    },
)

PROFILES: dict[str, StrategyProfile] = {
    "alpha_no_cuba": PROFILE_ALPHA_NO_CUBA,
    "alpha_tri_core": PROFILE_ALPHA_TRI_CORE,
    "alpha_quant_mm": PROFILE_ALPHA_QUANT_MM,
    "alpha_vwap_core": PROFILE_ALPHA_VWAP_CORE,
    "alpha_vwap_no_cuba": PROFILE_ALPHA_VWAP_NO_CUBA,
    "alpha_clean_sprint": PROFILE_ALPHA_CLEAN_SPRINT,
    "alpha_convex_barbell": PROFILE_ALPHA_CONVEX_BARBELL,
    "alpha_striker_breakout": PROFILE_ALPHA_STRIKER_BREAKOUT,
    "alpha_striker_corridor": PROFILE_ALPHA_STRIKER_CORRIDOR,
    "alpha_clean_fortress": PROFILE_ALPHA_CLEAN_FORTRESS,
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
    if any(k in text for k in ("hegseth", "trump-out", "presidential-nominee", "president-before", "ossoff", "newsom", "buttigieg", "us-presidential")):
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
    if any(k in text for k in ("french-presidential", "france", "hollande", "mlenchon", "lecornu", "villepin")):
        return "FRANCE_ELECTION"
    if any(k in text for k in ("launch-a-token", "airdrop", "variational")):
        return "CRYPTO_TOKEN"
    if "jesus-christ" in text:
        return "MISC_TAIL"
    if any(k in text for k in ("real-madrid", "premier-league", "nba", "nfl", "nhl", "corners", "championship")):
        return "SPORTS"
    return f"EVT_{event_slug or slug}"[:36].upper()
