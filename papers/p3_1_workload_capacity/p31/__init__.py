"""P3.1: workload-aware temporal capacity variability (independent study; follows P3.0).

Modules
    paths     repository paths; makes the validated client (safe_capacity_learning) and P3.0 helpers importable
    workload  four workload profiles (W1-W4), prompts, open-loop ramp/steady schedules, quota-safe ceilings
    sweep     P3.1-A capacity calibration: step classification and the bounded ladder/refine/confirm logic
    design    P3.1-B/C: load levels, measurement duration solver, counterbalanced 72-session schedule
    budget    calibration and campaign token/cost estimates (expected and worst case); ledger guard
    session   multi-process open-loop executor of one step or session (bounded concurrency, no retries)
    runner    gated, resumable runner: preflight, workload calibration, sweep, freeze, campaign, heartbeat
    analysis  step/session summaries, capacity curves and the pre-registered statistics (RQ1-RQ5)
    synth     synthetic sweep and campaign generator (validation only; every event carries synthetic=True)
    figures   Figures 1-10 (real data) and the labelled synthetic validation set
"""
