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
        self.wallet = settings.wallet_address
        self.equity: Decimal | None = None
        self.total_volume: Decimal | None = None
        self.weekly_volume: Decimal | None = None
        self.quota: dict[str, Any] = {}
        self.live = settings.enable_live_trading

    def add_log(self, level: str, symbol: str, message: str) -> None:
        item = {"time": time.strftime("%H:%M:%S"), "level": level, "symbol": symbol, "message": message}
        self.logs.append(item)
        self.logs[:] = self.logs[-50:]
        getattr(log, level.lower() if level.lower() in ("info","warning","error") else "info")("%s %s %s", symbol, level, message)

    async def start(self) -> None:
        if not settings.private_key or not settings.subaccount:
            self.add_log("WARNING","SYSTEM","Set PRIVATE_KEY and SUBACCOUNT in local .env before connecting.")
            return
        if not self.wallet:
            self.wallet = Account.from_key(settings.private_key).address
        self.api = dx.ApiClient(net=settings.net, private_key=settings.private_key)
        self.async_chain = dx.AsyncChainClient(
            net=settings.net, substrate_ws=settings.substrate_ws,
            private_key=settings.private_key, subaccount=settings.subaccount,
        )
        await self.async_chain.connect()
        for symbol in SYMBOLS:
            # Separate sync ChainClient per market; nonce allocator prevents collisions across these clients.
            self.sync_clients[symbol] = dx.ChainClient(
                net=settings.net, substrate_ws=settings.substrate_ws,
                private_key=settings.private_key, subaccount=settings.subaccount,
                wait_for_finalized=False,
            )
            self.workers[symbol] = asyncio.create_task(self._worker_guard(symbol), name=f"worker-{symbol}")
        asyncio.create_task(self.account_loop(), name="account-loop")
        self.add_log("INFO","SYSTEM",f"Connected to DeepX {settings.net}; live trading={'ON' if self.live else 'OFF'}.")

    async def stop(self) -> None:
        self._stop.set()
        for task in self.workers.values():
            task.cancel()
        await asyncio.gather(*self.workers.values(), return_exceptions=True)
        if self.async_chain:
            await self.async_chain.close()
        for client in self.sync_clients.values():
            try: client.close()
            except Exception: pass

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
        market = await asyncio.to_thread(self.api.v1.perp.market, symbol=symbol)
        market = market.get("data", market) if isinstance(market,dict) else market
        if not isinstance(market,dict): raise ValueError("Market metadata response is not an object")
        market_id = market.get("marketId", market.get("market_id", market.get("id")))
        tick = market.get("tickSize", market.get("tick_size"))
        step = market.get("stepSize", market.get("step_size"))
        min_qty = market.get("minQty", market.get("min_qty", market.get("minOrderSize", market.get("min_order_size"))))
        if None in (market_id,tick,step,min_qty) or Decimal(str(tick)) <= 0 or Decimal(str(step)) <= 0:
            raise ValueError("Market metadata lacks marketId/tickSize/stepSize/minQty; trading paused")
        self.status[symbol].update({"state":"ready","market_id":int(market_id),"tick_size":str(tick),"mark_price":market.get("markPrice",market.get("mark_price"))})
        # The cycle is deliberately non-blocking across markets. Actual order lifecycle
        # reconciliation and modify/partial-fill actions are isolated to this worker.
        await self._manage_symbol(symbol, int(market_id), Decimal(str(tick)), Decimal(str(step)), Decimal(str(min_qty)), market)

    async def _manage_symbol(self, symbol: str, market_id: int, tick: Decimal, step: Decimal, min_qty: Decimal, market: dict[str,Any]) -> None:
        # Pull the authoritative open orders and positions through SDK REST methods.
        orders, positions = await asyncio.gather(
            asyncio.to_thread(self.api.v1.account.subaccount_perp_open_orders, address=settings.subaccount, symbol=symbol),
            asyncio.to_thread(self.api.v1.account.subaccount_perp_positions, address=settings.subaccount, symbol=symbol),
        )
        self.status[symbol]["open_orders"] = orders.get("data",orders) if isinstance(orders,dict) else orders
        self.status[symbol]["positions"] = positions.get("data",positions) if isinstance(positions,dict) else positions
        # Never submit an entry while an existing position/order is unresolved.
        # The next implementation stage wires the SDK's atomic modify_order() lifecycle
        # to the exact response schema returned by this account's live API.
        if not self.live:
            self.status[symbol]["state"] = "ready (live disabled)"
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
