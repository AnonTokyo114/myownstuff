"""experiment file 的解析与校验。

格式是 JSON。**通用外层**由这里负责，**类型专属的 parameters** 交给注册表里
对应实验自己校验 —— 这样新增实验不必改这个文件。

外层字段：

    schema_version   整数，格式版本。当前只支持 1。
    experiment_type  注册表里的类型 key。
    title            人可读的标题。
    mode             "hardware" 或 "placeholder"。导入后界面要一直显示它，
                     硬件失败**不能**悄悄退回 placeholder 假装成功。
    instruments      逻辑角色 -> 设备绑定。角色由实验类型声明，
                     不是所有文件都要求 daq / power_meter。
    parameters       该类型的参数，结构由类型定义。
    results          通用输出设置（目录等）；具体数据列由类型声明。

加载文件**不会**连接设备、不会输出电压，也不会执行文件里的任何内容。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

#: 当前支持的 schema 版本
SCHEMA_VERSION = 1

#: 合法的运行模式
MODES = ("hardware", "placeholder")

#: 外层必填字段
_REQUIRED = ("schema_version", "experiment_type", "title", "mode")


class ConfigError(ValueError):
    """experiment file 不合法。消息面向用户，不包含 traceback。"""


@dataclass
class ExperimentFile:
    """一份已校验的 experiment file。"""

    schema_version: int
    experiment_type: str
    title: str
    mode: str
    instruments: dict[str, Any] = field(default_factory=dict)
    parameters: dict[str, Any] = field(default_factory=dict)
    results: dict[str, Any] = field(default_factory=dict)
    #: 来源文件（导入时记录；新建的模板为 None）
    source: Path | None = None

    # ------------------------------------------------------------------
    @classmethod
    def from_dict(cls, data: Any, *, source: Path | None = None
                  ) -> "ExperimentFile":
        """从已解析的 JSON 对象构造并做**外层**校验。

        类型专属的 parameters 校验在 :meth:`validate_parameters`，
        因为那需要注册表；导入流程会紧接着调用它。
        """
        if not isinstance(data, dict):
            raise ConfigError("experiment file 的顶层必须是一个 JSON 对象。")

        missing = [key for key in _REQUIRED if key not in data]
        if missing:
            raise ConfigError(
                f"缺少必填字段：{', '.join(missing)}。")

        version = data["schema_version"]
        if not isinstance(version, int) or isinstance(version, bool):
            raise ConfigError(
                f"schema_version 必须是整数，得到 {version!r}。")
        if version != SCHEMA_VERSION:
            raise ConfigError(
                f"不支持的 schema_version {version}；本程序只支持 "
                f"{SCHEMA_VERSION}。")

        experiment_type = data["experiment_type"]
        if not isinstance(experiment_type, str) or not experiment_type.strip():
            raise ConfigError(
                f"experiment_type 必须是非空字符串，得到 {experiment_type!r}。")

        title = data["title"]
        if not isinstance(title, str):
            raise ConfigError(f"title 必须是字符串，得到 {title!r}。")

        mode = data["mode"]
        if mode not in MODES:
            raise ConfigError(
                f"mode 必须是 {' 或 '.join(MODES)}，得到 {mode!r}。")

        instruments = data.get("instruments", {})
        if not isinstance(instruments, dict):
            raise ConfigError("instruments 必须是 JSON 对象。")

        parameters = data.get("parameters", {})
        if not isinstance(parameters, dict):
            raise ConfigError("parameters 必须是 JSON 对象。")

        results = data.get("results", {})
        if not isinstance(results, dict):
            raise ConfigError("results 必须是 JSON 对象。")

        return cls(
            schema_version=version,
            experiment_type=experiment_type.strip(),
            title=title,
            mode=mode,
            instruments=dict(instruments),
            parameters=dict(parameters),
            results=dict(results),
            source=source,
        )

    # ------------------------------------------------------------------
    @classmethod
    def load(cls, path: str | Path) -> "ExperimentFile":
        """读文件并做外层校验。不会连接设备，也不会执行任何内容。"""
        path = Path(path)
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ConfigError(f"无法读取 {path.name}：{exc}") from exc
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ConfigError(
                f"{path.name} 不是合法的 JSON：第 {exc.lineno} 行第 "
                f"{exc.colno} 列，{exc.msg}。") from exc
        return cls.from_dict(data, source=path)

    # ------------------------------------------------------------------
    def validate_parameters(self, experiment_type) -> None:
        """交给类型自己校验 parameters（结构、范围、必填项）。"""
        experiment_type.validate_parameters(self.parameters)

    def validate_instruments(self, experiment_type) -> None:
        """检查该类型声明的必需角色是否都绑定了设备。"""
        missing = []
        for role in experiment_type.instruments:
            if not role.required:
                continue
            binding = self.instruments.get(role.key)
            if not isinstance(binding, dict) or not binding:
                missing.append(role.label)
        if missing:
            raise ConfigError(
                "以下仪器还没有绑定：" + "、".join(missing) +
                "。请先在表单里选择设备，再开始实验。")

    # ------------------------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        """导出为可写盘的 JSON 对象（不含 source 这种运行期字段）。"""
        return {
            "schema_version": self.schema_version,
            "experiment_type": self.experiment_type,
            "title": self.title,
            "mode": self.mode,
            "instruments": dict(self.instruments),
            "parameters": dict(self.parameters),
            "results": dict(self.results),
        }

    def save(self, path: str | Path) -> Path:
        """写盘。调用方负责决定要不要覆盖（默认不覆盖由界面处理）。"""
        path = Path(path)
        path.write_text(
            json.dumps(self.to_dict(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8")
        self.source = path
        return path
