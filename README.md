# System 1 MTE interface

## What this is
A Windows-native Gradio app for the MTE (Observe, Test, Conjecture, Verify, Stress test) demo. It has:
- a **Problem** dropdown: Beam bending σ = M·c/I, Ohm's law V = I·R, Hooke's law F = k·x, or **My own problem**
- one problem/conjecture box
- three code boxes (MATLAB/Octave, Python, Lean) and three outputs, one per code box
- an accordion with the two editable stress-test Lean files (direct attempt and counterexample)
- a progress strip driven by real results, and a short honesty panel

Choosing a problem fills **all** boxes: conjecture, MATLAB/Octave, Python, Lean proof and both stress-test Lean files.

## How to set up (new Windows machine)
1. Install Python 3.11 (https://www.python.org/downloads/).
2. Optional, for the Observe step: install GNU Octave (https://octave.org/download) or MATLAB.
   Without it the app says MATLAB/Octave is not available and the other steps still work.
3. Optional, for the Verify and Stress test steps: install Lean with elan
   (https://lean-lang.org/install/), then download the prebuilt Mathlib files (a few GB, once):
   ```powershell
   cd mte_lean
   lake exe cache get
   cd ..
   ```
4. Create the Python environment in this folder:
   ```powershell
   py -3.11 -m venv .venv
   .\.venv\Scripts\python -m pip install -r requirements.txt
   ```

## How to run
Open PowerShell in this folder:
```powershell
.\.venv\Scripts\python app.py
```
Then open http://127.0.0.1:7860. If port 7860 is busy, set another one first:
`$env:GRADIO_SERVER_PORT = "7870"`.

To share with a team (public `*.gradio.live` link, valid while this PC runs the app, up to 1 week):
```powershell
$env:NALI_SHARE = "1"; $env:NALI_AUTH = "team:choose-a-password"
.\.venv\Scripts\python app.py
```
Always set `NALI_AUTH`: the code boxes run any Python/Octave code on this PC.

## My own problem
Pick **My own problem**, fill in the form, then press **Generate code from my problem**:

| Field | Example |
| --- | --- |
| Formula (`result = expression`) | `F = k*x^2` |
| Ranges, one per line | `x: 0..3` and `k: 1..5` |
| Monotone variable | `x` |
| Direction | increasing / decreasing |
| Assumptions, one per line | `0 <= x` and `0 <= k` |

The formula is parsed with Python `ast` against a whitelist (+ - * / ^, numbers, names, sin cos tan exp log
sqrt abs). It is never passed to `eval`/`exec`. From the declaration the app generates:
- Octave/MATLAB code that plots the result against the monotone variable at 3 context values and saves
  `outputs\<key>_observe.png`
- Python code: 3000 samples in the given ranges, 0.5% relative noise, an MLP fit, and monotonicity checks
  over 40 random contexts × 60 values of the monotone variable (tolerance 1e-3 of the prediction range).
  It prints R², the number of checks, the number supporting and the support fraction, and saves `outputs\<key>_fit.png`
- a Lean skeleton ending in `sorry` (polynomial/rational formulas only; otherwise the Lean box explains why)
- for the stress test (choose **Assumption to drop**): a search over whole numbers -3..3 for a counterexample,
  a Lean proof that the stronger claim is false (`intro hall; have hcx := hall … (by norm_num) …; norm_num at hcx`),
  and a direct `nlinarith` attempt that Lean should reject

## How results are judged
| Step | Green only when |
| --- | --- |
| Observe | Octave/MATLAB exited with code 0 |
| Test | Python exited with code 0 |
| Conjecture | the conjecture box is not empty |
| Verify | Lean accepted the file **and** it uses no `sorry` (sorry = amber, "NOT a proof") |
| Stress test | Lean accepted the counterexample proof |

Each Lean result is one of: accepted, accepted with sorry (NOT a proof), rejected (the first error line is shown,
with full output in a collapsed section), timed out, or not available. Timeouts and a missing Lean are never cached.
Lean checks one file at a time, because parallel runs failed on this machine with "failed to read file …olean".
The first Lean run after a reboot can take several minutes while Mathlib loads (default timeout 900 s,
change it with `MTE_LEAN_TIMEOUT`).

Plots: after each stage the app shows only PNGs created or modified during that stage. If the code leaves a
figure open without saving it, the app saves it (`octave_autosave.png` / `python_autosave_<n>.png`).

## What it tries to use
1. MATLAB Engine if installed
2. `octave-cli`, found via `OCTAVE_EXECUTABLE`, then `PATH`, then
   `C:\Program Files\GNU Octave\*\mingw64\bin` and `%LOCALAPPDATA%\Programs\GNU Octave\*\mingw64\bin`
3. Otherwise a clear message that MATLAB/Octave is not available

Lean/Lake are found on `PATH`, then in `~\.elan\bin`. Lean files are checked inside `mte_lean\` with `lake env lean`.

## Tests
```powershell
.\.venv\Scripts\python -m pytest -q            # fast tests: parser, classification, search, generated code
.\.venv\Scripts\python -m pytest -m slow -v    # Lean compilation of every preset and generated file (~1-2 min each)
```

## Files
- app.py: Gradio app, runners, Lean classification, progress
- problems.py: presets, safe formula parser, code generators, counterexample search
- tests/: pytest tests (Lean compilation tests are marked `slow`)
- samples/: beam demo code for MATLAB, Python, Lean (proof and counterexample)
- mte_lean/: Lean project with Mathlib
- outputs/: plots the app saves while it runs; outputs/mte_*.png are screenshots of the app
