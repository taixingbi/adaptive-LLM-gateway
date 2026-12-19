#!/usr/bin/env bash
# Start the local Bedrock observability dashboard on http://localhost:8080 (127.0.0.1 only).
#   bash observability/start_dashboard.sh            # start and open the browser
#   OPEN_BROWSER=0 bash observability/start_dashboard.sh
# Uses the existing ResearchAdmin identity (AWS profile research-admin); refuses other accounts and root credentials.
set -euo pipefail
cd "$(dirname "$0")"
export AWS_PROFILE="${AWS_PROFILE:-research-admin}" AWS_REGION=us-east-1 AWS_PAGER=""
PORT="${PORT:-8080}"
PY="${PYTHON:-python3}"
"$PY" -c "import boto3" 2>/dev/null || "$PY" -m pip install -q -r requirements.txt
if lsof -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; then echo "port $PORT is already in use"; exit 1; fi
if [ "${OPEN_BROWSER:-1}" = 1 ]; then
  ( for _ in $(seq 1 40); do curl -sf -o /dev/null "http://localhost:$PORT/api/health" && break; sleep 0.5; done
    command -v open >/dev/null && open "http://localhost:$PORT" || xdg-open "http://localhost:$PORT" 2>/dev/null || true ) &
fi
exec "$PY" server.py --port "$PORT" --profile "$AWS_PROFILE"
