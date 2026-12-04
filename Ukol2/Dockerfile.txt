# Stage 1: Build native SQLite bindings on standard Alpine with matching Node version
# may be neccessary to use version 24 instead of 22
FROM node:22-alpine AS builder
RUN apk add --no-cache python3 make g++ py3-setuptools
WORKDIR /build
RUN npm init -y && npm install n8n-nodes-sqlite3 better-sqlite3 --build-from-source

# Stage 2: copy the compiled node into n8n image
FROM n8nio/n8n:next

USER root
COPY --from=builder --chown=node:node /build/node_modules /opt/n8n-custom/node_modules

# Directory for the project database, writable by the n8n user
RUN mkdir -p /data && chown -R node:node /data

USER node