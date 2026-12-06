---
id: training-submit-job
title: Submit a training job
summary: Select the runtime, code snapshot, datasets, GPU resources, and runtime limit before submission.
tags: [submit job, GPU, distributed training, code snapshot, environment preset]
required_permissions: [plugin.training-core.job.submit]
route: /plugins/training-core/projects
actions:
  - id: open-training-projects
    kind: navigate
    label: Select a training project
    route: /plugins/training-core/projects
  - id: highlight-submit-job
    kind: highlight
    label: Highlight the submit-job entry
    target: training.experiment.submit-job
---

# Submit a training job

Choose “Submit Training Job” from experiment details. The form groups runtime source, resources and limits, and advanced settings.

Select an environment preset version, a ready code snapshot, the in-container entry command, and resources based on current node capacity. For a distributed GPU job, select a Docker environment, choose two to eight nodes under Specify nodes, and set the GPU count for each node.

Runtime limits use a numeric value with hour or day units. Arguments and environment variables use structured key-value inputs. Secrets are references only; plaintext is never returned to the frontend or stored in the job record.

## Distributed training

Standalone Docker uses a job-specific bridge. Across daemons, the selected nodes must belong to the same Docker Swarm and include a manager. Before launch, the platform measures TCP connection time and throughput in both directions between the selected nodes. The job details show these measurements under Network preflight.

The entry command runs once on each node. `WORLD_SIZE` is the total process count, `LOCAL_WORLD_SIZE` is the local process count, and `RANK` is the first global rank on the node. The entry script can start `LOCAL_WORLD_SIZE` processes and add each local process index to `RANK` to obtain its global rank. `MASTER_ADDR` and `MASTER_PORT` point to the rendezvous endpoint.

## Publish artifacts

Under Publish artifacts, add the model, checkpoint, or report files to save after the job. Give each file a name, a type, and a path relative to `SM_OUTPUT_DIR`. For example, use `weights/best.pt` for a file written to `SM_OUTPUT_DIR/weights/best.pt`.

In a pipeline, add a dependency to the receiving step, then select an upstream artifact and enter a destination under Receive artifacts. The downstream script reads the file from `SM_INPUT_DIR`. A missing required artifact fails the pipeline step and blocks its dependent steps.
