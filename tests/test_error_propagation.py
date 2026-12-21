"""Error-propagation calculator: math, correlations, examples and weighted means."""
from __future__ import annotations

import math
import contextlib
import io
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from calculators import error_propagation as ep  # noqa: E402


class FormulaParsingTests(unittest.TestCase):
    def test_variable_discovery_ignores_numbers_functions_and_constants(self):
        self.assertEqual(
            ep.formula_variable_names("2*P/(pi*w**2)"), ("P", "w"))
        self.assertEqual(
            ep.formula_variable_names("sqrt(2*pi)*A*sigma"), ("A", "sigma"))
        self.assertEqual(ep.formula_variable_names("1e-3*x + E"), ("x",))
        self.assertEqual(ep.formula_variable_names("A*gamma"), ("A", "gamma"))

    def test_power_syntax_functions_and_implicit_names(self):
        parsed = ep.parse_formula("2*P/(pi*w^2)")
        self.assertEqual(parsed.variables, ("P", "w"))
        result = ep.propagate(
            "sin(x) + log10(y) + sqrt(z)",
            [ep.InputVariable("x", 0.2, 0.01),
             ep.InputVariable("y", 100.0, 1.0),
             ep.InputVariable("z", 4.0, 0.1)])
        self.assertAlmostEqual(
            result.value,
            math.sin(0.2) + 2.0 + 2.0, places=12)

    def test_unknown_function_or_missing_variable_is_rejected(self):
        with self.assertRaises(ep.ErrorPropagationError):
            ep.formula_variable_names("foo(x)")
        with self.assertRaises(ep.ErrorPropagationError):
            ep.propagate("V/I", [ep.InputVariable("V", 5.0, 0.1)])
        with self.assertRaises(ep.ErrorPropagationError):
            ep.propagate("", [ep.InputVariable("x", 1.0, 0.1)])

    def test_formula_language_rejects_python_constructs_without_side_effects(self):
        # This exact formula printed SIDE_EFFECT_MARKER through the old
        # parse_expr implementation and still returned 1.0 ± 0.1.
        formula = (
            'x + 0*log10(1 + (log10.__globals__["__builtins__"]["print"]'
            '("SIDE_EFFECT_MARKER") or 0))')
        names = ep.formula_variable_names(formula)
        variables = [ep.InputVariable(name, 1.0, 0.1) for name in names]
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            with self.assertRaises(ep.ErrorPropagationError):
                ep.propagate(formula, variables)
        self.assertEqual(stdout.getvalue(), "",
                         "formula parsing must never execute Python code")
        for bad in ("x.__class__", "x[0]", "lambda: x", "(x, y)"):
            with self.subTest(formula=bad):
                with self.assertRaises(ep.ErrorPropagationError):
                    ep.parse_formula(bad, ["x", "y"])

    def test_power_exponent_limit_is_enforced(self):
        ep.parse_formula("2**1000")
        for formula in ("2**1001", "2^1001", "2**(-1001)"):
            with self.subTest(formula=formula):
                with self.assertRaises(ep.ErrorPropagationError):
                    ep.parse_formula(formula)

    def test_abs_supports_real_points_and_rejects_the_kink(self):
        for formula in ("abs(x)", "Abs(x)"):
            for value, derivative in ((2.5, 1.0), (-2.5, -1.0)):
                with self.subTest(formula=formula, value=value):
                    result = ep.propagate(
                        formula, [ep.InputVariable("x", value, 0.01)])
                    self.assertAlmostEqual(result.value, abs(value))
                    self.assertAlmostEqual(result.uncertainty, 0.01)
                    self.assertEqual(result.contributions[0].sensitivity,
                                     derivative)
        with self.assertRaises(ep.ErrorPropagationError):
            ep.propagate("abs(x)", [ep.InputVariable("x", 0.0, 0.01)])
        for formula in ("floor(x)", "ceil(x)"):
            with self.subTest(formula=formula):
                with self.assertRaises(ep.ErrorPropagationError):
                    ep.propagate(
                        formula, [ep.InputVariable("x", 2.5, 0.01)])

    def test_invalid_inputs_are_rejected(self):
        with self.assertRaises(ep.ErrorPropagationError):
            ep.propagate("x", [ep.InputVariable("x", "bad", 0.1)])
        with self.assertRaises(ep.ErrorPropagationError):
            ep.propagate("x", [ep.InputVariable("x", 1.0, -0.1)])
        with self.assertRaises(ep.ErrorPropagationError):
            ep.propagate("x", [ep.InputVariable("x", 1.0, 0.1),
                               ep.InputVariable("x", 2.0, 0.1)])
        with self.assertRaises(ep.ErrorPropagationError):
            ep.propagate("sqrt(x)", [ep.InputVariable("x", -1.0, 0.1)])


class PropagationTests(unittest.TestCase):
    def test_gaussian_beam_power_density(self):
        result = ep.propagate(
            "2*P/(pi*w**2)",
            [ep.InputVariable("P", 1.00, 0.02, "W"),
             ep.InputVariable("w", 0.10, 0.005, "cm")])
        self.assertAlmostEqual(result.value, 2 / (math.pi * 0.01),
                               places=10)
        expected_rel = math.sqrt((0.02 / 1.0) ** 2
                                 + (2 * 0.005 / 0.10) ** 2)
        self.assertAlmostEqual(result.relative_uncertainty, expected_rel,
                               places=12)
        self.assertAlmostEqual(result.uncertainty,
                               result.value * expected_rel, places=10)
        self.assertEqual(result.covariance_term, 0.0)
        self.assertAlmostEqual(sum(c.share for c in result.contributions),
                               1.0, places=12)
        by_name = {c.name: c for c in result.contributions}
        self.assertGreater(by_name["w"].share, 0.9)
        self.assertAlmostEqual(by_name["P"].share,
                               0.0004 / (0.0004 + 0.01), places=12)
        self.assertAlmostEqual(by_name["w"].sensitivity,
                               -4 * 1.0 / (math.pi * 0.10 ** 3), places=8)

    def test_ohms_law_and_unused_inputs(self):
        result = ep.propagate(
            "V/I",
            [ep.InputVariable("V", 5.00, 0.05),
             ep.InputVariable("I", 0.200, 0.002),
             ep.InputVariable("unused", 7.0, 0.5)])
        self.assertAlmostEqual(result.value, 25.0)
        self.assertAlmostEqual(result.uncertainty,
                               25.0 * math.sqrt(0.01 ** 2 + 0.01 ** 2),
                               places=12)
        self.assertEqual(result.covariance_term, 0.0)
        by_name = {c.name: c for c in result.contributions}
        self.assertEqual(by_name["unused"].share, 0.0)
        self.assertIn("unused", " ".join(result.notes))

    def test_nonlinear_derivative_and_zero_uncertainty(self):
        result = ep.propagate("x**2", [ep.InputVariable("x", 3.0, 0.1)])
        self.assertAlmostEqual(result.value, 9.0)
        self.assertEqual(result.contributions[0].sensitivity, 6.0)
        self.assertAlmostEqual(result.uncertainty, 0.6, places=12)
        exact = ep.propagate("2*x", [ep.InputVariable("x", 2.0, 0.0)])
        self.assertEqual(exact.uncertainty, 0.0)
        self.assertEqual(exact.relative_uncertainty, 0.0)

    def test_positive_and_negative_correlations(self):
        variables = [ep.InputVariable("a", 1.0, 1.0),
                     ep.InputVariable("b", 2.0, 1.0)]
        independent = ep.propagate("a+b", variables)
        self.assertAlmostEqual(independent.uncertainty, math.sqrt(2))
        positive = ep.propagate("a+b", variables, {("a", "b"): 0.5})
        self.assertAlmostEqual(positive.uncertainty, math.sqrt(3), places=12)
        self.assertAlmostEqual(positive.covariance_term, 1.0, places=12)
        negative = ep.propagate("a+b", variables, {("a", "b"): -0.5})
        self.assertAlmostEqual(negative.uncertainty, 1.0, places=12)
        self.assertAlmostEqual(sum(c.share for c in negative.contributions),
                               1.0, places=12)
        self.assertAlmostEqual(negative.covariance_term, -1.0, places=12)

    def test_correlation_consistency_is_dimensionless_and_scale_independent(self):
        correlations = {
            ("x", "y"): 0.9, ("x", "z"): 0.9, ("y", "z"): -0.9,
        }
        bad = [ep.InputVariable("x", 2e6, 1e6),
               ep.InputVariable("y", 3.0, 1.0),
               ep.InputVariable("z", 4.0, 1.0)]
        with self.assertRaises(ep.ErrorPropagationError):
            ep.propagate("-1.8e-6*x+y+z", bad, correlations)
        scaled = [ep.InputVariable("x", 2.0, 1.0),
                  ep.InputVariable("y", 3.0, 1.0),
                  ep.InputVariable("z", 4.0, 1.0)]
        with self.assertRaises(ep.ErrorPropagationError):
            ep.propagate("-1.8*x+y+z", scaled, correlations)

        # Large uncertainty spans remain valid when the correlations are valid.
        span = [ep.InputVariable("a", 1.0, 1e6),
                ep.InputVariable("b", 2.0, 1.0)]
        independent = ep.propagate("a+b", span)
        self.assertAlmostEqual(independent.uncertainty,
                               math.hypot(1e6, 1.0), places=3)
        correlated = ep.propagate("a+b", span, {("a", "b"): 0.5})
        expected = math.sqrt(1e12 + 1.0 + 1e6)
        self.assertAlmostEqual(correlated.uncertainty, expected, delta=0.01)

    def test_zero_uncertainty_input_is_ignored_in_correlation_consistency(self):
        variables = [ep.InputVariable("a", 0.0, 0.0),
                     ep.InputVariable("b", 2.0, 1.0)]
        result = ep.propagate("a+b", variables, {("a", "b"): 1.0})
        self.assertAlmostEqual(result.value, 2.0)
        self.assertAlmostEqual(result.uncertainty, 1.0)

    def test_rank_deficient_valid_correlation_exact_cancellation(self):
        correlations = {
            ("x", "y"): 0.4, ("x", "z"): 0.4, ("y", "z"): -0.68,
        }
        variables = [ep.InputVariable(name, 1.0, 1.0)
                     for name in ("x", "y", "z")]
        result = ep.propagate("-.8*x+y+z", variables, correlations)
        self.assertAlmostEqual(result.value, 1.2, places=12)
        self.assertEqual(result.uncertainty, 0.0)

        # The same cancellation with equivalent input/unit scaling.
        scaled = [ep.InputVariable("x", 1e6, 1e6),
                  ep.InputVariable("y", 1.0, 1.0),
                  ep.InputVariable("z", 1.0, 1.0)]
        result = ep.propagate("-.8e-6*x+y+z", scaled, correlations)
        self.assertAlmostEqual(result.value, 1.2, places=12)
        self.assertEqual(result.uncertainty, 0.0)

    def test_correlation_validation(self):
        variables = [ep.InputVariable("a", 1.0, 1.0),
                     ep.InputVariable("b", 2.0, 1.0),
                     ep.InputVariable("c", 3.0, 1.0)]
        with self.assertRaises(ep.ErrorPropagationError):
            ep.propagate("a+b", variables, {("a", "missing"): 0.2})
        with self.assertRaises(ep.ErrorPropagationError):
            ep.propagate("a+b", variables, {("a", "b"): 1.2})
        with self.assertRaises(ep.ErrorPropagationError):
            ep.propagate("a+b+c", variables, {
                ("a", "b"): -0.9, ("a", "c"): -0.9, ("b", "c"): -0.9})
        with self.assertRaises(ep.ErrorPropagationError):
            ep.propagate("a+b", variables, {
                ("a", "b"): 0.2, ("b", "a"): -0.2})

    def test_nested_and_sequence_correlation_inputs(self):
        variables = [ep.InputVariable("a", 1.0, 1.0),
                     ep.InputVariable("b", 2.0, 1.0)]
        nested = ep.propagate("a+b", variables, {"a": {"b": 0.5}})
        triples = ep.propagate("a+b", variables, [("a", "b", 0.5)])
        self.assertAlmostEqual(nested.uncertainty, triples.uncertainty)


class WeightedMeanTests(unittest.TestCase):
    def test_independent_weighted_mean(self):
        result = ep.weighted_mean([
            ep.InputVariable("run1", 10.0, 1.0),
            ep.InputVariable("run2", 12.0, 2.0),
        ])
        self.assertAlmostEqual(result.value, 10.4)
        self.assertAlmostEqual(result.uncertainty, math.sqrt(0.8), places=12)
        self.assertAlmostEqual(result.weights[0], 0.8)
        self.assertAlmostEqual(result.weights[1], 0.2)
        self.assertAlmostEqual(result.chi2, 0.8, places=12)
        self.assertEqual(result.dof, 1)
        self.assertAlmostEqual(result.reduced_chi2, 0.8, places=12)
        self.assertEqual(result.covariance_term, 0.0)
        self.assertAlmostEqual(sum(c.share for c in result.contributions),
                               1.0, places=12)

    def test_correlated_weighted_mean(self):
        result = ep.weighted_mean(
            [ep.InputVariable("a", 10.0, 1.0),
             ep.InputVariable("b", 12.0, 1.0)],
            {("a", "b"): 0.5})
        self.assertAlmostEqual(result.value, 11.0, places=12)
        self.assertAlmostEqual(result.uncertainty, math.sqrt(0.75), places=12)
        self.assertAlmostEqual(result.chi2, 4.0, places=12)
        self.assertAlmostEqual(result.weights[0], 0.5, places=12)
        self.assertAlmostEqual(result.weights[1], 0.5, places=12)

    def test_single_value_and_rejections(self):
        one = ep.weighted_mean([ep.InputVariable("only", 3.0, 0.2)])
        self.assertEqual(one.value, 3.0)
        self.assertEqual(one.dof, 0)
        self.assertIsNone(one.reduced_chi2)
        with self.assertRaises(ep.ErrorPropagationError):
            ep.weighted_mean([ep.InputVariable("x", 1.0, 0.0)])
        with self.assertRaises(ep.ErrorPropagationError):
            ep.weighted_mean(
                [ep.InputVariable("a", 1.0, 1.0),
                 ep.InputVariable("b", 2.0, 1.0)], {("a", "b"): 1.0})

    def test_weighted_mean_handles_large_uncertainty_span(self):
        result = ep.weighted_mean([
            ep.InputVariable("a", 1.0, 1.0),
            ep.InputVariable("b", 2.0, 1e6),
        ])
        self.assertAlmostEqual(result.value, 1.0, places=9)
        self.assertAlmostEqual(result.uncertainty, 1.0, places=9)
        self.assertGreater(result.weights[0], 0.999999)
        self.assertLess(result.weights[1], 1e-9)


class CorrelationTextAndFormattingTests(unittest.TestCase):
    def test_parse_correlation_text(self):
        parsed = ep.parse_correlation_text(
            "# pair correlations\nr(A, gamma) = -0.3\nA,sigma=0.2\n")
        self.assertEqual(parsed[("A", "gamma")], -0.3)
        self.assertEqual(parsed[("A", "sigma")], 0.2)
        with self.assertRaises(ep.ErrorPropagationError):
            ep.parse_correlation_text("not a correlation")
        with self.assertRaises(ep.ErrorPropagationError):
            ep.parse_correlation_text("A,B = 2")
        with self.assertRaises(ep.ErrorPropagationError):
            ep.parse_correlation_text("A,A = 0.2")

    def test_format_measurement_rounds_uncertainty_to_two_digits(self):
        self.assertEqual(
            ep.format_measurement(63.66197723675814, 6.493, "W/cm²"),
            "63.7 ± 6.5 W/cm²")
        self.assertEqual(ep.format_measurement(10.0, 0.0, "x"),
                         "10 ± 0 x")


class ExampleTests(unittest.TestCase):
    def test_required_examples_exist(self):
        keys = {example.key for example in ep.all_examples()}
        for key in ("gaussian_beam", "transmission", "magnification",
                    "resistance", "density", "lorentzian_peak_area",
                    "gaussian_peak_area_correlated", "q_factor", "lifetime",
                    "weighted_mean"):
            self.assertIn(key, keys)

    def test_every_example_calculates(self):
        for example in ep.all_examples():
            with self.subTest(example=example.key):
                if example.mode == "weighted_mean":
                    result = ep.weighted_mean(
                        example.variables, example.correlations)
                    self.assertTrue(math.isfinite(result.uncertainty))
                else:
                    result = ep.propagate(
                        example.formula, example.variables,
                        example.correlations)
                    self.assertTrue(math.isfinite(result.value))
                    self.assertGreaterEqual(result.uncertainty, 0.0)
                self.assertTrue(result.contributions)

    def test_gaussian_beam_example_matches_the_handoff_values(self):
        example = ep.EXAMPLES["gaussian_beam"]
        result = ep.propagate(
            example.formula, example.variables, example.correlations)
        self.assertEqual(
            ep.format_measurement(result.value, result.uncertainty,
                                  example.result_unit),
            "63.7 ± 6.5 W/cm²")

    def test_correlated_peak_area_example_uses_advanced_correlation(self):
        example = ep.EXAMPLES["gaussian_peak_area_correlated"]
        self.assertEqual(example.correlations, (("A", "sigma", -0.35),))
        independent = ep.propagate(example.formula, example.variables)
        correlated = ep.propagate(
            example.formula, example.variables, example.correlations)
        self.assertNotAlmostEqual(independent.uncertainty,
                                  correlated.uncertainty, places=6)
        self.assertLess(correlated.covariance_term, 0.0)


class AppModuleTests(unittest.TestCase):
    def test_app_module_has_main(self):
        from calculators import error_propagation_app as app_module
        self.assertTrue(callable(app_module.main))
        self.assertIn("Gaussian beam", app_module.GUIDE_TEXT)
        self.assertIn("Peak areas", app_module.GUIDE_TEXT)


if __name__ == "__main__":
    unittest.main()
