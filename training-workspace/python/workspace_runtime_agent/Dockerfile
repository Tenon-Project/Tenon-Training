ARG BASE_IMAGE=cgr.dev/chainguard/wolfi-base@sha256:2784fca8e78c1f0625487a63bc01b0c86c5fe66c1f3f67ed6bbed48aa6f16200
FROM ${BASE_IMAGE}
ARG BASE_IMAGE

RUN printf '%s\n' "${BASE_IMAGE}" | grep -Eq '@sha256:[0-9a-f]{64}$' \
    || { echo "BASE_IMAGE must use an immutable sha256 digest" >&2; exit 1; }

WORKDIR /opt/workspace-runtime

COPY src/plugins/training/training-workspace/python/workspace_runtime_agent/requirements.txt /tmp/requirements.txt
RUN --mount=type=cache,target=/var/cache/apk,sharing=locked \
    if command -v apk >/dev/null 2>&1; then \
        installed=false; \
        for attempt in 1 2 3; do \
            if apk upgrade --cache-dir /var/cache/apk \
                && apk add --cache-dir /var/cache/apk docker-cli python-3.13 py3.13-pip openssh-client; then \
                installed=true; \
                break; \
            fi; \
        done; \
        [ "${installed}" = true ]; \
    elif command -v apt-get >/dev/null 2>&1; then \
        apt-get update \
        && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends docker-cli openssh-client \
        && rm -rf /var/lib/apt/lists/*; \
    else \
        echo "BASE_IMAGE must provide apk or apt-get" >&2; \
        exit 1; \
    fi \
    && python3 -c 'import math, ssl; assert math.sqrt(4) == 2; print(ssl.OPENSSL_VERSION)' \
    && python3 -m pip install --break-system-packages --no-cache-dir -r /tmp/requirements.txt \
    && rm -f /tmp/requirements.txt \
    && command -v docker >/dev/null \
    && mkdir -p /srv/tenon/workspace-runtime /run/workspace-runtime-agent

COPY --chown=0:0 src/plugins/training/training-workspace/python/workspace_runtime_agent /opt/workspace-runtime/plugins/training-workspace/python/workspace_runtime_agent
COPY --chown=0:0 src/plugins/training/training-workspace/python/workspace_runtime_gateway /opt/workspace-runtime/plugins/training-workspace/python/workspace_runtime_gateway
COPY --chown=0:0 src/plugins/training/training-workspace/python/workspace_runtime_contracts.py /opt/workspace-runtime/plugins/training-workspace/python/workspace_runtime_contracts.py
COPY --chown=0:0 src/plugins/training/training-workspace/python/workspace_git_ssh.py /opt/workspace-runtime/plugins/training-workspace/python/workspace_git_ssh.py
COPY --chown=0:0 src/plugins/training/training-workspace/python/workspace_runtime_pki.py /opt/workspace-runtime/plugins/training-workspace/python/workspace_runtime_pki.py
COPY --chown=0:0 src/__init__.py /opt/workspace-runtime/src/__init__.py
COPY --chown=0:0 src/apps/__init__.py /opt/workspace-runtime/src/apps/__init__.py
COPY --chown=0:0 src/apps/core/__init__.py /opt/workspace-runtime/src/apps/core/__init__.py
COPY --chown=0:0 src/apps/core/runtime_control/__init__.py /opt/workspace-runtime/src/apps/core/runtime_control/__init__.py
COPY --chown=0:0 src/apps/core/runtime_control/contracts.py /opt/workspace-runtime/src/apps/core/runtime_control/contracts.py
COPY --chown=0:0 src/apps/core/runtime_control/reconcile_contracts.py /opt/workspace-runtime/src/apps/core/runtime_control/reconcile_contracts.py
COPY --chown=0:0 src/apps/core/runtime_control/volume_contracts.py /opt/workspace-runtime/src/apps/core/runtime_control/volume_contracts.py
COPY --chown=0:0 src/apps/core/runtime_control/gateway_tickets.py /opt/workspace-runtime/src/apps/core/runtime_control/gateway_tickets.py

# 契约模块全仓统一经 src.* 导入；src 包根必须进入 PYTHONPATH。
ENV PYTHONPATH=/opt/workspace-runtime:/opt/workspace-runtime/plugins/training-workspace/python
USER 0:0
HEALTHCHECK --interval=15s --timeout=3s --retries=4 \
    CMD ["python", "-m", "workspace_runtime_agent.main", "--healthcheck"]
CMD ["python", "-m", "workspace_runtime_agent.main"]
