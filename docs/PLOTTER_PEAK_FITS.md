# Plotter：单峰 Lorentzian / Gaussian 拟合

在 **Plotter → Plot Settings → Curve fitting → Model** 选择 **Lorentzian** 或
**Gaussian**，然后点 **Plot**。数据选择和 CSV/TSV 导入方式与原来相同。
选择模型后点 **Plot** 仍按原有行为对所有所选系列做完整数据拟合；也可以随时用
下面两个显式按钮重新拟合当前图。

默认自动估计初值。需要时可以填 Background、Peak height、Center、Width；
空白项继续自动估计。填入的是原始 CSV 的单位，多条系列共用这些手动初值。
振幅可以为负，用来拟合凹峰。中心限制在该系列的数据区间内，宽度必须为正。
每条系列至少需要 5 个不同的 x。

| 模型 | 定义 | Width 输入 | FWHM |
| --- | --- | --- | --- |
| Lorentzian | `y = y0 + A / (1 + ((x-x0)/gamma)^2)` | gamma：半高半宽 | `2*gamma` |
| Gaussian | `y = y0 + A*exp(-0.5*((x-x0)/sigma)^2)` | sigma：标准差 | `2*sqrt(2*ln(2))*sigma` |

`y0` 是常量背景；`A` 是相对背景的峰高（凹峰为负）；`x0` 是峰中心。
宽度、中心和 FWHM 使用原始 x 单位，背景和振幅使用原始 y 单位。
算法对 x、y 都做缩放，以支持时间戳坐标和 µW 等小信号量程。

图中显示参数、FWHM、R² 和参数误差。`±` 是等权、独立同方差残差假设下，
由局部 Jacobian 协方差估计的近似 **1σ 标准误差**，不是置信区间或仪器精度。
完整峰形、足够采样和合适模型是解释误差的前提。协方差不可靠、中心到达边界
或峰宽无法被采样分辨时会给出说明；不能可靠估计时不显示虚假的零误差。

**Show residuals** 默认勾选，在下方显示 `data − fit`，单位与 y 相同。
多系列既可以叠加，也可以逐系列显示峰图和残差。拟合失败会保留原数据并显示原因。
峰拟合在后台计算；Clear、重新加载或关闭窗口会作废旧结果，已经开始的计算
仍会自行完成。使用右侧 Matplotlib 工具栏的保存按钮导出包含参数和残差的图片。

这是**单峰 + 常量背景**模型。多峰、斜背景或非对称谱线可能产生有结构的残差；
R² 高也不能证明模型适合。绘图的 x/y limits 只改变显示范围，**不会限制拟合**；
Fit full data 始终使用全部有效数据。若要只分析某个峰，请用鼠标框选 X 区间后
点 Fit selected X range，而不是先把 CSV 手工裁小。

## 框选聚焦与选区拟合

绘图完成后，Matplotlib 工具栏默认处于 **Zoom（框选）** 模式。以下四种操作
互相独立：

1. **鼠标框选聚焦**：在任意数据 axes 上按住左键拖出矩形，松开后该 axes 放大到
   框内 X/Y 范围，同时记录框的**原始数据 X 区间**，用淡蓝色区域和边界线标出。
   点击、过小的矩形、在 axes 外松开或跨 axes 拖动都不改变当前视图和选区。
   点击工具栏 **Pan** 后左键改为平移；切回 **Zoom** 即可继续框选。
2. **Fit selected X range**：只拟合 **Fit series** 下拉框中当前选中的 series，
   使用原始有效数据中 `xmin <= x <= xmax` 的点。矩形 Y 范围只影响显示，**不会**
   按 Y 截断拟合数据，也不会自动拟合其他曲线。没有选区时状态显示 `No selection`
   且按钮禁用；当前 Fit series 不在选区所在 axes 时按钮禁用并说明原因。pairs /
   separate 模式下选区只属于拖动所在的 axes。
3. **Clear selection**：清除选区高亮和选区状态，禁用 Fit selected X range，
   **保留当前视图**。已经显示的选区拟合结果会标记为 STALE，不会被当作新选区的结果。
4. **Home**：恢复本次绘图刚完成时的初始视图（不是清除选区），**保留选区**，也
   不改变已经提交的拟合结果。

选区状态区显示：

```
Series: ...
Selected X range: xmin … xmax      (没有选区时显示 No selection)
Valid points: N
Distinct X: M
```

Fit full data 仍使用当前所有所选 series 的完整有效数据（与原功能一致）。
选区拟合在后台运行并冻结当次数据、series、模型和选区；选区、Fit series、模型、
数据或文件变化后旧结果会显示 `[STALE]` 或直接丢弃，旧后台任务不能覆盖新状态。
`Valid points` 是闭区间内排除无效 X/Y 后的实际点数；点数不足时明确报错，不扩大
区间、不回退到完整数据：linear / exponential 至少 2 个不同 X，quadratic 至少 3 个，
Lorentzian / Gaussian 至少 5 个不同 X。选区拟合结果注记包含 series、模型、X 区间
和实际 N，拟合曲线只画在选区内；保存图片时这些注记一并保存。

Python 调用示例：

```python
from core.fitting import fit
from core.fitting import select_x_range, required_distinct_x

result = fit(x, y, "lorentzian", initial={"center": 637.0, "width": 0.2})
y0, amplitude, center, gamma = result.coefficients
print(result.fwhm, result.standard_errors, result.diagnostics)
predicted = result.predict(x)

# 选区拟合使用的原始数据筛选；Y 范围不参与这里的截断。
xp, yp, n_points, n_distinct = select_x_range(x, y, 630.0, 640.0)
assert n_distinct >= required_distinct_x("lorentzian")
```

Gaussian 的参数顺序相同，最后一项改为 sigma。`standard_errors` 为同顺序的
4 项标准误差，无法可靠估计时为 `None`。`predict` 使用内部缩放坐标，避免
大坐标上的精度损失。需要 SciPy；项目的 `requirements.txt` 已包含它。
