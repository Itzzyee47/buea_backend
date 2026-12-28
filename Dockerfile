# Buea World Studio API (server.py) for Render. Build context = this folder.
#   docker build -t buea-api . && docker run -p 8000:8000 -e STUDIO_TOKEN=test buea-api
# Node is only here for web/tools/optimize.mjs (meshopt-compresses uploaded GLBs).

FROM node:20-bookworm-slim AS optimizer
WORKDIR /app/web
COPY web/package.json web/package-lock.json ./
RUN npm ci --omit=dev --ignore-scripts --no-audit --no-fund && npm cache clean --force

FROM python:3.12-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PORT=8000
# libstdc++ for the Node binary copied below
RUN apt-get update && apt-get install -y --no-install-recommends libstdc++6 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=optimizer /usr/local/bin/node /usr/local/bin/node
RUN node --version

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY --from=optimizer /app/web/node_modules web/node_modules
COPY web/tools/optimize.mjs web/tools/optimize.mjs
COPY web/package.json web/package.json
# Seed data: copied to the persistent disk (STUDIO_DATA) on first boot, never over existing files.
COPY data data
COPY server.py accounts.py admin.py agent.py backup.py oauth.py store.py ./

EXPOSE 8000
# Runs as root: Render mounts the persistent disk root-owned, and the API must write to it.
# One worker on purpose: server.py serialises file writes with an in-process lock (see docs/deployment.md §4), and
# agent.py keeps connected editors in memory. Those hold up to 52 requests open (MAX_POLLS + MAX_WAITING), so leave threads to spare.
CMD ["sh", "-c", "exec gunicorn -w 1 --threads 64 -b 0.0.0.0:${PORT} --timeout 200 --access-logfile - server:app"]
