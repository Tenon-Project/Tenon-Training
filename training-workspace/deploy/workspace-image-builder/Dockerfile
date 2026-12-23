# All four FROM references are provisioned by the operator as digest-pinned
# images for the coordinator's own platform.
ARG DOCKER_CLI_IMAGE
ARG CRANE_IMAGE
ARG TRIVY_IMAGE
ARG PYTHON_IMAGE
FROM ${DOCKER_CLI_IMAGE} AS cli
FROM ${CRANE_IMAGE} AS crane
FROM ${TRIVY_IMAGE} AS scanner
FROM ${PYTHON_IMAGE}
ARG DOCKER_CLI_IMAGE
ARG CRANE_IMAGE
ARG TRIVY_IMAGE
ARG PYTHON_IMAGE
COPY --from=cli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=cli /usr/local/libexec/docker/cli-plugins/docker-buildx /usr/local/libexec/docker/cli-plugins/docker-buildx
COPY --from=crane /ko-app/crane /usr/local/bin/crane
COPY --from=scanner /usr/local/bin/trivy /usr/local/bin/trivy
RUN for ref in "$DOCKER_CLI_IMAGE" "$CRANE_IMAGE" "$TRIVY_IMAGE" "$PYTHON_IMAGE"; do \
      printf '%s\n' "$ref" | grep -Eq '@sha256:[0-9a-f]{64}$' || exit 1; \
    done \
    && python -m pip install --no-cache-dir aiohttp==3.14.5 boto3==1.44.21 \
    && groupadd --gid 10001 builder \
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin builder \
    && install -d -o builder -g builder -m 0700 /var/lib/workspace-builder /var/cache/workspace-builder
WORKDIR /opt/tenon/workspace-builder
COPY python/workspace_image_builder python/workspace_image_builder
COPY deploy/code-server/Dockerfile.environment deploy/code-server/install_environment.py deploy/code-server/entrypoint.sh deploy/code-server/run_startup.py deploy/code-server/
ENV PYTHONPATH=/opt/tenon/workspace-builder/python \
    PYTHONDONTWRITEBYTECODE=1 \
    TRIVY_CACHE_DIR=/var/cache/workspace-builder/trivy \
    TMPDIR=/var/cache/workspace-builder/tmp \
    DOCKER_CONFIG=/run/docker-client
USER 10001:10001
# Buildx updates local instance activity/locks even for remote builders. Copy
# the read-only operator seed into private tmpfs; never mutate the deployment
# credential/config source or place it in a build context.
ENTRYPOINT ["/bin/sh", "-ec", "umask 077; mkdir -p \"$TMPDIR\"; cp -R /run/config/docker/. \"$DOCKER_CONFIG\"; exec python -m workspace_image_builder.service"]
