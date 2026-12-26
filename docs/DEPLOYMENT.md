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
  -e ENABLE_LIVE_TRADING=false \
  machine-deepx
```

Or use the portable `docker-compose.yml` example. Replace placeholders in the host's secret manager, not in source control.

## Procfile hosts

The repository's `Procfile` declares a `web` process using Uvicorn and the host-provided `$PORT`. Set the same environment variables/secrets in the host dashboard. The app's startup supervisor runs from the application lifespan; no separate worker command is needed for this scaffold.

## Optional provider templates

`render.yaml`, `railway.json`, and `fly.toml` are convenience examples only. They are not required, and the application does not depend on those vendors.

## Recovery timing and safety

Restart policies request a restart after process failure. They cannot guarantee a three-second recovery: host scheduling, machine provisioning, image pulls, RPC availability, and provider outages affect the actual time. A full machine/host outage cannot be repaired by an application process running on that same failed host.

The health check only verifies that the HTTP process responds. It does not imply DeepX connectivity, account reconciliation, or permission to trade. This repository currently keeps live execution disabled. Before live operation, implement and test startup reconciliation across the entire subaccount: fetch all open orders and positions (not only bot-tagged ones), cancel pending orders, close actual filled quantities including partial fills, and verify flat state before any new entry. Do not infer zero exposure from an API error or incomplete response. This requires a reviewed redacted testnet snapshot and verified SDK scaling/schema.