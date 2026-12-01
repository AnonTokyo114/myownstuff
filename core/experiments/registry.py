"""实验类型注册表。

新增一种实验 = 在这个模块里 ``register(...)`` 一个 :class:`ExperimentType`，
然后在对应的执行器模块里实现它。**不需要**改菜单、配置解析器或主窗口：
菜单从注册表生成，配置解析通过 ``experiment_type`` 查表。

每个类型至少声明：

  key            配置文件里的 ``experiment_type``
  title          界面上显示的名字
  instruments    所需的逻辑角色（"daq"、"power_meter"、"camera"……）
  default_parameters  模板里的默认值
  validate_parameters 该类型自己的参数校验
  supports       支持哪些运行期能力（"pause_resume" 等）

类型专属的收尾规则（例如激光实验暂停时要归零）属于该类型，不是框架的统一
动作 —— 相机、位移台类实验可以声明自己不同的行为。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable


class RegistryError(LookupError):
    """查不到已注册的实验类型。"""


@dataclass(frozen=True)
class InstrumentRole:
    """一种逻辑仪器角色（不是具体硬件型号）。"""

    #: 配置文件 ``instruments`` 下的 key
    key: str
    #: 界面上显示的名字
    label: str
    #: 是否必须绑定才能启动
    required: bool = True
    #: 给用户的一句话说明
    hint: str = ""


@dataclass
class ExperimentType:
    """一种已注册的实验。"""

    key: str
    title: str
    description: str
    instruments: tuple[InstrumentRole, ...]
    #: 模板里的默认 parameters（会被深拷贝，避免共享）
    default_parameters: dict[str, Any] = field(default_factory=dict)
    #: 运行期能力："pause_resume"、"manual_adjust" 等
    supports: tuple[str, ...] = ()
    #: 该实验的 README 链接（相对仓库根）
    help_path: str | None = None
    #: 参数校验回调；抛 ValueError（消息面向用户）
    validator: Callable[[dict[str, Any]], None] | None = None

    # ------------------------------------------------------------------
    def validate_parameters(self, parameters: dict[str, Any]) -> None:
        """交给类型自己的校验；没有校验器时只要求它是 dict。"""
        if not isinstance(parameters, dict):
            raise ValueError("parameters 必须是 JSON 对象。")
        if self.validator is not None:
            self.validator(parameters)

    def supports_capability(self, name: str) -> bool:
        return name in self.supports


# ----------------------------------------------------------------------
_REGISTRY: dict[str, ExperimentType] = {}


def register(experiment_type: ExperimentType) -> ExperimentType:
    """注册一种实验。重复 key 会覆盖（便于测试里替换）。"""
    if not experiment_type.key:
        raise ValueError("实验类型的 key 不能为空。")
    _REGISTRY[experiment_type.key] = experiment_type
    return experiment_type


def get_type(key: str) -> ExperimentType:
    """按 key 查类型；找不到时给出可操作的错误。"""
    try:
        return _REGISTRY[key]
    except KeyError:
        known = ", ".join(sorted(_REGISTRY)) or "（还没有注册任何实验）"
        raise RegistryError(
            f"不认识实验类型 {key!r}。当前支持：{known}。") from None


def all_types() -> list[ExperimentType]:
    """按 title 排序返回所有已注册类型（菜单用）。"""
    return sorted(_REGISTRY.values(), key=lambda t: t.title)


def known_keys() -> list[str]:
    return sorted(_REGISTRY)
