from __future__ import annotations

import base64
import glob
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from html import escape
from pathlib import Path

import gradio as gr

import problems as P

ROOT = Path(__file__).resolve().parent
OUTPUTS = ROOT / "outputs"
SAMPLES = ROOT / "samples"
# MTE_LEAN_PROJECT lets the Lean project (and its multi-GB Mathlib cache) live on a fast local disk,
# e.g. /content/mte_lean in Colab, while the app itself stays on Google Drive.
LEAN_PROJECT = Path(os.environ.get("MTE_LEAN_PROJECT") or (ROOT / "mte_lean")).expanduser()
ELAN_BIN = Path.home() / ".elan" / "bin"
# The first Lean run after a reboot can take several minutes while Mathlib loads.
LEAN_TIMEOUT_S = int(os.environ.get("MTE_LEAN_TIMEOUT", "900"))
OCTAVE_TIMEOUT_S = 180
PYTHON_TIMEOUT_S = 300
OUTPUTS.mkdir(parents=True, exist_ok=True)
SAMPLES.mkdir(parents=True, exist_ok=True)

DEFAULT_CHOICE = next(iter(P.PRESETS))
LEAN_GOOD = P.LEAN_BEAM_GOOD
LEAN_FALSE_PROOF = P.LEAN_BEAM_FALSE_PROOF
LEAN_BAD_ATTEMPT = P.LEAN_BEAM_BAD_ATTEMPT

HONESTY_TEXT = """
### Keep these claims separate
- Synthetic data is **not** an experiment.
- Finite checks are **not** a theorem.
- A declared formula is **not** neural discovery.
- A Lean proof does **not** validate the physical model.
- Lean accepting a file that uses `sorry` is **not** a proof.
"""

PROGRESS_STEPS = [
    {"key": "observe", "title": "Observe", "caption": "Plot what the formula does"},
    {"key": "test", "title": "Test", "caption": "Check the pattern in sample data"},
    {"key": "conjecture", "title": "Conjecture", "caption": "State the assumptions clearly"},
    {"key": "verify", "title": "Verify", "caption": "Lean checks the logic"},
    {"key": "stress_test", "title": "Stress test", "caption": "Remove an assumption and see what breaks"},
]

IN_COLAB = "COLAB_RELEASE_TAG" in os.environ or "google.colab" in sys.modules
# Linux with no display (Google Colab, servers): octave-cli falls back to the gnuplot toolkit, which draws
# ASCII-art plots into the output and cannot print figures that are visible. Make every figure invisible
# so print/saveas write PNG files instead. Not used on Windows/macOS or when a display is available.
HEADLESS = os.name != "nt" and sys.platform != "darwin" and not os.environ.get("DISPLAY")
OCTAVE_HEADLESS_PREAMBLE = """% --- added by the MTE app (no display): draw figures off-screen ---
warning('off', 'Octave:gnuplot-graphics');
if any(strcmp(available_graphics_toolkits(), 'gnuplot'))
  graphics_toolkit('gnuplot');
end
set(0, 'defaultfigurevisible', 'off');
% --- your code starts on the next line ---
"""
OCTAVE_PREAMBLE_LINES = OCTAVE_HEADLESS_PREAMBLE.count("\n")

OCTAVE_AUTOSAVE = """

% --- added by the MTE app: save the current figure if one is still open ---
try
  if ~isempty(get(0, 'children'))
    print(gcf, fullfile('outputs', 'octave_autosave.png'), '-dpng');
  end
catch mte_err
  disp(['Auto-save of the open figure skipped: ' mte_err.message]);
end
"""

PYTHON_AUTOSAVE = """

# --- added by the MTE app: save any matplotlib figure that is still open ---
import sys as _mte_sys
if "matplotlib.pyplot" in _mte_sys.modules:
    try:
        import os as _mte_os
        _mte_plt = _mte_sys.modules["matplotlib.pyplot"]
        for _mte_num in _mte_plt.get_fignums():
            _mte_os.makedirs("outputs", exist_ok=True)
            _mte_plt.figure(_mte_num).savefig(f"outputs/python_autosave_{_mte_num}.png", dpi=120)
    except Exception as _mte_exc:
        print(f"Auto-save of open figures skipped: {_mte_exc}")
"""
AUTOSAVE_PREFIXES = ("octave_autosave", "python_autosave")


def _ensure_demo_files() -> None:
    g = P.generate(P.preset_problem(DEFAULT_CHOICE), preset=DEFAULT_CHOICE)
    (SAMPLES / "sample_matlab.m").write_text(g.octave, encoding="utf-8")
    (SAMPLES / "sample_python.py").write_text(g.python, encoding="utf-8")
    (SAMPLES / "sample_lean.lean").write_text(LEAN_GOOD, encoding="utf-8")
    (SAMPLES / "sample_lean_false.lean").write_text(LEAN_FALSE_PROOF, encoding="utf-8")


_ensure_demo_files()


# ---------------------------------------------------------------- tool detection

def detect_matlab_engine() -> str | None:
    try:
        if importlib.util.find_spec("matlab.engine") is not None:
            import matlab.engine  # type: ignore  # noqa: F401

            return "MATLAB Engine"
    except Exception:
        pass
    return None


def detect_octave() -> str | None:
    """octave-cli from OCTAVE_EXECUTABLE, then PATH, then the usual install folders (newest first)."""
    exe = "octave-cli.exe" if os.name == "nt" else "octave-cli"
    candidates = [os.environ.get("OCTAVE_EXECUTABLE"), shutil.which("octave-cli")]
    roots = [
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "GNU Octave",
        Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))) / "Programs" / "GNU Octave",
    ]
    for root in roots:
        candidates += sorted(glob.glob(str(root / "*" / "mingw64" / "bin" / exe)), reverse=True)
    if os.name != "nt":
        candidates.append("/usr/bin/octave-cli")  # apt install octave (e.g. Google Colab)
    for c in candidates:
        if c and Path(c).is_file():
            return c
    return None


def _find_tool(name: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    for cand in (ELAN_BIN / f"{name}.exe", ELAN_BIN / name):
        if cand.is_file():
            return str(cand)
    return None


def detect_lean_tools() -> tuple[str | None, str | None]:
    return _find_tool("lean"), _find_tool("lake")


# ---------------------------------------------------------------- running code

@dataclass
class ProcResult:
    returncode: int | None
    stdout: str
    stderr: str
    error: str | None = None  # "timeout" or "missing"
    message: str = ""


def _as_text(data) -> str:
    if data is None:
        return ""
    return data.decode("utf-8", "replace") if isinstance(data, bytes) else data


def run_subprocess(program: str, args: list[str], cwd: Path, timeout_s: int = 120,
                   env: dict[str, str] | None = None) -> ProcResult:
    try:
        result = subprocess.run(
            [program, *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            env=env,
        )
    except subprocess.TimeoutExpired as exc:
        return ProcResult(None, _as_text(exc.stdout), _as_text(exc.stderr), "timeout",
                          f"{Path(program).name} did not finish within {timeout_s} s and was stopped.")
    except (FileNotFoundError, PermissionError, OSError) as exc:
        return ProcResult(None, "", "", "missing", f"Could not start {program}: {exc}")
    return ProcResult(result.returncode, result.stdout, result.stderr)


def _run_temp_script(code: str, suffix: str, program: str, args: list[str], timeout_s: int,
                     env: dict[str, str] | None = None) -> ProcResult:
    with tempfile.TemporaryDirectory(prefix="mte_") as tmp:
        script = Path(tmp) / f"mte_user_code{suffix}"
        script.write_text(code, encoding="utf-8")
        return run_subprocess(program, [*args, str(script)], cwd=ROOT, timeout_s=timeout_s, env=env)


def run_matlab_or_octave(code: str) -> tuple[str, ProcResult]:
    full = code + OCTAVE_AUTOSAVE
    if detect_matlab_engine():
        try:
            import matlab.engine  # type: ignore

            eng = matlab.engine.start_matlab()
            eng.cd(str(ROOT).replace("\\", "/"), nargout=0)
            return "MATLAB Engine", ProcResult(0, eng.evalc(full), "")
        except Exception as exc:
            return "MATLAB Engine", ProcResult(1, "", f"MATLAB Engine failed: {exc}")
    octave = detect_octave()
    if octave:
        env = None
        if HEADLESS:
            full = OCTAVE_HEADLESS_PREAMBLE + full
            # C.UTF-8 stops gnuplot's "iconv failed to convert degree sign" warnings.
            env = {**os.environ, "LC_ALL": "C.UTF-8", "LANG": "C.UTF-8"}
        res = _run_temp_script(full, ".m", octave, ["--quiet", "--no-gui"], OCTAVE_TIMEOUT_S, env)
        if HEADLESS:
            res = _shift_octave_lines(res)
        return "GNU Octave", res
    hint = ("In Colab, run the setup cell that installs Octave (apt-get install octave)."
            if not os.name == "nt" else "Checked OCTAVE_EXECUTABLE, PATH, Program Files and %LOCALAPPDATA%\\Programs.")
    return "Not installed", ProcResult(None, "", "", "missing",
                                       "MATLAB Engine is not installed and octave-cli was not found. " + hint)


def _shift_octave_lines(res: ProcResult) -> ProcResult:
    """Report Octave line numbers relative to the user's code, not the added preamble."""
    def fix(text: str) -> str:
        def sub(m: re.Match) -> str:
            n = int(m.group(2)) - OCTAVE_PREAMBLE_LINES
            return f"{m.group(1)}{n}" if n > 0 else m.group(0)
        return re.sub(r"(mte_user_code\.m at line |near line )(\d+)", sub, text)
    return ProcResult(res.returncode, fix(res.stdout), fix(res.stderr), res.error, res.message)


def run_python_stage(code: str) -> tuple[str, ProcResult]:
    env = {**os.environ, "MPLBACKEND": "Agg", "PYTHONIOENCODING": "utf-8"}
    return "Python", _run_temp_script(code + PYTHON_AUTOSAVE, ".py", sys.executable, [], PYTHON_TIMEOUT_S, env)


def new_pngs(since: float) -> list[str]:
    """PNGs in outputs/ (or the app folder) created or modified at or after `since`.

    The app's auto-saved figures are only shown when the code saved no PNG of its own.
    """
    found = [p for folder in (OUTPUTS, ROOT) for p in folder.glob("*.png") if p.stat().st_mtime >= since]
    found.sort(key=lambda p: p.stat().st_mtime)
    explicit = [p for p in found if not p.name.startswith(AUTOSAVE_PREFIXES)]
    return [str(p) for p in (explicit or found)]


PLOT_IDLE = "<div style='color:#777; padding:8px;'>No plot yet.</div>"
PLOT_WAIT = "<div style='color:#777; padding:8px;'>Running…</div>"
MAX_PLOTS = 6
MAX_PLOT_BYTES = 5_000_000


def plots_html(paths: list[str]) -> str:
    """Show PNGs inside the page as embedded data, not as links to files on the server.

    Behind a proxy (Google Colab's port proxy) Gradio links files with its internal address,
    e.g. http://127.0.0.1:7860/..., which the browser cannot reach, so images stayed blank.
    Embedded data does not depend on any address.
    """
    if not paths:
        return "<div style='color:#777; padding:8px;'>This run made no plot.</div>"
    parts = []
    for p in paths[:MAX_PLOTS]:
        path = Path(p)
        try:
            data = path.read_bytes()
        except OSError as exc:
            parts.append(f"<div>Could not read {escape(path.name)}: {escape(str(exc))}</div>")
            continue
        if len(data) > MAX_PLOT_BYTES:
            parts.append(f"<div>{escape(path.name)} is too large to show ({len(data) // 1_000_000} MB).</div>")
            continue
        b64 = base64.b64encode(data).decode("ascii")
        parts.append(
            "<figure style='margin:0 0 14px 0;'>"
            f"<img alt='{escape(path.name)}' src='data:image/png;base64,{b64}' "
            "style='max-width:100%; height:auto; border:1px solid #ddd; border-radius:6px;'/>"
            f"<figcaption style='font-size:12px; color:#666;'>{escape(path.name)}</figcaption></figure>"
        )
    if len(paths) > MAX_PLOTS:
        parts.append(f"<div style='font-size:12px; color:#666;'>{len(paths) - MAX_PLOTS} more plot(s) in outputs/.</div>")
    return "<div>" + "".join(parts) + "</div>"


def format_proc(runner: str, res: ProcResult) -> str:
    if res.error:
        status = res.message
    elif res.returncode == 0:
        status = "Finished (exit code 0)"
    else:
        status = f"FAILED (exit code {res.returncode})"
    parts = [f"Ran with: {runner}", status]
    if res.stdout.strip():
        parts.append(res.stdout.rstrip())
    if res.stderr.strip():
        parts.append("--- errors and warnings ---\n" + res.stderr.rstrip())
    return "\n\n".join(parts)


# ---------------------------------------------------------------- Lean

LEAN_STATUS = {
    "accepted": ("Lean accepted: proof checked", "#2e7d32"),
    "sorry": ("Lean accepted with sorry, NOT a proof", "#b26a00"),
    "rejected": ("Lean rejected", "#c62828"),
    "timeout": ("Lean timed out", "#6d4c41"),
    "missing": ("Lean not available", "#616161"),
    "empty": ("Nothing to check", "#616161"),
    "env_error": ("Lean could not load Mathlib", "#6d4c41"),
}
_LEAN_CACHE: dict[str, "LeanResult"] = {}
_LEAN_LOCK = threading.Lock()


@dataclass(frozen=True)
class LeanResult:
    status: str
    stdout: str
    stderr: str
    message: str = ""

    @property
    def label(self) -> str:
        return LEAN_STATUS[self.status][0]


def classify_lean_output(returncode: int | None, stdout: str, stderr: str, error: str | None = None) -> str:
    if error == "missing":
        return "missing"
    if error == "timeout":
        return "timeout"
    if returncode != 0:
        # Mathlib could not be loaded: a problem with the Lean installation, not with the proof.
        if re.search(r"failed to read file '[^']*\.olean", f"{stdout}\n{stderr}"):
            return "env_error"
        return "rejected"
    # Lean exits 0 for files that use `sorry` and only prints a warning.
    if re.search(r"\bsorry\b", f"{stdout}\n{stderr}", re.IGNORECASE):
        return "sorry"
    return "accepted"


def _has_declaration(code: str) -> bool:
    without_comments = re.sub(r"/-.*?-/", "", code, flags=re.S)
    without_comments = re.sub(r"--[^\n]*", "", without_comments)
    return re.search(r"\b(example|theorem|lemma)\b", without_comments) is not None


def run_lean_stage(code: str) -> LeanResult:
    if code in _LEAN_CACHE:
        return _LEAN_CACHE[code]
    if not _has_declaration(code):
        return LeanResult("empty", "", "", "The Lean box has no example, theorem or lemma to check.")
    lean, lake = detect_lean_tools()
    if not (lean or lake):
        return LeanResult("missing", "", "", "Lean is not installed (lean/lake not found on PATH or in ~/.elan/bin).")
    if not (LEAN_PROJECT / "lakefile.toml").exists():
        return LeanResult("missing", "", "", f"The Lean project was not found at {LEAN_PROJECT}.")
    fd, name = tempfile.mkstemp(suffix=".lean", prefix="mte_", dir=str(LEAN_PROJECT))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(code)
        # Parallel Lean processes failed with "failed to read file ...olean" here, so run one at a time,
        # and retry once if Mathlib still could not be loaded (e.g. a Lean process outside this app).
        with _LEAN_LOCK:
            for attempt in range(2):
                if lake:
                    res = run_subprocess(lake, ["env", "lean", name], cwd=LEAN_PROJECT, timeout_s=LEAN_TIMEOUT_S)
                else:
                    res = run_subprocess(lean, [name], cwd=LEAN_PROJECT, timeout_s=LEAN_TIMEOUT_S)
                status = classify_lean_output(res.returncode, res.stdout, res.stderr, res.error)
                if status != "env_error":
                    break
                time.sleep(5)
    finally:
        Path(name).unlink(missing_ok=True)
    message = res.message
    if status == "env_error":
        message = ("Lean could not load Mathlib (\"failed to read file ...olean\"). This is a problem with the Lean "
                   "installation or another Lean process running at the same time, not with the proof. Try again.")
    result = LeanResult(status, res.stdout, res.stderr, message)
    if status in ("accepted", "sorry", "rejected"):  # never cache timeouts, environment errors or a missing toolchain
        _LEAN_CACHE[code] = result
    return result


def sanitize_lean_details(text: str) -> str:
    return re.sub(r"(?m)^.*?\.lean:(\d+):(\d+):\s*", r"line \1, col \2: ", text or "").strip()


def first_lean_error(text: str) -> tuple[int | None, str]:
    lines = (text or "").splitlines()
    for i, line in enumerate(lines):
        m = re.match(r"^(?:.*?\.lean:(\d+):\d+:\s*)?error:\s*(.*)$", line.strip())
        if m:
            msg = m.group(2).strip() or (lines[i + 1].strip() if i + 1 < len(lines) else "")
            return (int(m.group(1)) if m.group(1) else None), msg
    return None, ""


def lean_summary(result: LeanResult) -> str:
    if result.status == "accepted":
        return "Lean checked the proof: no errors and no sorry."
    if result.status == "sorry":
        return "Lean found no errors, but the code uses sorry (a placeholder for a missing proof). This is NOT a proof."
    if result.status == "rejected":
        line, msg = first_lean_error(f"{result.stdout}\n{result.stderr}")
        if msg:
            where = f" on line {line}" if line else ""
            return f"Lean rejected the code. First error{where}: {msg}"
        return "Lean rejected the code (non-zero exit code) without a readable error line; see the details."
    return result.message


def lean_result_html(result: LeanResult, explanation: str = "", title: str = "") -> str:
    label, color = LEAN_STATUS[result.status]
    details = sanitize_lean_details(f"{result.stdout}\n{result.stderr}")
    parts = ["<div style='display:grid; gap:6px;'>"]
    if title:
        parts.append(f"<div style='font-weight:700;'>{escape(title)}</div>")
    parts.append(f"<div style='font-weight:700; color:{color};'>{escape(label)}</div>")
    parts.append(f"<div>{escape(lean_summary(result))}</div>")
    if explanation:
        parts.append(f"<div><em>Why:</em> {escape(explanation)}</div>")
    if details:
        parts.append(
            "<details><summary>Full Lean output</summary>"
            f"<pre style='white-space:pre-wrap; margin:8px 0 0 0;'>{escape(details)}</pre></details>"
        )
    parts.append("</div>")
    return "".join(parts)


def lean_meta(result: LeanResult | None, seconds: float | None = None) -> str:
    lean, lake = detect_lean_tools()
    tools = "Lean installed" if (lean or lake) else "Lean not installed"
    if lake:
        tools += " | Lake available"
    head = f"**Result:** {result.label}" if result else "**Result:** not run yet"
    if seconds is not None:
        head += f" ({seconds:.0f} s)"
    return f"{head}  \n{tools}"


# ---------------------------------------------------------------- progress

PROGRESS_COLORS = {"success": "#2e7d32", "warn": "#b26a00", "fail": "#c62828", "idle": "#9e9e9e"}


def set_step(progress: dict | None, key: str, state: str, note: str) -> dict:
    new = dict(progress or {})
    new[key] = {"state": state, "note": note}
    return new


def proc_step(res: ProcResult) -> tuple[str, str]:
    if res.error:
        return "fail", res.error
    return ("success", "exit code 0") if res.returncode == 0 else ("fail", f"exit code {res.returncode}")


def lean_step(result: LeanResult) -> tuple[str, str]:
    return {
        "accepted": ("success", "Lean accepted"),
        "sorry": ("warn", "uses sorry: not a proof"),
        "rejected": ("fail", "Lean rejected"),
        "timeout": ("fail", "Lean timed out"),
        "missing": ("fail", "Lean not available"),
        "empty": ("fail", "nothing to check"),
        "env_error": ("fail", "Lean environment error"),
    }[result.status]


def progress_bar(progress: dict | None) -> str:
    progress = progress or {}
    blocks = []
    for step in PROGRESS_STEPS:
        entry = progress.get(step["key"]) or {"state": "idle", "note": "not run"}
        color = PROGRESS_COLORS[entry["state"]]
        blocks.append(
            f"<div style='flex:1; min-width:150px; padding:10px 12px; border:1px solid {color}; "
            f"border-radius:10px; background:{color}12;'>"
            f"<div style='font-weight:700; color:{color}; margin-bottom:4px;'>{step['title']}</div>"
            f"<div style='font-size:12px; line-height:1.25;'>{step['caption']}</div>"
            f"<div style='font-size:12px; margin-top:4px; color:{color};'>{escape(entry['note'])}</div>"
            "</div>"
        )
    return "<div style='display:flex; gap:10px; flex-wrap:wrap; align-items:stretch; width:100%;'>" + "".join(blocks) + "</div>"


def conjecture_step(progress: dict | None, conjecture: str) -> dict:
    if conjecture.strip():
        return set_step(progress, "conjecture", "success", "stated")
    return set_step(progress, "conjecture", "idle", "empty")


# ---------------------------------------------------------------- problem selection

def md_escape(text: str) -> str:
    """Escape text for gr.Markdown so names like __import__ or k*x^2 show literally."""
    return re.sub(r"([\\`*_{}\[\]<>#|^~])", r"\\\1", text)


def _problem_state(g: P.Generated, choice: str, spec: dict) -> dict:
    return {
        "choice": choice,
        "preset": choice if choice in P.PRESETS else None,
        "key": g.problem.key,
        "spec": spec,
        "drop": g.drop,
        "attempt": g.stress_attempt,
        "cex": g.stress_cex,
        "cex_values": ", ".join(f"{k} = {v}" for k, v in g.cex_values.items()) if g.cex_values else "",
        "result": g.problem.result,
        "note": g.note,
    }


def _build(choice: str, spec: dict, drop: str | None = None) -> P.Generated:
    if choice in P.PRESETS:
        return P.generate(P.preset_problem(choice), drop=drop, preset=choice)
    p = P.build_problem(spec["formula"], spec["ranges"], spec["mono"], spec["direction"], spec["assumptions"])
    return P.generate(p, drop=drop)


def _spec_for(choice: str, formula: str, ranges: str, mono: str, direction: str, assumptions: str) -> dict:
    if choice in P.PRESETS:
        d = P.PRESETS[choice]
        return {k: d[k] for k in ("formula", "ranges", "mono", "direction", "assumptions")}
    return {"formula": formula, "ranges": ranges, "mono": mono, "direction": direction, "assumptions": assumptions}


# Reset values for matlab_meta, matlab_out, matlab_plot, python_out, python_plot, lean_meta, lean_out, stress_meta, stress_out.
CLEARED_OUTPUTS = ("Ran with: not run yet", "", PLOT_IDLE, "", PLOT_IDLE, "**Result:** not run yet", "<div>Not run yet</div>",
                   "**Stress test:** not run yet", "")


def load_problem(choice: str, formula: str, ranges: str, mono: str, direction: str, assumptions: str):
    """Fill every code box from the chosen problem. Returns updates for PROBLEM_OUTPUTS."""
    is_custom = choice == P.CUSTOM_CHOICE
    spec = _spec_for(choice, formula, ranges, mono, direction, assumptions)
    try:
        g = _build(choice, spec)
    except (P.FormulaError, P.NotRational) as exc:
        keep = gr.update()
        return (gr.update(visible=is_custom, open=True), keep, keep, keep, keep, keep, keep, keep, keep,
                f"**Could not use this problem:** {md_escape(str(exc))}", keep, keep, *([keep] * len(CLEARED_OUTPUTS)))
    status = f"Loaded **{md_escape(choice)}**: {md_escape(g.problem.formula)}."
    if g.note:
        status += f"  \nStress test: {md_escape(g.note)}"
    if not g.problem.is_rational:
        status += "  \nLean: no statement generated (formula is not polynomial/rational); see the Lean box."
    progress = conjecture_step({}, g.conjecture)
    return (
        gr.update(visible=is_custom, open=is_custom),
        gr.update(choices=g.drop_choices, value=g.drop),
        g.conjecture, g.octave, g.python, g.lean, g.stress_attempt, g.stress_cex,
        _problem_state(g, choice, spec), status, progress, progress_bar(progress),
        *CLEARED_OUTPUTS,  # results of the previous problem would be misleading
    )


def change_drop(drop: str, state: dict):
    if not state or not drop or drop == state.get("drop"):
        return gr.update(), gr.update(), state
    try:
        g = _build(state["choice"], state["spec"], drop)
    except (P.FormulaError, P.NotRational):
        return gr.update(), gr.update(), state
    return g.stress_attempt, g.stress_cex, _problem_state(g, state["choice"], state["spec"])


# ---------------------------------------------------------------- button handlers

def run_matlab_button(code: str, progress: dict):
    since = time.time()
    runner, res = run_matlab_or_octave(code)
    progress = set_step(progress, "observe", *proc_step(res))
    return f"Ran with: {runner}", format_proc(runner, res), plots_html(new_pngs(since)), progress, progress_bar(progress)


def run_python_button(code: str, progress: dict):
    since = time.time()
    runner, res = run_python_stage(code)
    progress = set_step(progress, "test", *proc_step(res))
    return format_proc(runner, res), plots_html(new_pngs(since)), progress, progress_bar(progress)


def run_lean_button(code: str, progress: dict):
    start = time.time()
    result = run_lean_stage(code)
    progress = set_step(progress, "verify", *lean_step(result))
    return lean_meta(result, time.time() - start), lean_result_html(result), progress, progress_bar(progress)


def run_all(conjecture: str, matlab_code: str, python_code: str, lean_code: str, progress: dict):
    """Run the three stages in order, updating the page after each one."""
    keep = gr.update()
    progress = conjecture_step(progress, conjecture)
    for key in ("observe", "test", "verify"):
        progress = set_step(progress, key, "idle", "waiting")
    yield keep, "Running…", PLOT_WAIT, "Waiting…", PLOT_IDLE, keep, "<div>Waiting…</div>", progress, progress_bar(progress)

    meta, m_text, m_png, progress, bar = run_matlab_button(matlab_code, progress)
    yield meta, m_text, m_png, "Running…", PLOT_WAIT, keep, "<div>Waiting…</div>", progress, bar

    p_text, p_png, progress, bar = run_python_button(python_code, progress)
    yield meta, m_text, m_png, p_text, p_png, "**Result:** running Lean…", "<div>Running Lean…</div>", progress, bar

    l_meta, l_html, progress, bar = run_lean_button(lean_code, progress)
    yield meta, m_text, m_png, p_text, p_png, l_meta, l_html, progress, bar


def _stress_explanation(state: dict, attempt_code: str) -> str:
    preset = P.PRESETS.get((state or {}).get("preset") or "", {})
    if attempt_code != (state or {}).get("attempt"):
        return ""
    return preset.get("explain", {}).get(state.get("drop"), "")


def run_stress_test(attempt_code: str, cex_code: str, state: dict, progress: dict):
    start = time.time()
    cex = run_lean_stage(cex_code)
    attempt = run_lean_stage(attempt_code)
    state = state or {}
    unchanged = cex_code == state.get("cex")
    claim = f"the stronger claim (without `{state.get('drop')}`)" if unchanged and state.get("drop") else "the stronger claim in the box"

    if cex.status == "accepted":
        headline = f"Lean accepted a proof that {claim} is FALSE."
        if unchanged and state.get("cex_values"):
            headline += f" Counterexample checked by Lean: {state['cex_values']}."
    elif cex.status == "sorry":
        headline = "The counterexample proof uses sorry, so Lean has NOT shown that the stronger claim is false."
    elif cex.status == "rejected":
        headline = "Lean did NOT accept the counterexample proof, so this run does not show that the stronger claim is false."
    else:
        headline = f"Counterexample not checked: {lean_summary(cex)}"

    if attempt.status == "rejected":
        attempt_line = "Lean rejected the direct proof attempt of the stronger claim."
    elif attempt.status == "accepted":
        attempt_line = "Lean ACCEPTED the direct proof attempt, so the dropped assumption was not needed for that proof."
    elif attempt.status == "sorry":
        attempt_line = "The direct attempt uses sorry, so it proves nothing."
    else:
        attempt_line = f"Direct attempt not checked: {lean_summary(attempt)}"

    color = LEAN_STATUS[cex.status][1]
    html = (
        "<div style='display:grid; gap:12px;'>"
        f"<div style='border-left:4px solid {color}; padding-left:10px;'><strong>{escape(headline)}</strong>"
        f"<div>{escape(attempt_line)}</div></div>"
        f"{lean_result_html(cex, title='Counterexample proof')}"
        f"{lean_result_html(attempt, explanation=_stress_explanation(state, attempt_code) if attempt.status == 'rejected' else '', title='Direct attempt of the stronger claim')}"
        "</div>"
    )
    state_word, note = {
        "accepted": ("success", "counterexample accepted"),
        "sorry": ("warn", "counterexample uses sorry"),
    }.get(cex.status, ("fail", f"counterexample: {LEAN_STATUS[cex.status][0].lower()}"))
    progress = set_step(progress, "stress_test", state_word, note)
    meta = (f"**Counterexample:** {cex.label}  \n**Direct attempt:** {attempt.label}  \n"
            f"Stress test took {time.time() - start:.0f} s")
    return meta, html, progress, progress_bar(progress)


def update_conjecture(conjecture: str, progress: dict):
    progress = conjecture_step(progress, conjecture)
    return progress, progress_bar(progress)


# ---------------------------------------------------------------- UI

_initial = P.generate(P.preset_problem(DEFAULT_CHOICE), preset=DEFAULT_CHOICE)
_initial_spec = _spec_for(DEFAULT_CHOICE, "", "", "", "", "")
_initial_progress = conjecture_step({}, _initial.conjecture)

with gr.Blocks(title="MTE interface") as demo:
    gr.Markdown(
        "# MTE interface\n"
        "This app shows how a formula can be checked step by step.\n"
        "For students and teachers: it keeps the code, the test, and the proof separate.\n"
        "AI suggests; Lean checks; every claim stays separate."
    )
    progress_state = gr.State(_initial_progress)
    problem_state = gr.State(_problem_state(_initial, DEFAULT_CHOICE, _initial_spec))
    with gr.Row():
        problem_choice = gr.Dropdown(
            label="Problem", choices=[*P.PRESETS, P.CUSTOM_CHOICE], value=DEFAULT_CHOICE, scale=2
        )
        drop_choice = gr.Dropdown(
            label="Assumption to drop in the stress test", choices=_initial.drop_choices, value=_initial.drop, scale=1
        )
    with gr.Accordion("My own problem", open=True, visible=False) as custom_box:
        gr.Markdown(
            "Declare a formula `result = expression` using + - * / ^, numbers, variable names and "
            "sin cos tan exp log sqrt abs. One range per line (`x: 0..3`), one assumption per line (`0 <= k`)."
        )
        with gr.Row():
            custom_formula = gr.Textbox(label="Formula", value=P.CUSTOM_DEFAULT["formula"], scale=2)
            custom_mono = gr.Textbox(label="Monotone variable", value=P.CUSTOM_DEFAULT["mono"], scale=1)
            custom_direction = gr.Radio(
                label="Direction", choices=["increasing", "decreasing"], value=P.CUSTOM_DEFAULT["direction"], scale=1
            )
        with gr.Row():
            custom_ranges = gr.Textbox(label="Ranges (one per line)", lines=3, value=P.CUSTOM_DEFAULT["ranges"])
            custom_assumptions = gr.Textbox(label="Assumptions (one per line)", lines=3, value=P.CUSTOM_DEFAULT["assumptions"])
        btn_generate = gr.Button("Generate code from my problem")
    problem_status = gr.Markdown(elem_id="problem-status", value=f"Loaded **{md_escape(DEFAULT_CHOICE)}**: {md_escape(_initial.problem.formula)}.")
    conjecture = gr.Textbox(label="Problem / conjecture", lines=3, value=_initial.conjecture)
    with gr.Row():
        btn_load = gr.Button("Load demo")
        btn_all = gr.Button("Run all", variant="primary")
        btn_matlab = gr.Button("Run MATLAB")
        btn_python = gr.Button("Run Python")
        btn_lean = gr.Button("Run Lean")
        btn_stress = gr.Button("Stress test")
    progress_html = gr.HTML(progress_bar(_initial_progress))
    gr.Markdown(HONESTY_TEXT)
    with gr.Row():
        matlab_code = gr.Textbox(label="MATLAB / Octave code", lines=18, value=_initial.octave)
        python_code = gr.Textbox(label="Python code", lines=18, value=_initial.python)
        lean_code = gr.Textbox(label="Lean code", lines=18, value=_initial.lean)
    with gr.Accordion("Stress test Lean (editable)", open=False):
        with gr.Row():
            stress_attempt_code = gr.Textbox(label="Stronger claim: direct attempt (Lean should reject)", lines=12,
                                             value=_initial.stress_attempt)
            stress_cex_code = gr.Textbox(label="Counterexample: the stronger claim is false", lines=12,
                                         value=_initial.stress_cex)
    with gr.Row():
        matlab_meta = gr.Markdown("Ran with: not run yet")
        gr.Markdown("")
        lean_meta_md = gr.Markdown(lean_meta(None))
    with gr.Row():
        matlab_out = gr.Textbox(label="MATLAB / Octave output", lines=10, elem_id="matlab-out")
        python_out = gr.Textbox(label="Python output", lines=10, elem_id="python-out")
        lean_out = gr.HTML("<div>Not run yet</div>", elem_id="lean-out")
    with gr.Row():
        with gr.Column():
            gr.Markdown("**MATLAB / Octave plots (made in this run)**")
            matlab_plot = gr.HTML(PLOT_IDLE, elem_id="matlab-plot")
        with gr.Column():
            gr.Markdown("**Python plots (made in this run)**")
            python_plot = gr.HTML(PLOT_IDLE, elem_id="python-plot")
    stress_meta = gr.Markdown("**Stress test:** not run yet")
    stress_out = gr.HTML("", elem_id="stress-out")

    custom_inputs = [custom_formula, custom_ranges, custom_mono, custom_direction, custom_assumptions]
    problem_outputs = [custom_box, drop_choice, conjecture, matlab_code, python_code, lean_code,
                       stress_attempt_code, stress_cex_code, problem_state, problem_status, progress_state, progress_html,
                       matlab_meta, matlab_out, matlab_plot, python_out, python_plot, lean_meta_md, lean_out,
                       stress_meta, stress_out]

    problem_choice.change(fn=load_problem, inputs=[problem_choice, *custom_inputs], outputs=problem_outputs)
    btn_load.click(fn=load_problem, inputs=[problem_choice, *custom_inputs], outputs=problem_outputs)
    btn_generate.click(fn=load_problem, inputs=[problem_choice, *custom_inputs], outputs=problem_outputs)
    drop_choice.change(fn=change_drop, inputs=[drop_choice, problem_state],
                       outputs=[stress_attempt_code, stress_cex_code, problem_state])
    conjecture.input(fn=update_conjecture, inputs=[conjecture, progress_state], outputs=[progress_state, progress_html])

    btn_matlab.click(fn=run_matlab_button, inputs=[matlab_code, progress_state],
                     outputs=[matlab_meta, matlab_out, matlab_plot, progress_state, progress_html])
    btn_python.click(fn=run_python_button, inputs=[python_code, progress_state],
                     outputs=[python_out, python_plot, progress_state, progress_html])
    btn_lean.click(fn=run_lean_button, inputs=[lean_code, progress_state],
                   outputs=[lean_meta_md, lean_out, progress_state, progress_html])
    btn_all.click(
        fn=run_all,
        inputs=[conjecture, matlab_code, python_code, lean_code, progress_state],
        outputs=[matlab_meta, matlab_out, matlab_plot, python_out, python_plot, lean_meta_md, lean_out,
                 progress_state, progress_html],
    )
    btn_stress.click(fn=run_stress_test, inputs=[stress_attempt_code, stress_cex_code, problem_state, progress_state],
                     outputs=[stress_meta, stress_out, progress_state, progress_html])

if __name__ == "__main__":
    # NALI_SHARE=1 creates a public link (share=True) for reviewers. The code boxes run arbitrary code on
    # this PC, so protect a shared app with NALI_AUTH="user:password".
    share = os.environ.get("NALI_SHARE", "0").lower() in {"1", "true", "yes"}
    auth_env = os.environ.get("NALI_AUTH", "")
    auth = tuple(auth_env.split(":", 1)) if ":" in auth_env else None
    if share and not auth:
        print("WARNING: public link without NALI_AUTH; anyone with the link can run code on this PC.")
    demo.launch(
        server_name=os.environ.get("GRADIO_SERVER_NAME", "127.0.0.1"),  # Colab proxy: set to 0.0.0.0
        server_port=int(os.environ.get("GRADIO_SERVER_PORT", "7860")),
        share=share,
        auth=auth,
    )
