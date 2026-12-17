# Heliotis C4 相机

这份文档记录**已实现到哪一步**、**怎么在没有相机的情况下跑**、以及**接真机前必须先做的事**。

当前状态：**Stage 0/1/2 已完成**。Stage 2 的 intensity 窗口已通过初次真机检查（2026-12-16 报告；**实验室 checkout 的 commit SHA 未记录**，不要把它归到某个 release）。Stage 3 lock-in 的**后端 Milestone 1**（`LockInConfig` + 独立策略 + 模拟器 + 诊断脚本）已加入；lock-in UI、真机 I/Q 采集和光学标定还没做。

## 目录

```
core/heliotis/
    __init__.py   轻量公开 API
    models.py     配置、时序计划、采集包
    timing.py     曝光/频率算术（纯函数）
    intensity.py  intensity 模式的寄存器序列
    lockin.py     lock-in 模式的寄存器序列（Stage 3）
    session.py    SDK 拥有者：连接、配置、采集、停止、关闭（两种 profile）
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
- **Pop out（单一活动显示）**：弹出的窗口是**同一个图像视图的宿主**（只有一个 FigureCanvas）。弹出时图像移动到 popout，主窗口显示 “Display is in the popout window.” 和 **Return to window**；关闭 popout 或点 Return 会把图像立即移回主窗口。转移不停止采集、不重连、不重置 burst；配色、范围/对比度、ROI 和当前视图范围保持不变；ROI 在哪个窗口都能拖；**PNG** 导出使用当前活动视图，**NPY** 始终存未修改的 packet。关闭主窗口会关闭 popout 并走异步相机清理；只关 popout 不碰相机。
- **Save image…（PNG）** 和 **Save data…（NPY，有符号 float64 原数组）**。
- 所有显示操作**只改 matplotlib 的 vmin/vmax/cmap**，不改 packet 数据。
- 日志每条带本地 `[HH:MM:SS]` 时间戳，写入时生成一次；重绘历史不会改旧条目的时间。200 条上限不变，**不逐帧记日志**。这是 PC 上收到/显示消息的时间，**不是传感器时间戳**，不能用于 lock-in 相位或帧间时序。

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

**这些是后端的结果，不是 STAGE 2 窗口的**。窗口的初次真机检查见下一节。

### Stage 2 GUI 真机检查（2026-12-16 报告，本地时间未提供）

用户报告通过初次检查：Hardware 模式连接、实时 intensity 预览（截图 502×542 float64，burst id 490/122/1437）、Apply 曝光 14000→10000 µs、配色 Gray/Inferno、Pop out、Stop→Start、Disconnect→Reconnect→Start preview、PNG 导出、NPY 导出、预览中关窗→重开连接并预览；连续预览运行了一段时间，没有用户观察到的错误。

- 上传的 `heliotis-intensity.npy` 独立检查：`(502, 542)`、float64、2,176,800 字节、全部有限，min −26 / max +10 a.u.、mean −0.4156584、总体 std 1.6439825、SHA-256 `a9e70c5aa62b5346a7eb900f02769a19ae460f7212361f7be724932457989d86`。NPY 只含数组，不含采集元数据。
- **证据限制**：实验室实际运行的 commit SHA 未记录；没有原始截图文件；没有量化 FPS/内存/运行时长；ROI 拖动、手动锁定范围/对比度、显示前后 NPY 成对比较在该次硬件会话中**没有明确确认**（这些有离线测试）；曝光时间是命令被接受且预览继续，不是独立计量；没有测试其他参考频率/burst 长度、lock-in 或光学相位/增益标定。
- **真机检查之后才实现的改动**：popout 单视图/Return 和时间戳日志。它们只有离线测试，需要在下次硬件回归里确认。
- 后续补测：上述未明确确认的 GUI 项、paired stopped-frame NPY 对比、带记录的连续运行时长/内存、popout/return + ROI + 范围/对比度 + 两种导出、以及关窗/重开回归。

### 还没做的

- **Stage 3 lock-in 的 UI**（振幅/相位、I/Q 显示、burst 保存）和**真机 I/Q 采集验证**
- **offset 校准**、时间曲线
- **相机接入 Experiment**
- **相位/增益校准** —— 捕获是静态的、无源 ID，I/Q 的绝对物理标签没确认
- 上面列出的**那次硬件会话未明确确认的 GUI 项**（ROI、手动范围/对比度、paired NPY）

## Stage 3：lock-in 后端（Milestone 1）

**只实现了后端 + 模拟器 + 诊断入口**；没有 lock-in UI，也没有在真机上跑过。
Hardware/Simulated 和 acquisition mode 是分开的：`CameraSession.connect()` 接收
`IntensityConfig`（默认）或 `LockInConfig` 来选择模式；一个连接内不能切换模式，
要关闭后重连（UI 以后也必须先停采集、释放旧 profile 再重初始化）。

### `LockInConfig`

字段来自旧 lock-in 驱动的默认值/范围：

- 采集：`ref_frequency_hz`（305–135000，默认 10000）、`sensitivity`（0–1，默认 0.5）、
  `time_constant_periods`（1–200，默认 10）、`coupling`（`DC`/`AC`，默认 `DC`）、
  `burst_frames`（4–900，默认 20）
- 解调参考：`reference_source_type`（`Internal`/`External`）、
  `reference_source_signal`（External 时必填，如 `FI2`/`FI3`）、
  `reference_frequency_scaler`（`Off`/`DivideBy4`）、
  `expected_frequency_deviation`（%，默认 1.0）
- 记录触发（与参考频率分开）：`measurement_initiation_mode`（`Internal`/`External`）、
  `measurement_trigger_source`（External 时必填）。外部 `RecordingStart` 必须 **< 1 kHz**，
  和 lock-in 参考频率无关；配置值本身测不了这个，诊断脚本报告节点 readback。
- `crop_pixels`（默认 5）、`ip_address`

### 节点序列与采集

`LockInStrategy`（`core/heliotis/lockin.py`）按旧驱动写：`TransferQueueMaxBlockCount=2`；
`RecordingStart` 关、`FrameStart` 开 + `Software`；`DeviceOperationMode=LockInCam`；
`Scan3dExtractionMethod=rawIQ`；只启用 Intensity 分量；CSR0 selector 100 = 1
（LowLevelMode）；`LockInTargetReferenceFrequency` / `LockInSensitivity` /
`LockInTargetTimeConstantNPeriods` / `LockInCoupling`、`AcquisitionBurstFrameCount`；
参考源字段；`RecordingStart` 触发字段。节点写入是严格的（缺节点会报错，不静默 fallback）。
配置后读回 `LockInActualReferenceFrequency`、`FrameRate`、`DeviceFirmwareVersion`。

- 每个 burst 自己 `start → TriggerSelector=FrameStart → TriggerSoftware.execute → fetch → stop`。
- 解码沿用 `decode_rawiq_blocks`（2 个通道块 × `burst_frames` 个逻辑帧，仍是
  `raw % 32768 // 4`）。**这是旧驱动的假设，还没有在真机 lock-in 配置下确认**；
  intensity 的静态 fixture 不能证明它。
- 前导帧丢弃：`DeviceFirmwareVersion <= 1.9.2` → 2 帧，否则 0；版本缺失/解析失败 → 0
  （旧驱动行为）。**比较完整版本**（例如 `1.9.2.1` 比 `1.9.2` 新，不丢帧），记录在 packet 的 `leading_frames_discarded` 和 readback。
- 丢弃后 `crop_pixels` 行对 I、Q **各裁一次**（同一几何）。结果是有自己的数据的
  float64 `(2, 帧, Height−2*crop, Width)`；所有剩下的帧都保留，不只最后一帧。
- 采集包 `LockInPacket`：`shape=(frames, rows, cols)`、`iq=(2, frames, rows, cols)`、
  `i_stack`/`q_stack`、`readback`、`session_revision`、`burst_id`、`notes`。
  未做 offset/相位/符号/增益校准，单位 a.u.。
- **stop 失败**：burst 已经取到但 `camera.stop()` 失败时抛 `CameraStopError`；会话进入
  `error`、记录 `last_error`，并**阻止继续采集**，直到一次成功的 `stop()`（或 `close()`
  后重连）。取帧本身失败且 stop 也失败时，错误里同时包含两者；不会再报成成功/idle。
- **start 中途失败**：`camera.start()` 也在清理保护内（SDK 可能已启动数据流）；例如
  Harvesters 1.4.2 先开数据流再执行 AcquisitionStart，命令失败时仍会调用 `camera.stop()`。
  如果 stop 也失败，同样抛 `CameraStopError` 并阻止继续采集。intensity 路径的 start 失败
  也做了同样处理。

### 诊断（第一次真机检查用）

```powershell
py tools\heliotis_check.py --lockin --lockin-cycles 3 --json heliotis-lockin.json
```

报告应用的配置、节点 readback（包括 `LockInActualReferenceFrequency`、`FrameRate`、
固件、`AcquisitionBurstFrameCount`）、raw 平面数、逻辑帧数、I/Q 形状与 ranges，
并支持重复 connect/acquire/close。`session.close()` 把 stop/destroy/producer reset 的失败
记在 `last_error`（不抛异常），诊断会检查它；句柄释放失败不会判为 ok。
尚未在实验室运行；使用默认 `LockInConfig`
（10000 Hz、20 帧、crop 5 行）。第一次硬件结果要单独记录，不能把软件/模拟器的成功
当作硬件通过。

### Milestone 2/3 还没做

- UI 的 Intensity / Lock-in 模式选择（先停采集并释放旧 profile）
- I/Q、振幅、相位视图；offset/符号约定；有效帧定义；burst 摘要含义（平均后 I/Q 的
  振幅 vs 每帧振幅的平均）；相位单位/低信号掩码；NPZ+JSON 导出
- 光学验证（调制输入、相对相位/幅度变化、低信号/背景）。软件采集成功、相对相位响应、
  绝对标定要分开记录。

## 没有相机怎么跑

```python
from core.heliotis import IntensityConfig, SimulatedSession

with SimulatedSession() as session:          # 64x80 的假传感器
    session.connect(IntensityConfig(ref_frequency_hz=7000, exposure_us=14000))
    packet = session.acquire_once()
    print(packet.summary(), packet.image.shape)
```

`SimulatedSession` 和 `CameraSession` 的公开接口完全一样，界面不需要分支。

```python
from core.heliotis import LockInConfig, SimulatedSession

with SimulatedSession(height=16, width=20) as session:
    session.connect(LockInConfig(burst_frames=6, crop_pixels=2))
    packet = session.acquire_once()
    print(packet.iq.shape)      # (2, 6, 12, 20) = (2, frames, rows, cols)
```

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

Lock-in 用同一个会话类，但用另一种配置来选择 profile：

```python
session = CameraSession()
session.connect(LockInConfig(...))           # 选择 lock-in 策略；→ IDLE
packet = session.acquire_once()              # LockInPacket（完整 I/Q 栈）
# 切换 intensity <-> lock-in 必须先 close()，再 connect(另一种配置)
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

Lock-in 的 `LockInPacket`：

```python
packet.mode                     # "lockin"
packet.config                   # 冻结的 LockInConfig
packet.shape                    # (frames, rows, cols)，单通道
packet.iq                       # float64 (2, frames, rows, cols)，block 0 = I，block 1 = Q
packet.i_stack, packet.q_stack  # iq[0], iq[1]
packet.raw_planes               # 2 * burst_frames
packet.leading_frames_discarded # 固件 <= 1.9.2 时为 2，否则 0
packet.readback                 # 配置时读回的频率/帧率/固件等
packet.superseded_by(other)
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
- **已验证（2026-12-16，Stage 2 GUI 初次检查）**：Hardware 连接、实时预览、Apply、配色、popout、Stop/Start、断开/重连、PNG/NPY 导出、预览中关窗重开；证据限制见 Stage 2 节。
- **仍待验证**：popout 单视图/Return 与时间戳日志的下一次真机回归；其他参考频率、逻辑 burst 长度、长时间连续运行；那次会话未明确确认的 ROI/锁定范围/对比度/paired NPY；lock-in 的 payload 布局、重复 I/Q 采集与光学相位/符号/增益标定。

## 接下来要做的

| Stage | 内容 | 前置 |
|---|---|---|
| **0** | 记录实验室电脑的解释器、Harvesters/GenICam 版本、固件、Camera 身份/IP、CTI 路径 | 已完成（2026-12-15） |
| **1** | 后端（`core/heliotis`）：解码、会话、模拟器 | 已完成，真机通过 |
| **2** | Camera 窗口：连接 UI、模拟器、intensity 预览、显示 / ROI / 导出；popout 单视图 + 时间戳日志 | 初次真机检查通过；**popout/return、时间戳待下一次真机回归** |
| **3** | lock-in：I/Q 包、振幅、burst 保存 | Milestone 1 后端/模拟器/诊断已加入，**未真机验证**；UI/振幅相位/导出待 Milestone 2 |
| 4 | 时间曲线、参考/LED 控制、offset 校准 | — |

## 明确没做的

- **lock-in UI、振幅/相位、burst 保存**（Stage 3 Milestone 2）
- **lock-in 硬件的 payload 布局/帧数/位表示验证** —— 代码按旧驱动的 2 通道块 ×
  `burst_frames` 假设写，`--lockin` 诊断还没在真机跑过
- **时间曲线、参考/LED 控制、offset 校准**（Stage 4 剩余）
- **把相机暴露给 Experiment**（Later）
- **绝对相位 / 符号 / 增益标定** —— I/Q 标签沿用旧解析器的约定，没做光学标定。
- **更高参考频率、其他逻辑 burst 长度、长时间连续运行**的真机验证。
- **单视图 popout/return 与时间戳日志的真机回归**（初次真机检查时还是双画布镜像 + 无时间戳）
- **那次硬件会话未明确确认的 GUI 项**（ROI、手动锁定范围/对比度、paired NPY 比较）

`CameraSession` 的构造函数接受 `harvester_factory`，测试用它注入 `FakeHarvester`；真机上用默认值，也就是惰性导入的那个。
