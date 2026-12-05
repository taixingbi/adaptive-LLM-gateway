"""Capacity-error research phase (2026-12-05): hidden provider capacity pressure.

Modules:
  evidence  raw-evidence manifests (sha256, sizes, line counts) and checkpoint checks
  audit     P0 audit of the window-2 HTTP 503 "Service capacity limit" errors (exploratory data)
  stats     paired permutation / sign tests, risk differences, cluster bootstrap, power simulation
  designs   seeded schedules for E1-R, E1-D, E1-S and the E2 pilot (offline, no AWS)
  budget    token / request / cost / runtime estimates and quota headroom checks
  analysis  pre-registered E1-R and E2 analyses on the request-event schema
  figures   reproducible figures (one axis, fixed palette)
  runner    gated AWS executor: refuses to run without an approved campaign budget file
"""
