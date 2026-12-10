#!/usr/bin/env bash
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
    exec sudo -n bash "$0" "$@"
fi

app_dir=$(cd -- "$(dirname -- "$0")/.." && pwd)
units_dir="$app_dir/deploy/systemd"
sed "s|@APP_DIR@|$app_dir|g" "$units_dir/evenements-nginx-report.service" > /etc/systemd/system/evenements-nginx-report.service
chmod 0644 /etc/systemd/system/evenements-nginx-report.service
install -m 0644 "$units_dir/evenements-nginx-report.timer" /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now evenements-nginx-report.timer
systemctl list-timers evenements-nginx-report.timer --no-pager
