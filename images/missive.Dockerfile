FROM node:24-bookworm-slim AS build
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci
COPY tsconfig.json ./
COPY src ./src
RUN npm run build && npm prune --omit=dev
FROM node:24-bookworm-slim
WORKDIR /app
COPY --from=build /app /app
COPY --from=fen missive-host-network.mjs /app/host-network.mjs
USER node
CMD ["node", "host-network.mjs"]
