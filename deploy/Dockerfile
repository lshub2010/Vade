# Local, reviewed Linux archive plus a matching wheelhouse. Context: deploy/.
# The caller supplies an independent trusted digest, never a URL or a secret.
FROM python:3.12-slim AS build
WORKDIR /opt/vade
ARG VADE_ARCHIVE_SHA256
COPY dist/container/vade-core.tar.gz /tmp/vade-core.tar.gz
COPY container_verify.py /tmp/container_verify.py
RUN python /tmp/container_verify.py \
    && tar --no-same-owner -xzf /tmp/vade-core.tar.gz --strip-components=1 -C /opt/vade
COPY dist/container/wheels/*.whl /wheels/
ARG VADE_WHEEL_POLICY=compatible
RUN case "$VADE_WHEEL_POLICY" in \
      locked) ./install.sh --offline /wheels ;; \
      compatible) python -m venv .venv \
        && .venv/bin/python -m pip install --no-cache-dir --no-index --find-links=/wheels \
           --only-binary=:all: -r requirements.txt \
        && .venv/bin/python -m pip check ;; \
      *) echo "unknown wheel policy" >&2; exit 2 ;; \
    esac

FROM python:3.12-slim
WORKDIR /opt/vade
COPY --from=build /opt/vade /opt/vade
COPY container_health.py /usr/local/bin/vade_health.py
ENV PYTHONPATH=/opt/vade/core:/opt/vade/protocol/core/python \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
RUN groupadd --system --gid 10001 vade \
    && useradd --system --uid 10001 --gid vade --home-dir /var/lib/vade \
        --shell /usr/sbin/nologin vade \
    && install -d -m 0700 -o vade -g vade /var/lib/vade
USER 10001:10001
# Prove the release binding loads on this CPU, not just that the file exists.
RUN .venv/bin/python -c "import vade, vade_protocol"
EXPOSE 8443
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD ["/opt/vade/.venv/bin/python", "/usr/local/bin/vade_health.py"]
ENTRYPOINT ["/opt/vade/.venv/bin/python", "-m", "vade"]
CMD ["--config", "/etc/vade/core.toml", "--strict", "--no-pair-banner"]
