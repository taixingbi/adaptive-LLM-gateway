# Related work

Status: initial review, 2026-12-06.

Every entry is marked as either:
- **[checked]**: bibliographic details and the summarised claim were confirmed by a web search in this session; for most entries that means the abstract or a summary, not the full text;
- **[recalled]**: written from memory, to be checked against the full text before any submission.

Nothing below is used as evidence for the P3 hypotheses. The managed-serving paper is architectural motivation only.

## 1. Managed LLM inference: why temporal variation is plausible

- **[checked] "Taming Inference Workloads at Global Scale: Foundation Model Serving in Amazon Bedrock", SOSP 2026**, pp. 52–64 of the proceedings ([ACM DL](https://dl.acm.org/doi/proceedings/10.1145/3830418)).
  - Describes Bedrock's Workload Management System (WLM) across more than 30 regions. Its five subsystems are admission control, traffic classification, cross-region routing, request scheduling and orchestration.
  - Capacity is grouped into logical pools bounded by geography and model placement.
  - Admission and routing use local or cached state. Quota usage is reconciled across regions periodically, and routing weights are refreshed outside the request path ("bounded inconsistency").
  - *Relevance to P3:* a serving system with shared pools, cross-region routing and periodically refreshed state *could* show time-varying latency for an unchanged client workload.
  - *Limits:* the paper does not show that P3's measurements will vary, and P3 cannot observe WLM state. Client-side latency is never used to infer routing decisions or other customers' traffic. Only the abstract and a third-party summary were read: [reading notes](https://paper.lingyunyang.com/reading-notes/conference/sosp-2026), [SOSP'26 list](https://pchaigno.github.io/academic/2026/08/03/sosp-2026-papers.html).
- **[recalled] LLM serving engines.** These are the mechanisms whose behaviour under shared load makes per-request latency depend on concurrent traffic: batching, KV-cache management, prefill/decode interference.
  - Orca: iteration-level scheduling (Yu et al., OSDI 2022).
  - vLLM / PagedAttention (Kwon et al., SOSP 2023).
  - Sarathi-Serve (Agrawal et al., OSDI 2024).
  - DistServe (Zhong et al., OSDI 2024).
  - Splitwise (Patel et al., ISCA 2024).
- **[checked] Etalon (Agrawal et al., arXiv 2407.07000;** code under the name Metron; [paper](https://arxiv.org/abs/2407.07000)).
  - Argues that TTFT, TBT and TPOT alone miss the user experience. Proposes the fluidity index and the fluid token generation rate.
  - Includes a black-box benchmarking mode and a capacity search under an SLO.
  - *Relevance:* metric definitions (TTFT and TPOT here) and SLO-constrained capacity, the topic of P3.2.

## 2. Temporal variability of LLM APIs (closest prior work)

- **[checked, snippet only] "What Limits Agentic Systems Efficiency?" (arXiv 2510.16276).**
  - Called several LLM APIs once an hour for five days.
  - Reports day-to-day variation in latency, and that larger models are sometimes faster than smaller ones because of that variation.
  - Reports a regional spread in the latency coefficient of variation, and lower latency and variance with priority processing.
  - *Relevance:* direct precedent for time-varying API latency.
  - *How P3 differs:*
    - an open-loop fixed workload with a contemporaneous low-load baseline in every window;
    - 30-minute resolution;
    - streaming TTFT and TPOT;
    - SLO goodput;
    - window-level statistics;
    - an explicit false-regression analysis.
- **[checked, snippet only] arXiv 2404.13082** (LLM cascades under a budget): records API latency over a day and attributes short-term swings to network congestion or inference time.
- **[checked, snippet only] arXiv 2305.02440** ("Cheaply Evaluating Inference Efficiency Metrics for Autoregressive Transformer APIs"): reports that contention on API servers raises observed runtime, which motivates separating idealized runtime from observed runtime.
- **Own prior measurements** (this repository, `papers/safe_capacity_learning/docs/REVISED_RESEARCH_RESULTS.md`).
  - At ≤ 16 RPS over about 2.7 h on one evening, Nova Micro showed no provider errors and no load-dependent latency.
  - It showed rare stalls of about 10 s (0.05% of requests) that hit independent clients at the same moment.
  - This is why P3 expects small but non-zero temporal effects, and why it cannot assume they exist.

## 3. Cloud performance variability and reproducibility

- **[checked] Uta et al., "Is Big Data Performance Reproducible in Modern Cloud Networks?", NSDI 2020** ([USENIX](https://www.usenix.org/conference/nsdi20/presentation/uta)).
  - Petabyte-scale measurements of cloud network variability. Finds that QoS mechanisms do not remove it and can amplify it, and that big-data workloads show poor predictability and replicability.
  - Its survey of 44 systems papers found that cloud variability is largely disregarded.
  - *Relevance:* precedent for "identical workload, different time, different result" and for reporting guidelines.
- **[checked] Laaber, Scheuner, Leitner, "Software Microbenchmarking in the Cloud. How Bad is it Really?", Empirical Software Engineering 24(4), 2019** ([preprint](https://peerj.com/preprints/3507)).
  - Repeating experiments on the same instances in randomized order lets smaller slowdowns be detected.
  - Rank-based tests (Wilcoxon) are compared with alternatives.
  - *Relevance:* the randomized, time-blocked design of P3.3, and the naive per-request test (N1) used in P3's A/A analysis.
- **[recalled] Abedi and Brecht, "Conducting Repeatable Experiments in Highly Variable Cloud Computing Environments", ICPE 2017.** Proposes randomized multiple interleaved trials (RMIT) so that temporal variation does not masquerade as a treatment difference. This is the methodological template for P3.3's comparison of sequential and randomized benchmarking.
- **[recalled]**
  - Schad, Dittrich, Quiané-Ruiz, "Runtime Measurements in the Cloud: Observing, Analyzing, and Reducing Variance", PVLDB 3(1), 2010.
  - Iosup, Yigitbasi, Epema, "On the Performance Variability of Production Cloud Services", CCGrid 2011. Reports time-of-day and day-of-week patterns in production services.
  - Leitner and Cito, "Patterns in the Chaos: A Study of Performance Variation and Predictability in Public IaaS Clouds", ACM TOIT 2016.
  - Maricq et al., "Taming Performance Variability", OSDI 2018.
- **[recalled] Benchmarking methodology.**
  - Hoefler and Belli, "Scientific Benchmarking of Parallel Computing Systems", SC 2015: report variability, use nonparametric CIs, avoid summarising with means.
  - Kalibera and Jones, "Rigorous Benchmarking in Reasonable Time", ISMM 2013: hierarchical random effects and choosing repetitions at each level. This is the basis of P3's window-level unit of analysis and ICC.

## 4. Performance-regression detection

- **[checked] Daly et al., "The Use of Change Point Detection to Identify Software Performance Regressions in a Continuous Integration System", ICPE 2020 (MongoDB)** ([arXiv 2003.00584](https://arxiv.org/abs/2003.00584)).
  - Threshold alerts produced false positives on noisy tests. E-Divisive change-point detection cut false positives and caught smaller regressions.
  - *Relevance:* the threshold detector (N2) in P3's A/A analysis mirrors the practice they replaced. Change-point detection over longitudinal data is a candidate method for P3.4.
- **[checked, snippet only] Daly, "Creating a Virtuous Cycle in Performance Testing at MongoDB", ICPE 2021** ([arXiv 2101.10231](https://arxiv.org/abs/2101.10231)): operational experience after deployment.

## 5. What P3 adds

Prior LLM-API measurements report that latency varies over time. P3 asks whether that variation is large enough, relative to the uncertainty inside one window, to make benchmark conclusions wrong: false regressions and ranking reversals. It also asks whether a contemporaneous low-load baseline probe corrects for it.

P3.0 answers this for one model, one region and one day only. It makes no claim of recurring daily structure; that needs P3.1.

## To do before any paper

1. Read the full text of the SOSP 2026 Bedrock paper and of arXiv 2510.16276.
2. Check every **[recalled]** entry against its source.
3. Search for 2025–2026 work on benchmarking LLM APIs and on LLM inference performance regression testing.
