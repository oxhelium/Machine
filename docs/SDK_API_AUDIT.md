# DeepX SDK API audit (source snapshot)

Audited against the public `deepxfinance/deepx-python-sdk` repository, `main`, on 2026-12-26. Project dependency is pinned to `deepx-python-sdk==0.2.9`, matching the SDK's current `pyproject.toml` version at audit time.

Official source: https://github.com/deepxfinance/deepx-python-sdk

## Confirmed SDK surfaces

- `dx.AsyncChainClient(...)` supports asynchronous transaction submission and owns transaction tracking, recovery, pool capacity and timestamp-nonce coordination.
- `async_chain.perp_market.place_order(...)` supports `market_id`, `side`, `size`, `price`, `order_type`, `reduce_only`, and `post_only`.
- `async_chain.perp_market.cancel_order(...)` supports `market_id`, `order_id`, and `fast_cancel`.
- The current async perp client does **not** expose an atomic modify method in its public class. Atomic modify is `ChainClient.perp_market.modify_order(...)` in `_perp_market.py`; it submits cancel+place through `Subaccount.modify_orders` transactionally.
- SDK API account methods include `subaccount_portfolio`, `subaccount_perp_positions`, `subaccount_perp_open_orders`, `subaccount_perp_trades`, `wallet_quota`, `quota_summary`, `claim_quota`, and `wait_quota_claim`.
- `MarketResolver` discovers perp market IDs from `/v1/perp/markets`; the project must not substitute remembered IDs if resolution fails.
- Market info/order spec expose mark/oracle price and `tick_size`, `step_size`, `min_order_size` (also `min_qty`) and optional `min_notional`.
- SDK README documents that an accepted transaction is not proof of fill. Confirm execution state and reconcile actual positions/orders.
- SDK docs state quota claims are backend-executed: query wallet quota, call `claim_quota`, then wait for confirmed claim status. `buy_quota` is a separate on-chain purchase path.

## Design consequences

1. Eight symbol tasks are independent. Each catches its own exceptions and applies its own retry delay.
2. No market-specific network request is inside a shared lock.
3. The shared timestamp allocator only reserves a unique millisecond nonce; it does not cover signing, submission, inclusion or response waits.
4. For atomic modify, use the SDK's synchronous ChainClient method in a worker thread. Do not emulate modify with cancel+place unless the user explicitly changes that requirement.
5. Position quantity must come from the actual position/order fill state, not requested order quantity.
6. If the portfolio response omits `accountEquity` and does not include all required equity components, sizing must stop rather than infer equity.

## Not yet validated against this account

- The exact portfolio JSON schema and all fields needed to compute account equity.
- The exact open-order and position JSON response schema for this subaccount.
- Symbol-specific precision and scaling returned by live testnet market records.
- Whether all eight requested symbols are listed on the selected network.
- The live transaction behavior of this strategy, partial fills, and modify rejection/recovery.

These account-dependent items require a redacted testnet read-only snapshot before enabling order execution. No credentials are required for that snapshot; remove wallet addresses, IDs and any secrets before sharing.


## Cross-repository comparison (2026-12-26)

Reviewed the current default-branch trees and the main bot sources in:
- `oxhelium/Owner1` — `bot_tick1.py`
- `oxhelium/Owner2` — `bot_tick1.py`
- `oxhelium/Owner3` — `bot_tick1.py`
- `oxhelium/Owner4` — `bot_tick1.py`
- `oxhelium/ChatGPT` — `bot_tick1.py`, `bot.py`, `config.py`, `stats.py`

Owner1–Owner3 share substantially similar TICK-1 code: hard-coded market IDs, market-spec discovery through `perp_markets(market_id=...)`, and legacy tracked-order state. Their order lifecycle is not a safe template for global account reconciliation: tracked local order IDs do not prove that all account orders/positions (including manually created or prior-session exposure) have been reconciled. Owner4 contains a later, materially different modification path; the inspected helper passes `post_only=0` to `modify_order`. That conflicts with the high-equity maker-only rule and must not be copied into the high-equity execution path. The ChatGPT repository contains both legacy TICK-1 and PCT-era bot/config/dashboard files; it is a source of prior requirements and UI patterns, not proof that all execution edge cases are solved.

The current Machine engine intentionally uses SDK-returned market metadata and reads typed positions/orders. It is not safe to turn on execution by simply setting `ENABLE_LIVE_TRADING`: the engine still has no implemented global startup reconciliation, actual-quantity close lifecycle, or validated atomic-modify adapter. The older repositories do not supply a complete implementation of those account-wide guarantees.

## Exact SDK data shapes confirmed from pinned source

The pinned SDK defines:
- `PerpPositionInfo`: `market_id`, `is_long`, `base_asset_amount`, `entry_price`, `leverage`, `realized_pnl`, `funding_payment`, `owner`, and related fields.
- `ActiveOrderInfo`: `owner`, `market_id`, `order_side`, `order_type`, `order_id`, `price`, `created_at`.
- `PerpOrderInfo`: `order_id`, `owner`, `market_id`, `is_long`, `size`, `price`, `order_type`.
- `PerpMarketInfo`: `id`, `base_symbol`, `base_decimal`, `mark_price`, `oracle_price`, and `order_spec`; `quote_decimal` is optional.
- `PerpOrderSpec` inherits `min_order_size`, `tick_size`, `step_size`, and optional `min_notional`.

The SDK's documented atomic perp modify is on the synchronous `ChainClient.perp_market.modify_order(...)` surface, not the async perp client used for latency-sensitive `place_order/cancel_order`. Its `new_total_quantity` is the total target quantity including already-filled size; the SDK submits only the remaining amount. The old order survives if the new order fails admission. A successful modify returns a new order ID and the canceled old ID. This must be reflected in state tracking; treating the old ID as current is incorrect.

**Important limitation:** these are SDK type definitions, not a substitute for an actual redacted testnet snapshot of this user's subaccount. The SDK's integer fields still require market-specific conversion rules and observed account data before any live order sizing or reconciliation can be enabled.


## DeepX API documentation cross-check

The user's saved DeepX API documentation also confirms the account REST schemas:
- Open perp position list: array of objects with `symbol`, `subaccount`, `side` (`BUY`/`SELL`), positive base-unit `qty`, `entryPrice`, `effectiveLeverage`, `liqPrice`, `realizedPnl`, `unrealizedPnl`, optional `fundingPayment`, `totalFee`, TP/SL and timestamps. The REST list contains open positions only.
- Perp order record: `orderId`, `symbol`, `subaccount`, `side`, `type`, `status`, `price`, `qty`, `filledQty`, `filledQuoteQty`, `avgFilledPrice`, `reduceOnly`, `postOnly`, fees, transaction and cancellation metadata. Historical order lists are cursor-paginated with `items`, `nextCursor`, `hasNext`; the active-order endpoint and history endpoint must not be confused.
- The saved WebSocket documentation specifies that account position subscriptions send a complete initial array snapshot, then incremental single-object updates; an empty initial array means there are no open positions. Position updates with quantity zero indicate closure. Numeric financial values are strings and must be parsed with Decimal, not binary float.
- The saved docs' SDK examples use base quantity scaling from the market's base decimals and quote price scaling, but market records must remain authoritative; do not globally hard-code a quote decimal when the market object does not provide one.

These documented public schemas narrow the implementation work, but they do not prove the current testnet subaccount is flat or establish that the current engine correctly pages every order-history response. Startup reconciliation must read the full active-order set and every relevant open position, then re-read state after each mutation before enabling fresh entries.
