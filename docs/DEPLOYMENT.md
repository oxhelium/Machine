# Deployment guide

## Portable Docker deployment

Any host that runs Docker can build this repository's `Dockerfile`. Configure the container with a persistent volume mounted at `/var/data` if the accounting implementation is configured to store data there. Set secrets as runtime environment variables; never bake them into the image.

Recommended container policy:

```sh
docker build -t machine-deepx .
docker run -d --name machine-deepx \\
  --restart unless-stopped \\
  -p 8000:8000 \\
  -e NET=testnet \\
  -e SUBSTRATE_WS=wss://rpc-testnet.deepx.fi \\
  -e PRIVATE_KEY='SET_IN_HOST_SECRET_STORE' \\
  -e SUBACCOUNT='SET_IN_HOST_SECRET_STORE' \\
  -e DASHBOARD_SECRET='SET_A_LONG_RANDOM_SECRET' \\
  -e ENABLE_LIVE_TRADING=false \\
  machine-deepx
```

Replace the placeholder secret values in the host's secret manager, not in source control. The example intentionally keeps trading disabled.

## Provider templates

- Render: use the repository Blueprint `render.yaml`; connect GitHub and select this repository. Auto-deploy from `main` is enabled in the template. Use an always-on paid service; a sleeping free service is not suitable for a trading process.
- Railway: connect the GitHub repository, set variables/secrets, and enable deployment on pushes to `main`. The template builds the Dockerfile and restarts on process failure.
- Fly.io: deploy using `fly.toml` and set `PRIVATE_KEY`, `SUBACCOUNT`, and `DASHBOARD_SECRET` with `fly secrets set`. Configure a GitHub deploy integration or workflow with a protected Fly API token.

## Recovery timing and safety

Restart policies request a restart after process failure. They cannot guarantee a three-second recovery: host scheduling, machine provisioning, image pulls, RPC availability, and provider outages affect the actual time. A full machine/host outage cannot be repaired by an application process running on that same failed host.

The health check only verifies that the HTTP process responds. It does not imply DeepX connectivity, account reconciliation, or permission to trade. This repository currently keeps live execution disabled. Before live operation, implement and test startup reconciliation across the entire subaccount: fetch all open orders and positions (not only bot-tagged ones), cancel pending orders, close actual filled quantities including partial fills, and verify flat state before any new entry. Do not infer zero exposure from an API error or incomplete response. This requires a reviewed redacted testnet snapshot and verified SDK scaling/schema.
