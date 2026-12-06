"""P3: Temporal variability in black-box LLM serving (independent study).

Modules
    paths     repository paths; makes the validated phase-2 client importable (reused in place)
    workload  prompt corpus (~1,000 input tokens) and deterministic open-loop schedules
    budget    worst-case cost/token/request arithmetic and the campaign ledger guard
    window    one measurement window (warm-up, baseline probe, fixed-load benchmark) in its own process
    runner    gated, resumable 48-window campaign scheduler + preflight + calibration
    analysis  window aggregates and the pre-registered temporal analyses (RQ1-RQ4)
    figures   Figures 1-8 (real data) and the labelled synthetic validation set
    synth     synthetic event generator (validation only; every event carries synthetic=True)
"""
