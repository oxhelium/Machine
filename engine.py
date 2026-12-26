from __future__ import annotations
import asyncio, logging, threading, time
from decimal import Decimal
from typing import Any
from eth_account import Account
import deepx_sdk as dx
from config import settings, SYMBOLS, LOW_EQUITY_SYMBOLS, MANUAL_RANGES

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
        self.live = False  # Fail-closed until account schemas are validated.

    def add_log(self, level: str, symbol: str, message: str) -> None:
        item = {"time": time.strftime("%H:%M:%S"), "level": level, "symbol": symbol, "message": message}
        self.logs.append(item)
        self.logs[:] = self.logs[-50:]
        getattr(log, level.lower() if level.lower() in ("info","warning","error") else "info")("%s %s %s", symbol, level, message)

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
                self.add_log("WARNING","SYSTEM",f"Connected to DeepX {settings.net}; READ-ONLY MODE. Live order execution remains disabled.")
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

    async def account_loop(self) -> None:
        while not self._stop.is_set():
            try:
                p = await asyncio.to_thread(self._portfolio)
                self.equity = self._extract_equity(p)
                q = await asyncio.to_thread(self.api.v1.account.wallet_quota, address=self.wallet)
                self.quota = q.get("data", q) if isinstance(q,dict) else {"raw":str(q)}
                summary = await asyncio.to_thread(self.api.v1.account.quota_summary, wallet=self.wallet)
                data = summary.get("data", summary) if isinstance(summary,dict) else {}
                self.total_volume = Decimal(str(data["totalVolumeUsd"])) if data.get("totalVolumeUsd") is not None else None
                self.weekly_volume = Decimal(str(data["weeklyVolumeUsd"])) if data.get("weeklyVolumeUsd") is not None else None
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
                if symbol not in self.effective_symbols():
                    self.status[symbol]["state"] = "disabled"
                    await asyncio.sleep(settings.poll_seconds)
                    continue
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
        if not self.api or not self.async_chain:
            self.status[symbol]["state"] = "not_configured"
            await asyncio.sleep(1)
            return
        if self.equity is None:
            self.status[symbol]["state"] = "waiting_equity"
            await asyncio.sleep(1)
            return
        # Discover market metadata from official API. No hard-coded market IDs or tick sizes.
        market = await asyncio.to_thread(self.sync_clients[symbol].perp_market.perp_markets, symbol=symbol)
        market_id = int(market.id)
        tick = Decimal(str(market.order_spec.tick_size))
        step = Decimal(str(market.order_spec.step_size))
        min_qty = Decimal(str(market.order_spec.min_order_size))
        if tick <= 0 or step <= 0 or min_qty <= 0:
            raise ValueError("SDK returned invalid on-chain order specification; trading paused")
        self.status[symbol].update({"state":"read_only","market_id":market_id,"tick_size":str(tick),"step_size":str(step),"min_order_size":str(min_qty),"mark_price_raw":str(market.mark_price),"base_decimal":market.base_decimal})
        # Typed SDK market data avoids guessing REST JSON field names. Execution remains disabled.
        await self._manage_symbol(symbol, market_id, tick, step, min_qty, market)

    async def _manage_symbol(self, symbol: str, market_id: int, tick: Decimal, step: Decimal, min_qty: Decimal, market: dict[str,Any]) -> None:
        # Pull the authoritative open orders and positions through SDK REST methods.
        positions, active_orders = await asyncio.gather(
            asyncio.to_thread(self.sync_clients[symbol].perp_market.user_perp_positions, user=settings.subaccount, market_ids=[market_id]),
            asyncio.to_thread(self.sync_clients[symbol].perp_market.user_active_orders, user=settings.subaccount),
        )
        self.status[symbol]["positions"] = [p.__dict__ for p in positions if int(p.market_id) == market_id]
        relevant = [o for o in active_orders if int(o.market_id) == market_id]
        details = await asyncio.gather(*[
            asyncio.to_thread(self.sync_clients[symbol].perp_market.order_info, user=settings.subaccount, order_id=int(o.order_id))
            for o in relevant
        ])
        self.status[symbol]["open_orders"] = [o.__dict__ for o in details]
        # Never submit an entry while an existing position/order is unresolved.
        # The next implementation stage wires the SDK's atomic modify_order() lifecycle
        # to the exact response schema returned by this account's live API.
        if not self.live:
            self.status[symbol]["state"] = "read-only; execution disabled"
            return
        self.status[symbol]["state"] = "reconciled; waiting for validated execution adapter"
        # Fail closed until live order/position response shapes and market-specific
        # integer scaling have been confirmed against this subaccount on testnet.

    async def set_pair(self, symbol: str, enabled: bool) -> None:
        symbol = symbol.upper()
        if symbol not in SYMBOLS: raise ValueError("Unknown market")
        self.enabled[symbol] = bool(enabled)
        self.add_log("INFO",symbol,"New entries enabled" if enabled else "New entries disabled; existing exposure remains under reconciliation.")

    async def set_range(self, low: int, high: int) -> None:
        if (low,high) not in MANUAL_RANGES: raise ValueError("Select one of the supported notional ranges")
        self.range_min, self.range_max = Decimal(low), Decimal(high)
        self.add_log("INFO","CONTROL",f"Notional range set to {low}-{high} USD.")
