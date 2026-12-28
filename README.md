# Buea World Engine: backend

BueaWE (Buea World Engine) is a browser-based 3D world of Buea, Cameroon, and the tools to build on top of it. The
goal is an environment where players and developers use the existing map data and world to build their own levels, and
to improve the world's assets and models.

This repository holds the API that stores accounts, levels, place names and uploaded 3D models. The 3D engine and the studio
pages are in the separate `buea_frontend` repository.

Built with Python and [Flask](https://flask.palletsprojects.com/) 3. Content is kept in JSON and GLB files; accounts,
owners, history and the activity record in one SQLite file. Uploaded models are compressed by a small Node.js tool. Deployed on Render with Docker.

## Current status

Last reviewed: 28 December 2026.

| Area | State | What is there |
| --- | --- | --- |
| Levels API | Working | Create, read, update and delete, with strict validation of every field |
| Traffic plans | Working | Stored and validated with each level |
| Stories | Working | Stored and validated with each level: characters, scenes and steps |
| Claude connection | Working | People connect their own Claude, from the Claude app or Claude Code, to the level editor open in their browser |
| Places API | Working | 378 named Buea places from OpenStreetMap: 337 landmarks, 29 districts and 12 junctions or squares |
| Assets API | Working | GLB upload (up to 25 MB), validation, compression, and protection against deleting models in use |
| Starter content | Minimal | 16 models (10 vehicles, 6 trees) and one level, `main`, with 3 entities |
| Accounts | Started | Sign-in with Google, one admin, builders who own their levels and models. No page for managing users yet, and no limits per person |
| Level sharing | Working | Private, by link, or published. A builder's level is published once the admin approves it |
| Activity record | Working | Who did what, and when. It can't be edited |
| History and backups | Working | The last 20 saves of each level, a 30-day bin, and a nightly copy to a private bucket |
| Tests and CI | Started | `tests/` covers accounts, rights, history and backups. No CI |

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

Run the tests with `python -m unittest discover tests`. They need nothing but the packages above.

With Docker:

```sh
docker build -t buea-api .
docker run -p 8000:8000 -e STUDIO_TOKEN=test buea-api
```

## Settings

| Variable | Purpose |
| --- | --- |
| `GOOGLE_CLIENT_ID` | Turns accounts on. See [Accounts](#accounts) |
| `STUDIO_ADMIN_EMAIL` | The Google address that becomes the admin when it first signs in |
| `STUDIO_SIGNUP` | `open` lets anyone make an account. Otherwise only the admin and people who already have one can sign in |
| `STUDIO_TOKEN` | The shared password for every write, until the admin has signed in. **With neither this nor `GOOGLE_CLIENT_ID`, anyone who can reach the API can change or delete content.** |
| `BACKUP_ENDPOINT`, `BACKUP_BUCKET`, `BACKUP_KEY_ID`, `BACKUP_SECRET` | Where the nightly copy goes. See [Backups](#backups) |
| `STUDIO_DATA` | Folder where content is stored. Default: `./data` |
| `STUDIO_ORIGINS` | Comma-separated site addresses allowed to call the API directly from a browser. Not needed when the frontend forwards `/api` |
| `PORT` | Port used by the Docker image. Default: `8000` |

Create a token with `python -c "import secrets;print(secrets.token_urlsafe(32))"`.

## Accounts

1. In the [Google Cloud console](https://console.cloud.google.com/auth/clients), create a client of the type **Web application**. Under
   **Authorized JavaScript origins** add the site's address, such as `https://buea.example.com`. No secret is needed.
2. Set `GOOGLE_CLIENT_ID` to the client's id and `STUDIO_ADMIN_EMAIL` to the admin's Gmail address, and restart.
3. Sign in on the site's Account page with that address. From then on the admin role belongs to that Google account, the
   shared password is refused, and everything made with it belongs to the admin.
4. When the site is ready for other people, set `STUDIO_SIGNUP=open`.

| | Visitor | Builder | Admin |
| --- | --- | --- | --- |
| Read published levels, and levels shared by link | Yes | Yes | Yes |
| Save, share, delete and restore levels and models | No | Their own | All |
| Publish a level | No | Asks the admin | Yes |
| Change place names, download a backup | No | No | Yes |
| Read the activity record | No | Their own lines | All |

- **A published level is one approved version.** When its builder saves again, players keep getting the approved version until
  the admin publishes the new one. The admin's own saves are public at once.
- **A new level is private** until its owner shares it.
- **Sessions** last 30 days, in a cookie that page scripts can't read. Only its hash is stored.
- `accounts.py` decides who is asking, `server.py` what they may do. Check rights here, never only in the pages.

## Backups

- **History:** the last 20 saves of each level and of the place names. Deleted levels and models can be restored for 30 days.
- **Nightly copy:** create a **private** bucket on Cloudflare R2, or any S3-compatible storage, and a key that may write to it.
  Set the four `BACKUP_*` variables; the endpoint looks like `https://<account>.r2.cloudflarestorage.com`. Never use the public
  bucket of the world data: the copy holds email addresses. Copies are named by day of the month, so there are at most 31.
- **By hand:** the admin can download the same copy from the Account page.
- **To restore:** stop the service, unzip the copy into the `STUDIO_DATA` folder, and start it.

## API

Reading published content is public. `POST`, `PUT` and `DELETE` need the session cookie, or the header
`Authorization: Bearer <token>` while the shared password is in use. Errors are returned as `{"error": "..."}` with a 4xx status, except for unknown
addresses and ids, which return a plain 404 page.

| Method | Path | Does |
| --- | --- | --- |
| `GET` | `/api/health` | Status, number of models, and whether a token is required |
| `GET` | `/api/auth/me` | Who is signed in, and Google's client id if there are accounts |
| `POST` | `/api/auth/google`, `/api/auth/signout` | Sign in with Google's signed answer, or out |
| `GET` | `/api/activity` | The activity record, newest first. `?before=<id>` for older lines |
| `GET` | `/api/bin` | Deleted levels and models that can be restored |
| `GET` | `/api/admin/backup`, `/api/admin/backup/status` | Download a copy of everything, and how the nightly copy went |
| `GET` | `/api/levels/<world>` | List published levels and your own |
| `GET` | `/api/levels/<world>/<id>` | Read a level |
| `PUT` | `/api/levels/<world>/<id>` | Create or replace a level. 409 if it has no `updatedAt` and the level exists, so a new level can't replace another |
| `PUT` | `/api/levels/<world>/<id>/state` | `{"state"}`: `private`, `link` or `published` |
| `GET` | `/api/levels/<world>/<id>/versions` | Earlier saves |
| `POST` | `/api/levels/<world>/<id>/restore` | Bring back `{"version"}`, or a deleted level |
| `DELETE` | `/api/levels/<world>/<id>` | Move a level to the bin |
| `GET` | `/api/places/<world>` | Read the places |
| `PUT` | `/api/places/<world>` | Replace all the places |
| `GET` | `/api/assets` | List the site's models and your own. `?world=&level=` adds the ones that level uses |
| `POST` | `/api/assets` | Upload a model: form fields `file`, `name`, `category`, and `optimize=0` to skip compression |
| `POST` | `/api/characters` | Save a character made on the Assets page: `{"name", "recipe"}`. It becomes an asset with a `recipe` and no file |
| `PUT` | `/api/assets/<id>` | Change a model's name or category, or a character's recipe |
| `DELETE` | `/api/assets/<id>` | Move a model to the bin. Returns 409 if a level uses it, unless `?force=1` |
| `POST` | `/api/assets/<id>/restore` | Bring back a deleted model |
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
- **The key is not a sign-in.** The browser makes up a secret, and Claude gets a key made from it. The key
  reaches that person's open editor and nothing else, so anyone can connect. Saving
  to the site still needs the person to be signed in in that browser, and a tick from them.
- **Two ways to get the key.** In Claude Code people paste a command that contains it. The Claude website and apps get it
  through `oauth.py`: Claude opens the site's `connect.html`, the person presses Allow, and Claude trades a one-time code
  for the key. It is separate from the site's accounts, and nothing is stored. Only Claude's own address and programs on the person's
  computer can receive a code.
- **The sign-in needs the site's address.** It is read from `X-Forwarded-Host`, which the site's `/api` forwarding sets.
- **`/api/mcp` speaks MCP** over Streamable HTTP, both the 2026-07-28 version and the older ones that begin with
  `initialize`.
- **The tools are described here and run in the frontend,** in `src/pages/agenttools.js`. Change both together.
- **Waiting requests hold threads:** up to 52 at once, so the Docker image runs 64. More than 36 connected editors still
  work, but answer a few seconds slower.

`POST /api/check/level` tells whether a level would be accepted, without saving it. These addresses need no sign-in.

## Repository layout

```
server.py               The API and its checks
accounts.py             Sign-in with Google, the admin, and the shared password
store.py                The database: people, owners, versions, activity
backup.py               Copies of everything, by hand and nightly
tests/                  Automated tests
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

1. Create a Blueprint on Render from this repository and enter the settings it asks for. `GOOGLE_CLIENT_ID`,
   `STUDIO_ADMIN_EMAIL` and the `BACKUP_*` values can wait. A service that exists already does not ask: add them under **Environment**.
2. Set `STUDIO_ORIGINS` to your site's address. The value in the file is a placeholder.
3. Point the `/api` rewrite in the frontend's `vercel.json` to the new service.

Two things to know:

- **The disk becomes the source of truth.** Files in `data/` are copied only if they are missing on the disk. Changing a
  starter level here does not change it on a running server, and edits made online do not come back to this repository.
- **Run a single worker.** File writes are protected by a lock inside one process, and connected editors are kept in its
  memory.

## Next steps

Proposed order, not yet scheduled:

1. **Admin page:** manage users, settings and limits per person.
2. **World defaults:** models and objects that every level uses unless it chooses otherwise.
3. **Open sign-up,** with a demo for visitors, a privacy page and a way to report a level.
4. **Record the source and licence of each model,** and add the assets needed for the showcase level.
5. **Add automated tests** for the validation rules.

## Data credits

Place names come from OpenStreetMap: © OpenStreetMap contributors, available under the Open Database License (ODbL).

No licence has been chosen for the code yet.
