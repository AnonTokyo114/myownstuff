# Wetlab Laser — Target Power Trim

输入目标光功率，以用户提供的分段拟合给出初始 DAQ 电压；等待后采集 PM100D 反馈，再小步修正电压。这是有限次数的功率微调实验，不是连续功率锁定。正常完成、Stop、Pause 都会尝试输出 0 V，**不会在完成后保持激光开启**。优化出的电压保存在表格和 CSV。

[English guide](README.en.md)

## 从 GUI 使用

1. 主 GUI → **Experiment** → **Wetlab Laser — Target Power Trim**，或导入本目录的 `.experiment.json`。
2. 先试 [quickstart_placeholder.experiment.json](quickstart_placeholder.experiment.json)：保持 placeholder，两个 selector 都选 Placeholder 并连接，点 Start。此例使用拟合曲线模拟读数，不驱动真实硬件。
3. 真机运行时显式将 **Mode** 改为 hardware，绑定并连接实际 DAQ 和 PM100D，填写 AO channel 和实际测量波长。加载文件不会自动连接或输出。
4. 填写目标功率 W（多个目标用英文逗号分隔），initial rest、correction rest、每轮读数数和读取间隔。高级设置包含噪声/漂移门槛、gain、电压边界、单步限制、微调窗口和超时。
5. Start 后右侧逐轮显示目标、命令电压、均值、SD、误差与状态；结束后日志给出结果目录。可用 Save config as 保存当前参数。

[标准模板](minimal.experiment.json) 的首次等待为 30 s，修正后等待 15 s，每轮 20 个有效读数、间隔 1 s。默认最多 5 轮，每目标超时 300 s；所需时间还包含仪器查询耗时。这些是起始值，不代表你的激光或探头已经在这些时间内稳定。

所有功率参数以 **W** 表示。相对容差用小数比例：`0.01 = 1%`；表格 Error (%) 才是百分数。

## 每轮流程与判据

1. 由标定反算初始电压，选择最低电压的有效上升支。
2. 写电压并检查驱动返回值；被截断或写入失败不开始采样。
3. 等待 rest period。首次用 `rest_period_s`，修正后用 `rest_after_trim_s`。
4. 采集 `readings_per_pass` 个新读数，计算均值、样本 SD 和该批次线性漂移。
5. 先判断稳定性，再判断是否达到目标。稳定但未达标才修正电压。

稳定条件：

```
SD <= max(absolute_std_tolerance_w, relative_std_tolerance * abs(mean))
abs(linear_slope) * batch_duration
   <= max(absolute_drift_tolerance_w, relative_drift_tolerance * abs(mean))
```

目标达标条件独立计算，**不因噪声变大而放宽**：

```
abs(mean - target) <= max(absolute_power_tolerance_w,
                         relative_power_tolerance * target)
```

默认目标误差为 `max(1 mW, 1% × target)`。低功率时要有意识地设置绝对误差下限。

稳定但不达标时，使用当前位置的拟合正斜率：

```
delta_v = gain * (target - mean) / fit_slope
```

先将 delta 限制在 `±max_voltage_step_v`，再将新电压限制在当前上升支、用户电压范围和 `V_fit ± max_voltage_trim_v` 的交集内。默认 gain=0.5、单步最多 0.01 V、相对拟合初值最多偏离 0.05 V。功率偏低时升压，偏高时降压；不会跨越拟合中的下降区间去追逐读数。

## 标定边界

`core/experiments/laser_calibration.py` 保存用户提供的原始系数。配置包含 `calibration_id=wetlab-user-piecewise-v1`；运行快照还保存完整系数与单位。不认识的标定 ID 会被拒绝。

拟合非单调且存在接缝跳变。逆映射逐段求根，不跨跳变插值；只使用上升支，不使用下降 bridge 或无正斜率的平顶区。保守的目标下限约为 0.00328675 W。没有可调上升支解的目标（例如模型中的 7.556 W 间隙，以及 7.557 W 平台）会在启动前被拒绝。达到支路边界但误差仍超标时报告 limit，不会跳到另一支。

标定只是初值和局部修正方向。界面中的 AO 电压是驱动确认写入的命令值，不是独立测得的端子电压；PM100D 读数表示探头位置的功率，不能自动等同于激光器出口总功率。波长、衰减、分光路径应与标定的含义一致。这里不套用旧脚本的 S415C 量程限制，需按实际探头选择可测目标；软件电压界限也不是独立硬件功率限制。

## Stop、Pause、超时

- Stop：设置取消标志，可打断 rest 与读数之间的等待；正在进行的设备查询需返回或超时后才能收尾。退出尝试归零并保留已写入的 CSV。
- Pause：当前半批数据保留，尝试归零。Resume 从该目标的拟合初值重新开始，重新 rest、重新采集，不混用暂停前的读数。暂停归零未确认时取消本次运行。
- 超时：按每个目标/每次恢复尝试计时，包含 rest、查询和采集；超时退出尝试归零。
- 完成或失败：始终尝试归零。只有驱动确认写零成功才报告 Output zeroed；失败/未确认显示 UNKNOWN。这不等于外部万用表实测确认。
- 任一目标失败后终止后续目标；没有自动保持输出或后台连续重试。

## 参数与 JSON

外层与其他 experiment 相同，类型 key 为 `wetlab_laser_power_trim`。`parameters` 为扁平对象；完整字段和值见标准模板。可省略字段使用类型默认值；未知字段、非有限数、无效计数和无效电压界限会被拒绝。

主要字段：

| 参数 | 含义 |
|---|---|
| `targets_w` | 非空目标功率列表 |
| `rest_period_s` / `rest_after_trim_s` | 首次/修正后等待 |
| `readings_per_pass` / `read_interval_s` | 每轮读数数/查询间等待 |
| `relative_power_tolerance` / `absolute_power_tolerance_w` | 达标误差要求 |
| `relative_std_tolerance` / `absolute_std_tolerance_w` | 噪声门槛 |
| `relative_drift_tolerance` / `absolute_drift_tolerance_w` | 批次漂移门槛 |
| `gain` / `max_iterations` | 修正比例/最多测量轮数 |
| `max_voltage_step_v` / `max_voltage_trim_v` | 单步限制/相对初始拟合的总窗口 |
| `min_voltage_v` / `max_voltage_v` | 非零运行电压的界限，OFF 仍为 0 V |
| `timeout_s` | 每目标尝试总超时 |

## 结果与维护

结果目录含 config.json、raw.csv、summary.csv、events.log。**本实验的 summary.csv 每行是一轮或一次中断，不是一个电压扫描点。**

- raw.csv 在通用列后增加 `target_power_w`、`iteration`，保存逐条读数。
- summary.csv 保存 target、iteration、初始拟合电压、成功写入的电压、mean、SD、带符号误差 `mean-target`、有效 N、状态、时长和原因。
- 按 `(point_index, attempt, iteration)` 匹配原始数据与完整批次。`adjusting` 表示批次完成但需继续修正；`ok` 才表示稳定且达到目标。
- `unstable` 保留完整批次的统计值，但不算达标。`failed`、`timeout`、`cancelled`、`paused` 可能只有部分原始读数，不能当作完整均值；中断行 valid_n=0，统计值为 NaN。
- `max_iterations` 和 `limit` 保留最后完整批次及未达标原因，不冒充成功。

代码入口：标定 `core/experiments/laser_calibration.py`；计划、注册、writer 和执行器 `core/experiments/laser_power_trim.py`；界面 `ui/experiments/laser_power_trim_window.py`。后者复用现有实验窗口的连接、后台准备、停止、保存和关闭流程。修改标定系数时同步更新 ID；不要让旧配置静默使用不同标定。

离线测试：`python -m unittest discover -s tests -p "test_laser_power_trim*.py" -v`。测试覆盖正/负反馈、接缝、噪声/漂移、步长/支路限制、暂停、停止、归零失败、CSV 对应关系、GUI 路由，以及原电压扫描窗口的回归。实验室设备行为仍需另测。
