import re
from dataclasses import asdict, dataclass
from datetime import time
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit

from .common import APP_DIR, CONFIG_FILE, PERIODS, ToolError, read_json


DAY_MINUTES = 24 * 60
TARGET_SPREAD = Decimal("0.20")
MAX_INTEGER = (1 << 63) - 1
DEFAULT_CONFIG = APP_DIR / "config.json"


def clock_time(value, label):
    if not isinstance(value, str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value):
        raise ToolError(f"{label}请输入 24 小时制 HH:MM")
    return time.fromisoformat(value)


def as_minutes(value):
    return value.hour * 60 + value.minute


def positive_integer(value, label, *, minimum=1, maximum=MAX_INTEGER):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ToolError(f"{label}需为 {minimum} 到 {maximum} 之间的整数")
    return value


def parse_ratio(value):
    value = str(value).strip().removeprefix("1:")
    if not re.fullmatch(r"[0-9]{1,6}(?:\.[0-9]{1,6})?", value) or Decimal(value) <= 0:
        raise ToolError("比例请输入 1:正数，例如 1:2 或 1:2.15")
    return Decimal(value)


def valid_interface(name):
    return isinstance(name, str) and re.fullmatch(r"[-A-Za-z0-9_.:]{1,15}", name) and name not in {
        ".", "..", "lo",
    }


@dataclass(frozen=True)
class Source:
    name: str
    url: str
    enabled: bool

    def __post_init__(self):
        if not isinstance(self.name, str) or not self.name.strip() or not self.name.isprintable():
            raise ToolError("下载源名称不能为空，且需使用可打印字符")
        if not isinstance(self.url, str) or not self.url.isprintable() or any(c.isspace() for c in self.url):
            raise ToolError("请输入完整的 HTTP 或 HTTPS 直链")
        try:
            url = urlsplit(self.url)
            valid = (
                url.scheme in {"http", "https"} and url.hostname
                and url.username is None and not url.fragment
                and (url.port is None or url.port > 0)
            )
        except ValueError:
            valid = False
        if not valid:
            raise ToolError("请输入不含登录凭据或片段的 HTTP 或 HTTPS 直链")
        if type(self.enabled) is not bool:
            raise ToolError("下载源启用状态需为 true 或 false")


@dataclass(frozen=True)
class Schedule:
    enabled: bool
    base_time: str
    jitter_minutes: int
    cutoff_time: str

    def __post_init__(self):
        if type(self.enabled) is not bool:
            raise ToolError("定时启用状态需为 true 或 false")
        clock_time(self.base_time, "基准时间")
        cutoff = as_minutes(clock_time(self.cutoff_time, "截止时间"))
        positive_integer(self.jitter_minutes, "随机偏移分钟数", minimum=0, maximum=719)
        if (cutoff - self.start_minute) % DAY_MINUTES <= 2 * self.jitter_minutes:
            raise ToolError("截止时间需晚于本次随机窗口，且早于次日窗口")

    @property
    def start_minute(self):
        center = as_minutes(time.fromisoformat(self.base_time))
        return (center - self.jitter_minutes) % DAY_MINUTES

    @property
    def cutoff_minutes_from_start(self):
        cutoff = as_minutes(time.fromisoformat(self.cutoff_time))
        return (cutoff - self.start_minute) % DAY_MINUTES


@dataclass(frozen=True)
class Config:
    interface: str | None
    period: str
    target_ratio: Decimal
    rate_mbps: int
    max_bytes_per_run: int
    schedule: Schedule
    sources: tuple[Source, ...]

    def __post_init__(self):
        if self.interface is not None and not valid_interface(self.interface):
            raise ToolError("网卡名称无效")
        if self.period not in PERIODS:
            raise ToolError("统计周期无效")
        parse_ratio(self.target_ratio)
        positive_integer(self.rate_mbps, "带宽（Mbps）", maximum=MAX_INTEGER // 125_000)
        positive_integer(self.max_bytes_per_run, "单次下载字节上限")
        if len({source.url for source in self.sources}) != len(self.sources):
            raise ToolError("下载源链接已存在")

    @property
    def rate_bytes(self):
        return self.rate_mbps * 125_000

    def to_json(self):
        contents = asdict(self)
        contents["target_ratio"] = str(self.target_ratio)
        return contents


def load_config(path: Path = CONFIG_FILE):
    try:
        raw = read_json(path)
        return Config(
            interface=raw["interface"],
            period=raw["period"],
            target_ratio=parse_ratio(raw["target_ratio"]),
            rate_mbps=raw["rate_mbps"],
            max_bytes_per_run=raw["max_bytes_per_run"],
            schedule=Schedule(**raw["schedule"]),
            sources=tuple(Source(**source) for source in raw["sources"]),
        )
    except (KeyError, TypeError) as error:
        raise ToolError(f"{path} 的配置字段无效或缺失") from error
