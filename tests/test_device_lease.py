"""设备占用的回归。

仲裁现在由**操作系统文件锁**完成，所以这里测的是内核语义，不是我们自己的
"读文件判断"：

  * 内存表：同一进程内的重复占用。
  * 真子进程：两个独立进程抢同一个资源，必须恰好一个成功。
  * **慢发布**：A 拿到锁但还没写 owner，B 必须被拒 —— 早期版本会等
    0.25 s 后把 A 的活占用删掉，两边同时持有。
  * **残留文件**：文件还在但没人持锁时，占用应当可用。
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import textwrap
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

    def test_orphan_file_is_not_a_lease(self):
        """文件还在但没有锁 —— 说明没人占用。

        旧实现把"文件存在/内容读不到"当占用，只能靠超时回收；
        现在看锁，残留文件直接可用。
        """
        resource = "test:orphan"
        path = lease._lock_file(resource)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("ghost\n", encoding="utf-8")
        try:
            self.assertIsNone(lease.holder(resource))
            item = lease.acquire(resource, "Window B")
            self.assertEqual(lease.holder(resource), "Window B")
            lease.release(item)
        finally:
            path.unlink(missing_ok=True)

    def test_live_other_process_blocks(self):
        """别的活进程持有的锁要挡住本进程（用本进程自己持有的锁模拟）。"""
        resource = "test:live"
        other_pid = os.getppid()
        if other_pid <= 0 or other_pid == os.getpid():
            self.skipTest("no distinct live parent process")
        # 直接用另一个句柄占住文件锁，等同于"另一个活进程"
        path = lease._lock_file(resource)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o644)
        try:
            if not lease._try_lock(fd):
                self.skipTest("could not take the probe lock")
            os.lseek(fd, 0, 0)
            os.write(fd, b"Other window\n")
            # 只断言被拒：占用者描述是从锁文件里尽力读出来的，
            # 读不到时退回通用文案 —— 那不是正确性的一部分。
            with self.assertRaises(lease.DeviceBusy):
                lease.acquire(resource, "Window B")
        finally:
            lease._unlock(fd)
            os.close(fd)
            path.unlink(missing_ok=True)

    def test_release_all_clears_everything(self):
        lease.acquire("test:a", "W")
        lease.acquire("test:b", "W")
        lease.release_all()
        self.assertIsNone(lease.holder("test:a"))
        self.assertIsNone(lease.holder("test:b"))

    def test_lease_directory_is_absolute_and_shared(self):
        root = lease._LEASE_ROOT
        self.assertTrue(root.is_absolute(),
                        f"lock directory must be absolute, got {root}")


_CHILD = textwrap.dedent("""
    import sys, time
    sys.path.insert(0, {root!r})
    from core import device_lease as lease

    resource = sys.argv[1]
    owner = sys.argv[2]
    hold = float(sys.argv[3])
    # 可选：拿到锁后先不写 owner，模拟"发布很慢"
    skip_publish = len(sys.argv) > 4 and sys.argv[4] == "nopublish"
    try:
        if skip_publish:
            import os
            path = lease._lock_file(resource)
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o644)
            if not lease._try_lock(fd):
                print("BUSY pre")
                sys.exit(3)
            print("ACQUIRED", owner)
            sys.stdout.flush()
            time.sleep(hold)
            os.close(fd)
            sys.exit(0)
        item = lease.acquire(resource, owner)
    except lease.DeviceBusy as exc:
        print("BUSY", exc.owner)
        sys.exit(3)
    print("ACQUIRED", owner)
    sys.stdout.flush()
    time.sleep(hold)
    lease.release(item)
""")


class CrossProcessTests(unittest.TestCase):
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
            line = first.stdout.readline()
            self.assertIn("ACQUIRED", line,
                          f"first process did not acquire: {line!r}")

            second = subprocess.run(
                [sys.executable, str(script), resource, "Process B", "0.1"],
                capture_output=True, text=True, timeout=30)
            self.assertEqual(second.returncode, 3,
                             f"second should be refused, got "
                             f"{second.returncode}: {second.stdout!r}")
            first.wait(timeout=30)
        finally:
            script.unlink(missing_ok=True)
            lease.release_all()

    def test_simultaneous_acquire_has_one_winner(self):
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

    def test_slow_publisher_still_holds_the_lease(self):
        """A 拿到锁但还没写 owner，B 仍然要被拒。

        旧实现在这里等 0.25 s 后把 A 的活占用删了，两个进程同时持有。
        现在仲裁在内核：owner 还没写不影响"锁已被占用"这个事实。
        """
        script = self._script()
        resource = f"test:slowpub-{os.getpid()}"
        try:
            holder_process = subprocess.Popen(
                [sys.executable, str(script), resource, "Slow A", "2.0",
                 "nopublish"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            line = holder_process.stdout.readline()
            self.assertIn("ACQUIRED", line, f"A did not acquire: {line!r}")

            # 给足时间：旧实现 0.25 s 就会误判
            import time
            time.sleep(0.6)

            second = subprocess.run(
                [sys.executable, str(script), resource, "Process B", "0.1"],
                capture_output=True, text=True, timeout=30)
            self.assertEqual(
                second.returncode, 3,
                f"B must be refused while A holds the unpublish lock, got "
                f"{second.returncode}: {second.stdout!r}")
            holder_process.wait(timeout=30)
        finally:
            script.unlink(missing_ok=True)
            lease.release_all()


if __name__ == "__main__":
    unittest.main()
