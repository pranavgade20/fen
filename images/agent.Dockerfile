FROM node:24-bookworm-slim
ARG AGENT
ARG CLI_VERSION
RUN apt-get update && apt-get install -y --no-install-recommends \
    git gh curl wget vim-tiny build-essential python3 python3-venv procps \
    ca-certificates openssh-client ripgrep less jq sudo \
    && rm -rf /var/lib/apt/lists/*
RUN usermod -l "$AGENT" -d "/home/$AGENT" -m node \
    && groupmod -n "$AGENT" node \
    && mkdir -p /workspace && chown 1000:1000 /workspace \
    && if [ "$AGENT" = codex ]; then npm install -g "@openai/codex@$CLI_VERSION"; \
       else npm install -g "@anthropic-ai/claude-code@$CLI_VERSION"; fi
RUN printf '%s\n' \
      "$AGENT ALL=(ALL) NOPASSWD: ALL" \
      'Defaults env_keep += "HTTP_PROXY HTTPS_PROXY http_proxy https_proxy NO_PROXY no_proxy NODE_USE_ENV_PROXY NODE_EXTRA_CA_CERTS SSL_CERT_FILE REQUESTS_CA_BUNDLE CURL_CA_BUNDLE GIT_SSL_CAINFO"' \
      > /etc/sudoers.d/fen-agent \
    && chmod 440 /etc/sudoers.d/fen-agent \
    && visudo -cf /etc/sudoers.d/fen-agent \
    && printf '%s\n' \
      'Acquire::http::Proxy "http://gateway:8080";' \
      'Acquire::https::Proxy "http://gateway:8080";' \
      'Acquire::https::CaInfo "/trust/bundle.pem";' \
      > /etc/apt/apt.conf.d/80fen-proxy
COPY entrypoint.py /usr/local/bin/fen-entrypoint
COPY --chmod=755 fen-client.py /usr/local/bin/fen
COPY manager-instructions.txt /usr/local/share/fen-manager.txt
ENV FEN_AGENT=${AGENT}
USER 1000:1000
WORKDIR /workspace
ENTRYPOINT ["python3", "/usr/local/bin/fen-entrypoint"]
