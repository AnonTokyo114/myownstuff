"""设备占用（lease）：同一台仪器同一时间只允许一个窗口驱动。

问题：主 GUI 里可以同时开着 PM100D 独立窗口和 Experiment 窗口，两边各自
持有自己的 ``DeviceSelector``，各自认为自己在跟那台功率计说话。真实仪器上
这会变成两条交错的 SCPI 问答 —— 一边的 ``reset_buffers`` 会把另一边在途的
回复清掉（review 已经复现过这个时序）。

实现要点（都是被审查逼出来的）：

  * **占用用 ``os.mkdir`` 完成**。目录创建是原子的：两个进程同时抢同一个
    名字，只有一个成功。早期版本用 ``O_CREAT|O_EXCL`` 建文件再写 PID，
    那是两步 —— 另一个进程能在中间读到空文件，把它当残留删掉，于是两个
    进程同时持有占用。
  * **写 PID 是第二步，读不到时先等**。目录已经建好、内容还没落盘，这是
    正常的时间窗口，**不能**立刻判定为残留。读不到就重试一小段时间；
    仍然读不到才按残留处理。
  * **锁目录用 ``tempfile.gettempdir()``**，不看 cwd。不同启动目录的两个
    进程必须落到同一个地方。
  * **全局名都带 ``_LEASE_`` 前缀**：单文件打包时这个模块会被平铺到同一个
    命名空间，``_ACTIVE`` / ``_LOCK`` 会和 ``ui/workers.py`` 撞名。

**这不是安全机制，是使用约束**：它防止两个窗口悄悄同时驱动同一台仪器，
不防止有人绕过这个模块直接开端口。
"""

from __future__ import annotations

import hashlib
import os
import shutil
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

#: 占用记录的目录。用系统临时目录，**不**回退到 cwd ——
#: 否则从不同目录启动的两个进程会各用一套锁，彼此看不见。
_LEASE_ROOT = Path(tempfile.gettempdir()) / "myownstuff-device-leases"

#: 进程内的占用表：resource -> owner
_LEASE_ACTIVE: dict[str, str] = {}
#: 保护内存表
_LEASE_LOCK = threading.Lock()

#: 目录已建立、owner 还没写出来时的等待上限（秒）
_LEASE_PUBLISH_GRACE_S = 0.25
#: 读取 owner 的重试间隔
_LEASE_POLL_S = 0.01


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
def _claim_dir(resource: str) -> Path:
    """资源标识 -> 占用目录（避免非法字符，且不同资源不会撞名）。"""
    safe = "".join(c if c.isalnum() else "_" for c in resource)
    digest = hashlib.sha1(resource.encode("utf-8")).hexdigest()[:10]
    return _LEASE_ROOT / f"{safe[:60]}-{digest}.claim"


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


def _read_owner(claim: Path) -> tuple[int, str] | None:
    try:
        text = (claim / "owner").read_text(encoding="utf-8")
    except OSError:
        return None
    pid_text, _, owner = text.partition("\n")
    try:
        return int(pid_text), owner.strip()
    except ValueError:
        return None


def _wait_owner(claim: Path, deadline: float) -> tuple[int, str] | None:
    """读占用记录；内容还没落盘时短暂重试。

    目录存在但 owner 为空，既可能是"另一个进程正在写"，也可能是
    "上个进程死在了写之前"。等到 deadline 还读不出来才当残留。
    """
    while True:
        record = _read_owner(claim)
        if record is not None:
            return record
        if time.monotonic() >= deadline:
            return None
        time.sleep(_LEASE_POLL_S)


def _publish_owner(claim: Path, owner: str) -> None:
    """把 PID 和描述写进占用目录。

    先写临时文件再 replace：读取方要么看到完整内容，要么看不到文件。
    """
    temporary = claim / "owner.tmp"
    try:
        temporary.write_text(f"{os.getpid()}\n{owner}\n", encoding="utf-8")
        os.replace(temporary, claim / "owner")
    except OSError:
        try:
            temporary.unlink()
        except OSError:
            pass
        # 写失败不影响占用本身 —— 目录已经是我们的了


def _try_claim(resource: str, owner: str) -> str | None:
    """尝试占住资源；成功返回 None，失败返回占用者描述。"""
    claim = _claim_dir(resource)
    try:
        claim.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass

    deadline = time.monotonic() + _LEASE_PUBLISH_GRACE_S
    while True:
        try:
            # mkdir 是原子的：两个进程只有一个能成功
            os.mkdir(claim)
        except FileExistsError:
            record = _wait_owner(claim, deadline)
            if record is None:
                # 目录在、内容始终没有：上一轮死在了写入之前
                shutil.rmtree(claim, ignore_errors=True)
                deadline = time.monotonic() + _LEASE_PUBLISH_GRACE_S
                continue
            pid, other = record
            if pid == os.getpid():
                # 同进程重复占用由内存表负责；这里接管目录
                shutil.rmtree(claim, ignore_errors=True)
                continue
            if _pid_alive(pid):
                return other or f"process {pid}"
            # 进程已经不在了：残留，回收
            shutil.rmtree(claim, ignore_errors=True)
            deadline = time.monotonic() + _LEASE_PUBLISH_GRACE_S
            continue
        except OSError as exc:
            return f"could not create lease ({exc})"
        _publish_owner(claim, owner)
        return None


def _release_claim(resource: str) -> None:
    claim = _claim_dir(resource)
    record = _read_owner(claim)
    if record is not None and record[0] != os.getpid():
        return          # 不是我们的，别删
    shutil.rmtree(claim, ignore_errors=True)


# ----------------------------------------------------------------------
def acquire(resource: str, owner: str) -> Lease:
    """占用一个资源；已被占用时抛 :class:`DeviceBusy`。

    ``owner`` 是给人看的描述，例如 ``"Power meter window"``。
    ``resource`` 必须**在发起连接前冻结**：它要贯穿占用和释放，
    不能在完成回调里重新读可能已经变了的表单值。
    """
    with _LEASE_LOCK:
        held_by = _LEASE_ACTIVE.get(resource)
        if held_by is not None:
            raise DeviceBusy(resource, held_by)
        other = _try_claim(resource, owner)
        if other is not None:
            raise DeviceBusy(resource, other)
        _LEASE_ACTIVE[resource] = owner
        return Lease(resource=resource, owner=owner)


def release(lease: Lease | None) -> None:
    """释放占用；重复释放是安全的。"""
    if lease is None or lease.released:
        return
    with _LEASE_LOCK:
        _LEASE_ACTIVE.pop(lease.resource, None)
        _release_claim(lease.resource)
        lease._released.append(True)


def holder(resource: str) -> str | None:
    """当前占用者描述；没人占用返回 None。"""
    with _LEASE_LOCK:
        local = _LEASE_ACTIVE.get(resource)
        if local is not None:
            return local
        record = _read_owner(_claim_dir(resource))
        if record is None:
            return None
        pid, owner = record
        if _pid_alive(pid):
            return owner or f"process {pid}"
        return None


def release_all() -> None:
    """释放本进程持有的全部占用（窗口关闭/进程退出时用）。"""
    with _LEASE_LOCK:
        for resource in list(_LEASE_ACTIVE):
            _release_claim(resource)
        _LEASE_ACTIVE.clear()
