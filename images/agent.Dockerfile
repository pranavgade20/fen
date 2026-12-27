FROM node:24-bookworm-slim
ARG AGENT
ARG CLI_VERSION
ARG FEN_AGENT_UID=1000
ARG FEN_AGENT_GID=1000
# Antigravity CLI: a native binary with no npm package. URLs and SHA-512 sums come from
# https://antigravity-cli-auto-updater-974169037036.us-central1.run.app/manifests/linux_{amd64,arm64}.json
# (what https://antigravity.google/cli/install.sh reads); bump all four together with CLI_VERSION.
ARG AGY_URL_AMD64
ARG AGY_SHA512_AMD64
ARG AGY_URL_ARM64
ARG AGY_SHA512_ARM64
ARG TARGETARCH
RUN apt-get update && apt-get install -y --no-install-recommends \
    git gh curl wget vim-tiny build-essential python3 python3-venv procps \
    ca-certificates openssh-client ripgrep less jq sudo poppler-utils \
    && rm -rf /var/lib/apt/lists/*
RUN groupmod -o -g "$FEN_AGENT_GID" -n "$AGENT" node \
    && usermod -u "$FEN_AGENT_UID" -g "$AGENT" -l "$AGENT" -d "/home/$AGENT" -m node \
    && mkdir -p /workspace && chown "$FEN_AGENT_UID:$FEN_AGENT_GID" /workspace \
    && if [ "$AGENT" = codex ]; then npm install -g "@openai/codex@$CLI_VERSION"; \
       elif [ "$AGENT" = opencode ]; then npm install -g "opencode-ai@$CLI_VERSION"; \
       elif [ "$AGENT" = antigravity ]; then \
         case "$TARGETARCH" in \
           arm64) url="$AGY_URL_ARM64" sum="$AGY_SHA512_ARM64" ;; \
           *) url="$AGY_URL_AMD64" sum="$AGY_SHA512_AMD64" ;; \
         esac \
         && curl -fsSL -o /tmp/agy.tar.gz "$url" \
         && echo "$sum  /tmp/agy.tar.gz" | sha512sum -c - \
         && tar -xzf /tmp/agy.tar.gz -C /tmp antigravity \
         && install -m 755 /tmp/antigravity /usr/local/bin/agy \
         && rm -f /tmp/agy.tar.gz /tmp/antigravity; \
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
COPY --chmod=755 github.py /usr/local/bin/gh
COPY mcp.py /usr/local/lib/fen/mcp.py
COPY mcp_stdio.py /usr/local/lib/fen/mcp_stdio.py
COPY mcp_http.py /usr/local/lib/fen/mcp_http.py
COPY slack_documents.py /usr/local/lib/fen/slack_documents.py
COPY ssh_proxy.py /usr/local/lib/fen/ssh_proxy.py
# SSH reaches only hosts granted with ssh:NAME, through the gateway, checked
# against host keys Fen pinned. /run/fen/ssh_config holds each grant's Host
# block from the operator's ssh config; SSH_AUTH_SOCK is the run's ssh-agent.
RUN printf '%s\n' \
      'Include /run/fen/ssh_config' \
      'Host *' \
      '    ProxyCommand python3 /usr/local/lib/fen/ssh_proxy.py %h %p' \
      '    UserKnownHostsFile /run/fen/known_hosts' \
      '    GlobalKnownHostsFile /run/fen/known_hosts' \
      '    StrictHostKeyChecking yes' \
      '    UpdateHostKeys no' \
      '    CheckHostIP no' \
      > /etc/ssh/ssh_config.d/fen.conf
COPY --from=docker:28-cli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=docker:28-cli /usr/local/libexec/docker/cli-plugins/ /usr/local/libexec/docker/cli-plugins/
RUN ln -s /run/fen/docker.sock /var/run/docker.sock \
    && git config --system credential.https://github.com.helper '' \
    && git config --system --add credential.https://github.com.helper '!gh auth git-credential' \
    && git config --system credential.https://gist.github.com.helper '' \
    && git config --system --add credential.https://gist.github.com.helper '!gh auth git-credential' \
    && git config --system url.https://github.com/.insteadOf 'git@github.com:' \
    && git config --system --add url.https://github.com/.insteadOf 'ssh://git@github.com/'
COPY manager-instructions.txt /usr/local/share/fen-manager.txt
COPY permission.py /usr/local/lib/fen/permission.py
COPY auto-settings.json /usr/local/share/fen-auto-settings.json
ENV FEN_AGENT=${AGENT}
# Fen pins agent versions in the image; the binary is root-owned and must not self-update.
ENV AGY_CLI_DISABLE_AUTO_UPDATE=true
USER ${FEN_AGENT_UID}:${FEN_AGENT_GID}
WORKDIR /workspace
ENTRYPOINT ["python3", "/usr/local/bin/fen-entrypoint"]
