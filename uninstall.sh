#!/usr/bin/env bash
set -euo pipefail

if (( EUID != 0 )); then
    echo "请使用 sudo bash uninstall.sh 卸载" >&2
    exit 1
fi

app_dir=/opt/traffic-balancer
unit_dir=/etc/systemd/system
entry=/usr/local/bin/tb

if [[ -f "$unit_dir/traffic-balancer.timer" ]]; then
    systemctl disable --now traffic-balancer.timer
fi
if [[ -f "$unit_dir/traffic-balancer@.service" ]]; then
    systemctl stop traffic-balancer@manual.service traffic-balancer@scheduled.service
fi
if [[ -L "$entry" ]] && [[ "$(readlink -- "$entry")" == "$app_dir/tb.py" ]]; then
    rm -- "$entry"
fi

rm -f -- "$unit_dir/traffic-balancer.timer" "$unit_dir/traffic-balancer@.service"
rm -f -- "$unit_dir/traffic-balancer.timer.d/settings.conf" /etc/tmpfiles.d/traffic-balancer.conf
rm -f -- /run/traffic-balancer/progress.json
rmdir -- "$unit_dir/traffic-balancer.timer.d" /run/traffic-balancer 2>/dev/null || true
rm -rf -- "$app_dir"
systemctl daemon-reload
echo "TrafficBalancer 已卸载。配置位于 /etc/traffic-balancer，历史位于 /var/log/traffic-balancer。"
