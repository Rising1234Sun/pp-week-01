"""策略配置、硬风控常量与主题相关性分类器。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

COMPETITION_SLUG = "predicted-predictions-week-01"
WINDOW_START = datetime(2026, 12, 26, 23, 47, 0, tzinfo=timezone.utc)
WINDOW_END = datetime(2027, 1, 2, 23, 47, 0, tzinfo=timezone.utc)

# 平台与合规常量
ASSET_CLASS = "prediction"
TIME_IN_FORCE = "gtc"
TAKER_FEE_COEFF = 0.05  # fee = 0.05 * qty * p * (1 - p); 被动限价挂单为 0
DAILY_RF_RATE = 0.000116  # 约 4.2%/365

# 硬性风控红线（启动前单元测试强制断言）
MAX_SINGLE_EVENT_FRAC = 0.08      # 单一二元事件上限 <= 8% 权益
MAX_CLUSTER_FRAC = 0.15           # 高度相关同主题总敞口 <= 15% 权益
MAX_SINGLE_ORDER_FRAC = 0.18      # 单笔下单上限 <= 18% 权益（严守平台 25% size_cap）
MAX_TOTAL_DEPLOY_FRAC = 0.92      # 正常部署态总投入上限 92%（保留 8% 机动现金）
DEFEND_DEPLOY_FRAC = 0.45         # 领先防守态上限（仅持高确定性合约与现金）
MIN_ORDER_QTY = 5.0               # 平台最小下单份数
MIN_ORDER_NOTIONAL_USD = 25.0     # 过滤极小碎单
MAX_OPEN_ORDERS = 60              # 远低于平台 200 未结委托上限
MIN_FILLS_TARGET = 15             # 合规成交目标（高于 >=10 门禁）
MIN_TAGGED_SHARE_TARGET = 0.95    # 合规标签占比目标（高于 >=80% 门禁）

# 盘口质量与异常熔断红线
MAX_ENTRY_SPREAD = 0.035          # 拒绝宽点差枯竭盘口
MAX_24H_SHOCK_ABS = 0.20          # 单日涨跌幅超 20% 视为异动/争议熔断
MIN_24H_VOLUME_USD = 15_000.0     # 最低 24h 成交量
MIN_NET_EDGE_PASSIVE = 0.0012     # 被动挂单最低净边际 (12 bps)
MIN_ANN_YIELD_CARRY = 0.10        # 最低年化收益率 10%（显著高于无风险利率）

# 双边无风险套利门槛（含双边吃单费后仍稳赚）
ARB_MAX_COMBINED_COST = 0.992

# 止盈轮动与止损保护参数
EARLY_TAKE_PROFIT_BID = 0.985     # 中风险持仓提前收敛至 0.985+ 时被动止盈轮动
EARLY_TP_MIN_CAPTURE = 0.82       # 至少兑现 82% 初始理论收益
STOP_LOSS_DROP_FRAC = 0.12        # 单持仓相对 avg_cost 跌超 12% 触发减仓止损
DAILY_DD_FREEZE_FRAC = -0.018     # 当日浮亏达 -1.8% 冻结新增中风险仓位
FINAL_LOCK_SEC = 600              # 截稿前 10 分钟清空未成交挂单并锁仓合规
REPRICE_COOLDOWN_SEC = 90         # 单合约挂单改价冷却，防止刷单
ULTRA_SAFE_CROSS_PRICE = 0.990    # 极高确定性合约（费率 <0.05%）在被动挂单久不成交时的微跨门槛
ULTRA_SAFE_WAIT_SEC = 900         # 极高确定性合约等待 15 分钟未成再考虑微跨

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
    target_frac: float # 初始目标仓位上限（仍受单事件 <=8% 与主题 <=15% 约束）
    priority: int      # 优先级（越小越优先）
    risk_tier: str     # "alpha" | "bond"


# 经 2026-12-27 外部事实与盘口核查后的赛期内核心候选锚点
# （加密货币价格门槛合约另由 pricing.py 实时 Black-Scholes / 障碍期权引擎动态定价）
RESEARCH_ANCHORS: dict[str, AnchorSpec] = {
    # 1. AI 榜单集群（上限 14% <= 15%）：LMArena 实盘 GPT-6.3 Astra 领先 +23~30 Elo，仅剩 4.2 天
    "will-openai-have-the-best-ai-model-at-the-end-of-december-2026": AnchorSpec("YES", 0.955, 0.075, 1, "alpha"),
    "will-google-have-the-best-ai-model-at-the-end-of-december-2026": AnchorSpec("NO", 0.965, 0.065, 2, "alpha"),
    # 2. 伊朗停火集群（上限 15%）：Dec 28 仅剩 37 小时率先结算解锁现金复利
    "israel-x-iran-ceasefire-continues-through-december-28": AnchorSpec("YES", 0.986, 0.075, 3, "alpha"),
    "us-x-iran-effective-ceasefire-continues-through-december-31-20261130": AnchorSpec("YES", 0.920, 0.045, 5, "alpha"),
    "israel-x-iran-ceasefire-continues-through-december-31-415": AnchorSpec("YES", 0.955, 0.030, 6, "alpha"),
    # 3. 古巴非升级集群（严格总上限 15%，杜绝前排 70%-99% 单点爆仓风险）
    "us-strike-on-cuba-by-december-31": AnchorSpec("NO", 0.910, 0.075, 4, "alpha"),
    "miguel-daz-canel-out-as-leader-of-cuba-by-december-31-113-682": AnchorSpec("NO", 0.955, 0.040, 7, "alpha"),
    "will-the-us-invade-cuba-in-2026": AnchorSpec("NO", 0.968, 0.035, 8, "alpha"),
    "cuba-leader-miguel-diaz-canel-in-us-custody-by-december-31": AnchorSpec("NO", 0.975, 0.030, 15, "alpha"),
    "cuban-regime-falls-in-2026": AnchorSpec("NO", 0.988, 0.025, 18, "bond"),
    # 4. 独立低相关短到期高确定性“折价债券”篮子（平滑 8 日 MPPM(γ=10) 收益曲线）
    "russia-x-ukraine-ceasefire-by-december-31-2026": AnchorSpec("NO", 0.9965, 0.080, 9, "bond"),
    "pete-hegseth-out-as-secretary-of-defense-by-december-31": AnchorSpec("NO", 0.9965, 0.075, 10, "bond"),
    "clarity-act-signed-into-law-in-2026": AnchorSpec("NO", 0.9992, 0.075, 11, "bond"),
    "jensen-huang-announced-resignation-or-removal-again-by-december-31-2026": AnchorSpec("NO", 0.9985, 0.070, 12, "bond"),
    "putin-out-before-2027-346": AnchorSpec("NO", 0.9992, 0.045, 13, "bond"),
    "trump-out-as-president-before-2027": AnchorSpec("NO", 0.9992, 0.045, 14, "bond"),
    "will-the-us-invade-iran-before-2027": AnchorSpec("NO", 0.9990, 0.040, 16, "bond"),
    "xi-jinping-out-before-2027": AnchorSpec("NO", 0.9996, 0.030, 17, "bond"),
    "will-variational-launch-a-token-by-december-31-2026-577-621": AnchorSpec("NO", 0.9994, 0.030, 19, "bond"),
    "will-jesus-christ-return-before-2027": AnchorSpec("NO", 0.9999, 0.030, 20, "bond"),
    "will-the-iranian-regime-fall-by-the-end-of-2026": AnchorSpec("NO", 0.9993, 0.030, 21, "bond"),
    "strait-of-hormuz-traffic-returns-to-normal-by-december-31": AnchorSpec("NO", 0.9992, 0.030, 22, "bond"),
}


def classify_theme(slug: str, question: str = "", event_slug: str = "") -> str:
    """将二元合约映射到相关性主题集群，用于 <=15% 主题集中度风控。"""
    text = f"{slug} {question} {event_slug}".lower()
    if any(k in text for k in ("cuba", "diaz-canel", "daz-canel", "havana")):
        return "CUBA"
    if any(k in text for k in ("iran", "hormuz", "tehran")):
        return "IRAN"
    if any(k in text for k in ("best-ai-model", "best ai model", "lmarena", "openai", "google-have-the-best-ai")):
        return "AI_LEADERBOARD"
    if any(k in text for k in ("bitcoin", "btc")):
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
