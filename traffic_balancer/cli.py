import argparse
import os
import sys
from dataclasses import replace
from datetime import datetime
from decimal import Decimal, DecimalException

from .common import CONFIG_FILE, GB, MB, PERIODS, SETTINGS_LOCK, ToolError, file_lock
from .config import MAX_INTEGER, TARGET_SPREAD, Source, load_config, parse_ratio, positive_integer
from .jobs import State, current_progress, display_ratio, estimate, history, run_job, test_source
from .scheduler import BEIJING, apply_schedule, save_config, start_manual, stop_jobs, timer_status
from .stats import Traffic, TrafficReader, interfaces, select_interface, watch_interface
from .terminal import Terminal


TASK_OPTIONS = ("1  预览补量", "2  手动运行", "3  停止任务", "4  历史记录")
SETTINGS_OPTIONS = ("5  定时设置", "6  流量参数", "7  下载源管理", "8  选择网卡")


def prompt(label, default=None):
    hint = f" [{default}]" if default is not None else ""
    ending = "" if sys.stdin.isatty() and sys.stdout.isatty() else "\n"
    answer = input(f"  {label}{hint} > {ending}").strip()
    return default if not answer and default is not None else answer


def integer(text, label):
    if not text.isascii() or not text.isdecimal() or len(text) > 19:
        raise ToolError(f"{label}需为整数")
    return int(text)


def format_bytes(value):
    if value < 1000:
        return f"{value} B"
    for divisor, abbreviation in ((GB, "GB"), (MB, "MB"), (1000, "kB")):
        if value >= divisor:
            return f"{value / divisor:.2f} {abbreviation}"


def estimate_time(byte_count, rate):
    if 0 < byte_count < rate:
        return "不到 1 秒"
    total_seconds = (byte_count + rate - 1) // rate
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        extra = f" {minutes} 分钟" if minutes else ""
        return f"约 {hours} 小时{extra}"
    if byte_count < 60 * rate:
        return f"约 {total_seconds} 秒"
    if seconds:
        return f"约 {minutes} 分 {seconds} 秒"
    return f"约 {minutes} 分钟"


def format_range(low, high):
    first, last = format_bytes(low), format_bytes(high)
    if first == last:
        return first
    first_number, first_unit = first.split()
    last_number, last_unit = last.split()
    if first_unit == last_unit:
        return f"{first_number}–{last_number} {last_unit}"
    return f"{first} 至 {last}"


def preview_lines(config, traffic):
    low, high = estimate(traffic, config)
    if not low:
        return ["上行流量为 0，跳过下载" if not traffic.tx else "已达目标下限，跳过下载"]
    budget = min(high, config.max_bytes_per_run)
    return [
        f"预估缺口  {format_bytes(low)} 至 {format_bytes(high)}",
        f"预计下载至多 {format_bytes(budget)}，按限速估算{estimate_time(budget, config.rate_bytes)}",
    ]


def read_traffic(config):
    interface = select_interface(config)
    reader = TrafficReader(interface, config.period)
    traffic = reader.sample()
    updated = datetime.fromtimestamp(reader.snapshot.updated, BEIJING).strftime("%Y-%m-%d %H:%M:%S")
    return interface, traffic, updated


def traffic_lines(config, interface, traffic, updated):
    return [
        f"网卡 {interface}    {PERIODS[config.period]}    采集于 {updated} 北京时间",
        f"上行 {format_bytes(traffic.tx)}    下行 {format_bytes(traffic.rx)}    比例 {display_ratio(traffic)}",
    ]


def schedule_status(schedule):
    try:
        timer = timer_status()
    except (ToolError, OSError):
        return "无法读取 systemd 状态", None
    active = timer.get("ActiveState") == "active"
    state = "已开启" if active else "已关闭"
    if active != schedule.enabled:
        desired = "已开启" if schedule.enabled else "已关闭"
        state += f"（配置为{desired}）"
    next_time = timer.get("NextElapseUSecRealtime")
    if not active or not next_time or next_time in {"0", "n/a", "never"}:
        next_time = None
    return state, next_time


def status(config):
    try:
        interface, traffic, updated = read_traffic(config)
        for line in traffic_lines(config, interface, traffic, updated) + preview_lines(config, traffic):
            print(line)
    except (ToolError, OSError) as error:
        print(f"流量统计暂不可用（{error}）")

    schedule = config.schedule
    print(
        f"目标 1:{config.target_ratio} 至 1:{config.target_ratio + TARGET_SPREAD}"
        f"    限速 {config.rate_mbps} Mbps    单次上限 {format_bytes(config.max_bytes_per_run)}"
    )
    state, next_time = schedule_status(schedule)
    print(f"定时 {state}    北京时间 {schedule.base_time} ±{schedule.jitter_minutes} 分钟    截止 {schedule.cutoff_time}")
    if next_time:
        print(f"下次运行 {next_time}")
    progress = current_progress()
    if progress:
        print(
            f"运行中 {progress['source']}    已接收 {format_bytes(progress['received'])}"
            f"    初始计划 {format_bytes(progress['planned'])}    剩余缺口约 {format_bytes(progress['deficit'])}"
        )


def dry_run_lines(config):
    interface, traffic, updated = read_traffic(config)
    rows = traffic_lines(config, interface, traffic, updated) + preview_lines(config, traffic)
    if estimate(traffic, config)[0]:
        state = State.load()
        sources = [source.name for source in config.sources if source.enabled and not state.cooling_down(source)]
        rows.append(f"可用配置源  {', '.join(sources) if sources else '无'}")
    return rows


def history_lines():
    records = history()
    if not records:
        return ["暂无执行记录"]
    rows = []
    for entry in records:
        before = Traffic(**entry["initial"]) if entry.get("initial") else None
        after = Traffic(**entry["final"]) if entry.get("final") else None
        kind = "定时" if entry["kind"] == "scheduled" else "手动"
        rows.append(
            f"{entry['started']}  {kind}  {entry['interface'] or '—'}  "
            f"{display_ratio(before)} → {display_ratio(after)}  "
            f"{format_bytes(entry['received'])}  {entry['reason']}"
        )
        for source, error in entry["errors"].items():
            rows.append(f"  {source}  {error}")
    return rows


def dashboard(terminal, config, message, error):
    period = PERIODS[config.period]
    target = f"1:{config.target_ratio.normalize():f}–{(config.target_ratio + TARGET_SPREAD).normalize():f}"
    timestamp = ""
    updates = []
    try:
        interface, traffic, updated = read_traffic(config)
    except (ToolError, OSError) as stats_error:
        interface = config.interface or "自动网卡"
        flow = [f"目标  {target}", "流量统计暂不可用"]
        updates.append(str(stats_error))
    else:
        timestamp = f"采集于 {updated} 北京时间"
        flow = [
            f"上行  {format_bytes(traffic.tx)}     下行  {format_bytes(traffic.rx)}",
            f"当前  {display_ratio(traffic)}      目标  {target}",
        ]
        low, high = estimate(traffic, config)
        if low:
            numerator, denominator = config.target_ratio.as_integer_ratio()
            percent = traffic.rx * denominator * 100 // (traffic.tx * numerator)
            filled = (percent * 16 + 50) // 100
            solid, empty = ("█", "·") if terminal.redraw else ("#", ".")
            bar = solid * filled + empty * (16 - filled)
            budget = min(high, config.max_bytes_per_run)
            flow.extend([
                f"达成  [{bar}]  {percent}%",
                f"缺口  {format_range(low, high)}",
                f"耗时  {estimate_time(budget, config.rate_bytes)}（按限速）",
            ])
        else:
            flow.append("已达标" if traffic.tx else "上行流量为 0，跳过补量")

    schedule = config.schedule
    state, next_time = schedule_status(schedule)
    settings = [
        f"定时       {state}",
        f"触发       {schedule.base_time} ±{schedule.jitter_minutes} 分钟",
        f"最晚截止   {schedule.cutoff_time}",
        f"限速       {config.rate_mbps} Mbps",
        f"单次上限   {format_bytes(config.max_bytes_per_run)}",
    ]
    if next_time:
        updates.append(f"下次运行  {next_time}")
    try:
        progress = current_progress()
    except (ToolError, OSError) as progress_error:
        updates.append(f"任务进度暂不可用（{progress_error}）")
    else:
        if progress:
            updates.append(
                f"运行中  {progress['source']}    已接收 {format_bytes(progress['received'])}"
                f"    剩余缺口约 {format_bytes(progress['deficit'])}"
            )

    terminal.dashboard(
        context=f"{interface} · {period}", timestamp=timestamp, traffic=flow, schedule=settings,
        tasks=TASK_OPTIONS, settings=SETTINGS_OPTIONS, updates=updates, message=message, error=error,
    )


def menu_choice(label, options):
    choice = prompt(label)
    if choice in ("", "0"):
        return "0"
    if choice not in options:
        raise ToolError("请输入菜单中的编号")
    return choice


def result_page(terminal, title, rows):
    message = ""
    while True:
        terminal.page(title, rows, ("0  返回",), message, error=True)
        if prompt("选择") in ("", "0"):
            return
        message = "请输入 0 返回"


def schedule_menu(terminal, config):
    schedule = config.schedule
    terminal.page("定时设置", (
        "当前设置  " + ("已开启" if schedule.enabled else "已关闭"),
        f"北京时间  {schedule.base_time} ±{schedule.jitter_minutes} 分钟    截止 {schedule.cutoff_time}",
    ), (
        "1  " + ("关闭定时" if schedule.enabled else "开启定时"),
        "2  修改基准时间、随机偏移和截止时间",
        "0  返回",
    ))
    choice = menu_choice("定时设置", ("1", "2"))
    if choice == "1":
        schedule = replace(schedule, enabled=not schedule.enabled)
    elif choice == "2":
        base = prompt("北京时间 HH:MM", schedule.base_time)
        jitter = integer(prompt("随机偏移分钟数", str(schedule.jitter_minutes)), "偏移量")
        cutoff = prompt("截止时间 HH:MM", schedule.cutoff_time)
        schedule = replace(schedule, base_time=base, jitter_minutes=jitter, cutoff_time=cutoff)
    else:
        return
    save_config(config, replace(config, schedule=schedule))
    return "定时设置已保存"


def parameter_menu(terminal, config):
    terminal.page("流量参数", options=(
        f"1  目标上下行比例   1:{config.target_ratio}",
        f"2  带宽上限         {config.rate_mbps} Mbps",
        f"3  单次下载上限     {format_bytes(config.max_bytes_per_run)}",
        f"4  统计周期         {PERIODS[config.period]}",
        "0  返回",
    ))
    choice = menu_choice("参数设置", ("1", "2", "3", "4"))
    if choice == "1":
        updated = replace(config, target_ratio=parse_ratio(prompt("最低目标比例", f"1:{config.target_ratio}")))
    elif choice == "2":
        rate = integer(prompt("下载带宽上限（Mbps）", str(config.rate_mbps)), "带宽")
        updated = replace(config, rate_mbps=rate)
    elif choice == "3":
        answer = prompt("单次下载上限（GB，可输入小数）", str(Decimal(config.max_bytes_per_run) / GB))
        try:
            size = Decimal(answer) * GB
            if not size.is_finite() or not 1 <= size <= MAX_INTEGER or size != size.to_integral_value():
                raise ValueError
            updated = replace(config, max_bytes_per_run=int(size))
        except (DecimalException, ValueError) as error:
            raise ToolError("请输入可换算为正整数字节的 GB 值") from error
    elif choice == "4":
        periods = {str(number): key for number, key in enumerate(PERIODS, 1)}
        terminal.page("统计周期", options=[
            f"{number}  {PERIODS[key]}" for number, key in periods.items()
        ] + ["0  返回"])
        selected = menu_choice("选择周期", periods)
        if selected == "0":
            return
        updated = replace(config, period=periods[selected])
    else:
        return
    save_config(config, updated)
    return "参数已保存"


def interface_menu(terminal, config):
    options = interfaces()
    devices = {str(number): name for number, name in enumerate(options, 1)}
    auto_choice = str(len(options) + 1)
    devices[auto_choice] = None
    terminal.page("选择网卡", (f"当前设置  {config.interface or '自动选择默认路由网卡'}",), [
        f"{number}  {name or '自动选择默认路由网卡'}" for number, name in devices.items()
    ] + ["0  返回"])
    choice = menu_choice("选择网卡", devices)
    if choice == "0":
        return
    updated = replace(config, interface=devices[choice])
    device = select_interface(updated)
    watch_interface(device)
    save_config(config, updated)
    return f"已选择 {device}"


def sources_menu(terminal, config):
    state = State.load()
    sources = list(config.sources)
    rows = []
    for number, source in enumerate(sources, 1):
        enabled = "启用" if source.enabled else "停用"
        cooldown = "，冷却中" if state.cooling_down(source) else ""
        rows.extend([f"{number}  {source.name}（{enabled}{cooldown}）", f"   {source.url}"])
    terminal.page("下载源管理", rows or ["暂无下载源"], (
        "1  测试", "2  新增", "3  启用或停用", "4  删除", "0  返回",
    ))
    choice = menu_choice("下载源管理", ("1", "2", "3", "4"))
    if choice == "2":
        sources.append(Source(prompt("名称"), prompt("HTTP(S) 直链"), True))
    elif choice in {"1", "3", "4"}:
        if not sources:
            raise ToolError("请先添加下载源")
        answer = prompt("源编号（0 返回）")
        if answer in ("", "0"):
            return
        index = integer(answer, "源编号")
        positive_integer(index, "源编号", maximum=len(sources))
        source = sources[index - 1]
        if choice == "1":
            terminal.page("下载源测试", (source.name, "正在测试，按 Ctrl+C 停止"))
            sys.stdout.flush()
            try:
                result, error = test_source(config, source)
                details = (
                    f"HTTP {result.status or '—'}    首字节 {result.first_byte_seconds * 1000:.0f} ms"
                    f"    {result.bytes_per_second * 8 / MB:.2f} Mbps"
                    f"    已接收 {format_bytes(result.bytes_received)}"
                )
                rows = (source.name, details, error or "下载源可用")
            except (ToolError, OSError) as test_error:
                rows = (source.name, str(test_error))
            result_page(terminal, "下载源测试", rows)
            return
        if choice == "3":
            sources[index - 1] = replace(source, enabled=not source.enabled)
        else:
            del sources[index - 1]
    else:
        return
    save_config(config, replace(config, sources=tuple(sources)))
    return "下载源已保存"


def menu():
    terminal = Terminal()
    settings = {
        "5": schedule_menu,
        "6": parameter_menu,
        "7": sources_menu,
        "8": interface_menu,
    }
    message, error = "", False
    while True:
        config = load_config()
        dashboard(terminal, config, message, error)
        choice = prompt("选择")
        if choice == "0":
            return 0
        message, error = "", False
        try:
            if choice == "1":
                result_page(terminal, "预览补量", dry_run_lines(config))
            elif choice == "2":
                start_manual()
                message = "已提交手动任务"
            elif choice == "3":
                stop_jobs()
                message = "下载任务已停止"
            elif choice == "4":
                result_page(terminal, "历史记录", history_lines())
            elif choice in settings:
                message = settings[choice](terminal, config) or ""
            elif choice:
                raise ToolError("请输入菜单中的编号")
        except (ToolError, OSError) as failure:
            message, error = str(failure), True


def setup():
    with file_lock(SETTINGS_LOCK):
        config = load_config()
        try:
            watch_interface(select_interface(config))
        except ToolError as error:
            print(f"请在工具箱中选择要采集的网卡（{error}）")
        apply_schedule(config.schedule)


def main(argv=None):
    parser = argparse.ArgumentParser(description="TrafficBalancer 流量平衡工具箱")
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--status", action="store_true", help="显示状态与运行进度")
    actions.add_argument("--dry-run", action="store_true", help="预估流量缺口及下载耗时")
    actions.add_argument("--run", action="store_true", help="在后台启动手动任务")
    actions.add_argument("--stop", action="store_true", help="停止手动或定时下载任务")
    actions.add_argument("--history", action="store_true", help="查看最近 20 次执行记录")
    actions.add_argument("--worker", choices=("scheduled", "manual"), help=argparse.SUPPRESS)
    actions.add_argument("--setup", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    try:
        if not CONFIG_FILE.exists():
            raise ToolError("请先运行 sudo bash install.sh 安装工具箱")
        if os.geteuid() != 0:
            raise ToolError("请使用 sudo tb 运行工具箱")
        if args.worker:
            return run_job(args.worker)
        if args.setup:
            setup()
        elif args.status:
            status(load_config())
        elif args.dry_run:
            print(*dry_run_lines(load_config()), sep="\n")
        elif args.run:
            start_manual()
            print("已提交手动任务")
        elif args.stop:
            stop_jobs()
            print("下载任务已停止")
        elif args.history:
            print(*history_lines(), sep="\n")
        else:
            return menu()
    except (OSError, ToolError) as error:
        parser.exit(1, f"{error}\n")
    except (KeyboardInterrupt, EOFError):
        return 130
    return 0
