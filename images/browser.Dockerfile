FROM node:24-bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends chromium xvfb x11vnc novnc websockify fluxbox libnss3-tools ca-certificates curl && rm -rf /var/lib/apt/lists/*
RUN npm install -g @playwright/mcp@0.0.83
COPY browser.sh /usr/local/bin/browser-start
RUN chmod 755 /usr/local/bin/browser-start
USER node
WORKDIR /artifacts
ENTRYPOINT ["/usr/local/bin/browser-start"]
