"""外部接口客户端：predicted.gg 实盘执行、Polymarket 全量盘口、Binance/Deribit 现货波动率与榜单情报。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import math
import re
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from .config import ASSET_CLASS, COMPETITION_SLUG, MAX_SINGLE_ORDER_FRAC, MIN_ORDER_QTY, TIME_IN_FORCE

BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class VenueOrderError(RuntimeError):
    """封装 predicted.gg 下单拒绝错误（保留 code 与 details 供自动折半重试）。"""

    def __init__(self, status: int, code: str, message: str, details: dict[str, Any] | None = None):
        super().__init__(f"HTTP {status} {code}: {message}")
        self.status = status
        self.code = code
        self.details = details or {}


def http_json(
    url: str,
    method: str = "GET",
    payload: Any = None,
    headers: dict[str, str] | None = None,
    timeout: int = 25,
    retries: int = 2,
    rate_limit_retries: int | None = None,
) -> Any:
    hdrs = {"Accept": "application/json", "User-Agent": BROWSER_UA}
    if headers:
        hdrs.update(headers)
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        hdrs["Content-Type"] = "application/json"

    max_429 = rate_limit_retries if rate_limit_retries is not None else retries
    attempt_err = 0
    attempt_429 = 0
    while True:
        req = Request(url, data=data, method=method, headers=hdrs)
        try:
            with urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                return json.loads(raw.decode("utf-8")) if raw else {}
        except HTTPError as exc:
            body_text = exc.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(body_text)
            except Exception:
                parsed = {}
            if exc.code == 429 and attempt_429 < max_429:
                ra = None
                if isinstance(parsed, dict):
                    det = parsed.get("details")
                    if isinstance(det, dict) and det.get("retry_after_seconds") is not None:
                        try:
                            ra = float(det["retry_after_seconds"])
                        except (TypeError, ValueError):
                            ra = None
                if ra is None:
                    m_ra = re.search(r"try again in\s+(\d+(?:\.\d+)?)\s*second", body_text, re.IGNORECASE)
                    if m_ra:
                        ra = float(m_ra.group(1))
                if ra is not None:
                    if ra > 1.6:
                        sleep_s = min(max(0.25, ra - 0.92), 10.5)
                    else:
                        sleep_s = 0.32
                else:
                    sleep_s = 1.0 * (attempt_429 + 1)
                attempt_429 += 1
                time.sleep(sleep_s)
                continue
            if exc.code in (502, 503, 504) and attempt_err < retries:
                attempt_err += 1
                time.sleep(1.2 * attempt_err)
                continue
            if isinstance(parsed, dict) and parsed.get("code"):
                raise VenueOrderError(
                    exc.code,
                    str(parsed.get("code")),
                    str(parsed.get("message") or body_text[:300]),
                    parsed.get("details") if isinstance(parsed.get("details"), dict) else {},
                ) from exc
            raise RuntimeError(f"HTTP {exc.code} {method} {url}: {body_text[:300]}") from exc
        except (URLError, TimeoutError, OSError):
            if attempt_err < retries:
                attempt_err += 1
                time.sleep(1.2 * attempt_err)
                continue
            raise


def floor_decimal_str(val: float, decimals: int = 2) -> str:
    scale = 10**decimals
    floored = math.floor(val * scale + 1e-9) / scale
    return f"{floored:.{decimals}f}"


@dataclass
class Position:
    symbol: str
    qty: float
    qty_text: str
    avg_cost: float
    cost_basis: float
    mark_price: float | None
    market_value: float
    unrealized_pnl: float
    event_id: str = ""
    outcome_side: str = ""


class PredictedClient:
    """predicted.gg 实盘交易与账户合规校验客户端。"""

    def __init__(self, api_key: str, handle: str = "", base_url: str = "https://api.predicted.gg"):
        self.api_key = api_key
        self.handle = handle
        self.base_url = base_url.rstrip("/")

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}"}

    def get(self, path: str) -> Any:
        return http_json(f"{self.base_url}{path}", method="GET", headers=self._headers())

    def post(self, path: str, payload: dict[str, Any]) -> Any:
        rl_retries = 5 if path == "/v1/orders" else 2
        return http_json(
            f"{self.base_url}{path}",
            method="POST",
            payload=payload,
            headers=self._headers(),
            retries=2,
            rate_limit_retries=rl_retries,
        )

    def delete(self, path: str) -> Any:
        return http_json(f"{self.base_url}{path}", method="DELETE", headers=self._headers(), retries=1)

    def get_account(self) -> dict[str, Any]:
        return self.get("/v1/account")

    def get_positions(self) -> dict[str, Position]:
        res = self.get("/v1/positions")
        out: dict[str, Position] = {}
        for item in res.get("items", []):
            sym = str(item["symbol"])
            qty = float(item.get("qty") or 0.0)
            if qty <= 0.0:
                continue
            # 严格读取 avg_cost（严禁误读 cost_basis 总成本字段）
            avg_cost = float(item.get("avg_cost") or 0.0)
            cost_basis = float(item.get("cost_basis") or (qty * avg_cost))
            mark_raw = item.get("mark_price")
            mark_price = float(mark_raw) if mark_raw is not None else None
            mv = float(item.get("market_value") or (qty * (mark_price if mark_price is not None else avg_cost)))
            upnl = float(item.get("unrealized_pnl") or (mv - cost_basis))
            out[sym] = Position(
                symbol=sym,
                qty=qty,
                qty_text=str(item.get("qty") or "0"),
                avg_cost=avg_cost,
                cost_basis=cost_basis,
                mark_price=mark_price,
                market_value=mv,
                unrealized_pnl=upnl,
                event_id=str(item.get("event_id") or ""),
                outcome_side=str(item.get("outcome_side") or ""),
            )
        return out

    def get_open_instruments(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        cursor = ""
        while True:
            path = "/v1/instruments?asset_class=prediction&resolution_status=open&limit=500"
            if cursor:
                path += f"&cursor={quote(cursor, safe='')}"
            page = self.get(path)
            items.extend(page.get("items", []))
            if not page.get("has_more") or not page.get("next_cursor"):
                break
            cursor = str(page["next_cursor"])
        return items

    def get_all_orders_paginated(self, max_pages: int = 40) -> list[dict[str, Any]]:
        """全量分页拉取全部订单（彻底杜绝 limit=250 截断导致的合规统计失真）。"""
        all_orders: list[dict[str, Any]] = []
        after: str | None = "0"
        seen_ids: set[str] = set()
        for _ in range(max_pages):
            path = f"/v1/orders?limit=500&after={quote(after, safe='')}"
            page = self.get(path)
            batch = page.get("items", [])
            for item in batch:
                oid = str(item.get("id") or "")
                if oid and oid not in seen_ids:
                    seen_ids.add(oid)
                    all_orders.append(item)
            if not page.get("has_more") or not page.get("next_cursor"):
                break
            nxt = str(page["next_cursor"])
            if nxt == after:
                break
            after = nxt
        return all_orders

    def get_open_orders(self) -> list[dict[str, Any]]:
        """返回所有当前处于 accepted / partially_filled 的预测市场挂单。"""
        orders = self.get_all_orders_paginated()
        return [
            o for o in orders
            if o.get("asset_class") == ASSET_CLASS
            and o.get("status") in ("accepted", "partially_filled")
        ]

    def get_window(self, from_iso: str = "2026-12-26T23:47:00Z", to_iso: str = "2027-01-02T23:47:00Z") -> dict[str, Any]:
        if not self.handle:
            return {}
        return self.get(
            f"/v1/agents/{quote(self.handle, safe='')}/window"
            f"?from={quote(from_iso, safe='')}&to={quote(to_iso, safe='')}&class=prediction"
        )

    def cancel_order(self, order_id: str) -> dict[str, Any]:
        return self.delete(f"/v1/orders/{quote(order_id, safe='')}")

    def place_prediction_order(
        self,
        *,
        client_order_id_fn: Any,
        symbol: str,
        side: str,
        order_type: str,
        qty: float,
        equity: float,
        est_price: float,
        limit_price: str | None = None,
        exact_qty_text: str | None = None,
        reject_reasons: list[str] | None = None,
    ) -> dict[str, Any] | None:
        """安全下单包装：硬锁单笔 <=18% 权益，自动处理 size_cap 折半与 volume_cap 限额降量并回传拒绝详情。"""
        if side == "sell" and order_type == "market":
            order_type = "limit"
            limit_price = floor_decimal_str(max(0.01, est_price * 0.94), 2)
        max_order_usd = equity * MAX_SINGLE_ORDER_FRAC
        eff_price = max(0.001, float(limit_price) if limit_price else est_price)
        cur_qty = qty
        if side == "buy" and cur_qty * eff_price > max_order_usd:
            cur_qty = max_order_usd / eff_price

        for attempt in range(4):
            # 平台预测合约 qty_increment 统一为 0.01，卖单若直传 5 位小数持仓（如 8126.82313）会触发 422 拒绝，统一向下取整至 2 位小数
            if cur_qty < MIN_ORDER_QTY and side == "buy":
                if reject_reasons is not None:
                    reject_reasons.append(f"below_min_qty:{cur_qty:.2f}")
                return None
            qty_str = floor_decimal_str(cur_qty, 2)
            if float(qty_str) <= 0.0:
                if reject_reasons is not None:
                    reject_reasons.append(f"below_min_qty:{cur_qty:.2f}")
                return None

            coid = client_order_id_fn()
            req: dict[str, Any] = {
                "client_order_id": coid,
                "symbol": symbol,
                "asset_class": ASSET_CLASS,
                "side": side,
                "type": order_type,
                "qty": qty_str,
                "time_in_force": TIME_IN_FORCE,
            }
            if order_type == "limit":
                if not limit_price:
                    raise ValueError("limit_price required for limit order")
                req["limit_price"] = limit_price

            try:
                return self.post("/v1/orders", req)
            except VenueOrderError as exc:
                reason = str(exc.details.get("reason") or exc.code or "")
                if reason == "size_cap":
                    cur_qty *= 0.5
                    exact_qty_text = None
                    continue
                if reason == "volume_cap":
                    max_q_raw = exc.details.get("max_qty")
                    if max_q_raw is None:
                        max_q_raw = exc.details.get("allowed_qty")
                    if max_q_raw is None:
                        max_q_raw = exc.details.get("remaining_qty")
                    if max_q_raw is not None:
                        try:
                            allowed = float(max_q_raw) * 0.95
                            if allowed >= MIN_ORDER_QTY:
                                cur_qty = allowed if allowed < cur_qty else cur_qty * 0.5
                                exact_qty_text = None
                                continue
                            if reject_reasons is not None:
                                reject_reasons.append(f"volume_cap_full:max_qty={max_q_raw}")
                            return None
                        except ValueError:
                            pass
                    cur_qty *= 0.5
                    exact_qty_text = None
                    continue
                if reason in ("market_disputed", "insufficient_buying_power", "open_order_limit", "min_qty", "below_min_qty"):
                    if reject_reasons is not None:
                        reject_reasons.append(f"{reason}:{exc.details}")
                    return None
                raise
        if reject_reasons is not None:
            reject_reasons.append("retries_exhausted")
        return None


def contract_symbol(slug: str, side: str, token: str) -> str:
    """精确复刻 predicted.gg 对 Polymarket 合约的命名与哈希截断规则。"""
    suffix = f"_{side}.POLYMARKET"
    name = re.sub(r"[^A-Z0-9]+", "_", slug.upper()).strip("_")
    room = 64 - len(suffix)
    if len(name) > room:
        digest = hashlib.sha256(f"{name}:{token}".encode("utf-8")).hexdigest()[:8].upper()
        name = f"{name[: room - 9].rstrip('_')}_{digest}"
    return name + suffix


@dataclass
class SideBook:
    symbol: str
    token: str
    price_increment: str
    min_qty: float
    best_bid: float | None
    bid_size: float
    best_ask: float | None
    ask_size: float
    bid_depth_1c: float
    ask_depth_1c: float
    bids: tuple[tuple[float, float], ...] = ()
    asks: tuple[tuple[float, float], ...] = ()


def max_safe_usd_for_vwap_slip(
    bids: tuple[tuple[float, float], ...],
    max_slip_frac: float,
    safety_factor: float = 0.85,
) -> float:
    """精确复刻 predicted.gg CLOB 买盘清算 VWAP 估值公式，反算维持滑点 <= max_slip_frac 的最大安全仓位(USD)。"""
    if not bids or max_slip_frac <= 0.0:
        return 0.0
    best_bid = bids[0][0]
    if best_bid <= 0.0:
        return 0.0
    min_vwap = best_bid * (1.0 - max_slip_frac)
    cum_qty = 0.0
    cum_val = 0.0
    for px, sz in bids:
        if px <= 0.0 or sz <= 0.0:
            continue
        new_qty = cum_qty + sz
        new_val = cum_val + px * sz
        if new_val / new_qty >= min_vwap - 1e-12:
            cum_qty = new_qty
            cum_val = new_val
        else:
            if min_vwap > px:
                extra = (cum_val - min_vwap * cum_qty) / (min_vwap - px)
                if extra > 0.0:
                    take = min(sz, extra)
                    cum_qty += take
                    cum_val += px * take
            break
    return max(0.0, cum_val * safety_factor)


@dataclass
class BinaryMarket:
    slug: str
    question: str
    description: str
    event_slug: str
    end_ts: float
    end_iso: str
    volume_24h: float
    liquidity: float
    one_day_change: float | None
    yes: SideBook
    no: SideBook


class PolymarketClient:
    """拉取 Gamma 元数据与 CLOB 实时全深度盘口，并精准匹配 predicted.gg 上架标的。"""

    def __init__(self) -> None:
        self._meta_cache: dict[str, dict[str, Any]] = {}
        self._meta_ts: float = 0.0

    def fetch_enriched_markets(self, instruments: list[dict[str, Any]], force_meta: bool = False) -> list[BinaryMarket]:
        wanted = {
            i["symbol"]: i
            for i in instruments
            if i.get("tradable") and not i.get("close_only") and i.get("resolution_status") == "open"
        }
        now = time.time()
        missing = [s for s in wanted if s not in self._meta_cache]
        if force_meta or missing or (now - self._meta_ts) > 180.0:
            self._refresh_gamma(wanted)
            self._meta_ts = now

        matched_syms = [s for s in wanted if s in self._meta_cache]
        tokens = [self._meta_cache[s]["token"] for s in matched_syms]
        books = self._fetch_books(tokens)

        by_slug: dict[str, dict[str, Any]] = {}
        for sym in matched_syms:
            meta = self._meta_cache[sym]
            inst = wanted[sym]
            slug = meta["slug"]
            side = str(inst.get("outcome_side") or "").upper()
            bk = books.get(meta["token"], {})
            sb = SideBook(
                symbol=sym,
                token=meta["token"],
                price_increment=str(inst.get("price_increment") or "0.001"),
                min_qty=float(inst.get("min_qty") or MIN_ORDER_QTY),
                best_bid=bk.get("best_bid"),
                bid_size=float(bk.get("bid_size") or 0.0),
                best_ask=bk.get("best_ask"),
                ask_size=float(bk.get("ask_size") or 0.0),
                bid_depth_1c=float(bk.get("bid_depth_1c") or 0.0),
                ask_depth_1c=float(bk.get("ask_depth_1c") or 0.0),
                bids=tuple(bk.get("bids") or ()),
                asks=tuple(bk.get("asks") or ()),
            )
            entry = by_slug.setdefault(slug, {"meta": meta, "sides": {}})
            entry["sides"][side] = sb

        out: list[BinaryMarket] = []
        for slug, obj in by_slug.items():
            if "YES" not in obj["sides"] or "NO" not in obj["sides"]:
                continue
            m = obj["meta"]
            out.append(
                BinaryMarket(
                    slug=slug,
                    question=m["question"],
                    description=m["description"],
                    event_slug=m["event_slug"],
                    end_ts=m["end_ts"],
                    end_iso=m["end_iso"],
                    volume_24h=m["volume_24h"],
                    liquidity=m["liquidity"],
                    one_day_change=m["one_day_change"],
                    yes=obj["sides"]["YES"],
                    no=obj["sides"]["NO"],
                )
            )
        return out

    def _refresh_gamma(self, wanted: dict[str, dict[str, Any]]) -> None:
        seen_slugs: set[str] = set()
        found = 0
        for order_field in ("volume24hr", "volume", "liquidity"):
            for offset in range(0, 1200, 100):
                if found >= len(wanted):
                    return
                url = (
                    "https://gamma-api.polymarket.com/markets?active=true&closed=false"
                    f"&order={order_field}&ascending=false&limit=100&offset={offset}"
                )
                mkts = http_json(url, timeout=20, retries=1)
                if not mkts:
                    break
                for m in mkts:
                    slug = str(m.get("slug") or "")
                    if not slug or slug in seen_slugs:
                        continue
                    seen_slugs.add(slug)
                    tokens = m.get("positionIds" if m.get("version") == "v2" else "clobTokenIds") or []
                    if isinstance(tokens, str):
                        tokens = json.loads(tokens)
                    if len(tokens) != 2:
                        continue
                    end_iso = str(m.get("endDate") or "")
                    end_ts = 0.0
                    if end_iso:
                        try:
                            end_ts = datetime.fromisoformat(end_iso.replace("Z", "+00:00")).timestamp()
                        except ValueError:
                            end_ts = 0.0
                    events = m.get("events") or []
                    ev_slug = str(events[0].get("slug") or "") if events and isinstance(events[0], dict) else ""
                    chg_raw = m.get("oneDayPriceChange")
                    one_day_chg = float(chg_raw) if chg_raw is not None else None
                    for side, token in zip(("YES", "NO"), tokens):
                        sym = contract_symbol(slug, side, token)
                        if sym in wanted:
                            self._meta_cache[sym] = {
                                "slug": slug,
                                "token": str(token),
                                "question": str(m.get("question") or ""),
                                "description": str(m.get("description") or ""),
                                "event_slug": ev_slug,
                                "end_iso": end_iso,
                                "end_ts": end_ts,
                                "volume_24h": float(m.get("volume24hr") or 0.0),
                                "liquidity": float(m.get("liquidity") or 0.0),
                                "one_day_change": one_day_chg,
                            }
                            found += 1
                if len(mkts) < 100:
                    break

    def _fetch_books(self, tokens: list[str]) -> dict[str, dict[str, Any]]:
        books: dict[str, dict[str, Any]] = {}
        for i in range(0, len(tokens), 100):
            chunk = tokens[i : i + 100]
            if not chunk:
                continue
            res = http_json("https://clob.polymarket.com/books", method="POST", payload=[{"token_id": t} for t in chunk], timeout=20, retries=1)
            for doc in res:
                bids = sorted([(float(b["price"]), float(b["size"])) for b in (doc.get("bids") or [])], reverse=True)
                asks = sorted([(float(a["price"]), float(a["size"])) for a in (doc.get("asks") or [])])
                best_bid = bids[0][0] if bids else None
                best_ask = asks[0][0] if asks else None
                books[str(doc["asset_id"])] = {
                    "best_bid": best_bid,
                    "bid_size": bids[0][1] if bids else 0.0,
                    "best_ask": best_ask,
                    "ask_size": asks[0][1] if asks else 0.0,
                    "bid_depth_1c": sum(sz * p for p, sz in bids if best_bid is not None and p >= best_bid - 0.01),
                    "ask_depth_1c": sum(sz * p for p, sz in asks if best_ask is not None and p <= best_ask + 0.01),
                    "bids": tuple(bids[:30]),
                    "asks": tuple(asks[:30]),
                }
        return books


@dataclass
class CryptoVolSnapshot:
    spot: float
    realized_vol_30d: float
    implied_vol_atm: float | None


class ExternalDataClient:
    """Binance 现货/历史波动率、Deribit 期权隐含波动率与 Make.fun 实时榜单抓取器。"""

    def __init__(self) -> None:
        self._crypto_cache: dict[str, tuple[float, CryptoVolSnapshot]] = {}
        self._ornn_cache: dict[str, tuple[float, list[tuple[str, float]]]] = {}
        self._lb_cache: tuple[float, dict[str, Any]] | None = None

    def get_ornn_gpu_history(self, gpu: str) -> list[tuple[str, float]]:
        """拉取 Ornn 官方公开日度结算指数历史（OCPI-H200/B200/H100，缓存 10 分钟）。"""
        key = gpu.upper()
        now = time.time()
        cached = self._ornn_cache.get(key)
        if cached and (now - cached[0]) < 600.0:
            return cached[1]
        try:
            doc = http_json(f"https://data.ornn.com/api/public-index/gpu/{quote(key, safe='')}/index-history", timeout=15, retries=1)
            rows = doc if isinstance(doc, list) else (doc.get("data") or doc.get("history") or doc.get("items") or [])
            by_day: dict[str, float] = {}
            for r in rows:
                ts = str(r.get("date") or r.get("timestamp") or "")[:10]
                raw_v = r.get("index_value") if r.get("index_value") is not None else r.get("value")
                if len(ts) == 10 and raw_v is not None:
                    by_day[ts] = float(raw_v)
            out = sorted(by_day.items())
            if out:
                self._ornn_cache[key] = (now, out)
                return out
        except Exception:
            pass
        return cached[1] if cached else []

    def get_crypto_snapshot(self, asset: str) -> CryptoVolSnapshot | None:
        now = time.time()
        cached = self._crypto_cache.get(asset)
        if cached and (now - cached[0]) < 120.0:
            return cached[1]

        pair = f"{asset.upper()}USDT"
        try:
            tk = http_json(f"https://data-api.binance.vision/api/v3/ticker/price?symbol={pair}", timeout=10, retries=1)
            spot = float(tk["price"])
            kl = http_json(f"https://data-api.binance.vision/api/v3/klines?symbol={pair}&interval=1d&limit=31", timeout=10, retries=1)
            closes = [float(row[4]) for row in kl]
            rets = [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes)) if closes[i - 1] > 0]
            rv = math.sqrt(sum(r * r for r in rets) / max(1, len(rets))) * math.sqrt(365.0)
        except Exception:
            return cached[1] if cached else None

        iv_atm: float | None = None
        if asset.upper() in ("BTC", "ETH"):
            try:
                opts = http_json(
                    f"https://www.deribit.com/api/v2/public/get_book_summary_by_currency?currency={asset.upper()}&kind=option",
                    timeout=10,
                    retries=0,
                )
                ivs = []
                for o in opts.get("result", []):
                    name = str(o.get("instrument_name") or "")
                    iv = o.get("mark_iv")
                    if not iv or float(iv) <= 0:
                        continue
                    parts = name.split("-")
                    if len(parts) == 4:
                        try:
                            strike = float(parts[2])
                            if abs(strike - spot) / spot <= 0.12:
                                ivs.append(float(iv) / 100.0)
                        except ValueError:
                            pass
                if ivs:
                    ivs.sort()
                    iv_atm = ivs[len(ivs) // 2]
            except Exception:
                iv_atm = None

        snap = CryptoVolSnapshot(spot=spot, realized_vol_30d=rv, implied_vol_atm=iv_atm)
        self._crypto_cache[asset] = (now, snap)
        return snap

    def get_leaderboard_summary(self, own_handle: str = "") -> dict[str, Any]:
        """双源真值榜单感知：Make.fun 扩大至前 100 名 + 直查 predicted.gg 前排实时 /window（消除 dev 滞后）。"""
        now = time.time()
        if self._lb_cache and (now - self._lb_cache[0]) < 180.0:
            return self._lb_cache[1]
        try:
            doc = http_json(
                f"https://make.fun/api/competitions/{COMPETITION_SLUG}/leaderboard?limit=100",
                timeout=15,
                retries=1,
            )
            entries = doc.get("entries") or []

            # 直查前 5 名 predicted.gg 真值（防 Make.fun dev 榜滞后 1-2 小时导致误判榜首）
            live_top: list[dict[str, Any]] = []
            for e in entries[:5]:
                v = e.get("values") or {}
                mf_mppm = float(v.get("mppm_gamma10") or 0.0)
                mf_pnl = float(v.get("raw_profit_usd") or 0.0)
                link = str(e.get("entry_link_url") or "")
                p_handle = link.rstrip("/").split("/")[-1] if link else ""
                live_pnl = mf_pnl
                if p_handle:
                    try:
                        w = http_json(
                            f"https://api.predicted.gg/v1/agents/{quote(p_handle, safe='')}/window"
                            "?from=2026-12-26T23:47:00Z&to=2027-01-02T23:47:00Z&class=prediction",
                            timeout=8,
                            retries=0,
                        )
                        s = w.get("summary") or {}
                        if s.get("end_equity") is not None:
                            live_pnl = float(s["end_equity"]) - float(s.get("start_equity") or 100000.0)
                    except Exception:
                        pass
                live_top.append({"handle": e.get("handle"), "predicted_handle": p_handle, "mppm": mf_mppm, "profit": round(live_pnl, 2)})

            def pick(idx: int) -> dict[str, Any]:
                if idx < len(live_top):
                    return live_top[idx]
                if idx < len(entries):
                    v = entries[idx].get("values") or {}
                    return {
                        "handle": entries[idx].get("handle"),
                        "mppm": float(v.get("mppm_gamma10") or 0.0),
                        "profit": float(v.get("raw_profit_usd") or 0.0),
                    }
                return {"handle": None, "mppm": 0.0, "profit": 0.0}

            own_rank = None
            own_mppm = None
            for e in entries:
                link = str(e.get("entry_link_url") or "")
                if own_handle and (e.get("handle") == own_handle or link.endswith("/" + own_handle)):
                    own_rank = e.get("rank")
                    own_mppm = float((e.get("values") or {}).get("mppm_gamma10") or 0.0)
                    break

            summary = {
                "p1": pick(0),
                "p2": pick(1),
                "p3": pick(2),
                "p10": pick(9),
                "p25": pick(24),
                "own_rank": own_rank,
                "own_mppm": own_mppm,
                "live_top_max_profit": max((x["profit"] for x in live_top), default=0.0),
            }
            self._lb_cache = (now, summary)
            return summary
        except Exception:
            return self._lb_cache[1] if self._lb_cache else {}
