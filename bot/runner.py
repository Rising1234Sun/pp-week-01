"""实盘常驻守护进程：周期扫描盘口与外部真值、执行零费被动挂单、全量分页校验合规标签。"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import signal
import sys
import time
from typing import Any

from .api import ExternalDataClient, PolymarketClient, PredictedClient
from .config import (
    COMPETITION_SLUG,
    MIN_FILLS_TARGET,
    MIN_ORDER_QTY,
    MIN_TAGGED_SHARE_TARGET,
    StrategyProfile,
    WINDOW_END,
    get_profile,
)
from .pricing import parse_crypto_contract, parse_ornn_avg_contract
from .strategy import determine_regime, enforce_risk_caps_and_plan, evaluate_opportunities

COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$", re.IGNORECASE)
_STOP_REQUESTED = False


def _handle_sig(signum: int, _frame: Any) -> None:
    global _STOP_REQUESTED
    _STOP_REQUESTED = True


def load_state(path: Path) -> dict[str, Any]:
    if path.is_file():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"seq": int(time.time()), "day_open": {}, "last_reprice_at": {}, "first_quoted_at": {}}


def save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


TAGGED_COID_RE = re.compile(r"^mf1\.[0-9a-f]{8}\.\d+$", re.IGNORECASE)


def check_paginated_compliance(all_orders: list[dict[str, Any]], commit8: str) -> dict[str, Any]:
    """基于全量分页订单精确核算标签占比与成交数（与 predicted.gg 门禁一致，严禁 limit=250 截断）。"""
    accepted = 0
    tagged = 0
    for o in all_orders:
        coid = str(o.get("client_order_id") or "")
        # 跳过 BTC-USD 绑定单（mf1:nonce）
        if coid.startswith("mf1:"):
            continue
        if o.get("status") in ("accepted", "partially_filled", "filled", "cancelled", "expired"):
            accepted += 1
            if TAGGED_COID_RE.match(coid):
                tagged += 1
    share = (tagged / accepted) if accepted > 0 else 1.0
    return {"orders_accepted": accepted, "tagged_orders": tagged, "tagged_share": share}


def compute_async_vol_cap_limits(
    all_orders: list[dict[str, Any]],
    now_ts: float,
    lookback_sec: float = 7200.0,
) -> dict[tuple[str, str], float]:
    """从全量订单提取近期异步 volume_cap 拒单最小份数，按 45% 递减封顶杜绝无限重复拒单。"""
    min_rej: dict[tuple[str, str], float] = {}
    cutoff = now_ts - lookback_sec
    for o in all_orders:
        if o.get("status") != "rejected":
            continue
        rsn = str(o.get("reason") or o.get("reject_reason") or "")
        if "volume_cap" not in rsn:
            continue
        ts_raw = str(o.get("updated_at") or o.get("accepted_at") or "")
        if ts_raw:
            try:
                ots = datetime.fromisoformat(ts_raw.replace("Z", "+00:00")).timestamp()
                if ots < cutoff:
                    continue
            except ValueError:
                pass
        sym = str(o.get("symbol") or "")
        side = str(o.get("side") or "")
        try:
            q = float(o.get("qty") or 0.0)
        except (TypeError, ValueError):
            q = 0.0
        if sym and side and q > 0.0:
            key = (sym, side)
            if key not in min_rej or q < min_rej[key]:
                min_rej[key] = q
    return {k: math.floor(v * 0.45 * 100.0) / 100.0 for k, v in min_rej.items()}


def run_cycle(
    client: PredictedClient,
    poly: PolymarketClient,
    ext: ExternalDataClient,
    commit8: str,
    state: dict[str, Any],
    profile: StrategyProfile,
    dry_run: bool = False,
) -> dict[str, Any]:
    now_ts = time.time()
    now_utc = datetime.now(timezone.utc)
    day_key = now_utc.strftime("%Y-%m-%d")

    account = client.get_account()
    equity = float(account.get("equity") or 0.0)
    cash = float(account.get("cash") or 0.0)
    if equity <= 0.0:
        raise RuntimeError("Account equity invalid or zero")

    window = client.get_window() if client.handle else {}
    gates = window.get("gates") or {}
    window_fills = int(gates.get("window_fills") or 0)
    out_of_class = int(gates.get("out_of_class_fills") or 0)

    # 优先从 predicted.gg 官方当日 split 同步精确 open_equity，防重启或切段漂移
    splits = window.get("splits") or []
    day_open_map = state.setdefault("day_open", {})
    if splits and isinstance(splits[-1], dict) and splits[-1].get("open_equity"):
        day_open_equity = float(splits[-1]["open_equity"])
        day_open_map[day_key] = day_open_equity
    else:
        if day_key not in day_open_map:
            day_open_map[day_key] = equity
        day_open_equity = float(day_open_map[day_key])

    positions = client.get_positions()
    all_orders = client.get_all_orders_paginated()
    open_orders = [
        o for o in all_orders
        if o.get("asset_class") == "prediction" and o.get("status") in ("accepted", "partially_filled")
    ]
    comp = check_paginated_compliance(all_orders, commit8)

    instruments = client.get_open_instruments()
    markets = poly.fetch_enriched_markets(instruments)

    # 动态检测所有涉及加密货币价格门槛与 Ornn 官方算力指数的合约并拉取外部真值
    needed_assets: set[str] = set()
    needed_gpus: set[str] = set()
    for m in markets:
        cspec = parse_crypto_contract(m.question, m.description)
        if cspec is not None:
            needed_assets.add(cspec.asset)
        ospec = parse_ornn_avg_contract(m.question)
        if ospec is not None:
            needed_gpus.add(ospec.gpu)
    crypto_snaps = {}
    for asset in sorted(needed_assets):
        snap = ext.get_crypto_snapshot(asset)
        if snap is not None:
            crypto_snaps[asset] = snap
    ornn_histories: dict[str, list[tuple[str, float]]] = {}
    for gpu in sorted(needed_gpus):
        hist = ext.get_ornn_gpu_history(gpu)
        if hist:
            ornn_histories[gpu] = hist

    lb_summary = ext.get_leaderboard_summary(own_handle=client.handle)
    regime_equity = equity
    if profile.recycle_legacy and positions and markets:
        sb_by_sym: dict[str, tuple[Any, Any]] = {}
        for m in markets:
            sb_by_sym[m.yes.symbol] = (m, m.yes)
            sb_by_sym[m.no.symbol] = (m, m.no)
        for sym, pos in positions.items():
            info = sb_by_sym.get(sym)
            if not info:
                continue
            m_pos, sb_pos = info
            if (
                m_pos.slug not in profile.anchors
                and sb_pos.best_bid is not None
                and pos.mark_price is not None
                and pos.mark_price < sb_pos.best_bid * 0.85
            ):
                regime_equity += max(0.0, pos.qty * sb_pos.best_bid - pos.market_value)
    regime = determine_regime(now_ts, regime_equity, day_open_equity, lb_summary, dd_freeze_frac=profile.dd_freeze_frac)
    opps = evaluate_opportunities(markets, crypto_snaps, now_ts, regime, profile=profile, ornn_histories=ornn_histories)
    actions = enforce_risk_caps_and_plan(
        equity=equity,
        cash=cash,
        positions=positions,
        open_orders=open_orders,
        markets=markets,
        opportunities=opps,
        crypto_snaps=crypto_snaps,
        regime=regime,
        window_fills=window_fills,
        state=state,
        now_ts=now_ts,
        profile=profile,
        ornn_histories=ornn_histories,
    )

    def next_coid() -> str:
        cur = max(int(state.get("seq") or 0), int(time.time())) + 1
        state["seq"] = cur
        return f"mf1.{commit8}.{cur}"

    NON_URGENT_REPRICE_REASONS = {"reprice_chase_bid", "upgrade_smart_cross", "mm_reprice_1tick"}
    if profile.name in ("alpha_clean_sprint", "alpha_striker_breakout", "alpha_striker_corridor") or window_fills < MIN_FILLS_TARGET:
        max_buys_per_cycle = 3
    elif profile.name == "alpha_clean_fortress":
        max_buys_per_cycle = 2
    else:
        max_buys_per_cycle = 1
    max_post_attempts = max_buys_per_cycle + 2
    vol_cap_until: dict[str, float] = state.setdefault("vol_cap_until", {})
    for sym_k in list(vol_cap_until.keys()):
        if float(vol_cap_until.get(sym_k, 0.0)) <= now_ts:
            vol_cap_until.pop(sym_k, None)
    async_vcap_limits = compute_async_vol_cap_limits(all_orders, now_ts)

    executed: list[dict[str, Any]] = []
    if dry_run:
        for act in actions:
            executed.append({"dry_run": True, "kind": act.kind, "symbol": act.symbol, "qty": round(act.qty, 2), "lp": act.limit_price, "reason": act.reason})
    else:
        urgent_actions = []
        reprice_cancels_by_sym: dict[str, list[Any]] = {}
        reprice_syms_order: list[str] = []
        for act in actions:
            if act.kind == "CANCEL" and act.reason in NON_URGENT_REPRICE_REASONS:
                if now_ts < float(vol_cap_until.get(act.symbol, 0.0)):
                    continue
                if act.symbol not in reprice_cancels_by_sym:
                    reprice_syms_order.append(act.symbol)
                reprice_cancels_by_sym.setdefault(act.symbol, []).append(act)
            elif act.kind in ("CANCEL", "SELL_LIMIT", "SELL_MARKET"):
                urgent_actions.append(act)

        fresh_buys = []
        reprice_buys_by_sym: dict[str, list[Any]] = {}
        for act in actions:
            if act.kind in ("BUY_LIMIT", "BUY_MARKET"):
                if now_ts < float(vol_cap_until.get(act.symbol, 0.0)):
                    continue
                if act.symbol in reprice_cancels_by_sym:
                    reprice_buys_by_sym.setdefault(act.symbol, []).append(act)
                else:
                    fresh_buys.append(act)

        placed_buys = 0
        post_attempts = 0
        rate_limited_abort = False

        def _exec_order_action(act: Any, *, count_buy: bool) -> None:
            nonlocal placed_buys, post_attempts, rate_limited_abort
            if count_buy:
                post_attempts += 1
            rej: list[str] = []
            try:
                if act.kind == "CANCEL" and act.order_id:
                    client.cancel_order(act.order_id)
                    executed.append({"kind": "CANCEL", "symbol": act.symbol, "order_id": act.order_id, "reason": act.reason})
                elif act.kind in ("BUY_LIMIT", "SELL_LIMIT"):
                    side = "buy" if act.kind == "BUY_LIMIT" else "sell"
                    eff_qty = act.qty
                    eff_exact = act.exact_qty_text
                    cap_q = async_vcap_limits.get((act.symbol, side))
                    if cap_q is not None:
                        if cap_q < MIN_ORDER_QTY:
                            vol_cap_until[act.symbol] = now_ts + 1800.0
                            executed.append({"kind": act.kind, "symbol": act.symbol, "status": "skipped", "detail": f"async_volume_cap_exhausted:{cap_q}", "reason": act.reason})
                            return
                        if eff_qty > cap_q:
                            eff_qty = cap_q
                            eff_exact = None
                    resp = client.place_prediction_order(
                        client_order_id_fn=next_coid,
                        symbol=act.symbol,
                        side=side,
                        order_type="limit",
                        qty=eff_qty,
                        equity=equity,
                        est_price=act.est_price,
                        limit_price=act.limit_price,
                        exact_qty_text=eff_exact,
                        reject_reasons=rej,
                    )
                    if resp:
                        if count_buy:
                            placed_buys += 1
                        ord_obj = resp.get("order") or {}
                        executed.append({"kind": act.kind, "symbol": act.symbol, "qty": ord_obj.get("qty"), "lp": act.limit_price, "status": ord_obj.get("status"), "reason": act.reason})
                        time.sleep(1.2)
                    else:
                        if any(r.startswith("volume_cap_full") for r in rej):
                            vol_cap_until[act.symbol] = now_ts + 1800.0
                        executed.append({"kind": act.kind, "symbol": act.symbol, "status": "skipped", "detail": ";".join(rej)[:160], "reason": act.reason})
                elif act.kind in ("BUY_MARKET", "SELL_MARKET"):
                    side = "buy" if act.kind == "BUY_MARKET" else "sell"
                    eff_qty = act.qty
                    eff_exact = act.exact_qty_text
                    cap_q = async_vcap_limits.get((act.symbol, side))
                    if cap_q is not None:
                        if cap_q < MIN_ORDER_QTY:
                            vol_cap_until[act.symbol] = now_ts + 1800.0
                            executed.append({"kind": act.kind, "symbol": act.symbol, "status": "skipped", "detail": f"async_volume_cap_exhausted:{cap_q}", "reason": act.reason})
                            return
                        if eff_qty > cap_q:
                            eff_qty = cap_q
                            eff_exact = None
                    resp = client.place_prediction_order(
                        client_order_id_fn=next_coid,
                        symbol=act.symbol,
                        side=side,
                        order_type="market",
                        qty=eff_qty,
                        equity=equity,
                        est_price=act.est_price,
                        exact_qty_text=eff_exact,
                        reject_reasons=rej,
                    )
                    if resp:
                        if count_buy:
                            placed_buys += 1
                        ord_obj = resp.get("order") or {}
                        executed.append({"kind": act.kind, "symbol": act.symbol, "qty": ord_obj.get("qty"), "status": ord_obj.get("status"), "reason": act.reason})
                        time.sleep(1.2)
                    else:
                        if any(r.startswith("volume_cap_full") for r in rej):
                            vol_cap_until[act.symbol] = now_ts + 1800.0
                        executed.append({"kind": act.kind, "symbol": act.symbol, "status": "skipped", "detail": ";".join(rej)[:160], "reason": act.reason})
            except Exception as exc:
                err_str = str(exc)
                executed.append({"kind": act.kind, "symbol": act.symbol, "error": err_str[:200], "reason": act.reason})
                if "429" in err_str or "rate_limited" in err_str.lower():
                    rate_limited_abort = True

        for act in urgent_actions:
            _exec_order_action(act, count_buy=False)

        for act in fresh_buys:
            if rate_limited_abort or placed_buys >= max_buys_per_cycle or post_attempts >= max_post_attempts:
                break
            _exec_order_action(act, count_buy=True)

        for sym in reprice_syms_order:
            if rate_limited_abort or placed_buys >= max_buys_per_cycle or post_attempts >= max_post_attempts:
                break
            for c_act in reprice_cancels_by_sym.get(sym, []):
                _exec_order_action(c_act, count_buy=False)
            for b_act in reprice_buys_by_sym.get(sym, []):
                if rate_limited_abort or placed_buys >= max_buys_per_cycle or post_attempts >= max_post_attempts:
                    break
                _exec_order_action(b_act, count_buy=True)

    summary = {
        "ts": now_utc.isoformat(),
        "profile": profile.name,
        "regime": regime,
        "equity": round(equity, 2),
        "cash": round(cash, 2),
        "positions": len(positions),
        "open_orders": len(open_orders),
        "window_fills": window_fills,
        "out_of_class_fills": out_of_class,
        "tagged_share": round(comp["tagged_share"], 4),
        "markets_matched": len(markets),
        "opportunities": len(opps),
        "actions_planned": len(actions),
        "actions_executed": executed,
        "lb_p1": lb_summary.get("p1"),
        "own_rank": lb_summary.get("own_rank"),
    }
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Live prediction market bot runner.")
    parser.add_argument("--once", action="store_true", help="Run one cycle and exit.")
    parser.add_argument("--dry-run", action="store_true", help="Plan actions without placing live orders.")
    parser.add_argument("--poll-sec", type=int, default=int(os.environ.get("POLL_INTERVAL_SEC", "60")))
    parser.add_argument("--state-file", type=str, default=os.environ.get("BOT_STATE_FILE", "state.json"))
    parser.add_argument("--profile", type=str, default=os.environ.get("BOT_PROFILE", "alpha_no_cuba"))
    args = parser.parse_args(argv)
    profile = get_profile(args.profile)

    api_key = os.environ.get("CT_API_KEY", "").strip()
    commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
    handle = os.environ.get("PREDICTED_AGENT_HANDLE", "").strip()
    base_url = os.environ.get("PREDICTED_API_URL", "").strip() or "https://api.predicted.gg"

    if not api_key:
        print("Missing CT_API_KEY environment variable", file=sys.stderr)
        return 1
    if not COMMIT8_RE.match(commit8):
        print("RACE_COMMIT8 must be exactly 8 hex characters from submitted commit SHA", file=sys.stderr)
        return 1

    signal.signal(signal.SIGINT, _handle_sig)
    signal.signal(signal.SIGTERM, _handle_sig)

    state_path = Path(args.state_file).resolve()
    state = load_state(state_path)
    client = PredictedClient(api_key=api_key, handle=handle, base_url=base_url)
    poly = PolymarketClient()
    ext = ExternalDataClient()

    print(
        f"[{datetime.now(timezone.utc).isoformat()}] Starting {COMPETITION_SLUG} engine "
        f"(handle={handle or 'unknown'}, profile={profile.name}, commit8={commit8}, poll={args.poll_sec}s, dry_run={args.dry_run}, "
        f"fills_target>={MIN_FILLS_TARGET}, tagged_target>={MIN_TAGGED_SHARE_TARGET:.0%})",
        flush=True,
    )

    while not _STOP_REQUESTED:
        try:
            res = run_cycle(client, poly, ext, commit8, state, profile=profile, dry_run=args.dry_run)
            save_state(state_path, state)
            print(json.dumps(res, ensure_ascii=False), flush=True)
        except Exception as exc:
            print(f"[{datetime.now(timezone.utc).isoformat()}] CYCLE_ERROR: {exc}", file=sys.stderr, flush=True)

        if args.once or time.time() > WINDOW_END.timestamp() + 300:
            break
        for _ in range(max(10, args.poll_sec)):
            if _STOP_REQUESTED:
                break
            time.sleep(1)

    save_state(state_path, state)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
