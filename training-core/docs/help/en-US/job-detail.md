---
id: training-job-detail
title: Job logs, diagnostics, and resource charts
summary: Inspect lifecycle, logs, resource usage charts, runtime events, artifacts, and checkpoints, or stop an active job.
tags: [job details, stop job, logs, resource charts, diagnostics, runtime events, checkpoints]
required_permissions: [plugin.training-core.job.read]
actions:
  - id: highlight-stop-job
    kind: highlight
    label: Highlight the stop-job button
    target: training.job.stop
  - id: highlight-diagnostics
    kind: highlight
    label: Highlight diagnostics
    target: training.job.diagnostics
  - id: highlight-resources
    kind: highlight
    label: Highlight the resources tab
    target: training.job.resources
---

# Job logs, diagnostics, and resource charts

Job details show the current state and available operations. Queued, scheduling, dispatching, and running jobs can be stopped. The system requests graceful Runner cancellation first, then applies the configured forced termination and resource cleanup path on timeout.

Logs stream and export output. Diagnostics merge SDK, TensorBoard, scheduler, Runner, node telemetry, and checkpoint events. Checkpoints can be downloaded, marked best or latest, or selected as the source for a cloned job.

## Artifacts tab

The Artifacts tab shows collection status for each declared output after the job exits. Download the files when they are ready. Missing files and upload failures remain visible when the training process exits successfully.

## Resources tab

The resources tab shows CPU, memory, and accelerator usage for the job's time window. Charts refresh while the job runs and stop refreshing once it finishes, keeping the full history.

The chip on each chart card states how the data is attributed:

- **Per-container**: samples come from this job's own Docker container, so different jobs stay comparable.
- **Per-process**: samples come from the training process this job started, including per-process accelerator sampling.
- **Whole node**: samples are the node's total usage. When several jobs share a node, the chart includes their combined consumption.

Whole-node samples follow the storage interval configured in system settings, so they are sparser than container or process samples. When the page reports that some charts are temporarily unavailable, that data source could not be reached; the remaining charts still render. Per-process accelerator data is kept for a shorter period than node-level data and falls back to node-level charts after it expires.
