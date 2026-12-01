import json
import os
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from .common import ToolError, command
from .config import valid_interface


NET_CLASS = Path("/sys/class/net")
VNSTAT = ("vnstat", "--config", "/etc/vnstat.conf")
VNSTAT_ENV = {**os.environ, "LC_ALL": "C"}


class StatsError(ToolError):
    pass


@dataclass(frozen=True)
class Traffic:
    rx: int
    tx: int

    def __post_init__(self):
        if any(type(value) is not int or value < 0 for value in (self.rx, self.tx)):
            raise ValueError("invalid byte counters")

    def below(self, other):
        return self.rx < other.rx or self.tx < other.tx

    def with_delta(self, current, baseline):
        return Traffic(self.rx + current.rx - baseline.rx, self.tx + current.tx - baseline.tx)

    def deficit(self, ratio):
        numerator, denominator = ratio.as_integer_ratio()
        required = (self.tx * numerator + denominator - 1) // denominator
        return max(0, required - self.rx)


@dataclass(frozen=True)
class Snapshot:
    traffic: Traffic
    total: Traffic
    created: int
    updated: int


@dataclass(frozen=True)
class VNStatSettings:
    use_utc: bool
    month_rotate: int
    max_age: int

    def date_at(self, timestamp):
        return datetime.fromtimestamp(timestamp, timezone.utc if self.use_utc else None).date()

    def period_key(self, period, today):
        if period == "total":
            return None
        if period == "month":
            return (today - timedelta(days=self.month_rotate - 1)).replace(day=1)
        return today


def interfaces():
    return sorted(item.name for item in NET_CLASS.iterdir() if valid_interface(item.name))


def select_interface(config):
    candidates = interfaces()
    if config.interface is not None:
        if config.interface in candidates:
            return config.interface
        raise StatsError(f"网卡 {config.interface} 不存在，请从菜单重新选择")
    try:
        for family in ("-4", "-6"):
            routes = json.loads(command(["ip", "-j", family, "route", "show", "default"]))
            for route in sorted(routes, key=lambda route: route.get("metric", 0)):
                device = route.get("dev")
                if device in candidates:
                    return device
    except (ValueError, TypeError, AttributeError) as error:
        raise StatsError("无法解析系统默认路由") from error
    raise StatsError("没有可用的默认路由网卡，请从菜单手动选择网卡")


def watch_interface(interface):
    watched = command([*VNSTAT, "--dbiflist", "1"], env=VNSTAT_ENV).split()
    if interface not in watched:
        command([*VNSTAT, "-i", interface, "--add"], env=VNSTAT_ENV)


def read_settings():
    output = command([*VNSTAT, "--showconfig"], env=VNSTAT_ENV)
    values = {
        name: int(value)
        for name, value in re.findall(
            r"^[ \t]*(UseUTC|MonthRotate|SaveInterval|UpdateInterval)[ \t]+([0-9]+)[ \t]*$",
            output, re.MULTILINE | re.IGNORECASE,
        )
    }
    settings = {name.lower(): value for name, value in values.items()}
    return VNStatSettings(
        use_utc=bool(settings.get("useutc", 0)),
        month_rotate=settings.get("monthrotate", 1),
        max_age=settings.get("saveinterval", 5) * 60 + settings.get("updateinterval", 20) + 30,
    )


def read_counters(interface):
    device = NET_CLASS / interface
    try:
        ifindex = int((device / "ifindex").read_text())
        counters = Traffic(
            rx=int((device / "statistics/rx_bytes").read_text()),
            tx=int((device / "statistics/tx_bytes").read_text()),
        )
        if ifindex != int((device / "ifindex").read_text()):
            raise StatsError(f"网卡 {interface} 已重建")
        return ifindex, counters
    except (OSError, ValueError) as error:
        raise StatsError(f"无法读取网卡 {interface} 的实时统计") from error


def bucket_date(entry):
    fields = entry["date"]
    return date(fields["year"], fields["month"], fields.get("day", 1))


def read_snapshot(interface, period, settings, now):
    mode, count = {"total": ("s", "1"), "day": ("d", "1"), "month": ("m", "2"), "last7": ("d", "7")}[period]
    try:
        data = json.loads(command([*VNSTAT, "-i", interface, "--json", mode, count], env=VNSTAT_ENV))
        row = next(item for item in data["interfaces"] if item["name"] == interface)
        updated, created = row["updated"]["timestamp"], row["created"]["timestamp"]
        if type(updated) is not int or type(created) is not int or not 0 < created <= updated:
            raise ValueError("invalid timestamps")
        age = now - updated
        if age > settings.max_age or age < -5:
            raise StatsError(f"vnStat 快照时间异常（与当前相差 {age:.0f} 秒），请检查 vnstat 服务")
        today = settings.date_at(now)
        period_key = settings.period_key(period, today)
        if period_key != settings.period_key(period, settings.date_at(updated)):
            raise StatsError("vnStat 正在等待当前统计周期的首个快照")
        entries = row["traffic"]
        total = Traffic(rx=entries["total"]["rx"], tx=entries["total"]["tx"])
        if period == "total":
            traffic = total
        else:
            table = "month" if period == "month" else "day"
            first_day = today - timedelta(days=6) if period == "last7" else period_key
            last_day = period_key if period == "month" else today
            buckets = [
                Traffic(rx=entry["rx"], tx=entry["tx"])
                for entry in entries[table]
                if first_day <= bucket_date(entry) <= last_day
            ]
            if not buckets:
                raise StatsError(f"vnStat 暂无网卡 {interface} 的当前周期数据")
            traffic = Traffic(rx=sum(bucket.rx for bucket in buckets), tx=sum(bucket.tx for bucket in buckets))
        return Snapshot(traffic, total, created, updated)
    except StatsError:
        raise
    except (KeyError, StopIteration, TypeError, ValueError, OverflowError, OSError, ToolError) as error:
        raise StatsError(f"无法读取网卡 {interface} 的 vnStat 统计（{error}）") from error


class TrafficReader:
    def __init__(self, interface, period):
        self.interface = interface
        self.period = period
        self.settings = read_settings()
        self.snapshot = None
        self.last_raw = None
        self.index = None
        self.period_key = None
        self.baseline = None

    def sample(self):
        now = datetime.now(timezone.utc).timestamp()
        period_key = self.settings.period_key(self.period, self.settings.date_at(now))
        index, raw = read_counters(self.interface)
        if self.snapshot is not None:
            if period_key != self.period_key:
                raise StatsError("统计周期已结束")
            self.check_counters(index, raw)
        snapshot = read_snapshot(self.interface, self.period, self.settings, now)
        current_index, current = read_counters(self.interface)
        if index != current_index or current.below(raw):
            raise StatsError(f"网卡 {self.interface} 的计数器已重置")
        if self.snapshot is not None and (
            snapshot.created != self.snapshot.created or snapshot.updated < self.snapshot.updated
            or snapshot.total.below(self.snapshot.total)
        ):
            raise StatsError(f"网卡 {self.interface} 的 vnStat 统计已重置")
        if snapshot != self.snapshot:
            self.snapshot = snapshot
            self.baseline = current
        self.index, self.last_raw, self.period_key = current_index, current, period_key
        return self.snapshot.traffic.with_delta(current, self.baseline)

    def check_counters(self, index, raw):
        if index != self.index or raw.below(self.last_raw):
            raise StatsError(f"网卡 {self.interface} 的计数器已重置")

    def current_estimate(self):
        index, raw = read_counters(self.interface)
        self.check_counters(index, raw)
        return self.snapshot.traffic.with_delta(raw, self.baseline)
