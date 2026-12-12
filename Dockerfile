# Step runner image for the ECS tasks in Step Functions.
FROM python:3.12-slim
ARG DECK_VERSION=1.43.0
RUN apt-get update && apt-get install -y --no-install-recommends git curl ca-certificates openssl \
 && curl -sL https://github.com/Kong/deck/releases/download/v${DECK_VERSION}/deck_${DECK_VERSION}_linux_amd64.tar.gz \
    | tar -xz -C /usr/local/bin deck \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY pyproject.toml ./
COPY src ./src
COPY config ./config
COPY rules ./rules
COPY prompts ./prompts
COPY kong-plugins ./kong-plugins
COPY samples/specs ./samples/specs
RUN pip install --no-cache-dir ".[aws,claude]"
ENV SPEC2PROXY_HOME=/app SPEC2PROXY_CONFIG=/app/config/spec2proxy.yaml SPEC2PROXY_WORK_DIR=/tmp/spec2proxy
ENTRYPOINT []
CMD ["spec2proxy", "--help"]
