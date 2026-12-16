# Heliotis C4 相机

这份文档记录**已实现到哪一步**、**怎么在没有相机的情况下跑**、以及**接真机前必须先做的事**。

当前状态：**Stage 0（环境基线）、Stage 1（后端）和 Stage 2（独立 intensity 预览窗口）已完成**。Stage 2 窗口尚未在实验室真机上验收。Stage 3（lock-in）起还没做。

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

## 安装（只在相机电脑上）

```powershell
python -m pip install -r requirements-heliotis.txt
```

- 相机窗口的图像和 colorbar 用 **matplotlib**（QtAgg 后端），**不需要 pyqtgraph**；主程序本来就依赖 matplotlib。
- `harvesters` / `genicam` 只在 Hardware 模式用到；Simulated 模式不需要它们。
- producer 是厂商单独安装的 `diaphus.cti`，不是 pip 包；用 `DIAPHUS_GENTL64_FILE` 指向它。
- PySide6 用主程序的安装（`PySide6-Essentials` 即可）。

## 真实 payload：8 个平面 = 2 个通道块 × 4 帧

实验室捕获（`tests/fixtures/heliotis-payload.npz`）纠正了一个假设。

| 项 | 实测值 |
|---|---|
| 请求的逻辑帧数 | 4 |
| `AcquisitionBurstFrameCount` 读回 | 4 |
| 原始平面数 | **8** |
| 每个平面 | 512 × 542，uint16 Mono16 |

**8 个平面不是 8 帧。** 布局是 `(2, n_frames, rows, cols)`：

```
component 0 1 2 3 | 4 5 6 7
      block 0      | block 1
      "I" 栈       | "Q" 栈
```

旧强度驱动选 `components[0:4]` 后做 `[1] - [-2]` —— 在 4 帧下是 **component 1 减 component 2**。

**之前我把"用完整载荷"实现成了 `frames[1] - frames[-2]`**，8 个平面时变成 **component 1 减 component 6**，跨了两个块。这不是形状问题，是**不同的测量**：

| 做法 | 未裁剪标准差 |
|---|---:|
| 正确（块内） | **2.90946** |
| 混合两块 | **9.44207** |

修法：`decode_rawiq_blocks` 解成 `(2, n, h, w)`，再取 `blocks[0, 1] - blocks[0, -2]`。

- **解码**：`raw % 32768 // 4` → int32。uint16 直接相减会在 46.57% 的像素上绕回。
- **裁剪**：`[5:-5, :]` → **502 × 542**，只裁一次。
- **校验**：rawIQ 必须有 `2 × n_frames` 个平面；dtype 必须是 uint16；每平面 `h × w`。
- **不安全的假设不要**：如果平面数不对，报错而不是挑一种顺序。

捕获的统计（回归测试里钉着）：

```
image 502×542 float64
min -26  max 10  mean -0.37473  std 1.65379
```

**尚未校准的部分**：这是静态捕获、没有源 ID，所以 I/Q 的**绝对物理标签、相位/符号约定、增益**都没有确认。这里只保留了块结构和可复现的数值，不声称相位校准。

### 另外两处

- **producer 生命周期**：实验室报告第二次打开 Harvester 时发现不了设备。检查工具和会话现在都会在关闭时 `reset()`，`update()` 显式设 5000 ms 超时。
- **模拟器**：4 帧配置生成 8 个平面，两个块用不同模式（偏移 1000），这样"混合块"的 bug 在测试里可见。组件数不符仍可用 `override_component_count` 显式注入。

## Stage 2：intensity 预览窗口

**运行**（两种方式打开同一个页面）：

```bat
python -m devicegui.camera_app
```

或者 **Device Interface → Camera → Launch**。

### 能做什么

| 控件 | 说明 |
|---|---|
| **Mode** | **Simulated (no SDK)** 或 **Hardware (Harvesters)**。默认模拟；硬件失败会报错，**不会**静默退回模拟 |
| **Camera identity** | 默认 `192.168.2.78`，精确匹配 |
| **GenTL producer** | 显示 `DIAPHUS_GENTL64_FILE` 当前值（没设会提示） |
| **Connect / Disconnect** | 打开或释放相机 |
| **Start preview / Stop** | 连续采集 burst |
| **Reference frequency / Exposure** | 频率（305–135000 Hz）和曝光（µs） |
| **Contrast** | 显示对比度（×）。紧挨频率/曝光放在设置区，但**只影响显示**、立即生效，不需要 Apply |
| **Apply** | 把当前值写进设备；**已应用** 和 **未提交编辑** 分开显示 |

固定为实验室验证过的配置：**4 个逻辑帧 × 100 个周期**。

### 图像与显示设置

- 显示的是**有符号的 float64** 差值（**保留负值**），单位 **a.u.**，不是功率。
- 渲染用 packet 自己的几何：**真机 502 × 542**（512 行上下各裁 5），**模拟器 54 × 80**。
- 画布保持**像素等比例**（aspect equal），圆不会被拉成椭圆；主窗口和 pop out 一致。
- 左侧控制区在竖直滚动区里，右侧是状态/图像/日志 —— 窗口约 840 px 高即可，不会把图像挤出屏幕。
- 控制区内容宽度缩到 420 px（标签缩短、按钮分行、producer 用只读单行框），默认 1120 px 窗口下不需要横向滚动。
- 断开或重新连接时**清空缓存帧**；之后改配色/范围不会把旧帧画回来。
- 右侧带**有数值刻度的 colorbar**（`counts (a.u.)`）。
- **Colour map**：Viridis / Gray / Magma / Inferno / Plasma / Turbo / Hot / Coolwarm。
- **Range**：
  - **Auto (each frame)**：每帧用自身 min/max（默认）。
  - **Manual (locked)**：用 Display min / Display max 两个字段；
    **Lock to current frame** 把当前帧的 min/max 填进去并切到 locked。
  - 锁定色标后，亮度差别很大的两张图**不会看起来差不多亮**，这正是锁定范围的用途。
- **Contrast（×）**：在基础范围之上，以中心为轴收窄/放宽跨度
  （范围 = 中心 ± 半宽 / contrast；1× 等于原范围）。
- **ROI**：在图像上左键拖一个矩形 → 显示行/列范围、像素数、mean/std/min/max a.u.；
  **Clear ROI** 清除。ROI 坐标跟着图像像素走，换帧后统计自动更新。
- **Pop out**：在相机窗口之外再开一个独立图像窗口，跟随同一帧和同一套显示设置。
- **Save image…（PNG）** 和 **Save data…（NPY，有符号 float64 原数组）**。
- 所有显示操作**只改 matplotlib 的 vmin/vmax/cmap**，不改 packet 数据。

### 线程模型

```
GUI 线程  ──信号──▶  worker 线程（唯一的 SDK 拥有者）
   ▲                      │
   └──信号──  packet / status / log
```

- **所有 SDK 调用在同一个 worker 线程**：connect、configure、acquire、stop、close。界面只发信号、收信号。
- **一次一个 burst**：每个 burst 之后回到线程事件循环，所以 Stop / Apply / Disconnect / Close 能在 burst 之间执行。阻塞的 `while` 循环会让窗口看起来卡死，这是**故意**的。
- **generation 过滤**：每次连接 +1。新的 `CameraSession` 会重置 `session_revision`，所以光靠 packet revision 分不出旧连接的回调——generation 才能。
- **预览队列有界**（2 个 packet），日志 200 行。
- **关窗**：请求 worker 关闭 → **等它确认** → 再关窗。不是直接 quit()。30 秒超时**只提示仍在等待**，不会停线程（强停会跳过 session.close() 并泄漏句柄）；真正收到清理确认后才关窗。
- 进入 Closing 后 **Connect/Disconnect/Start/Stop/Apply 及配置控件全部禁用**，新的连接请求被拒绝；关闭确认按 generation 严格匹配。
- 连接进行中 **Mode 和 Camera 地址也会锁定**，连接结果回来之后才解锁，避免界面与实际连接不一致。

### 实验室验证结果（2026-12-15）

| 项目 | 值 |
|---|---|
| Python | CPython 3.14.0 64-bit（`C:\Users\duttl\...\Python314\python.exe`） |
| Harvesters / GenICam | 1.4.2 / 1.5.1 |
| 相机 | heliotis c4brd，序列号 145084，`DiaphusTL_DEV_192.168.2.78` |
| Producer | `C:\Program Files\C4Utility\diaphus\win64-x64\diaphus.cti` |

- **单次采集通过**：502×542 float64，范围 −21…+6 a.u.，温度 27.25
- **10 轮连接/关闭** × 3 种曝光（14000→10000→14000 µs）= **30 次采集**，全部 502×542 float64，每轮正常关闭

**这些是后端的结果，不是 STAGE 2 窗口的**。窗口本身还没在实验室跑过。

### 还没做的

- **Stage 3 lock-in**：振幅/相位、I/Q 显示、burst 保存
- **offset 校准**、时间曲线
- **相机接入 Experiment**
- **相位/增益校准** —— 捕获是静态的、无源 ID，I/Q 的绝对物理标签没确认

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

## Stage 0：在实验室电脑上跑一次检查

**在改动任何包之前做这一步。** 报告里最贵的一句话是：

> Python 3.14 working for PM100D does not establish GenICam wheel or vendor producer compatibility.

解释器和 producer 这两件事决定相机窗口能不能**在同一个进程里**跑，还是必须拆成独立解释器 + IPC。这个决定做错，返工量很大。

```bat
python tools\heliotis_check.py
python tools\heliotis_check.py --json heliotis-baseline.json
python tools\heliotis_check.py --acquire --json heliotis-baseline.json
python tools\heliotis_check.py --dump-nodes nodes.txt
```

| 参数 | 作用 |
| --- | --- |
| `--json FILE` | 把完整报告写成 JSON，留作基线 |
| `--acquire` | 通过 `core.heliotis` 采一次 burst（会打开相机） |
| `--dump-nodes FILE` | 把节点图导出（会打开相机），确认固件有这些寄存器 |
| `--freeze` | 附上 `pip freeze` 全文，方便机器之间对比 |

**它不改任何东西** —— 不写仓库、不动环境变量、不装包。

### 输出示例（这是一台没有 SDK 的机器）

```
=== Interpreter =================================================
  [ok]   version: 3.12.5
  [ok]   bitness: 64
=== Packages ====================================================
  [--]   harvesters: ModuleNotFoundError: No module named 'harvesters'
  [ok]   numpy: 2.5.4
=== GenTL producer ==============================================
  [--]   DIAPHUS_GENTL64_FILE: not set — the driver raises EnvironmentError
=== Summary =====================================================
  [3] harvesters is not installed
  [3] DIAPHUS_GENTL64_FILE is unset or missing
  [3] discovery failed: ModuleNotFoundError: No module named 'harvesters'
```

退出码：**0 = 没有阻塞项，1 = 有**。CI 或批处理可以直接用。

### 它替你检查什么

- **解释器位数** —— 32 位解释器装不了 64 位 producer，这个失败信息很难懂，所以脚本直接标出来
- **`harvesters` / `genicam` 的版本**
- **`DIAPHUS_GENTL64_FILE`** 是否设置、文件是否存在、**Windows 上能否 `ctypes` 加载**（缺原生 DLL 会在这里暴露，而不是等到 connect）
- **发现到的每台相机的身份**，以及是否有一台匹配配置的地址
- `--acquire` 时：一次真实 burst 的形状、dtype、数值范围、温度、`SensorPixelWidth`
- `--dump-nodes` 时：固件实际暴露了哪些可读节点

### 做完之后

1. 保存 `heliotis-baseline.json`（和一份 `pip freeze`）
2. 保留旧应用的一套可工作配置和几份原始采集
3. 再决定：**同一个解释器**，还是**相机独立解释器 + 启动器支持**

如果第 3 步选"独立解释器"，`devicegui/base.py` 的启动器要支持指定可执行文件；现在的 hub 用的是自己的 `sys.executable`。

### 真机验证状态

- **已验证（2026-12-15，后端）**：单次采集；10 轮 connect/acquire/stop/close ×
  3 种曝光；输出 502×542 float64。payload 布局为 2 个通道块 × 4 个逻辑帧，
  intensity 只取第一块（见上文）。
- `acquire_once()` 返回的 `image.shape` 应为 **`(Height−10, Width)`**：raw 平面是
  `(Height, Width)`，强度图上下各裁 5 行（512×542 → 502×542）。包自报的
  `(Height, Width)` 仍会被校验。
- **仍待验证**：Stage 2 窗口在真机上的连接 / 曝光 / Stop / Close；其他参考频率、
  逻辑 burst 长度、长时间连续运行；I/Q 的绝对相位、符号与增益标定。

## 接下来要做的

| Stage | 内容 | 前置 |
|---|---|---|
| **0** | 记录实验室电脑的解释器、Harvesters/GenICam 版本、固件、Camera 身份/IP、CTI 路径 | 已完成（2026-12-15） |
| **1** | 后端（`core/heliotis`）：解码、会话、模拟器 | 已完成，真机通过 |
| **2** | Camera 窗口：连接 UI、模拟器、intensity 预览、显示 / ROI / 导出 | 已实现，**GUI 待真机验收** |
| 3 | lock-in：I/Q 包、振幅、burst 保存 | 真实 payload 布局已确认 |
| 4 | 时间曲线、参考/LED 控制、offset 校准 | — |

## 明确没做的

- **lock-in 模式**（Stage 3）
- **时间曲线、参考/LED 控制、offset 校准**（Stage 4 剩余）
- **把相机暴露给 Experiment**（Later）
- **Stage 2 GUI 的真机验收** —— 窗口已实现，但只在模拟器上测过；
  `CameraSession` 后端已按 `harvesters` 的公开 API 实现在真机上通过。
- **绝对相位 / 符号 / 增益标定** —— I/Q 标签沿用旧解析器的约定，没做光学标定。
- **更高参考频率、其他逻辑 burst 长度、长时间连续运行**的真机验证。

`CameraSession` 的构造函数接受 `harvester_factory`，测试用它注入 `FakeHarvester`；真机上用默认值，也就是惰性导入的那个。
