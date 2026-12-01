import json
import random
import time
from contextlib import suppress
from collections import deque
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from urllib.parse import urlsplit

from .common import (
    ACTIVITY_LOCK, LOG_FILE, MB, MIB, PROGRESS_FILE, RUN_DIR, SETTINGS_LOCK,
    STATE_FILE, ToolError, command, file_lock, read_json, write_json,
)
from .config import TARGET_SPREAD, load_config
from .download import Cancellation, check_version, receive
from .scheduler import beijing_now, schedule_slot
from .stats import StatsError, Traffic, TrafficReader, select_interface


CHUNK_LIMIT = 1000 * MIB
TEST_LIMIT = 10 * MB
MANUAL_SECONDS = 4 * 3600 + 30 * 60


@dataclass
class State:
    last_scheduled_day: str = ""
    next_source: int = 0
    cooldowns: dict = field(default_factory=dict)

    @classmethod
    def load(cls):
        try:
            raw = read_json(STATE_FILE)
        except FileNotFoundError:
            return cls()
        try:
            now = time.time()
            return cls(
                last_scheduled_day=str(raw["last_scheduled_day"]),
                next_source=max(0, int(raw["next_source"])),
                cooldowns={host: float(until) for host, until in raw["cooldowns"].items() if float(until) > now},
            )
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError) as error:
            raise ToolError("任务状态文件损坏") from error

    def save(self):
        write_json(STATE_FILE, asdict(self))

    def cooling_down(self, source):
        return self.cooldowns.get(urlsplit(source.url).hostname, 0) > time.time()

    def note_response(self, source, result):
        until = result.cooldown_until(time.time())
        if until is not None:
            self.cooldowns[urlsplit(source.url).hostname] = until


def display_ratio(traffic):
    if traffic is None or traffic.tx == 0:
        return "—"
    return f"1:{Decimal(traffic.rx) / traffic.tx:.3f}"


def estimate(traffic, config):
    if traffic.tx == 0 or traffic.deficit(config.target_ratio) == 0:
        return 0, 0
    return traffic.deficit(config.target_ratio), traffic.deficit(config.target_ratio + TARGET_SPREAD)


def draw_target(config):
    subdivisions = 1_000_000
    step = random.randrange(int(TARGET_SPREAD * subdivisions) + 1)
    return config.target_ratio + Decimal(step) / subdivisions


@dataclass
class Record:
    kind: str
    started: str
    interface: str = ""
    period: str = ""
    target: str | None = None
    initial: Traffic | None = None
    final: Traffic | None = None
    received: int = 0
    reason: str = ""
    errors: dict = field(default_factory=dict)

    def save(self):
        data = asdict(self)
        data["finished"] = beijing_now().isoformat(timespec="seconds")
        line = (json.dumps(data, ensure_ascii=False) + "\n").encode("utf-8")
        if LOG_FILE.exists() and LOG_FILE.stat().st_size + len(line) > 10 * MB:
            for number in range(5, 0, -1):
                old = LOG_FILE if number == 1 else LOG_FILE.with_name(f"{LOG_FILE.name}.{number - 1}")
                if old.exists():
                    old.replace(LOG_FILE.with_name(f"{LOG_FILE.name}.{number}"))
        with LOG_FILE.open("ab") as log:
            log.write(line)


def history(limit=20):
    entries = []
    for number in range(6):
        path = LOG_FILE if number == 0 else LOG_FILE.with_name(f"{LOG_FILE.name}.{number}")
        try:
            with path.open(encoding="utf-8") as log:
                lines = deque(log, maxlen=limit)
        except FileNotFoundError:
            continue
        for line in reversed(lines):
            try:
                entries.append(json.loads(line))
            except ValueError:
                continue
            if len(entries) == limit:
                return entries
    return entries


def save_progress(record, source, received, planned, deficit, rate):
    write_json(PROGRESS_FILE, {
        "kind": record.kind,
        "started": record.started,
        "interface": record.interface,
        "source": source.name,
        "received": record.received + received,
        "planned": planned,
        "deficit": max(0, deficit - received),
        "rate_mbps": rate,
    })


def current_progress():
    try:
        with file_lock(ACTIVITY_LOCK, blocking=False) as acquired:
            if not acquired:
                return read_json(PROGRESS_FILE)
    except FileNotFoundError:
        pass
    return None


def balance(config, reader, state, record, cancellation, seconds_left):
    record.initial = record.final = reader.sample()
    if record.initial.tx == 0:
        return "上行流量为 0，已跳过"
    if not record.initial.deficit(config.target_ratio):
        return "已达目标下限，已跳过"

    target = draw_target(config)
    record.target = str(target)
    sources = [source for source in config.sources if source.enabled]
    if not sources:
        return "没有启用的下载源"
    check_version(command(["curl", "--version"]))
    RUN_DIR.mkdir(mode=0o700, exist_ok=True)
    planned = min(record.initial.deficit(target), config.max_bytes_per_run)
    failed = set()
    while not cancellation.requested and seconds_left() > 0:
        deficit = record.final.deficit(target)
        if not deficit:
            return "达到本次目标比例"
        remaining = config.max_bytes_per_run - record.received
        if remaining <= 0:
            return "达到单次下载上限"
        for _ in sources:
            source = sources[state.next_source % len(sources)]
            state.next_source = (state.next_source + 1) % len(sources)
            if source.url not in failed and not state.cooling_down(source):
                break
        else:
            return "没有可用的下载源"

        limit = min(deficit, remaining, CHUNK_LIMIT)

        def show(received):
            save_progress(record, source, received, planned, deficit, config.rate_mbps)

        show(0)
        result = receive(source, record.interface, limit, config.rate_bytes, seconds_left, cancellation, show)
        show(result.bytes_received)
        record.received += result.bytes_received
        state.note_response(source, result)
        state.save()
        error = result.error(limit)
        if error and not result.stopped:
            failed.add(source.url)
            record.errors[source.name] = error
        if result.stopped:
            with suppress(StatsError):
                record.final = reader.current_estimate()
            break
        record.final = reader.sample()
    return "用户已停止" if cancellation.requested else "达到运行截止时间"


def run_job(kind):
    record = Record(kind, beijing_now().isoformat(timespec="seconds"))
    with Cancellation() as cancellation, file_lock(ACTIVITY_LOCK, blocking=False) as acquired:
        if not acquired:
            print("另一项下载或源测试正在运行，已跳过", flush=True)
            return 0
        exit_code = 0
        try:
            with file_lock(SETTINGS_LOCK):
                config = load_config()
            state = State.load()
            now = beijing_now()
            if kind == "scheduled":
                if not config.schedule.enabled:
                    record.reason = "定时已关闭"
                    return 0
                slot = schedule_slot(config.schedule, now)
                if slot is None:
                    record.reason = "已错过随机窗口，已跳过"
                    return 0
                if slot.day <= state.last_scheduled_day:
                    record.reason = "本次窗口已执行，已跳过"
                    return 0
                state.last_scheduled_day = slot.day
                state.save()
                cutoff = slot.cutoff
                end = time.monotonic() + (cutoff - now).total_seconds()
            else:
                cutoff = None
                end = time.monotonic() + MANUAL_SECONDS

            def seconds_left():
                remaining = end - time.monotonic()
                return remaining if cutoff is None else min(remaining, (cutoff - beijing_now()).total_seconds())

            record.interface = select_interface(config)
            record.period = config.period
            reader = TrafficReader(record.interface, config.period)
            record.reason = balance(config, reader, state, record, cancellation, seconds_left)
        except (ToolError, OSError) as error:
            record.reason = f"任务结束（{error}）"
            exit_code = 1
        finally:
            PROGRESS_FILE.unlink(missing_ok=True)
            record.save()
            print(record.reason, flush=True)
        return exit_code


def test_source(config, source):
    with Cancellation() as cancellation, file_lock(ACTIVITY_LOCK, blocking=False) as acquired:
        if not acquired:
            raise ToolError("另一项下载或源测试正在运行")
        state = State.load()
        if state.cooling_down(source):
            raise ToolError("此下载源仍在冷却期")
        interface = select_interface(config)
        check_version(command(["curl", "--version"]))
        deadline = time.monotonic() + max(30, 10 + 2 * TEST_LIMIT / config.rate_bytes)
        result = receive(
            source, interface, TEST_LIMIT, config.rate_bytes,
            lambda: deadline - time.monotonic(), cancellation, lambda _: None,
        )
        state.note_response(source, result)
        state.save()
        return result, result.error(TEST_LIMIT)
