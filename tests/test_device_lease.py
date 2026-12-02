"""设备占用的回归：同一资源同时只能有一个持有者。

跨进程那部分用一个伪造的 lease 文件模拟（写一个不存在的 PID），
不启动第二个进程 —— 这里要验的是"残留能被识别并回收"这条规则。
"""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import device_lease as lease  # noqa: E402


class LeaseTests(unittest.TestCase):
    def setUp(self) -> None:
        lease.release_all()

    def tearDown(self) -> None:
        lease.release_all()

    def test_acquire_and_release(self):
        item = lease.acquire("test:dev1", "Window A")
        self.assertEqual(lease.holder("test:dev1"), "Window A")
        lease.release(item)
        self.assertIsNone(lease.holder("test:dev1"))

    def test_second_acquire_is_refused(self):
        first = lease.acquire("test:dev1", "Window A")
        try:
            with self.assertRaises(lease.DeviceBusy) as ctx:
                lease.acquire("test:dev1", "Window B")
            self.assertIn("Window A", str(ctx.exception))
        finally:
            lease.release(first)

    def test_different_resources_do_not_collide(self):
        a = lease.acquire("test:dev1", "Window A")
        b = lease.acquire("test:dev2", "Window A")
        self.assertEqual(lease.holder("test:dev1"), "Window A")
        self.assertEqual(lease.holder("test:dev2"), "Window A")
        lease.release(a)
        lease.release(b)

    def test_release_is_idempotent(self):
        item = lease.acquire("test:dev1", "Window A")
        lease.release(item)
        lease.release(item)        # 第二次不应抛
        self.assertIsNone(lease.holder("test:dev1"))

    def test_release_none_is_safe(self):
        lease.release(None)

    def test_stale_file_is_reclaimed(self):
        """进程崩溃留下的 lease 文件应被识别为残留并回收。"""
        resource = "test:stale"
        path = lease._lease_file(resource)
        path.parent.mkdir(parents=True, exist_ok=True)
        # 用一个几乎不可能存在的 PID
        path.write_text("999999999\nGhost window\n", encoding="utf-8")
        try:
            self.assertIsNone(lease.holder(resource),
                              "死进程的占用不该被报告为占用中")
            item = lease.acquire(resource, "Window B")
            self.assertEqual(lease.holder(resource), "Window B")
            lease.release(item)
        finally:
            try:
                path.unlink()
            except OSError:
                pass

    def test_live_other_process_blocks(self):
        """别的活进程持有的占用要挡住本进程。

        不能用当前 PID 冒充 —— 同一进程内的重复占用由内存表负责，
        文件层会直接接管。这里用父进程（通常活着且不是自己）。
        """
        resource = "test:live"
        other_pid = os.getppid()
        if other_pid <= 0 or other_pid == os.getpid():
            self.skipTest("no distinct live parent process to impersonate")
        path = lease._lease_file(resource)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"{other_pid}\nOther window\n", encoding="utf-8")
        try:
            with self.assertRaises(lease.DeviceBusy) as ctx:
                lease.acquire(resource, "Window B")
            self.assertIn("Other window", str(ctx.exception))
        finally:
            try:
                path.unlink()
            except OSError:
                pass

    def test_release_all_clears_everything(self):
        lease.acquire("test:a", "W")
        lease.acquire("test:b", "W")
        lease.release_all()
        self.assertIsNone(lease.holder("test:a"))
        self.assertIsNone(lease.holder("test:b"))


if __name__ == "__main__":
    unittest.main()
