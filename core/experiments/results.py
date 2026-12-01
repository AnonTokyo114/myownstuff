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
    "timestamp_iso", "elapsed_s", "point_index", "voltage_v",
    "power_w", "phase", "status",
]

#: summary.csv 的列
SUMMARY_HEADER = [
    "point_index", "voltage_v", "mean_power_w", "sd_power_w",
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
        """建目录、写 config.json、打开三个数据文件。"""
        stamp = stamp or time.strftime("%Y%m%d-%H%M%S")
        paths = RunPaths.in_directory(directory, stamp=stamp)
        paths.directory.mkdir(parents=True, exist_ok=True)
        paths.config.write_text(
            json.dumps(config, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8")

        writer = cls(paths)
        writer._raw_file = paths.raw.open("w", encoding="utf-8", newline="")
        writer._summary_file = paths.summary.open(
            "w", encoding="utf-8", newline="")
        writer._events_file = paths.events.open("w", encoding="utf-8")
        writer._raw_writer = csv.writer(writer._raw_file)
        writer._summary_writer = csv.writer(writer._summary_file)
        writer._raw_writer.writerow(RAW_HEADER)
        writer._summary_writer.writerow(SUMMARY_HEADER)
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
            phase: str, status: str = "ok") -> None:
        """一条原始读数。``phase`` 是 ``stability`` 或 ``acquisition``。"""
        if self._raw_writer is None:
            return
        self._raw_writer.writerow([
            time.strftime("%Y-%m-%dT%H:%M:%S"),
            f"{self.elapsed():.3f}",
            point,
            f"{voltage:.9g}",
            f"{power:.12g}",
            phase,
            status,
        ])
        self._raw_file.flush()

    def summary(self, *, point: int, voltage: float, mean: float,
                sd: float, n: int, status: str, duration: float) -> None:
        """一个点的汇总。写完立即 flush —— 这就是"每点落盘"。"""
        if self._summary_writer is None:
            return
        self._summary_writer.writerow([
            point,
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
