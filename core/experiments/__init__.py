"""Experiment 框架。

一个 experiment 由三部分组成：

  * **experiment file**（JSON）—— 说明"跑哪个实验、用哪些仪器、参数是多少"，
    可以由 GUI 导入/编辑/另存，加载它本身不做任何 I/O。
  * **实验类型**（registry）—— 在 Python 里注册的实现，声明所需的仪器角色、
    参数定义和执行逻辑。新增一种实验只加一个注册项，不改菜单和解析器。
  * **执行器** —— 按类型自己的步骤跑，负责进度、暂停和收尾。

这三层刻意分开：配置文件里**不**嵌入可执行代码，菜单也**不**硬编码某个实验。
"""

from core.experiments.config import (
    SCHEMA_VERSION,
    ConfigError,
    ExperimentFile,
)
# 导入即注册 —— 新增实验时在这里加一行
from core.experiments import wetlab_laser  # noqa: F401
from core.experiments import laser_power_trim  # noqa: F401
from core.experiments.registry import (
    ExperimentType,
    InstrumentRole,
    RegistryError,
    all_types,
    get_type,
    known_keys,
    register,
)

__all__ = [
    "SCHEMA_VERSION",
    "ConfigError",
    "ExperimentFile",
    "ExperimentType",
    "InstrumentRole",
    "RegistryError",
    "all_types",
    "get_type",
    "known_keys",
    "register",
]
