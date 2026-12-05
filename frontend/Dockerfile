# The run page as a static build, served by nginx (docker-compose.yml service `web`).
# Not the Vite dev server: this is the same bundle `npm run build` makes in CI.

# Node 26 (frontend/.nvmrc), multi-arch index pinned by digest (resolved 2026-12-06).
FROM node:26-alpine@sha256:454d0b047f8c94058fee4e5c4c05c6ff84eb61989321c334cbb6f343f295a9eb AS build
WORKDIR /web
COPY package.json package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY . .
# Vite inlines VITE_* variables at build time: the bundle calls this API from the browser.
ARG VITE_API_BASE=http://127.0.0.1:8000/api
ENV VITE_API_BASE=${VITE_API_BASE}
RUN npm run build

# nginx as a non-root user (uid 101), listening on 8080 (multi-arch index pinned by digest).
FROM nginxinc/nginx-unprivileged:1.29-alpine@sha256:0c79d56aee561a1d81c63f00eee5fb5fe29279560cdc55e91425133104c7fbe6
COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build /web/dist /usr/share/nginx/html
EXPOSE 8080
