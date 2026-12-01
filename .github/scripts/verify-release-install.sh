#!/usr/bin/env bash
set -euo pipefail

config_file=/etc/traffic-balancer/config.json
history_file=/var/log/traffic-balancer/history.jsonl
timer=traffic-balancer.timer
manual_service=traffic-balancer@manual.service
scheduled_service=traffic-balancer@scheduled.service

# Reinstall and uninstall assertions require a fresh runner.
sudo test ! -e "$config_file"
test ! -e /usr/local/bin/tb
test ! -L /usr/local/bin/tb

install_command=$(awk '
    /^### 一键安装$/ { section = 1; next }
    section && /^~~~bash$/ { block = 1; next }
    block && /^~~~$/ { exit }
    block { print }
' README.md)
test -n "$install_command"
bash -o pipefail -c "$install_command"

test -x /usr/local/bin/tb
test "$(systemctl show "$timer" --property=UnitFileState --value)" = disabled
test "$(systemctl show "$timer" --property=ActiveState --value)" = inactive
systemctl is-active --quiet vnstat.service
sudo tb --status

scratch_dir=$(mktemp -d)
trap 'rm -rf -- "$scratch_dir"' EXIT
for ((attempt = 0; attempt < 60; attempt++)); do
    if sudo tb --dry-run > "$scratch_dir/dry-run.log" 2>&1; then
        break
    fi
    sleep 5
done
cat "$scratch_dir/dry-run.log"
grep -F '采集以来累计' "$scratch_dir/dry-run.log"

printf '1\n0\n0\n' |
    script -qefc 'stty rows 24 cols 80 && sudo env TERM=xterm-256color tb' /dev/null > "$scratch_dir/menu.log"
grep -Fq '╭' "$scratch_dir/menu.log"
grep -Fq 'TrafficBalancer / 预览补量' "$scratch_dir/menu.log"

# Exercise systemd jobs without pulling any traffic from the presets.
sudo python3 - "$config_file" <<'PY'
import json
import sys
from pathlib import Path

path = Path(sys.argv[1])
config = json.loads(path.read_text())
for source in config["sources"]:
    source["enabled"] = False
path.write_text(json.dumps(config, ensure_ascii=False))
PY

printf '6\n2\n50\n\n0\n' | sudo tb | grep -F '参数已保存'
sudo tb --status | grep -F '限速 50 Mbps'
printf '5\n1\n\n0\n' | sudo tb | grep -F '定时设置已保存'
systemctl is-enabled --quiet "$timer"
systemctl is-active --quiet "$timer"
sudo tb --status | grep -F '下次运行'
printf '5\n1\n\n0\n' | sudo tb | grep -F '定时设置已保存'
test "$(systemctl show "$timer" --property=UnitFileState --value)" = disabled
test "$(systemctl show "$timer" --property=ActiveState --value)" = inactive

sudo tb --run
for ((attempt = 0; attempt < 30; attempt++)); do
    if sudo test -s "$history_file"; then
        break
    fi
    sleep 1
done
sudo tb --history | grep -F '手动'
sudo python3 - "$history_file" <<'PY'
import json
import sys
from pathlib import Path

entries = [json.loads(line) for line in Path(sys.argv[1]).read_text().splitlines()]
assert any(
    entry["kind"] == "manual" and entry["received"] == 0 and entry["initial"] is not None
    for entry in entries
), entries
PY
sudo tb --stop
test "$(systemctl show "$manual_service" --property=ActiveState --value)" = inactive
test "$(systemctl show "$scheduled_service" --property=ActiveState --value)" = inactive

config_checksum=$(sudo sha256sum "$config_file")
history_checksum=$(sudo sha256sum "$history_file")
bash -o pipefail -c "$install_command"
test "$(sudo sha256sum "$config_file")" = "$config_checksum"
test "$(sudo sha256sum "$history_file")" = "$history_checksum"
sudo tb --status | grep -F '限速 50 Mbps'

sudo /opt/traffic-balancer/uninstall.sh
test ! -e /usr/local/bin/tb
test ! -L /usr/local/bin/tb
test ! -e /opt/traffic-balancer
test ! -e "/etc/systemd/system/$timer"
test ! -e /etc/systemd/system/traffic-balancer@.service
test ! -e /etc/systemd/system/traffic-balancer.timer.d/settings.conf
test "$(sudo sha256sum "$config_file")" = "$config_checksum"
test "$(sudo sha256sum "$history_file")" = "$history_checksum"
systemctl is-active --quiet vnstat.service
printf '%s\n' 'Release installation, timer controls, manual run, reinstall and uninstall passed.'
