import io
import os
import re
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from traffic_balancer import cli
from traffic_balancer.common import ToolError
from traffic_balancer.config import DEFAULT_CONFIG, load_config
from traffic_balancer.download import Transfer
from traffic_balancer.stats import Traffic
from traffic_balancer.terminal import Terminal, text_width


CONFIG = load_config(DEFAULT_CONFIG)
SAMPLE = ("eth0", Traffic(14_500_000, 23_120_000), "2026-12-01 17:30:00")
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


class DashboardTests(unittest.TestCase):
    def render(
        self, *, columns=80, term="xterm-256color", tty=True, no_color="",
        snapshot=SAMPLE, timer=None, progress=None,
    ):
        output = io.StringIO()
        with (
            redirect_stdout(output),
            patch.object(output, "isatty", return_value=tty),
            patch("sys.stdin.isatty", return_value=True),
            patch.dict(os.environ, {"TERM": term, "COLUMNS": str(columns), "LINES": "24", "NO_COLOR": no_color}),
            patch.object(cli, "read_traffic") as read_traffic,
            patch.object(cli, "timer_status", return_value=timer or {"ActiveState": "inactive"}),
            patch.object(cli, "current_progress", return_value=progress),
        ):
            if isinstance(snapshot, Exception):
                read_traffic.side_effect = snapshot
            else:
                read_traffic.return_value = snapshot
            cli.dashboard(Terminal(), CONFIG, "", False)
        return output.getvalue()

    def test_user_snapshot_fits_wide_terminal(self):
        output = self.render()
        self.assertIn("\x1b[2J\x1b[H", output)
        self.assertIn("\x1b[1;36m", output)
        lines = ANSI.sub("", output).splitlines()
        framed = [line for line in lines if line.startswith(("╭", "│", "├", "╰"))]
        self.assertGreater(len(framed), 10)
        self.assertTrue(all(text_width(line) == 80 for line in framed))
        self.assertLess(len(lines), 24)
        for value in ("31%", "31.74–36.36 MB", "约 3 秒", "北京", "已关闭"):
            self.assertIn(value, output)
        self.assertTrue(any("流量" in line and "定时与限速" in line for line in framed))

    def test_narrow_and_plain_layouts(self):
        narrow = ANSI.sub("", self.render(columns=42))
        self.assertNotIn("╭", narrow)
        self.assertIn("8  选择网卡", narrow)
        self.assertTrue(all(text_width(line) <= 42 for line in narrow.splitlines()))
        for options in ({"term": "dumb"}, {"tty": False}, {"no_color": "1"}):
            with self.subTest(**options):
                output = self.render(**options)
                self.assertNotIn("\x1b[1;36m", output)
                if not options.get("no_color"):
                    self.assertNotIn("\x1b", output)
                    self.assertNotIn("╭", output)

    def test_reached_unavailable_and_active_states(self):
        reached = self.render(snapshot=(SAMPLE[0], Traffic(46_240_000, 23_120_000), SAMPLE[2]))
        self.assertIn("已达标", reached)
        self.assertNotIn("缺口", reached)

        unavailable = self.render(snapshot=ToolError("网卡 eth0 不可用\n请重新选择网卡"))
        self.assertIn("流量统计暂不可用", unavailable)
        self.assertIn("请重新选择网卡", unavailable)
        self.assertIn("8  选择网卡", unavailable)

        active = self.render(
            timer={"ActiveState": "active", "NextElapseUSecRealtime": "Wed 2026-12-02 03:00:00 CST"},
            progress={"source": "清华大学镜像站", "received": 12_000_000, "deficit": 24_360_000},
        )
        self.assertIn("下次运行  Wed 2026-12-02 03:00:00 CST", active)
        self.assertIn("运行中  清华大学镜像站", active)
        self.assertIn("已接收 12.00 MB", active)
        self.assertIn("剩余缺口约 24.36 MB", active)

    def test_short_time_estimate(self):
        self.assertEqual(cli.estimate_time(1, CONFIG.rate_bytes), "不到 1 秒")
        self.assertEqual(cli.estimate_time(59 * CONFIG.rate_bytes + 1, CONFIG.rate_bytes), "约 60 秒")
        self.assertEqual(cli.estimate_time(60 * CONFIG.rate_bytes, CONFIG.rate_bytes), "约 1 分钟")


class MenuTests(unittest.TestCase):
    def test_navigation_keeps_results_and_applies_settings(self):
        config = CONFIG

        def save(previous, updated):
            nonlocal config
            self.assertEqual(previous, config)
            config = updated

        keys = [
            "", "invalid", "1", "invalid", "0", "4", "0",
            "5", "1", "5", "1", "6", "2", "50", "8", "0", "2", "3",
            "7", "1", "1", "0", "0",
        ]
        output = io.StringIO()
        response = Transfer(1_000_000, 206, 0.1, 1_000_000, {}, 0, False)
        with (
            redirect_stdout(output),
            patch("builtins.input", side_effect=keys),
            patch.object(cli, "load_config", side_effect=lambda: config),
            patch.object(cli, "read_traffic", return_value=SAMPLE) as read_traffic,
            patch.object(cli, "timer_status", side_effect=lambda: {
                "ActiveState": "active" if config.schedule.enabled else "inactive",
            }),
            patch.object(cli, "current_progress", return_value=None),
            patch.object(cli.State, "load", return_value=cli.State()),
            patch.object(cli, "history", return_value=[]),
            patch.object(cli, "save_config", side_effect=save) as save_config,
            patch.object(cli, "interfaces", return_value=["eth0"]),
            patch.object(cli, "start_manual") as start,
            patch.object(cli, "stop_jobs") as stop,
            patch.object(cli, "test_source", return_value=(response, None)) as source_test,
        ):
            self.assertEqual(cli.menu(), 0)
        text = output.getvalue()
        for label in (
            "请输入菜单中的编号", "请输入 0 返回", "预估缺口", "暂无执行记录",
            "定时设置已保存", "参数已保存", "已提交手动任务", "下载任务已停止", "下载源可用",
        ):
            self.assertIn(label, text)
        self.assertIn("限速       50 Mbps", text)
        self.assertNotIn("\x1b", text)
        self.assertGreater(read_traffic.call_count, 10)
        self.assertEqual(save_config.call_count, 3)
        self.assertFalse(config.schedule.enabled)
        self.assertIsNone(config.interface)
        self.assertEqual(config.rate_mbps, 50)
        start.assert_called_once()
        stop.assert_called_once()
        source_test.assert_called_once_with(config, CONFIG.sources[0])

    def test_status_preview_and_history_flags_print_plain_text(self):
        with (
            patch.object(cli, "CONFIG_FILE", DEFAULT_CONFIG),
            patch("os.geteuid", return_value=0),
            patch.object(cli, "load_config", return_value=CONFIG),
            patch.object(cli, "read_traffic", return_value=SAMPLE),
            patch.object(cli, "timer_status", return_value={"ActiveState": "inactive"}),
            patch.object(cli, "current_progress", return_value=None),
            patch.object(cli.State, "load", return_value=cli.State()),
            patch.object(cli, "history", return_value=[]),
        ):
            for flag, label in (
                ("--status", "限速 100 Mbps"), ("--dry-run", "约 3 秒"), ("--history", "暂无执行记录"),
            ):
                with self.subTest(flag=flag), redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(cli.main([flag]), 0)
                    self.assertIn(label, output.getvalue())
                    self.assertNotIn("\x1b", output.getvalue())


if __name__ == "__main__":
    unittest.main()
