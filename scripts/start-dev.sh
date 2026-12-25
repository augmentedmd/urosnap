#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT/backend"
source .venv/bin/activate
mkdir -p data
uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
