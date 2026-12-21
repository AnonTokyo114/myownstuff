"""Standalone Error Propagation calculator (Tkinter).

Other Calculators launches this module as its own process.  The window has a
formula/weighted-mean calculator, editable inputs, Advanced-settings
correlations, built-in examples and a concise uncertainty guide.
"""

from __future__ import annotations

import tkinter as tk
from tkinter import messagebox, ttk

from calculators.error_propagation import (
    EXAMPLES,
    ErrorPropagationError,
    InputVariable,
    all_examples,
    format_measurement,
    parse_correlation_text,
    propagate,
    weighted_mean,
)

GUIDE_TEXT = """Error propagation, in one sentence
Convert the standard uncertainties (1σ) of measured inputs into the standard
uncertainty of a calculated result. It says how precisely the result is known,
not how far it is from the true value.

First-order approximation
Independent inputs:  u_y² = Σ (∂f/∂x_i)² u_i²
Correlated inputs:   add 2 Σ (∂f/∂x_i)(∂f/∂x_j) C_ij
The contribution Share column includes covariance terms and can be negative.
The approximation is best when uncertainties are small and f is smooth near the
input values. Use Advanced settings for correlations; leave it blank for
independent inputs.

Gaussian beam example
I0 = 2P/(πw²), where w is the 1/e² intensity radius.
P = 1.00 ± 0.02 W and w = 1.00 ± 0.05 mm = 0.10 ± 0.005 cm give
I0 ≈ 63.7 ± 6.5 W/cm². P has only 2% uncertainty, but the 5% radius
uncertainty contributes about 10% because w is squared. Improving the radius
measurement helps most.

Repeated readings (e.g. 150 power samples)
SD describes the spread of the readings. If readings are independent, stable
and show no obvious drift, the random uncertainty of their mean can be estimated
as s/√N; instrument calibration uncertainty does not shrink with more readings.
Enter already-evaluated standard uncertainties into this calculator.

Peak areas from fits
Lorentzian: S = πAγ       Gaussian: S = √(2π)Aσ
Use the fitted peak height A and width. Fit parameters often correlate; if you
have the covariance, enter r(A,width) = cov/(u_A·u_width) in Advanced settings.

Where it is useful
Resistance R=V/I, density ρ=m/V, transmission T=P_out/P_in, magnification
M=h_i/h_o, Q=f0/Δf, lifetime τ=1/k, weighted means of repeated experiments.
"""


class VariableRow:
    """One editable input row: name, value, unit and standard uncertainty."""

    def __init__(self, app: "App", name: str = "", value: str = "",
                 unit: str = "", uncertainty: str = "") -> None:
        self.app = app
        self.name_var = tk.StringVar(value=name)
        self.value_var = tk.StringVar(value=value)
        self.unit_var = tk.StringVar(value=unit)
        self.unc_var = tk.StringVar(value=uncertainty)
        self.frame = ttk.Frame(app.rows_frame)
        self.entries = (
            ttk.Entry(self.frame, textvariable=self.name_var, width=14),
            ttk.Entry(self.frame, textvariable=self.value_var, width=13),
            ttk.Entry(self.frame, textvariable=self.unit_var, width=10),
            ttk.Entry(self.frame, textvariable=self.unc_var, width=12),
        )
        for column, entry in enumerate(self.entries):
            entry.grid(row=0, column=column, padx=(0, 4), sticky="ew")
        ttk.Button(self.frame, text="✕", width=3,
                   command=lambda: app._remove_row(self)).grid(
                       row=0, column=4, padx=(2, 0))
        for column in range(4):
            self.frame.columnconfigure(column, weight=1)


class App:
    """The standalone Error Propagation calculator window."""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("Error Propagation Calculator")
        self.root.geometry("1180x860")
        self.root.minsize(1000, 720)
        self._rows: list[VariableRow] = []
        self._build()
        self.root.bind("<Return>", lambda _event: self.calculate())
        self._load_example(EXAMPLES["gaussian_beam"])

    # ------------------------------------------------------------------ UI
    def _build(self) -> None:
        header = ttk.Frame(self.root, padding=(12, 10, 12, 4))
        header.pack(fill="x")
        ttk.Label(
            header, text="Error Propagation",
            font=("Segoe UI", 18, "bold")).pack(anchor="w")
        ttk.Label(
            header,
            text=("Propagate standard uncertainties (1σ) through a formula or "
                  "compute a weighted mean. Inputs are independent by default; "
                  "add correlations in Advanced settings."),
            wraplength=1120, justify="left").pack(anchor="w", pady=(2, 0))

        main = ttk.Frame(self.root, padding=(12, 6, 12, 12))
        main.pack(fill="both", expand=True)
        main.columnconfigure(0, weight=0, minsize=500)
        main.columnconfigure(1, weight=1)
        main.rowconfigure(0, weight=1)

        left = ttk.Frame(main)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 10))
        right = ttk.Frame(main)
        right.grid(row=0, column=1, sticky="nsew")

        self._build_examples(left)
        self._build_formula(left)
        self._build_inputs(left)
        self._build_advanced(left)
        self._build_actions(left)
        self._build_results(right)

    def _build_examples(self, parent: ttk.Frame) -> None:
        box = ttk.LabelFrame(parent, text="Examples", padding=8)
        box.pack(fill="x", pady=(0, 8))
        self.example_titles = [ex.title for ex in all_examples()]
        self.example_var = tk.StringVar(value=EXAMPLES["gaussian_beam"].title)
        self.example_box = ttk.Combobox(
            box, textvariable=self.example_var, values=self.example_titles,
            state="readonly")
        self.example_box.grid(row=0, column=0, sticky="ew", padx=(0, 6))
        self.example_box.bind("<<ComboboxSelected>>",
                              lambda _e: self._load_selected_example())
        ttk.Button(box, text="Load example",
                   command=self._load_selected_example).grid(row=0, column=1)
        box.columnconfigure(0, weight=1)
        self.example_note_var = tk.StringVar(value="")
        ttk.Label(box, textvariable=self.example_note_var, wraplength=460,
                  justify="left").grid(
                      row=1, column=0, columnspan=2, sticky="w", pady=(6, 0))

    def _build_formula(self, parent: ttk.Frame) -> None:
        box = ttk.LabelFrame(parent, text="Calculation", padding=8)
        box.pack(fill="x", pady=(0, 8))
        mode_row = ttk.Frame(box)
        mode_row.grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 6))
        self.mode_var = tk.StringVar(value="formula")
        ttk.Radiobutton(mode_row, text="Formula", value="formula",
                        variable=self.mode_var,
                        command=self._on_mode_change).pack(side="left")
        ttk.Radiobutton(mode_row, text="Weighted mean",
                        value="weighted_mean", variable=self.mode_var,
                        command=self._on_mode_change).pack(
                            side="left", padx=(12, 0))

        ttk.Label(box, text="Formula f =").grid(row=1, column=0, sticky="w",
                                                padx=(0, 6))
        self.formula_var = tk.StringVar()
        self.formula_entry = ttk.Entry(box, textvariable=self.formula_var)
        self.formula_entry.grid(row=1, column=1, sticky="ew")
        ttk.Label(box, text="Result unit (optional)").grid(
            row=2, column=0, sticky="w", padx=(0, 6), pady=(5, 0))
        self.unit_var = tk.StringVar()
        ttk.Entry(box, textvariable=self.unit_var).grid(
            row=2, column=1, sticky="ew", pady=(5, 0))
        self.mode_hint_var = tk.StringVar()
        ttk.Label(box, textvariable=self.mode_hint_var, wraplength=460,
                  justify="left").grid(
                      row=3, column=0, columnspan=2, sticky="w", pady=(6, 0))
        box.columnconfigure(1, weight=1)

    def _build_inputs(self, parent: ttk.Frame) -> None:
        box = ttk.LabelFrame(
            parent,
            text="Inputs — measured value and standard uncertainty (1σ)",
            padding=8)
        box.pack(fill="x", pady=(0, 8))
        header = ttk.Frame(box)
        header.pack(fill="x", pady=(0, 4))
        for text, width in (("Name", 14), ("Value", 13), ("Unit", 10),
                            ("u (1σ)", 12)):
            ttk.Label(header, text=text, width=width).pack(
                side="left", padx=(0, 4))
        self.rows_frame = ttk.Frame(box)
        self.rows_frame.pack(fill="x")
        ttk.Button(box, text="+ Add input",
                   command=self._add_row).pack(anchor="w", pady=(6, 0))

    def _build_advanced(self, parent: ttk.Frame) -> None:
        box = ttk.LabelFrame(parent, text="Advanced settings — correlations",
                             padding=8)
        box.pack(fill="x", pady=(0, 8))
        ttk.Label(
            box,
            text=("Independent inputs: leave blank (default). One pair per "
                  "line: r(A,gamma) = -0.3 or A,gamma = 0.3. "
                  "Correlation coefficient r = cov/(u_A·u_B), in [-1, 1]."),
            wraplength=460, justify="left").pack(anchor="w")
        text_frame = ttk.Frame(box)
        text_frame.pack(fill="x", pady=(4, 0))
        self.corr_text = tk.Text(text_frame, height=4, wrap="word",
                                 font=("Consolas", 9))
        scroll = ttk.Scrollbar(text_frame, orient="vertical",
                               command=self.corr_text.yview)
        self.corr_text.configure(yscrollcommand=scroll.set)
        self.corr_text.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")

    def _build_actions(self, parent: ttk.Frame) -> None:
        row = ttk.Frame(parent)
        row.pack(fill="x")
        self.calc_btn = ttk.Button(row, text="Calculate",
                                   command=self.calculate)
        self.calc_btn.pack(side="left", fill="x", expand=True)
        ttk.Button(row, text="Clear", command=self.clear).pack(
            side="left", padx=(6, 0))

    def _build_results(self, parent: ttk.Frame) -> None:
        result_box = ttk.LabelFrame(parent, text="Result", padding=8)
        result_box.pack(fill="x", pady=(0, 8))
        self.result_var = tk.StringVar(value="—")
        ttk.Label(
            result_box, textvariable=self.result_var,
            font=("Segoe UI", 21, "bold"), wraplength=620).pack(anchor="w")
        ttk.Label(
            result_box,
            text="Value ± standard uncertainty (1σ)").pack(
                anchor="w", pady=(0, 4))
        details_frame = ttk.Frame(result_box)
        details_frame.pack(fill="both", expand=True)
        self.details_text = tk.Text(
            details_frame, height=8, wrap="word", font=("Consolas", 9))
        details_scroll = ttk.Scrollbar(
            details_frame, orient="vertical", command=self.details_text.yview)
        self.details_text.configure(yscrollcommand=details_scroll.set)
        self.details_text.pack(side="left", fill="both", expand=True)
        details_scroll.pack(side="right", fill="y")

        contrib_box = ttk.LabelFrame(parent, text="Contributions", padding=8)
        contrib_box.pack(fill="x", pady=(0, 8))
        columns = ("name", "value", "unc", "unit", "sens", "var",
                   "ucontrib", "share")
        self.contrib_tree = ttk.Treeview(
            contrib_box, columns=columns, show="headings", height=7)
        headings = (
            ("name", "Variable", 100),
            ("value", "Value", 90),
            ("unc", "u (1σ)", 90),
            ("unit", "Unit", 70),
            ("sens", "∂f/∂x", 110),
            ("var", "Var. contribution", 125),
            ("ucontrib", "Diag. u contribution", 130),
            ("share", "Share", 80),
        )
        for key, text, width in headings:
            self.contrib_tree.heading(key, text=text)
            self.contrib_tree.column(
                key, width=width, minwidth=60, anchor="e" if key != "name"
                and key != "unit" else "w")
        xscroll = ttk.Scrollbar(
            contrib_box, orient="horizontal",
            command=self.contrib_tree.xview)
        self.contrib_tree.configure(xscrollcommand=xscroll.set)
        self.contrib_tree.pack(fill="x", expand=True)
        xscroll.pack(fill="x")

        guide_box = ttk.LabelFrame(parent, text="Guide", padding=8)
        guide_box.pack(fill="both", expand=True)
        guide_frame = ttk.Frame(guide_box)
        guide_frame.pack(fill="both", expand=True)
        self.guide_text = tk.Text(
            guide_frame, wrap="word", height=12, font=("Segoe UI", 9))
        guide_scroll = ttk.Scrollbar(
            guide_frame, orient="vertical", command=self.guide_text.yview)
        self.guide_text.configure(yscrollcommand=guide_scroll.set)
        self.guide_text.insert("1.0", GUIDE_TEXT)
        self.guide_text.configure(state="disabled")
        self.guide_text.pack(side="left", fill="both", expand=True)
        guide_scroll.pack(side="right", fill="y")

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _set_text(widget: tk.Text, content: str) -> None:
        widget.configure(state="normal")
        widget.delete("1.0", "end")
        widget.insert("1.0", content)
        widget.configure(state="disabled")

    def _on_mode_change(self) -> None:
        weighted = self.mode_var.get() == "weighted_mean"
        self.formula_entry.configure(state="disabled" if weighted else "normal")
        if weighted:
            self.mode_hint_var.set(
                "Weighted mean uses each row's value and standard uncertainty; "
                "correlations are optional. Positive uncertainties are required.")
        else:
            self.mode_hint_var.set(
                "Formula syntax: 2*P/(pi*w**2), sqrt, log, exp, sin, ...; "
                "use ^ or ** for powers. Every variable needs a matching row.")

    def _add_row(self, variable: InputVariable | None = None) -> VariableRow:
        if variable is None:
            row = VariableRow(self)
        else:
            row = VariableRow(
                self, variable.name, f"{variable.value:g}",
                variable.unit, f"{variable.uncertainty:g}")
        self._rows.append(row)
        self._relayout_rows()
        return row

    def _remove_row(self, row: VariableRow) -> None:
        if row not in self._rows:
            return
        self._rows.remove(row)
        row.frame.destroy()
        self._relayout_rows()

    def _relayout_rows(self) -> None:
        for index, row in enumerate(self._rows):
            row.frame.grid(row=index, column=0, sticky="ew", pady=2)
        self.rows_frame.columnconfigure(0, weight=1)

    def _clear_rows(self) -> None:
        for row in self._rows:
            row.frame.destroy()
        self._rows.clear()

    def _read_variables(self) -> list[InputVariable]:
        variables: list[InputVariable] = []
        for index, row in enumerate(self._rows, start=1):
            name = row.name_var.get().strip()
            value_text = row.value_var.get().strip()
            unit = row.unit_var.get().strip()
            unc_text = row.unc_var.get().strip()
            if not (name or value_text or unit or unc_text):
                continue
            if not name:
                raise ErrorPropagationError(
                    f"Row {index}: every input needs a name.")
            try:
                value = float(value_text)
            except ValueError as exc:
                raise ErrorPropagationError(
                    f"Row {index} ({name}): value must be a finite number."
                ) from exc
            try:
                uncertainty = float(unc_text)
            except ValueError as exc:
                raise ErrorPropagationError(
                    f"Row {index} ({name}): standard uncertainty must be a "
                    "finite number.") from exc
            variables.append(InputVariable(name, value, uncertainty, unit))
        if not variables:
            raise ErrorPropagationError("Add at least one input.")
        return variables

    def _example_lines(self, example) -> str:
        return "".join(f"r({a},{b}) = {r:g}\n"
                       for a, b, r in example.correlations)

    # ------------------------------------------------------------------ actions
    def _load_selected_example(self) -> None:
        title = self.example_var.get()
        example = next((ex for ex in all_examples() if ex.title == title), None)
        if example is not None:
            self._load_example(example)

    def _load_example(self, example) -> None:
        self.example_var.set(example.title)
        self.mode_var.set(example.mode)
        self.formula_var.set(example.formula)
        self.unit_var.set(example.result_unit)
        self._on_mode_change()
        self._clear_rows()
        for variable in example.variables:
            self._add_row(variable)
        self.corr_text.delete("1.0", "end")
        self.corr_text.insert("1.0", self._example_lines(example))
        self.example_note_var.set(example.note)
        self.calculate()

    def calculate(self) -> None:
        try:
            variables = self._read_variables()
            correlations = parse_correlation_text(
                self.corr_text.get("1.0", "end"))
            mode = self.mode_var.get()
            if mode == "weighted_mean":
                result = weighted_mean(variables, correlations)
                result_unit = self.unit_var.get().strip()
                if not result_unit:
                    units = {var.unit for var in variables if var.unit}
                    if len(units) == 1:
                        result_unit = next(iter(units))
            else:
                result = propagate(
                    self.formula_var.get().strip(), variables, correlations)
                result_unit = self.unit_var.get().strip()
        except (ErrorPropagationError, ValueError) as exc:
            messagebox.showerror("Error propagation", str(exc), parent=self.root)
            return
        except Exception as exc:                    # noqa: BLE001
            messagebox.showerror(
                "Error propagation", f"Unexpected calculation error:\n{exc}",
                parent=self.root)
            return
        self._show_result(result, result_unit, mode)

    def _show_result(self, result, unit: str, mode: str) -> None:
        self.result_var.set(format_measurement(
            result.value, result.uncertainty, unit))
        if mode == "weighted_mean":
            self.contrib_tree.heading("sens", text="Weight")
            lines = [
                "Mode: Generalized weighted mean",
                f"Value: {result.value:.10g}",
                f"Standard uncertainty (1σ): {result.uncertainty:.10g}",
                "Relative uncertainty: " + (
                    f"{100 * result.relative_uncertainty:.3f}%"
                    if result.relative_uncertainty is not None else "undefined"),
                f"Variance: {result.variance:.10g}",
                f"χ² = {result.chi2:.6g}   dof = {result.dof}",
                "Reduced χ²: " + (
                    f"{result.reduced_chi2:.6g}"
                    if result.reduced_chi2 is not None else "undefined"),
                "Weights: " + ", ".join(
                    f"{c.name}={w:.6g}"
                    for c, w in zip(result.contributions, result.weights)),
                f"Covariance term: {result.covariance_term:.6g}",
            ]
        else:
            self.contrib_tree.heading("sens", text="∂f/∂x")
            lines = [
                f"Formula: {result.formula}",
                f"Value: {result.value:.10g}",
                f"Standard uncertainty (1σ): {result.uncertainty:.10g}",
                "Relative uncertainty: " + (
                    f"{100 * result.relative_uncertainty:.3f}%"
                    if result.relative_uncertainty is not None else "undefined"),
                f"Variance: {result.variance:.10g}",
                f"Covariance term: {result.covariance_term:.6g}",
            ]
            if result.correlations:
                lines.append("Correlations: " + ", ".join(
                    f"r({a},{b})={r:g}" for a, b, r in result.correlations))
            else:
                lines.append("Correlations: none (inputs independent)")
            if unit:
                lines.append(f"Result unit: {unit}")
        if result.contributions and result.variance > 0:
            top = max(result.contributions,
                      key=lambda c: c.diagonal_variance)
            lines.append(
                f"Largest diagonal variance contribution: {top.name} "
                f"({100 * top.diagonal_share:.1f}% of variance)")
        lines.append("")
        lines.append("Contributions: Var. contribution is the diagonal "
                     "(∂f/∂x)²u²; Share includes covariance terms and can be "
                     "negative; Diagonal u is sqrt(diagonal variance); "
                     "independent contributions combine in quadrature.")
        lines.extend(result.notes)
        self._set_text(self.details_text, "\n".join(lines))

        for item in self.contrib_tree.get_children():
            self.contrib_tree.delete(item)
        for c in result.contributions:
            self.contrib_tree.insert("", "end", values=(
                c.name,
                f"{c.value:.6g}",
                f"{c.uncertainty:.6g}",
                c.unit,
                f"{c.sensitivity:.6g}",
                f"{c.diagonal_variance:.6g}",
                f"{c.diagonal_uncertainty:.6g}",
                f"{100 * c.share:.2f}%",
            ))

    def clear(self) -> None:
        self._clear_rows()
        self._add_row()
        self.formula_var.set("")
        self.unit_var.set("")
        self.corr_text.delete("1.0", "end")
        self.result_var.set("—")
        self._set_text(self.details_text, "")
        for item in self.contrib_tree.get_children():
            self.contrib_tree.delete(item)
        self.example_note_var.set("")


def main() -> None:
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
