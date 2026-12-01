import os
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from .common import CONFIG_FILE, SETTINGS_LOCK, ToolError, atomic_write, command, file_lock, write_json
from .config import load_config


BEIJING = ZoneInfo("Asia/Shanghai")
TIMER = "traffic-balancer.timer"
MANUAL = "traffic-balancer@manual.service"
SCHEDULED = "traffic-balancer@scheduled.service"
DROP_IN = Path("/etc/systemd/system/traffic-balancer.timer.d/settings.conf")


@dataclass(frozen=True)
class Slot:
    day: str
    cutoff: datetime


def beijing_now():
    return datetime.now(BEIJING)


def schedule_slot(schedule, at):
    at = at.astimezone(BEIJING)
    day_start = at.replace(hour=0, minute=0, second=0, microsecond=0)
    start = day_start + timedelta(minutes=schedule.start_minute)
    if at < start:
        start -= timedelta(days=1)
    center = start + timedelta(minutes=schedule.jitter_minutes)
    end = start + timedelta(minutes=2 * schedule.jitter_minutes)
    if schedule.jitter_minutes == 0:
        in_window = at < start + timedelta(minutes=1)
    else:
        in_window = at <= end
    if not in_window:
        return None
    cutoff = start + timedelta(minutes=schedule.cutoff_minutes_from_start)
    return Slot(center.date().isoformat(), cutoff)


def timer_settings(schedule):
    hour, minute = divmod(schedule.start_minute, 60)
    return (
        "[Timer]\n"
        "OnCalendar=\n"
        f"OnCalendar=*-*-* {hour:02}:{minute:02}:00 Asia/Shanghai\n"
        f"RandomizedDelaySec={schedule.jitter_minutes * 120}s\n"
        "AccuracySec=1us\n"
        "FixedRandomDelay=false\n"
        "Persistent=false\n"
    )


def systemctl(*args):
    return command(["systemctl", *args], env={**os.environ, "TZ": BEIJING.key, "LC_ALL": "C"}, timeout=30).strip()


def apply_schedule(schedule):
    DROP_IN.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    atomic_write(DROP_IN, timer_settings(schedule), mode=0o644)
    systemctl("daemon-reload")
    if schedule.enabled:
        systemctl("enable", TIMER)
        systemctl("restart", TIMER)
    else:
        systemctl("disable", "--now", TIMER)


def save_config(previous, updated):
    with file_lock(SETTINGS_LOCK):
        if load_config() != previous:
            raise ToolError("配置已在另一个会话中修改，请刷新后重试")
        write_json(CONFIG_FILE, updated.to_json())
        if previous.schedule == updated.schedule:
            return
        try:
            apply_schedule(updated.schedule)
        except (OSError, ToolError) as error:
            try:
                write_json(CONFIG_FILE, previous.to_json())
                apply_schedule(previous.schedule)
            except (OSError, ToolError) as rollback_error:
                raise ToolError(f"定时设置失败（{error}），恢复也失败（{rollback_error}）") from rollback_error
            raise ToolError(f"定时设置失败，已恢复原设置（{error}）") from error


def timer_status():
    lines = systemctl(
        "show", TIMER, "--property=ActiveState", "--property=NextElapseUSecRealtime",
    ).splitlines()
    return dict(line.split("=", 1) for line in lines if "=" in line)


def start_manual():
    systemctl("start", "--no-block", MANUAL)


def stop_jobs():
    systemctl("stop", MANUAL, SCHEDULED)
