# Contributing

## Build from source (Docker)

```bash
git clone https://github.com/iBRHooM/media-dl-bot.git
cd media-dl-bot
cp .env.example .env
nano .env
docker compose -f docker-compose.yaml -f docker-compose.dev.yaml up -d --build
```

This uses `docker-compose.dev.yaml` to build the image locally instead of pulling from GHCR.

## Running tests

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/ruff check .
.venv/bin/pytest
```

The same checks, plus a Docker build and smoke test, run in CI
(`.github/workflows/ci.yml`) on every pull request and push to `main`.
Tests cover pure logic only (no network, no Telegram), so they run in a
couple of seconds.

## Dependency updates

Dependabot opens PRs for GitHub Actions, Python dependencies
(`pyproject.toml`), Dockerfile base images and the compose
`telegram-bot-api` image. CI checks each one; merge when green.
Nothing is released automatically — tag a release as below. When a
compose image bump is merged, update the copy of the compose file in
`README.md` by hand.

## Releasing a new version

1. Bump `version` in `pyproject.toml`.
2. Add an entry to `CHANGELOG.md`.
3. Commit and push.
4. Tag the release: `git tag v0.1.1 && git push --tags`.

The GitHub Actions workflow (`.github/workflows/release.yml`) automatically builds a multi-arch image (`linux/amd64`, `linux/arm64`) and pushes it to GHCR with tags `0.1.1`, `0.1`, `0`, and `latest`.

The release fails before building if the tag doesn't match the `version`
in `pyproject.toml`. Running the workflow manually (Actions → Release →
Run workflow) only performs a test build of both platforms — it never
pushes an image, so `latest` always points at a tagged release.
