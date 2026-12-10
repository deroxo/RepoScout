#!/usr/bin/env bash
set -euo pipefail

LOG_FILE="/tmp/reposcout.log"

if pgrep -f "uvicorn app.main:app" >/dev/null 2>&1; then
  echo "RepoScout is already running on port 8000."
  exit 0
fi

echo "Starting RepoScout Web Workbench on port 8000..."
nohup python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8000 > "$LOG_FILE" 2>&1 &

for _ in $(seq 1 20); do
  if curl -sf http://127.0.0.1:8000/api/health >/dev/null 2>&1; then
    echo "RepoScout is ready! Open the forwarded port 8000 preview."
    exit 0
  fi
  sleep 0.5
done

echo "RepoScout started in background (check $LOG_FILE if port 8000 is not yet ready)."
