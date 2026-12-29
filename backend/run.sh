#!/bin/bash
# Starts the API for launchd. Applies pending migrations first, then serves on localhost only
# (a tunnel exposes it to the internet).
set -e
cd "$(dirname "$0")"
source .venv/bin/activate
alembic upgrade head
exec uvicorn app.main:app --host 127.0.0.1 --port 8000 --proxy-headers --forwarded-allow-ips="127.0.0.1"
