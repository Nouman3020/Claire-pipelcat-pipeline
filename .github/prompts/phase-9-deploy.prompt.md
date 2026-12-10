---
description: "Phase 9: production image, server deploy with docker compose, CI"
agent: agent
---

# Phase 9: deploy

## Goal
Build once, push the image, run it on the server with `docker compose --profile prod up -d`.

## Read first
`Dockerfile`, `docker-compose.yml`, `deploy/Caddyfile`, `docs/DEPLOY.md`

## Do
1. Verify `docker build` works and the image starts (`/health` ok) with `docker compose up`.
2. `.github/workflows/ci.yml`: on pull requests run ruff, format check, pytest.
3. `.github/workflows/image.yml`: on push to `main` build and push the image to GHCR (`ghcr.io/<owner>/claire:<sha>` and `:latest`) using the built-in `GITHUB_TOKEN`.
4. `deploy/deploy.sh`: on the server, `docker compose pull && docker compose --profile prod up -d`, then wait for `/health`.
5. Update `docs/DEPLOY.md` with any step you changed.

## Constraints
No secrets in the repo or workflows; the server keeps its own `.env`.

## Done when
A push to main publishes the image; on the server `./deploy/deploy.sh` brings Claire up behind HTTPS and a test call works.
