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
若要从拟合参数进一步计算峰面积及其不确定度，可在 **Other Calculators →
Error Propagation** 中输入 Lorentzian \(S=\pi A\gamma\) 或 Gaussian
\(S=\sqrt{2\pi}A\sigma\)，把拟合给出的峰高、宽度和 1σ 误差填入；若拟合提供
峰高-宽度协方差/相关性，在 Advanced settings 中填写对应相关系数。

这是**单峰 + 常量背景**模型。多峰、斜背景或非对称谱线可能产生有结构的残差；
R² 高也不能证明模型适合。绘图的 x/y limits 只改变显示范围，**不会限制拟合**；
Fit full data 始终使用全部有效数据。若要只分析某个峰，请用鼠标框选 X 区间后
点 Fit selected X range，而不是先把 CSV 手工裁小。

## 选择 X 区间与选区拟合

绘图完成后默认启用选区面板中的 **Select X**，不会默认放大图像：

1. **Select X**：在数据 axes 上按住左键水平拖动，松开后只记录原始数据 X 区间，
   并显示淡蓝色高亮和边界线。**X/Y 坐标范围保持原样**，即使高亮延伸到原有数据
   两端的显示留白，也不会引起 autoscale 跳动。点击、X 拖动过短、图外松开或跨
   axes 拖动不改变当前状态。拖动不要求 Y 方向具有高度。
2. **Zoom / Pan**：需要缩放时明确点击工具栏 **Zoom**，再拖矩形；需要平移时
   点 **Pan**。这两个模式只改变显示，不覆盖已选 X 区间，也不改变正在提交的选区
   拟合输入。点击 **Select X** 返回选择模式。
3. **Fit selected X range**：只拟合 **Fit series** 当前系列中
   `xmin <= x <= xmax` 的原始有效点，Y 不参与截断，不自动拟合其他曲线。
   没有选区时显示 No selection；series 不属于选区 axes 时禁用并说明原因。
4. **Clear selection**：清除选区并禁用选区拟合，**保留视图**；旧选区拟合标记 STALE。
5. **Home**：恢复本次绘图初始视图，**保留选区** 和已提交结果。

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
