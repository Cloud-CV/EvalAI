# syntax=docker/dockerfile:1
FROM node:24-bookworm-slim@sha256:115c0283a4266dd3efe6c0cd3841738842d8fd66fb8b4fd2eebbaee2ff7d27b8 AS base
WORKDIR /site
FROM base AS packages
COPY package.json package-lock.json ./
RUN --mount=type=cache,target=/root/.npm npm ci --no-audit --no-fund --ignore-scripts
FROM packages AS build
COPY tsconfig.json vite.config.ts react-router.config.ts ./
COPY app/ app/
COPY public/ public/
RUN npm run build

FROM packages AS server
RUN --mount=type=cache,target=/root/.npm npm prune --no-audit --no-fund --ignore-scripts --omit=dev
FROM base AS release
ENV NODE_ENV=production
COPY --from=server /site/node_modules/ node_modules/
COPY package.json ./
COPY --from=build /site/build/ build/
COPY server/ server/
USER node
EXPOSE 5173
CMD ["node","server/start.mjs","--container"]
