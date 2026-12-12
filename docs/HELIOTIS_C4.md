# Heliotis C4 相机

这份文档记录**已实现到哪一步**、**怎么在没有相机的情况下跑**、以及**接真机前必须先做的事**。

当前状态：**只完成 Stage 1（Qt 无关的后端）**。Stage 0（环境基线）需要在实验室电脑上做，Stage 2 起的界面还没写。

## 目录

```
core/heliotis/
    __init__.py   轻量公开 API
    models.py     配置、时序计划、采集包
    timing.py     曝光/频率算术（纯函数）
    intensity.py  intensity 模式的寄存器序列
    session.py    SDK 拥有者：连接、配置、采集、停止、关闭
    fake.py       假 Harvester / 假相机（测试与模拟器用）
    sim.py        不需要 SDK 的会话
requirements-heliotis.txt   只在相机电脑上装
```

**不 import Harvesters、不 import Qt** —— 没装 SDK 的电脑照样能启动主界面、用其它设备。`harvesters` 只在 `connect()` 里惰性导入，失败信息会点名缺哪个包。

## 没有相机怎么跑

```python
from core.heliotis import IntensityConfig, SimulatedSession

with SimulatedSession() as session:          # 64x80 的假传感器
    session.connect(IntensityConfig(ref_frequency_hz=7000, exposure_us=14000))
    packet = session.acquire_once()
    print(packet.summary(), packet.image.shape)
```

`SimulatedSession` 和 `CameraSession` 的公开接口完全一样，界面不需要分支。

## 后端 API

```python
session = CameraSession()                    # 真机；需要 DIAPHUS_GENTL64_FILE
session.connect(IntensityConfig(...))        # → IDLE
session.configure(config)                    # 空闲时可改时序
packet = session.acquire_once()              # 一次 burst
session.stop()                               # 幂等
session.close()                              # 释放句柄

session.status()                             # 缓存快照，界面读这个
```

状态：`disconnected / connecting / idle / acquiring / stopping / error`。

**界面不要直接读 node map** —— 读 `status()` 或采集包，SDK 访问集中在会话里。

## 采集包里有什么

```python
packet.mode                 # "intensity"
packet.config               # 冻结的 IntensityConfig
packet.session_revision     # 配置或重连后递增
packet.burst_id             # 本次会话内递增
packet.image                # float64，已裁剪，单位 a.u.
packet.host_time_s          # 主机的 time.time()，不是硬件时间戳
packet.superseded_by(other) # 旧的包该不该丢
```

`superseded_by()` 是给慢界面用的：回调回来时比较一下，比当前更新的包就丢弃，而不是拿旧数据覆盖新图。

## 这一轮修掉的三个缺陷

报告用「无需硬件即可复现」点名了其中两个，这里都钉在测试里了。

### 1. 默认曝光会被自己的检查拒绝

驱动默认 `140000 µs`，但 7 kHz / 100 周期时一帧只有 `14283.71 µs` —— 调 `configure()` 直接 `ValueError`。界面实际用的是 `14000 µs`。

现在只有一个默认值 `DEFAULT_EXPOSURE_US = 14000`，并且在写节点**之前**校验。

### 2. 无符号减法

驱动在 `uint16` 上做 `data[1] - data[-2]`：`10 - 20` 得到 `65526`。

现在 `intensity_image()` 先转 `int32` 再相减，返回 `float64`。测试里同时断言了「朴素写法确实会绕回」，这样这个修复不会在某次重构后悄悄失效。

### 3. 找不到 IP 时静默回退到第一台

驱动里 `selected_idx = -1` 之后 `selected_idx = 0` —— **地址写错时会去驱动插着的另一台相机**。

现在直接报错，并列出实际发现的设备身份。

## 时序规则

```
帧时长   = N_periods / f_ref × 1e6 µs
最大曝光 = 帧时长 − texp2 − tdead1        (texp2 = tdead1 = 1)
tdead2   = 帧时长 − texp1 − texp2 − tdead1
```

频率 305–135000 Hz，曝光 1–327866 µs（静态），但**动态上限**由频率决定。

## 接下来要做的

| Stage | 内容 | 前置 |
|---|---|---|
| **0** | 记录实验室电脑的解释器、Harvesters/GenICam 版本、固件、Camera 身份/IP、CTI 路径 | 需要相机电脑 |
| 2 | Camera 窗口：连接 UI、模拟器、intensity 预览 | Stage 0 的版本信息 |
| 3 | lock-in：I/Q 包、振幅、burst 保存 | 真实 payload 布局 |
| 4 | ROI 曲线、参考/LED 控制、offset 校准、导出 | — |

### Stage 0 要先确认的事

- **哪个解释器已经能打开这台相机**。Python 3.14 跑得动 PM100D，不代表 GenICam wheel 和厂商 producer 也兼容。**先别升级**。
- `DIAPHUS_GENTL64_FILE` 指向的 `.cti` 能加载，且原生依赖齐全。
- 保留旧应用的一套可工作配置和几份原始采集，用来对比。

### 接真机时先验证

- `acquire_once()` 返回的 `image.shape` 与 `(Height, Width)` 一致（现在会检查，不一致就报错）。
- I/Q 的排列顺序、前导帧处理 —— 这些只有真实 payload 能确认。
- 连续 10 次 connect/acquire/stop/close，两种模式各一轮。

## 明确没做的

- **lock-in 模式**（Stage 3）
- **界面**（Stage 2）
- **ROI、offset 校准、导出**（Stage 4）
- **把相机暴露给 Experiment**（Later）
- **真实 SDK 的适配器** —— `CameraSession` 现在按 `harvesters` 的公开 API 写（`add_file`、`update`、`device_info_list`、`create`、`start`、`fetch`、`stop`、`destroy`），但**没有在真机上跑过**。

`CameraSession` 的构造函数接受 `harvester_factory`，测试用它注入 `FakeHarvester`；真机上用默认值，也就是惰性导入的那个。
