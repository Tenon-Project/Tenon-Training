ARG BASE_IMAGE
FROM ${BASE_IMAGE}
ARG BASE_IMAGE

RUN python3 -c 'import re,sys; re.search(r"@sha256:[0-9a-f]{64}$", sys.argv[1]) or sys.exit("BASE_IMAGE must use an immutable sha256 digest")' "${BASE_IMAGE}"

WORKDIR /opt/workspace-runtime

COPY src/plugins/training/training-workspace/python/workspace_runtime_gateway/requirements.txt /tmp/requirements.txt
RUN python3 -m pip install --no-cache-dir -r /tmp/requirements.txt \
    && rm -f /tmp/requirements.txt \
    && mkdir -p /var/lib/workspace-gateway \
    && chown -R 65532:65532 /var/lib/workspace-gateway

COPY --chown=65532:65532 src/plugins/training/training-workspace/python/workspace_runtime_gateway /opt/workspace-runtime/plugins/training-workspace/python/workspace_runtime_gateway
COPY --chown=65532:65532 src/plugins/training/training-workspace/python/workspace_runtime_contracts.py /opt/workspace-runtime/plugins/training-workspace/python/workspace_runtime_contracts.py
COPY --chown=65532:65532 src/plugins/training/training-workspace/python/workspace_runtime_pki.py /opt/workspace-runtime/plugins/training-workspace/python/workspace_runtime_pki.py
COPY --chown=65532:65532 src/__init__.py /opt/workspace-runtime/src/__init__.py
COPY --chown=65532:65532 src/apps/__init__.py /opt/workspace-runtime/src/apps/__init__.py
COPY --chown=65532:65532 src/apps/core/__init__.py /opt/workspace-runtime/src/apps/core/__init__.py
COPY --chown=65532:65532 src/apps/core/runtime_control/__init__.py /opt/workspace-runtime/src/apps/core/runtime_control/__init__.py
COPY --chown=65532:65532 src/apps/core/runtime_control/contracts.py /opt/workspace-runtime/src/apps/core/runtime_control/contracts.py
COPY --chown=65532:65532 src/apps/core/runtime_control/reconcile_contracts.py /opt/workspace-runtime/src/apps/core/runtime_control/reconcile_contracts.py
COPY --chown=65532:65532 src/apps/core/runtime_control/volume_contracts.py /opt/workspace-runtime/src/apps/core/runtime_control/volume_contracts.py
COPY --chown=65532:65532 src/apps/core/runtime_control/gateway_tickets.py /opt/workspace-runtime/src/apps/core/runtime_control/gateway_tickets.py

# 契约模块全仓统一经 src.* 导入；src 包根必须进入 PYTHONPATH。
ENV PYTHONPATH=/opt/workspace-runtime:/opt/workspace-runtime/plugins/training-workspace/python
USER 65532:65532
EXPOSE 8080 8443
HEALTHCHECK --interval=15s --timeout=3s --retries=4 \
    CMD ["python", "-m", "workspace_runtime_gateway.main", "--healthcheck"]
CMD ["python", "-m", "workspace_runtime_gateway.main"]
