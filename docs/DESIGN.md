# NYC Transit - Design Document

Version: 0.5.0
Status: describes the system as built on 2026-11-25, with the subway feed and all six bus feeds loaded, live trains and buses on the map, and signed-in users who save commutes and are messaged when one is at risk (the sign-in and the API are built, the screens for them are not).
Section 4.5 explains the loader's performance.
This is the current design. The log of changes is in [WHAT_CHANGED.md](WHAT_CHANGED.md), and the specific changes made in each version are in [versions/](versions/).
Sections marked "Proposal" are ideas for later and are not decisions.

## 1. Overview

NYC Transit is a full-stack application that shows the New York City subway and part of the bus network on an interactive map.
A FastAPI backend serves transit data from Postgres, with a Redis response cache in front.
A React frontend renders it with MapLibre GL.
An ingest worker reads the MTA's live subway feeds and publishes train positions through Redis pub/sub, and the API streams them to the browser, which moves each train along its line.

The project is planned in two phases:

1. A static map built from MTA GTFS schedule data (sections 3 to 9).
2. Live updates, first over pub/sub and later over Kafka. Live subway trains are built over Redis pub/sub (section 14). Buses, arrivals, alerts and the move to Kafka are not.

### 1.1 Goals

- Show every subway line and station, and every bus route and stop in the loaded feed, with accurate geometry and official colors.
- Let a user find a station, stop or route quickly, filter the map to chosen routes, and see how a place connects to others.
- Connect bus stops to nearby subway stations and to other bus stops, because the source data has no bus transfers.
- Keep Postgres as the single source of truth, so later phases can build on a real database.

### 1.2 Non-goals (for now)

- Real-time bus positions, arrival predictions or service alerts. Live subway train positions are built (section 14).
- Trip planning or routing.
- Planning a trip. A user picks the rides of a commute themselves (section 15).
- Anything a user can change besides their own account and commutes.
- Production deployment (no Dockerfile, CI or hosting is defined).

## 2. System architecture

```
                  GTFS files (subway + six bus feeds)
                              |
                              v
   python -m app.loader  -->  parse + derive + simplify
                              |
              one transaction | then bump version
                  +-----------+-----------+
                  v                       v
        Postgres (pg5433)          Redis (redis-stack)
        database: nyc_transit      keys: nyc:*
                  ^                       ^
                  |  SQL                  | cached JSON bodies
                  +-----------+-----------+
                              |
                         FastAPI app  (port 8000)
                              |  JSON / GeoJSON over /api
                              v
                 Vite dev server proxy (port 5173)
                              |
                              v
                  React + MapLibre GL (browser)
                              |
                              v
                  CARTO basemap tiles (public internet)
```

There are three processes at runtime (API, frontend dev server and the live ingest worker) and one offline job (the loader).
Postgres and Redis are existing Docker containers that this project shares with other projects.

The live path runs beside this one and shares only Redis and the API process (section 14):

```
      MTA GTFS-realtime feeds (8 subway feeds, polled every 30 s)
                              |
                              v
   python -m app.ingest  -->  parse, place each train on its track, compare with what is stored
                              |
                              |  one Lua script: update the hash, count a revision, publish
                              v
                      Redis (redis-stack)
                      nyc:live:trains:*  a hash for each feed: the current state
                      nyc:live:updates   pub/sub channel: what just changed
                              |                      \
                              v                       \ read once when a browser connects
                 FastAPI app: LiveHub  <---------------+
                 (one subscription per API process, shared by the trains and every bus group)
                              |  server-sent events: GET /api/live/trains
                              v
                 React + MapLibre GL: moves each train along its track
```

### 2.1 Components

| Component          | Location                              | Responsibility |
| ------------------ | ------------------------------------- | --- |
| GTFS parser        | `backend/app/gtfs.py`                 | Reads both feeds into an in-memory `Dataset`. Used only by the loader. |
| Proximity          | `backend/app/proximity.py`            | Derives walking links between nearby places. Pure functions. |
| Geometry and names | `backend/app/geometry.py`, `names.py` | Line simplification and bus stop name cleanup. |
| Loader             | `backend/app/loader.py`               | Migrates the schema, replaces table contents in one transaction, bumps the cache version. |
| Feed downloader    | `backend/app/download_feeds.py`       | Downloads and checks the GTFS feeds into `gtfs/`. Run before the loader. |
| Database layer     | `backend/app/db.py`, `migrations/`    | Connection pool and a small SQL-file migrator. |
| Repository         | `backend/app/repo.py`                 | All SQL queries used by the API. |
| API                | `backend/app/main.py`, `schemas.py`   | HTTP endpoints, response caching, validation models. |
| Cache              | `backend/app/cache.py`                | Redis response cache with versioned keys. |
| Realtime parser    | `backend/app/realtime.py`             | Reads a GTFS-realtime feed into one observation per train: its stop, status and the stops ahead. Pure. |
| Track segments     | `backend/app/segments.py`             | Cuts the stretch of a route's line shape between two stations. Pure. |
| Train records      | `backend/app/trains.py`               | Turns an observation into a record the map can animate, and works out what changed since the last poll. Pure. |
| Live store         | `backend/app/live.py`                 | One trains hash per feed, the revision counter and the channel, and the Lua script that updates a feed's hash, the counter and the channel at once. |
| Ingest worker      | `backend/app/ingest.py`               | Polls the eight feeds and publishes the changes. A separate process: `python -m app.ingest`. |
| Live hub           | `backend/app/hub.py`                  | A `LiveHub` builds the event stream of one stream (the trains, or one bus group). A `LiveListener` holds the one Redis subscription of an API process, for every stream, and routes each message to its hub. |
| Frontend           | `frontend/src/`                       | Map, search, filters, detail panels and the live trains. |

## 3. Data sources

All feeds are free MTA static GTFS schedule files, listed on the MTA developer page at https://www.mta.info/developers.
They are kept in one folder per feed, inside the git-ignored `gtfs/` folder at the repo root.
Every download URL below was checked on 2026-11-16 and returned HTTP 200.
`uv run python -m app.download_feeds` fetches the seven feeds marked "Loaded" (see section 3.0.1).

### 3.0 Sources

| Feed               | Folder         | Download                                             | Status |
| ------------------ | -------------- | ---------------------------------------------------- | ------ |
| Subway             | `gtfs_subway/` | https://rrgtfsfeeds.s3.amazonaws.com/gtfs_subway.zip | Loaded |
| MTA Bus Company    | `gtfs_busco/`  | https://rrgtfsfeeds.s3.amazonaws.com/gtfs_busco.zip  | Loaded |
| Bus, Bronx         | `gtfs_bx/`     | https://rrgtfsfeeds.s3.amazonaws.com/gtfs_bx.zip     | Loaded |
| Bus, Brooklyn      | `gtfs_b/`      | https://rrgtfsfeeds.s3.amazonaws.com/gtfs_b.zip      | Loaded |
| Bus, Manhattan     | `gtfs_m/`      | https://rrgtfsfeeds.s3.amazonaws.com/gtfs_m.zip      | Loaded |
| Bus, Queens        | `gtfs_q/`      | https://rrgtfsfeeds.s3.amazonaws.com/gtfs_q.zip      | Loaded |
| Bus, Staten Island | `gtfs_si/`     | https://rrgtfsfeeds.s3.amazonaws.com/gtfs_si.zip     | Loaded |

Also listed on the MTA page and not downloaded:

| Feed                  | Download                                                   | Notes |
| --------------------- | ---------------------------------------------------------- | --- |
| Subway, supplemented  | https://rrgtfsfeeds.s3.amazonaws.com/gtfs_supplemented.zip | Adds most service changes for the next seven days and is updated hourly |
| Long Island Rail Road | https://rrgtfsfeeds.s3.amazonaws.com/gtfslirr.zip          | Commuter rail |
| Metro-North Railroad  | https://rrgtfsfeeds.s3.amazonaws.com/gtfsmnr.zip           | Commuter rail. The Port Jervis and Pascack Valley lines are in NJ TRANSIT's feed instead |

How the MTA describes the bus files (from the developer page):

- The bus GTFS is updated about four times a year, to match the quarterly bus schedule changes.
- Temporary service changes and detours are generally not included.
- Each file holds only the current quarterly schedule.
- The data is split into six files, generally by borough, with exceptions:
  - Bronx includes M100 and does not include Bx23 or BxM routes.
  - Brooklyn includes some Queens local routes and does not include B100, B103 or BM routes.
  - Manhattan does not include M100.
  - Queens includes most Queens local routes plus QM63, QM64 and QM68.
  - Staten Island includes all Staten Island routes.
  - MTA Bus Company includes B100, B103, Bx23, the BxM routes and various Queens routes.

Terms: the MTA page states that the data feeds are free to use.
It also says that using MTA logos, maps, symbols or other intellectual property requires a license, and that realtime feeds have their own terms and conditions.

Git ignores the whole `/gtfs/` folder.
The unused Long Island Rail Road and Metro-North feeds can sit there too, and nothing reads them.

The subway feed and the bus feeds differ as follows. The five borough bus feeds were analyzed before they were loaded, and section 3.3 records that analysis and what was decided.

### 3.0.1 Downloading the feeds

`backend/app/download_feeds.py` downloads the seven feeds the loader reads.
Its list of folder names is taken from `settings.py`, the same one the loader uses, so the two cannot drift apart.
The URL of a feed is `https://rrgtfsfeeds.s3.amazonaws.com/{folder}.zip`.

For each feed it:

1. Downloads the zip into a staging folder in the destination, retrying network errors and 5xx answers twice, with pauses of 2 s and 4 s. A 404 or other 4xx answer is not retried.
2. Checks it: it must be a zip, every file must pass its checksum, no path may point outside the folder, and `routes.txt`, `stops.txt`, `trips.txt`, `stop_times.txt` and `shapes.txt` must be present.
3. Swaps it in for the old folder with renames, so there is never a moment with no feed in place. If the swap fails, the old folder is put back.
4. Prints its size and the dates it covers, from `feed_info.txt`, and warns if it has expired or will within 30 days.

A feed that fails any step is left as it was, the others still install, and the exit code is 1.
Options: feed names to download only some, `--missing` to skip feeds already in place, and `--dest` to put them somewhere else.
The staging folder is removed afterwards, and its name starts with `gtfs_`, so a run that was killed leaves nothing that git shows.

Tested against the MTA's servers on 2026-11-18: all seven feeds downloaded in about 9 s (60 MB of zips), and the files were byte for byte the same as the ones already loaded.

### 3.1 Differences between the feeds

| Aspect         | Subway                                                                             | Bus                                                                   |
| -------------- | ---------------------------------------------------------------------------------- | --------------------------------------------------------------------- |
| Stop hierarchy | Parent stations (`location_type=1`) with N and S platform stops                    | Flat list of stops, no parents                                        |
| Transfers      | `transfers.txt` with 150 walking links between stations plus 463 same-station rows | No `transfers.txt`                                                    |
| Route order    | `route_sort_order` column                                                          | None, so the loader assigns an order                                  |
| Stop names     | Mixed case                                                                         | ALL CAPS, cleaned by `pretty_stop_name`                               |
| Column order   | Standard                                                                           | Different order in several files, so the parser reads columns by name |
| Coordinates    | Plain numbers                                                                      | Padded with leading spaces, which `float()` tolerates                 |

### 3.2 Data used and ignored

Used: `routes`, `stops`, `trips`, `stop_times`, `shapes` and `transfers` (subway only).
Not used: `calendar`, `calendar_dates`, `agency` and `feed_info`.
`stop_times` is read only to learn which routes call at each stop and is not stored.
This means a route is shown as serving a stop regardless of the day or hour.

### 3.3 The borough bus feeds

Analyzed on 2026-11-16 before loading them. The findings drove the loader's rules in section 4.2.
All five feeds share the same schedule period, 2026-10-12 to 2027-01-02, the same as the Bus Company feed.

| Feed          | Routes with trips | Stops         | Trips   | Stop times | Raw shape points |
| ------------- | ----------------- | ------------- | ------- | ---------- | ---------------- |
| Bronx         | 46                | 1,890         | 41,156  | 1,160,917  | 48,972           |
| Brooklyn      | 68                | 4,575         | 58,357  | 2,399,470  | 82,799           |
| Manhattan     | 41                | 1,823         | 37,872  | 1,174,640  | 33,865           |
| Queens        | 40                | 1,422         | 31,199  | 817,866    | 47,555           |
| Staten Island | 58                | 1,965         | 16,524  | 805,448    | 140,502          |
| Total         | 253               | 11,496 unique | 185,108 | 6,358,341  | 353,693          |

For comparison, the loaded Bus Company feed has 92 routes, 2,758 stops, 45,424 trips and 1,077,998 stop times.

#### Findings

1. **Every file lists the same 307 routes.** `routes.txt` is byte-identical in all five feeds, and only the trips differ.
   Each feed has trips for only its own routes (40 to 68 of the 307), and no route has trips in more than one feed.
   Loading must therefore take only routes that have trips, which gives 253 routes.
2. **52 routes are placeholders.** They have route type 711 (shuttle bus, such as the "L Shuttle Bus") and none has any trips.
   All 253 routes with trips are ordinary buses (route type 3).
3. **Route ids do not clash with anything loaded.** There is no overlap with the subway or Bus Company feeds, so the existing check that route ids are unique across feeds would pass.
4. **The loader cannot read most of these routes today.** It knows only the prefixes Q, QM, BX, BXM, B and BM, and it raises an error on any other.
   104 of the 253 routes use prefixes it does not know: M (42, Manhattan), S (31, Staten Island local), SIM (27, Staten Island express) and X (4, Brooklyn express).
   Seventeen route ids end in `+` (select bus service, for example `B44+`), which the id pattern already tolerates.
5. **Stop ids are one shared scheme across all MTA bus feeds.**
   - 170 stop ids appear in more than one borough feed, and the records are identical (zero metres apart).
   - 789 stop ids appear in both a borough feed and the Bus Company feed.
     These are the same physical stops: the two records are 13 m apart at the median and 148 m at most, with names formatted slightly differently (`E 23 ST / 1 AV` against `E 23 ST/1 AV`).
   - Stop ids should therefore be merged, not prefixed by feed, and the routes serving a shared stop should be the union across feeds.
     Where the records differ, one source has to be chosen for the name and coordinates.
   - The merged total is 13,465 bus stops (11,496 from the boroughs plus 1,969 only in the Bus Company feed), and every one is served by at least one route.
6. **Data is otherwise clean.** There are no duplicate stop ids, no missing coordinates, no trips without shapes, no stop times pointing at unknown stops and no unused stops.
   Every stop has `location_type` 0 and no parent station, like the Bus Company feed.
   The borough feeds add `zone_id` and `stop_url` columns, which are not needed.

#### Effect of loading them

| Measure                              | Bus Company feed only         | All bus feeds (actual)                                            |
| ------------------------------------ | ----------------------------- | ----------------------------------------------------------------- |
| Bus routes                           | 92                            | 345 (253 plus 92)                                                 |
| Total routes                         | 121                           | 374                                                               |
| Bus stops                            | 2,758                         | 13,465                                                            |
| Route lines                          | 421 lines, 55 thousand points | 1,503 lines (1,389 bus and 114 subway), 142 thousand points       |
| `/api/lines` size (removed in 0.3.0) | 1.3 MB raw, 147 KB gzipped    | 3.3 MB raw, 364 KB gzipped                                        |
| Proximity links                      | 3,229                         | 26,582 (22,612 bus to bus, 1,985 each way between bus and subway) |
| Subway stations with a nearby stop   | 140 of 496                    | 435 of 496                                                        |
| Most links on one place              | 12                            | 25                                                                |
| Places with more than 12 links       | 0                             | 143 (11 stations and 132 stops)                                   |
| Database size                        | 11 MB                         | 17 MB                                                             |
| Stop times to read                   | 1.6 million                   | 8.0 million, loaded in 4.4 seconds (section 4.5)                  |

The maximum of 25 links keeps the "no cap" decision valid.
The proximity step itself stays fast at 0.15 seconds.

#### Decisions taken when loading them

- Where a stop appears in several feeds, the NYC Transit borough record sets its name and position, and the MTA Bus Company record is used only for stops the boroughs lack. The routes serving a shared stop are the union across feeds.
- Routes come only from routes that have trips, which gives 345 bus routes in all.
- The 52 shuttle placeholder routes (route type 711) are skipped.
- New route groups: Manhattan local, Staten Island local and Staten Island express. The four X routes join Brooklyn express.
- All bus route groups start collapsed in the sidebar, because there are 345 routes.

## 4. Data pipeline (the loader)

Run with `uv run python -m app.loader`.
A full load of the subway and all six bus feeds takes about 4.5 seconds, and the command prints the time spent in each phase.

In short, the loader is a one-shot job and not part of the running API.
It reads the GTFS text files, works out what the map needs, and replaces the contents of the Postgres tables.
The API only ever reads Postgres.

### 4.1 Steps

1. Parse the subway feed, and each bus feed in its own process in parallel, then merge the bus feeds into one `Dataset`.
2. Derive proximity links from the stations and bus stops (section 5).
3. Choose a dataset version, which is the current time in milliseconds.
4. Open one connection, create the schema if a test schema is configured, and apply any new migrations.
5. In one transaction, truncate every data table and refill it with `COPY`, then write the `dataset_meta` row.
6. After the commit, point the Redis cache at the new version and delete entries from older versions.

Because step 5 is a single transaction, readers see either the old dataset or the new one, never a mixture.
If Redis is unreachable in step 6, the load still succeeds and logs a warning.

### 4.2 Parsing rules

- Routes keep their GTFS id. A route is an express variant when its short name is longer than one character and ends in `X` (6X, 7X, FX).
- Bus routes are grouped by id prefix: `M` Manhattan local, `Q` Queens local, `QM` Queens express, `BX` Bronx local, `BXM` Bronx express, `B` Brooklyn local, `BM` and `X` Brooklyn express, `S` Staten Island local and `SIM` Staten Island express.
  A route with any other prefix goes into an "Other bus" group listed last, and the loader logs a warning, so a new route family never stops a load.
  Within a group routes are ordered by their number, so Q6 sorts before Q10. Bus routes come after all subway routes.
- Bus feeds are parsed independently and merged in the order the folders are given, and the earlier folder wins where they overlap.
  The default order puts the five NYC Transit borough feeds first and the MTA Bus Company feed last.
- A bus route is kept only if it has trips in its feed, and routes of type 711 (shuttle buses) are skipped even if they ever gain trips.
  A stop is kept only if a kept route calls there.
- Route ids must be unique across feeds. The loader fails if a bus route id equals a subway route id.
- Routes serving a place come from `stop_times.txt` (section 4.5). Subway platform stops map to their parent station.
- Routes with a `+` in the id, such as `Q52+`, are select bus service routes and are parsed like any other.

### 4.3 Line geometry

`shapes.txt` holds 261 subway shapes and 1,542 bus shapes, with about 645,000 points in total.
Each shape is reduced for the map as follows:

1. Sort points by sequence and simplify with Ramer-Douglas-Peucker at 1.5e-5 degrees (about 1.7 m).
   The implementation is iterative, so very long shapes cannot hit the recursion limit.
2. Round coordinates to 6 decimal places.
3. Drop duplicates per route, treating a shape and its reverse as the same line.
   The N and S directions of a subway route share one geometry, so this halves the output.

The result is 1,503 lines with about 142,000 points: 114 subway lines and 1,389 bus lines.

### 4.4 Bus stop names

`pretty_stop_name` converts `GRAND CONCOURSE/E 161 ST` to `Grand Concourse/E 161 St`.
It keeps a small set of acronyms in upper case (JFK, LGA, LIC and similar) and lower-cases ordinals (`1ST` becomes `1st`).

### 4.5 Performance

With all six bus feeds the loader reads about 8 million rows of `stop_times.txt` (about 500 MB) to learn which routes call at each stop.
The answer is tiny (about 13,500 stops with a handful of routes each), because every route repeats the same stops on thousands of trips, so almost all of that work is repetition.
It was the slowest part of the loader and nearly all of the time.

Measured on this machine, which varies a lot between runs (see "Things to know"):

| Step                                           | Before                             | After                                                         |
| ---------------------------------------------- | ---------------------------------- | ------------------------------------------------------------- |
| Scanning `stop_times.txt` of the six bus feeds | 10.7 s (csv module, first profile) | 2.7 s (bytes split, repeated runs; 5.9 s on a cold first run) |
| Largest feed alone (2.4 million rows)          | 2.1 to 4.1 s                       | 0.86 s, repeated four times                                   |
| Whole parse step, one process                  | about 14 s                         | 6.8 to 8.7 s                                                  |
| Whole parse step, one process per feed         | not available                      | 3.2 to 4.0 s (7.2 s on a cold first run)                      |
| Real load, all phases                          | not measured before                | 4.4 s: parse 3.6, links 0.2, Postgres 0.6                     |

The scan was about three quarters of the time before and is about a third of it now.
Reading the other files (`trips.txt`, `shapes.txt`) and simplifying shapes was never the bottleneck and is unchanged.

What changed:

- **Bytes instead of the csv module.** Lines are split on commas without decoding them. One scan per file first confirms there are no quoted fields, and if there are, that file falls back to the csv module.
- **Almost no work per row.** A trip's rows are contiguous, so its route is looked up once per trip and its stops are gathered in a list and added to the route's set in one call.
- **Mapping afterwards.** "Route to stops" is inverted to "stop to routes" once, on distinct pairs, so the platform-to-station lookup is not repeated for every row.
- **One process per feed.** The six bus feeds are independent, so they are parsed in parallel and merged afterwards in a fixed order, which keeps the result identical to a serial load (a test checks this).

Things to know:

- A caller using the loader from its own script on macOS must guard it with `if __name__ == "__main__":`, because worker processes re-import the main module.
- Timing varies a lot with the machine. During this work a macOS storage scan was using most of a CPU core, which made the same step take two to five times longer. Use the per-phase timings the loader prints to see where time goes.
- Shape simplification (2 to 3 s across the feeds) is now the next largest cost. It is pure Python and runs inside each feed's process, so it is already parallel.

## 5. Proximity links

The bus feed has no transfer data, and the subway feed does not connect to buses.
Links are derived from coordinates in `backend/app/proximity.py`.

### 5.1 Rules

These rules were chosen by the project owner.

| Rule               | Value |
| ------------------ | --- |
| Distance           | Straight-line (haversine) distance of at most 150 m |
| Granularity        | Individual stops and stations, not clusters |
| When a link exists | From A to B only if B serves at least one route that A does not |
| Directional        | Yes. A link may exist one way only, for example from a stop with one route to a stop with two |
| Subway to subway   | Never derived. The MTA's own `transfers.txt` is authoritative |
| Walk time          | `distance x 1.3 / 1.2 m/s`, rounded to whole seconds |
| Cap per place      | None |

The factor 1.3 approximates the street grid compared with a straight line.
Walk time uses the same unit (seconds) as the MTA's `min_transfer_time`, so the UI treats both alike.

### 5.2 Algorithm

Places are bucketed into a grid of 0.002 degree cells, which is at least 150 m wide in both axes at New York's latitude.
For each place, only the 3 by 3 block of cells around it is examined, so the cost is close to linear in the number of places.
Computing all links for about 14,000 places takes about 0.2 seconds.

### 5.3 Results on the current feeds

| Measure                          | Value                           |
| -------------------------------- | ------------------------------- |
| Links stored                     | 26,582                          |
| Bus to bus                       | 22,612                          |
| Bus to subway                    | 1,985                           |
| Subway to bus                    | 1,985                           |
| Stations with at least one link  | 435 of 496                      |
| Bus stops with at least one link | 7,288 of 13,465                 |
| Median links per linked place    | 4 for stations, 2 for stops     |
| Maximum links for one place      | 25                              |
| Places with more than 12 links   | 143 (11 stations and 132 stops) |
| Walk time range                  | 0 to 162 seconds                |

The busiest place has 25 links, so no cap is needed and the panels stay readable thanks to "Show more".
With the Bus Company feed alone the maximum was 12 and 3,229 links existed.
Re-check this if more feeds are added.

## 6. Data model

The schema lives in `backend/migrations/0001_init.sql`.
Everything is in the connection's `search_path` schema, which is `public` normally and a throwaway schema in tests.

### 6.1 Tables

| Table                  | Key                                    | Purpose |
| ---------------------- | -------------------------------------- | --- |
| `route`                | `id`                                   | Both modes. Has `mode`, `route_group`, names, description, colors, unique `sort_order`, `is_express_variant`. |
| `subway_station`       | `id`                                   | Name, coordinates, and `in_station_transfer_s`: the seconds the MTA gives to change trains inside the station (its `transfers.txt` row from the station to itself), or `NULL` when it has none. |
| `subway_station_route` | `(station_id, route_id)`               | Which routes serve a station. |
| `subway_transfer`      | `(from_station_id, to_station_id)`     | Official walking transfers with `min_transfer_time` in seconds. |
| `bus_stop`             | `id`                                   | Name and coordinates, plus `cell_x` and `cell_y`, generated by Postgres, which put the stop in a grid cell (section 6.5) |
| `bus_stop_route`       | `(stop_id, route_id)`                  | Which routes serve a stop. |
| `line`                 | `id` (identity)                        | One simplified geometry per row. `coords` is JSONB `[[lon, lat], ...]`. Indexed by `route_id`. |
| `proximity_link`       | `(from_mode, from_id, to_mode, to_id)` | Derived links with `distance_m` and `walk_seconds`. |
| `route_pattern`        | `(route_id, direction, pattern_no, position)` | The distinct ordered lists of stations that subway trips call at, by direction (section 15.3). |
| `app_user`             | `id` (identity)                        | A user: Google account id, email, and the phone if verified (section 15.7). Never touched by a dataset reload. |
| `commute`, `commute_leg` | `id`; `(commute_id, position)`       | A user's saved commutes and their legs. The ids of routes and stations in a leg are not foreign keys, so a reload cannot touch them. |
| `phone_verification`, `notify_state`, `notification_log` | | The pending phone code, what the watcher has told a user on a date, and the messages sent or tried. |
| `dataset_meta`         | `id` (always true)                     | One row with the dataset `version`, load time and the proximity parameters used. |
| `schema_migrations`    | `name`                                 | Which migration files have been applied. |

### 6.2 Views

- `place` unions stations and bus stops as `(mode, id, name, lat, lon)`.
- `place_route` unions both route join tables as `(mode, place_id, route_id)`.

They let one query resolve the target of a link or list the routes of any place without branching on mode.

### 6.3 Design notes

- Subway and bus ids are separate id spaces. Every place is identified by the pair `(mode, id)`, and the API and UI never use a bare id across modes.
- `proximity_link` cannot use a foreign key because its endpoints live in two tables. The loader checks that every endpoint exists and aborts otherwise.
- Coordinates are plain `double precision`. PostGIS was considered and rejected for now (section 12).
- Line geometry is JSONB because the API returns it unchanged as GeoJSON and nothing queries inside it.
- The loaded database is about 17 MB.

### 6.4 Migrations

`app/db.py` applies `migrations/*.sql` in name order, one transaction per file, recorded in `schema_migrations`.
A Postgres advisory lock stops two migrators from running at once.
There are two migrations so far: `0001_init.sql` (the schema) and `0002_bus_stop_cells.sql` (grid cells for bus stops).
Because the loader refills data tables on every run, migrations only need to change structure.

### 6.5 Grid cells for bus stops

Bus stops are served by map area, and the area is a fixed grid so the answers can be cached and shared.

- A cell is one 1/20 of a degree square, about 5.5 km by 4.2 km in New York.
- A stop's cell is `cell_x = floor(lon * 20)` and `cell_y = floor(lat * 20)`. Postgres computes both as generated columns, so the app can never store a stop in the wrong cell, and an index on `(cell_x, cell_y)` makes a cell a single lookup.
- The cell size is multiplied, not divided (`* 20`, not `/ 0.05`), so Postgres, Python and JavaScript all produce the same whole number for the same coordinate. The browser relies on this to work out which cells cover its screen, and a test checks it for every stop.
- The current data fills 60 cells of a 12 by 9 grid (about 224 stops per cell on average, 763 at most).

## 7. Backend API

FastAPI app created by `create_app(settings)` in `backend/app/main.py`.
Endpoints are plain synchronous functions, which FastAPI runs in a thread pool, with a psycopg connection pool of up to 10 connections.

### 7.1 Startup

1. Load settings from the environment and `backend/.env`.
2. Open the connection pool.
3. Check `dataset_meta`. If empty, fail with a message to run the loader.
4. Create the Redis client and the live hub, if a URL is configured. The hub starts listening to the live channel.

Startup is near-instant because nothing is parsed from files.
The old in-memory design took about 5 seconds.

### 7.2 Endpoints

| Endpoint                           | Returns                                                           | Cached in Redis |
| ---------------------------------- | ----------------------------------------------------------------- | --------------- |
| `GET /api/health`                  | `{"status": "ok"}` after a database check                         | No              |
| `GET /api/routes`                  | List of all routes ordered by `sort_order`                        | Yes             |
| `GET /api/stations`                | GeoJSON points with `id`, `name`, `route_ids`, `has_transfers`    | Yes             |
| `GET /api/subway/lines`            | GeoJSON subway lines with `route_id`, `mode`, `color`             | Yes             |
| `GET /api/summary`                 | Counts of routes, stations and bus stops                          | Yes             |
| `GET /api/stations/{id}`           | Station with official `transfers` and derived `nearby`            | No              |
| `GET /api/bus/stops/{id}`          | Bus stop with derived `nearby`                                    | No              |
| `GET /api/bus/routes/{id}/line`    | GeoJSON lines of one bus route                                    | Yes, per route  |
| `GET /api/bus/groups/{group}/lines`| GeoJSON lines of every route in one bus group                     | Yes, per group  |
| `GET /api/bus/stops/cells/{x}/{y}` | GeoJSON points for the bus stops in one grid cell                 | Yes, per cell   |
| `GET /api/bus/stops/cells?cells=`  | Several grid cells at once, as `{"cells": {"x:y": GeoJSON}}`      | Yes, per cell   |
| `GET /api/search/stops?q=&limit=`  | Bus stops whose name contains `q`, names that start with it first | No              |
| `GET /api/live/trains`             | Live subway trains as server-sent events (section 14)             | No (streamed)   |

`/api/live/trains` is an `async` endpoint and the only one that is not a plain function, because it holds a connection open.
It answers 503 when no `REDIS_URL` is set.

Unknown ids return 404, and a subway route id given to the bus line endpoint is also a 404. So is an unknown or subway group name given to the group endpoint.
The first five rows are what the page loads when it opens.
The bus rows are loaded on request (section 9.9), so a page load does not carry thousands of stops and lines.
The earlier all-at-once endpoints, `/api/lines` and `/api/bus/stops`, were removed in 0.3.0.

A cell outside the area that has stops is answered as empty and is not stored, so requests for made-up cells cannot fill the cache.

The batch endpoint is what the browser uses, so a new area of the map costs one request, not one per cell.
`cells` is a comma-separated list of `x:y` pairs, for example `cells=-1480:814,-1479:814`.
Repeats are ignored, and at most 40 cells are accepted (the browser asks for at most 25).
A malformed pair or too many cells is a 422.
Every cell asked for is in the answer, empty ones included, so the browser can tell "no stops here" from "not loaded".
Each cell is cached on its own, under the same key as the single-cell endpoint, so the two share entries and a batch of mostly cached cells is cheap.
The answer for a batch has its own ETag, but the URL differs with the area, so a browser rarely revalidates one.
The extent of the area is itself cached, and is worked out from the data, not written into the code.
Stop search escapes `%` and `_`, so they are searched for as text, takes at least 2 characters, and returns at most 20 hits.

### 7.3 Response shapes

- A route has `id`, `mode`, `group`, `short_name`, `long_name`, `description`, `color`, `text_color`, `is_express_variant`.
- A transfer (official, subway only) has `station_id`, `station_name`, `min_transfer_time` and `route_ids`.
- A nearby entry (derived) has `mode`, `id`, `name`, `lat`, `lon`, `distance_m`, `min_transfer_time` (seconds) and `route_ids`. The coordinates let the map draw a link to a stop that has not been loaded.
- A stop search hit has `id`, `name`, `lat`, `lon` and `route_ids`.
- Nearby entries are ordered by distance, then name.
- `has_transfers` on a station is true only for official transfers, not derived links.

Payload sizes for the current data:

| Endpoint                    | Raw    | Gzipped |
| --------------------------- | ------ | ------- |
| `/api/routes`               | 92 KB  | 11 KB   |
| `/api/stations`             | 93 KB  | 12 KB   |
| `/api/subway/lines`         | 363 KB | 32 KB   |
| `/api/summary`              | 77 B   | 77 B    |
| **Page load, total**        | 534 KB | 55 KB   |
| One bus route line (Q58)    | 16 KB  | 1.5 KB  |
| One stop cell (a dense one) | 113 KB | 14 KB   |
| A stop search (6 hits)      | 1 KB   | 0.8 KB  |

Before 0.3.0 the page also loaded every bus stop (2.4 MB raw, 304 KB gzipped) and every line (3.4 MB raw, 364 KB gzipped), about 5.8 MB raw and 706 KB gzipped in all, so the page load is now about 92% smaller.

Responses are gzip-compressed by middleware.

### 7.4 HTTP caching

Cached endpoints send `Cache-Control: no-cache` and a weak `ETag` (a SHA-1 prefix of the body).
A request with a matching `If-None-Match` receives an empty `304 Not Modified`.
Detail endpoints send `Cache-Control: no-cache` without an ETag.
See section 11.3 for why this replaced an earlier `max-age=3600`.

## 8. Redis cache

Redis has two jobs.
This section covers the response cache.
Live trains use the keys `{prefix}:live:*` and are covered in section 14.
The two never share a key, and the loader's cache clean-up (`{prefix}:v*`) does not touch the live keys.

### 8.1 Key design

- Entries are stored at `{prefix}:v{version}:{name}`, for example `nyc:v1794937149542:subway-lines`.
- The names are `routes`, `stations`, `summary`, `subway-lines`, `bus-cell-extent`, one `bus-line:{route}` per bus route, one `bus-group-lines:{group}` per bus group and one `bus-cell:{x}:{y}` per grid cell. A route or cell is stored the first time someone asks for it, whether it was asked for alone or in a batch.
- The current version is stored at `{prefix}:dataset_version`.
- Entries never expire. The version, not a timer, decides freshness.
- The default prefix is `nyc`. It is needed because the Redis instance is shared with other projects.

### 8.2 Flow

1. A request asks the cache for a name.
2. The cache reads the version from Redis. If it is missing, it reads it from `dataset_meta` and stores it.
3. On a hit, the stored JSON bytes are returned.
4. On a miss, the response is built from Postgres and stored.

After a load, the loader writes the new version and deletes every key that does not start with the new version prefix.
Old entries become unreachable the moment the version changes and are then removed.

### 8.3 Failure behavior

All Redis calls use a 0.5 second timeout.
If Redis is down or slow, the cache logs a warning and the request is served directly from Postgres.
A test covers this case.

## 9. Frontend

Stack: React 19, TypeScript, Vite, MapLibre GL 6 through react-map-gl 8, and oxlint.
There is no CSS framework and no state library.
About 1,000 lines of TypeScript plus 133 lines of CSS.

### 9.1 Structure

| File                           | Role |
| ------------------------------ | --- |
| `App.tsx`                      | Owns all state. Wires search, panel, route filter and map. |
| `useTransitData.ts`, `api.ts`  | Loads routes, stations, subway lines and the summary in parallel on startup. `api.ts` is the one place that calls the API. |
| `useBusStops.ts`               | Loads bus stops by grid cell as the map shows them, and keeps what it loaded. |
| `useBusLines.ts`               | Loads a bus group's lines when the group is opened, or one route's line when it is picked, and keeps them. |
| `useLiveTrains.ts`             | Opens the live event stream while the subway layer is on, keeps the trains in a store, and retries when the API refuses. |
| `liveTrains.ts`                | The train store, and the pure functions that place a train on its track at a given time, give its heading, and work out its next stop and countdown. Tested with `node --test`. |
| `trainArrow.ts`                | Draws the direction arrow images on demand, one for each pair of route colors. |
| `components/TrainPanel.tsx`    | The panel for the followed train: direction, next stop and a countdown that ticks every second. |
| `components/TransitMap.tsx`    | The map: layers, hover, click, camera moves. |
| `components/StationSearch.tsx` | Combined search box. Routes and stations are searched in the browser, bus stops on the server. |
| `components/StationPanel.tsx`  | Details for a selected station or bus stop. |
| `components/RouteFilter.tsx`   | Layer toggles and route chips. |
| `components/Bullet.tsx`        | The route symbol: circle, diamond or bus pill. |
| `theme.ts`                     | The light or dark setting and the map colors for each. |
| `basemap.ts`                   | Fetches CARTO's basemap style and removes the detail layers (section 9.7). |
| `maplibre-worker.ts`           | Registers MapLibre's web worker (section 11.1). |
| `types.ts`                     | Types for API responses and selection. |

### 9.2 State

State lives in `App`:

- `layers`: whether the subway and bus layers are visible. Both start on.
- `activeRoutes`: the set of highlighted route ids. Empty means no filter.
- `selection`: `{mode, id, preview}` of the selected place, or none. A bus stop is not in the page's data, so whatever selected it (a search result, a click on the map or a nearby list) supplies a `preview` with its name, position and routes, and the panel shows that until the details arrive.
- `loaded`: the fetched detail for the selection, ignored unless it matches the current selection.
- `followedTrain`: the id of the train the camera is locked on to, or none. Following a train and selecting a place end each other.
- The live trains are not React state, because they change ten times a second. `useLiveTrains` keeps them in a `TrainStore` that the map reads, and React sees only the connection status and a train count refreshed once a second.

The selected place's name and routes are read from the already-loaded GeoJSON, so the panel appears instantly while the detail request is in flight.
Detail requests are cancelled when the selection changes.

Rules that keep the state consistent:

- Selecting a route or place in a hidden layer turns that layer on.
- Turning a layer off removes that mode's routes from the filter and clears a selection in that mode.

### 9.3 Map layers

All layers stay mounted for the whole session and are shown with `visibility`.
Their order, from bottom to top:

| Order | Layer               | Notes                                                                 |
| ----- | ------------------- | --------------------------------------------------------------------- |
| 1     | `bus-lines-casing`  | Thin white outline (translucent in dark mode), picked or open-group bus routes only |
| 2     | `bus-lines`         | Feed colors with 35% less saturation, picked or open-group bus routes only          |
| 3     | `lines-dim`         | Non-highlighted subway lines, only while filtering                    |
| 4     | `lines-casing`      | Wide casing so subway lines stand out                                 |
| 5     | `lines-colored`     | Subway colors, wide                                                   |
| 6     | `bus-stops`         | Visible from zoom 13, from the cells loaded so far                    |
| 7     | `bus-stop-selected` | Halo on the selected bus stop                                         |
| 8     | `transfer-links`    | Dashed lines to official transfers                                    |
| 9     | `nearby-links`      | Dotted lines to derived nearby places                                 |
| 10    | `stations`          | Larger markers for stations with official transfers                   |
| 11    | `station-selected`  | Halo on the selected station                                          |
| 12    | `station-labels`    | Station names from zoom 13                                            |
| 13    | `train-selected`    | Halo on the followed train                                            |
| 14    | `train-arrows`      | The direction arrow, from zoom 11, turned to the train's heading      |
| 15    | `trains`            | A circle in the route's color with a casing, above the stations       |
| 16    | `train-labels`      | The route letter inside the marker, from zoom 14                      |
| 17    | `train-hit`         | Invisible and larger than the marker, so a moving train is easy to click |

The bus lines and the subway lines are two map sources, and they must stay declared in that order so the subway is drawn on top.
No bus lines are shown until a bus route is picked or a bus group is opened in the sidebar, and the subway is shown in full until then.
Opening a group draws every line in the group, and closing it removes them.
While routes are picked, only the picked routes are drawn, even in an open group.
Hidden bus layers load nothing, whatever groups are open.
Subway lines sit above bus lines, and stations sit above everything.
Filtering works with expressions: a layer's filter matches the active route ids, and the subway dim layer shows the rest. Bus lines have no dim layer, because only picked routes, or the routes of open groups, are ever drawn.
Station and stop opacity drops to 0.2 when they do not serve a highlighted route.
Trains use the subway lines' filter, so while routes are picked only those routes' trains are drawn, and none while only bus routes are picked.
The `trains` source is rewritten about ten times a second directly on the MapLibre source (`setData`), not through React props.

### 9.4 Interactions

- Hovering a station or stop shows a popup with its name and route symbols.
- Clicking a place selects it. Clicking empty map clears the selection.
- Selecting a place flies the camera to it, with padding so it is not hidden behind the sidebar.
- Highlighting routes fits the camera to their lines, once every picked bus route's line has arrived. Clearing the filter returns to the whole-city view.
- Bus stops load by grid cell once the map is at zoom 13 or closer, in the cells on screen plus a margin of 20%, and each cell is requested only once. All the cells the map newly shows are requested together, in one request. Turning the Bus layer on while zoomed in loads the cells on screen.
- If a batch request fails, its cells are marked as not requested, so the next time the map shows them they are asked for again.
- Selecting a place draws dashed lines to its official transfers and dotted lines to its nearby places.
- Clicking a train follows it (section 14.5). Where several trains are under the pointer, the one whose centre is nearest to it is chosen, because the map reports the one drawn last.

### 9.5 Search

One input searches routes, subway stations and bus stops.
Routes and stations are searched in the browser, because they are already loaded. Bus stops are searched on the server, because they are not: typing waits 200 ms before asking, an answer to an out-of-date query is discarded, and a "Searching..." row shows meanwhile. Matches are ranked with prefix matches before substring matches, and at most 3 routes, 5 stations and 6 bus stops are shown.
A route also matches on its long name.
Up and down arrows move through results, Enter chooses and Escape clears.
Choosing a route highlights it, and choosing a place selects it.

### 9.6 Panels and route list

- A subway station panel lists its official transfers and its nearby bus stops, each with route symbols and walk time.
- A bus stop panel lists the routes serving it, and its nearby stops and stations.
- Nearby lists show 6 rows and expand with "Show more".
- The route list has ten collapsible groups: Subway and the nine bus groups, all collapsed at start. A group opens by itself when one of its routes is highlighted, so a route chosen from search or a stop panel is never hidden.
Opening a bus group fetches all of its lines in one request (up to about 600 KB raw for a group) and draws them.
Picking a route whose group has not been requested fetches just that route first, so the highlight is quick.
- When exactly one route is highlighted, a card shows its long name and description.

### 9.7 Visual design

- Subway routes use official circles. Express variants are diamonds. Bus routes are rounded pills.
- Bus colors are the feed's official colors with their saturation reduced by 35%, on both the map lines and the route pills, so the subway keeps the MTA's full colors and stands out. This is done in the frontend (`BUS_MUTE` in `useTransitData.ts`), and the API still serves the official colors.
- The theme follows the operating system setting (light or dark) and changes the basemap too. There is no manual switch.
- Basemaps are CARTO Positron and Dark Matter, simplified in the frontend by `basemap.ts`. It removes building outlines, side streets, alleys and footpaths, railroad lines, point-of-interest labels, street names other than major roads, house numbers, and the names of villages, hamlets, creeks and ponds. Water, parks, major roads, airports, borough boundaries and city and neighborhood names remain, so the transit lines are the most prominent thing on the map.
- Below 720 px wide, the sidebar becomes a panel at the top, the zoom buttons are hidden, and the map attribution stays visible.

### 9.8 Build and dev server

The dev server proxies `/api` to `http://127.0.0.1:8000`, configurable with `API_TARGET`.
The production build is a static bundle, split into chunks:

| Chunk             | Size, raw | Size, gzipped | Loaded                                  | Changes when                         |
| ----------------- | --------- | ------------- | --------------------------------------- | ------------------------------------ |
| `index` (the app) | 19 KB     | 7 KB          | At page load                            | The app's code changes               |
| `react`           | 219 KB    | 68 KB         | At page load                            | React is upgraded                    |
| `TransitMap`      | 24 KB     | 9 KB          | At page load, in parallel with the data | The map component changes            |
| `maplibre`        | 1,105 KB  | 300 KB        | At page load, in parallel with the data | MapLibre or react-map-gl is upgraded |
| MapLibre worker   | 519 KB    | 147 KB        | When the map starts                     | MapLibre is upgraded                 |

The sidebar does not need the map, so `App.tsx` loads `TransitMap` with `React.lazy`, and the sidebar is drawn as soon as the app, React and the data have arrived.
The download of the map chunks starts when the app module loads, in parallel with the data requests, and not when the data arrives.
A variant that waited for the data was measured and was slower to show the map.
Until the map is ready, the map area shows the plain background color (`.map-loading`), so nothing shifts.

`vite.config.ts` puts MapLibre and React in chunks of their own (`codeSplitting.groups`).
A chunk's file name contains a hash of its content, so a chunk that does not change keeps its name, and browsers keep it.
React has its own chunk because MapLibre uses it. Without that, the MapLibre chunk would import React from the app's chunk and get a new name after every app change, which was tested and happened.
Now an edit to the app changes only the `index` and `TransitMap` chunks, about 43 KB raw, and the 1.1 MB MapLibre chunk and React keep their names.

Measured in a real browser on a production build served with gzip, with the network limited to 1.6 Mbps and 150 ms latency, from when the page's HTML arrived (median of 5 runs):

| Measure                       | 0.3.2 (one bundle) | 0.3.3  |
| ----------------------------- | ------------------ | ------ |
| Sidebar with its routes shown | 3.65 s             | 2.15 s |
| Map drawn                     | 3.66 s             | 2.98 s |

The total download is the same, about 1.34 MB raw.
The gain comes from drawing the sidebar before the map code has finished, and from downloading the two in parallel.

### 9.9 How data loads and displays

When the page opens:

1. The browser gets the app from the Vite dev server.
2. The app asks for four things at once: routes, stations, subway lines and the summary. That is 55 KB gzipped.
3. For each, the API checks Redis for a stored copy under the current dataset version. On a miss it builds the response from Postgres, stores it, and returns it.
4. The browser keeps the data in memory. Bus route chips use the toned-down bus colors.
5. The map fetches its basemap style and tiles from CARTO, and the page's subway lines and stations are handed to MapLibre, which indexes them in a background worker and draws them on the GPU.

After that, data arrives only when it is needed:

| The user                                                 | The app fetches                                                 |
| -------------------------------------------------------- | --------------------------------------------------------------- |
| Picks a bus route (chip, search, or a stop's route list) | That route's line, once. Picking it again uses the stored copy. |
| Zooms or pans to zoom 13 or closer                       | The bus stop cells now on screen that it has not loaded yet, in one request |
| Types in the search box                                  | Matching bus stops, after a 200 ms pause                        |
| Selects a station or bus stop                            | That place's details (transfers and nearby places)              |
| Zooms or pans anywhere                                   | Only CARTO basemap tiles, plus the cells above                  |

Nothing in the browser is thrown away, so every cell and route line loaded stays for the session.
The most that can ever be loaded is every cell (about 2.4 MB raw) and every bus route line (about 3 MB raw), which would take deliberate effort.

## 10. Infrastructure and operations

### 10.1 Containers

| Service       | Container     | Host port | Notes |
| ------------- | ------------- | --------- | --- |
| Postgres 18.1 | `pg5433`      | 5433      | Holds the `nyc_transit` database. Other databases in it belong to other projects. |
| Redis Stack   | `redis-stack` | 6380      | RedisInsight UI on port 8001. No volume, so its data is lost if the container is removed. |

Both are pre-existing containers, started with `docker start pg5433 redis-stack`.
Neither container has a restart policy, so they must be started after Docker restarts.

### 10.2 Credentials

`backend/scripts/init_db.sh` creates a dedicated `nyc_transit` role and database inside `pg5433`, using the container's local superuser socket.
It generates a random password and writes `DATABASE_URL` and `REDIS_URL` to `backend/.env` with mode 600.
The password is never printed, and `.env` is git-ignored.
The script does nothing if `.env` already has a `DATABASE_URL`.
The application connects as `nyc_transit` only.

### 10.3 Configuration

| Setting        | Source                 | Purpose                                    |
| -------------- | ---------------------- | ------------------------------------------ |
| `DATABASE_URL` | env or `.env`          | Required                                   |
| `REDIS_URL`    | env or `.env`          | Optional. No caching if absent             |
| `DB_SCHEMA`    | env                    | Isolates data in one schema. Used by tests |
| `CACHE_PREFIX` | env                    | Redis key prefix. Default `nyc`            |
| `LIVE_POLL_INTERVAL_S` | env or `.env`  | Seconds between polls of the MTA. Default 30 |
| `LIVE_TTL_S`   | env or `.env`          | How long stored trains survive without the worker. Default 300 |
| `LIVE_STALE_AFTER_S` | env or `.env`    | A feed failing this long loses its trains. Default 180 |
| `LIVE_FETCH_TIMEOUT_S` | env or `.env`  | Timeout for one feed request. Default 10  |
| `SESSION_SECRET` | env or `.env`        | Signs the login cookie. Without it sessions end at each restart |
| `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` | env or `.env` | Sign-in with Google. Without them `/api/auth/google/login` answers 503 |
| `PUBLIC_URL`   | env or `.env`          | Where the browser reaches the app, for the sign-in redirect. Default `http://localhost:5173` |
| `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TWILIO_FROM_NUMBER` | env or `.env` | SMS. Without all three, messages are only logged |
| `WATCH_LEAD_S`, `WATCH_INTERVAL_S` | env or `.env` | The watcher looks at a commute this long before it leaves (default 3600), every this many seconds (default 30) |
| `API_TARGET`   | env or `frontend/.env` | Backend URL for the dev proxy              |

Both `backend/.env.example` and `frontend/.env.example` document every setting, and a variable set in the shell overrides the `.env` file.

The loader reads the feed folders from `gtfs/` by default and accepts `--subway-dir`, a repeatable `--bus-dir` (earlier folders win where feeds overlap) and `--workers`.
Bus folders that do not exist are skipped with a message, and with none present it loads the subway only.

### 10.4 Running

See the README for the exact commands.
In short: start the containers, run `init_db.sh` once, download the feeds, run the loader, then start the API, the ingest worker and the frontend.
The worker takes `--once`, `--interval SECONDS`, `-v` (also reports the trains it skips) and `--log-stream`, which prints every train it puts into Redis and every one it removes on each poll, one line each:
`+ A   S  060700_A..S58R  H10 -> H11  leaves 10:07:12  arrives 10:08:58  9 points`.
Start the API with `--timeout-graceful-shutdown 5`.
Browsers hold the live stream open for as long as the page is, and without that option uvicorn waits for them when it is stopped, so Ctrl-C hangs (tested).
With it the server stops in about 4 seconds, and logs a cancelled task for each open stream, which is expected.

## 11. Testing and quality

### 11.1 Backend (1224 tests, about 35 seconds)

| Area                               | What is covered |
| ---------------------------------- | --- |
| Proximity                          | Distance accuracy, radius edges, grid cell boundaries, directional links, no subway-to-subway links, walk time formula |
| Geometry and names                 | Simplification, reversal-independent identity, stop name cleanup |
| API                                | Route counts and ordering, bus grouping, GeoJSON validity, official transfer symmetry, nearby links round trip, 404s |
| HTTP caching                       | `no-cache` and ETag, 304 on match, 200 on mismatch |
| Loader                             | Subway-only load, idempotent reload with a higher version and per-phase timings, refusing to start on an empty database |
| Bus feed merging (synthetic feeds) | Shuttles and routes without trips skipped, first feed wins on shared stops with routes unioned, same trip ids in two feeds do not mix, grouping and natural ordering, unknown prefix handling, plain, CRLF and quoted `stop_times` give the same answer, unknown trips are an error, route id clash with the subway, parallel equals serial |
| Redis                              | Versioned keys, a hit really comes from Redis, eviction rebuild, stale key removal on reload, API works with Redis down |
| Realtime feeds (synthetic protobuf) | A vehicle joins its trip update, trips without a vehicle are skipped, garbage is rejected |
| Track segments                     | Path runs along the line in either direction, starts and ends exactly on the stations, picks the line that passes both, falls back to a straight line |
| Train records                      | Standing train, train whose stop has dropped out of the list, end of line, which station a moving train left (and when it cannot be known), minimum duration, unknown stops, what counts as a change |
| Live store (real Redis)            | Store and announce with revisions, removals, ids that need escaping, no message when nothing changed, expiry kept alive, read by feed |
| Ingest worker (fake MTA, real Redis) | First poll, repeat poll publishes nothing, a train leaving the feed, a train moving on, a failing feed keeps its trains for a while and then loses them, a feed coming back, not-a-feed bytes, unknown stops counted |
| Live hub (real Redis)              | Snapshot first and no replay, ordered updates, one subscription for many connections and many streams, a message that cannot be read gives a new snapshot, a missed message gives a new snapshot, an older message is skipped, a slow browser is resynced, keepalives, expired trains clear the browser, stopping ends open streams, 503 without Redis |

Integration tests load the real feeds into a throwaway schema with its own Redis prefix, then drop both.
They never touch the real dataset, and tests skip with a clear reason if Postgres, Redis or the feeds are missing.
The suite needs the containers running.

### 11.2 Frontend

Checks are `tsc -b`, `oxlint`, `npm test` and the production build.
`npm test` runs 24 unit tests with node's built-in test runner (`node --test`), which runs TypeScript directly, so it adds no dependency.
They cover the live train logic only: placing a train on its path at a time (before it leaves, after it arrives, by distance and not by point count, bends, one-point paths), which way it is heading (the four compass points, the reverse direction, each stretch of a bend, before and after the journey, no heading for a one-point path), the next stop and countdown, the train store, the server-clock offset and the marker labels.
The rest of the UI has no automated tests.
UI behavior has been verified by driving the app in headless Chrome, which is manual and not part of the repository (section 14.6).

### 11.3 Defects found and fixed

These shaped the current design and are worth remembering.

| Defect                                       | Cause                                                                       | Fix                                                           |
| -------------------------------------------- | --------------------------------------------------------------------------- | ------------------------------------------------------------- |
| Blank map in dev and production              | Vite does not emit MapLibre's worker file                                   | `maplibre-worker.ts` bundles it explicitly with `?worker&url` |
| Layer rejected with "filter: array expected" | Passing `filter={undefined}` to a layer                                     | Always pass a valid expression                                |
| Layers lost their `source`                   | react-map-gl injects `source` into direct children only, not into fragments | Removed fragments                                             |
| Lines covered stations after toggles         | Conditionally mounted layers are re-added on top of the stack               | All layers stay mounted and use `visibility`                  |
| Empty route list and no lines in the browser | `Cache-Control: max-age=3600` kept an old response shape                    | `no-cache` with ETag, and `cache: 'no-cache'` on the client   |
| Slow geometry test (42 s)                    | Quadratic worst case on a zigzag                                            | Test uses a smooth curve                                      |

## 12. Decision log

| Decision                    | Choice                                                                                                        | Alternatives considered                                         | Why |
| --------------------------- | ------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------- | --- |
| Database host               | Reuse the `pg5433` container with a new database                                                              | New container, host Postgres                                    | Reuses what exists. Only a new database and role are added |
| Database access             | Dedicated role and generated password                                                                         | Superuser, manual SQL                                           | Least privilege, nothing shared |
| Spatial work                | Compute links in Python and store them                                                                        | PostGIS, earthdistance                                          | The data is small. PostGIS needs a different image |
| Redis instance              | Existing `redis-stack` on 6380                                                                                | New container, host Redis                                       | Reuse. RedisInsight helps with the later pub/sub work |
| Redis role                  | Cache, and from 0.4.0 live trains over pub/sub                                                                | Wire pub/sub before there is live data                          | The channel and message shape were designed once real live data existed (section 14) |
| Cache invalidation          | Versioned keys, no TTL                                                                                        | Fixed TTL, manual flush                                         | The feed is static, and a reload invalidates instantly |
| Runtime data source         | Query Postgres per request                                                                                    | Load into memory at startup                                     | Postgres is the source of truth, and startup is instant |
| Stored data                 | Everything the map needs, not timetables                                                                      | Full `stop_times`, raw GTFS mirror                              | Keeps the database small. Revisit for the live phase |
| Python DB layer             | psycopg 3 with SQL migrations                                                                                 | SQLAlchemy and Alembic, asyncpg                                 | Explicit SQL and no ORM. Endpoints stay synchronous |
| Duplicate bus stops         | The NYC Transit record wins over the Bus Company record, routes are unioned                                   | Bus Company first, prefix ids per feed                          | Same physical stop, so merge. NYC Transit is the primary source |
| Shuttle routes              | Skipped                                                                                                       | Load them                                                       | They are placeholders with no trips |
| Bus route groups            | Nine groups, X routes with Brooklyn express                                                                   | Fewer, coarser groups                                           | Matches how riders think of the routes |
| Basemap detail              | Remove building, side street, rail and small label layers from CARTO's style in the frontend                  | Keep full detail, a different basemap provider, a detail toggle | Keeps the familiar basemap but lets the transit lines stand out. No new service |
| Bus data loading            | Bus stops by map area on request, bus lines per open group or picked route on request (changed in 0.3.1)                           | Everything at page load, stops and lines both by area           | The page load was 706 KB gzipped, 97% of it bus stops and lines. Stops are invisible below zoom 13 anyway |
| Area for bus stops          | Fixed grid cells of 1/20 degree, one cached entry per cell                                                    | The exact screen rectangle                                      | Fixed cells are shared by every user and cacheable in Redis. A rectangle is different every time |
| Requests for cells          | One request for all the cells the map newly shows, each still cached on its own (added in 0.3.2)              | One request per cell                                            | A first look at zoom 13 took 12 requests. Per-cell cache entries are kept, so a batch shares them with the single-cell endpoint |
| Frontend chunks             | The map component lazy-loaded, started at once, with MapLibre and React in their own chunks (added in 0.3.3) | One bundle. Or start the map chunk after the data arrives       | Sidebar 41% sooner and map 19% sooner. Waiting for the data made the map 1.1 s later. Separate library chunks keep their names across app changes |
| Bus stop search             | On the server                                                                                                 | Only stops already loaded                                       | Stops are not all in the browser, and search should find any of them |
| Route groups in the sidebar | All ten collapsed at start (changed in 0.2.2)                                                                 | Expanded, or subway always visible                              | 374 routes make the sidebar very long. Collapsed, the list fits on one screen |
| Loader parallelism          | One process per bus feed                                                                                      | Single process                                                  | The feeds are independent and parsing dominates the load |
| Link scope                  | Bus to bus and bus to subway                                                                                  | Bus to subway only, also subway to subway                       | Subway data is authoritative where it exists |
| Link radius                 | 150 m                                                                                                         | 250 m, 400 m                                                    | Roughly one or two blocks, fewest false links |
| Walk time                   | Distance x 1.3 / 1.2 m/s                                                                                      | Straight-line at 1.4 m/s, distance only                         | Approximates street detours |
| Link granularity            | Individual stops, pairs that add a route                                                                      | Clustered hubs, all pairs                                       | No new entity. Changed from hubs at the owner's request |
| Link cap                    | None                                                                                                          | Nearest 5 or 10                                                 | Maximum observed is 12 |
| Bus colors                  | Feed colors                                                                                                   | Own palette                                                     | Matches the MTA. Express routes share one green |
| Live data scope (0.4.0)     | Subway trains, all eight feeds                                                                                | One feed first, buses too                                       | The feeds need no key and a poll of all eight takes under a second, so there was no reason to start smaller |
| Live broker (0.4.0)         | Redis pub/sub, with Kafka as a later step                                                                     | Kafka now, no broker                                            | Pub/sub is the brief's first step. The broker separates the one process that polls the MTA from any number of API processes and browsers |
| Live state (0.4.0)          | A Redis hash of every train is the truth, and pub/sub only announces changes                                  | Replay messages to new browsers, or a full snapshot per message | A browser that connects later is correct at once from the hash, and the channel needs no history |
| Live messages (0.4.0)       | Only the trains that changed, each message carrying a revision number                                         | A full snapshot every poll                                      | A message is a few KB instead of 160 KB. A revision out of sequence tells a reader it missed one, so it reads the hash again |
| Atomic publish (0.4.0)      | One Lua script updates the hash, raises the revision and publishes                                            | Three separate commands                                         | A reader that takes the revision and the hash together always gets a matching pair, so no change is lost or applied twice |
| Browser delivery (0.4.0)    | Server-sent events                                                                                            | WebSocket, polling                                              | The browser only listens, SSE reconnects by itself and needs no extra library. It works through the dev proxy |
| Many browsers (0.4.0)       | One Redis subscription per API process, shared by all its connections                                        | One subscription per browser                                    | A thousand browsers on a process cost one Redis connection |
| Train position (0.4.0)      | Slide each train along its line between two stations, from the feed's own times                               | Show each train at its last station                             | Chosen by the owner. It looks live between polls, and costs only the path cutting in `segments.py` |
| Layer visibility            | Both layers on by default, bus lines thin with white outline, shown for picked routes or open groups (changed in 0.3.1) | Bus off by default                                              | The owner wanted bus routes visible |

## 13. Known limitations and risks

- **Live data covers subway trains only.** Buses, arrival predictions and service alerts are not shown. The structure of the rest of the map is still the static schedule.
- **Train positions are estimates.** The feed gives a stop and a time, not a position. A train is placed between its two stations in proportion to the time, and it can sit at the end of its stretch when it is running late.
- **A third of the trains stand at their first station.** The feed lists a trip as heading for stop number 0 before it leaves, and these are drawn standing at that station (210 of 648 when measured). A train that has not been seen at its previous station is also drawn standing at its next one until it gets there, but that was 2 of 648.
- **Stops that are not in the static data are skipped.** Stop `H19` appears in the live feed and not in the static one, which left out 15 of 648 trains when measured. The worker counts them. The static feed would need to be reloaded.
- **One ingest worker.** Running two would publish every change twice, and the browsers would handle that correctly, but it is wasted work. There is no election between workers.
- **A stopped worker is noticed after about 5 minutes.** The stored trains expire 300 seconds after the last poll, and the hub clears browsers on its next 15-second beat after that. A feed that fails while the others work loses its trains after 3 minutes.
- **Trains overlap at the city view.** Several lines share a track through Manhattan, and at the whole-city zoom trains on it share pixels, so a click picks the nearest one of them, which may not be the one meant. Zooming in separates them.
- **No arrow for a train that is not going anywhere.** A train at the end of its line, or one whose last station is not known yet, has no heading to show.
- **Countdowns are estimates.** They are the feed's predictions, which change between polls, and they are not corrected for how late the train usually runs.
- **The sidebar's title line wraps when a panel makes it scroll.** The scroll bar takes some of its width. This was already so for the station panel.
- **Live stream is not compressed.** The event stream is sent as it is, so a browser receives about 2 KB a second at the default 30-second poll (3 KB at 20 seconds, measured), and 160 KB for the first picture. Compressing a stream is left out so that events are never held back.
- **Bus coverage depends on the feeds loaded.** All five NYC Transit borough feeds and the MTA Bus Company feed are loaded. Long Island Rail Road, Metro-North and the supplemented subway feed are not.
- **Schedule ignored.** Routes appear at stops regardless of time of day, and routes that run only in rush hour or only on weekends are not distinguished.
- **Straight-line links.** Walk times ignore streets, rivers, rail yards and one-way barriers. Two stops 100 m apart across a highway still link.
- **Duplicate-looking results.** Many bus stops share a name (one per direction), so search can show near-identical rows.
- **Shared infrastructure.** Postgres and Redis serve other projects too. A stopped Docker daemon, a removed Redis container or a volume cleanup affects this project.
- **Redis is ephemeral.** `redis-stack` has no volume. That is fine for a cache and for live trains, which a restarted worker rebuilds in one poll, but it would not be for stored messages. Pub/sub keeps no history, which is why replay needs Kafka (section 14.7).
- **Feeds are not in git.** A fresh clone must run `python -m app.download_feeds` first. It needs internet access and the MTA's server being up, and it has no checksum to check the files against, because the MTA publishes none.
- **Feeds expire.** The bus feeds are valid only to 2027-01-02 and the subway feed to 2027-05-15, so reload with current exports after that. The MTA replaces the bus files about four times a year.
- **Bundle size.** The frontend still downloads about 1.34 MB of JavaScript (300 KB of it gzipped for MapLibre), because the map is the page. It is split into chunks (section 9.8) so the sidebar does not wait for it, but the total is unchanged.
- **Development setup only.** There is no authentication, rate limiting, CORS policy (the dev proxy avoids needing one), container image, CI or monitoring.
- **Loaded data is never released.** Bus stop cells and route lines stay in the browser for the session. That is bounded, at about 5 MB raw even if everything were loaded, but a long session on a small device would not shrink it.
- **Accessibility is partial.** Search, chips and panels have labels and keyboard support, but the map itself is not keyboard-navigable.
- **The basemap simplification depends on CARTO's layer ids.** If CARTO renames layers, the removed layers would reappear (the map still works), and the id patterns in `basemap.ts` would need updating. The map also waits for one extra small request, the style file, before it appears.
- **Basemap tiles come from a third party, with usage terms.** Zooming and panning request vector tiles from CARTO's CDN, so the map needs internet access, and the browser caches tiles for 30 days. According to CARTO's FAQ (checked 2026-11-16):
  - The free tier is 5 million tile requests a month for non-commercial use and 1 million for commercial use. Above that, commercial use needs a paid plan. CARTO's FAQ lists Basemaps Commercial at $500 a month or $5,000 a year.
  - Raster basemap tiles stopped being served without an API key on 2026-09-25. This app uses the vector styles, which still load without a key today (tested), but the FAQ says the requirement may extend to vector, and recommends adding a key.
  - CARTO and OpenStreetMap credit must stay visible on the map. The compact attribution control provides it, so it must not be hidden.
  - A typical session here makes a few dozen tile requests (6 to 12 per zoom level), so the free limits are far from a concern for personal or development use. A public deployment would need to count them.
  - If CARTO requires a key for vector tiles, a free key would be added to the style and tile URLs in `basemap.ts`.
  - CARTO's terms (https://www.carto.com/legal/basemap-terms/, section 1.g) define commercial use as use in or for a website, application, product or service that is offered for a fee, that generates revenue (including through advertising), or that is operated by or on behalf of a business in the course of its trade or profession. Non-commercial use is any other use, including personal, educational, academic, research and non-profit use.
  - Before a public deployment: the terms say to always use the service with your own API key (section 8), and above the free limit CARTO may rate-limit, suspend or block use at any time and without notice (section 12.e). Rate limiting would leave the basemap blank. Describe the use accurately when the key is issued, since free access depends on it (section 3.b).
- **Little frontend testing.** Only the live train logic has unit tests (section 11.2). UI regressions elsewhere are caught only by manual checks.
- **The MTA's realtime feeds have their own terms.** The static data page says so, and the feeds are read without a key today. Check the terms before a public deployment.

## 14. Live trains

Built in 0.4.0.
The brief was to start with Redis pub/sub and later move to Kafka, so this section describes the pub/sub design and then what is left (section 14.7).

### 14.1 Data

The MTA publishes one GTFS-realtime feed for each group of subway lines, and they need no API key.
`ingest.py` polls eight of them: `123456S`, `ACE`, `BDFM`, `G`, `JZ`, `NQRW`, `L` and `SI`.
Each is a protobuf message with two kinds of entity for every running trip:

- A vehicle: the platform it is at or heading for (`H11S`), a status (`STOPPED_AT`, `INCOMING_AT` or `IN_TRANSIT_TO`), a stop number and the time of the report.
- A trip update: the stops still ahead, each with an arrival and a departure time.

Neither carries coordinates.
A platform id is a station id with `N` or `S` added, so the position comes from the station in Postgres.
A trip with an update and no vehicle has not left its terminal and is skipped.
At the time of writing the eight feeds held 648 vehicles, and a poll of all of them took 0.3 to 1 second.

### 14.2 From a feed to a train record

`realtime.py` joins each vehicle to its trip update.
`trains.py` turns that into a record describing one stretch of track and when the train covers it:

```
{"id": "ace:060700_A..S58R", "feed": "ace", "route": "A", "dir": "S", "cur": "H10", "seq": 34,
 "from": "H10", "to": "H11", "t0": 1795020409, "t1": 1795020520, "path": [[-73.8, 40.6], ...]}
```

The train is at the first point of `path` until `t0`, at the last from `t1`, and in between it is on the path in proportion to the time.
How `from`, `to`, `t0` and `t1` are chosen:

| Feed says | Record |
| --- | --- |
| Stopped at X, and a stop ahead | From X to the next stop. It leaves at X's departure time (or now, if X has dropped out of the list) and arrives at the next stop's arrival time |
| Stopped at X, nothing ahead | A one-point path at X. The train does not move |
| Heading for Y, and the last poll saw it at or heading for the stop before | From that stop to Y. It left when the vehicle reported, and arrives at Y's arrival time |
| Heading for Y, same stretch as last poll | The same `from` and `t0` as before, with the newest arrival time |
| Heading for Y, nothing known about where it came from | A one-point path at Y, until it gets there |

The feed names only the stop a train is heading for, so the station it left comes from the previous poll.
`cur` and `seq` are stored for that reason.
They work because stop numbers in a trip count up by one.

`segments.py` cuts the path.
It projects both stations onto each of the route's line shapes, takes the shape that passes closest to both (within 200 m), and keeps the part between them, with the stations themselves as the end points.
With no shape near both it uses a straight line.
That never happened in testing: of 400 moving trains, 117 had straight two-point paths, and every one was a genuinely straight stretch of track.
Paths are cached by route and station pair.

Measured on the live feeds on 2026-11-18, of 648 trains:

| Share | State |
| --- | --- |
| 60% | Moving along a path (310 standing at a station with a next stop, 85 in transit) |
| 32% | Not yet left their first station |
| 4% | At the end of their line |
| 2% | Left out, because their stop is not in the static data |
| 0.3% | In transit mid-route with no known previous station |

An average record is 258 bytes with 5 path points, and the whole state is 160 KB (30 KB gzipped).

### 14.3 Redis

| Key | Type | Content |
| --- | --- | --- |
| `{prefix}:live:trains:{feed}` | hash | One per feed (`ace`, `bdfm`, ...). Train id to record, as JSON. The current state of that feed. Expires 300 s after the feed's last poll |
| `{prefix}:live:rev` | counter | Goes up by one with every announced change |
| `{prefix}:live:updates` | channel | One message per change: `{"rev", "set": [records], "remove": [ids]}` |
| `{prefix}:live:predictions:{feed}` | hash | Trip id to the trip's predicted stops, for the commute watcher (section 15.4). Not published. Replaced on each poll, and expires like the trains |

The worker keeps no train state of its own.
Each poll it reads the stored trains of that feed, from the feed's own hash and no other, builds the new records and compares them: a train is changed when its stretch differs or its times moved by more than 10 seconds, and removed when it has left the feed.
Only the changes are published, and a train that has not meaningfully changed keeps its stored record.
Typically 40% of the trains change in a poll, which is 15 to 25 KB for the busiest feed and a few KB for the others.

The hash update, the counter and the publish run as one Lua script (`live.py`).
Because Redis runs a script without interruption, a reader that takes the counter and every feed's hash together in a transaction always gets a set that match.
That is what lets a browser join the stream without missing or repeating a change.

### 14.4 API stream

`GET /api/live/trains` is a server-sent event stream.
`LiveHub` (`hub.py`) is one stream, the trains or one bus group, and gives each connected browser its own bounded inbox.
`LiveListener` holds one Redis subscription for the whole API process, to the channel of every stream, and passes each message to the hub whose channel it came on.
A connection:

1. Registers its inbox, so nothing published from now on is lost.
2. Reads the revision and every train together, and sends them as a `snapshot` event.
3. Sends each message from its inbox as an `update` event, skipping any whose revision is no newer than the snapshot.

Every event carries `now`, the server's clock, which the browser uses to place trains on their paths.
The connection sends a new snapshot instead of carrying on when:

- a message arrives whose revision is not the next one, which means it missed one;
- the browser's inbox is full (64 messages), so a slow browser is resynced and never buffers without limit;
- the hub's Redis connection dropped and came back, because anything published meanwhile is lost;
- on a 15-second idle beat the stored trains no longer exist, which is what a stopped worker looks like, since Redis announces nothing when a key expires. The browser then gets an empty snapshot.

An idle connection gets a keepalive comment every 15 seconds.
The response is marked `no-cache, no-transform` and is not compressed, and `retry: 3000` tells the browser how long to wait before reconnecting.

### 14.5 Browser

`useLiveTrains` opens the stream while the subway layer is on, and closes it, and clears the trains, when it is turned off.
An `EventSource` reconnects by itself after a dropped connection but not after an HTTP error, so the hook retries every 5 seconds when the API refuses or is down.
Trains from a connection that has been down for 30 seconds are removed.

`TrainStore` keeps each train with its path measured in metres.
About ten times a second the map computes every train's position and writes the result to its `trains` source.
The time it uses is the browser's clock plus an offset to the server's clock, smoothed over messages, so a wrong clock on the computer does not move the trains.
The sidebar shows "N trains live", "Connecting to live trains...", "Live trains unavailable" or "Live trains paused", in a line that is always there so nothing shifts.

**Direction.** Each stretch of a train's path has a heading, in degrees clockwise from north, worked out when the train arrives. The train's heading is that of the stretch it is on, so an arrow turns on a bend. Before a train leaves it faces the way it will go, and after it arrives it keeps facing the way it came. A train with a one-point path has nowhere to go and no arrow.
The arrow is a symbol layer turned to the heading, and sized from the marker's radius so that it sits just outside it. Its image is drawn on a canvas the first time the map asks for it (the `styleimagemissing` event, which also covers a change of theme, because a new style discards added images). It is filled with the route's label color, white on most routes and black on yellow ones, and outlined in the route's color, because it lies along a track of the route's own color. The first version filled it with the route's color and it disappeared into the track.

**Following a train.** Clicking a train locks the camera on to it and opens `TrainPanel` in the sidebar, in place of any selected place.
The camera flies to the train and zooms in to 15 if it was further out, and then about ten times a second the map moves the centre to the train's position, in the same loop that moves the markers, so the train stays exactly in the middle of the part of the map that the sidebar does not cover. The loop waits while the person is zooming, which a jump would cut short.
The lock ends when the person drags the map, presses Escape, clicks the close button or empty map, or chooses a place. If the train leaves the feed, the panel says so and the camera stops.
The panel shows the direction (northbound or southbound, as the feed gives it), the next stop, a countdown to it that ticks every second, and the clock time of arrival. A train that has not left its station says when it will leave. A train at the end of its line says so. The next stop and its time are the feed's own, and the MTA's estimates move from poll to poll, so a countdown can go up as well as down.
While the camera is moving, the map's viewport report, which loads bus stops, is limited to once a second.

### 14.6 Verified

Against the real MTA feeds and a real browser on 2026-11-18, through the Vite proxy:

- The stream sent a snapshot of 640 trains (166 KB), then consecutive revisions, one for each feed that changed, of 1 to 23 KB each, and keepalives while idle.
- The page showed "631 trains live", with trains on their lines in each route's colors, route letters inside the markers from zoom 14, and no console errors.
- Between two screenshots 6 seconds apart the trains had moved along the track.
- Picking route A left only A's trains, and turning the subway layer off removed the trains, the stream and the count, and turning it on again reconnected.
- Light and dark themes were checked.
- Direction arrows were checked at zoom 14 to 15 in both themes: they point along the track, opposite trains point opposite ways, and a white arrow can be read on the blue and purple lines.
- In a real browser, clicking a train that has no neighbor within 14 pixels opened the panel for that train (route, direction, next stop, a countdown), flew to it, and held it at the centre of the visible map to the pixel for 8 seconds. Dragging the map, Escape and clicking empty map each ended the lock, and there were no console errors.
- The first version picked the topmost train under the click, and clicking an F train opened an M train, so the click now takes the nearest one. At the city view, where several trains share a pixel, no click can tell them apart, and a person zooms in.
- Stopping the API with an open stream hangs unless `--timeout-graceful-shutdown` is given.

### 14.7 Not built

- **Kafka.** Redis pub/sub is fire-and-forget. Moving to Kafka is needed only to keep messages for replay or history, for example to replay a day of trains or to let a second consumer start from the past. The seams stay as they are: the worker's output is a list of changed records and removed ids, and the hub only needs something to subscribe to.
- **Buses, alerts and arrival predictions.** Bus positions are a separate feed. Arrivals would need the stop times to be stored, which the schema does not do.
- **Interaction with a train.** Hovering or clicking a train does nothing. The feed has no destination name to show.
- **More than one worker.** See section 13.

## 15. Commutes

A signed-in user saves a commute: the same chain of rides and walks they take on chosen days.
The app watches the live trains before the usual leave time and sends an SMS when the commute is at risk.
The tests were written from this section before the code, and the code is checked against them.
Times are epoch seconds (UTC) inside the code, and local New York time (`America/New_York`, DST aware) at the edges: what the user types, and what a message says.

### 15.1 What a commute is

- Legs, in order: a ride (a route, from a station, to a station, in a direction) or a walk (a number of seconds).
- A schedule: the days of the week (ISO, 1 is Monday), the usual leave time (when the user leaves their door), and the arrive-by time, both on the same day, with arrive-by later than leave.
- `start_walk_s`: the walk from the door to the first station. `end_walk_s`: the walk from the last station to the destination.
- `margin_s` (default 600): the user wants to arrive at least this long before arrive-by.
- `gap_s` (default 600): the longest the user accepts to wait for a train.
- The user picks only the rides: a route, a "from" station and a "to" station.
  The direction is worked out from the picks (15.3), and the walks between rides are filled in (15.7).
- Subway only. Buses are not part of a commute yet.

### 15.2 When a commute is a problem

A commute is replayed against the predicted trains, as if the user left at the usual leave time.
`evaluate` (15.5) gives one of four statuses:

- `unknown`: some ride has no usable train in the predictions. Nothing can be said.
- `late`: the user would arrive with less than `margin_s` to spare, that is `arrive_by - arrival < margin_s`.
- `gap`: the arrival is fine, but the wait for some train is longer than `gap_s`.
- `ok`: neither.

`late` wins over `gap` when both hold, and the gap leg is still reported.
`late` and `gap` are the problems.

### 15.3 Stop patterns and direction

The loader stores, for each subway route and direction, every distinct ordered list of stations a trip calls at (a pattern).
The direction is the `N` or `S` at the end of the platform ids in the trip's `stop_times`.
Station ids are the parent stations, so a pattern is a sequence of station ids.

- Table `route_pattern(route_id, direction, pattern_no, position, station_id)`, primary key `(route_id, direction, pattern_no, position)`.
- `gtfs.py` collects `Dataset.route_patterns: dict[tuple[str, str], list[tuple[str, ...]]]`, keyed by `(route_id, direction)`, each pattern once, in the order first met.
- `repo.route_patterns(conn)` returns the same shape.
- `patterns.infer_direction(patterns, route_id, from_station, to_station) -> str | None`.
  It returns `"N"` or `"S"` when, in exactly one direction, some pattern of the route has `from_station` before `to_station`.
  It returns `None` when no direction fits, when both fit, or when the two stations are the same.

### 15.4 Predictions

The ingest worker keeps the predicted stop times of every trip, including trips that have not left their first station.

- `realtime.py` gains `StopPrediction(stop_id, arrival, departure)` and `TripPrediction(trip_id, route_id, stops)`, both frozen dataclasses, `stops` a tuple in feed order.
- `realtime.parse_trip_predictions(data: bytes) -> list[TripPrediction]` reads every trip update of a feed.
  It skips a trip update with no stop time updates.
  Arrival and departure are `None` when the feed has none or has a zero time.
  It raises `ValueError` if `data` is not a feed.
- `predictions.PredictionStore(client, prefix, ttl_s)` keeps one Redis hash per feed, `{prefix}:live:predictions:{feed}`, from trip id to `{"route": ..., "stops": [[stop_id, arrival, departure], ...]}` as JSON.
  - `replace(feed, predictions)` swaps the whole hash for the new one in one transaction (so a trip that left the feed is gone) and sets the expiry.
    Replacing with an empty list leaves no hash.
  - `read(feed)` and `read_all(feeds=SUBWAY_FEEDS)` return `list[TripPrediction]`.
- `Ingestor` takes an optional `predictions: PredictionStore | None = None`.
  When given, each successfully parsed feed also replaces that feed's predictions.
  A feed that fails to parse leaves its stored predictions alone.
  Nothing about the train records or the published stream changes.

### 15.5 The verdict

`commutes.py` is pure: no clock, no Redis, no database.

```python
Leg(kind: "ride" | "walk", route_id=None, from_station=None, to_station=None, direction=None, walk_s=0)
CommuteSpec(legs, leave_at, arrive_by, start_walk_s=0, end_walk_s=0, margin_s=600, gap_s=600)
LegResult(leg, start, board, end, wait_s, trip_id)
Verdict(status, arrival, slack_s, legs, gap_leg, unknown_leg)
evaluate(spec, trips: Sequence[TripPrediction]) -> Verdict
suggest_leave_by(spec, trips, *, step_s=60, max_back_s=3600) -> int | None
```

`evaluate` replays the legs from `t = leave_at + start_walk_s`:

- A walk leg: `start = t`, `end = t + walk_s`, `board = None`, `wait_s = 0`, `trip_id = None`.
- A ride leg is served by a trip with `route_id` equal to the leg's, whose stops include the platform `from_station + direction` and, after it, the platform `to_station + direction`.
  Its boarding time is the departure at the first platform, or its arrival if it has no departure.
  Its end time is the arrival at the second platform, or its departure if it has no arrival.
  A stop with neither time is not usable.
  Of the trips with a boarding time at or after `t`, the one with the earliest boarding time is taken, then the earliest end time.
  `start = t`, `board` = the boarding time, `wait_s = board - t`, `end` = the end time, `trip_id` = its trip.
- Each leg's `end` is the next leg's start.
- With no usable trip for a ride, the replay stops: `status = "unknown"`, `unknown_leg` is that leg's index in `spec.legs`, `arrival` and `slack_s` are `None`, and `legs` holds the results so far.
- Otherwise `arrival = last end + end_walk_s`, `slack_s = arrive_by - arrival`.
  The status follows 15.2, and `gap_leg` is the index of the first ride leg whose `wait_s` is greater than `gap_s` (a wait equal to `gap_s` is fine), else `None`.
  `gap_leg` is set whatever the status.

`suggest_leave_by` tries `leave_at`, `leave_at - step_s`, and so on down to `leave_at - max_back_s`, and returns the first leave time whose verdict is neither `late` nor `unknown`, or `None`.

### 15.6 Deciding whether to send

`notify.decide(previous, verdict) -> Decision` is pure.
`previous` is the `NotifyState` for this commute on this local date, or `None`.

```python
NotifyState(status, sent_problem, sent_count, last_sent_slack_s, ok_looks=0)
Decision(kind: "problem" | "worse" | "recovered" | None, state)
MAX_PROBLEM_MESSAGES = 3      # problem + worse messages per commute per local date
WORSE_BY_S = 300
RECOVERY_LOOKS = 4            # ok looks in a row before "back to normal" is sent
```

- `unknown`: no message, and the state is returned as it was (`None` stays `None`).
  It neither counts as an ok look nor breaks a run of them.
- `ok`: with no problem message outstanding (`sent_problem` is `False`), no message, and `ok_looks` is 0.
  With one outstanding, `ok_looks` goes up by one, and when it reaches `RECOVERY_LOOKS` the kind is `recovered`, `sent_problem` becomes `False` and `ok_looks` goes back to 0.
  Before that, no message.
  The status is stored as `ok` either way.
  `ok_looks` is what keeps a connection on the edge from sending a message at every look.
  The replay is a step: a train caught by a second is `ok`, and missed by a second it costs a whole headway, so a prediction that moves a little flips the verdict between looks.
  Without the count, each flip sent a recovery and then a new problem, up to six messages in a day.
- `late` or `gap`:
  - With no problem message outstanding, the kind is `problem`, unless `sent_count` has reached `MAX_PROBLEM_MESSAGES`, in which case there is no message.
  - With one outstanding, the kind is `worse` when the status went from `gap` to `late`, or when the slack is at least `WORSE_BY_S` below `last_sent_slack_s`.
    The count cap applies to it too.
    Otherwise no message.
  - A message sets `sent_problem = True`, adds one to `sent_count` and sets `last_sent_slack_s` to the verdict's slack.
    With no message those two fields stay as they were.
  - The status is stored as the verdict's status either way, and `ok_looks` goes back to 0: the run of ok looks starts again.
- A new local date starts from `None`.

`notify.format_message(name, verdict, kind, leave_by, tz) -> str`:

- Plain ASCII (so it is one SMS segment) and at most 160 characters.
  Characters outside ASCII in the commute name are dropped, and a long name is cut to fit.
- Times read like `8:50 AM`, in `tz`.
- `problem` or `worse` with status `late`: names the commute, says when the user would arrive, says how much time would be left before arrive-by in minutes (or "N min late" when `slack_s` is negative), and, when `leave_by` is given, says to leave by that time.
- With status `gap`: names the commute and says the wait for a train, in minutes, at the leg that has the gap.
- `recovered`: names the commute and says it is back to normal.

`Notifier` is a protocol with `send(to: str, body: str) -> None`.
`TwilioNotifier(account_sid, auth_token, from_number, *, client=None)` posts a form to `https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json` with `To`, `From` and `Body`, using HTTP basic auth.
It raises `NotifyError` for any non-2xx answer or network error, and the error text never contains the auth token.
`LogNotifier` only logs, and is used when Twilio is not configured (`notify.make_notifier`).

### 15.7 Storing commutes

Migration `0004_commutes.sql` adds (`0003_route_pattern.sql` adds the patterns of 15.3):

- `app_user(id, google_sub unique, email, phone, phone_verified_at, sms_opt_in, created_at)`.
- `commute(id, user_id -> app_user on delete cascade, name, days, leave_time, arrive_by, start_walk_s, end_walk_s, margin_s, gap_s, active, created_at)`.
- `commute_leg(commute_id -> commute on delete cascade, position, kind, route_id, from_station_id, to_station_id, direction, walk_s)`, primary key `(commute_id, position)`.
- `phone_verification(user_id -> app_user on delete cascade primary key, phone, code_hash, expires_at, attempts, sends, window_started_at)`.
- `notify_state(commute_id -> commute on delete cascade, service_date, status, sent_problem, sent_count, last_sent_slack_s, ok_looks)`, primary key `(commute_id, service_date)`.
- `notification_log(id, commute_id -> commute on delete cascade, service_date, kind, body, error, created_at)`.

`commute_repo.py` is the only code that touches them.
Tests and the API use these functions, all taking a connection first:

- `upsert_user(conn, google_sub, email) -> dict` with `id`, `email`, `phone`, `phone_verified`, `sms_opt_in`.
- `set_verified_phone(conn, user_id, phone)`: sets the phone as verified and opted in.
- `delete_user(conn, user_id)`.
- `create_commute(conn, user_id, commute: dict) -> int`.
  `commute` has `name`, `days`, `leave_time` and `arrive_by` as `"HH:MM"`, the walks, `margin_s`, `gap_s`, `active`, and `legs`: dicts with `kind`, and for a ride `route_id`, `from_station_id`, `to_station_id`, `direction`, and for a walk `walk_s`.
- `get_commute(conn, user_id, commute_id) -> dict | None`, `list_commutes(conn, user_id)`, `update_commute(conn, user_id, commute_id, commute) -> bool` (replaces the legs), `delete_commute(conn, user_id, commute_id) -> bool`.
  They return the shape `create_commute` took, plus `id`, and always only the user's own.
- `notifications_for(conn, commute_id) -> list[dict]` with `kind`, `body`, `error`, oldest first.

### 15.8 The API

Auth is Google OAuth with a signed session cookie (Starlette `SessionMiddleware`, `SameSite=Lax`, secret `SESSION_SECRET`).
The code that turns a Google callback into an identity is `auth.exchange_code(request) -> Identity(sub, email)`, so tests replace it.
Every mutating request must be `application/json`, otherwise 415.
A request needing a user without a session gets 401.

- `GET /api/auth/google/login`: redirects to Google; 503 when the client id is not configured.
- `GET /api/auth/google/callback`: signs the user in (creating them on the first visit) and redirects to `/`.
- `POST /api/auth/logout`: 204.
- `GET /api/me`: `{id, email, phone_masked, phone_verified, sms_opt_in}`. The phone is masked to its last two digits.
- `DELETE /api/me`: deletes the user and all their data, ends the session, 204.
- `POST /api/me/phone` with `{phone}`: the phone must be E.164 (`+` and 8 to 15 digits), else 422.
  It sends a six digit code by SMS and answers 202.
  A user may ask for at most 3 codes in an hour, then 429.
- `POST /api/me/phone/verify` with `{code, consent}`: needs `consent` to be `true` (else 422).
  A right code, within 10 minutes, verifies the phone and opts the user in; a wrong one is 400, and after 5 wrong tries the code is void.
- `DELETE /api/me/phone`: removes the phone and the opt-in, 204.
- `GET /api/commutes`, `POST /api/commutes`, `GET`, `PUT` and `DELETE /api/commutes/{id}`.
  `POST` and `PUT` take the schedule and `rides`: a list of `{route_id, from_station_id, to_station_id, transfer_walk_s?}` (at least one).
  The answer holds `legs`, with the direction and the walks filled in.
  A commute that is not the user's is 404.
  Errors are 422 with a message: an unknown route or station, a station the route does not call at, an ambiguous or impossible direction, two rides with no known walk between them, `arrive_by` not after `leave_time`, no days, or a day not in 1 to 7.
- `GET /api/commutes/{id}/status`: the verdict for the next leave time, from the stored predictions: `{status, arrival, slack_s, leave_by, legs}`, times in epoch seconds.

Walks between two rides:

- The same station takes the station's `in_station_transfer_s` (the MTA's figure), or 120 seconds (`SAME_STATION_TRANSFER_S`) when the station has none.
- Different stations use the `subway_transfer` minimum time, else the `proximity_link` walk time, else the commute is refused.
- The MTA's figures are never used below 60 seconds (`MIN_TRANSFER_S`).
  The data says 0 for stations where both trains use one platform, but a change of train is never instant, and without a floor a train leaving the second the other arrives would count as caught.
  The `proximity_link` walk time is a distance, so the floor does not apply to it.
- `transfer_walk_s` replaces the computed value, floor included.

The walk is the *minimum* the MTA allows, and the replay (15.5) takes the first train that boards at or after the rider is ready, so a connection that works by seconds is reported as made.

`create_app(settings, *, notifier=None)` takes the notifier; with none, it builds a `TwilioNotifier` from the settings, or a `LogNotifier` when they are not set.

### 15.9 The watcher

`uv run python -m app.watch` runs `Watcher.run_once()` every `WATCH_INTERVAL_S` (30).

```python
Watcher(pool, predictions, notifier, *, clock=time.time, tz=NEW_YORK, lead_s=3600)
Watcher.run_once() -> list[Outcome]
Outcome(commute_id, status, kind, sent, error)
```

For each active commute whose weekday (local) is in `days`, with `leave_at` the local leave time today:

- It is looked at only when `leave_at - lead_s <= now <= leave_at`.
- The spec is built from the stored legs with that day's `leave_at` and `arrive_by`, and replayed against `predictions.read_all()`.
- `decide` is called with the stored state for `(commute, today)`.
- When it says to send, and the user has a verified phone and has opted in, the message is formatted (with `suggest_leave_by` for a late commute) and sent.
  - A sent message is logged, and the new state is saved.
  - If sending fails (`NotifyError`), the failure is logged with its error, the state is not saved (the next run tries again), and the other commutes carry on.
  - Without a verified, opted-in phone nothing is sent and the state is not saved.
- With no decision to send, the state is saved (the status changes), unless the status is `unknown`.
- One commute failing never stops the others.
- Two runs in the same minute for the same state send once: the state saved by the first stops the second.
- Each commute has its own database transaction.
  The state is saved before the message goes, and kept only once it has gone, so a failed message is tried again and a sent one is never forgotten.

### 15.10 Verified

- 1224 backend tests pass, of which about 950 are for this feature, written from this section first.
- The real API, the real watcher and the real dataset were run together on a scratch Postgres and Redis:
  a commute made from the stations 125 and 132 of line 1 gets the direction `S`, and the reverse `N`;
  a route that does not stop at a station is refused with a message; a request that is not JSON gets 415, and one without a session 401.
- The watcher, with trains on time, said nothing.
  With a crawling train it sent one message, and did not repeat it on the next look.
  When the trains recovered it sent one "back to normal", then was quiet again.

### 15.11 Not built

- The screens: sign in, saving a commute, verifying a phone and seeing a commute's status.
  The API for all of them is built.
- A real Twilio account.
  Sending text messages to US numbers needs a registered sender (A2P 10DLC) before it works outside a trial, and a Google OAuth client with `PUBLIC_URL` plus `/api/auth/google/callback` as its redirect URI.
- A limit on how many commutes a user may save.
- Buses in a commute, and the MTA's alerts feed (for warnings earlier than the predictions reach).
- A leave time just after midnight, or a commute whose window crosses midnight.

## 16. Repository layout

```
.
├── README.md                  setup and run instructions
├── docs/DESIGN.md             this document
├── backend/
│   ├── app/                   API, loader, feed downloader, parser, proximity, cache, DB layer, live trains (ingest, hub)
│   ├── migrations/            numbered SQL files
│   ├── scripts/init_db.sh     creates the role and database, writes .env
│   ├── tests/                 pytest suite
│   └── .env.example           shape of the git-ignored .env
├── frontend/
│   └── src/                   React app, components and map
└── gtfs/                      git-ignored, one folder per feed
    ├── gtfs_subway/
    ├── gtfs_busco/            MTA Bus Company
    └── gtfs_bx, gtfs_b, gtfs_m, gtfs_q, gtfs_si   borough bus feeds
```
