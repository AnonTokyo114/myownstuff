# Heliotis C4 相机

这份文档记录**已实现到哪一步**、**怎么在没有相机的情况下跑**、以及**接真机前必须先做的事**。

当前状态：**Stage 0/1/2 已完成**；Stage 2 后续（时间戳、单一活动显示）用户回复“part 2 good”。lock-in 默认 profile 已通过第一次真机采集/重连检查（2026-12-17 报告；**实验室实际 checkout 的 commit SHA 未记录**，reviewed reference 为 `f18be30`）。**Stage 3 Milestone 2**：Intensity/Lock-in 选择、I/Q 与振幅/相位显示、NPZ+JSON 导出、offset 采集/校正已实现并通过模拟器/离线测试，**lock-in GUI 与 offset 已有基本真机反馈及一份完整 burst 的减法核验**（见下方新增记录），光学相位/增益标定仍未做。JSON 导入、TIFF 导出见 [English file guide](HELIOTIS_FILES.en.md)，新功能待实验室验收。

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
| **Connection** | **Simulated (no SDK)** 或 **Hardware (Harvesters)**。默认模拟；硬件失败会报错，**不会**静默退回模拟 |
| **Acquisition** | **Intensity** 或 **Lock-in**。与 Connection 独立；连接中切换会先停预览、释放旧 profile、在 teardown 确认后按新配置重连 |
| **Camera identity** | 默认 `192.168.2.78`，精确匹配 |
| **GenTL producer** | 显示 `DIAPHUS_GENTL64_FILE` 当前值（没设会提示） |
| **Connect / Disconnect** | 打开或释放相机 |
| **Start preview / Stop** | 连续采集 burst；offset 采集期间 Stop 会取消校准并恢复调制 |
| **Reference frequency / Exposure** | intensity：频率（305–135000 Hz）和曝光（µs） |
| **Contrast** | 显示对比度（×），在 Display 区；**只影响显示**、立即生效，不需要 Apply |
| **Apply** | 把当前值写进设备；**已应用** 和 **未提交编辑** 分开显示（Intensity 与 Lock-in 各有独立配置） |

Intensity 固定为实验室验证过的 **4 个逻辑帧 × 100 个周期**；Lock-in 使用自己的配置（默认 10000 Hz、0.5、10 periods、DC、20 帧、Internal/Internal）。

### 图像与显示设置

- 显示的是**有符号的 float64** 差值（**保留负值**），单位 **a.u.**，不是功率。
- 渲染用 packet 自己的几何：intensity 真机 **502 × 542**（raw 512×542 上下各裁 5）、lock-in 真机 **532 × 512**（raw 542×512 上下各裁 5）；模拟器两种 profile 都是 54 × 80。不要跨 profile 强制转置或二次裁剪。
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
- **Save image…（PNG）** 保存当前活动视图；intensity 的 **Save data…** 存有符号 float64 NPY 原数组；lock-in 的 **Save burst…** 存完整 I/Q 的 NPZ + JSON（见 Stage 3）。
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
- 连接进行中 **Connection、Acquisition 和 Camera 地址也会锁定**，连接结果回来之后才解锁，避免界面与实际连接不一致。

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
- **2026-12-17 反馈**：用户对 Stage 2 后续检查（`[HH:MM:SS]` 时间戳、popout 单视图与返回、预览不停止、popout 内 ROI/配色）回复 **“part 2 good”**；没有新截图或逐控件遥测。lock-in 真机测试后用户重新打开 low-level intensity 模式并报告 **“it worked”**（初检，时长/重复次数未记录）。
- 证据限制仍成立：实际 checkout SHA 未记录；ROI/锁定范围/对比度/paired NPY 的硬件对照、量化 FPS/内存/时长、其他参考频率与 burst 长度仍未验证。

### 还没做的

- **lock-in GUI/offset 的完整可靠性与光学验收**（基本操作已有用户反馈及真实 NPZ 减法核验；JSON/TIFF 新功能待真机验收）
- **相机接入 Experiment**
- **绝对相位 / 符号 / 增益 / 光功率标定** —— I/Q 标签沿用旧解析器的约定
- 上面列出的**那次硬件会话未明确确认的 intensity GUI 项**（ROI、手动范围/对比度、paired NPY）
- 长时间 intensity/lock-in 预览、量化内存/FPS、其他参考频率与 burst 长度的真机验证

## Stage 3：lock-in（Milestone 1 + 2）

默认 lock-in profile 已通过第一次真机采集/重连检查；Milestone 2 的 GUI、I/Q 显示、导出、
offset 采集/校正和未标定振幅/相位视图已实现；基本 GUI 操作已有用户真机反馈，已上传的校正 burst 通过减法核验；其余可靠性与光学验证仍待完成。
Hardware/Simulated 与 acquisition mode（Intensity / Lock-in）是两个独立选择。

### 第一次真机结果（2026-12-17 报告）

- 两次运行：**1 轮**和**3 轮** `connect → acquire 一个 burst → close`。两份原始 JSON 都
  `ok=true`、`error=null`、`cleanup_error=null`，completed 分别为 1/1 和 3/3；合计
  **4 次连接、4 个 burst**，每个连接只采一个 burst。之后用户重新打开 low-level intensity
  并报告 `it worked`（初检）。
- 默认配置：**10000 Hz** 请求与实际读回一致、sensitivity 0.5、time constant 10 periods、
  DC coupling、20 logical frames、Internal reference、Internal RecordingStart、
  FrameStart software trigger；firmware **1.12.0**；camera FrameRate 读回 1000 fps；
  40 raw planes；leading frames discarded 0。
- 原始几何 **542×512** → 裁剪后 I/Q **`(2, 20, 532, 512)` float64**；这与 intensity 的
  502×542 不同，**不要强制转置/再次裁剪**；视图和导出总是用 packet 自己的几何。
- JSON 的 `generated_at` 为 `2026-12-17T06:37:37` 与 `2026-12-17T06:40:23`（无时区后缀）。
  实验室实际 checkout 的 commit SHA 未提供；reviewed reference 为 `f18be30`。原始 I/Q
  数组未上传，只有形状/范围/设置摘要（例如 cycle 1 I 529..672、Q 538..683）。
- **仍未验证**：同一连接连续多个 burst（诊断脚本每轮只采一个；离线 GUI/模块测试覆盖
  多 burst 的计数器递增）、长时间 lock-in 预览、其他 reference frequency / time constant /
  coupling / burst length、External reference 或 External RecordingStart、真实硬件故障恢复；
  offset 采集/校正的真机结果；振幅/相位的光学响应与绝对标定；逐像素 I/Q 位级校验。

### `LockInConfig`

字段来自旧 lock-in 驱动的默认值/范围：

- 采集：`ref_frequency_hz`（305–135000，默认 10000）、`sensitivity`（0–1，默认 0.5）、
  `time_constant_periods`（1–200，默认 10）、`coupling`（`DC`/`AC`，默认 `DC`）、
  `burst_frames`（4–900，默认 20）
- 解调参考：`reference_source_type`（`Internal`/`External`）、
  `reference_source_signal`（External 时必填，如 `FI2`/`FI3`）、
  `reference_frequency_scaler`（`Off`/`DivideBy4`）、`expected_frequency_deviation`（%）
- 记录触发（与参考频率分开）：`measurement_initiation_mode`（`Internal`/`External`）、
  `measurement_trigger_source`（External 时必填）。外部 `RecordingStart` 硬件上限 **< 1 kHz**；
  配置值本身测不了，GUI 和诊断都明确标注。
- `crop_pixels`（默认 5）、`ip_address`

### 节点序列与采集

`LockInStrategy`（`core/heliotis/lockin.py`）按旧驱动写：`TransferQueueMaxBlockCount=2`；
`RecordingStart` 关、`FrameStart` 开 + `Software`；`DeviceOperationMode=LockInCam`；
`Scan3dExtractionMethod=rawIQ`；只启用 Intensity 分量；CSR0 selector 100 = 1（LowLevelMode）；
`LockInTargetReferenceFrequency` / `LockInSensitivity` /
`LockInTargetTimeConstantNPeriods` / `LockInCoupling`、`AcquisitionBurstFrameCount`；
参考源字段；`RecordingStart` 触发字段。节点写入是严格的（缺节点会报错，不静默 fallback）。
配置后读回 `LockInActualReferenceFrequency`、`FrameRate`、`DeviceFirmwareVersion`，并读取
`LightControllerSource` / `SignalGenerator*` 作为 offset map 的匹配条件。

- 每个 burst 自己 `start → TriggerSelector=FrameStart → TriggerSoftware.execute → fetch → stop`。
- 解码沿用 `decode_rawiq_blocks`（2 个通道块 × `burst_frames` 个逻辑帧，`raw % 32768 // 4`）。
  默认配置的 40 平面/形状已在真机通过；原始数组未上传，逐像素/位级验证仍缺。
- 前导帧丢弃：`DeviceFirmwareVersion <= 1.9.2` → 2 帧，否则 0；版本缺失/解析失败 → 0；
  **完整版本比较**（`1.9.2.1` 比 `1.9.2` 新，不丢帧）。记录在 packet 的
  `leading_frames_discarded` 和 readback。
- 丢弃后 `crop_pixels` 行对 I、Q **各裁一次**（同一几何）。float64
  `(2, 帧, Height−2*crop, Width)`；保留所有剩余帧，不只最后一帧。
- `LockInPacket`：`shape=(frames, rows, cols)`、`iq=(2, frames, rows, cols)`、`i_stack`/`q_stack`、
  `readback`、`session_revision`、`burst_id`、`notes`。原始 packet 永远是未校正数据。
- **stop/start 失败保护**：`camera.stop()` 失败（以及 `camera.start()` 中途失败后 stop 也失败）
  抛 `CameraStopError`；会话进入 `error`、记录 `last_error`、**阻止继续采集**，直到成功的
  `stop()` 或 `close()` 后重连。取帧失败与 stop 失败同时发生时两条消息都保留。
- 诊断：`py tools\heliotis_check.py --lockin --lockin-cycles 3 --json heliotis-lockin.json`
  报告设置、节点 readback、raw 平面/逻辑帧数、I/Q 形状与范围并支持重复 connect/close；
  `session.close()` 的 stop/destroy/producer reset 失败记在 `last_error`，诊断会检查并把
  清理失败判为失败。该脚本用于第一次真机检查，**不会修改仓库**。

### Milestone 2：GUI、视图、导出、offset 和振幅/相位

**Acquisition 选择与模式切换**：Connection（Hardware/Simulated）与 Acquisition
（Intensity/Lock-in）分开。连接中切换 Acquisition 会停预览、释放旧 profile、等待 worker
的 disconnect/closed 确认，然后按新 profile 的独立配置重连（同一 worker 线程，不新建
并发会话）。连接/切换/关窗期间沿用已有控件锁、generation 过滤和干净关窗流程。

**Lock-in 设置与 readback**：频率、sensitivity、TC periods、coupling、burst frames、
reference source/pin/scaler/deviation、RecordingStart mode/pin 都有独立控件；External 引脚
必填（`LockInConfig` 校验）。界面明确标注 External reference/trigger 尚未真机验证、外部
RecordingStart < 1 kHz；readback 显示实际参考频率、帧率、burst frames、leading discard、
固件（缺失时只显示已有项）。默认值就是已通过真机初检的 10000 Hz / 0.5 / 10 periods / DC /
20 frames / Internal+Internal。配置字段是**草稿**：断开时也可编辑所选 profile（含 Ref
source/pin 和 Trigger mode/pin），**Apply 仍要求已连接**；连接/切换/校准/关窗期间锁定。
因此无效的 External pin 不会造成死路：断开 → 选 Lock-in → 填 pin 或改回 Internal → Connect。

**单一活动视图与派生视图**：仍是一个 `IntensityView`（一张 FigureCanvas）在 main/popout
间移动。Lock-in 视图选择 I / Q / Amplitude / Phase 和**选中的 latest retained frame**
（frame spin 在新 burst 时指向最后保留帧；完整栈保留用于导出）。I/Q 标题标明 `raw` 或
`corrected`；所有视图按 packet 几何渲染（intensity 502×542、lock-in 532×512、模拟器
54×80），保持方形像素、colorbar、范围/对比度/ROI/popout/清空规则。ROI 统计作用于当前
显示帧；phase 的 NaN 掩码像素不计入统计并在标签里显示 masked 数量。Amplitude =
`hypot(I,Q)`（未标定 a.u.）；phase = `atan2(Q,I)`（弧度，[-pi, pi]，沿用旧符号约定，
未标定）；当 amplitude <= `Phase mask <=`（默认 0，只掩盖精确 0）时显示为 NaN。**不计算
“整个 burst 的标量摘要”**：视图是所选帧；没有“平均 I/Q 的 amplitude”与“每帧 amplitude
平均”的歧义。

**导出**：intensity 的 NPY/PNG 行为保持。lock-in 的 `Save burst…` 默认写成对 float32 TIFF 和 `_metadata.json`；旧 NPZ 仍可选，写 `.npz` + 同名 `.json`
sidecar（并在 NPZ 内嵌 `metadata_json`，`allow_pickle=False` 可读）：`i_raw`、`q_raw` 永远为
未校正完整栈 `(frames, rows, cols)`；仅当 offset correction 有效启用时另含 `i_corrected`、
`q_corrected`、`offset_i`、`offset_q`。元数据包含 camera identity、applied config、
readback（含 firmware）、requested/retained frames、raw planes、leading discard、crop、
raw/cropped shape、burst/session revision、PC host timestamp 来源（明确不是传感器逐帧
时间戳）、单位、通道顺序、correction enabled/effective/compatible/differences、offset map
metadata（map id、sample counts、policy、settings、LED readbacks、created_at）以及 notes。
`Save image…` 仍保存当前活动视图（所选通道/帧/ROI/colorbar）。

**Offset（Acquire offset / Enable offset correction）**：移植旧驱动的默认估计量，不改数学：

1. owner-thread 上保存 `SignalGeneratorModulationMode`，设为 `Off`，在 worker 事件循环里
   等待 **0.5 s** 稳定（不阻塞 GUI；Stop/Close 可取消）；
2. **逐次尝试 10 个 burst**（一次一个 burst 回到事件循环，可取消），每次成功取
   **该 burst 最后保留的 I/Q frame pair**（early frames ignored，保持旧 `_acquire_burst_with_IQ`
   语义）；失败尝试如实计入 attempted；从不从已校正数据取样本；
3. 只保留 per-pixel 的 streaming sums 和计数，不保留多个 83 MiB packet 队列；结束后在
   所有路径恢复保存的 modulation mode；restore 失败进入 error 并阻止继续采集。
   **启动阶段**：保存旧 mode 并在第一次写节点前建立 restore 义务；若写 Off 已生效但报错、
   回滚 On 也失败，两个错误都保留，进入 ERROR 并保持 restore_pending，阻止普通采集，
   直到恢复/关闭重连；每个校准有独立 token，cancel 后立即重启时旧定时器不能提前采样。
4. 若至少一次成功，除以**实际成功次数**得到 `offset_i` / `offset_q`（完整裁剪几何，例如
   532×512；不转置/缩放）；部分成功明确标为 partial 并记录 successful/attempted；
   0 次成功不安装 map、保留旧 map、报告失败；
5. Enable 只在存在**兼容** map 时可用；启用后每个对应 channel 的**每一帧**减去该 channel
   map（`I_corrected = I_raw - offset_i`，`Q_corrected = Q_raw - offset_q`）后才派生
   amplitude/phase；原始 packet 不变；只在自己的显示/派生/导出路径做一次校正，不重复减；
6. 兼容性匹配 camera identity、firmware、raw/cropped geometry、crop、参考源/触发/频率、
   sensitivity、TC、coupling、burst frames 与 LED amplitude/offset（legacy tolerances：
   1 Hz、0.01、1% LED）；**显示和导出还针对实际 packet 的 config/readback/几何/identity
   再检查一次**——session 级 active 不等于该 packet 可用；已应用的配置变化使 map 变为
   stale 并关闭 correction、清除旧缓存 burst（旧 map 保留但状态显示 stale/differences），
   因此新 map 不会套到旧数据上；仅显示变化（color map/contrast/range/ROI/popout）
   不影响 map；reconnect/新会话不携带旧 map（需重新采集）；失败/取消保持旧 map 与真实
   状态，不显示“active”；
7. 关闭窗口/Disconnect 在 offset 进行中会取消校准并恢复调制；取消后不会因延迟 timer 重启
   预览；预览仅在之前正在运行且用户没有 Stop/Close、且没有错误时恢复；配置校验在
   CALIBRATING 状态会被拒绝（worker 也拒绝 Apply/Start preview）。

**当前限制**：基本 GUI/offset 操作已有用户真机反馈，完整校正 NPZ 通过 `raw - offset` 数值核验；尚未独立重算 offset 的十次源采集，也未完成取消/恢复/长时间/受控光学幅相验证。JSON 导入及 TIFF 导出为本轮新增，待真机及旧分析 GUI 验收。相位/符号/增益/光学功率仍未标定；offset 只去除 per-pixel 固定基线，不消除噪声偏差，
也不等价于绝对相位或光功率校准。


### 后续真机反馈与 JSON/TIFF（本轮）

用户反馈 intensity、切换 Lock-in、I→Amplitude、Acquire offset（无报错）、Enable offset correction、配色、Stop、popout 可用。实验室实际 checkout SHA 未提供。
上传的 corrected burst **382**：I/Q 各 `(20,532,512)` float64，全有限；offset map **10/10**；两个通道所有帧均精确等于 raw 减对应 map，最大误差 **0**，内嵌 JSON 与配套 JSON 一致。另一份未校正导出的 burst 为 **470**，时间相差约 66.3 s，因此两份文件不是同一 burst 的前后像素对照。这些结果不代表幅相绝对标定或 map 十次源采集已核验。

新增 **Load settings… / Save settings…**：接受设置 preset 或导出 JSON 的 `applied_config`；先完整校验再填表；连接时自动 Apply，跨模式沿用释放/重连；断开时准备草稿。导入作用于连接栏选中的相机，不把旧 readback/时间戳/map 描述当成设备命令，也不从 JSON 恢复校准像素。

**Save burst…** 默认导出 `<base>_I.tif` / `<base>_Q.tif` float32 多页堆栈与 `<base>_metadata.json`。校正有效时另存 raw I/Q 和 float64 offset maps。图像保留符号、原 packet 几何与全部 retained frames；不额外裁剪、转置、归一化或减去时间均值。NPZ float64 仍可选。TIFF 按帧写出，需要 `tifffile`；已有 companion 文件时须选新 basename，且发布采用无覆盖创建，预检之后才出现的同名文件也不会被覆盖。文件角色/精度都写入 JSON，含旧 writer 的 camera/led 字段别名；旧分析 GUI 的实际读取仍待验收。

仍为 **single-burst**：Burst frames 设置每通道请求帧数（4–900，默认20），Apply 后重新采集再保存；Frame 只控制显示。没有新增跨 burst 长录制。本轮 JSON/TIFF 操作已在模拟器验证，不能写成真机已通过。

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
- **已验证（2026-12-17 报告，lock-in 默认 profile）**：1 轮 + 3 轮 connect→acquire→close（共 4 个 burst，每连接一个），10000 Hz / 0.5 / 10 periods / DC / 20 frames / Internal+Internal / firmware 1.12.0 / 1000 fps / raw 542×512 / 40 planes / I/Q (2,20,532,512)；随后 intensity 初检 reportedly OK。原始 I/Q 数组未上传；实验室 checkout SHA 未记录。
- **用户报告**：2026-12-17 对 Stage 2 后续（时间戳、popout 单视图、ROI/配色）回复 “part 2 good”。
- **仍待验证**：同一连接多次 burst 与长时间 lock-in 预览；lock-in GUI（模式切换、I/Q/振幅/相位显示、NPZ 导出、popout/ROI）；offset acquisition/correction 真机；其他参考频率/TC/coupling/burst 长度；External reference/trigger；光学幅度/相位/符号/增益标定；那次会话未明确确认的 ROI/锁定范围/对比度/paired NPY。

## 接下来要做的

| Stage | 内容 | 前置 |
|---|---|---|
| **0** | 记录实验室电脑的解释器、Harvesters/GenICam 版本、固件、Camera 身份/IP、CTI 路径 | 已完成（2026-12-15） |
| **1** | 后端（`core/heliotis`）：解码、会话、模拟器 | 已完成，真机通过 |
| **2** | Camera 窗口：连接 UI、模拟器、intensity 预览、显示 / ROI / 导出；popout 单视图 + 时间戳日志 | 初次真机检查与用户后续反馈通过 |
| **3** | lock-in：I/Q 包、offset 采集/校正、振幅/相位、burst 导出、GUI | Milestone 1 默认 profile 已真机初检；**Milestone 2 基本操作已反馈、NPZ 减法已核验**；JSON/TIFF、完整可靠性及光学标定待验收 |
| 4 | 时间曲线、参考/LED 控制、其他分析 | — |

## 明确没做的

- **lock-in GUI 的完整真机验收**：基本切换、I→Amplitude、Stop、popout、配色已反馈；Q/Phase/ROI、反复切换、关窗及长时间运行尚未逐项确认
- **offset 物理效果与取消/恢复验收** —— 已有一次 10/10 map 与真实完整 burst 的减法核验；十次源采集及光学标定仍未独立核验
- **同一连接连续多个 lock-in burst、长时间预览、其他参考频率/TC/coupling/burst 长度**的真机验证
- **External reference / External RecordingStart** 的真机验证（节点路径已实现，界面已标注未验证）
- **SDK Mono16 原始位级校验** —— 后来已上传解码后的完整 I/Q NPZ；这不等于拥有原始 Mono16 payload
- **光学振幅/相位响应、绝对相位/符号/增益/光功率标定**
- **时间曲线、参考/LED 控制、其他 Stage 4 分析**
- **把相机暴露给 Experiment**（Later）
- **许可证/版权持有人/作者信息** —— 尚未确认（见 README / THIRD_PARTY_NOTICES）；未添加 LICENSE/CITATION.cff

`CameraSession` 的构造函数接受 `harvester_factory`，测试用它注入 `FakeHarvester`；真机上用默认值，也就是惰性导入的那个。
