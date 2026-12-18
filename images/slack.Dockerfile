FROM node:24-bookworm-slim AS build
WORKDIR /app
COPY --from=src package.json package-lock.json ./
RUN npm ci
COPY --from=src tsconfig.json ./
COPY --from=src src ./src
RUN npm run build && npm prune --omit=dev
FROM node:24-bookworm-slim
WORKDIR /app
COPY --from=build /app /app
COPY slack-host-network.mjs /app/host-network.mjs
COPY slack-session.mjs slack-drafts.mjs slack-reads.json /app/
USER node
CMD ["node", "host-network.mjs"]
