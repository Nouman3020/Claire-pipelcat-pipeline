# Deploy

Everything runs from one image with docker compose.

| Where | Command | What runs |
| --- | --- | --- |
| Your Mac | `docker compose --profile dev up --build` | claire + redis + ngrok tunnel (Twilio reaches your Mac) |
| Server | `docker compose --profile prod up -d` | claire + redis + Caddy (automatic HTTPS) |

## Local (Mac)

1. `cp .env.example .env` and fill it in. Set `NGROK_DOMAIN` and `PUBLIC_HOST` to your ngrok static domain, plus `NGROK_AUTHTOKEN`.
2. `docker compose --profile dev up --build`
3. Twilio Console > your **test** number > Voice:
   - A call comes in: Webhook `https://<PUBLIC_HOST>/twilio/voice` (POST)
   - Call status changes: `https://<PUBLIC_HOST>/twilio/status` (POST)
4. Call the number. ngrok's inspector is at http://localhost:4040.

## Server (first time)

1. A Linux VM (e.g. AWS EC2 `c7i.large`, Ubuntu 24.04) in the region nearest the callers. Open ports 80 and 443 only.
2. Install Docker Engine + compose plugin.
3. A DNS A record, e.g. `claire.yourdomain.com` -> the VM's static IP.
4. Copy `docker-compose.yml`, `deploy/` and a server `.env` (with `PUBLIC_HOST=claire.yourdomain.com`, `CLAIRE_IMAGE=ghcr.io/<owner>/claire:latest`, production keys) to `/opt/claire/`. `chmod 600 .env`.
5. `docker login ghcr.io` (a read-only token), then `cd /opt/claire && docker compose --profile prod up -d`.
6. Point the Twilio number's webhooks at `https://claire.yourdomain.com/...` (same paths as local). Set the number's **Primary handler fails** URL to a TwiML Bin with a short apology.

## Updating

`./deploy/deploy.sh` (Phase 9): pulls the new image and restarts. Compose gives live calls up to 30 minutes to finish (`stop_grace_period`) and uvicorn drains them (`--timeout-graceful-shutdown 1800`), so deploy outside peak hours.

## Checklist before real customers

- [ ] All tests and scenarios green; 15 real test calls done (docs/TEST_CALLS.md)
- [ ] p95 turn latency under 1.8 s on test calls
- [ ] Rotated keys in the server `.env`; nothing secret in Git
- [ ] Open items 1-3 in docs/OPEN_ITEMS.md answered
- [ ] Twilio signature check on; fallback URL set
- [ ] Logs checked: no PI
