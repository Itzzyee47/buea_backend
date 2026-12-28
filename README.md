# Buea World Engine: backend

BueaWE (Buea World Engine) is a browser-based 3D world of Buea, Cameroon, and the tools to build on top of it. The
goal is an environment where players and developers use the existing map data and world to build their own levels, and
to improve the world's assets and models.

This repository holds the API that stores levels, place names and uploaded 3D models. The 3D engine and the studio
pages are in the separate `buea_frontend` repository.

Built with Python and [Flask](https://flask.palletsprojects.com/) 3. Data is kept in JSON and GLB files, with no
database. Uploaded models are compressed by a small Node.js tool. Deployed on Render with Docker.

## Current status

Last reviewed: 27 December 2026.

| Area | State | What is there |
| --- | --- | --- |
| Levels API | Working | Create, read, update and delete, with strict validation of every field |
| Traffic plans | Working | Stored and validated with each level |
| Stories | Working | Stored and validated with each level: characters, scenes and steps |
| Claude connection | Working | People connect their own Claude, from the Claude app or Claude Code, to the level editor open in their browser |
| Places API | Working | 378 named Buea places from OpenStreetMap: 337 landmarks, 29 districts and 12 junctions or squares |
| Assets API | Working | GLB upload (up to 25 MB), validation, compression, and protection against deleting models in use |
| Starter content | Minimal | 16 models (10 vehicles, 6 trees) and one level, `main`, with 3 entities |
| Write protection | Basic | One shared token. No user accounts, roles or level ownership |
| History and backups | Not started | Saving a level replaces it, and the last save wins. No versions or backups |
| Tests and CI | Not started | No automated tests |

### Known gaps

- **The map data is not here.** Terrain, roads and buildings come from a separate data pipeline in the original 3D-GAME
  project. This API works without them, but the frontend's 3D pages do not.
- **Model sources are not recorded.** The library does not store the author or licence of a model. Confirm the rights to
  the bundled models before building a public or commercial level on them.
- **Some comments describe the original project layout.** They mention `docs/deployment.md`, `scripts/` and `web/src/`,
  which are not in this repository.

## Run it locally

You need Python 3.12 or newer. Node.js 20 is optional: without it, uploads are stored uncompressed.

```sh
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
npm ci --omit=dev --ignore-scripts --prefix web   # optional, for model compression
python server.py
```

The API is now at <http://127.0.0.1:8000>. Check it with `curl http://127.0.0.1:8000/api/health`.

By default, edits change the files in `data/`, which are tracked by git. To keep your working copy clean, set
`STUDIO_DATA` to another folder. It is filled with the starter content on first run.

To open the studio from a phone on your network, use `STUDIO_TOKEN=<secret> python server.py --host 0.0.0.0`.

With Docker:

```sh
docker build -t buea-api .
docker run -p 8000:8000 -e STUDIO_TOKEN=test buea-api
```

## Settings

| Variable | Purpose |
| --- | --- |
| `STUDIO_TOKEN` | Token required for every write. **If it is not set, anyone who can reach the API can change or delete content.** |
| `STUDIO_DATA` | Folder where content is stored. Default: `./data` |
| `STUDIO_ORIGINS` | Comma-separated site addresses allowed to call the API directly from a browser. Not needed when the frontend forwards `/api` |
| `PORT` | Port used by the Docker image. Default: `8000` |

Create a token with `python -c "import secrets;print(secrets.token_urlsafe(32))"`.

## API

Reading is public. When `STUDIO_TOKEN` is set, `POST`, `PUT` and `DELETE` need the header
`Authorization: Bearer <token>`. Errors are returned as `{"error": "..."}` with a 4xx status, except for unknown
addresses and ids, which return a plain 404 page.

| Method | Path | Does |
| --- | --- | --- |
| `GET` | `/api/health` | Status, number of models, and whether a token is required |
| `GET` | `/api/levels/<world>` | List levels |
| `GET` | `/api/levels/<world>/<id>` | Read a level |
| `PUT` | `/api/levels/<world>/<id>` | Create or replace a level |
| `DELETE` | `/api/levels/<world>/<id>` | Delete a level |
| `GET` | `/api/places/<world>` | Read the places |
| `PUT` | `/api/places/<world>` | Replace all the places |
| `GET` | `/api/assets` | List models |
| `POST` | `/api/assets` | Upload a model: form fields `file`, `name`, `category`, and `optimize=0` to skip compression |
| `POST` | `/api/characters` | Save a character made on the Assets page: `{"name", "recipe"}`. It becomes an asset with a `recipe` and no file |
| `PUT` | `/api/assets/<id>` | Change a model's name or category, or a character's recipe |
| `DELETE` | `/api/assets/<id>` | Delete a model. Returns 409 if a level uses it, unless `?force=1` |
| `GET` | `/api/assets/file/<file>` | Download a model |
| `POST` | `/api/check/level` | Check a level without saving it |
| `POST` | `/api/mcp` | The address people give to Claude |
| `GET`, `POST` | `/api/oauth/...` | Signing in from the Claude app |
| `POST` | `/api/agent/next`, `/api/agent/result` | Used by the level editor to receive and answer Claude's calls |

The only world today is `buea`. Model categories are `prop`, `building`, `vehicle`, `vegetation`, `sign`, `character`
and `other`.

### Level format

```json
{
  "name": "My level",
  "description": "",
  "environment": { "time": 6.75, "weather": "cloudy", "minutesPerHour": 2 },
  "entities": [
    { "id": "start", "type": "spawn", "name": "Start", "position": [5082.2, null, 2033.28], "rotation": [0, -116.8, 0] },
    { "id": "stall", "type": "builtin", "prefab": "market_stall", "position": [5090, null, 2040] }
  ],
  "overrides": { "assets": { "banana": { "mode": "hide" } }, "buildings": [] }
}
```

- **Positions** are `[x, y, z]` in metres. Use `null` for `y` to stand the entity on the ground.
- **Entity types** are `prop` (an uploaded model, needs `asset`), `builtin` (a street kit prefab, needs `prefab`),
  `label`, `spawn` and `trigger`.
- **`overrides`** changes the generated city for this level: swap or hide default assets, and remove or move buildings.
- **`traffic`** is optional and is usually made on the frontend's Traffic page.
- **`stories`** is optional and is made in the level editor's Story mode. Each story has the `zone` where the player is
  offered it, the text of the `offer`, a `cast` of characters, and `scenes` with a `start` condition and `steps`. A level
  saved with a single `story` is converted.

A level can hold up to 5,000 entities. The `clean_*` functions in `server.py` define every field and limit. The traffic
limits are repeated in the frontend's `trafficplan.js`, and the story steps in `story.js`, so change both together.

## Claude connection

`agent.py` lets someone's own Claude work in the level editor that is open in their browser:

```
Claude -- POST /api/mcp --> agent.py <-- POST /api/agent/next, /result -- the editor's tab
```

- **The tab does the work.** This server only passes tool calls to it and answers back. It stores nothing.
- **The key is not the studio password.** The browser makes up a secret, and Claude gets a key made from it. The key
  reaches that person's open editor and nothing else, so anyone can connect without being given `STUDIO_TOKEN`. Saving
  to the site still needs that token in the browser, and a tick from the person.
- **Two ways to get the key.** In Claude Code people paste a command that contains it. The Claude website and apps get it
  through `oauth.py`: Claude opens the site's `connect.html`, the person presses Allow, and Claude trades a one-time code
  for the key. There are no accounts, and nothing is stored. Only Claude's own address and programs on the person's
  computer can receive a code.
- **The sign-in needs the site's address.** It is read from `X-Forwarded-Host`, which the site's `/api` forwarding sets.
- **`/api/mcp` speaks MCP** over Streamable HTTP, both the 2026-07-28 version and the older ones that begin with
  `initialize`.
- **The tools are described here and run in the frontend,** in `src/pages/agenttools.js`. Change both together.
- **Waiting requests hold threads:** up to 52 at once, so the Docker image runs 64. More than 36 connected editors still
  work, but answer a few seconds slower.

`POST /api/check/level` tells whether a level would be accepted, without saving it. These addresses need no studio token.

## Repository layout

```
server.py               The API and its checks
agent.py                Connects people's Claude to their level editor
oauth.py                Lets the Claude website and apps sign in to that connection
data/levels/buea/       Starter level
data/places/buea.json   Starter place names
data/custom_assets/     Starter models and their list
web/tools/optimize.mjs  Model compression, run by server.py on upload
Dockerfile, render.yaml Deployment
```

## Deploy

`render.yaml` creates the service on Render, in Frankfurt, with a 1 GB persistent disk at `/var/data`.

1. Create a Blueprint on Render from this repository and enter a `STUDIO_TOKEN` when asked.
2. Set `STUDIO_ORIGINS` to your site's address. The value in the file is a placeholder.
3. Point the `/api` rewrite in the frontend's `vercel.json` to the new service.

Two things to know:

- **The disk becomes the source of truth.** Files in `data/` are copied only if they are missing on the disk. Changing a
  starter level here does not change it on a running server, and edits made online do not come back to this repository.
- **Run a single worker.** File writes are protected by a lock inside one process, and connected editors are kept in its
  memory.

## Next steps

Proposed order, not yet scheduled:

1. **Back up the live content** and keep earlier versions of levels, before more people start editing.
2. **Record the source and licence of each model,** and add the assets needed for the showcase level.
3. **Add accounts and level ownership,** so that outside developers can publish levels without sharing one token.
4. **Add automated tests** for the validation rules and the write endpoints.

## Data credits

Place names come from OpenStreetMap: © OpenStreetMap contributors, available under the Open Database License (ODbL).

No licence has been chosen for the code yet.
