FROM node:24-bookworm-slim
ARG AGENT
ARG CLI_VERSION
RUN apt-get update && apt-get install -y --no-install-recommends \
    git gh curl wget vim-tiny build-essential python3 python3-venv procps \
    ca-certificates openssh-client ripgrep less jq \
    && rm -rf /var/lib/apt/lists/*
RUN usermod -l "$AGENT" -d "/home/$AGENT" -m node \
    && groupmod -n "$AGENT" node \
    && mkdir -p /workspace && chown 1000:1000 /workspace \
    && if [ "$AGENT" = codex ]; then npm install -g "@openai/codex@$CLI_VERSION"; \
       else npm install -g "@anthropic-ai/claude-code@$CLI_VERSION"; fi
COPY entrypoint.py /usr/local/bin/fen-entrypoint
ENV FEN_AGENT=${AGENT}
USER 1000:1000
WORKDIR /workspace
ENTRYPOINT ["python3", "/usr/local/bin/fen-entrypoint"]
