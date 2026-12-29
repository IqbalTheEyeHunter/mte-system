"""Streamlit interface for the MTE app. Run with: streamlit run streamlit_app.py"""
from __future__ import annotations

import hmac

import streamlit as st

import mte_core as M
import problems as P

st.set_page_config(page_title="MTE interface", layout="wide")
S = st.session_state
CUSTOM_KEYS = {"formula": "formula", "ranges": "ranges", "mono": "mono",
               "direction": "direction", "assumptions": "assumptions"}


def require_password() -> None:
    """The code boxes run any code on the server, so nothing is shown without the password."""
    if S.get("signed_in"):
        return
    try:
        expected = str(st.secrets["APP_PASSWORD"])
    except (KeyError, FileNotFoundError):
        expected = ""
    if not expected:
        st.error("No password is set. Add APP_PASSWORD in the app's Secrets settings.")
        st.stop()
    st.title("MTE interface")
    typed = st.text_input("Password", type="password")
    if typed and hmac.compare_digest(typed.encode(), expected.encode()):
        S.signed_in = True
        st.rerun()
    if typed:
        st.error("Wrong password.")
    st.stop()


def load() -> None:
    """Fill every code box from the chosen problem."""
    choice = S.choice
    spec = M._spec_for(choice, *(S[k] for k in CUSTOM_KEYS))
    try:
        g = M._build(choice, spec)
    except (P.FormulaError, P.NotRational) as exc:
        S.status = f"**Could not use this problem:** {M.md_escape(str(exc))}"
        return
    status = f"Loaded **{M.md_escape(choice)}**: {M.md_escape(g.problem.formula)}."
    if g.note:
        status += f"  \nStress test: {M.md_escape(g.note)}"
    if not g.problem.is_rational:
        status += "  \nLean: no statement generated (formula is not polynomial/rational); see the Lean box."
    S.problem = M._problem_state(g, choice, spec)
    S.status = status
    S.drop_choices, S.drop = g.drop_choices, g.drop
    S.conjecture, S.matlab, S.python, S.lean = g.conjecture, g.octave, g.python, g.lean
    S.attempt, S.cex = g.stress_attempt, g.stress_cex
    S.progress = M.conjecture_step({}, g.conjecture)
    S.results = {}  # results of the previous problem would be misleading


def change_drop() -> None:
    state = S.problem
    if not S.drop or S.drop == state.get("drop"):
        return
    try:
        g = M._build(state["choice"], state["spec"], S.drop)
    except (P.FormulaError, P.NotRational):
        return
    S.attempt, S.cex = g.stress_attempt, g.stress_cex
    S.problem = M._problem_state(g, state["choice"], state["spec"])


def change_conjecture() -> None:
    S.progress = M.conjecture_step(S.progress, S.conjecture)


def run_observe() -> None:
    meta, text, plots, S.progress, _ = M.run_matlab_button(S.matlab, S.progress)
    S.results["observe"] = (meta, text, plots)


def run_test() -> None:
    text, plots, S.progress, _ = M.run_python_button(S.python, S.progress)
    S.results["test"] = (text, plots)


def run_verify() -> None:
    meta, html, S.progress, _ = M.run_lean_button(S.lean, S.progress)
    S.results["verify"] = (meta, html)


def run_stress() -> None:
    meta, html, S.progress, _ = M.run_stress_test(S.attempt, S.cex, S.problem, S.progress)
    S.results["stress"] = (meta, html)


require_password()

# Streamlit forgets the value of a widget that is hidden, so re-assign the custom fields on every run.
for key in CUSTOM_KEYS:
    S[key] = S.get(key, P.CUSTOM_DEFAULT[key])
if "choice" not in S:
    S.choice = M.DEFAULT_CHOICE
if "problem" not in S:
    load()

st.title("MTE interface")
st.write("This app shows how a formula can be checked step by step. "
         "For students and teachers: it keeps the code, the test, and the proof separate.  \n"
         "AI suggests; Lean checks; every claim stays separate.")

left, right = st.columns([2, 1])
left.selectbox("Problem", [*P.PRESETS, P.CUSTOM_CHOICE], key="choice", on_change=load)
right.selectbox("Assumption to drop in the stress test", S.drop_choices, key="drop", on_change=change_drop)

if S.choice == P.CUSTOM_CHOICE:
    with st.expander("My own problem", expanded=True):
        st.write("Declare a formula `result = expression` using + - * / ^, numbers, variable names and "
                 "sin cos tan exp log sqrt abs. One range per line (`x: 0..3`), one assumption per line (`0 <= k`).")
        st.text_input("Formula", key="formula")
        st.text_input("Monotone variable", key="mono")
        st.radio("Direction", ["increasing", "decreasing"], key="direction", horizontal=True)
        st.text_area("Ranges (one per line)", key="ranges")
        st.text_area("Assumptions (one per line)", key="assumptions")
        st.button("Generate code from my problem", on_click=load)

st.markdown(S.status)
st.text_area("Problem / conjecture", key="conjecture", on_change=change_conjecture)

cols = st.columns(6)
cols[0].button("Load demo", on_click=load, use_container_width=True)
clicked = {
    name: col.button(label, use_container_width=True, type="primary" if name == "all" else "secondary")
    for col, (name, label) in zip(cols[1:], [("all", "Run all"), ("observe", "Run MATLAB"), ("test", "Run Python"),
                                             ("verify", "Run Lean"), ("stress", "Stress test")])
}
progress_area = st.empty()
progress_area.html(M.progress_bar(S.progress))
st.markdown(M.HONESTY_TEXT)

for col, label, key in zip(st.columns(3), ["MATLAB / Octave code", "Python code", "Lean code"],
                           ["matlab", "python", "lean"]):
    col.text_area(label, key=key, height=420)

with st.expander("Stress test Lean (editable)"):
    a, b = st.columns(2)
    a.text_area("Stronger claim: direct attempt (Lean should reject)", key="attempt", height=280)
    b.text_area("Counterexample: the stronger claim is false", key="cex", height=280)

for name, action, message in [("observe", run_observe, "Running MATLAB / Octave…"),
                              ("test", run_test, "Running Python…"),
                              ("verify", run_verify, "Running Lean…")]:
    if clicked[name] or clicked["all"]:
        with st.spinner(message):
            action()
        progress_area.html(M.progress_bar(S.progress))
if clicked["stress"]:
    with st.spinner("Running the stress test…"):
        run_stress()
    progress_area.html(M.progress_bar(S.progress))

observe, test, verify = st.columns(3)
with observe:
    st.subheader("MATLAB / Octave output")
    if "observe" in S.results:
        meta, text, plots = S.results["observe"]
        st.write(meta)
        st.code(text, language=None)
        st.html(plots)
    else:
        st.write("Not run yet")
with test:
    st.subheader("Python output")
    if "test" in S.results:
        text, plots = S.results["test"]
        st.code(text, language=None)
        st.html(plots)
    else:
        st.write("Not run yet")
with verify:
    st.subheader("Lean output")
    if "verify" in S.results:
        meta, html = S.results["verify"]
        st.markdown(meta)
        st.html(html)
    else:
        st.write("Not run yet")

st.subheader("Stress test")
if "stress" in S.results:
    meta, html = S.results["stress"]
    st.markdown(meta)
    st.html(html)
else:
    st.write("Not run yet")
