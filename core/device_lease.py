"""设备占用（lease）：同一台仪器同一时间只允许一个窗口驱动。

问题：主 GUI 里可以同时开着 PM100D 独立窗口和 Experiment 窗口，两边各自
持有自己的 ``DeviceSelector``，各自认为自己在跟那台功率计说话。真实仪器上
这会变成两条交错的 SCPI 问答 —— 一边的 ``reset_buffers`` 会把另一边在途的
回复清掉（review 已经复现过这个时序）。

**实现用操作系统文件锁**，不用"写一个 PID 文件、等一会儿看它还在不在"：

  * Windows：``msvcrt.locking(fd, LK_NBLCK, 1)``
  * POSIX：``fcntl.flock(fd, LOCK_EX | LOCK_NB)``

这样"谁持有占用"由内核维护：**进程退出（包括崩溃、被 kill）内核自动释放
锁**。残留文件不再是问题 —— 文件在、锁没了，就说明没人占用。

早期版本用 mkdir + 写 PID，靠"读不到 owner 就等 250 ms，然后当残留回收"。
那在逻辑上就是错的：**读不到不能证明进程死了**。一个进程可以在建好目录之后
被调度挂起，另一进程等够时间就把它活着的占用删了，两边同时持有。延长等待
只是改变触发时刻。

**这不是安全机制，是使用约束**：它防止两个窗口悄悄同时驱动同一台仪器，
不防止有人绕过这个模块直接开端口。
"""

from __future__ import annotations

import hashlib
import os
import sys
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path

#: 占用锁文件所在目录。用系统临时目录，**不**回退到 cwd ——
#: 否则从不同目录启动的两个进程会各用一套锁，彼此看不见。
_LEASE_ROOT = Path(tempfile.gettempdir()) / "myownstuff-device-leases"

#: 进程内的占用表：resource -> owner（只是快速失败，真正的仲裁在内核）
_LEASE_ACTIVE: dict[str, str] = {}
#: 本进程持有的 Lease（release_all 要能关掉它们持有的句柄）
_LEASE_LIVE: dict[str, "Lease"] = {}
_LEASE_LOCK = threading.Lock()


class DeviceBusy(RuntimeError):
    """资源已被别的窗口占用。"""

    def __init__(self, resource: str, owner: str) -> None:
        self.resource = resource
        self.owner = owner
        super().__init__(
            f"{resource} is in use by {owner}. Close that window or "
            f"disconnect it there first.")


@dataclass
class Lease:
    """一次占用。持有打开的句柄 —— 句柄关闭即释放锁。"""

    resource: str
    owner: str
    _fd: int | None = field(default=None, repr=False, compare=False)
    _released: bool = field(default=False, compare=False)

    @property
    def released(self) -> bool:
        return self._released


# ----------------------------------------------------------------------
def _lock_file(resource: str) -> Path:
    """资源标识 -> 锁文件（避免非法字符，不同资源不会撞名）。"""
    safe = "".join(c if c.isalnum() else "_" for c in resource)
    digest = hashlib.sha1(resource.encode("utf-8")).hexdigest()[:10]
    return _LEASE_ROOT / f"{safe[:60]}-{digest}.lock"


def _try_lock(fd: int) -> bool:
    """尝试对 fd 加非阻塞独占锁；返回是否成功。

    锁的范围是一个字节（从文件开头）。文件内容无关紧要，目的是让内核
    记住"这个句柄持有锁"。
    """
    try:
        os.lseek(fd, 0, os.SEEK_SET)
    except OSError:
        pass
    try:
        if sys.platform == "win32":
            import msvcrt
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                return True
            except OSError:
                return False
        import fcntl
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False
    except Exception:                                # noqa: BLE001
        return False


def _unlock(fd: int) -> None:
    try:
        if sys.platform == "win32":
            import msvcrt
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_UN)
    except Exception:                                # noqa: BLE001
        pass


def _read_best_effort(fd: int) -> str:
    """读文件里记录的占用者描述；失败返回空串。

    这只是为了给错误提示一个名字。**它的成败不影响占用判定** ——
    仲裁完全由内核锁负责。
    """
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        raw = os.read(fd, 512)
        text = raw.decode("utf-8", errors="replace").strip()
        return text.splitlines()[0] if text else ""
    except OSError:
        return ""


def _write_best_effort(fd: int, owner: str) -> None:
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, f"{owner}\n".encode("utf-8"))
        try:
            os.ftruncate(fd, len(owner) + 1)
        except OSError:
            pass
    except OSError:
        pass          # 写不进去不影响占用


# ----------------------------------------------------------------------
def acquire(resource: str, owner: str) -> Lease:
    """占用一个资源；已被占用时抛 :class:`DeviceBusy`。

    ``owner`` 是给人看的描述；``resource`` 必须**在发起连接前冻结**，
    并贯穿占用与释放。
    """
    with _LEASE_LOCK:
        held_by = _LEASE_ACTIVE.get(resource)
        if held_by is not None:
            raise DeviceBusy(resource, held_by)

        path = _lock_file(resource)
        try:
            _LEASE_ROOT.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o644)
        except OSError as exc:
            raise DeviceBusy(resource, f"lease unavailable ({exc})") from exc

        if not _try_lock(fd):
            # 用**已经打开的**这个 fd 读描述：Windows 上再加一个只读
            # 句柄去开被锁定的文件会失败，那时只能拿到默认文案。
            other = _read_best_effort(fd) or "another window"
            os.close(fd)
            raise DeviceBusy(resource, other)

        _write_best_effort(fd, owner)
        _LEASE_ACTIVE[resource] = owner
        lease = Lease(resource=resource, owner=owner, _fd=fd)
        _LEASE_LIVE[resource] = lease
        return lease


def release(lease: Lease | None) -> None:
    """释放占用；重复释放是安全的。

    关闭句柄就等于释放锁 —— 不依赖任何"清理文件"的操作。
    """
    if lease is None or lease._released:
        return
    with _LEASE_LOCK:
        _LEASE_ACTIVE.pop(lease.resource, None)
        _LEASE_LIVE.pop(lease.resource, None)
        fd, lease._fd = lease._fd, None
        if fd is not None:
            _unlock(fd)
            try:
                os.close(fd)
            except OSError:
                pass
        lease._released = True


def holder(resource: str) -> str | None:
    """当前占用者描述；没人占用返回 None。

    通过"能不能拿到锁"来判断，而不是看文件在不在。
    """
    with _LEASE_LOCK:
        local = _LEASE_ACTIVE.get(resource)
        if local is not None:
            return local

        path = _lock_file(resource)
        try:
            fd = os.open(str(path), os.O_RDWR)
        except OSError:
            return None           # 文件不存在 = 没人占用过
        try:
            if _try_lock(fd):
                _unlock(fd)
                return None       # 能拿到锁 = 没人占用
            return _read_best_effort(fd) or "another window"
        finally:
            os.close(fd)


def release_all() -> None:
    """释放本进程持有的全部占用（窗口关闭/进程退出时用）。"""
    with _LEASE_LOCK:
        live = list(_LEASE_LIVE.values())
        _LEASE_LIVE.clear()
        _LEASE_ACTIVE.clear()
    for lease in live:
        release(lease)
