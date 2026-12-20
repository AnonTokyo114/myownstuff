"""一次运行的输出文件。

每次运行至少落盘这些文件（需求第 10 节）：

    config.json    实际运行配置：设备/探头信息、波长、软件版本、GUI 覆盖值
    raw.csv        每条读数：时间、点号、电压设定值、功率 W、阶段、状态
    summary.csv    每点汇总：点号、电压、平均功率、SD、有效 N、状态、时长
    events.log     设置变化、人工操作、错误、重试、暂停/恢复、归零结果

设计上**边采边写**：每完成一个采样点就 flush 一次，中途崩溃或停止时
已采集的部分仍然可用。原始读数按实际测量顺序保留。
"""

from __future__ import annotations

import csv
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TextIO

#: raw.csv 的列。阶段用来区分"稳定判断"和"正式采样"的读数，
#: 两者不能混进同一个平均值。
RAW_HEADER = [
    "timestamp_iso", "elapsed_s", "point_index", "attempt", "voltage_v",
    "power_w", "phase", "status",
]

#: summary.csv 的列
SUMMARY_HEADER = [
    "point_index", "attempt", "voltage_v", "mean_power_w", "sd_power_w",
    "valid_n", "status", "duration_s",
]


@dataclass
class RunPaths:
    """一次运行的目录和文件句柄。"""

    directory: Path
    config: Path
    raw: Path
    summary: Path
    events: Path
    plot: Path

    @classmethod
    def in_directory(cls, directory: str | Path, *, stamp: str) -> "RunPaths":
        directory = Path(directory) / stamp
        return cls(
            directory=directory,
            config=directory / "config.json",
            raw=directory / "raw.csv",
            summary=directory / "summary.csv",
            events=directory / "events.log",
            plot=directory / "power_vs_voltage.png",
        )


class ResultWriter:
    """把一次运行的结果写到磁盘上。

    用法::

        writer = ResultWriter.open(directory, config_dict)
        writer.log("connected")
        writer.raw(point=1, voltage=0.9, power=1.2e-3,
                   phase="acquisition", status="ok")
        writer.summary(point=1, voltage=0.9, mean=1.2e-3, sd=1e-5,
                       n=200, status="ok", duration=2.4)
        writer.close()

    每个 ``summary()`` 之后都会 flush，保证中途停止也有数据。
    """

    raw_header = RAW_HEADER
    summary_header = SUMMARY_HEADER

    def __init__(self, paths: RunPaths) -> None:
        self.paths = paths
        self._raw_file: TextIO | None = None
        self._summary_file: TextIO | None = None
        self._events_file: TextIO | None = None
        self._raw_writer = None
        self._summary_writer = None
        self._t0 = time.monotonic()

    # ------------------------------------------------------------------
    @classmethod
    def open(cls, directory: str | Path, config: dict[str, Any], *,
             stamp: str | None = None) -> "ResultWriter":
        """建一个**独占**的运行目录，然后写 config.json 并打开数据文件。

        目录名精确到秒不够：同一秒内的两次运行（并行、快速重跑）会撞名，
        而旧实现用 exist_ok=True 接受重名、再用 "w" 打开文件，等于把
        前一份结果截断。这里用不带 exist_ok 的 mkdir 做原子独占，
        重名就换一个后缀重试；拿不到独占目录就报错，绝不覆盖。
        """
        base = Path(directory)
        stamp = stamp or time.strftime("%Y%m%d-%H%M%S")
        paths = _claim_run_paths(base, stamp)

        writer = cls(paths)
        try:
            paths.config.write_text(
                json.dumps(config, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8")
            writer._raw_file = paths.raw.open(
                "w", encoding="utf-8", newline="")
            writer._summary_file = paths.summary.open(
                "w", encoding="utf-8", newline="")
            writer._events_file = paths.events.open("w", encoding="utf-8")
        except OSError:
            # 打开到一半失败：收掉已打开的句柄，别把半份文件留在那里
            writer.close()
            raise

        writer._raw_writer = csv.writer(writer._raw_file)
        writer._summary_writer = csv.writer(writer._summary_file)
        writer._raw_writer.writerow(writer.raw_header)
        writer._summary_writer.writerow(writer.summary_header)
        writer._raw_file.flush()
        writer._summary_file.flush()
        return writer

    # ------------------------------------------------------------------
    def elapsed(self) -> float:
        return time.monotonic() - self._t0

    def log(self, message: str) -> None:
        """写一行事件日志（同时带上相对时间）。"""
        if self._events_file is None:
            return
        stamp = time.strftime("%H:%M:%S")
        self._events_file.write(f"[{stamp} +{self.elapsed():7.2f}s] {message}\n")
        self._events_file.flush()

    # ------------------------------------------------------------------
    def raw(self, *, point: int, voltage: float, power: float,
            phase: str, status: str = "ok", attempt: int = 0) -> None:
        """一条原始读数。

        ``phase`` 是 ``stability`` 或 ``acquisition``；``attempt`` 是这一点
        的第几次尝试（暂停后重测会递增）。

        **没有** included_in_summary 列：一条读数是否参与最终汇总，要拿
        summary.csv 里同 (point_index, attempt) 的行来判断。边采边写时
        无法预知这批数据之后会不会被暂停作废，当场写一个猜测的布尔值
        只会误导读取方。

        注意匹配只在 status=ok 且 valid_n>0 的点上有效：失败/超时/取消
        的点没有完成的正式批次，raw 里残留的 acquisition 行不该被算进去。
        """
        if self._raw_writer is None:
            return
        self._raw_writer.writerow([
            time.strftime("%Y-%m-%dT%H:%M:%S"),
            f"{self.elapsed():.3f}",
            point,
            attempt,
            f"{voltage:.9g}",
            f"{power:.12g}",
            phase,
            status,
        ])
        self._raw_file.flush()

    def summary(self, *, point: int, voltage: float, mean: float,
                sd: float, n: int, status: str, duration: float,
                attempt: int = 0) -> None:
        """一个点的汇总。写完立即 flush —— 这就是"每点落盘"。"""
        if self._summary_writer is None:
            return
        self._summary_writer.writerow([
            point,
            attempt,
            f"{voltage:.9g}",
            f"{mean:.12g}",
            f"{sd:.12g}",
            n,
            status,
            f"{duration:.3f}",
        ])
        self._summary_file.flush()

    # ------------------------------------------------------------------
    def close(self) -> None:
        for handle in (self._raw_file, self._summary_file, self._events_file):
            if handle is None:
                continue
            try:
                handle.close()
            except OSError:
                pass
        self._raw_file = self._summary_file = self._events_file = None
        self._raw_writer = self._summary_writer = None

    # ------------------------------------------------------------------
    def __enter__(self) -> "ResultWriter":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()


#: 同名的运行目录最多尝试这么多个后缀
_MAX_NAME_ATTEMPTS = 1000


def _claim_run_paths(base: Path, stamp: str) -> RunPaths:
    """原子地占一个**新**目录；绝不复用已存在的目录。

    ``mkdir(exist_ok=False)`` 是原子的：两个进程同时抢同一个名字时，
    只有一个能成功，另一个拿到 FileExistsError 后换后缀。
    """
    base.mkdir(parents=True, exist_ok=True)
    for attempt in range(_MAX_NAME_ATTEMPTS):
        name = stamp if attempt == 0 else f"{stamp}-{attempt + 1}"
        paths = RunPaths.in_directory(base, stamp=name)
        try:
            paths.directory.mkdir(parents=True, exist_ok=False)
        except FileExistsError:
            continue
        return paths
    raise RuntimeError(
        f"无法为 {stamp} 找到可用的运行目录（尝试了 "
        f"{_MAX_NAME_ATTEMPTS} 个名字）。请检查结果目录是否被占用。")


def summary_row(*, point: int, voltage: float, mean: float, sd: float,
                n: int, status: str, duration: float) -> dict[str, Any]:
    """构造一条汇总行的字典形式（界面表格和 CSV 共用同一份语义）。"""
    return {
        "point_index": point,
        "voltage_v": voltage,
        "mean_power_w": mean,
        "sd_power_w": sd,
        "valid_n": n,
        "status": status,
        "duration_s": duration,
    }
