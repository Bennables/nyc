# nyc-transit

Interactive NYC subway and bus map.
FastAPI serves the data from Postgres, with a Redis response cache, and a React + MapLibre frontend renders it.
Live subway trains are streamed to the map over Redis pub/sub, which is planned to move to Kafka later.

## Layout

- `gtfs/` holds one folder per feed: `gtfs_subway/` and the bus feeds (`gtfs_bx/`, `gtfs_b/`, `gtfs_m/`, `gtfs_q/`, `gtfs_si/`, `gtfs_busco/`).
  They are the MTA static GTFS feeds that the loader reads.
  The folder is gitignored, so download the feeds with `uv run python -m app.download_feeds` (see "Data sources").
- `backend/` is the FastAPI app, the GTFS loader, the SQL migrations and the tests.
- `frontend/` is the Vite + React + TypeScript app using MapLibre GL.

## Documentation

- [docs/DESIGN.md](docs/DESIGN.md) is the current design of the whole system.
- [docs/WHAT_CHANGED.md](docs/WHAT_CHANGED.md) is a log of the changes, newest first.
- [docs/versions/](docs/versions/) holds a short file for each version listing the specific changes made in it.

## Data sources

All feeds are free MTA static GTFS schedule files, listed at https://www.mta.info/developers.

| Folder         | Feed               | Download                                             | Loaded |
| -------------- | ------------------ | ---------------------------------------------------- | ------ |
| `gtfs_subway/` | Subway             | https://rrgtfsfeeds.s3.amazonaws.com/gtfs_subway.zip | Yes    |
| `gtfs_busco/`  | MTA Bus Company    | https://rrgtfsfeeds.s3.amazonaws.com/gtfs_busco.zip  | Yes    |
| `gtfs_bx/`     | Bus, Bronx         | https://rrgtfsfeeds.s3.amazonaws.com/gtfs_bx.zip     | Yes    |
| `gtfs_b/`      | Bus, Brooklyn      | https://rrgtfsfeeds.s3.amazonaws.com/gtfs_b.zip      | Yes    |
| `gtfs_m/`      | Bus, Manhattan     | https://rrgtfsfeeds.s3.amazonaws.com/gtfs_m.zip      | Yes    |
| `gtfs_q/`      | Bus, Queens        | https://rrgtfsfeeds.s3.amazonaws.com/gtfs_q.zip      | Yes    |
| `gtfs_si/`     | Bus, Staten Island | https://rrgtfsfeeds.s3.amazonaws.com/gtfs_si.zip     | Yes    |

One command downloads all seven into `gtfs/`:

```sh
cd backend
uv run python -m app.download_feeds             # every feed, replacing what is there
uv run python -m app.download_feeds --missing   # only the feeds that are not there yet
uv run python -m app.download_feeds gtfs_q      # just one
```

Each feed is unpacked and checked before it replaces the old one, so a failed or damaged download leaves the feed you had.
It prints the dates each feed covers and warns when one has expired or will within 30 days.
After the feeds change, run the loader again.

The bus data is split across six files, by borough with some exceptions.
The MTA Bus Company file holds B100, B103, Bx23, the BxM routes and various Queens routes.
The borough files list the same 307 routes but only carry trips for their own routes, so all five are needed for full coverage.
The MTA updates the bus files about four times a year, and each file holds only the current quarter.
The MTA also publishes supplemented subway, Long Island Rail Road and Metro-North feeds, which are not used here.
See `docs/DESIGN.md` section 3 for the details, the full URL list and an analysis of the borough feeds.

## Infrastructure

The backend uses two existing Docker containers instead of defining its own.

| Service     | Container     | Host port | Notes |
| ----------- | ------------- | --------- | --- |
| Postgres 18 | `pg5433`      | 5433      | Holds a dedicated `nyc_transit` database and role. Other databases in the container are never touched. |
| Redis Stack | `redis-stack` | 6380      | Response cache and live trains. RedisInsight is on http://localhost:8001. Keys are prefixed `nyc:` because the instance is shared. |

Settings live in `.env` files, which are gitignored.
Copy the example next to each and fill it in:

- `backend/.env.example` lists the database and Redis settings, and marks which are optional.
  `./scripts/init_db.sh` writes a working `backend/.env` for you.
- `frontend/.env.example` has `API_TARGET`, the backend address the dev server forwards `/api` to.
  A variable set in your shell overrides the `.env` file.

## First-time setup

```sh
docker start pg5433 redis-stack

cd backend
uv sync
./scripts/init_db.sh                       # creates the nyc_transit role and database, writes .env
uv run python -m app.download_feeds        # downloads the GTFS feeds into `gtfs/` (about 10 seconds)
uv run python -m app.loader                # parses the feeds and loads Postgres (about 5 seconds)
```

Re-run the loader whenever the feeds change.
It replaces the data in one transaction and moves the Redis cache to the new dataset version.

## Run it

```sh
# terminal 1
cd backend
uv run uvicorn app.main:app --port 8000 --timeout-graceful-shutdown 5

# terminal 2: the live trains (optional, the map works without it)
cd backend
uv run python -m app.ingest

# terminal 3
cd frontend
npm install
npm run dev
```

Open http://localhost:5173.
The dev server proxies `/api` to `http://127.0.0.1:8000` (override with `API_TARGET`).

`--timeout-graceful-shutdown` is there because browsers keep the live stream open, and without it stopping the API with Ctrl-C waits for them.

## API

| Endpoint                           | Returns                                                               |
| ---------------------------------- | --------------------------------------------------------------------- |
| `GET /api/routes`                  | All subway and bus routes with colors, names, groups and descriptions |
| `GET /api/stations`                | GeoJSON points for the subway stations, with the routes serving each  |
| `GET /api/subway/lines`            | GeoJSON subway lines, deduplicated and simplified from `shapes.txt`   |
| `GET /api/summary`                 | Counts of routes, stations and bus stops                              |
| `GET /api/stations/{id}`           | One station with its official transfers and nearby bus stops          |
| `GET /api/bus/stops/{id}`          | One bus stop with nearby stops and subway stations                    |
| `GET /api/bus/routes/{id}/line`    | The lines of one bus route, loaded when the route is picked           |
| `GET /api/bus/groups/{group}/lines`| The lines of every route in a bus group, loaded when the group opens  |
| `GET /api/bus/stops/cells/{x}/{y}` | The bus stops in one map grid cell                                    |
| `GET /api/bus/stops/cells?cells=`  | Several grid cells in one request, which is how the map loads stops   |
| `GET /api/search/stops?q=`         | Bus stops whose name contains the text                                |
| `GET /api/live/trains`             | Live subway trains as server-sent events: a snapshot, then updates    |

The page loads only the first four (about 55 KB compressed).
Bus lines and bus stops are loaded on request: a group's lines when you open the group in the sidebar, a route's line when you pick the route, and stops by grid cell once you zoom in to zoom 13, with all the cells of a new area in one request.
Responses are cached in Redis under `nyc:v{version}:{name}`, for example one entry per bus route and one per grid cell.
Keys never expire.
The loader changes the version after a load, which retires the old entries immediately.
If Redis is down the API still works and just serves uncached.

## Live trains

`uv run python -m app.ingest` polls the MTA's eight subway realtime feeds every 30 seconds (they need no key).
It works out where each train is and keeps the current state in one Redis hash per feed, `nyc:live:trains:{feed}`.
Each change is also published on the channel `nyc:live:updates`, with a revision number so a reader can tell that it missed one.
The API shares one subscription to that channel between every connected browser and streams the changes to them over `GET /api/live/trains`.
The browser moves each train along its line between its two stations, using the times in the feed.
Each train has an arrow showing which way it is heading, and clicking one locks the map on it and shows its next stop with a countdown. Dragging the map or pressing Escape lets go.

- Run it once with `uv run python -m app.ingest --once`, or at another pace with `--interval 15`.
- Add `--log-stream` to print every train it puts into Redis, and every one it removes, on each poll.
- With `BUSTIME_API_KEY` set in `backend/.env` (a free MTA Bus Time key), it also polls the live buses, which are published one route group at a time.
  Add `--trains-only` to leave the buses out even when the key is set.
  Buses are most of the live data, so this is the lighter way to run it for local testing.
- Without the worker the map works as before, and the sidebar says "Live, no trains running", or "Live trains unavailable" if the API cannot reach Redis.
- The stored trains expire 5 minutes after the worker last polled, so a dead worker empties the map.
- The static data must be loaded first, because positions are worked out from the stations and line shapes in Postgres.
- Settings (`LIVE_POLL_INTERVAL_S` and others) are in `backend/.env.example`.

## Commutes

A user signs in with Google, saves the subway commute they make every day (the rides, and when they usually leave and must arrive), and is sent a text message when delays or a gap in service put it at risk.
The API is built and tested, and the screens are not built yet.

- `uv run python -m app.watch` is the process that does the watching and the messaging. It looks at each commute for the hour before it leaves, every 30 seconds. `--once` looks one time and exits.
- It reads the predicted trains the ingest worker keeps in Redis, so `python -m app.ingest` must be running too.
- Signing in needs a Google OAuth client (Google Cloud console, "Web application") whose redirect URI is `PUBLIC_URL` plus `/api/auth/google/callback`, and `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` and `SESSION_SECRET` in `backend/.env`.
- Messages need a Twilio account: `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN` and `TWILIO_FROM_NUMBER`. Without them the messages are written to the log instead of sent.
  Texting US numbers outside Twilio's trial needs a registered sender (A2P 10DLC), which takes days to approve, so start it early.
- A user must prove their phone with a code and agree to messages before anything is sent to it.
- See `docs/DESIGN.md` section 15 for the rules, the endpoints and what is not built.

See `docs/DESIGN.md` section 14 for how it works and what was measured.

## Data model

Tables are in `backend/migrations/0001_init.sql`:
`route`, `subway_station`, `bus_stop`, the `*_route` join tables, `subway_transfer`, `line` and `proximity_link`.
`dataset_meta` holds the loaded dataset version.
Timetable data (`trips`, `stop_times`) is used only while loading, to work out which routes serve each stop, and is not stored.

## Proximity links

The bus feed has no transfers, so connections are derived from coordinates in `backend/app/proximity.py`:

- A link joins two individual places within 150 m, by straight-line distance.
- A link from A to B exists only if B serves a route that A does not, so links can be one-directional.
- Bus-to-bus and bus-to-subway links are derived.
  Subway-to-subway links are not, because the MTA's own `transfers.txt` is authoritative there.
- Walk time is the distance multiplied by 1.3 (street-grid detour) and divided by 1.2 m/s.
- There is no cap on links per place.
  With the current feeds no place has more than 12.

## Checks

```sh
cd backend && uv run ruff check . && uv run pytest
cd frontend && npx tsc -b && npm run lint && npm test && npm run build
```

The backend tests need the containers running and both feeds present.
They load the real feeds into a throwaway schema and Redis prefix, and drop them afterwards.

## Data notes

- Subway stations are the 496 parent stops (`location_type=1`).
  The N/S platform stops are only used to work out which routes serve each station.
- Entries in `transfers.txt` where a stop transfers to itself only encode in-station time and are ignored.
- 6X, 7X and FX are express variants, drawn as diamonds like the MTA does.
- Bus routes come from the five NYC Transit borough feeds plus the MTA Bus Company feed (345 routes).
  Where a stop is in several feeds, the NYC Transit record wins and the routes are merged.
  The 52 shuttle bus placeholder routes (type 711) are skipped.
- The basemap comes from CARTO's public tiles, so the browser needs internet access.
