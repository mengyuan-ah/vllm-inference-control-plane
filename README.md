# vLLM inference control plane lab

[![CPU checks](https://github.com/mengyuan-ah/vllm-inference-control-plane/actions/workflows/ci.yml/badge.svg)](https://github.com/mengyuan-ah/vllm-inference-control-plane/actions/workflows/ci.yml)

An experimental control plane and measurement suite for operating two vLLM replicas under
latency SLOs. The project combines an OpenAI-compatible streaming gateway with controlled GPU
experiments for routing, admission, overload, failover, and slow-replica recovery.

This is a bounded research project, not a production service. Its value is in the implementation,
measurement discipline, failure semantics, and evidence-backed conclusions.

## Try it in 60 seconds

No GPU, model weights, or vLLM installation required.

```bash
git clone https://github.com/mengyuan-ah/vllm-inference-control-plane.git
cd vllm-inference-control-plane
python3.12 -m venv .venv
.venv/bin/pip install -e '.[dev]'
make demo
```

The demo starts two deterministic OpenAI-compatible fake replicas and runs the canonical gateway
through routing, overload, and streaming-failover scenarios. It exercises the same gateway
implementation used by the GPU experiments; fake replicas are used only so the control-plane
behavior can be reproduced locally without GPUs. The demo illustrates mechanisms, while the
[measured results](docs/results.md) remain the source for GPU performance claims.

## System at a glance

```mermaid
flowchart TD
    Client["Client SSE Request (POST /v1/completions)"] --> Validate["Validate & Estimate Work (alpha * in + beta * out)"]
    Validate --> Admit{"Admission & Count Gate"}
    Admit -->|"No serving replica"| Err503["HTTP 503 no_healthy_replica"]
    Admit -->|"Count / queue limit or timeout"| Err429["HTTP 429 overload shed"]
    Admit -->|"Atomic select + reserve"| Dispatch["Dispatch to Serving Replica (Healthy / Degraded / Recovering)"]

    Dispatch --> Boundary{"First Non-Empty Content Token?"}
    Boundary -->|"Failure BEFORE first content (<=1 retry)"| Retry["Release + Passive Failure + Alternate-Replica Failover"]
    Retry --> Dispatch
    Boundary -->|"Content token observed"| Stream["Prefill Work Released · Forward Raw SSE (No Unsafe Replay)"]
    Stream -->|"Mid-stream error"| SSEErr["SSE event: error + Final Release"]
    Stream -->|"Stream [DONE]"| Done["Final Release + TTFT/Recovery Observation"]

    subgraph Lifecycle["Per-Replica 5-State Lifecycle (Generation & Epoch Fenced)"]
        direction LR
        Healthy["Healthy (full headroom)"] -->|"4x TTFT > 350 ms"| Degraded["Degraded (reduced headroom)"]
        Degraded -->|"4x TTFT < 200 ms"| Healthy
        Healthy -->|"Passive or /health failure"| Unhealthy["Unhealthy (excluded)"]
        Degraded -->|"Passive or /health failure"| Unhealthy
        Recovering["Recovering (capped headroom)"] -->|"Passive or /health failure"| Unhealthy
        Unhealthy -->|"/health 200 threshold"| HalfOpen["HalfOpen (excluded · readiness probe)"]
        HalfOpen -->|"1-token inference probe ok"| Recovering
        HalfOpen -->|"Probe failed"| Unhealthy
        Recovering -->|"4 request successes"| Healthy
    end
```

The gateway preserves streamed Server-Sent Events and treats the first non-empty content token as
its replay-safety boundary. Experiments use fixed workloads, open-loop arrival schedules, frozen
protocols, and client-observed TTFT, TPOT, and end-to-end latency.

## What is implemented

- OpenAI-compatible streaming proxy for `/v1/completions`
- Atomic replica selection and two-stage reservation accounting (prefill release + final release)
- Count- and work-based headroom limits with bounded FIFO queueing and fail-fast count admission
- Round-robin and outstanding-work-aware routing
- One alternate-replica retry before non-empty content; no unsafe replay after content
- Epoch- and generation-fenced `Healthy`, `Degraded`, `Unhealthy`, `HalfOpen`, and `Recovering` states
- Windowed backend-TTFT hysteresis slow-replica detection and headroom throttling
- Bounded in-memory telemetry ring buffers (`collections.deque`) and lightweight `aiohttp`-only core install
- Deterministic fake backends, CPU-only integration tests, open-loop experiment harnesses, and evidence audits

## Selected measured results

**Controlled lab setup & per-request SLOs:**
- **Model & hardware:** `Qwen/Qwen3-4B-Instruct-2507` on `2× NVIDIA RTX 4090` (one independent vLLM replica per GPU, prefix caching disabled)
- **Canonical interactive workload:** `1024 input / 128 output` tokens under open-loop arrivals (E5 additionally evaluated a mixed standard/prefill-heavy/decode-heavy trace)
- **Strict per-request SLOs (all three required for an SLO success):** `TTFT ≤ 250 ms`, `TPOT ≤ 15 ms/tok`, `E2E ≤ 2 s`

| Study | Controlled result | Engineering takeaway |
| --- | --- | --- |
| **E1** Gateway overhead | Mean added TTFT `+7.870 ms`; E2E `+8.140 ms` at `1 req/s` | Negligible control-plane tax on the streaming path at low load |
| **Phase 1** Single-replica knee | `2.5 req/s` passed; `3.0 req/s` breached TPOT/E2E (`1,402.8 tok/s` peak at `c=32`) | Interactive SLO capacity sits well below peak closed-loop token throughput |
| **E5** Work-aware routing | Work imbalance dropped `6.01% → 1.74%` at `4 req/s`, but p95 TTFT rose `+69–71 ms` (and p95 TPOT worsened) | Balancing estimated token work alone does not guarantee better tail latency |
| **E6** Gateway FIFO queueing | At `6 req/s`, SLO successes fell from `768/768` (unbounded) to `611/768` (cap) and `25/768` (cap + FIFO queue) | Holding overload in a gateway FIFO queue burns the 250 ms TTFT budget before dispatch, motivating fail-fast admission |
| **E8** Overload admission | At `10 req/s`, SLO successes rose `63/768 → 624/768` (`0.82 → 8.13 req/s`); at `11 req/s`, `47/768 → 570/768` (`0.67 → 8.16 req/s`) | Fail-fast inflight-count admission (`<8`/replica) prevented vLLM queue collapse and preserved ~10–12× SLO goodput |
| **E9** Bursty overload | Mean bursty goodput gain `+1.25 req/s` (`+38.5%`) with a `43.75%` rejection trade-off | Admission gain scales with burst concentration rather than average rate alone |
| **E10** Replica crash/failover | Control `540/540`; fault `534/540` SLO successes; `0` dispatches to excluded replica | Pre-content failover and generation-fenced exclusion preserved survivor continuity |
| **E11** Gray-failure slowdown | Slow-window target share cut `50.0% → 19.3%`; pooled SLO successes rose `675/810 → 758/810` (`3/3` recovery cycles completed) | Backend-TTFT hysteresis shifted load away from the delayed replica while retaining trickle probes to detect recovery |

Every result is scoped to its recorded model, hardware, request shape, arrival pattern, and protocol.
See [results and limitations](docs/results.md) before reusing a number.

![E8 overload SLO goodput](artifacts/charts/phase2-e8-overload-goodput.svg)

![E11 slow-replica traffic share and SLO goodput](artifacts/charts/phase2-e11-slow-replica-mitigation.svg)

## Repository map

- [`src/gateway`](src/gateway) — canonical gateway implementation (`aiohttp`-only runtime core)
- [`demo`](demo) — CPU-only runnable walkthrough using the canonical gateway
- [`tests`](tests) — CPU-only gateway unit and integration tests
- [`experiments/e5`](experiments/e5) through [`experiments/e11`](experiments/e11) — routing,
  admission, overload, failure, and slowdown experiments
- [`artifacts/summaries`](artifacts/summaries) — compact final reports, audits, and provenance
- [`artifacts/charts`](artifacts/charts) — Phase 1 capacity curves and Phase 2 control-plane figures
- [`docs/architecture.md`](docs/architecture.md) — design and request lifecycle
- [`docs/results.md`](docs/results.md) — portfolio-level result summary and claim boundaries

Full raw experiment preservation is maintained separately; this public repository retains the
canonical implementation, frozen protocols, compact evidence, and reviewed results needed to
understand the project.

## Local development

The core gateway package requires only `aiohttp`. Optional extras provide Hugging Face tokenization
(`.[tokenizer]`), experiment harnesses (`.[experiments]`), and the full local test/lint toolchain
(`.[dev]`). CPU-only tests use fake streaming backends and require no GPU, vLLM, PyTorch, or model
weights.

```bash
python3.12 -m venv .venv
.venv/bin/pip install -e '.[dev]'
make check
```

The canonical test set covers the gateway and experiments E5–E11. GPU campaigns are intentionally
not part of CI.

## GPU reproduction boundary

The saved protocols record the exact model, vLLM build, request shape, seeds, server arguments, and
measurement definitions. Reproducing a GPU result still requires compatible hardware, local model
weights, and explicit review of the experiment's frozen protocol. Do not run all campaigns as one
automated suite.

## Honest limitations

- Results come from a controlled two-RTX-4090 lab, not production traffic.
- E3 did not establish a confirmed two-replica capacity boundary.
- E10 demonstrated exclusion and survivor continuity, but full gateway recovery was not observed
  within the 60-second window.
- E11 used a symmetric serving-path delay; it did not establish recovery from GPU-capacity loss.
- Three paired repetitions support descriptive conclusions, not broad statistical generalization.
- Sampled GPU and KV-cache extrema are not continuous maxima.

The detailed evidence ledger is in the
[Phase 2 final synthesis](artifacts/summaries/phase2-final-report.md). The single-replica foundation
is summarized in the
[Phase 1 final report](artifacts/summaries/phase1-final-report.md).

## Productionization path

Turning this lab gateway into a production multi-replica serving tier would focus on four concrete upgrades:

1. **OpenAI API parity (`/v1/chat/completions` & non-streaming):** Support chat-template tokenization, tool-call SSE deltas, non-streaming JSON responses, and premature-header buffering until upstream `200 OK` is confirmed.
2. **Prometheus `/metrics` & structured tracing:** Export live inflight/work gauges, admission rejection counters (`429` vs. `503`), replica lifecycle state transitions, and TTFT/TPOT histograms alongside OpenTelemetry trace propagation.
3. **Workload-normalized quantile detectors:** Replace E11's fixed `(1024, 128)` TTFT threshold rule with input-length-normalized prefill-rate and decode-TPOT rolling quantile detectors so heterogeneous traffic triggers and clears `Degraded` state without manual per-shape calibration.
4. **Multi-replica rerouting on count-threshold hits:** Evaluate predictive inflight/KV-pressure thresholds across all eligible peers before rejecting with `429`, so single-replica hot spots spill over cleanly to underloaded replicas.

## License

Licensed under the [Apache License 2.0](LICENSE).
