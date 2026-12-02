"""设备占用（lease）：同一台仪器同一时间只允许一个窗口驱动。

问题：主 GUI 里可以同时开着 PM100D 独立窗口和 Experiment 窗口，两边各自
持有自己的 ``DeviceSelector``，各自认为自己在跟那台功率计说话。真实仪器上
这会变成两条交错的 SCPI 问答 —— 一边的 ``reset_buffers`` 会把另一边在途的
回复清掉（review 已经复现过这个时序）。

这里做一个**进程内 + 跨进程**的占用表：

  * 进程内：一个 ``set``，key 是资源标识。
  * 跨进程：``%TEMP%`` 下的一个独占文件，内容写 PID 和占用者描述。
    进程崩溃留下的文件在下一次请求时会被识别（PID 已不存在）并回收。

**这不是安全机制，是使用约束**：它防止两个窗口悄悄同时驱动同一台仪器，
不防止有人绕过这个模块直接开端口。

资源标识由调用方决定，约定用 ``"<kind>:<resource>"``：
``"daq:Dev1/ao0"``、``"pm100d:USB0::0x1313::0x8078::PM003667::0::INSTR"``。
"""

from __future__ import annotations

import os
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path

#: 占用文件的目录
_LEASE_DIR = Path(os.environ.get("TEMP", os.environ.get("TMP", "."))) / \
    "myownstuff-device-leases"

#: 进程内的占用表：resource -> owner
_ACTIVE: dict[str, str] = {}
#: 保护 _ACTIVE 和文件操作的锁
_LOCK = threading.Lock()


class DeviceBusy(RuntimeError):
    """资源已被别的窗口占用。"""

    def __init__(self, resource: str, owner: str) -> None:
        self.resource = resource
        self.owner = owner
        super().__init__(
            f"{resource} is in use by {owner}. Close that window or "
            f"disconnect it there first.")


@dataclass(frozen=True)
class Lease:
    """一次占用。释放时用它作为凭据。"""

    resource: str
    owner: str
    _released: list = field(default_factory=list, compare=False)

    @property
    def released(self) -> bool:
        return bool(self._released)


# ----------------------------------------------------------------------
def _lease_file(resource: str) -> Path:
    """资源标识 -> 文件名（避免非法字符）。"""
    safe = "".join(c if c.isalnum() else "_" for c in resource)
    # 防止不同资源映射到同一个名字
    import hashlib
    digest = hashlib.sha1(resource.encode("utf-8")).hexdigest()[:10]
    return _LEASE_DIR / f"{safe[:60]}-{digest}.lease"


def _pid_alive(pid: int) -> bool:
    """判断 PID 是否还活着。"""
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    try:
        if sys.platform == "win32":
            import ctypes
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED
            if not handle:
                return False
            kernel32.CloseHandle(handle)
            return True
        os.kill(pid, 0)
        return True
    except Exception:                                # noqa: BLE001
        return False


def _read_lease(path: Path) -> tuple[int, str] | None:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    pid, _, owner = text.partition("\n")
    try:
        return int(pid), owner.strip()
    except ValueError:
        return None


def _try_file_claim(resource: str, owner: str) -> str | None:
    """尝试用文件占住资源；成功返回 None，失败返回占用者描述。"""
    path = _lease_file(resource)
    try:
        _LEASE_DIR.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        existing = _read_lease(path)
        if existing is None:
            # 文件存在但内容读不出来：当成残留，清掉重试一次
            try:
                path.unlink()
            except OSError:
                pass
            try:
                fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                return "another process"
        else:
            pid, other_owner = existing
            if pid == os.getpid():
                # 同一进程内的重复占用由 _ACTIVE 负责，这里直接接管
                try:
                    path.unlink()
                except OSError:
                    pass
                try:
                    fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                except FileExistsError:
                    return other_owner or "another window"
            elif _pid_alive(pid):
                return other_owner or f"process {pid}"
            else:
                # 进程已死：残留文件，回收
                try:
                    path.unlink()
                except OSError:
                    pass
                try:
                    fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                except FileExistsError:
                    return other_owner or "another process"
    try:
        os.write(fd, f"{os.getpid()}\n{owner}\n".encode("utf-8"))
    finally:
        os.close(fd)
    return None


def _release_file(resource: str) -> None:
    path = _lease_file(resource)
    try:
        existing = _read_lease(path)
        if existing is not None and existing[0] != os.getpid():
            return          # 不是我们的，别删
        path.unlink()
    except OSError:
        pass


# ----------------------------------------------------------------------
def acquire(resource: str, owner: str) -> Lease:
    """占用一个资源；已被占用时抛 :class:`DeviceBusy`。

    ``owner`` 是给人看的描述，例如 ``"Power meter window"``。
    """
    with _LOCK:
        held_by = _ACTIVE.get(resource)
        if held_by is not None:
            raise DeviceBusy(resource, held_by)
        other = _try_file_claim(resource, owner)
        if other is not None:
            raise DeviceBusy(resource, other)
        _ACTIVE[resource] = owner
        return Lease(resource=resource, owner=owner)


def release(lease: Lease | None) -> None:
    """释放占用；重复释放是安全的。"""
    if lease is None or lease.released:
        return
    with _LOCK:
        _ACTIVE.pop(lease.resource, None)
        _release_file(lease.resource)
        lease._released.append(True)


def holder(resource: str) -> str | None:
    """当前占用者描述；没人占用返回 None。"""
    with _LOCK:
        local = _ACTIVE.get(resource)
        if local is not None:
            return local
        existing = _read_lease(_lease_file(resource))
        if existing is None:
            return None
        pid, owner = existing
        if _pid_alive(pid):
            return owner or f"process {pid}"
        return None


def release_all() -> None:
    """释放本进程持有的全部占用（窗口关闭/进程退出时用）。"""
    with _LOCK:
        for resource in list(_ACTIVE):
            _release_file(resource)
        _ACTIVE.clear()
