# P3.1 related work

Status: 2026-12-07. This file builds on P3.0's review (`../p3_temporal_variability/docs/RELATED_WORK.md`), which isn't repeated here. Entries are marked **[checked]** (confirmed by a web search in this session; abstract or summary only, not the full text) or **[recalled]** (to be checked before any submission).

## 1. Capacity under an SLO (P3.1-A)

- **[checked] DistServe (Zhong et al., OSDI 2024)** ([USENIX](https://www.usenix.org/conference/osdi24/presentation/zhong-yinmin), [arXiv 2401.09670](https://arxiv.org/abs/2401.09670)).
  - Defines per-GPU *goodput* as the maximum request rate served while meeting an SLO-attainment target, for example 90%, with separate TTFT and TPOT SLOs.
  - *Use in P3.1:* C_ref(W) uses the same construct, the highest offered rate meeting the SLO-attainment target (95% here). It's measured black-box, per client and account, so it is not a GPU capacity.
- **[checked in P3.0] Etalon (Agrawal et al., arXiv 2407.07000):** black-box benchmarking and capacity search under an SLO. Precedent for an open-loop rate ladder with SLO-based pass and fail.
- **[recalled] Sarathi-Serve (OSDI 2024) and vLLM (SOSP 2023):** prefill/decode interference and batching make TTFT and TPOT load-dependent. This is why input-heavy (prefill) and output-heavy (decode) workloads might differ in temporal sensitivity (RQ2). The mechanisms aren't observable here; they motivate the question only.
- **Own prior data** (`../safe_capacity_learning/docs/REVISED_RESEARCH_RESULTS.md`, `AWS_QUOTA_SEMANTICS.md`):
  - no SLO boundary up to 16 RPS;
  - AWS's reservation rule, input + max_tokens at request start with unused tokens returned at the end;
  - burndown 1 for Nova Micro.

  Together these motivate the quota-safe ceiling and the two-sided capacity labels (boundary or lower bound).

## 2. Randomized order and contemporaneous baselines (RQ5)

- **[checked] Abedi and Brecht, "Conducting Repeatable Experiments in Highly Variable Cloud Computing Environments", ICPE 2017 (short paper, pp. 287–292)** ([PDF](https://research.spec.org/icpe_proceedings/2017/proceedings/p287.pdf), [DOI 10.1145/3030207.3030229](https://unpaywall.org/10.1145%2F3030207.3030229)).
  - Using EC2 traces, it shows that common comparison methods are unreliable under cloud variability, and recommends **randomized multiple interleaved trials (RMIT)**.
  - *Use:* P3.1's counterbalanced, randomized condition order is a constrained form of RMIT (a Williams square, so no fixed neighbours or positions). The full text wasn't read, so the exact RMIT procedure is still to be checked.
- **[checked] Bulej, Horký, Tůma, Farquet, Prokopec, "Duet Benchmarking: Improving Measurement Accuracy in the Cloud", ICPE 2020** ([arXiv 2001.05811](https://arxiv.org/abs/2001.05811), [DOI 10.1145/3358960.3379132](https://explorer.cuni.cz/publication/589882?lang=en)).
  - Running the two compared artifacts at the same time on the same machine, and comparing their *relative* performance, cuts the effect of shared-environment interference.
  - *Use:* P3.1's same-session reference probe and the C2 difference-in-differences detector are a sequential, black-box relative of the duet idea. P3.1 tests whether it works for a remote API, where the two runs share only the time, not the machine.
  - *Correction:* my memory had placed this paper in *Empirical Software Engineering*; the search shows ICPE 2020.
- **[checked in P3.0] Laaber, Scheuner and Leitner, EMSE 2019:** randomized repeated trials on the same instances detect smaller slowdowns. Rank tests are compared (detector N1).

## 3. Load-dependent variability

- **[recalled]** Queueing theory: as utilization approaches 1, the variance of waiting time grows faster than its mean (Kingman's approximation). This is a generic reason to expect amplification near capacity (RQ1). It isn't evidence for a black-box API: the provider's utilization isn't observable, and C_ref may be a quota limit rather than a utilization limit.

## 4. What P3.1 adds

Prior LLM-API measurements report time-varying latency at a single, usually low, load. P3.1 measures the same unchanged workloads at three loads relative to a measured SLO capacity, for four input and output shapes, with randomized order and contemporaneous probes. It asks:
- whether temporal variability grows near capacity;
- whether it differs between prefill-heavy and decode-heavy work;
- how that changes false regressions in benchmarking.

## To do before any paper

1. Read the full texts of Abedi and Brecht (2017) and Bulej et al. (2020).
2. Check the **[recalled]** entries.
3. Search for 2025–2026 work on black-box LLM API capacity measurement.
