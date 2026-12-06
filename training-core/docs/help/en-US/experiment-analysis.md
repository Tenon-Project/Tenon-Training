---
id: training-experiment-analysis
title: Experiment comparison
summary: Compare best metrics, anomalies, curves, parameter differences, and recommended checkpoints.
tags: [experiment comparison, metric curves, anomalies, parameter diffs, checkpoints]
required_permissions: [plugin.training-core.experiment.read]
actions:
  - id: highlight-comparison-selection
    kind: highlight
    label: Highlight job selection
    target: training.experiment.compare-selection
  - id: focus-job-search
    kind: focus
    label: Focus job search
    target: training.experiment.job-search
---

# Experiment comparison

Select jobs using the first column of the jobs table, then choose “Update Comparison”. Up to twelve jobs can be compared.

Best Jobs shows the current optimum for each metric direction. Anomalies explain failed jobs, missing metrics, or missing checkpoints. Metric Curves overlay sampled points. Diff Fields compare runtime and resource inputs. Checkpoint Recommendations link directly to each job's checkpoint tab.
