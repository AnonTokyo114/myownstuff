# Error Propagation calculator

Open **Other Calculators → Error Propagation**, or run:

```text
python -m calculators.error_propagation_app
```

The calculator converts the standard uncertainty (1σ) of measured inputs into the standard uncertainty of a calculated result and shows each input's contribution. Inputs are independent by default; pairwise correlations are entered under **Advanced settings**. Use consistent units for all inputs; the optional result unit is a display label, not an automatic unit converter.

## Quick start

1. Pick an example under **Examples**, or choose **Formula / Weighted mean**.
2. Enter a formula such as `2*P/(pi*w**2)`.
3. Fill in each variable's name, value, unit and standard uncertainty (1σ).
4. Leave correlations blank for independent inputs, or fill pairwise `r` values in Advanced settings.
5. Click **Calculate** to see the result ± total uncertainty, contributions and notes.

Formulas accept `+ - * / **` (and `^`), `sqrt`, `exp`, `log`/`ln`, `log10`, `log2`, `sin`/`cos`/`tan`, hyperbolic functions, `abs` (away from its non-differentiable zero point), and constants `pi`, `E`, `tau`. Non-smooth functions such as `floor`/`ceil` are rejected. Every variable in a formula needs a matching row (names are case-sensitive).
Exponents are limited to an absolute value of 1000 to keep accidental inputs from hanging symbolic evaluation.

## Formulas

For independent inputs:

\[
u_y^2 \approx \sum_i \left(\frac{\partial f}{\partial x_i}\right)^2 u_{x_i}^2
\]

For correlated inputs with covariance \(C_{ij}=r_{ij}u_i u_j\):

\[
u_y^2 \approx \sum_i \left(\frac{\partial f}{\partial x_i}\right)^2 u_i^2
+ 2\sum_{i<j}\frac{\partial f}{\partial x_i}
\frac{\partial f}{\partial x_j} r_{ij}u_i u_j
\]

The contributions table shows the diagonal variance contribution, its square root, and the full variance share. With correlations the share includes covariance terms and can be negative; the shares sum to 100%. This is a first-order (linear) approximation for small uncertainties and a smooth function near the inputs.

## Gaussian beam example

For a Gaussian beam the peak intensity is \(I_0=2P/(\pi w^2)\), where \(w\) is the \(1/e^2\) intensity radius.

| Input | Value | Standard uncertainty |
|---|---:|---:|
| Power \(P\) | 1.00 W | 0.02 W |
| Radius \(w\) | 1.00 mm = 0.10 cm | 0.05 mm = 0.005 cm |

With independent inputs, \(u_I/I_0 \approx 10.2\%\), giving **63.7 ± 6.5 W/cm²**. The 2% power uncertainty contributes little; the 5% radius uncertainty becomes about 10% because \(w\) is squared and dominates the result.

## Repeated readings

For 150 independent, stable power readings: the standard deviation \(s\) describes the scatter, the random uncertainty of the mean can be estimated as \(s/\sqrt{N}\), and instrument calibration uncertainty does not shrink with more readings. Enter already-evaluated standard uncertainties in this calculator.

## Examples and correlations

Built-in examples include Gaussian beam power density, transmission, magnification, resistance \(R=V/I\), density \(\rho=m/V\), Lorentzian area \(S=\pi A\gamma\), correlated Gaussian area \(S=\sqrt{2\pi}A\sigma\), \(Q=f_0/\Delta f\), lifetime \(\tau=1/k\), and a three-reading weighted mean.

In **Advanced settings**, enter one pair per line:

```text
r(A, gamma) = -0.3
A, sigma = 0.2
```

Blank means independent. Correlations must lie in \([-1,1]\) and the covariance matrix must be positive semidefinite. Consistency is checked on the dimensionless correlation matrix, so unit/uncertainty scale changes cannot hide an inconsistent setting; zero-uncertainty inputs are excluded from that check. If a fit reports covariance, convert with \(r_{ij}=C_{ij}/(u_i u_j)\). Peak-fit amplitude and width are often correlated; entering that correlation improves the peak-area uncertainty. The calculator does not currently import Plotter fits automatically.

## Weighted mean

For independent inputs, weights are \(w_i\propto 1/u_i^2\). With correlations the calculator uses the generalized least-squares weights \(w=C^{-1}\mathbf 1/(\mathbf 1^T C^{-1}\mathbf 1)\) and reports the mean uncertainty, weights, \(\chi^2\), degrees of freedom and reduced \(\chi^2\). Every uncertainty must be positive.

## Limitations

- First-order propagation only; it does not replace Monte Carlo analysis for large/nonlinear uncertainties.
- Units must be consistent manually.
- Correlations come from the user; the tool checks consistency but cannot validate the measurements.
- Values are entered manually; there is no automatic instrument or Plotter import yet.

See the full [Chinese guide](ERROR_PROPAGATION.md) for the complete explanation and formulas.
