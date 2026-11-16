# nyc-transit

Interactive NYC subway map.
FastAPI serves the static GTFS feed, and a React + MapLibre frontend renders it.
The first iteration uses a pub/sub design for live data, which will later be migrated to Kafka.

## Layout

- `gtfs_subway/` holds the MTA static GTFS feed.
  It is gitignored, so drop the feed in this folder or point `GTFS_DIR` at it.
- `backend/` is the FastAPI app.
  It loads stops, shapes, routes, trips, stop_times and transfers into memory at startup (about 2 seconds).
- `frontend/` is the Vite + React + TypeScript app using MapLibre GL.

## API

| Endpoint | Returns |
| --- | --- |
| `GET /api/routes` | The 29 routes with colors, names and descriptions |
| `GET /api/stations` | GeoJSON points for the 496 stations, with the routes serving each |
| `GET /api/stations/{id}` | One station with its walking transfers to other stations |
| `GET /api/lines` | GeoJSON route lines, deduplicated and simplified from `shapes.txt` |

## Run it

```sh
# terminal 1
cd backend
uv sync
uv run uvicorn app.main:app --port 8000

# terminal 2
cd frontend
npm install
npm run dev
```

Open http://localhost:5173.
The dev server proxies `/api` to `http://127.0.0.1:8000` (override with `API_TARGET`).

## Checks

```sh
cd backend && uv run pytest && uv run ruff check .
cd frontend && npx tsc -b && npm run lint && npm run build
```

## Data notes

- Stations are the 496 parent stops (`location_type=1`).
  The 992 N/S platform stops are only used to work out which routes serve each station.
- `transfers.txt` links stations that are separate stops but walkable.
  Entries where a stop transfers to itself only encode in-station transfer time and are ignored.
- 6X, 7X and FX are express variants, drawn as diamonds like the MTA does.
- The basemap comes from CARTO's public tiles, so the browser needs internet access.
