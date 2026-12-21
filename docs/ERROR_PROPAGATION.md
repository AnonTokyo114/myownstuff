# Error Propagation（误差传播计算器）

入口：**Other Calculators → Error Propagation**，或独立运行：

```text
python -m calculators.error_propagation_app
```

它把输入量的标准不确定度（1σ）换算成计算结果的标准不确定度，并显示每个输入的贡献。默认输入相互独立；相关性在 **Advanced settings** 中设置。所有输入和输出都应使用一致的单位；结果单位只是显示标签，不做自动换算。

## 快速流程

1. 从 **Examples** 选择示例，或选择 **Formula / Weighted mean** 模式。
2. 输入公式，例如 `2*P/(pi*w**2)`。
3. 每一行填入变量名、测量值、单位和标准不确定度（1σ）。
4. 默认独立误差；有相关性时在 **Advanced settings** 中填写。
5. 点 **Calculate**。右侧显示结果 ± 总不确定度、各变量贡献和说明。

公式支持 `+ - * / **`（也支持 `^`）、`sqrt`、`exp`、`log`/`ln`、`log10`、`log2`、`sin`/`cos`/`tan`、双曲函数、`abs`（要求输入点不在不可微的 0 点），以及常量 `pi`、`E`、`tau`。`floor`/`ceil` 等不可微函数会被拒绝。每个公式中出现的变量都必须在输入表中有一行；大小写敏感。
幂指数的绝对值上限为 1000，避免误输入导致符号计算长时间无响应。

## 通用公式

独立输入：

\[
u_y^2 \approx \sum_i \left(\frac{\partial f}{\partial x_i}\right)^2 u_{x_i}^2
\]

相关输入（协方差 \(C_{ij}=r_{ij}u_i u_j\)）：

\[
u_y^2 \approx \sum_i \sum_j
\frac{\partial f}{\partial x_i}\frac{\partial f}{\partial x_j} C_{ij}
= \sum_i \left(\frac{\partial f}{\partial x_i}\right)^2 u_i^2
+ 2\sum_{i<j}\frac{\partial f}{\partial x_i}
\frac{\partial f}{\partial x_j} r_{ij}u_i u_j
\]

输出中的贡献表：

- **Var. contribution**：对角线项 \(\left(\partial f/\partial x_i\right)^2u_i^2\)。
- **Diag. u contribution**：该对角线项的平方根。独立误差时，这些项的平方和再开根号才是总不确定度；也就是先把方差贡献相加，再开根号，不能直接相加不确定度。
- **Share**：包含协方差项的完整方差份额 \([\partial f/\partial x_i\,(C\nabla f)_i]/u_y^2\)。有相关性时份额可以为负；所有份额之和为 100%。独立输入时它与对角线份额一致。

这是一阶（线性）近似：适合不确定度较小、函数在输入附近足够平滑的情况。不确定度较大、接近函数奇异点或分布严重非高斯时，需要 Monte Carlo 或更完整的概率模型。

## 激光功率密度示例（Gaussian beam）

对于 Gaussian beam，峰值功率密度为：

\[
I_0=\frac{2P}{\pi w^2}
\]

其中 \(w\) 是强度降至峰值 \(1/e^2\) 时的光束半径。测得：

| 输入 | 测量值 | 标准不确定度 |
|---|---:|---:|
| 功率 \(P\) | 1.00 W | 0.02 W |
| 半径 \(w\) | 1.00 mm = 0.10 cm | 0.05 mm = 0.005 cm |

独立误差时：

\[
\frac{u_I}{I_0}
= \sqrt{\left(\frac{u_P}{P}\right)^2
+ \left(2\frac{u_w}{w}\right)^2}
\approx \sqrt{0.02^2 + (2\times 0.05)^2}
\approx 10.2\%
\]

\[
\boxed{I_0 \approx (63.7 \pm 6.5)\ \mathrm{W/cm^2}}
\]

功率的 2% 不确定度只贡献很小一部分；半径的 5% 经过平方关系变成约 10%，因此结果主要受束径测量影响。**单位要一致**：示例公式使用 cm，所以 \(w\) 填 `0.10`，结果单位为 `W/cm²`；如果直接填 mm，公式数值的单位会变成 W/mm²。

## 重复读数：SD 与均值不确定度

对同一点的 \(N=150\) 个独立、稳定且无明显漂移的功率读数：

- **SD** \(s\)：描述这批评测值本身的分散程度。
- **均值的随机不确定度**：\(s/\sqrt{N}\)。
- **仪器标定/系统不确定度**：不会因为多读几次自动缩小。

计算器接收的是**已经评估好的标准不确定度**。可以把均值的随机部分与标定等系统部分合成后再填入，而不是把 150 个读数本身当成 150 个独立输入（除非确实要单独处理它们的相关结构）。

## 内置示例

- **Gaussian beam power density**：\(2P/(\pi w^2)\)，\(P\) 与 \(w\) 独立。
- **Optical transmission**：\(P_\mathrm{out}/P_\mathrm{in}\)，适合透过率/倍率等比值实验。
- **Magnification**：\(h_\mathrm{image}/h_\mathrm{object}\)。
- **Resistance from V and I**：\(R=V/I\)。
- **Density from mass and volume**：\(\rho=m/V\)。
- **Lorentzian peak area**：\(S=\pi A\gamma\)（\(A\) 为扣背景后的峰高，\(\gamma\) 为 HWHM）。
- **Gaussian peak area (correlated A–σ)**：\(S=\sqrt{2\pi}A\sigma\)，示例中带有 \(r(A,\sigma)=-0.35\)，用来演示如何输入拟合得到的峰高-宽度相关性。
- **Q factor**：\(Q=f_0/\Delta f\)。
- **Lifetime**：\(\tau=1/k\)，适合指数衰减拟合。
- **Weighted mean**：三个重复读数，按 \(1/u_i^2\) 加权。

## Advanced settings：相关性

相关设置是**成对**输入的，每行一对：

```text
r(A, gamma) = -0.3
A, sigma = 0.2
```

也可以写成 `A,gamma = -0.3`。空行和 `#` 后面的内容是注释；留空即默认相互独立。相关系数必须满足 \(-1 \le r \le 1\)，并且所有输入的协方差矩阵必须半正定；例如三个输入不能全部强负相关（这会产生不物理的协方差矩阵）。工具会拒绝不一致的相关设置并说明原因。
一致性检查在无量纲的**相关矩阵**上进行，因此不会因为某个输入使用了更大/更小的单位或不确定度而放过非法相关性；零不确定度的输入不参与这项检查。

如果拟合结果只给出协方差 \(C_{ij}\)，先换算：

\[
r_{ij} = \frac{C_{ij}}{u_i u_j}
\]

同一次峰拟合的 \(A\) 和宽度往往相关，因此**最好同时使用协方差**，而不是只把它们当成独立输入。注意：现在这个计算器需要手动填相关系数；它不会自动读取 Plotter 的拟合结果。

## Weighted mean（加权平均）

默认权重：

\[
w_i=\frac{1/u_i^2}{\sum_j 1/u_j^2},\qquad
\bar x=\sum_i w_i x_i,\qquad
u_{\bar x}=\frac{1}{\sqrt{\sum_i 1/u_i^2}}
\]

当 Advanced settings 中有非零相关时，使用广义最小二乘（GLS）：

\[
w=\frac{C^{-1}\mathbf 1}{\mathbf 1^T C^{-1}\mathbf 1},\qquad
\bar x=w^T x,\qquad
u_{\bar x}=\frac{1}{\sqrt{\mathbf 1^T C^{-1}\mathbf 1}}
\]

并报告

\[
\chi^2=(x-\bar x)^T C^{-1}(x-\bar x),\qquad
\mathrm{dof}=N-1
\]

以及约化 \(\chi^2=\chi^2/\mathrm{dof}\)。加权平均要求每个输入的标准不确定度都为正；零不确定度不能用于加权，否则权重没有定义。强相关时权重可能为负，计算器会提示。

## 峰面积与拟合结果

扣除常量背景后的峰面积：

- Lorentzian：\(S=\pi A\gamma\)
- Gaussian：\(S=\sqrt{2\pi}A\sigma\)

这里 \(A\) 是峰高，宽度使用拟合得到的 \(\gamma\)（HWHM）或 \(\sigma\)（标准差）。把拟合给出的 \(A\)、宽度及其 1σ 误差填入；若拟合提供峰高-宽度协方差或相关系数，在 Advanced settings 中填写 `r(A,gamma)` 或 `r(A,sigma)`，再点 **Calculate**。结果会给出峰面积及总不确定度，并显示哪一个参数贡献最大。

## 适用场景

凡是“把测量值代入公式得到另一个物理量”的实验都可能用到：

| 场景 | 计算示例 | 不确定度来源 |
|---|---|---|
| 电学 | \(R=V/I\) | 电压、电流测量 |
| 力学 | 单摆 \(g=4\pi^2L/T^2\) | 摆长、周期 |
| 材料测量 | \(\rho=m/V\) | 质量、体积或尺寸 |
| 热学 | \(Q=mc(T_2-T_1)\) | 质量、比热、温度 |
| 动力学 | \(\tau=1/k\) | 拟合得到的衰减常数 |
| 共振实验 | \(Q=f_0/\Delta f\) | 共振频率、线宽 |
| 激光 | \(I_0=2P/(\pi w^2)\) | 功率、束径 |
| 光学 | \(T=P_\mathrm{out}/P_\mathrm{in}\)，\(M=h_i/h_o\) | 功率/高度测量 |

## 限制

- 一阶线性近似，不替代完整的 Monte Carlo 分析。
- 单位必须由使用者自己统一；结果单位只是标签，不做自动量纲检查或换算。
- 相关矩阵必须由实际测量/拟合得到，不能随意填写；工具会检查正半定性，但不能验证数据本身是否正确。
- 加权平均要求正的标准不确定度；当输入不独立时使用协方差矩阵的广义形式。
- 目前不自动导入仪器读数或 Plotter 拟合结果，所有值通过表格/公式输入。
