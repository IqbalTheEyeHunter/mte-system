"""Problem declarations for the MTE app: presets, a safe formula parser and code generators.

A problem is declared as text (formula, ranges, monotone variable, direction, assumptions).
The formula is parsed with `ast` against a whitelist and never evaluated with eval/exec.
From the parsed declaration we generate Octave/MATLAB, Python and Lean code.
"""
from __future__ import annotations

import ast
import itertools
import keyword
import re
from dataclasses import dataclass, field
from fractions import Fraction

FUNCTIONS = ("sin", "cos", "tan", "exp", "log", "sqrt", "abs")
# Names that would clash with generated Python/Octave/Lean code.
RESERVED_NAMES = {
    "np", "pi", "e", "i", "j", "hm", "hall", "hcx", "by", "at", "fun", "have", "let", "in", "do",
    "then", "else", "if", "match", "with", "from", "show", "this", "end", "open", "example",
    "theorem", "lemma", "def", "where", "calc", "Type", "Prop", "Sort", "instance", "structure",
    "class", "namespace", "section", "variable", "universe", "import", "for", "function", "sorry",
}
SEARCH_VALUES = (0, 1, -1, 2, -2, 3, -3)
MAX_SEARCH_VARS = 6


class FormulaError(ValueError):
    """The declaration is invalid; the message is shown to the user."""


class NotRational(ValueError):
    """The formula uses something other than + - * / and natural-number powers."""


@dataclass
class Assumption:
    text: str
    node: ast.Compare


@dataclass
class Problem:
    key: str
    title: str
    result: str
    formula: str
    expr: ast.AST
    ranges: dict[str, tuple[float, float]]
    mono: str
    direction: str
    assumptions: list[Assumption] = field(default_factory=list)

    @property
    def others(self) -> list[str]:
        return [v for v in self.ranges if v != self.mono]

    @property
    def is_rational(self) -> bool:
        try:
            emit(self.expr, "lean")
            return True
        except NotRational:
            return False


# ---------------------------------------------------------------- parsing

_BINOPS = (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Pow)
_CMP = {ast.Lt: "<", ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">="}


def _check_node(node: ast.AST) -> None:
    if isinstance(node, ast.BinOp):
        if not isinstance(node.op, _BINOPS):
            raise FormulaError(f"Operator not allowed: {type(node.op).__name__}. Use + - * / ^ only.")
        _check_node(node.left)
        _check_node(node.right)
    elif isinstance(node, ast.UnaryOp):
        if not isinstance(node.op, (ast.USub, ast.UAdd)):
            raise FormulaError(f"Operator not allowed: {type(node.op).__name__}.")
        _check_node(node.operand)
    elif isinstance(node, ast.Constant):
        if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
            raise FormulaError(f"Only numbers are allowed as constants, not {node.value!r}.")
    elif isinstance(node, ast.Name):
        if node.id not in FUNCTIONS:
            _check_name(node.id)
        else:
            raise FormulaError(f"'{node.id}' is a function; call it like {node.id}(x).")
    elif isinstance(node, ast.Call):
        if not isinstance(node.func, ast.Name) or node.func.id not in FUNCTIONS:
            name = node.func.id if isinstance(node.func, ast.Name) else ast.unparse(node.func)
            raise FormulaError(f"Function not allowed: {name}. Allowed: {', '.join(FUNCTIONS)}.")
        if len(node.args) != 1 or node.keywords:
            raise FormulaError(f"{node.func.id}() takes exactly one argument.")
        _check_node(node.args[0])
    elif isinstance(node, ast.Attribute):
        raise FormulaError("Attribute access (a.b) is not allowed.")
    else:
        raise FormulaError(f"Not allowed in a formula: {type(node).__name__}.")


def _check_name(name: str) -> None:
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", name):
        raise FormulaError(f"Invalid variable name: {name!r}.")
    if name in RESERVED_NAMES or keyword.iskeyword(name) or re.fullmatch(r"h\d+[ab]?|mte_\w*", name):
        raise FormulaError(f"Variable name {name!r} is reserved; please rename it.")


def _parse(text: str, mode_desc: str) -> ast.AST:
    cleaned = text.strip().replace("^", "**").replace("≤", "<=").replace("≥", ">=").replace("·", "*")
    if not cleaned:
        raise FormulaError(f"The {mode_desc} is empty.")
    try:
        return ast.parse(cleaned, mode="eval").body
    except SyntaxError as exc:
        raise FormulaError(f"Could not read the {mode_desc} {text.strip()!r}: {exc.msg}.") from None


def parse_expression(text: str) -> ast.AST:
    node = _parse(text, "expression")
    _check_node(node)
    return node


_LHS = re.compile(r"([A-Za-z][A-Za-z0-9_]*)(?:\s*(?:\^|\*\*)\s*([1-9][0-9]*))?")


def parse_formula(text: str) -> tuple[str, ast.AST]:
    """Parse `result = expression` or `result^n = expression` (e.g. c^2 = a^2 + b^2).

    Returns (result label such as 'sigma' or 'c^2', validated expression AST). With `c^2` on the left,
    the app studies the quantity c^2 itself, which keeps the problem polynomial for Lean.
    """
    if text.count("=") != 1:
        raise FormulaError("Write the formula as `result = expression`, e.g. `sigma = M*c/I` or `c^2 = a^2 + b^2`.")
    lhs, rhs = (part.strip() for part in text.split("="))
    m = _LHS.fullmatch(lhs)
    if not m:
        raise FormulaError(
            f"The left side must be a name or a name with a whole-number power (like `c` or `c^2`), not {lhs!r}."
        )
    _check_name(m.group(1))
    label = m.group(1) if m.group(2) in (None, "1") else f"{m.group(1)}^{m.group(2)}"
    return label, parse_expression(rhs)


def result_base(label: str) -> str:
    return label.split("^")[0]


def result_var(label: str) -> str:
    """A code-safe variable name for a result label: 'c^2' -> 'c_pow2'."""
    return label.replace("^", "_pow")


def parse_assumption(text: str) -> Assumption:
    node = _parse(text, "assumption")
    if not isinstance(node, ast.Compare) or len(node.ops) != 1 or type(node.ops[0]) not in _CMP:
        raise FormulaError(f"Assumption {text.strip()!r} must look like `0 <= c` or `0 < I`.")
    _check_node(node.left)
    _check_node(node.comparators[0])
    return Assumption(text=f"{emit(node.left, 'python')} {_CMP[type(node.ops[0])]} {emit(node.comparators[0], 'python')}", node=node)


def parse_ranges(text: str) -> dict[str, tuple[float, float]]:
    ranges: dict[str, tuple[float, float]] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        m = re.fullmatch(r"([A-Za-z][A-Za-z0-9_]*)\s*:\s*(\S+?)\s*\.\.\s*(\S+)", line)
        if not m:
            raise FormulaError(f"Range line {line!r} must look like `M: 0..2000`.")
        name = m.group(1)
        _check_name(name)
        try:
            lo, hi = float(m.group(2)), float(m.group(3))
        except ValueError:
            raise FormulaError(f"Range line {line!r} has a value that is not a number.") from None
        if not lo < hi:
            raise FormulaError(f"Range for {name} needs low < high, got {lo}..{hi}.")
        ranges[name] = (lo, hi)
    return ranges


def names_in(node: ast.AST) -> set[str]:
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name) and n.id not in FUNCTIONS}


def build_problem(formula: str, ranges_text: str, mono: str, direction: str, assumptions_text: str,
                  key: str = "custom", title: str = "My own problem") -> Problem:
    result, expr = parse_formula(formula)
    ranges = parse_ranges(ranges_text)
    used = names_in(expr)
    mono = mono.strip()
    missing = sorted(used - set(ranges))
    if missing:
        raise FormulaError(f"Please give a range for: {', '.join(missing)}.")
    extra = sorted(set(ranges) - used)
    if extra:
        raise FormulaError(f"Range given for a name that is not in the formula: {', '.join(extra)}.")
    if result_base(result) in ranges or result_var(result) in ranges:
        raise FormulaError(f"The result name {result_base(result)!r} is also used as a variable.")
    if mono not in used:
        raise FormulaError(f"The monotone variable {mono!r} does not appear in the formula.")
    if direction not in ("increasing", "decreasing"):
        raise FormulaError("Direction must be 'increasing' or 'decreasing'.")
    for suffix in ("1", "2"):
        if mono + suffix in ranges:
            raise FormulaError(f"Name {mono + suffix!r} clashes with the generated names for {mono}.")
    assumptions = [parse_assumption(line) for line in assumptions_text.splitlines() if line.strip()]
    for a in assumptions:
        unknown = sorted(names_in(a.node) - set(ranges))
        if unknown:
            raise FormulaError(f"Assumption {a.text!r} uses unknown names: {', '.join(unknown)}.")
    # Keep variable order: monotone variable first, then the formula's other variables.
    ordered = {mono: ranges[mono], **{k: v for k, v in ranges.items() if k != mono}}
    return Problem(key, title, result, formula.strip(), expr, ordered, mono, direction, assumptions)


# ---------------------------------------------------------------- emitting

def _number(value: int | float) -> str:
    return str(value) if isinstance(value, int) else repr(float(value))


def emit(node: ast.AST, target: str, names: dict[str, str] | None = None) -> str:
    """Emit an expression for target 'python' (numpy), 'octave' (vectorised) or 'lean'."""
    names = names or {}

    def sub(child: ast.AST) -> str:
        text = emit(child, target, names)
        return f"({text})" if isinstance(child, (ast.BinOp, ast.UnaryOp)) else text

    if isinstance(node, ast.Constant):
        return _number(node.value)
    if isinstance(node, ast.Name):
        return names.get(node.id, node.id)
    if isinstance(node, ast.UnaryOp):
        return ("-" if isinstance(node.op, ast.USub) else "") + sub(node.operand)
    if isinstance(node, ast.BinOp):
        if isinstance(node.op, ast.Pow) and target == "lean":
            exp = node.right
            if not (isinstance(exp, ast.Constant) and isinstance(exp.value, int) and exp.value >= 0):
                raise NotRational("Lean output needs natural-number powers such as x^2.")
        ops = {
            "python": {ast.Add: "+", ast.Sub: "-", ast.Mult: "*", ast.Div: "/", ast.Pow: "**"},
            "octave": {ast.Add: "+", ast.Sub: "-", ast.Mult: ".*", ast.Div: "./", ast.Pow: ".^"},
            "lean": {ast.Add: "+", ast.Sub: "-", ast.Mult: "*", ast.Div: "/", ast.Pow: "^"},
        }[target]
        return f"{sub(node.left)} {ops[type(node.op)]} {sub(node.right)}"
    if isinstance(node, ast.Call):
        if target == "lean":
            raise NotRational(f"{node.func.id}() is not polynomial/rational.")
        prefix = "np." if target == "python" else ""
        if target == "python" and node.func.id == "abs":
            prefix = "np."
        return f"{prefix}{node.func.id}({emit(node.args[0], target, names)})"
    raise NotRational(f"Cannot emit {type(node).__name__}")


def eval_exact(node: ast.AST, env: dict[str, Fraction]) -> Fraction:
    """Exact rational evaluation (same arithmetic as Lean's norm_num). Raises ZeroDivisionError/NotRational."""
    if isinstance(node, ast.Constant):
        return Fraction(repr(node.value)) if isinstance(node.value, float) else Fraction(node.value)
    if isinstance(node, ast.Name):
        return env[node.id]
    if isinstance(node, ast.UnaryOp):
        v = eval_exact(node.operand, env)
        return -v if isinstance(node.op, ast.USub) else v
    if isinstance(node, ast.BinOp):
        a, b = eval_exact(node.left, env), eval_exact(node.right, env)
        if isinstance(node.op, ast.Add):
            return a + b
        if isinstance(node.op, ast.Sub):
            return a - b
        if isinstance(node.op, ast.Mult):
            return a * b
        if isinstance(node.op, ast.Div):
            return a / b
        if b.denominator == 1 and b >= 0:
            return a ** int(b)
        raise NotRational("non-natural power")
    if isinstance(node, ast.Compare):
        a, b = eval_exact(node.left, env), eval_exact(node.comparators[0], env)
        op = type(node.ops[0])
        return Fraction(int({ast.Lt: a < b, ast.LtE: a <= b, ast.Gt: a > b, ast.GtE: a >= b}[op]))
    raise NotRational(type(node).__name__)


# ---------------------------------------------------------------- code generators

def conjecture_text(p: Problem) -> str:
    word = "non-decreasing" if p.direction == "increasing" else "non-increasing"
    rel = "≤" if p.direction == "increasing" else "≥"
    assumptions = ", ".join(a.text for a in p.assumptions) or "no extra assumptions"
    ranges = ", ".join(f"{k} in [{lo:g}, {hi:g}]" for k, (lo, hi) in p.ranges.items())
    return (
        f"{p.title}: {p.formula}. Conjecture: {p.result} is {word} in {p.mono} "
        f"(if {p.mono}1 ≤ {p.mono}2 then {p.result}({p.mono}1) {rel} {p.result}({p.mono}2)), "
        f"assuming {assumptions}. Sampled ranges for the data checks: {ranges}."
        + (f" (For {result_base(p.result)} ≥ 0, {result_base(p.result)} itself is {word} exactly when {p.result} is.)"
           if "^" in p.result else "")
    )


def _contexts(p: Problem, n: int = 3) -> list[dict[str, float]]:
    """n context points for the non-monotone variables, at 25%, 50%, 75% of each range."""
    out = []
    for r in range(1, n + 1):
        out.append({v: lo + r * (hi - lo) / (n + 1) for v, (lo, hi) in p.ranges.items() if v != p.mono})
    return out


def octave_code(p: Problem) -> str:
    lo, hi = p.ranges[p.mono]
    out_png = f"{p.key}_observe.png"
    expr = emit(p.expr, "octave")
    contexts = _contexts(p) if p.others else [{}]
    ctx_rows = "; ".join(", ".join(f"{c[v]:.6g}" for v in p.others) for c in contexts) if p.others else "0"
    labels = ", ".join(
        "'" + (", ".join(f"{v}={c[v]:.3g}" for v in p.others) or p.result) + "'" for c in contexts
    )
    assign = "\n".join(f"  {v} = mte_ctx(mte_r, {i + 1});" for i, v in enumerate(p.others))
    title = p.formula.replace("'", "''")
    return f"""% Generated by the MTE app for: {p.formula}
% Observe: plot {p.result} against {p.mono} at {len(contexts)} context value(s).
{p.mono} = linspace({lo:.6g}, {hi:.6g}, 200);
mte_ctx = [{ctx_rows}];
mte_labels = {{{labels}}};
figure; hold on;  % octave-cli's fltk toolkit can only print visible figures
for mte_r = 1:size(mte_ctx, 1)
{assign}
  {result_var(p.result)} = {expr} + zeros(size({p.mono}));
  plot({p.mono}, {result_var(p.result)}, 'LineWidth', 2);
end
xlabel('{p.mono}');
ylabel('{p.result}');
title('{title}');
grid on;
legend(mte_labels, 'Location', 'northwest');
print(gcf, fullfile('outputs', '{out_png}'), '-dpng');
disp('Saved outputs/{out_png}');
""".replace("\n\n  ", "\n  ")


def python_code(p: Problem) -> str:
    ranges = "{" + ", ".join(f"{k!r}: ({lo!r}, {hi!r})" for k, (lo, hi) in p.ranges.items()) + "}"
    args = ", ".join(p.ranges)
    expr = emit(p.expr, "python")
    return f'''# Generated by the MTE app for: {p.formula}
# Synthetic data from the declared formula: this is NOT an experiment,
# and finite checks on a fitted model are NOT a proof.
import os
import numpy as np
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from sklearn.metrics import mean_absolute_error, mean_squared_error, r2_score
from sklearn.model_selection import train_test_split
from sklearn.neural_network import MLPRegressor
from sklearn.preprocessing import StandardScaler

RANGES = {ranges}
MONO = {p.mono!r}
DIRECTION = {p.direction!r}
N = 3000
NOISE = 0.005        # 0.5% relative noise
TOL_FRACTION = 1e-3  # tolerance on differences = 1e-3 of the prediction range
N_CONTEXTS = 40
N_GRID = 60


def formula({args}):
    return {expr}


def evaluate(X):
    return formula(*X.T) + np.zeros(len(X))


rng = np.random.default_rng(0)
names = list(RANGES)
X = np.column_stack([rng.uniform(lo, hi, N) for lo, hi in RANGES.values()])
y_true = evaluate(X)
y = y_true * (1 + NOISE * rng.standard_normal(N))

X_train, X_test, y_train, y_test = train_test_split(X, y, test_size=0.2, random_state=1)
x_scaler = StandardScaler().fit(X_train)
y_scaler = StandardScaler().fit(y_train.reshape(-1, 1))
model = MLPRegressor(hidden_layer_sizes=(64, 32, 16), max_iter=1000, random_state=1)
model.fit(x_scaler.transform(X_train), y_scaler.transform(y_train.reshape(-1, 1)).ravel())


def predict(X):
    return y_scaler.inverse_transform(model.predict(x_scaler.transform(X)).reshape(-1, 1)).ravel()


y_pred = predict(X_test)
r2 = r2_score(y_test, y_pred)
rmse = mean_squared_error(y_test, y_pred) ** 0.5
mae = mean_absolute_error(y_test, y_pred)

# Monotonicity checks inside the sampled ranges: N_CONTEXTS random contexts x N_GRID values of MONO.
mono_idx = names.index(MONO)
grid = np.linspace(*RANGES[MONO], N_GRID)
contexts = np.column_stack([rng.uniform(lo, hi, N_CONTEXTS) for lo, hi in RANGES.values()])
rows = np.repeat(contexts, N_GRID, axis=0)
rows[:, mono_idx] = np.tile(grid, N_CONTEXTS)
sweep = predict(rows).reshape(N_CONTEXTS, N_GRID)
exact = evaluate(rows).reshape(N_CONTEXTS, N_GRID)


def support(values):
    tol = TOL_FRACTION * (values.max() - values.min())
    diffs = np.diff(values, axis=1)
    ok = diffs >= -tol if DIRECTION == "increasing" else diffs <= tol
    return diffs.size, int(ok.sum())


checks, supporting = support(sweep)
exact_checks, exact_supporting = support(exact)

os.makedirs("outputs", exist_ok=True)
fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(10, 4))
ax1.scatter(y_test, y_pred, s=8, alpha=0.5)
ax1.set_xlabel("True value")
ax1.set_ylabel("Predicted value")
ax1.set_title(f"Prediction vs truth (R2 = {{r2:.5f}})")
ax1.grid(True)
for k in range(3):
    ax2.plot(grid, sweep[k], label=f"model, context {{k + 1}}")
    ax2.plot(grid, exact[k], "--", color="gray")
ax2.set_xlabel(MONO)
ax2.set_title(f"Model sweeps over {{MONO}} (dashed: formula)")
ax2.legend(fontsize=8)
ax2.grid(True)
fig.tight_layout()
fig.savefig("outputs/{p.key}_fit.png", dpi=120)
plt.close(fig)

print(f"Samples: {{N}} (train {{len(X_train)}}, test {{len(X_test)}}), noise {{NOISE:.1%}} relative")
print(f"Test R2: {{r2:.5f}}")
print(f"RMSE: {{rmse:.6g}}")
print(f"MAE: {{mae:.6g}}")
print(f"Monotonicity checks ({{DIRECTION}} in {{MONO}}): {{checks}}")
print(f"Supporting checks: {{supporting}}")
print(f"Support fraction: {{supporting / checks:.2%}}")
print(f"Same checks on the declared formula itself: {{exact_supporting}}/{{exact_checks}}")
print("Saved outputs/{p.key}_fit.png")
print(f"The fitted model agrees with a {{DIRECTION}} trend in {{supporting / checks:.2%}} of the sampled checks. "
      "This is evidence inside the sampled ranges only, NOT a proof.")
'''


def _lean_vars(p: Problem) -> tuple[list[str], dict[str, str], dict[str, str]]:
    m1, m2 = p.mono + "1", p.mono + "2"
    return [m1, m2, *p.others], {p.mono: m1}, {p.mono: m2}


def _lean_hyps(p: Problem, assumptions: list[Assumption]) -> list[tuple[str, str]]:
    """(name, statement) pairs: the monotone hypothesis first, then each assumption (twice if it uses MONO)."""
    _, s1, s2 = _lean_vars(p)
    hyps = [("hm", f"{p.mono}1 ≤ {p.mono}2")]
    for i, a in enumerate(assumptions, start=1):
        variants = [("a", s1), ("b", s2)] if p.mono in names_in(a.node) else [("", {})]
        for suffix, subst in variants:
            hyps.append((f"h{i}{suffix}", _lean_compare(a.node, subst)))
    return hyps


def _lean_compare(node: ast.Compare, subst: dict[str, str]) -> str:
    op = {ast.Lt: "<", ast.LtE: "≤", ast.Gt: ">", ast.GtE: "≥"}[type(node.ops[0])]
    return f"{emit(node.left, 'lean', subst)} {op} {emit(node.comparators[0], 'lean', subst)}"


def _lean_goal(p: Problem) -> str:
    _, s1, s2 = _lean_vars(p)
    f1, f2 = emit(p.expr, "lean", s1), emit(p.expr, "lean", s2)
    return f"{f1} ≤ {f2}" if p.direction == "increasing" else f"{f2} ≤ {f1}"


def lean_skeleton(p: Problem) -> str:
    """Lean proof skeleton (ends in `sorry`), or an explanation comment if the formula is not rational."""
    if not p.is_rational:
        return (
            f"-- {p.formula}\n"
            "-- This formula uses a function (sin, cos, tan, exp, log, sqrt, abs) or a non-natural power,\n"
            "-- so the app cannot generate a Lean statement automatically. Lean statements are generated\n"
            "-- only for polynomial/rational formulas (+ - * / and powers like x^2). You can still write\n"
            "-- the Lean statement by hand here, using Mathlib names such as Real.sin and Real.exp.\n"
        )
    binders = " ".join(_lean_vars(p)[0])
    hyps = " ".join(f"({n} : {s})" for n, s in _lean_hyps(p, p.assumptions))
    return (
        "import Mathlib\n\n"
        f"-- Generated from: {p.formula}  ({p.direction} in {p.mono})\n"
        "-- `sorry` means NOT proved yet: replace it with a real proof, e.g. `nlinarith [...]`.\n"
        f"example {{{binders} : ℝ}} {hyps} :\n    {_lean_goal(p)} := by\n  sorry\n"
    )


def _forall_statement(p: Problem, kept: list[Assumption]) -> tuple[str, list[str]]:
    binders = _lean_vars(p)[0]
    hyps = _lean_hyps(p, kept)
    chain = " → ".join([s for _, s in hyps] + [_lean_goal(p)])
    return f"∀ {' '.join(binders)} : ℝ, {chain}", [n for n, _ in hyps]


def find_counterexample(p: Problem, drop: str) -> dict[str, Fraction] | None:
    """Search whole numbers -3..3 for values that satisfy the kept assumptions but break the claim.

    Returns {lean variable name: value} for the simplest counterexample (smallest sum of |values|), or None.
    """
    if not p.is_rational:
        raise NotRational("The counterexample search needs a polynomial/rational formula.")
    names = _lean_vars(p)[0]
    if len(names) > MAX_SEARCH_VARS:
        raise FormulaError(f"Counterexample search supports at most {MAX_SEARCH_VARS - 1} variables.")
    kept = [a for a in p.assumptions if a.text != drop]
    m1, m2 = names[0], names[1]
    best, best_key = None, None
    for values in itertools.product(SEARCH_VALUES, repeat=len(names)):
        key = (sum(abs(v) for v in values), [SEARCH_VALUES.index(v) for v in values])
        if best_key is not None and key >= best_key:
            continue
        env = dict(zip(names, map(Fraction, values)))
        if env[m1] > env[m2]:
            continue
        e1 = {**env, p.mono: env[m1]}
        e2 = {**env, p.mono: env[m2]}
        try:
            if not all(eval_exact(a.node, e) for a in kept for e in ((e1, e2) if p.mono in names_in(a.node) else (e1,))):
                continue
            f1, f2 = eval_exact(p.expr, e1), eval_exact(p.expr, e2)
        except ZeroDivisionError:
            continue
        if (f1 > f2) if p.direction == "increasing" else (f1 < f2):
            best, best_key = env, key
    return best


def _lean_value(v: Fraction) -> str:
    text = str(v)
    return f"({text})" if v < 0 or "/" in text else text


def lean_counterexample(p: Problem, drop: str, values: dict[str, Fraction]) -> str:
    kept = [a for a in p.assumptions if a.text != drop]
    statement, hyp_names = _forall_statement(p, kept)
    args = " ".join(_lean_value(values[n]) for n in _lean_vars(p)[0])
    proofs = " ".join("(by norm_num)" for _ in hyp_names)
    shown = ", ".join(f"{n} = {values[n]}" for n in _lean_vars(p)[0])
    return (
        "import Mathlib\n\n"
        f"-- Without `{drop}` the claim is false. Counterexample found by search: {shown}\n"
        f"example : ¬ ({statement}) := by\n"
        "  intro hall\n"
        f"  have hcx := hall {args} {proofs}\n"
        "  norm_num at hcx\n"
    )


def lean_direct_attempt(p: Problem, drop: str) -> str:
    kept = [a for a in p.assumptions if a.text != drop]
    statement, hyp_names = _forall_statement(p, kept)
    intros = " ".join(_lean_vars(p)[0] + hyp_names)
    return (
        "import Mathlib\n\n"
        f"-- Stronger claim: the assumption `{drop}` was dropped. Lean should reject this proof.\n"
        f"example : {statement} := by\n"
        f"  intro {intros}\n"
        "  nlinarith\n"
    )


def stress_texts(p: Problem, drop: str) -> tuple[str, str, dict[str, Fraction] | None, str]:
    """Return (direct attempt, counterexample proof, counterexample values, note) for dropping `drop`."""
    if not p.is_rational:
        note = "Stress test needs a polynomial/rational formula (+ - * / and natural powers)."
        return f"-- {note}\n", f"-- {note}\n", None, note
    if drop not in {a.text for a in p.assumptions}:
        note = "Choose an assumption to drop (the problem has no assumptions yet)."
        return f"-- {note}\n", f"-- {note}\n", None, note
    attempt = lean_direct_attempt(p, drop)
    try:
        values = find_counterexample(p, drop)
    except FormulaError as exc:
        return attempt, f"-- {exc}\n", None, str(exc)
    if values is None:
        note = (f"No counterexample with whole numbers -3..3 once `{drop}` is dropped. The claim may still hold "
                "without it, or a counterexample needs other values.")
        return attempt, f"-- {note}\n", None, note
    return attempt, lean_counterexample(p, drop, values), values, ""


# ---------------------------------------------------------------- presets

LEAN_BEAM_GOOD = r"""
import Mathlib

example {M1 M2 c I : ℝ} (hM : M1 ≤ M2) (hc : 0 ≤ c) (hI : 0 < I) : (M1 * c) / I ≤ (M2 * c) / I := by
  have hmul : M1 * c ≤ M2 * c := by
    exact mul_le_mul_of_nonneg_right hM hc
  have hdiv : (M1 * c) / I ≤ (M2 * c) / I := by
    exact (div_le_div_iff_of_pos_right hI).2 hmul
  simpa [mul_comm, mul_left_comm, mul_assoc] using hdiv
""".strip() + "\n"

LEAN_BEAM_FALSE_PROOF = r"""
import Mathlib

example : ¬ (∀ M1 M2 c I : ℝ, M1 ≤ M2 → 0 < I → (M1 * c) / I ≤ (M2 * c) / I) := by
  intro h
  have h' := h 0 1 (-1) 1 (by linarith) (by positivity)
  norm_num at h'
""".strip() + "\n"

LEAN_BEAM_BAD_ATTEMPT = r"""
import Mathlib

example : ∀ M1 M2 c I : ℝ, M1 ≤ M2 → 0 < I → (M1 * c) / I ≤ (M2 * c) / I := by
  intro M1 M2 c I hM hI
  -- This claim is false when c < 0, so Lean should reject the next line.
  have hmul : M1 * c ≤ M2 * c := by
    exact mul_le_mul_of_nonneg_right hM ?_
  exact (div_le_div_iff_of_pos_right hI).2 hmul
""".strip() + "\n"

LEAN_OHM_GOOD = (
    "import Mathlib\n\n"
    "example {I1 I2 R : ℝ} (hm : I1 ≤ I2) (h1 : 0 ≤ R) : I1 * R ≤ I2 * R := by\n"
    "  first | exact mul_le_mul_of_nonneg_right hm h1 | nlinarith [mul_nonneg h1 (sub_nonneg.2 hm)]\n"
)

LEAN_HOOKE_GOOD = (
    "import Mathlib\n\n"
    "example {x1 x2 k : ℝ} (hm : x1 ≤ x2) (h1 : 0 ≤ k) : k * x1 ≤ k * x2 := by\n"
    "  first | exact mul_le_mul_of_nonneg_left hm h1 | nlinarith [mul_nonneg h1 (sub_nonneg.2 hm)]\n"
)

CUSTOM_CHOICE = "My own problem"

PRESETS: dict[str, dict] = {
    "Beam bending σ = M·c/I": {
        "key": "beam",
        "formula": "sigma = M*c/I",
        "ranges": "M: 0..2000\nc: 0.02..0.08\nI: 5e-5..1.5e-4",
        "mono": "M",
        "direction": "increasing",
        "assumptions": "0 <= c\n0 < I",
        "lean": LEAN_BEAM_GOOD,
        "stress": {"0 <= c": (LEAN_BEAM_BAD_ATTEMPT, LEAN_BEAM_FALSE_PROOF)},
        "explain": {
            "0 <= c": "Without 0 ≤ c, the step M1·c ≤ M2·c has no justification: multiplying an "
                      "inequality by a negative c flips it, so Lean cannot close that goal.",
        },
    },
    "Ohm's law V = I·R": {
        "key": "ohm",
        "formula": "V = I*R",
        "ranges": "I: 0..2\nR: 10..100",
        "mono": "I",
        "direction": "increasing",
        "assumptions": "0 <= R",
        "lean": LEAN_OHM_GOOD,
        "explain": {
            "0 <= R": "Without 0 ≤ R, I1·R ≤ I2·R can fail: a negative R flips the inequality, "
                      "so nlinarith finds no proof.",
        },
    },
    "Hooke's law F = k·x": {
        "key": "hooke",
        "formula": "F = k*x",
        "ranges": "x: 0..0.1\nk: 100..1000",
        "mono": "x",
        "direction": "increasing",
        "assumptions": "0 <= k",
        "lean": LEAN_HOOKE_GOOD,
        "explain": {
            "0 <= k": "Without 0 ≤ k, k·x1 ≤ k·x2 can fail: a negative k flips the inequality, "
                      "so nlinarith finds no proof.",
        },
    },
}

CUSTOM_DEFAULT = {
    "formula": "F = k*x^2",
    "ranges": "x: 0..3\nk: 1..5",
    "mono": "x",
    "direction": "increasing",
    "assumptions": "0 <= x\n0 <= k",
}


def preset_problem(choice: str) -> Problem:
    d = PRESETS[choice]
    return build_problem(d["formula"], d["ranges"], d["mono"], d["direction"], d["assumptions"],
                         key=d["key"], title=choice)


@dataclass
class Generated:
    problem: Problem
    conjecture: str
    octave: str
    python: str
    lean: str
    drop_choices: list[str]
    drop: str | None
    stress_attempt: str
    stress_cex: str
    cex_values: dict[str, Fraction] | None
    note: str


def generate(p: Problem, drop: str | None = None, preset: str | None = None) -> Generated:
    choices = [a.text for a in p.assumptions]
    if drop not in choices:
        drop = choices[0] if choices else None
    attempt, cex, values, note = stress_texts(p, drop or "")
    preset_data = PRESETS.get(preset or "", {})
    if drop in preset_data.get("stress", {}):
        attempt, cex = preset_data["stress"][drop]
    lean = preset_data.get("lean") or lean_skeleton(p)
    return Generated(p, conjecture_text(p), octave_code(p), python_code(p), lean, choices, drop,
                     attempt, cex, values, note)
