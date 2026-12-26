# Machine — DeepX independent market-making workers

A FastAPI control dashboard and eight independent perpetual-market workers for DeepX.

## Important safety defaults
- Trading is **disabled** until `ENABLE_LIVE_TRADING=true`.
- The bot refuses to trade if equity cannot be read as an explicit `accountEquity` or reconstructed from a complete, documented portfolio component set. Missing fields are never treated as zero.
- Market IDs, tick size, step size, minimum quantity and prices are resolved from DeepX API/SDK data at runtime. There are no guessed market-spec fallbacks.
- Every worker owns its own market loop, error boundary and market state. A slow response for one symbol does not hold up the other seven.
- SDK transaction submission uses the shared asynchronous SDK client (which coordinates timestamp nonces and transaction tracking). Atomic order modification is exposed by the synchronous SDK; each worker gets its own sync client and uses a process-wide millisecond nonce allocator that locks only for nonce allocation, never during network I/O.
- A Maker-only mode uses `post_only=1`. Maker orders can remain unfilled; no software can guarantee fills or instant closes.

## Supported symbols
BTC, ETH, SOL, DOGE, HYPE, SUI, ZEC, GOLD. Perpetual market IDs are discovered from the SDK's `MarketResolver` / `/v1/perp/markets` endpoint. The app will show a symbol as unavailable rather than inventing an ID.

## Run
Python 3.12+ is required by the current DeepX SDK.

```bash
python -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# Edit .env locally. Never commit .env.
uvicorn app:app --host 0.0.0.0 --port 8000
```

Open `http://127.0.0.1:8000`.

## Configuration
See [`.env.example`](.env.example). Private keys belong only in the local ignored `.env` file or a secret manager. Do not paste secrets into GitHub, chat, logs, or dashboard HTML.

## Dashboard
- Wallet and subaccount identity
- Explicit account equity, quota, total and weekly volume
- Pair enable/disable controls and notional range selection
- Latest 50 logs; dashboard controls remain fixed while logs scroll
- Weekly boundary: Monday 06:00 Asia/Dhaka (UTC+6); closed-week snapshots are persisted locally

## Execution notes
The project uses the official `deepx-python-sdk` package and SDK APIs. In the SDK, async perp methods expose `place_order` and `cancel_order`; atomic `modify_order` is on the synchronous `ChainClient.perp_market` surface. The code therefore offloads modify calls to a thread per worker. Do not assume transaction acceptance means an order filled: workers reconcile actual open orders and positions from the API.

Low-equity mode (< $500) overrides dashboard pair/range controls and enables SOL, BTC, ETH and GOLD only. It computes a target allocation as equity × 25 × 0.90 / 4, subject to actual market limits and available margin. The bot does not force leverage above market/account caps.

## Verification
Run `python -m compileall .` and `pytest -q`. Real trading must first be validated on testnet with small exposure and verified account permissions. This repository does not contain credentials and has not been used to submit live orders.
