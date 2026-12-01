import json
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch

from traffic_balancer import jobs, scheduler, stats
from traffic_balancer.common import ToolError, file_lock
from traffic_balancer.config import DEFAULT_CONFIG, Schedule, load_config
from traffic_balancer.download import Cancellation, Transfer
from traffic_balancer.stats import Snapshot, StatsError, Traffic, TrafficReader, VNStatSettings


CONFIG = load_config(DEFAULT_CONFIG)


class ConfigurationTests(unittest.TestCase):
    def test_defaults_and_ratio(self):
        self.assertEqual(CONFIG.rate_bytes, 12_500_000)
        self.assertEqual(CONFIG.max_bytes_per_run, 50_000_000_000)
        self.assertEqual(CONFIG.period, "total")
        self.assertFalse(CONFIG.schedule.enabled)
        self.assertEqual(jobs.estimate(Traffic(200, 100), CONFIG), (0, 0))
        self.assertEqual(jobs.estimate(Traffic(0, 0), CONFIG), (0, 0))
        self.assertEqual(jobs.estimate(Traffic(99, 100), CONFIG), (101, 121))
        self.assertEqual(Traffic(0, 101).deficit(Decimal("2.13")), 216)

    def test_invalid_cutoff_and_rate(self):
        with self.assertRaises(ToolError):
            Schedule(True, "03:00", 30, "03:15")
        with self.assertRaises(ToolError):
            replace(CONFIG, rate_mbps=0)


class ScheduleTests(unittest.TestCase):
    def test_default_window_on_utc_host(self):
        schedule = CONFIG.schedule
        timer = scheduler.timer_settings(schedule)
        self.assertIn("OnCalendar=*-*-* 02:30:00 Asia/Shanghai", timer)
        self.assertIn("RandomizedDelaySec=3600s", timer)
        self.assertIn("Persistent=false", timer)

        def slot(value):
            return scheduler.schedule_slot(schedule, datetime.fromisoformat(value))

        self.assertIsNone(slot("2026-11-30T18:29:59+00:00"))
        self.assertEqual(slot("2026-11-30T18:30:00+00:00").day, "2026-12-01")
        self.assertEqual(slot("2026-11-30T19:30:00+00:00").cutoff.hour, 7)
        self.assertIsNone(slot("2026-11-30T19:30:01+00:00"))

    def test_midnight_and_zero_jitter(self):
        schedule = Schedule(True, "00:10", 30, "07:30")
        dates = ("2026-11-30T23:40:00+08:00", "2026-12-01T00:40:00+08:00")
        for date in dates:
            slot = scheduler.schedule_slot(schedule, datetime.fromisoformat(date))
            self.assertEqual(slot.day, "2026-12-01")
            self.assertEqual(slot.cutoff.isoformat(), "2026-12-01T07:30:00+08:00")
        fixed = Schedule(True, "03:00", 0, "03:01")
        self.assertIn("RandomizedDelaySec=0s", scheduler.timer_settings(fixed))
        self.assertIsNotNone(scheduler.schedule_slot(fixed, datetime.fromisoformat("2026-12-01T03:00:45+08:00")))

    def test_schedule_change_rolls_back(self):
        updated = replace(CONFIG, schedule=replace(CONFIG.schedule, enabled=True))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            config_path = path / "config.json"
            with (
                patch.object(scheduler, "SETTINGS_LOCK", path / "settings.lock"),
                patch.object(scheduler, "CONFIG_FILE", config_path),
                patch.object(scheduler, "load_config", return_value=CONFIG),
                patch.object(scheduler, "apply_schedule", side_effect=[ToolError("systemd"), None]) as apply,
            ):
                with self.assertRaisesRegex(ToolError, "已恢复原设置"):
                    scheduler.save_config(CONFIG, updated)
            self.assertEqual(load_config(config_path), CONFIG)
            self.assertEqual([call.args[0] for call in apply.call_args_list], [updated.schedule, CONFIG.schedule])


class StatisticsTests(unittest.TestCase):
    def test_snapshot_periods_and_age(self):
        now = datetime(2026, 12, 2, 0, 1, tzinfo=timezone.utc).timestamp()
        settings = VNStatSettings(use_utc=True, month_rotate=5, max_age=400)
        raw = {"interfaces": [{
            "name": "eth0",
            "created": {"timestamp": 100},
            "updated": {"timestamp": int(now) - 25},
            "traffic": {
                "total": {"rx": 1234, "tx": 5678},
                "day": [
                    {"date": {"year": 2026, "month": 12, "day": 2}, "rx": 20, "tx": 10},
                    {"date": {"year": 2026, "month": 11, "day": 26}, "rx": 40, "tx": 30},
                    {"date": {"year": 2026, "month": 11, "day": 25}, "rx": 80, "tx": 60},
                ],
                "month": [
                    {"date": {"year": 2026, "month": 11}, "rx": 90, "tx": 70},
                    {"date": {"year": 2026, "month": 10}, "rx": 200, "tx": 170},
                ],
            },
        }]}
        with patch.object(stats, "command", side_effect=lambda *_args, **_kwargs: json.dumps(raw)):
            for period, expected in [
                ("total", Traffic(1234, 5678)), ("day", Traffic(20, 10)),
                ("last7", Traffic(60, 40)), ("month", Traffic(90, 70)),
            ]:
                self.assertEqual(stats.read_snapshot("eth0", period, settings, now).traffic, expected)
            with self.assertRaisesRegex(StatsError, "快照时间异常"):
                stats.read_snapshot("eth0", "total", settings, now + 500)
            raw["interfaces"][0]["updated"]["timestamp"] = int(now) - 61
            with self.assertRaisesRegex(StatsError, "当前统计周期"):
                stats.read_snapshot("eth0", "day", settings, now)

    def test_live_delta_rebase_and_reset(self):
        first = Snapshot(Traffic(1000, 2000), Traffic(1000, 2000), 99, 101)
        next_snapshot = Snapshot(Traffic(1080, 2080), Traffic(1080, 2080), 99, 102)
        counters = [
            (2, Traffic(100, 100)), (2, Traffic(100, 100)),
            (2, Traffic(150, 130)), (2, Traffic(160, 140)),
            (2, Traffic(180, 180)), (2, Traffic(180, 180)),
            (2, Traffic(1, 3)),
        ]
        with (
            patch.object(stats, "read_settings", return_value=VNStatSettings(True, 1, 400)),
            patch.object(stats, "read_snapshot", side_effect=[first, first, next_snapshot]),
            patch.object(stats, "read_counters", side_effect=counters),
        ):
            reader = TrafficReader("eth0", "total")
            self.assertEqual(reader.sample(), Traffic(1000, 2000))
            self.assertEqual(reader.sample(), Traffic(1060, 2040))
            self.assertEqual(reader.sample(), Traffic(1080, 2080))
            with self.assertRaisesRegex(StatsError, "重置"):
                reader.sample()


class JobTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name)
        for name, filename in [
            ("STATE_FILE", "state.json"), ("PROGRESS_FILE", "progress.json"),
            ("ACTIVITY_LOCK", "activity.lock"), ("SETTINGS_LOCK", "settings.lock"),
            ("LOG_FILE", "history.jsonl"),
            ("RUN_DIR", ""),
        ]:
            change = patch.object(jobs, name, self.path / filename)
            change.start()
            self.addCleanup(change.stop)

    def test_skip_without_download(self):
        for initial in (Traffic(0, 0), Traffic(200, 100)):
            reader = Mock()
            reader.sample.return_value = initial
            record = jobs.Record("manual", "now", interface="eth0")
            with patch.object(jobs, "receive") as receive:
                self.assertIn("跳过", jobs.balance(CONFIG, reader, jobs.State(), record, Cancellation(), lambda: 10))
            receive.assert_not_called()
            self.assertFalse((self.path / "progress.json").exists())

    def test_failed_partial_bytes_and_growing_upload_count_toward_cap(self):
        config = replace(CONFIG, max_bytes_per_run=80)
        reader = Mock()
        reader.sample.side_effect = [Traffic(150, 100), Traffic(162, 112), Traffic(230, 113)]
        record = jobs.Record("manual", "now", interface="eth0")
        response = [Transfer(12, 206, 0, 0, {}, 18, False), Transfer(68, 200, 0, 0, {}, 0, False)]
        with (
            patch.object(jobs, "receive", side_effect=response) as receive,
            patch.object(jobs, "command", return_value="curl 8.5.0"),
            patch.object(jobs, "draw_target", return_value=Decimal("2.1")),
        ):
            reason = jobs.balance(config, reader, jobs.State(), record, Cancellation(), lambda: 15)
        self.assertEqual([call.args[2] for call in receive.call_args_list], [60, 68])
        self.assertEqual([call.args[0] for call in receive.call_args_list], list(config.sources[:2]))
        self.assertEqual(record.received, 80)
        self.assertIn("单次下载上限", reason)

    def test_task_lock_and_scheduled_day_deduplication(self):
        at = datetime.fromisoformat("2026-12-01T02:45:00+08:00")
        config = replace(CONFIG, schedule=replace(CONFIG.schedule, enabled=True))
        with (
            patch.object(jobs, "beijing_now", return_value=at),
            patch.object(jobs, "load_config", return_value=config),
            patch.object(jobs, "select_interface", return_value="eth0"),
            patch.object(jobs, "TrafficReader"),
            patch.object(jobs, "balance", return_value="已完成") as balance,
            patch("builtins.print"),
        ):
            with file_lock(jobs.ACTIVITY_LOCK):
                jobs.run_job("manual")
            self.assertFalse(balance.called)
            jobs.run_job("scheduled")
            jobs.run_job("scheduled")
        balance.assert_called_once()
        self.assertEqual(jobs.State.load().last_scheduled_day, "2026-12-01")
        self.assertIn("已执行", jobs.history()[0]["reason"])


if __name__ == "__main__":
    unittest.main()
