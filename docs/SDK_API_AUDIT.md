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
