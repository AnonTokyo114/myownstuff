"""Error propagation and weighted-mean calculations.

Pure calculation engine for the standalone Error Propagation calculator:
formula parsing, symbolic sensitivities, covariance-aware uncertainty
propagation and generalized weighted means. No GUI toolkit is imported here.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Iterable, Mapping, Sequence

import numpy as np
import sympy as sp
from sympy.parsing.sympy_parser import (
    convert_xor,
    parse_expr,
    standard_transformations,
)


class ErrorPropagationError(ValueError):
    """Invalid input, formula or covariance for an uncertainty calculation."""


@dataclass(frozen=True)
class InputVariable:
    """One measured quantity and its standard uncertainty (1σ)."""

    name: str
    value: float
    uncertainty: float
    unit: str = ""


@dataclass(frozen=True)
class Contribution:
    """One input's sensitivity and variance contribution."""

    name: str
    value: float
    unit: str
    uncertainty: float
    sensitivity: float
    diagonal_variance: float
    diagonal_uncertainty: float
    full_variance: float
    share: float
    diagonal_share: float


@dataclass(frozen=True)
class PropagationResult:
    """Result of propagating input uncertainties through a formula."""

    formula: str
    value: float
    uncertainty: float
    relative_uncertainty: float | None
    variance: float
    contributions: tuple[Contribution, ...]
    covariance_term: float
    correlations: tuple[tuple[str, str, float], ...]
    notes: tuple[str, ...]


@dataclass(frozen=True)
class WeightedMeanResult:
    """Generalized weighted mean of independent or correlated estimates."""

    value: float
    uncertainty: float
    relative_uncertainty: float | None
    variance: float
    weights: tuple[float, ...]
    contributions: tuple[Contribution, ...]
    chi2: float
    dof: int
    reduced_chi2: float | None
    covariance_term: float
    correlations: tuple[tuple[str, str, float], ...]
    notes: tuple[str, ...]


@dataclass(frozen=True)
class ParsedFormula:
    """A parsed scalar formula and the variable symbols it references."""

    source: str
    expression: sp.Expr
    variables: tuple[str, ...]


@dataclass(frozen=True)
class Example:
    """A built-in calculator example."""

    key: str
    title: str
    mode: str
    formula: str = ""
    variables: tuple[InputVariable, ...] = ()
    correlations: tuple[tuple[str, str, float], ...] = ()
    result_unit: str = ""
    note: str = ""


#: Formula constants and functions. Variable names must not collide with these.
_FUNCTIONS = {
    "sin": sp.sin,
    "cos": sp.cos,
    "tan": sp.tan,
    "asin": sp.asin,
    "acos": sp.acos,
    "atan": sp.atan,
    "sinh": sp.sinh,
    "cosh": sp.cosh,
    "tanh": sp.tanh,
    "exp": sp.exp,
    "log": sp.log,
    "ln": sp.log,
    "log10": lambda x: sp.log(x, 10),
    "log2": lambda x: sp.log(x, 2),
    "sqrt": sp.sqrt,
    "abs": sp.Abs,
    "Abs": sp.Abs,
    "floor": sp.floor,
    "ceil": sp.ceiling,
    "ceiling": sp.ceiling,
}
_CONSTANTS = {"pi": sp.pi, "E": sp.E, "tau": 2 * sp.pi}
_ALLOWED_FUNCTION_NAMES = set(_FUNCTIONS) - {"pi", "E", "tau"}
_IDENTIFIER_NAMES = _ALLOWED_FUNCTION_NAMES | set(_CONSTANTS)

# Minimal global namespace for parse_expr; avoids SymPy exposing names such as
# beta/gamma/Q as built-in objects instead of ordinary variables.
_PARSE_GLOBALS = {
    "Integer": sp.Integer,
    "Float": sp.Float,
    "Rational": sp.Rational,
    "Symbol": sp.Symbol,
    "Function": sp.Function,
    "Lambda": sp.Lambda,
    "factorial": sp.factorial,
    "factorial2": sp.factorial2,
}

_TRANSFORMS = standard_transformations + (convert_xor,)
_TOKEN_RE = re.compile(
    r"(?P<ident>[A-Za-z_]\w*)"
    r"|(?P<number>(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)")
_FUNC_CALL_RE = re.compile(r"([A-Za-z_]\w*)\s*\(")
_CORRELATION_LINE_RE = re.compile(
    r"^\s*(?:r\s*)?[\(\[]?\s*([^,=()\[\]]+?)\s*,\s*"
    r"([^,=()\[\]]+?)\s*[\)\]]?\s*=\s*(.+?)\s*$")


def formula_variable_names(formula: str) -> tuple[str, ...]:
    """Return formula variable names in first-use order.

    Numeric literals (including ``1e-3``), constants and known functions are
    ignored. Unknown function calls are rejected before SymPy sees them.
    """
    text = (formula or "").strip()
    if not text:
        raise ErrorPropagationError("Enter a formula.")

    unsupported = {
        name for name in _FUNC_CALL_RE.findall(text)
        if name not in _ALLOWED_FUNCTION_NAMES
    }
    if unsupported:
        raise ErrorPropagationError(
            "Unsupported function(s): " + ", ".join(sorted(unsupported))
            + ". Supported: " + ", ".join(sorted(_ALLOWED_FUNCTION_NAMES)))

    names: list[str] = []
    for match in _TOKEN_RE.finditer(text):
        name = match.group("ident")
        if name is None:
            continue
        if name in _IDENTIFIER_NAMES:
            continue
        if name not in names:
            names.append(name)
    return tuple(names)


def parse_formula(formula: str, variable_names: Iterable[str] | None = None
                  ) -> ParsedFormula:
    """Safely parse a scalar formula into a SymPy expression."""
    text = (formula or "").strip()
    required = formula_variable_names(text)
    if variable_names is not None:
        provided = {str(name) for name in variable_names}
        missing = [name for name in required if name not in provided]
        if missing:
            raise ErrorPropagationError(
                "Missing input value(s) for: " + ", ".join(missing))

    local: dict[str, object] = {}
    local.update(_FUNCTIONS)
    local.update(_CONSTANTS)
    for name in required:
        local[name] = sp.Symbol(name)
    try:
        expression = parse_expr(
            text, transformations=_TRANSFORMS, local_dict=local,
            global_dict=dict(_PARSE_GLOBALS))
    except Exception as exc:                    # noqa: BLE001
        raise ErrorPropagationError(f"Invalid formula: {exc}") from exc
    if not isinstance(expression, sp.Expr):
        raise ErrorPropagationError("The formula must be a scalar expression.")
    for fn in expression.atoms(sp.Function):
        fn_name = getattr(fn.func, "__name__", str(fn.func))
        if fn_name not in _ALLOWED_FUNCTION_NAMES:
            raise ErrorPropagationError(
                f"Unsupported function: {fn_name}")
    return ParsedFormula(text, expression, required)


def _normalize_variables(variables: Iterable[InputVariable]) -> list[InputVariable]:
    result: list[InputVariable] = []
    seen: set[str] = set()
    for item in variables:
        if isinstance(item, InputVariable):
            raw = item
        elif isinstance(item, (tuple, list)) and len(item) in (3, 4):
            raw = InputVariable(
                str(item[0]),
                item[1],
                item[2],
                str(item[3]) if len(item) == 4 else "",
            )
        else:
            raise ErrorPropagationError(
                "Inputs must be (name, value, uncertainty[, unit]) tuples "
                "or InputVariable objects.")
        name = str(raw.name).strip()
        if not name:
            raise ErrorPropagationError("Every input needs a name.")
        if name in seen:
            raise ErrorPropagationError(f"Duplicate input name: {name}")
        seen.add(name)
        try:
            value = float(raw.value)
            uncertainty = float(raw.uncertainty)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ErrorPropagationError(
                f"Input '{name}' needs finite numeric value and uncertainty."
            ) from exc
        if not math.isfinite(value):
            raise ErrorPropagationError(f"Value of '{name}' is not finite.")
        if not math.isfinite(uncertainty) or uncertainty < 0:
            raise ErrorPropagationError(
                f"Standard uncertainty of '{name}' must be finite and >= 0.")
        result.append(InputVariable(
            name, value, uncertainty, str(raw.unit or "").strip()))
    return result


def _iter_correlation_items(correlations):
    if correlations is None:
        return
    if isinstance(correlations, Mapping):
        for key, value in correlations.items():
            if isinstance(value, Mapping):
                # Nested mapping form: {"A": {"gamma": -0.3}}.
                a = key
                for b, r in value.items():
                    yield a, b, r
                continue
            if isinstance(key, (tuple, list)) and len(key) == 2:
                yield key[0], key[1], value
                continue
            raise ErrorPropagationError(
                "Correlation keys must be (name_a, name_b) pairs.")
        return
    for item in correlations:
        if isinstance(item, (tuple, list)) and len(item) == 3:
            yield item[0], item[1], item[2]
        else:
            raise ErrorPropagationError(
                "Correlation entries must be (name_a, name_b, r) triples.")


def _normalize_correlations(variables: Sequence[InputVariable], correlations
                            ) -> tuple[np.ndarray, tuple[tuple[str, str, float], ...]]:
    n = len(variables)
    names = [var.name for var in variables]
    index = {name: i for i, name in enumerate(names)}
    values = np.array([var.uncertainty for var in variables], dtype=float)
    covariance = np.zeros((n, n), dtype=float)
    np.fill_diagonal(covariance, values * values)

    pair_values: dict[tuple[str, str], float] = {}
    for raw_a, raw_b, raw_r in _iter_correlation_items(correlations):
        a = str(raw_a).strip()
        b = str(raw_b).strip()
        if a not in index or b not in index:
            missing = [name for name in (a, b) if name not in index]
            raise ErrorPropagationError(
                "Correlation refers to unknown input(s): "
                + ", ".join(dict.fromkeys(missing)))
        if a == b:
            raise ErrorPropagationError(
                f"Correlation needs two different inputs, got '{a}' twice.")
        try:
            r = float(raw_r)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ErrorPropagationError(
                f"Correlation r({a},{b}) must be a finite number.") from exc
        if not math.isfinite(r) or abs(r) > 1 + 1e-12:
            raise ErrorPropagationError(
                f"Correlation r({a},{b}) must be in [-1, 1].")
        r = max(-1.0, min(1.0, r))
        key = tuple(sorted((a, b)))
        if key in pair_values and not math.isclose(
                pair_values[key], r, rel_tol=1e-12, abs_tol=1e-12):
            raise ErrorPropagationError(
                f"Conflicting correlations were given for {a} and {b}.")
        pair_values[key] = r

    for (a, b), r in pair_values.items():
        i, j = index[a], index[b]
        covariance[i, j] = covariance[j, i] = r * values[i] * values[j]

    normalized = tuple((a, b, r) for (a, b), r in sorted(pair_values.items()))
    if n:
        try:
            eigenvalues = np.linalg.eigvalsh(covariance)
        except np.linalg.LinAlgError as exc:
            raise ErrorPropagationError(
                "The covariance matrix could not be evaluated.") from exc
        scale = max(float(np.max(np.abs(covariance))), 1e-300)
        if float(eigenvalues.min()) < -1e-10 * scale:
            raise ErrorPropagationError(
                "The correlation settings make the covariance matrix not "
                "positive semidefinite. Check the correlations (for example, "
                "three inputs cannot all be strongly anti-correlated).")
    return covariance, normalized


def _scalar(value, what: str) -> float:
    try:
        arr = np.asarray(value)
        if arr.shape not in ((),):
            raise ErrorPropagationError(
                f"{what} must evaluate to a scalar, got shape {arr.shape}.")
        z = complex(arr)
    except ErrorPropagationError:
        raise
    except Exception as exc:                    # noqa: BLE001
        raise ErrorPropagationError(
            f"{what} did not evaluate to a real scalar: {exc}") from exc
    if not (math.isfinite(z.real) and math.isfinite(z.imag)):
        raise ErrorPropagationError(f"{what} evaluated to a non-finite value.")
    if abs(z.imag) > 1e-9 * max(1.0, abs(z.real)):
        raise ErrorPropagationError(
            f"{what} evaluated to a complex value; this calculator expects "
            "real results.")
    return float(z.real)


def _evaluate(expression: sp.Expr, symbols: Sequence[sp.Symbol],
              values: Mapping[str, float], what: str) -> float:
    try:
        if not symbols:
            raw = complex(expression.evalf())
            return _scalar(raw, what)
        fn = sp.lambdify(list(symbols), expression, modules="numpy")
        args = [values[symbol.name] for symbol in symbols]
        with np.errstate(all="ignore"):
            raw = fn(*args)
        return _scalar(raw, what)
    except ErrorPropagationError:
        raise
    except Exception as exc:                    # noqa: BLE001
        raise ErrorPropagationError(
            f"Could not evaluate {what.lower()}: {exc}") from exc


def _make_contributions(variables: Sequence[InputVariable],
                        gradient: np.ndarray, covariance: np.ndarray,
                        variance: float) -> tuple[tuple[Contribution, ...], float]:
    diagonal = np.maximum(np.asarray(gradient, dtype=float) ** 2
                          * np.diag(covariance), 0.0)
    full = np.asarray(gradient, dtype=float) * (covariance @ gradient)
    diag_unc = np.sqrt(diagonal)
    covariance_term = float(variance - float(np.sum(diagonal)))
    if variance > 0:
        shares = full / variance
        diag_shares = diagonal / variance
    else:
        shares = np.zeros_like(full)
        diag_shares = np.zeros_like(diagonal)
    contributions = tuple(
        Contribution(
            name=var.name, value=var.value, unit=var.unit,
            uncertainty=var.uncertainty,
            sensitivity=float(gradient[i]),
            diagonal_variance=float(diagonal[i]),
            diagonal_uncertainty=float(diag_unc[i]),
            full_variance=float(full[i]),
            share=float(shares[i]),
            diagonal_share=float(diag_shares[i]),
        )
        for i, var in enumerate(variables)
    )
    return contributions, covariance_term


def propagate(formula: str, variables: Iterable[InputVariable],
              correlations=None) -> PropagationResult:
    """Propagate standard uncertainties through a scalar formula.

    ``uncertainties`` is interpreted as a standard uncertainty (1σ). The
    default covariance matrix is diagonal (independent inputs); pass
    ``correlations`` as a mapping {(a, b): r} or triples (a, b, r) to add
    covariance terms 2 r u_a u_b ∂f/∂a ∂f/∂b.
    """
    vars_ = _normalize_variables(variables)
    if not vars_:
        raise ErrorPropagationError("Add at least one input variable.")
    parsed = parse_formula(formula, [var.name for var in vars_])
    names = {var.name for var in vars_}
    missing = [name for name in parsed.variables if name not in names]
    if missing:
        raise ErrorPropagationError(
            "Missing input value(s) for: " + ", ".join(missing))

    values = {var.name: var.value for var in vars_}
    symbols_by_name = {name: sp.Symbol(name) for name in parsed.variables}
    symbols = tuple(symbols_by_name[name] for name in parsed.variables)
    expression = parsed.expression

    value = _evaluate(expression, symbols, values, "The formula")
    covariance, normalized = _normalize_correlations(vars_, correlations)
    gradient = np.zeros(len(vars_), dtype=float)
    for i, var in enumerate(vars_):
        sym = symbols_by_name.get(var.name)
        if sym is None:
            continue
        derivative = sp.diff(expression, sym)
        gradient[i] = _evaluate(
            derivative, symbols, values, f"∂f/∂{var.name}")

    total_variance = float(gradient @ covariance @ gradient)
    scale = max(float(np.max(np.abs(covariance))) if len(vars_) else 0.0, 1e-300)
    if total_variance < -1e-10 * scale:
        raise ErrorPropagationError(
            "The propagated variance is negative; check the correlation "
            "settings and input uncertainties.")
    total_variance = max(total_variance, 0.0)
    uncertainty = math.sqrt(total_variance)
    contributions, covariance_term = _make_contributions(
        vars_, gradient, covariance, total_variance)
    if not normalized:
        covariance_term = 0.0
    notes: list[str] = []
    used = set(parsed.variables)
    unused = [var.name for var in vars_ if var.name not in used]
    if unused:
        notes.append(
            "Not used by the formula (zero contribution): " + ", ".join(unused))
    notes.append("First-order (linear) uncertainty propagation; keep "
                 "uncertainties small relative to the scale of f.")
    return PropagationResult(
        formula=parsed.source,
        value=value,
        uncertainty=uncertainty,
        relative_uncertainty=(uncertainty / abs(value) if value != 0 else None),
        variance=total_variance,
        contributions=contributions,
        covariance_term=covariance_term,
        correlations=normalized,
        notes=tuple(notes),
    )


def weighted_mean(variables: Iterable[InputVariable], correlations=None
                  ) -> WeightedMeanResult:
    """Generalized weighted mean with optional correlated uncertainties.

    The default independent case uses weights ``1/u_i²``. Correlated inputs use
    the GLS weights ``C⁻¹ 1 / (1ᵀ C⁻¹ 1)`` and variance ``1/(1ᵀ C⁻¹ 1)``.
    """
    vars_ = _normalize_variables(variables)
    if not vars_:
        raise ErrorPropagationError("Add at least one measurement.")
    zero = [var.name for var in vars_ if var.uncertainty <= 0]
    if zero:
        raise ErrorPropagationError(
            "Weighted mean requires a positive standard uncertainty for each "
            "measurement (got 0 for: " + ", ".join(zero) + ").")

    covariance, normalized = _normalize_correlations(vars_, correlations)
    try:
        eigenvalues = np.linalg.eigvalsh(covariance)
    except np.linalg.LinAlgError as exc:
        raise ErrorPropagationError(
            "The covariance matrix could not be evaluated.") from exc
    scale = max(float(np.max(np.abs(covariance))), 1e-300)
    if float(eigenvalues.min()) <= 1e-12 * scale:
        raise ErrorPropagationError(
            "The covariance matrix is singular or not positive definite; "
            "check the correlations for the weighted mean.")

    values = np.array([var.value for var in vars_], dtype=float)
    ones = np.ones(len(vars_), dtype=float)
    try:
        raw_weights = np.linalg.solve(covariance, ones)
    except np.linalg.LinAlgError as exc:
        raise ErrorPropagationError(
            "Could not compute weighted-mean weights from the covariance "
            "matrix.") from exc
    denominator = float(ones @ raw_weights)
    if not math.isfinite(denominator) or denominator <= 0:
        raise ErrorPropagationError(
            "Could not compute a stable weighted mean from the covariance "
            "matrix.")
    value = float(raw_weights @ values / denominator)
    weights = raw_weights / denominator
    variance = 1.0 / denominator
    if not math.isfinite(value) or not math.isfinite(variance) or variance < 0:
        raise ErrorPropagationError("Weighted mean evaluated to a non-finite value.")
    uncertainty = math.sqrt(max(variance, 0.0))

    residuals = values - value
    try:
        chi2 = float(residuals @ np.linalg.solve(covariance, residuals))
    except np.linalg.LinAlgError as exc:
        raise ErrorPropagationError(
            "Could not evaluate chi-square for the weighted mean.") from exc
    chi2 = max(chi2, 0.0)
    dof = len(vars_) - 1
    reduced = chi2 / dof if dof > 0 else None
    gradient = weights
    contributions, covariance_term = _make_contributions(
        vars_, gradient, covariance, variance)
    if not normalized:
        covariance_term = 0.0
    notes = ["Weights use each measurement's 1σ standard uncertainty and the "
             "Advanced-settings correlations."]
    if dof > 0:
        notes.append("Reduced χ² > 1 means the scatter exceeds the quoted "
                     "uncertainties; check whether they are realistic.")
    if any(weight < 0 for weight in weights):
        notes.append("Some weights are negative, which can happen with strong "
                     "correlations between measurements.")
    return WeightedMeanResult(
        value=value,
        uncertainty=uncertainty,
        relative_uncertainty=(uncertainty / abs(value) if value != 0 else None),
        variance=variance,
        weights=tuple(float(w) for w in weights),
        contributions=contributions,
        chi2=chi2,
        dof=dof,
        reduced_chi2=reduced,
        covariance_term=covariance_term,
        correlations=normalized,
        notes=tuple(notes),
    )


def parse_correlation_text(text: str) -> dict[tuple[str, str], float]:
    """Parse lines such as ``r(A,gamma) = -0.3`` or ``A, gamma = -0.3``."""
    result: dict[tuple[str, str], float] = {}
    for lineno, raw_line in enumerate((text or "").splitlines(), start=1):
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        match = _CORRELATION_LINE_RE.match(line)
        if not match:
            raise ErrorPropagationError(
                f"Line {lineno}: expected 'r(A,B) = value' or 'A,B = value'.")
        a = match.group(1).strip()
        b = match.group(2).strip()
        if not a or not b:
            raise ErrorPropagationError(
                f"Line {lineno}: both correlation names are required.")
        if a == b:
            raise ErrorPropagationError(
                f"Line {lineno}: correlation needs two different names.")
        try:
            r = float(match.group(3))
        except ValueError as exc:
            raise ErrorPropagationError(
                f"Line {lineno}: correlation must be a finite number.") from exc
        if not math.isfinite(r) or abs(r) > 1 + 1e-12:
            raise ErrorPropagationError(
                f"Line {lineno}: correlation must be in [-1, 1].")
        key = tuple(sorted((a, b)))
        if key in result and not math.isclose(
                result[key], r, rel_tol=1e-12, abs_tol=1e-12):
            raise ErrorPropagationError(
                f"Line {lineno}: conflicting correlation for {a}, {b}.")
        result[key] = max(-1.0, min(1.0, r))
    return result


def format_measurement(value: float, uncertainty: float, unit: str = "",
                       uncertainty_digits: int = 2) -> str:
    """Format a value ± standard uncertainty with uncertainty-driven rounding."""
    if not math.isfinite(value) or not math.isfinite(uncertainty):
        return "not finite"
    uncertainty = abs(float(uncertainty))
    if uncertainty == 0:
        text = f"{float(value):.6g} ± 0"
    else:
        exponent = math.floor(math.log10(uncertainty))
        decimals = max(0, uncertainty_digits - 1 - exponent)
        if decimals <= 8 and abs(value) < 1e7 and (
                value == 0 or abs(value) >= 1e-4):
            text = f"{float(value):.{decimals}f} ± {uncertainty:.{decimals}f}"
        else:
            text = (f"{float(value):.{uncertainty_digits + 2}e} ± "
                    f"{uncertainty:.{uncertainty_digits - 1}e}")
    if unit:
        text += f" {unit}"
    return text


def _example(key: str, title: str, mode: str, formula: str,
             variables: Sequence[InputVariable], *, result_unit: str = "",
             correlations: Sequence[tuple[str, str, float]] = (),
             note: str = "") -> Example:
    return Example(key, title, mode, formula, tuple(variables),
                   tuple(correlations), result_unit, note)


_EXAMPLES_LIST: tuple[Example, ...] = (
    _example(
        "gaussian_beam", "Gaussian beam power density", "formula",
        "2*P/(pi*w**2)",
        [InputVariable("P", 1.00, 0.02, "W"),
         InputVariable("w", 0.10, 0.005, "cm")],
        result_unit="W/cm²",
        note="w is the 1/e² intensity radius: 1.00 ± 0.05 mm = "
             "0.10 ± 0.005 cm. The result is 63.7 ± 6.5 W/cm².",
    ),
    _example(
        "transmission", "Optical transmission", "formula",
        "P_out/P_in",
        [InputVariable("P_out", 0.850, 0.005, "W"),
         InputVariable("P_in", 1.000, 0.010, "W")],
        result_unit="",
        note="T = P_out / P_in; a dimensionless ratio.",
    ),
    _example(
        "magnification", "Magnification", "formula",
        "h_image/h_object",
        [InputVariable("h_image", 12.0, 0.1, "mm"),
         InputVariable("h_object", 3.00, 0.03, "mm")],
        result_unit="×",
        note="Transverse magnification M = h_image / h_object.",
    ),
    _example(
        "resistance", "Resistance from V and I", "formula",
        "V/I",
        [InputVariable("V", 5.00, 0.05, "V"),
         InputVariable("I", 0.200, 0.002, "A")],
        result_unit="Ω",
        note="Ohm's law R = V / I.",
    ),
    _example(
        "density", "Density from mass and volume", "formula",
        "m/V",
        [InputVariable("m", 12.00, 0.05, "g"),
         InputVariable("V", 4.00, 0.05, "cm³")],
        result_unit="g/cm³",
        note="Density ρ = m / V for a uniform sample.",
    ),
    _example(
        "lorentzian_peak_area", "Lorentzian peak area", "formula",
        "pi*A*gamma",
        [InputVariable("A", 5.0, 0.2, "counts"),
         InputVariable("gamma", 0.8, 0.03, "eV")],
        result_unit="counts·eV",
        note="S = π A γ; A is the background-subtracted peak height and "
             "gamma is the HWHM reported by the peak fit.",
    ),
    _example(
        "gaussian_peak_area_correlated",
        "Gaussian peak area (correlated A–σ)", "formula",
        "sqrt(2*pi)*A*sigma",
        [InputVariable("A", 5.0, 0.2, "counts"),
         InputVariable("sigma", 0.8, 0.03, "eV")],
        result_unit="counts·eV",
        correlations=(("A", "sigma", -0.35),),
        note="Example correlation r(A,σ) = -0.35; replace it with the "
             "correlation implied by your fit covariance. S = √(2π) A σ.",
    ),
    _example(
        "q_factor", "Q factor from resonance", "formula",
        "f0/df",
        [InputVariable("f0", 2.000e6, 100.0, "Hz"),
         InputVariable("df", 2.00e4, 20.0, "Hz")],
        result_unit="",
        note="Q = f0 / Δf, where Δf is the resonance linewidth.",
    ),
    _example(
        "lifetime", "Exponential lifetime", "formula",
        "1/k",
        [InputVariable("k", 0.500, 0.010, "1/s")],
        result_unit="s",
        note="τ = 1/k for y ∝ exp(-k t); use the fitted decay constant and "
             "its 1σ uncertainty.",
    ),
    _example(
        "weighted_mean", "Weighted mean of three readings",
        "weighted_mean", "",
        [InputVariable("run1", 1.00, 0.02, "W/cm²"),
         InputVariable("run2", 1.03, 0.02, "W/cm²"),
         InputVariable("run3", 0.98, 0.02, "W/cm²")],
        result_unit="W/cm²",
        note="Weights are 1/u_i² by default; add correlations in Advanced "
             "settings if the readings are not independent.",
    ),
)

EXAMPLES: dict[str, Example] = {example.key: example for example in _EXAMPLES_LIST}


def all_examples() -> list[Example]:
    """Every built-in example in display order."""
    return list(_EXAMPLES_LIST)


__all__ = [
    "Contribution", "ErrorPropagationError", "Example", "EXAMPLES",
    "InputVariable", "ParsedFormula", "PropagationResult", "WeightedMeanResult",
    "all_examples", "format_measurement", "formula_variable_names",
    "parse_correlation_text", "parse_formula", "propagate", "weighted_mean",
]
