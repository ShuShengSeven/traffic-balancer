import fcntl
import json
import os
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path


APP_DIR = Path(__file__).resolve().parent.parent
CONFIG_FILE = Path("/etc/traffic-balancer/config.json")
STATE_DIR = Path("/var/lib/traffic-balancer")
LOG_FILE = Path("/var/log/traffic-balancer/history.jsonl")
RUN_DIR = Path("/run/traffic-balancer")
ACTIVITY_LOCK = STATE_DIR / "activity.lock"
SETTINGS_LOCK = STATE_DIR / "settings.lock"
STATE_FILE = STATE_DIR / "state.json"
PROGRESS_FILE = RUN_DIR / "progress.json"

MB = 1_000_000
GB = 1_000_000_000
MIB = 1 << 20
PERIODS = {
    "total": "采集以来累计",
    "day": "当日",
    "month": "当月",
    "last7": "最近七个自然日",
}


class ToolError(Exception):
    """An error that can be shown to the administrator."""


def command(args, *, env=None, timeout=15):
    try:
        result = subprocess.run(
            args, text=True, encoding="utf-8", errors="replace",
            env=env, capture_output=True, timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ToolError(f"{args[0]} 执行失败（{error}）") from error
    if result.returncode:
        detail = (result.stderr.strip() or result.stdout.strip())[:500]
        raise ToolError(f"{args[0]} 执行失败（{detail or result.returncode}）")
    return result.stdout


def read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, UnicodeError) as error:
        raise ToolError(f"{path} 的 JSON 无效") from error


def atomic_write(path, contents, *, mode=0o600):
    descriptor, temporary_name = tempfile.mkstemp(dir=path.parent, prefix=".tb-")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as temporary:
            os.fchmod(temporary.fileno(), mode)
            temporary.write(contents)
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(temporary_name, path)
    finally:
        Path(temporary_name).unlink(missing_ok=True)


def write_json(path, value):
    atomic_write(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


@contextmanager
def file_lock(path, *, blocking=True):
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        operation = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
        try:
            fcntl.flock(descriptor, operation)
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        os.close(descriptor)
