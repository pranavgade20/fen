FROM node:24-bookworm-slim
WORKDIR /app
RUN npm install --omit=dev --ignore-scripts --no-audit --no-fund @modelcontextprotocol/sdk@1.30.0 zod@3.25.76
COPY slack-host-network.mjs slack-user.mjs slack-files.mjs slack-session.mjs slack-rich-text.mjs slack-reads.json /app/
USER node
CMD ["node", "slack-user.mjs"]
