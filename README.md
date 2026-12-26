# Machine — DeepX independent market-making workers

A FastAPI dashboard and eight independent DeepX market-worker foundations. **This first commit is not yet a complete live trading bot:** order-entry/close/modify execution is intentionally fail-closed pending verification of the account-specific portfolio, open-order, position and market precision payloads.

## Important safety defaults
- Trading is **disabled** until `ENABLE_LIVE_TRADING=true`.
- The bot refuses to trade if equity cannot be read as an explicit `accountEquity` or reconstructed from a complete, documented portfolio component set. Missing fields are never treated as zero.
- Market IDs, tick size, step size, minimum quantity and prices are resolved from DeepX API/SDK data at runtime. There are no guessed market-spec fallbacks.
- Every worker owns its own market loop, error boundary and market state. A slow response for one symbol does not hold up the other seven. The current worker reconciles read-only data; it does not submit trading orders yet.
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


## Deployment (GitHub auto-deploy)

The repository is host-independent: `Dockerfile` is the primary deployment format and `Procfile` supports hosts that launch web processes from a Procfile. The application lifespan starts the worker supervisor automatically on every process boot. If the DeepX RPC connection is unavailable at boot, the supervisor retries with backoff; if the host restarts the process, the same startup path runs again. For Docker hosts, use `docker-compose.yml` or `docker run --restart unless-stopped`. Connect this GitHub repository to any compatible host and enable deploy-on-push from `main`. A one-time GitHub authorization and runtime secret configuration are still required in that host's dashboard; no repository can authorize an arbitrary provider by itself.

- **Any Docker-capable host:** build the included Dockerfile, expose the assigned `PORT` (default 8000), set secrets as runtime environment variables, and enable the host's restart-on-failure/always policy. `docker-compose.yml` is a portable example.
- **Procfile-based hosts:** use the included `web` process declaration and set `PORT`, `PRIVATE_KEY`, `SUBACCOUNT`, `SUBSTRATE_WS`, and other required environment variables.
- Optional provider examples remain in `render.yaml`, `railway.json`, and `fly.toml`; they are not required and do not limit which host can run the app.

The `/healthz` endpoint is a process-liveness check, not proof that DeepX is connected or trading is safe. The app retries DeepX connection failures with 1–30 second backoff, but cannot restart a machine after a host-level outage. Configure the host's restart policy; no app can guarantee recovery within exactly three seconds because scheduling, image startup, network readiness and provider outages are outside its control. Never put a private key in Git, Docker build arguments, or frontend code.

### Startup exposure recovery status

The required startup sequence is: discover **all** account open orders and positions (including manually-created and legacy-bot exposure), cancel pending orders, close actual filled position quantities, handle partial fills, and verify the account is flat before enabling new entries. This release still runs read-only and fails closed: the account-specific response schema and integer size/price scaling have not yet been validated, so it does **not** claim to close exposure or enable live trading. Do not deploy this scaffold as a live trading bot until the redacted testnet snapshot has been reviewed and the close/reconcile adapter and tests have been completed.

## Configuration
See [`.env.example`](.env.example). Private keys belong only in the local ignored `.env` file or a secret manager. Do not paste secrets into GitHub, chat, logs, or dashboard HTML.

## Dashboard
- Wallet and subaccount identity
- Explicit account equity, quota, total and weekly volume
- Pair enable/disable controls and notional range selection
- Latest 50 logs; dashboard controls remain fixed while logs scroll
- Weekly boundary: Monday 06:00 Asia/Dhaka (UTC+6); closed-week snapshots are persisted locally

## Current execution status (important)\n\nThis commit is a **read-only, fail-closed scaffold**, not a live trading release. Order placement and modification are deliberately disabled until the exact account portfolio/open-order/position payloads and market metadata for this subaccount are inspected. Setting `ENABLE_LIVE_TRADING=true` does not enable orders in this version.\n\nTo collect a redacted read-only schema snapshot from Termux, configure `SUBACCOUNT` (and optionally `WALLET_ADDRESS`) in your local `.env`, then run `python tools/inspect_testnet.py`. It creates `deepx_testnet_snapshot.json`. The collector does not load or print your private key and redacts wallet/subaccount addresses. Send that JSON after checking it contains no personal data you do not wish to share.\n\n## Execution notes
The project uses the official `deepx-python-sdk` package and SDK APIs. In the SDK, async perp methods expose `place_order` and `cancel_order`; atomic `modify_order` is on the synchronous `ChainClient.perp_market` surface. The exact method boundary is documented in [docs/SDK_API_AUDIT.md](docs/SDK_API_AUDIT.md). The live execution adapter is not enabled in this commit. Do not turn on live trading expecting orders to be sent.

Low-equity mode (< $500) overrides dashboard pair/range controls and enables SOL, BTC, ETH and GOLD only. It computes a target allocation as equity × 25 × 0.90 / 4, subject to actual market limits and available margin. The bot does not force leverage above market/account caps.

## Verification
Run `python -m compileall .` and `pytest -q`. This repository does not contain credentials and has not been used to submit live orders. Live execution remains disabled pending the redacted account schema snapshot. Before implementing/enabling the execution adapter, capture redacted read-only testnet responses for portfolio, market metadata, open orders and positions; never share private keys or full wallet secrets.
