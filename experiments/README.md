# Experiment

这套界面用来跑**有步骤的实验**：一组仪器、一段执行流程、一份采集结果。
它和 Optics / Device Interface 是平级入口，但解决的是不同的问题——
Optics 算光路，Device Interface 手动操控单台仪器，Experiment 把多台仪器
按顺序驱动一遍并把数据落盘。

Wetlab Laser 是第一个已实现的实验（见
[wetlab_laser/README.md](wetlab_laser/README.md)）。其它实验以后按同一套
约定接入，各自带自己的说明。

> 当前支持电压扫描 `wetlab_laser_power_vs_voltage` 和目标功率反馈微调
> `wetlab_laser_power_trim`（见 [功率微调说明](wetlab_power_trim/README.md)）。
> 模板和界面已可用；真实仪器需要你在表单里绑定，默认走模拟设备。

---

## 1. 最快上手

1. 打开主界面的 **Experiment**。
2. 在列表里选一个实验（目前是 **Wetlab Laser — Power vs Voltage**），
   或者点 **Import experiment file…** 导入一个 `.experiment.json`。
3. 在打开的窗口里绑定该实验需要的仪器（每个角色一个 selector），
   确认 **placeholder / hardware** 标记、参数和结果目录。
4. 点 **Start**，看右侧的实时读数、曲线和结果表。
5. 完成后打开结果目录，里面有 `config.json`、`raw.csv`、`summary.csv`、
   `events.log`。

**加载配置本身不会连接设备，也不会输出电压。** 只有你在窗口里按
**Start** 才会开始。

---

## 2. 导入 / 保存 experiment file

**导入**：`Import experiment file…` 打开文件选择框，接受
`.experiment.json` 和 `.json`。

导入时会检查：

| 检查项 | 不通过时 |
|---|---|
| 是不是合法 JSON | 指出第几行第几列 |
| `schema_version` 是不是当前版本（1） | 说明支持哪个版本 |
| `experiment_type` 是否已注册 | 列出当前支持的实验 |
| 参数是否合法 | 指出哪个字段、什么范围 |

**导入不会覆盖已有文件，也不会执行文件里的任何内容。**

**保存**：窗口右上角的 **Save config as…** 把当前表单里的参数导出成
一份新的 experiment file。默认文件名是 `experiment.experiment.json`，
同名时会询问是否覆盖。

**"新建一份配置"和"新增一种实验"是两回事**：

- 改电压点、采样数、容差 → **另存一份配置**，不用改代码
- 换一套需要新仪器、新步骤的实验 → 需要**在代码里注册新的实验类型**

---

## 3. 日常使用

### 仪器绑定

每个实验声明自己需要哪些**逻辑角色**（例如"模拟输出"、"功率计"）。
每个角色在窗口里对应一个 selector。**角色由实验类型声明** ——
`daq` 和 `power_meter` 只是 Wetlab Laser 用到的两个，
别的实验可能是 `camera`、`stage`、`counter`。

1. 选型号（真机或 `Placeholder device`）
2. 点 **Connection** 配连接参数（串口 / 地址 / 资源名）
3. 点 **Connect**

**硬件连接失败不会自动退回模拟模式**——失败就是失败，摘要里会显示原因。
想用模拟，就显式选 `Placeholder device`。

### 参数

窗口左侧的表单是该实验自己的参数。每个实验的 README 说明它的含义和默认值。
改动会在下一 **Start** 时生效；运行中锁定。

### 运行

- **Start** 开始；按钮变成不可用
- **Pause** 暂停当前点：归零、等待恢复
- **Resume** 重新设定当前点电压、重新等待稳定、重新采满
- **Stop** 取消；退出路径会尝试归零

**归零失败会显示"输出状态未知"，不会假装已经关掉。**

### 结果在哪

窗口日志第一行就是本次运行目录。默认是
`~/Documents/experiments/<时间戳>/`，可以在配置的 `results.directory`
里指定别的位置。

每次运行都会**独占一个新目录**：同名的会加 `-2`、`-3` 后缀，
**绝不会覆盖已有结果**。

---

## 4. 编写 experiment file

**推荐做法**：先在窗口里把参数调对，用 **Save config as…** 导出，
再手工改需要改的字段。

### 最小示例

```json
{
  "schema_version": 1,
  "experiment_type": "wetlab_laser_power_vs_voltage",
  "title": "My scan",
  "mode": "placeholder",
  "instruments": {},
  "parameters": {},
  "results": { "directory": null }
}
```

未填的字段会落到该实验的默认值。

### 外层字段（所有实验通用）

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `schema_version` | 整数 | 是 | 格式版本，当前只支持 `1` |
| `experiment_type` | 字符串 | 是 | 注册表里的实验类型 key |
| `title` | 字符串 | 是 | 界面上显示的名字 |
| `mode` | `"hardware"` / `"placeholder"` | 是 | **导入后界面一直显示**；硬件失败不会自动降级 |
| `instruments` | 对象 | 否 | 逻辑角色 → 设备绑定；角色由实验类型声明 |
| `parameters` | 对象 | 否 | **该实验自己的**参数，结构见对应实验的 README |
| `results` | 对象 | 否 | 通用输出设置，例如 `directory` |

**注意 `instruments` 的 key 不是固定的**。不同实验需要不同角色——
`daq` / `power_meter` 只是 Wetlab Laser 用到的两个，别的实验可能是
`camera`、`stage`、`counter`。

### 类型专属的 parameters

`parameters` 的内容由 `experiment_type` 决定。Wetlab Laser 的
`sweep` / `settling` / `acquisition` 结构见
[wetlab_laser/README.md](wetlab_laser/README.md)。

**不要假设某个字段对所有实验都成立** —— 换实验类型就要看那份说明。

---

## 5. 开发者附录：新增一种实验

一个实验 = 一次 `register(...)` + 一个执行器。

```python
from core.experiments.registry import ExperimentType, InstrumentRole, register

register(ExperimentType(
    key="my_experiment",                 # 配置文件里的 experiment_type
    title="My experiment",
    description="一句话说明",
    instruments=(
        InstrumentRole(key="camera", label="Camera", required=True,
                       hint="说明这个角色是干什么的"),
    ),
    default_parameters={...},            # 模板默认值
    supports=("pause_resume",),          # 支持哪些运行期能力
    help_path="experiments/my_experiment/README.md",
    validator=my_validator,              # 抛 ValueError，消息面向用户
))
```

然后在 `core/experiments/__init__.py` 里 import 一次，注册就生效。
在 `ui/pages/experiment_hub_page.py` 的 `_open_window()` 中加入该类型的窗口分派；
注册提供菜单、默认值和校验，不会自动生成执行界面。
**菜单和配置解析器都不用改** —— 它们从注册表读。

执行器的约定：

- 在**调用方的线程**里跑，自己不开线程（界面层负责放后台）
- 通过回调报告状态，**不碰 Qt**
- 收尾时释放设备，并如实记录成功或 UNKNOWN
- 暂停/停止的语义由**实验类型自己定义** —— 激光实验暂停要归零，
  相机实验可能需要别的动作，不要把它们做成框架的统一行为

---

## 6. 结果文件

下列列名和匹配规则描述原有电压扫描。目标功率微调另有逐轮 summary 与
`(point_index, attempt, iteration)` 匹配规则，见其专属说明。

每次运行生成一个目录：

| 文件 | 内容 |
|---|---|
| `config.json` | 实际运行的配置（含界面上的覆盖值；`instruments` 记录实际连接对象的资源、驱动/型号与可用身份信息，导入文件的旧绑定只作为请求值） |
| `raw.csv` | 每条读数：时间、点号、尝试序号、电压、功率、阶段、状态 |
| `summary.csv` | 每点汇总：点号、尝试序号、电压、均值、SD、有效 N、状态、时长 |
| `events.log` | 设置变化、写电压、归零结果、错误 |

**边采边写**：每完成一个点就落盘，中途停止仍有可用数据。

`raw.csv` **没有** `included_in_summary` 列：边采边写时无法预知这批
数据之后会不会被暂停作废，当场写一个猜测的布尔值只会误导读取方。

**判断一条读数是否参与汇总**：拿 `summary.csv` 里同
`(point_index, attempt)` 的行去匹配 `raw.csv` 中 `phase=acquisition`
的记录。暂停重测时旧的半批数据会保留，但它的 `attempt` 比 summary
里最终采用的小，因此不会被算进汇总。

**这条规则只在 `status=ok` 且 `valid_n > 0` 的点上成立。** 失败、超时、
取消的点没有可恢复的正式汇总：

- `status=failed` / `timeout` → 该点没有有效的正式批次，`valid_n` 为 0
- 中途取消时 `raw.csv` 里可能留下几条已写入的 acquisition 记录，
  但它们**不构成一次完成的汇总**

离线读取时先看 `status` 和 `valid_n`，再数一数选中的读数是否等于
`valid_n`；三者不一致就说明这一点的汇总不完整，不要用它算均值。

也就是说：**一行 summary 的存在不等于"这批数据进了均值"** ——
它是"这一点跑过"，是否可用要看 `status`、`valid_n` 和实际选中条数。
