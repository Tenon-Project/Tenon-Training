---
id: training-overview
title: Training platform overview
summary: Navigate from training projects to experiments, jobs, metrics, checkpoints, and code snapshots.
tags: [training, projects, experiments, jobs, metrics, checkpoints]
route: /plugins/training-core/projects
actions:
  - id: open-training-projects
    kind: navigate
    label: Open training projects
    route: /plugins/training-core/projects
---

# Training platform overview

Training workflows start in a project. Projects define membership and resource boundaries. Experiments group jobs for one objective. Jobs bind an environment version, code snapshot, datasets, and GPU request. Running jobs expose logs, metric curves, diagnostics, artifacts, and checkpoints.

Prepare a reproducible code snapshot in project code management and confirm the environment preset and available GPU capacity before submitting a job.
