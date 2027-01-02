# Host-independent deployment

## Automatic startup and restart

The app uses FastAPI's lifespan hook. Every time the web process boots, it starts the MachineEngine supervisor automatically. With valid runtime secrets, the supervisor connects to DeepX, creates eight independent symbol workers, and starts the account refresh loop. If the DeepX RPC is temporarily unavailable during startup, connection is retried with exponential backoff (1, 2, 4 ... up to 30 seconds). If the hosting platform restarts the process, FastAPI lifespan runs again and the supervisor starts again.

The app does not need a particular hosting vendor. Choose any host that supports either Docker or a Procfile web process, attach this GitHub repository, and enable deploy-on-push from `main`. Supply secrets through the host's secret/environment-variable interface. A one-time provider authorization is required to connect GitHub; it cannot be automated generically from repository code.

## Docker (portable default)

```sh
docker build -t machine-deepx .
docker run -d --name machine-deepx \
  --restart unless-stopped \
  -p 8000:8000 \
  -e PORT=8000 \
  -e NET=testnet \
  -e SUBSTRATE_WS=wss://rpc-testnet.deepx.fi \
  -e PRIVATE_KEY='SET_IN_HOST_SECRET_STORE' \
  -e SUBACCOUNT='SET_IN_HOST_SECRET_STORE' \
  -e DASHBOARD_SECRET='SET_A_LONG_RANDOM_SECRET' \
  -e ENABLE_LIVE_TRADING=true \
  machine-deepx
```

Or use the portable `docker-compose.yml` example. Replace placeholders in the host's secret manager, not in source control.

## Procfile hosts

The repository's `Procfile` declares a `web` process using Uvicorn and the host-provided `$PORT`. Set the same environment variables/secrets in the host dashboard. The app's startup supervisor runs from the application lifespan; no separate worker command is needed.

## Optional provider templates

`render.yaml`, `railway.json`, and `fly.toml` are convenience examples only. They are not required, and the application does not depend on those vendors.

## Live execution and recovery

Live order execution is enabled by default when the required runtime secrets are present. The default network is testnet. On every start/reconnect, the bot cancels active perpetual orders across the subaccount, manages positions on BTC, ETH, SOL, DOGE, HYPE, SUI, ZEC and GOLD using reduce-only exits sized from the actual position, and only enables fresh entries after all eight markets are confirmed flat. Eight independent workers then manage entries, partial fills, closes and atomic modifications.

The host must supply `PRIVATE_KEY`, `SUBACCOUNT`, and (if needed) `SUBSTRATE_WS`, plus a dashboard secret. Never commit private keys. Mount a persistent volume at the application `state/` directory so the selected order range and pair ON/OFF controls survive container replacement. Host restart policies cannot guarantee a three-second recovery or protect against a provider-wide outage. The health endpoint reports process liveness, not guaranteed order fills.
