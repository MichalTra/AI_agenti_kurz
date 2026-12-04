FROM n8nio/n8n:next

USER root

# Install additional NPM packages globally, like the SQLite library
RUN npm install -g better-sqlite3

# Directory for the project database, writable by the n8n user
RUN mkdir -p /data && chown node:node /data

USER node