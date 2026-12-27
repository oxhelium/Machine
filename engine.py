from __future__ import annotations
import asyncio, logging, threading, time, random, json, re
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo
from eth_account import Account
import deepx_sdk as dx
from config import settings, SYMBOLS, MARKET_IDS, QUOTE_DECIMALS, LOW_EQUITY_SYMBOLS, MANUAL_RANGES

log = logging.getLogger("machine")
class NonceAllocator:
    """Tiny critical section only for unique timestamp nonce allocation; never wraps network I/O."""
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._last = 0
    def next(self) -> int:
        with self._lock:
            now = int(time.time() * 1000)
            self._last = max(now, self._last + 1)
            return self._last

class MachineEngine:
    def __init__(self) -> None:
        self.api: dx.ApiClient | None = None
        self.async_chain: dx.AsyncChainClient | None = None
        self.sync_clients: dict[str, dx.ChainClient] = {}
        self.workers: dict[str, asyncio.Task] = {}
        self.enabled = {s: True for s in SYMBOLS}
        self.range_min = settings.default_min_notional
        self.range_max = settings.default_max_notional
        self.status: dict[str, dict[str, Any]] = {s: {"state":"starting","last_error":None,"market_id":None} for s in SYMBOLS}
        self.logs: list[dict[str, str]] = []
        self.nonces = NonceAllocator()
        self._stop = asyncio.Event()
        self._supervisor: asyncio.Task | None = None
        self._account_task: asyncio.Task | None = None
        self._started = False
        self.wallet = settings.wallet_address
        self.equity: Decimal | None = None
        self.total_volume: Decimal | None = None
        self.weekly_volume: Decimal | None = None
        self.quota: dict[str, Any] = {}
        self.live = bool(settings.enable_live_trading)
        self.startup_reconciled = False
        self.market_cache: dict[str, Any] = {}
        self.last_position_side: dict[str, bool] = {}
        self.next_side_by_symbol = {s: s in {"BTC", "SOL", "HYPE", "ZEC"} for s in SYMBOLS}
        self._flat_check_lock = asyncio.Lock()
        self._last_flat_check = 0.0
        # Keep transaction tickets whose outcome is uncertain; never duplicate-submit.
        self.uncertain_orders: dict[str, Any] = {}
        self.reconcile_hold_until: dict[str, float] = {}
        self._weekly_volume_last_fetch = 0.0

    @staticmethod
    def _short_message(message: str, level: str = "ERROR") -> str:
        raw = str(message or "").replace("\n", " ").strip()
        lowered = raw.lower()
        match = re.search(r"chain error\s+(\d+_\d+)\s+\\(([^)]+)\\)", raw, re.I)
        if match:
            return f"Chain error {match.group(1)} ({match.group(2)})"
        if "submissiontimeout" in lowered or "submission_timeout" in lowered:
            return "Submit timeout — checking transaction"
        if "inclusiontimeout" in lowered or "inclusion_timeout" in lowered:
            return "Inclusion timeout — checking transaction"
        if "finalizationtimeout" in lowered or "finalization_timeout" in lowered:
            return "Finalization timeout — checking transaction"
        if "ordernotfound" in lowered or "order not found" in lowered:
            return "Chain error 22_13 (OrderNotFound)"
        if "outcome unknown" in lowered or "outcome uncertain" in lowered:
            return "Transaction outcome unknown — reconciling"
        if level == "WARNING":
            if "private_key" in lowered or "subaccount" in lowered:
                return "Host configuration missing"
            if "retry" in lowered or "reconnect" in lowered:
                return "Connection retry scheduled"
        raw = re.sub(r"0x[a-fA-F0-9]{16,}", "[tx]", raw)
        raw = re.sub(r"https?://\S+", "[endpoint]", raw)
        raw = re.sub(r"\s+", " ", raw)
        raw = raw.split(" Traceback", 1)[0].split(" | ", 1)[0].strip()
        if ":" in raw and len(raw) > 72:
            raw = raw.split(":", 1)[0].strip()
        return (raw or ("Warning" if level == "WARNING" else "Execution error"))[:64]

    def add_log(self, level: str, symbol: str, message: str) -> None:
        event = "Error" if level == "ERROR" else "Warning" if level == "WARNING" else "System"
        display_message = self._short_message(message, level)
        item = {"time": time.strftime("%H:%M:%S"), "level": level, "symbol": symbol,
                "message": display_message, "event": event}
        self.logs.append(item)
        self.logs[:] = self.logs[-50:]
        getattr(log, level.lower() if level.lower() in ("info","warning","error") else "info")("%s %s %s", symbol, level, display_message)

    @staticmethod
    def _format_raw(raw: int, decimals: int, step_raw: int) -> str:
        value = Decimal(int(raw)) / (Decimal(10) ** int(decimals))
        step = Decimal(int(step_raw)) / (Decimal(10) ** int(decimals))
        precision = max(0, -step.normalize().as_tuple().exponent)
        return f"{value:,.{precision}f}"

    def _add_trade_log(self, event: str, symbol: str, side_long: bool,
                       market: Any, price_raw: int, size_raw: int) -> None:
        quote_dec = int(getattr(market, "quote_decimal", None) or QUOTE_DECIMALS)
        base_dec = int(market.base_decimal)
        price = self._format_raw(price_raw, quote_dec, int(market.order_spec.tick_size))
        quantity = self._format_raw(size_raw, base_dec, int(market.order_spec.step_size))
        self.logs.append({
            "time": time.strftime("%H:%M:%S"), "level": "TRADE",
            "event": event, "side": "LONG" if side_long else "SHORT",
            "symbol": symbol, "price": price, "quantity": quantity,
            "message": f"{event} {symbol}",
        })
        self.logs[:] = self.logs[-50:]
        log.info("%s %s %s %s price=%s quantity=%s", symbol, event, "LONG" if side_long else "SHORT", event, price, quantity)

    @staticmethod
    def _week_start_ms() -> tuple[int, int]:
        tz = ZoneInfo(settings.weekly_timezone)
        now = datetime.now(tz)
        start = now.replace(hour=settings.weekly_start_hour, minute=0, second=0, microsecond=0)
        days_back = (now.weekday() - settings.weekly_start_weekday) % 7
        start -= timedelta(days=days_back)
        if now < start:
            start -= timedelta(days=7)
        return int(start.timestamp() * 1000), int(now.timestamp() * 1000)

    async def _weekly_volume_from_trades(self) -> Decimal:
        start_ms, end_ms = self._week_start_ms()
        subaccounts = [settings.subaccount]
        try:
            response = await asyncio.to_thread(self.api.v1.account.wallet_subaccounts, address=self.wallet)
            payload = response.get("data", response) if isinstance(response, dict) else response
            records = payload.get("items", payload.get("subaccounts", payload)) if isinstance(payload, dict) else payload
            if isinstance(records, list):
                addresses = []
                for item in records:
                    if isinstance(item, str):
                        addresses.append(item)
                    elif isinstance(item, dict):
                        address = item.get("address") or item.get("subaccount") or item.get("subaccountAddress")
                        if address:
                            addresses.append(str(address))
                if addresses:
                    subaccounts = list(dict.fromkeys(addresses))
        except Exception:
            self.add_log("WARNING", "ACCOUNT", "Wallet subaccounts unavailable; weekly volume uses configured subaccount only")

        total = Decimal(0)
        for address in subaccounts:
            for endpoint in ("subaccount_perp_trades", "subaccount_spot_trades"):
                cursor = None
                for _ in range(20):
                    kwargs = {"address": address, "limit": 500, "start_time": start_ms, "end_time": end_ms}
                    if cursor:
                        kwargs["cursor"] = cursor
                    method = getattr(self.api.v1.account, endpoint)
                    response = await asyncio.to_thread(method, **kwargs)
                    # DeepX may place pagination beside a top-level data array,
                    # or inside data as {trades, hasMore, nextCursor}. Preserve both.
                    outer = response if isinstance(response, dict) else {}
                    payload = outer.get("data", response) if isinstance(response, dict) else response
                    if isinstance(payload, list):
                        items, meta = payload, outer
                    elif isinstance(payload, dict):
                        items = payload.get("trades") or payload.get("items") or payload.get("results") or payload.get("data") or []
                        meta = payload
                    else:
                        raise ValueError(f"{endpoint} returned an unsupported response")
                    next_cursor = meta.get("nextCursor") or meta.get("next_cursor") or outer.get("nextCursor") or outer.get("next_cursor")
                    page_flag = None
                    for source in (meta, outer):
                        for key in ("hasMore", "has_more", "hasNext", "has_next"):
                            if key in source:
                                page_flag = source[key]
                                break
                        if page_flag is not None:
                            break
                    has_next = bool(page_flag) if page_flag is not None else bool(next_cursor)
                    if not isinstance(items, list):
                        raise ValueError(f"{endpoint} returned invalid trade rows")
                    for trade in items:
                        if not isinstance(trade, dict):
                            continue
                        quote_value = trade.get("quoteQty") if endpoint == "subaccount_spot_trades" else None
                        if quote_value in (None, ""):
                            quote_value = next((trade.get(k) for k in ("quoteAmount", "notional", "quoteVolume") if trade.get(k) not in (None, "")), None)
                        if quote_value not in (None, ""):
                            total += Decimal(str(quote_value))
                        else:
                            price = next((trade.get(k) for k in ("price", "fillPrice", "avgPrice") if trade.get(k) not in (None, "")), None)
                            qty = next((trade.get(k) for k in ("qty", "quantity", "size", "filledQty") if trade.get(k) not in (None, "")), None)
                            if price is None or qty is None:
                                raise ValueError(f"{endpoint} trade missing price/qty")
                            total += Decimal(str(price)) * Decimal(str(qty))
                    if not has_next:
                        break
                    if not next_cursor:
                        raise ValueError(f"{endpoint} indicates more pages but has no nextCursor")
                    cursor = str(next_cursor)
                else:
                    raise ValueError(f"{endpoint} pagination exceeded 20 pages")
        return total

    async def start(self) -> None:
        """Start the host-independent supervisor; it retries RPC connection after boot/restart."""
        if self._started:
            return
        self._started = True
        if not settings.private_key or not settings.subaccount:
            self.add_log("WARNING","SYSTEM","Worker supervisor started but PRIVATE_KEY/SUBACCOUNT are missing; configure host secrets to connect.")
            return
        if not self.wallet:
            self.wallet = Account.from_key(settings.private_key).address
        self._supervisor = asyncio.create_task(self._supervise(), name="machine-supervisor")
        self.add_log("INFO","SYSTEM","Automatic worker supervisor started; reconnect is enabled.")

    async def _supervise(self) -> None:
        delay = 1.0
        while not self._stop.is_set():
            try:
                self.api = dx.ApiClient(net=settings.net, private_key=settings.private_key, timeout=int(settings.api_timeout))
                self.async_chain = dx.AsyncChainClient(
                    net=settings.net, substrate_ws=settings.substrate_ws,
                    private_key=settings.private_key, subaccount=settings.subaccount,
                )
                await self.async_chain.connect()
                self.sync_clients = {
                    symbol: dx.ChainClient(
                        net=settings.net, substrate_ws=settings.substrate_ws,
                        private_key=settings.private_key, subaccount=settings.subaccount,
                        wait_for_finalized=False,
                    )
                    for symbol in SYMBOLS
                }
                self.add_log("INFO","SYSTEM",f"Connected to DeepX {settings.net}; live execution is {'ENABLED' if self.live else 'DISABLED'}.")
                await self._load_markets()
                try:
                    await self._refresh_account_once()
                except Exception as exc:
                    self.add_log("ERROR","ACCOUNT",f"Initial account refresh failed; exits still run, new entries wait for equity: {type(exc).__name__}: {exc}")
                if self.live:
                    await self._startup_reconcile()
                self.workers = {
                    symbol: asyncio.create_task(self._worker_guard(symbol), name=f"worker-{symbol}")
                    for symbol in SYMBOLS
                }
                self._account_task = asyncio.create_task(self.account_loop(), name="account-loop")
                delay = 1.0
                await asyncio.gather(*self.workers.values(), self._account_task)
                if not self._stop.is_set():
                    raise RuntimeError("Worker session ended unexpectedly")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.add_log("ERROR","SYSTEM",f"Connection/session failed; retrying in {delay:g}s: {type(exc).__name__}: {exc}")
            finally:
                for task in self.workers.values():
                    if not task.done():
                        task.cancel()
                if self._account_task and not self._account_task.done():
                    self._account_task.cancel()
                await asyncio.gather(*self.workers.values(), *( [self._account_task] if self._account_task else []), return_exceptions=True)
                self.workers.clear()
                self._account_task = None
                for client in self.sync_clients.values():
                    try: client.close()
                    except Exception: pass
                self.sync_clients.clear()
                if self.async_chain:
                    try: await self.async_chain.close()
                    except Exception: pass
                self.async_chain = None
            if not self._stop.is_set():
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30.0)

    async def stop(self) -> None:
        self._stop.set()
        if self._supervisor and not self._supervisor.done():
            self._supervisor.cancel()
            await asyncio.gather(self._supervisor, return_exceptions=True)
        self.workers.clear()

    def _portfolio(self) -> dict[str, Any]:
        assert self.api
        return self.api.v1.account.subaccount_portfolio(address=settings.subaccount)

    @staticmethod
    def _extract_equity(payload: Any) -> Decimal:
        if isinstance(payload, dict) and "data" in payload: payload = payload["data"]
        if not isinstance(payload, dict): raise ValueError("Portfolio response is not an object")
        for key in ("accountEquity","account_equity","equity"):
            if payload.get(key) not in (None, ""): return Decimal(str(payload[key]))
        # Only reconstruct when every required component is explicitly present.
        aliases = {
            "deposits":("deposits","totalDeposits","depositValue"),
            "borrows":("borrows","totalBorrows","borrowValue"),
            "unsettled_pnl":("unsettledPnl","unsettled_pnl","unrealizedPnl"),
            "funding":("funding","fundingPayment","pendingFunding"),
        }
        found: dict[str, Decimal] = {}
        for target, keys in aliases.items():
            key = next((k for k in keys if k in payload and payload[k] is not None), None)
            if key is None: raise ValueError(f"Portfolio lacks explicit accountEquity and required {target} field")
            found[target] = Decimal(str(payload[key]))
        return found["deposits"] - found["borrows"] + found["unsettled_pnl"] + found["funding"]

    async def _refresh_account_once(self) -> None:
        p = await asyncio.to_thread(self._portfolio)
        self.equity = self._extract_equity(p)
        q = await asyncio.to_thread(self.api.v1.account.wallet_quota, address=self.wallet)
        self.quota = q.get("data", q) if isinstance(q,dict) else {"raw":str(q)}
        summary = await asyncio.to_thread(self.api.v1.account.quota_summary, wallet=self.wallet)
        data = summary.get("data", summary) if isinstance(summary,dict) else {}
        self.total_volume = Decimal(str(data["totalVolumeUsd"])) if data.get("totalVolumeUsd") is not None else None
        weekly = next((data.get(key) for key in ("weeklyVolumeUsd", "weekly_volume_usd", "weekVolumeUsd") if isinstance(data, dict) and data.get(key) not in (None, "")), None)
        if weekly is not None:
            self.weekly_volume = Decimal(str(weekly))
            self._weekly_volume_last_fetch = time.monotonic()
        elif time.monotonic() - self._weekly_volume_last_fetch >= 30 or self.weekly_volume is None:
            try:
                # Aggregate both perp and spot fills across wallet subaccounts.
                self.weekly_volume = await self._weekly_volume_from_trades()
            except Exception as exc:
                self.add_log("WARNING", "ACCOUNT", f"Weekly volume unavailable: {type(exc).__name__}: {exc}")
            finally:
                self._weekly_volume_last_fetch = time.monotonic()

    async def account_loop(self) -> None:
        while not self._stop.is_set():
            try:
                await self._refresh_account_once()
            except Exception as exc:
                self.add_log("ERROR","ACCOUNT",f"Account refresh failed: {type(exc).__name__}: {exc}")
            await asyncio.sleep(5)

    def effective_mode(self) -> str:
        return "LOW" if self.equity is not None and self.equity < settings.equity_threshold else "HIGH"

    def effective_symbols(self) -> tuple[str, ...]:
        if self.effective_mode() == "LOW": return LOW_EQUITY_SYMBOLS
        return tuple(s for s in SYMBOLS if self.enabled.get(s, False))

    def effective_notional(self, symbol: str) -> Decimal:
        if self.effective_mode() == "LOW":
            if self.equity is None: raise ValueError("Equity unavailable; refusing to size")
            return self.equity * settings.low_equity_leverage * settings.low_equity_utilization / Decimal(4)
        return (self.range_min + self.range_max) / 2

    async def _worker_guard(self, symbol: str) -> None:
        while not self._stop.is_set():
            try:
                await self._worker_cycle(symbol)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.status[symbol]["state"] = "error"
                self.status[symbol]["last_error"] = f"{type(exc).__name__}: {exc}"
                self.add_log("ERROR",symbol,self.status[symbol]["last_error"])
                # Per-symbol backoff only; other workers are not delayed.
                await asyncio.sleep(min(2.0, settings.poll_seconds * 2))

    async def _worker_cycle(self, symbol: str) -> None:
        if await self._resolve_uncertain_order(symbol):
            return
        hold_until = self.reconcile_hold_until.get(symbol, 0.0)
        if time.monotonic() < hold_until:
            self.status[symbol]["state"] = "reconciling transaction"
            return
        if not self.api or not self.async_chain:
            self.status[symbol]["state"] = "not_configured"
            await asyncio.sleep(1)
            return
        # Resolve each market once per connection from SDK metadata.
        market = self.market_cache.get(symbol)
        if market is None:
            market = await asyncio.to_thread(self.sync_clients[symbol].perp_market.perp_markets, market_id=MARKET_IDS[symbol])
            self.market_cache[symbol] = market
        market_id = int(market.id)
        tick = Decimal(str(market.order_spec.tick_size))
        step = Decimal(str(market.order_spec.step_size))
        min_qty = Decimal(str(market.order_spec.min_order_size))
        if tick <= 0 or step <= 0 or min_qty <= 0:
            raise ValueError("SDK returned invalid on-chain order specification; trading paused")
        self.status[symbol].update({"state":"running","market_id":market_id,"tick_size":str(tick),"step_size":str(step),"min_order_size":str(min_qty),"mark_price_raw":str(market.mark_price),"base_decimal":market.base_decimal})
        mark_raw = await asyncio.to_thread(
            self.sync_clients[symbol].perp_market.mark_price_for, market_id=market_id
        )
        self.status[symbol]["mark_price_raw"] = str(mark_raw)
        await self._manage_symbol(symbol, market_id, tick, step, min_qty, market, int(mark_raw))

    async def _load_markets(self) -> None:
        for symbol in SYMBOLS:
            market = await asyncio.to_thread(
                self.sync_clients[symbol].perp_market.perp_markets, market_id=MARKET_IDS[symbol]
            )
            spec = market.order_spec
            if int(spec.tick_size) <= 0 or int(spec.step_size) <= 0 or int(spec.min_order_size) <= 0:
                raise ValueError(f"{symbol}: invalid market tick/step/minimum")
            quote_decimal = getattr(market, "quote_decimal", None)
            if quote_decimal is None:
                # This SDK revision decodes quote_decimal as None for perpMarkets;
                # DeepX perpetuals are USDC-quoted (6 decimals).
                quote_decimal = QUOTE_DECIMALS
            self.market_cache[symbol] = market
            self.status[symbol].update({
                "market_id": int(market.id), "tick_size": str(spec.tick_size),
                "step_size": str(spec.step_size), "min_order_size": str(spec.min_order_size),
                "base_decimal": int(market.base_decimal),
                "quote_decimal": int(quote_decimal),
            })

    async def _positions_orders(self, symbol: str, market_id: int):
        client = self.sync_clients[symbol].perp_market
        positions, active_orders = await asyncio.gather(
            asyncio.to_thread(client.user_perp_positions, user=settings.subaccount, market_ids=[market_id]),
            asyncio.to_thread(client.user_active_orders, user=settings.subaccount),
        )
        position = next((p for p in positions if int(p.market_id) == market_id and int(p.base_asset_amount) != 0), None)
        active = [o for o in active_orders if int(o.market_id) == market_id]
        async def read_detail(order_id: int):
            try:
                return await asyncio.to_thread(client.order_info, user=settings.subaccount, order_id=order_id)
            except Exception as exc:
                message = str(exc).lower()
                if "order not found" in message or "22_13" in message or "ordernotfound" in message:
                    return None
                raise
        details = await asyncio.gather(*[read_detail(int(o.order_id)) for o in active])
        missing_ids = {int(active[i].order_id) for i, item in enumerate(details) if item is None}
        if missing_ids:
            active_again = await asyncio.to_thread(client.user_active_orders, user=settings.subaccount)
            still_active = {int(o.order_id) for o in active_again if int(o.market_id) == market_id}
            unresolved = missing_ids.intersection(still_active)
            if unresolved:
                raise RuntimeError(f"{symbol}: active order details unresolved for IDs {sorted(unresolved)}")
        return position, [item for item in details if item is not None]

    async def _resolve_uncertain_order(self, symbol: str) -> bool:
        pending = self.uncertain_orders.get(symbol)
        if pending is None:
            return False
        try:
            result = await pending.executed(timeout=1.0)
        except Exception as exc:
            state = getattr(getattr(pending, "state", None), "value", str(getattr(pending, "state", ""))).lower()
            if bool(getattr(pending, "safe_to_retry", False)) or state in {"failed", "not_included"}:
                self.uncertain_orders.pop(symbol, None)
                self.reconcile_hold_until[symbol] = time.monotonic() + 2.0
                self.add_log("WARNING", symbol, f"Transaction outcome resolved as {state or 'not submitted'}; rechecking account state before another order.")
                return True
            self.status[symbol]["state"] = "transaction pending"
            self.status[symbol]["last_error"] = f"{type(exc).__name__}: {exc}"
            return True
        self.uncertain_orders.pop(symbol, None)
        self.reconcile_hold_until[symbol] = time.monotonic() + 2.0
        self.add_log("INFO", symbol, f"Previously timed-out transaction reconciled successfully; account state will be refreshed before another order. Result={result}")
        return True

    async def _cancel_order(self, market_id: int, order_id: int) -> None:
        symbol = next((s for s in SYMBOLS if MARKET_IDS[s] == int(market_id)), "SYSTEM")
        pending = await self.async_chain.perp_market.cancel_order(
            market_id=int(market_id), order_id=int(order_id), fast_cancel=True
        )
        try:
            await pending.executed()
        except Exception as exc:
            tracked = getattr(exc, "pending", None) or pending
            if not bool(getattr(tracked, "safe_to_retry", False)):
                self.uncertain_orders[symbol] = tracked
                self.add_log("ERROR", symbol, f"Cancel outcome uncertain; retry blocked until SDK transaction reconciliation. {type(exc).__name__}: {exc}")
            raise

    def _post_only(self) -> int:
        return int(settings.high_post_only) if self.effective_mode() == "HIGH" else 0

    @staticmethod
    def _side(order) -> bool:
        return bool(order.is_long)

    def _price_for(self, market, mark: int, side_long: bool, ticks: int = 2) -> int:
        tick = int(market.order_spec.tick_size)
        if tick <= 0 or mark <= 0:
            raise ValueError("Invalid mark price/tick")
        if side_long:
            mark_tick = (mark // tick) * tick
            price = max(tick, mark_tick - ticks * tick)
        else:
            mark_tick = ((mark + tick - 1) // tick) * tick
            price = mark_tick + ticks * tick
        if abs(price - mark) > int(settings.max_mark_ticks) * tick:
            raise ValueError("Target price exceeds the 3-tick mark-price limit")
        return price

    def _entry_size(self, symbol: str, market, mark_raw: int) -> int:
        if self.equity is None or self.equity <= 0:
            raise ValueError("Account equity unavailable")
        if self.effective_mode() == "LOW":
            notional = self.equity * settings.low_equity_leverage * settings.low_equity_utilization / Decimal(4)
        else:
            cents = random.randint(int(self.range_min * 100), int(self.range_max * 100))
            notional = Decimal(cents) / Decimal(100)
        base_dec = int(market.base_decimal)
        quote_decimal = getattr(market, "quote_decimal", None)
        quote_dec = int(QUOTE_DECIMALS if quote_decimal is None else quote_decimal)
        mark = Decimal(int(mark_raw)) / (Decimal(10) ** quote_dec)
        if mark <= 0:
            raise ValueError(f"{symbol}: invalid mark price")
        raw = (notional / mark * (Decimal(10) ** base_dec))
        step = int(market.order_spec.step_size)
        qty = (int(raw) // step) * step
        minimum = int(market.order_spec.min_order_size)
        if qty < minimum:
            raise ValueError(f"{symbol}: computed quantity below market minimum")
        return qty

    async def _place_order(self, symbol: str, market, side_long: bool, size: int, price: int, closing: bool) -> None:
        pending = None
        try:
            pending = await self.async_chain.perp_market.place_order(
                market_id=int(market.id), side=side_long, size=int(size), price=int(price),
                order_type="limit", reduce_only=bool(closing), post_only=self._post_only(),
            )
            result = await pending.executed(timeout=20.0)
        except Exception as exc:
            tracked = getattr(exc, "pending", None) or pending
            if tracked is not None and not bool(getattr(tracked, "safe_to_retry", False)):
                self.uncertain_orders[symbol] = tracked
                snap = tracked.snapshot() if callable(getattr(tracked, "snapshot", None)) else None
                tx_hash = getattr(snap, "tx_hash", None) or getattr(tracked, "tx_hash", "unknown")
                self.status[symbol]["state"] = "transaction pending"
                self.add_log("ERROR", symbol, f"Order outcome UNKNOWN; duplicate submission blocked pending reconciliation. tx={tx_hash}; {type(exc).__name__}: {exc}")
                return
            raise
        self._add_trade_log("Close" if closing else "Open", symbol, side_long, market, price, size)

    async def _modify_order(self, symbol: str, market, order, side_long: bool,
                            remaining_size: int, price: int, closing: bool) -> None:
        # SDK sync ChainClient.modify_order is an atomic cancel+place transaction.
        try:
            result = await asyncio.to_thread(
                self.sync_clients[symbol].perp_market.modify_order,
                order_id=int(order.order_id), is_long=bool(side_long), price=int(price),
                market_id=int(market.id), size=int(remaining_size),
                reduce_only=bool(closing), post_only=self._post_only(),
                wait_for_finalized=False,
            )
        except Exception as exc:
            message = str(exc).lower()
            tracked = getattr(exc, "pending", None)
            if tracked is not None and not bool(getattr(tracked, "safe_to_retry", False)):
                self.uncertain_orders[symbol] = tracked
                self.add_log("ERROR", symbol, f"Modify outcome UNKNOWN; duplicate modify blocked pending reconciliation. {type(exc).__name__}: {exc}")
                return
            if "22_13" in message or "ordernotfound" in message or "order not found" in message:
                self.reconcile_hold_until[symbol] = time.monotonic() + 3.0
                self.add_log("WARNING", symbol, f"Modify skipped because the old order no longer exists; refreshing position/order state before replacement. {type(exc).__name__}: {exc}")
                return
            raise
        self._add_trade_log("Modify", symbol, side_long, market, price, remaining_size)

    async def _startup_reconcile(self) -> None:
        """Cancel every account perp order on the managed markets before any new entry."""
        market_ids = {int(self.market_cache[s].id) for s in SYMBOLS}
        active = await asyncio.to_thread(
            self.sync_clients[SYMBOLS[0]].perp_market.user_active_orders,
            user=settings.subaccount,
        )
        for order in active:
            mid = int(order.market_id)
            await self._cancel_order(mid, int(order.order_id))
            self.add_log("WARNING", "SYSTEM", f"Startup canceled pending order {order.order_id} market={mid}")
        # Re-read after cancellations; any order still active blocks fresh entries.
        active_after = await asyncio.to_thread(
            self.sync_clients[SYMBOLS[0]].perp_market.user_active_orders,
            user=settings.subaccount,
        )
        unresolved = list(active_after)
        if unresolved:
            raise RuntimeError(f"Startup reconciliation: {len(unresolved)} pending orders remain")
        self.startup_reconciled = False
        self.add_log("INFO", "SYSTEM", "Startup pending-order cleanup confirmed; existing positions will be closed before entries.")

    async def _check_all_flat(self) -> bool:
        if self.startup_reconciled:
            return True
        async with self._flat_check_lock:
            if self.startup_reconciled:
                return True
            if time.monotonic() - self._last_flat_check < 1.0:
                return False
            self._last_flat_check = time.monotonic()
            checks = await asyncio.gather(*[
                self._positions_orders(s, int(self.market_cache[s].id)) for s in SYMBOLS
            ])
            if any(pos is not None or orders for pos, orders in checks):
                return False
            self.startup_reconciled = True
            self.add_log("INFO", "SYSTEM", "All managed markets verified flat; automatic entries enabled.")
            return True

    async def _manage_symbol(self, symbol: str, market_id: int, tick: Decimal,
                             step: Decimal, min_qty: Decimal, market: Any, mark_raw: int) -> None:
        position, orders = await self._positions_orders(symbol, market_id)
        self.status[symbol]["positions"] = [position.__dict__] if position else []
        self.status[symbol]["open_orders"] = [o.__dict__ for o in orders]
        if not self.live:
            self.status[symbol]["state"] = "live execution disabled"
            return

        if position is not None:
            pos_size = abs(int(position.base_asset_amount))
            pos_long = bool(position.is_long)
            self.last_position_side[symbol] = pos_long
            # An entry remainder must be canceled as soon as any fill creates a position.
            entry_orders = [o for o in orders if bool(o.is_long) == pos_long]
            for order in entry_orders:
                await self._cancel_order(market_id, int(order.order_id))
            if entry_orders:
                position, orders = await self._positions_orders(symbol, market_id)
                if position is None:
                    return
                pos_size = abs(int(position.base_asset_amount))
                pos_long = bool(position.is_long)
            close_side = not pos_long
            close_orders = [o for o in orders if bool(o.is_long) == close_side]
            for extra in close_orders[1:]:
                await self._cancel_order(market_id, int(extra.order_id))
            price = self._price_for(market, mark_raw, close_side, ticks=1)
            if close_orders:
                order = close_orders[0]
                remain = int(getattr(order, "size_remain", 0))
                if remain <= 0:
                    await self._cancel_order(market_id, int(order.order_id))
                elif remain != pos_size or int(order.price) != price:
                    await self._modify_order(symbol, market, order, close_side, pos_size, price, True)
            else:
                await self._place_order(symbol, market, close_side, pos_size, price, True)
            self.status[symbol]["state"] = "closing position"
            return

        # A reduce-only close order may remain for one indexer refresh after the
        # position reaches zero. Remove it before any next entry.
        if symbol in self.last_position_side:
            for order in orders:
                await self._cancel_order(market_id, int(order.order_id))
            self.last_position_side.pop(symbol, None)
            await self._check_all_flat()
            self.status[symbol]["state"] = "close confirmed; clearing residual orders"
            return

        if orders:
            order = orders[0]
            for extra in orders[1:]:
                await self._cancel_order(market_id, int(extra.order_id))
            # Turning a pair OFF (or entering low-equity mode) stops its pending
            # entry as well as future entries; exit management above remains active.
            if symbol not in self.effective_symbols():
                await self._cancel_order(market_id, int(order.order_id))
                self.status[symbol]["state"] = "disabled; pending entry canceled"
                return
            side_long = bool(order.is_long)
            remain = int(getattr(order, "size_remain", 0))
            if remain <= 0:
                await self._cancel_order(market_id, int(order.order_id))
                return
            # If any entry fill is recorded but the position indexer has not
            # caught up yet, cancel the remainder and let the next snapshot
            # supply the actual position quantity before placing its exit.
            if int(getattr(order, "size_filled", 0)) > 0:
                await self._cancel_order(market_id, int(order.order_id))
                self.status[symbol]["state"] = "partial entry; waiting for position snapshot"
                return
            price = self._price_for(market, mark_raw, side_long, ticks=2)
            desired_size = self._entry_size(symbol, market, mark_raw) if self.equity is not None else remain
            if int(order.price) != price or remain != desired_size:
                await self._modify_order(symbol, market, order, side_long, desired_size, price, False)
            self.status[symbol]["state"] = "entry order working"
            return

        if not await self._check_all_flat():
            self.status[symbol]["state"] = "startup reconciliation"
            return
        if symbol not in self.effective_symbols():
            self.status[symbol]["state"] = "disabled"
            return
        if self.equity is None:
            self.status[symbol]["state"] = "waiting equity"
            return
        side_long = self.next_side_by_symbol[symbol]
        size = self._entry_size(symbol, market, mark_raw)
        price = self._price_for(market, mark_raw, side_long, ticks=2)
        await self._place_order(symbol, market, side_long, size, price, False)
        self.next_side_by_symbol[symbol] = not side_long
        self.status[symbol]["state"] = "entry submitted"

    async def set_pair(self, symbol: str, enabled: bool) -> None:
        symbol = symbol.upper()
        if symbol not in SYMBOLS: raise ValueError("Unknown market")
        self.enabled[symbol] = bool(enabled)
        self.add_log("INFO",symbol,"New entries enabled" if enabled else "New entries disabled; exit management remains active.")

    async def set_range(self, low: int, high: int) -> None:
        if (low,high) not in MANUAL_RANGES: raise ValueError("Select one of the supported notional ranges")
        self.range_min, self.range_max = Decimal(low), Decimal(high)
        self.add_log("INFO","CONTROL",f"Notional range set to {low}-{high} USD.")
