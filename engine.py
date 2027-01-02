from __future__ import annotations
import asyncio, logging, threading, time, random, json, re, os
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any
from pathlib import Path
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
        self.control_state_path = Path(os.getenv("MACHINE_CONTROL_STATE_FILE", str(Path(__file__).resolve().parent / "state" / "control_state.json")))
        self._load_control_state()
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
        self.weekly_volume_status = "waiting"
        self.weekly_volume_source: str | None = None
        self.weekly_volume_error: str | None = None
        self.quota: dict[str, Any] = {}
        self.live = bool(settings.enable_live_trading)
        self.startup_reconciled = False
        self.market_cache: dict[str, Any] = {}
        self.last_position_side: dict[str, bool] = {}
        self.last_position_size: dict[str, int] = {}
        self.next_side_by_symbol = {s: s in {"BTC", "SOL", "HYPE", "ZEC"} for s in SYMBOLS}
        # A short-lived shared snapshot avoids eight duplicate account-wide order reads.
        self._active_orders_cache: list[Any] = []
        self._active_orders_cache_at = 0.0
        self._active_orders_cache_version = 0
        self._active_orders_cache_lock = asyncio.Lock()
        self.worker_initialized: set[str] = set()
        # Keep transaction tickets whose outcome is uncertain; never duplicate-submit.
        self.uncertain_orders: dict[str, Any] = {}
        self._weekly_volume_last_fetch = 0.0

    def _load_control_state(self) -> None:
        """Restore dashboard controls across process restarts; ignore invalid state safely."""
        try:
            data = json.loads(self.control_state_path.read_text(encoding="utf-8"))
            saved_pairs = data.get("pairs", {})
            if isinstance(saved_pairs, dict):
                for symbol in SYMBOLS:
                    if isinstance(saved_pairs.get(symbol), bool):
                        self.enabled[symbol] = saved_pairs[symbol]
            low = int(data.get("range_min", self.range_min))
            high = int(data.get("range_max", self.range_max))
            if (low, high) in MANUAL_RANGES:
                self.range_min, self.range_max = Decimal(low), Decimal(high)
        except FileNotFoundError:
            return
        except (OSError, ValueError, TypeError, AttributeError, json.JSONDecodeError) as exc:
            log.warning("Ignoring invalid dashboard control state: %s", type(exc).__name__)

    def _save_control_state(self) -> None:
        """Atomically persist pair switches and selected order range."""
        self.control_state_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "pairs": {symbol: bool(self.enabled[symbol]) for symbol in SYMBOLS},
            "range_min": int(self.range_min),
            "range_max": int(self.range_max),
        }
        temporary = self.control_state_path.with_suffix(self.control_state_path.suffix + ".tmp")
        temporary.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        temporary.replace(self.control_state_path)

    @staticmethod
    def _short_message(message: str, level: str = "ERROR") -> str:
        raw = str(message or "").replace("\n", " ").strip()
        lowered = raw.lower()
        match = re.search(r"chain error\s+(\d+_\d+)\s+\(([^)]+)\)", raw, re.I)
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
        """Aggregate filled spot + perp quote volume for this wallet's current BDT week."""
        start_ms, end_ms = self._week_start_ms()
        subaccounts: list[str] = []

        # Keep the configured trading subaccount even if the wallet listing uses
        # a response shape this SDK version does not recognize.
        if settings.subaccount:
            subaccounts.append(str(settings.subaccount))

        try:
            response = await asyncio.to_thread(
                self.api.v1.account.wallet_subaccounts, address=self.wallet
            )
            payload = response.get("data", response) if isinstance(response, dict) else response
            if isinstance(payload, dict):
                records = payload.get("items") or payload.get("subaccounts") or payload.get("accounts") or []
            else:
                records = payload
            if isinstance(records, list):
                for item in records:
                    if isinstance(item, str):
                        address = item
                    elif isinstance(item, dict):
                        address = next((item.get(key) for key in (
                            "address", "subaccount", "subaccountAddress",
                            "subaccount_address", "account",
                        ) if item.get(key)), None)
                    else:
                        address = None
                    if address:
                        subaccounts.append(str(address))
        except Exception as exc:
            self.add_log("WARNING", "ACCOUNT", f"Wallet subaccount lookup failed: {type(exc).__name__}: {exc}")

        subaccounts = list(dict.fromkeys(x for x in subaccounts if x))
        if not subaccounts:
            raise ValueError("No wallet subaccounts or configured subaccount available")

        total = Decimal(0)
        row_count = 0
        for address in subaccounts:
            for endpoint in ("subaccount_perp_trades", "subaccount_spot_trades"):
                cursor = None
                seen_cursors: set[str] = set()
                # DeepX allows up to 500 rows per page. Busy accounts can
                # legitimately exceed 20 pages in a single BDT week.
                for page_number in range(500):
                    kwargs = {
                        "address": address, "limit": 500,
                        "start_time": start_ms, "end_time": end_ms,
                    }
                    if cursor:
                        if cursor in seen_cursors:
                            raise ValueError(
                                f"{endpoint} repeated pagination cursor after page {page_number}"
                            )
                        seen_cursors.add(cursor)
                        kwargs["cursor"] = cursor
                    method = getattr(self.api.v1.account, endpoint)
                    response = await asyncio.to_thread(method, **kwargs)

                    # SDK v0.2.9 returns API envelopes; trade-history endpoints
                    # document items/hasNext/nextCursor, while some deployments
                    # wrap the same page under data.
                    outer = response if isinstance(response, dict) else {}
                    payload = outer.get("data", response) if isinstance(response, dict) else response
                    meta_sources = [outer]
                    while isinstance(payload, dict):
                        meta_sources.insert(0, payload)
                        rows = next((payload.get(key) for key in (
                            "items", "trades", "results", "records",
                        ) if isinstance(payload.get(key), list)), None)
                        if rows is not None:
                            items = rows
                            break
                        nested = payload.get("data")
                        if isinstance(nested, (dict, list)):
                            payload = nested
                            continue
                        items = []
                        break
                    else:
                        items = payload if isinstance(payload, list) else []

                    next_cursor = next((source.get(key) for source in meta_sources
                                        for key in ("nextCursor", "next_cursor")
                                        if source.get(key)), None)
                    has_next = next((source.get(key) for source in meta_sources
                                     for key in ("hasNext", "has_next", "hasMore", "has_more")
                                     if key in source), None)
                    if not isinstance(items, list):
                        raise ValueError(f"{endpoint} returned invalid trade rows")

                    for trade in items:
                        if not isinstance(trade, dict):
                            continue
                        quote_value = next((trade.get(key) for key in (
                            "quoteQty", "quoteAmount", "quoteVolume", "notional",
                            "filledQuoteQty", "filled_quote_qty", "quote_qty",
                            "quote_amount", "quote_volume",
                        ) if trade.get(key) not in (None, "")), None)
                        if quote_value is not None:
                            trade_value = Decimal(str(quote_value))
                        else:
                            price = next((trade.get(key) for key in (
                                "price", "fillPrice", "avgPrice", "avgFilledPrice",
                            ) if trade.get(key) not in (None, "")), None)
                            qty = next((trade.get(key) for key in (
                                "qty", "quantity", "size", "filledQty", "filled_qty",
                            ) if trade.get(key) not in (None, "")), None)
                            if price is None or qty is None:
                                raise ValueError(
                                    f"{endpoint} row missing quote amount or price/qty"
                                )
                            trade_value = Decimal(str(price)) * Decimal(str(qty))
                        if trade_value < 0:
                            raise ValueError(f"{endpoint} returned negative trade notional")
                        total += trade_value
                        row_count += 1

                    if isinstance(has_next, str):
                        normalized = has_next.strip().lower()
                        if normalized in ("true", "1", "yes"):
                            more = True
                        elif normalized in ("false", "0", "no", ""):
                            more = False
                        else:
                            raise ValueError(f"{endpoint} returned invalid hasNext value: {has_next!r}")
                    else:
                        more = bool(has_next) if has_next is not None else bool(next_cursor)
                    if not more:
                        break
                    if not next_cursor:
                        raise ValueError(f"{endpoint} hasNext=true but nextCursor is missing at page {page_number + 1}")
                    next_cursor = str(next_cursor)
                    if next_cursor == cursor or next_cursor in seen_cursors:
                        raise ValueError(f"{endpoint} repeated pagination cursor at page {page_number + 1}")
                    cursor = next_cursor
                else:
                    raise ValueError(f"{endpoint} pagination exceeded 500 pages (250,000 rows); weekly window is too large")

        self.add_log("INFO", "ACCOUNT",
                     f"Weekly volume read {row_count} fills across {len(subaccounts)} subaccounts")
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
                self.market_cache.clear()
                self.worker_initialized.clear()
                self.startup_reconciled = False
                self._active_orders_cache = []
                self._active_orders_cache_at = 0.0
                self.add_log("INFO","SYSTEM",f"Connected to DeepX {settings.net}; live execution is {'ENABLED' if self.live else 'DISABLED'}. Market discovery is per-worker.")
                try:
                    await self._refresh_account_once()
                except Exception as exc:
                    self.add_log("ERROR","ACCOUNT",f"Initial account refresh failed; exits still run, new entries wait for equity: {type(exc).__name__}: {exc}")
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
        if not self.api or not self.async_chain:
            raise RuntimeError("DeepX connection is not ready for this market worker")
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
        if symbol not in self.worker_initialized:
            if self.live:
                await self._startup_reconcile_symbol(symbol, market_id)
            self.worker_initialized.add(symbol)
            self.startup_reconciled = len(self.worker_initialized) == len(SYMBOLS)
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

    async def _startup_reconcile_symbol(self, symbol: str, market_id: int) -> None:
        """Clear only this worker's market orders before it manages that market."""
        _, orders = await self._positions_orders(symbol, market_id)
        for order in orders:
            await self._cancel_order(market_id, int(order.order_id))
        if orders:
            self.add_log(
                "WARNING", symbol,
                f"Startup cleared {len(orders)} pending order(s) for this market only",
            )

    async def _active_orders_snapshot(self, symbol: str) -> list[Any]:
        """Coalesce the SDK's account-wide active-order query without a market gate."""
        if time.monotonic() - self._active_orders_cache_at <= 0.15:
            return list(self._active_orders_cache)
        async with self._active_orders_cache_lock:
            if time.monotonic() - self._active_orders_cache_at <= 0.15:
                return list(self._active_orders_cache)
            while True:
                version = self._active_orders_cache_version
                orders = await asyncio.to_thread(
                    self.sync_clients[symbol].perp_market.user_active_orders,
                    user=settings.subaccount,
                )
                # Do not publish a snapshot that became stale while the RPC was in flight.
                if version == self._active_orders_cache_version:
                    break
            self._active_orders_cache = list(orders)
            self._active_orders_cache_at = time.monotonic()
            return list(self._active_orders_cache)

    def _invalidate_active_orders_snapshot(self) -> None:
        self._active_orders_cache_version += 1
        self._active_orders_cache_at = 0.0

    async def _positions_orders(self, symbol: str, market_id: int):
        client = self.sync_clients[symbol].perp_market
        positions, active_orders = await asyncio.gather(
            asyncio.to_thread(client.user_perp_positions, user=settings.subaccount, market_ids=[market_id]),
            self._active_orders_snapshot(symbol),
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
                self._invalidate_active_orders_snapshot()
                self.add_log("WARNING", symbol, f"Transaction outcome resolved as {state or 'not submitted'}; rechecking account state before another order.")
                return True
            self.status[symbol]["state"] = "transaction pending"
            self.status[symbol]["last_error"] = f"{type(exc).__name__}: {exc}"
            return True
        self.uncertain_orders.pop(symbol, None)
        self._invalidate_active_orders_snapshot()
        self.add_log("INFO", symbol, f"Previously timed-out transaction reconciled successfully; account state will be refreshed before another order. Result={result}")
        return True

    async def _cancel_order(self, market_id: int, order_id: int) -> None:
        symbol = next((s for s in SYMBOLS if MARKET_IDS[s] == int(market_id)), "SYSTEM")
        pending = await self.async_chain.perp_market.cancel_order(
            market_id=int(market_id), order_id=int(order_id), fast_cancel=True
        )
        try:
            await pending.executed()
            self._invalidate_active_orders_snapshot()
        except Exception as exc:
            self._invalidate_active_orders_snapshot()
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
            self._invalidate_active_orders_snapshot()
        except Exception as exc:
            tracked = getattr(exc, "pending", None) or pending
            if tracked is not None and not bool(getattr(tracked, "safe_to_retry", False)):
                self._invalidate_active_orders_snapshot()
                self.uncertain_orders[symbol] = tracked
                snap = tracked.snapshot() if callable(getattr(tracked, "snapshot", None)) else None
                tx_hash = getattr(snap, "tx_hash", None) or getattr(tracked, "tx_hash", "unknown")
                self.status[symbol]["state"] = "transaction pending"
                self.add_log("ERROR", symbol, f"Order outcome UNKNOWN; duplicate submission blocked pending reconciliation. tx={tx_hash}; {type(exc).__name__}: {exc}")
                return
            raise
        # Open/Close activity is logged from confirmed position snapshots, not order submission.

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
                self._invalidate_active_orders_snapshot()
                self.uncertain_orders[symbol] = tracked
                self.add_log("ERROR", symbol, f"Modify outcome UNKNOWN; duplicate modify blocked pending reconciliation. {type(exc).__name__}: {exc}")
                return
            if "22_13" in message or "ordernotfound" in message or "order not found" in message:
                self._invalidate_active_orders_snapshot()
                self.add_log("WARNING", symbol, f"Modify skipped because the old order no longer exists; refreshing position/order state before replacement. {type(exc).__name__}: {exc}")
                return
            raise
        self._invalidate_active_orders_snapshot()
        self._add_trade_log("Modify", symbol, side_long, market, price, remaining_size)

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
            if symbol not in self.last_position_side:
                self._add_trade_log("Open", symbol, pos_long, market, mark_raw, pos_size)
            self.last_position_side[symbol] = pos_long
            self.last_position_size[symbol] = pos_size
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
            was_long = self.last_position_side.pop(symbol)
            closed_size = self.last_position_size.pop(symbol, 0)
            self._add_trade_log("Close", symbol, was_long, market, mark_raw, closed_size)
            for order in orders:
                await self._cancel_order(market_id, int(order.order_id))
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
        self._save_control_state()
        self.add_log("INFO",symbol,"New entries enabled" if enabled else "New entries disabled; exit management remains active.")

    async def set_range(self, low: int, high: int) -> None:
        if (low,high) not in MANUAL_RANGES: raise ValueError("Select one of the supported notional ranges")
        self.range_min, self.range_max = Decimal(low), Decimal(high)
        self._save_control_state()
        self.add_log("INFO","CONTROL",f"Notional range set to {low}-{high} USD; selection saved.")
