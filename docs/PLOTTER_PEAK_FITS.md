# Plotter：单峰 Lorentzian / Gaussian 拟合

在 **Plotter → Plot Settings → Curve fitting → Model** 选择 **Lorentzian** 或
**Gaussian**，然后点 **Plot**。数据选择和 CSV/TSV 导入方式与原来相同。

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
R² 高也不能证明模型适合。绘图的 x/y limits 只改变显示范围，拟合使用整条所选
系列；分析某个峰时，应先准备只包含该峰及适量背景的数据。

Python 调用示例：

```python
from core.fitting import fit

result = fit(x, y, "lorentzian", initial={"center": 637.0, "width": 0.2})
y0, amplitude, center, gamma = result.coefficients
print(result.fwhm, result.standard_errors, result.diagnostics)
predicted = result.predict(x)
```

Gaussian 的参数顺序相同，最后一项改为 sigma。`standard_errors` 为同顺序的
4 项标准误差，无法可靠估计时为 `None`。`predict` 使用内部缩放坐标，避免
大坐标上的精度损失。需要 SciPy；项目的 `requirements.txt` 已包含它。
