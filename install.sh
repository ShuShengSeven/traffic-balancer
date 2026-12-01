#!/usr/bin/env bash
set -euo pipefail

if (( EUID != 0 )); then
    echo "请使用 sudo bash install.sh 安装" >&2
    exit 1
fi

project_dir=$(cd -- "$(dirname -- "$0")" && pwd)
app_dir=/opt/traffic-balancer
config_dir=/etc/traffic-balancer
unit_dir=/etc/systemd/system
entry=/usr/local/bin/tb

if ! systemctl show --property=Version --value >/dev/null; then
    echo "需要可用的 systemd 系统服务管理器" >&2
    exit 1
fi
if [[ -e "$entry" || -L "$entry" ]] && [[ "$(readlink -- "$entry" || true)" != "$app_dir/tb.py" ]]; then
    echo "$entry 已被其他程序占用" >&2
    exit 1
fi

missing=()
for dependency in python3 curl vnstat ip; do
    if ! command -v "$dependency" >/dev/null; then
        missing+=("$dependency")
    fi
done
if [[ ! -f /etc/vnstat.conf ]]; then
    missing+=("vnstat.conf")
fi
if (( ${#missing[@]} )) || [[ ! -f /usr/share/zoneinfo/Asia/Shanghai ]]; then
    if ! command -v apt-get >/dev/null; then
        echo "请通过系统包管理器安装 Python 3、curl、vnStat、iproute2、tzdata 和 CA 证书" >&2
        exit 1
    fi
    apt-get update
    apt-get install -y --no-install-recommends python3 curl vnstat iproute2 tzdata ca-certificates
fi

/usr/bin/python3 -B - "$project_dir" "$config_dir/config.json" <<'PY'
import sys
from pathlib import Path

if sys.version_info < (3, 10):
    sys.exit("需要 Python 3.10 或更高版本")
sys.path.insert(0, sys.argv[1])

from traffic_balancer.common import ToolError, command
from traffic_balancer.config import DEFAULT_CONFIG, load_config
from traffic_balancer.download import check_version

try:
    config = Path(sys.argv[2])
    load_config(config if config.exists() else DEFAULT_CONFIG)
    check_version(command(["curl", "--version"]))
    if not command(["vnstat", "--version"]).startswith("vnStat 2."):
        sys.exit("需要 vnStat 2.x")
    command(["vnstat", "--config", "/etc/vnstat.conf", "--showconfig"])
    command(["systemd-analyze", "calendar", "*-*-* 02:30:00 Asia/Shanghai"])
except (OSError, ToolError) as error:
    sys.exit(str(error))
PY

if [[ -f "$unit_dir/traffic-balancer.timer" ]]; then
    systemctl stop traffic-balancer.timer
    systemctl stop traffic-balancer@manual.service traffic-balancer@scheduled.service
fi

install -d -m 0755 "$app_dir/traffic_balancer" /usr/local/bin /etc/tmpfiles.d
install -d -m 0700 "$config_dir" /var/lib/traffic-balancer /var/log/traffic-balancer
install -m 0644 "$project_dir"/traffic_balancer/*.py "$app_dir/traffic_balancer/"
install -m 0755 "$project_dir/tb.py" "$app_dir/tb.py"
install -m 0755 "$project_dir/uninstall.sh" "$app_dir/uninstall.sh"
if [[ ! -e "$config_dir/config.json" ]]; then
    install -m 0600 "$project_dir/config.json" "$config_dir/config.json"
fi
install -m 0644 "$project_dir"/systemd/*.service "$project_dir"/systemd/*.timer "$unit_dir/"
install -m 0644 "$project_dir/systemd/traffic-balancer.conf" /etc/tmpfiles.d/traffic-balancer.conf
systemd-tmpfiles --create /etc/tmpfiles.d/traffic-balancer.conf
ln -sfn -- "$app_dir/tb.py" "$entry"

systemctl daemon-reload
systemctl enable --now vnstat.service
/usr/bin/python3 -B "$app_dir/tb.py" --setup
echo "安装完成。运行 sudo tb 打开工具箱。"
