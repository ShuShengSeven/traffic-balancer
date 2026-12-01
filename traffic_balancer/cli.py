import argparse
import os
from dataclasses import replace
from datetime import datetime
from decimal import Decimal, DecimalException

from .common import CONFIG_FILE, GB, PERIODS, SETTINGS_LOCK, ToolError, file_lock
from .config import MAX_INTEGER, TARGET_SPREAD, Source, load_config, parse_ratio, positive_integer
from .jobs import State, current_progress, display_ratio, estimate, history, run_job, test_source
from .scheduler import BEIJING, apply_schedule, save_config, start_manual, stop_jobs, timer_status
from .stats import Traffic, TrafficReader, interfaces, select_interface, watch_interface


def prompt(label, default=None):
    hint = f" [{default}]" if default is not None else ""
    answer = input(f"{label}{hint} > ").strip()
    return default if not answer and default is not None else answer


def integer(text, label):
    if not text.isascii() or not text.isdecimal() or len(text) > 19:
        raise ToolError(f"{label}需为整数")
    return int(text)


def format_bytes(value):
    if value < 1000:
        return f"{value} B"
    for divisor, abbreviation in ((GB, "GB"), (1_000_000, "MB"), (1000, "kB")):
        if value >= divisor:
            return f"{value / divisor:.2f} {abbreviation}"


def preview(config, traffic):
    low, high = estimate(traffic, config)
    if not low:
        print("上行流量为 0，跳过下载" if not traffic.tx else "已达目标下限，跳过下载")
        return
    print(f"预估缺口  {format_bytes(low)} 至 {format_bytes(high)}")
    budget = min(high, config.max_bytes_per_run)
    seconds = budget / config.rate_bytes
    print(f"预计下载至多 {format_bytes(budget)}，按限速估算约 {seconds / 60:.1f} 分钟")


def read_traffic(config):
    interface = select_interface(config)
    reader = TrafficReader(interface, config.period)
    traffic = reader.sample()
    updated = datetime.fromtimestamp(reader.snapshot.updated, BEIJING).strftime("%Y-%m-%d %H:%M:%S")
    print(f"网卡 {interface}    {PERIODS[config.period]}    采集于 {updated} 北京时间")
    print(f"上行 {format_bytes(traffic.tx)}    下行 {format_bytes(traffic.rx)}    比例 {display_ratio(traffic)}")
    return traffic


def status(config):
    try:
        preview(config, read_traffic(config))
    except (ToolError, OSError) as error:
        print(f"流量统计暂不可用（{error}）")

    schedule = config.schedule
    print(
        f"目标 1:{config.target_ratio} 至 1:{config.target_ratio + TARGET_SPREAD}"
        f"    限速 {config.rate_mbps} Mbps    单次上限 {format_bytes(config.max_bytes_per_run)}"
    )
    try:
        timer = timer_status()
        state = "已开启" if timer.get("ActiveState") == "active" else "已关闭"
        desired = "已开启" if schedule.enabled else "已关闭"
        if state != desired:
            state += f"（配置为{desired}）"
        next_time = timer.get("NextElapseUSecRealtime")
    except ToolError:
        state, next_time = "无法读取 systemd 状态", None
    print(f"定时 {state}    北京时间 {schedule.base_time} ±{schedule.jitter_minutes} 分钟    截止 {schedule.cutoff_time}")
    if next_time and next_time not in {"0", "n/a", "never"}:
        print(f"下次运行 {next_time}")
    progress = current_progress()
    if progress:
        print(
            f"运行中 {progress['source']}    已接收 {format_bytes(progress['received'])}"
            f"    初始计划 {format_bytes(progress['planned'])}    剩余缺口约 {format_bytes(progress['deficit'])}"
        )


def dry_run(config):
    traffic = read_traffic(config)
    preview(config, traffic)
    if estimate(traffic, config)[0]:
        state = State.load()
        sources = [source.name for source in config.sources if source.enabled and not state.cooling_down(source)]
        print(f"可用配置源  {', '.join(sources) if sources else '无'}")


def show_history():
    records = history()
    if not records:
        print("暂无执行记录")
        return
    for entry in records:
        before = Traffic(**entry["initial"]) if entry.get("initial") else None
        after = Traffic(**entry["final"]) if entry.get("final") else None
        kind = "定时" if entry["kind"] == "scheduled" else "手动"
        print(
            f"{entry['started']}  {kind}  {entry['interface'] or '—'}  "
            f"{display_ratio(before)} → {display_ratio(after)}  "
            f"{format_bytes(entry['received'])}  {entry['reason']}"
        )
        for source, error in entry["errors"].items():
            print(f"  {source}  {error}")


def schedule_menu(config):
    schedule = config.schedule
    print("1. " + ("关闭定时" if schedule.enabled else "开启定时"))
    print("2. 修改基准时间、随机偏移和截止时间")
    print("0. 返回")
    choice = prompt("定时设置")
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
    print("定时设置已保存")


def parameter_menu(config):
    print("1. 目标上下行比例    2. 带宽上限    3. 单次下载上限    4. 统计周期    0. 返回")
    choice = prompt("参数设置")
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
        for number, label in enumerate(PERIODS.values(), 1):
            print(f"{number}. {label}")
        index = integer(prompt("选择周期"), "周期编号")
        positive_integer(index, "周期编号", maximum=len(PERIODS))
        updated = replace(config, period=tuple(PERIODS)[index - 1])
    else:
        return
    save_config(config, updated)
    print("参数已保存")


def interface_menu(config):
    options = interfaces()
    print("0. 自动选择默认路由网卡")
    for number, name in enumerate(options, 1):
        print(f"{number}. {name}")
    answer = prompt("选择网卡（回车返回）")
    if not answer:
        return
    index = integer(answer, "网卡编号")
    positive_integer(index, "网卡编号", minimum=0, maximum=len(options))
    updated = replace(config, interface=options[index - 1] if index else None)
    device = select_interface(updated)
    watch_interface(device)
    save_config(config, updated)
    print(f"已选择 {device}")


def sources_menu(config):
    state = State.load()
    sources = list(config.sources)
    for number, source in enumerate(sources, 1):
        enabled = "启用" if source.enabled else "停用"
        cooldown = "，冷却中" if state.cooling_down(source) else ""
        print(f"{number}. {source.name}（{enabled}{cooldown}）  {source.url}")
    if not sources:
        print("暂无下载源")
    print("1. 测试    2. 新增    3. 启用或停用    4. 删除    0. 返回")
    choice = prompt("下载源管理")
    if choice == "2":
        sources.append(Source(prompt("名称"), prompt("HTTP(S) 直链"), True))
    elif choice in {"1", "3", "4"}:
        if not sources:
            raise ToolError("请先添加下载源")
        index = integer(prompt("源编号"), "源编号")
        positive_integer(index, "源编号", maximum=len(sources))
        source = sources[index - 1]
        if choice == "1":
            print("正在测试，按 Ctrl+C 停止")
            result, error = test_source(config, source)
            print(
                f"HTTP {result.status or '—'}    首字节 {result.first_byte_seconds * 1000:.0f} ms"
                f"    {result.bytes_per_second * 8 / 1_000_000:.2f} Mbps"
                f"    已接收 {format_bytes(result.bytes_received)}"
            )
            print(error or "下载源可用")
            return
        if choice == "3":
            sources[index - 1] = replace(source, enabled=not source.enabled)
        else:
            del sources[index - 1]
    else:
        return
    save_config(config, replace(config, sources=tuple(sources)))
    print("下载源已保存")


def menu():
    print("\nTrafficBalancer")
    while True:
        config = load_config()
        status(config)
        print("\n1. 演练    2. 手动运行    3. 停止任务    4. 历史记录")
        print("5. 定时设置    6. 流量参数    7. 下载源管理    8. 选择网卡    0. 退出")
        try:
            choice = prompt("选择")
            if choice == "0":
                return 0
            if choice == "1":
                dry_run(config)
            elif choice == "2":
                start_manual()
                print("已提交手动任务")
            elif choice == "3":
                stop_jobs()
                print("下载任务已停止")
            elif choice == "4":
                show_history()
            elif choice == "5":
                schedule_menu(config)
            elif choice == "6":
                parameter_menu(config)
            elif choice == "7":
                sources_menu(config)
            elif choice == "8":
                interface_menu(config)
            elif choice:
                print("请输入菜单中的编号")
            else:
                continue
            prompt("回车返回工具箱")
        except (ToolError, OSError) as error:
            print(error)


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
            dry_run(load_config())
        elif args.run:
            start_manual()
            print("已提交手动任务")
        elif args.stop:
            stop_jobs()
            print("下载任务已停止")
        elif args.history:
            show_history()
        else:
            return menu()
    except (OSError, ToolError) as error:
        parser.exit(1, f"{error}\n")
    except (KeyboardInterrupt, EOFError):
        return 130
    return 0
