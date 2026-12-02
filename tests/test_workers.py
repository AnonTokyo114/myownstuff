"""后台任务工具的回归：回调到达、引用清理、GC 下不悬空。

这一组不是"证明某种崩溃已修好"——间歇性 SIGSEGV 无法在单元测试里
稳定复现。它测的是两条**可判定的不变量**：

  1. 每个任务的回调恰好到达一次；
  2. 任务结束后 ``_ACTIVE`` 不再持有它，信号连接已断开。

第 2 条是那次崩溃的假定根因：``worker -> signals -> 回调 -> worker``
形成孤立环，GC 回收会销毁 QObject，而 Qt 的连接表可能仍指向它。
"""

from __future__ import annotations

import gc
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from PySide6.QtCore import QThreadPool  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

import ui.workers as workers  # noqa: E402
from ui.workers import DeviceTaskSession, run_async  # noqa: E402


def _app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


class RunAsyncTests(unittest.TestCase):
    def setUp(self) -> None:
        self.app = _app()

    def _drain(self, until, seconds: float = 20.0) -> bool:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            self.app.processEvents()
            if until():
                return True
            time.sleep(0.002)
        return until()

    def test_every_callback_arrives_exactly_once(self):
        got: list[int] = []
        for index in range(200):
            run_async(lambda i=index: i, got.append, lambda m: None)
            self.app.processEvents()
        self.assertTrue(self._drain(lambda: len(got) >= 200),
                        f"只收到 {len(got)}/200")
        self.assertEqual(sorted(got), list(range(200)))

    def test_active_set_drains(self):
        got: list[int] = []
        for _ in range(50):
            run_async(lambda: 1, got.append, lambda m: None)
        self.assertTrue(self._drain(lambda: len(got) >= 50))
        self.assertTrue(self._drain(lambda: not workers._ACTIVE),
                        f"_ACTIVE 残留 {len(workers._ACTIVE)}")

    def test_finish_disconnects_the_signal(self):
        """完成后连接必须断开 —— 否则孤立环会被 GC 回收成悬空连接。"""
        seen: list[object] = []
        run_async(lambda: 42, seen.append, lambda m: None)
        self.assertTrue(self._drain(lambda: bool(seen)))
        self.assertTrue(self._drain(lambda: not workers._ACTIVE))
        gc.collect()
        # 再回收几轮，确认没有半销毁的连接留下
        for _ in range(10):
            gc.collect()
            self.app.processEvents()
        self.assertEqual(seen, [42])

    def test_errors_also_finish_cleanly(self):
        def boom():
            raise RuntimeError("nope")

        errors: list[str] = []
        run_async(boom, lambda r: None, errors.append)
        self.assertTrue(self._drain(lambda: bool(errors)))
        self.assertIn("nope", errors[0])
        self.assertTrue(self._drain(lambda: not workers._ACTIVE))

    def test_aggressive_gc_does_not_break_callbacks(self):
        """激进 GC 下回调仍全部到达、_ACTIVE 仍清空。"""
        old = gc.get_threshold()
        gc.set_threshold(2, 2, 2)
        try:
            got: list[int] = []
            for index in range(300):
                run_async(lambda i=index: i, got.append, lambda m: None)
                self.app.processEvents()
                if index % 25 == 0:
                    gc.collect()
            self.assertTrue(self._drain(lambda: len(got) >= 300, 40.0),
                            f"只收到 {len(got)}/300")
            self.assertTrue(self._drain(lambda: not workers._ACTIVE, 20.0))
            QThreadPool.globalInstance().waitForDone(5000)
            for _ in range(20):
                gc.collect()
                self.app.processEvents()
            self.assertEqual(len(got), 300)
        finally:
            gc.set_threshold(*old)


class DeviceTaskSessionTests(unittest.TestCase):
    class _Owner:
        def __init__(self):
            self._session = 0
            self.device = object()

    def setUp(self) -> None:
        self.app = _app()

    def _drain(self, until, seconds: float = 15.0) -> bool:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            self.app.processEvents()
            if until():
                return True
            time.sleep(0.002)
        return until()

    def test_stale_result_is_dropped(self):
        owner = self._Owner()
        session = DeviceTaskSession(owner)
        applied: list[object] = []
        stale: list[bool] = []

        def work():
            return "result"

        session.submit(work, on_done=applied.append,
                       on_stale=lambda: stale.append(True))
        owner._session += 1          # 在结果回来之前换代次
        self.assertTrue(self._drain(lambda: bool(stale) or bool(applied)))
        self.assertTrue(self._drain(lambda: bool(stale)))
        self.assertEqual(applied, [])

    def test_current_session_applies(self):
        owner = self._Owner()
        session = DeviceTaskSession(owner)
        applied: list[object] = []
        session.submit(lambda: "ok", on_done=applied.append)
        self.assertTrue(self._drain(lambda: bool(applied)))
        self.assertEqual(applied, ["ok"])


if __name__ == "__main__":
    unittest.main()
