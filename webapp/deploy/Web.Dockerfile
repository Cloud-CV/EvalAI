# syntax=docker/dockerfile:1
# nginx and the web server of a staging server, which runs each in its own container.
# Build from the root of the repository.
FROM node:24-alpine@sha256:deb5d6677935319519001805859a80efb24b45a7e9e291f574809f3b938eba6f AS packages
WORKDIR /site
COPY webapp/package.json webapp/package-lock.json ./
RUN --mount=type=cache,target=/root/.npm npm ci --no-audit --no-fund --ignore-scripts
FROM packages AS build
COPY webapp/tsconfig.json webapp/vite.config.ts webapp/react-router.config.ts ./
COPY webapp/app/ app/
COPY webapp/public/ public/
RUN npm run build && npm prune --no-audit --no-fund --ignore-scripts --omit=dev

FROM nginx:1.30.8-alpine@sha256:8eb04fe3b385090e9aa02961f77398ad09b6bf33ab07f6669a5bb7acce22c0d3
# The base image is a fixed release, so install Alpine's security updates.
RUN apk upgrade --no-cache && apk add --no-cache libstdc++
COPY --from=packages /usr/local/bin/node /usr/local/bin/
WORKDIR /site
ENV NODE_ENV=production
COPY --from=build /site/package.json ./
COPY --from=build /site/node_modules/ node_modules/
COPY --from=build /site/build/ build/
COPY webapp/server/ server/
COPY webapp/deploy/nginx.conf /etc/nginx/conf.d/default.conf
EXPOSE 8080
