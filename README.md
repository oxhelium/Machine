# Machine — DeepX automatic market-making workers

The web process starts the DeepX engine automatically from FastAPI lifespan. With valid host secrets, it creates eight independent market workers (BTC, ETH, SOL, DOGE, HYPE, SUI, ZEC, GOLD). Each worker discovers its own market, reads only that market's position/orders, and manages its own entry and exit state. One market's unavailable metadata, position, order, or transaction does not create a portfolio-wide flat-position gate or stop the other market workers. Existing positions on managed markets are handled by their own workers; unrelated markets are not globally canceled.

**Automatic live execution is enabled by default** (`ENABLE_LIVE_TRADING=true`). The default network remains DeepX testnet. Set runtime secrets in the host's secret manager; never commit private keys. Set `NET` and `SUBSTRATE_WS` explicitly if choosing another network.

## Execution rules
- Equity >= $500: eight symbols, random entry notional within the selected dashboard range (default $1,200–$1,250), maker-only `post_only=1`.
- Equity < $500: SOL, BTC, ETH, GOLD only; equal target notional per pair = equity × 25 × 90% / 4; `post_only=0`.
- Entries and modifications are kept within three ticks of the latest mark; initial target is two ticks away. Position exits use the actual current position quantity and a reduce-only order.
- Partial entry: cancel remaining same-side entry quantity after a position is detected; close the actual live position size. Partial close: re-read the actual position and atomically modify the remaining close order.
- Atomic modification uses the pinned SDK's synchronous `ChainClient.perp_market.modify_order`; placement/cancellation use the async client.
- Each market worker independently reconciles its own existing position and orders before deciding its next action. A position on BTC does not block an independent ETH, SOL, DOGE, HYPE, SUI, ZEC, or GOLD worker. The SDK exposes account-wide active orders, so workers share a very short-lived read snapshot to avoid duplicate RPC calls; order mutations invalidate that snapshot. Uncertain transactions remain protected from duplicate submission until individually reconciled.

## Dashboard controls
- High-equity notional choices: $1,000–$1,200, $1,200–$1,250, $1,250–$1,500, $1,500–$2,000, $2,000–$2,500, $2,500–$3,000, $3,000–$3,500, $3,500–$4,000, $4,000–$4,500, $4,500–$5,000, and $5,000–$6,000.
- The selected range and each symbol's ON/OFF state are saved in `state/control_state.json` and restored after process restart. Mount `state/` on persistent storage if the host may replace the container or filesystem.
- A newly selected range applies to subsequent entry sizing; existing open positions continue to use their actual position size for exits.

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

### Startup recovery
On every process start or reconnect, each worker independently discovers its own market, cancels pending orders on that market only, and reads that market's current position. Existing positions are then managed with reduce-only exit orders using actual position quantities. There is no account-wide order cancellation and no cross-market flat check. A market discovery or chain-operation failure is isolated to that worker, which retries independently; the other workers continue. Missing equity blocks new entries but does not disable exit management. Error backoff is per worker and is used only after a failed cycle; successful cycles have no added sleep timer.

## Configuration
See [`.env.example`](.env.example). Private keys belong only in the local ignored `.env` file or a secret manager. Do not paste secrets into GitHub, chat, logs, or dashboard HTML.

## Dashboard
- Wallet and subaccount identity
- Explicit account equity, quota, total and weekly volume
- Pair enable/disable controls and notional range selection
- Latest 50 logs; dashboard controls remain fixed while logs scroll
- Weekly boundary: Monday 06:00 Asia/Dhaka (UTC+6); closed-week snapshots are persisted locally

## Execution status
This repository now includes live order placement, atomic modification, startup order cleanup, position exit management and automatic host startup. Deploying requires valid runtime secrets. The default network is testnet. GitHub Actions checks code only; it does not submit trades or guarantee fills.

## Verification
GitHub Actions runs compileall and pytest on every push. CI validates code paths and unit tests; it does not connect to a funded account or prove that orders will fill. The repository contains no account credentials. Never share private keys or seed phrases.
