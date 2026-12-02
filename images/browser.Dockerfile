FROM node:24-bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends chromium xvfb x11vnc novnc fluxbox libnss3-tools ca-certificates curl && rm -rf /var/lib/apt/lists/*
RUN npm install -g @playwright/mcp@0.0.83
COPY browser.sh /usr/local/bin/browser-start
RUN chmod 755 /usr/local/bin/browser-start
COPY playwright-files.mjs /usr/local/lib/fen/playwright-files.mjs
USER node
WORKDIR /home/node
ENTRYPOINT ["/usr/local/bin/browser-start"]
