# Wetlab Laser — Power vs Voltage

逐个电压点设置 DAQ 的模拟输出，等读数稳定后采集一批光功率读数，得到
**平均光功率随控制电压变化的曲线**。

- 实验类型：`wetlab_laser_power_vs_voltage`
- 需要的仪器：一个模拟输出（DAQ）、一台功率计（PM100D）
- 模板：`minimal.experiment.json`（同目录）

> 当前只有 `wetlab_laser_power_vs_voltage` 这一种实验。通用格式和新增
> 实验的说明见 [../README.md](../README.md)。

---

## 最快上手

1. 打开主界面 → **Experiment** → 选 **Wetlab Laser — Power vs Voltage**。
2. 左侧两个 selector：
   - **Data Acquisition**：选 `Placeholder device` 可以直接试流程
   - **Power Meter**：同样可以先用 `Placeholder device`
3. 填 **Voltage points**，例如 `0, 0.9, 0.95, 1.0`
4. 点 **Start**

先用两个 Placeholder 跑一遍，确认曲线、表格和结果目录都对，再接真机。

---

## 参数

### 扫描

| 字段 | 单位 | 默认 | 说明 |
|---|---|---|---|
| `sweep.voltage_points_v` | V | `[0, 0.9, 0.95, 1.0]` | 要扫的电压点，按顺序执行 |

**电压范围由你填**，程序不会替你猜最大值。开始前会校验它是有限数；
超出所选 AO 通道实际范围时由驱动报错，不会被悄悄截断后当成"已下发"。

**不要**让扫描自动插入 alignment 电压。界面上的 `alignment` 按钮是手动
调试用的（当前这台激光的起振阈值附近），不是扫描的一部分。

### 稳定判断

每个电压点写入后，程序持续读数并用**滚动窗口**判断是否稳定：

```
allowed_std   = max(absolute_std_tolerance_w,  relative_std_tolerance × |窗口均值|)
allowed_drift = max(absolute_drift_tolerance_w, relative_drift_tolerance × |窗口均值|)
std(window) ≤ allowed_std
|斜率| × 窗口时长 ≤ allowed_drift
```

连续 `consecutive_stable_windows` 个窗口都达标，才开始正式采样。

| 字段 | 默认 | 说明 |
|---|---|---|
| `minimum_wait_s` | `1.0` | 写电压后的最短等待 |
| `window_readings` | `20` | 判断窗口用多少条读数 |
| `relative_std_tolerance` | `0.01` | 相对标准差容差 |
| `absolute_std_tolerance_w` | `null` | **绝对**标准差容差（W） |
| `relative_drift_tolerance` | `0.01` | 相对漂移容差 |
| `absolute_drift_tolerance_w` | `null` | **绝对**漂移容差（W） |
| `consecutive_stable_windows` | `3` | 连续多少个窗口达标才算稳定 |
| `timeout_s` | `30.0` | 等待稳定的上限 |

**绝对容差必须填**。近零功率时相对容差永远不满足——1% 的 0 还是 0，
而暗背景噪声比它大得多。只有相对容差时，0 V 附近的点会一直等到超时。

模板里给的是 `1e-5 W`，那是**配合模拟探头 1e-6 W 噪声**的值。
**真机要按探头噪声和量程重新设**，不能照搬。

稳定判据衡量的是**读数稳定**，不代表激光已经起振——稳定的暗背景也是
有效的测量状态。

### 采样

| 字段 | 默认 | 说明 |
|---|---|---|
| `acquisition.valid_readings_per_point` | `200` | 每点要收多少条有效读数 |
| `acquisition.read_interval_s` | `null` | 读数间隔（秒）；`null` 表示尽快 |
| `acquisition.monitor_stability_during_acquisition` | `true` | 正式采样期间是否继续检查稳定 |

**正式采样只收稳定之后的新读数**。稳定判断阶段的读数写进 `raw.csv`
但标成 `stability` 阶段，不会混进平均值。

**`read_interval_s` 对两个阶段都生效**。不设间隔时读得很快，但要注意：
快速连续调用不等于同样数量的独立测量，仪器可能有内部平均或缓存。
接入新设备时请先确认它的实际更新速率。

采样期间如果失稳，该点状态记成 `unstable`——数值保留，但不当成正常点。

### 读数有效性

**无效读数不会被当成 0 W**：

- 通信超时、过载、NaN、非数字回复 → 该条丢弃，不计入平均
- 连续 5 次无效 → 该点失败

日志里会写原因。

---

## 单位

内部一律用 **W**。界面显示自动选 SI 前缀（W / mW / µW / nW / pW），
`summary.csv` 里的 `mean_power_w` / `sd_power_w` 也是 W。

`SD` 是**样本标准差**，不是功率计的绝对校准误差。

---

## 暂停与停止

**Pause**：

- 当前点在下一个检查点中断
- **AO 归零**
- 未完成的原始数据保留在 `raw.csv`，但标成不参与汇总
- 界面显示"已暂停"

**Resume**：

- **重新设定当前点电压**
- **重建稳定判断和超时计时**
- **重新采满 N 条**——之前那半批作废

这一点很重要：暂停期间你可能手动调过电压，沿用旧半批会把两个电压的
数据混进同一个平均值。

**Stop**：

- 取消当前点，退出路径尝试归零
- 已完成的点照常保存

**归零失败会显示"输出状态未知"**，不会报"已归零"。`events.log` 里
有具体原因。

---

## 结果文件

见 [../README.md#6-结果文件](../README.md#6-结果文件)。这个实验的
`summary.csv` 列：

| 列 | 说明 |
|---|---|
| `point_index` | 点号，从 1 开始 |
| `attempt` | 该点第几次尝试（暂停后重测会递增） |
| `voltage_v` | **驱动确认实际下发**的电压 |
| `mean_power_w` | 平均功率（W） |
| `sd_power_w` | 样本标准差（W） |
| `valid_n` | 参与平均的有效读数数 |
| `status` | `ok` / `failed` / `timeout` / `unstable` / `skipped` |
| `duration_s` | 该点耗时 |

**`voltage_v` 是设定并成功下发的电压**，不是独立实测的端子电压——
没有 AI 回读时不能声称后者。

曲线横轴用这个值，纵轴是平均功率（界面显示 mW），误差棒是 SD。

---

## 接线

- **DAQ**：模拟输出接到激光的调制输入（具体端子看你的驱动）
- **PM100D**：探头对准要测的光；**波长必须设对**，否则功率读数按错误的
  响应度换算

PM100D 的独立控制窗口在 **Device Interface → Other instruments →
Power Meter (Thorlabs PM100D)**，可以在跑实验前先用它确认读数正常、
波长设对、量程合适。

**实验运行时不要同时用独立窗口改同一个通道或同一台功率计** ——
资源独占机制尚未实现，两边会互相干扰。

---

## 已知限制

- **没有资源独占**：独立设备窗口和运行中的实验可能同时驱动同一台仪器
- **没有 AI 回读**：横轴是设定值
- **没有升降扫描**：只按给定顺序执行
- **真实设备未联调**：PM100D 的 SCPI 命令来自手册和用户的控制代码，
  但未在真机上验证过；首次连接如果报错，日志会指出具体是哪条命令
