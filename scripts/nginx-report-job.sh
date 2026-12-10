#!/usr/bin/env bash
# Daily on the server (evenements-nginx-report.timer): build the nginx latency report
# from the local docker logs and store it for the admin panel through the backend.
set -euo pipefail
cd -- "$(dirname -- "$0")/.."
out=${NGINX_REPORT_DIR:-/var/lib/evenements/nginx-latency}
report=$(python3 scripts/nginx_latency_report.py --local --out "$out")
docker exec -i backend python -m ops_reports store --kind nginx --date "$(basename "$report" .md)" < "$report"
# The raw logs stay on the server for a month; the reports live in the database.
find "$out" -type f -mtime +30 -delete
