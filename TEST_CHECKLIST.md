# Test checklist

## System 1
1. Open the app on port 7860 (or `$env:GRADIO_SERVER_PORT`).
2. Run `.venv\Scripts\python -m pytest -q` (fast) and `-m slow -v` (Lean compilation); all pass.
3. For each preset (Beam, Ohm, Hooke): pick it in **Problem** and confirm all six code boxes change
   (conjecture, MATLAB, Python, Lean, and both stress-test Lean boxes in the accordion).
4. Press **Run all**: Observe turns green only if Octave exits 0, and only the `<key>_observe.png` made in this run is shown.
5. Python turns Test green only on exit code 0; the output prints R², number of checks, supporting checks and support fraction.
6. Verify turns green only when Lean accepts without `sorry`. Put `sorry` in the Lean box: the result is amber, "NOT a proof".
7. Break the Lean code (e.g. a typo): the output shows the real first error line, with full output under "Full Lean output".
8. Press **Stress test**: the counterexample proof is accepted, the direct `nlinarith` attempt is rejected, and the
   message names the dropped assumption and the counterexample values. Edit the counterexample box so it fails and
   confirm the message changes to "Lean did NOT accept the counterexample proof".
9. Pick **My own problem**, enter `F = k*x^2`, ranges `k: 1..5`, `x: 0..3`, assumption `0 <= x`, and generate;
   Run all gives a Lean skeleton with sorry (amber) and the stress test finds a counterexample.
10. Enter an invalid formula such as `y = __import__('os')`: a readable error is shown and nothing is run.
11. Change a Python/Octave script so it saves no PNG: no stale plot is shown (an open figure is auto-saved).
12. Save full-page screenshots to `outputs\mte_*.png`.
