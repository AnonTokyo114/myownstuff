"""设备占用的回归。

两层都要测：

  * 内存表：同一进程内的重复占用。
  * 真子进程：两个独立进程抢同一个资源，**必须恰好一个成功**。
    早期版本只跑进程内测试和伪造的 PID 文件，审查用两个真实进程测出了
    "空占用文件被当残留，两个都成功"的竞争 —— 所以这里必须有真进程。
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import textwrap
import threading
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
        lease.release(item)
        self.assertIsNone(lease.holder("test:dev1"))

    def test_release_none_is_safe(self):
        lease.release(None)

    def test_stale_claim_is_reclaimed(self):
        """进程死掉留下的占用目录应被识别为残留并回收。"""
        resource = "test:stale"
        claim = lease._claim_dir(resource)
        claim.mkdir(parents=True, exist_ok=True)
        (claim / "owner").write_text("999999999\nGhost window\n",
                                     encoding="utf-8")
        try:
            self.assertIsNone(lease.holder(resource),
                              "死进程的占用不该被报告为占用中")
            item = lease.acquire(resource, "Window B")
            self.assertEqual(lease.holder(resource), "Window B")
            lease.release(item)
        finally:
            import shutil
            shutil.rmtree(claim, ignore_errors=True)

    def test_live_other_process_blocks(self):
        """别的活进程持有的占用要挡住本进程。"""
        resource = "test:live"
        other_pid = os.getppid()
        if other_pid <= 0 or other_pid == os.getpid():
            self.skipTest("no distinct live parent process to impersonate")
        claim = lease._claim_dir(resource)
        claim.mkdir(parents=True, exist_ok=True)
        (claim / "owner").write_text(f"{other_pid}\nOther window\n",
                                     encoding="utf-8")
        try:
            with self.assertRaises(lease.DeviceBusy) as ctx:
                lease.acquire(resource, "Window B")
            self.assertIn("Other window", str(ctx.exception))
        finally:
            import shutil
            shutil.rmtree(claim, ignore_errors=True)

    def test_release_all_clears_everything(self):
        lease.acquire("test:a", "W")
        lease.acquire("test:b", "W")
        lease.release_all()
        self.assertIsNone(lease.holder("test:a"))
        self.assertIsNone(lease.holder("test:b"))

    def test_lease_directory_is_absolute_and_shared(self):
        """锁目录必须是绝对路径且不依赖 cwd。"""
        root = lease._LEASE_ROOT
        self.assertTrue(root.is_absolute(),
                        f"lock directory must be absolute, got {root}")
        self.assertNotIn("..", str(root))


_CHILD = textwrap.dedent("""
    import sys, time
    sys.path.insert(0, {root!r})
    from core import device_lease as lease

    resource = sys.argv[1]
    owner = sys.argv[2]
    try:
        item = lease.acquire(resource, owner)
    except lease.DeviceBusy as exc:
        print("BUSY", exc.owner)
        sys.exit(3)
    print("ACQUIRED", owner)
    sys.stdout.flush()
    # 持有到父进程读完结果
    time.sleep(float(sys.argv[3]))
    lease.release(item)
""")


class CrossProcessTests(unittest.TestCase):
    """两个**真实子进程**抢同一个资源。"""

    def _script(self) -> Path:
        handle = tempfile.NamedTemporaryFile(
            "w", suffix=".py", delete=False, encoding="utf-8")
        handle.write(_CHILD.format(root=str(ROOT)))
        handle.close()
        return Path(handle.name)

    def test_exactly_one_of_two_processes_wins(self):
        script = self._script()
        resource = f"test:xproc-{os.getpid()}"
        try:
            first = subprocess.Popen(
                [sys.executable, str(script), resource, "Process A", "2.0"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            # 等 A 真正拿到占用再起 B，避免测到的只是"谁先跑"
            line = first.stdout.readline()
            self.assertIn("ACQUIRED", line,
                          f"first process did not acquire: {line!r}")

            second = subprocess.run(
                [sys.executable, str(script), resource, "Process B", "0.1"],
                capture_output=True, text=True, timeout=30)
            self.assertEqual(second.returncode, 3,
                             f"second process should be refused, got "
                             f"{second.returncode}: {second.stdout!r} "
                             f"{second.stderr!r}")
            self.assertIn("BUSY", second.stdout)

            first.wait(timeout=30)
        finally:
            script.unlink(missing_ok=True)
            lease.release_all()

    def test_simultaneous_acquire_has_one_winner(self):
        """同时起跑：只允许一个成功。这里测的是 mkdir 的原子性。"""
        script = self._script()
        resource = f"test:race-{os.getpid()}"
        try:
            processes = [
                subprocess.Popen(
                    [sys.executable, str(script), resource, f"P{i}", "0.6"],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                for i in range(4)
            ]
            results = []
            for process in processes:
                out, err = process.communicate(timeout=60)
                results.append((process.returncode, out, err))

            acquired = [r for r in results if r[0] == 0]
            busy = [r for r in results if r[0] == 3]
            self.assertEqual(len(acquired), 1,
                             f"expected exactly one winner, got {results}")
            self.assertEqual(len(busy), 3,
                             f"expected three refusals, got {results}")
        finally:
            script.unlink(missing_ok=True)
            lease.release_all()


if __name__ == "__main__":
    unittest.main()
