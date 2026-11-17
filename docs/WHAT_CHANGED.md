# NYC Transit - What Changed

A log of the changes to the system and its documentation, newest first.
It records what changed and when, and does not describe how the system works.
The current design is in [DESIGN.md](DESIGN.md).
The design as it stood at each earlier version is kept unchanged in [versions/](versions/), and each entry below links to its snapshot.

Versions that say "documentation only" changed the documents and left the system as it was.

| Version | Date | Kind | Summary | Design at this version |
| --- | --- | --- | --- | --- |
| 0.2.7 | 2026-11-17 | docs | documentation split by purpose | [DESIGN.md](DESIGN.md) (current) |
| 0.2.6 | 2026-11-16 | docs | CARTO commercial and non-commercial definitions | [DESIGN-v0.2.6.md](versions/DESIGN-v0.2.6.md) |
| 0.2.5 | 2026-11-16 | docs | CARTO usage terms and tile loading | [DESIGN-v0.2.5.md](versions/DESIGN-v0.2.5.md) |
| 0.2.4 | 2026-11-16 | system | no duplicate data load | [DESIGN-v0.2.4.md](versions/DESIGN-v0.2.4.md) |
| 0.2.3 | 2026-11-16 | system | a simpler basemap | [DESIGN-v0.2.3.md](versions/DESIGN-v0.2.3.md) |
| 0.2.2 | 2026-11-16 | system | the subway group is collapsible | [DESIGN-v0.2.2.md](versions/DESIGN-v0.2.2.md) |
| 0.2.1 | 2026-11-16 | docs | this history added to the design document | [DESIGN-v0.2.1.md](versions/DESIGN-v0.2.1.md) |
| 0.2.0 | 2026-11-16 | system | all bus feeds loaded | [DESIGN-v0.2.0.md](versions/DESIGN-v0.2.0.md) |
| 0.1.1 | 2026-11-16 | docs | data sources and borough feed analysis | [DESIGN-v0.1.1.md](versions/DESIGN-v0.1.1.md) |
| 0.1.0 | 2026-11-16 | first | first version | [DESIGN-v0.1.0.md](versions/DESIGN-v0.1.0.md) |

### 0.2.7 - 2026-11-17 - documentation restructured (this revision)

- The documentation is now split so each file has one job: `DESIGN.md` holds only the current design, `WHAT_CHANGED.md` (this file) is the log, and `versions/` holds the design at each earlier version.
- The nine earlier designs (0.1.0 to 0.2.6) were restored from git exactly as released, with a one-line banner added at the top of each.
- The "What changed" section was moved out of `DESIGN.md` into this file.
- Nothing in the system changed.

### 0.2.6 - 2026-11-16 - documentation only: CARTO commercial and non-commercial definitions (`4dc6e15`; [design at this version](versions/DESIGN-v0.2.6.md))

- Added CARTO's definitions of commercial and non-commercial use, and what a public deployment would need, to the limitations section.

### 0.2.5 - 2026-11-16 - documentation only: CARTO usage terms and tile loading (`9dc1d97`; [design at this version](versions/DESIGN-v0.2.5.md))

- Recorded CARTO's basemap usage terms, checked on 2026-11-16 against CARTO's FAQ (https://docs.carto.com/faqs/carto-basemaps), and added how tile loading works. See the limitations section.
- Nothing in the system changed.

### 0.2.4 - 2026-11-16 - no duplicate data load (`bccbc41`, `0f3580c`; [design at this version](versions/DESIGN-v0.2.4.md))

- In development, React runs effects twice on purpose, and the app downloaded all the transit data twice at page load (8 requests instead of 4). It now shares one load, so there are 4 requests in development and in production.
- Checked while looking into network activity when zooming. Zooming fetches only CARTO basemap tiles (6 to 12 per zoom level, none repeated, cached by the browser for 30 days) and makes no requests to the API.
- Hiding basemap layers in 0.2.3 changes only what is drawn. The tiles still download in full, so the simplification does not reduce tile traffic.

### 0.2.3 - 2026-11-16 - a simpler basemap (`7ea716e`, `2cabe3d`; [design at this version](versions/DESIGN-v0.2.3.md))

- The map was too busy because of the CARTO basemap underneath the transit layers: building outlines, every side street and alley, railroad lines, street-name and point-of-interest labels, and small place names.
- The frontend now fetches CARTO's style and removes those layers before the map is created. Water, parks, major roads, airports, borough boundaries and city and neighborhood names stay.
- The same rule works for the light and dark styles, which share layer ids, and the map survives switching between them.
- The map waits for the simplified style before it appears, so it never flashes the full-detail one first. If the style cannot be fetched, the original full-detail style is used instead.
- The transit data, API and database did not change.
- Document changes: sections 9.1, 9.7, the decision log and the limitations.

### 0.2.2 - 2026-11-16 - the subway group is collapsible (`5e0b923`, `b849825`; [design at this version](versions/DESIGN-v0.2.2.md))

- The subway routes are now a collapsible group named "Subway", collapsed at start like the nine bus groups, so the whole route list fits in the sidebar without scrolling.
- Like the bus groups, it opens by itself when one of its routes is highlighted, for example after choosing a route from search.
- Previously the 29 subway chips were always visible.
- Document changes: section 9.6, and the sidebar row of the decision log.

### 0.2.1 - 2026-11-16 - documentation only: this history added (`c914d04`; [design at this version](versions/DESIGN-v0.2.1.md))

- Added a "What changed" section to the design document, which was moved into this file in 0.2.7.
- Corrected an omission: the bus colors had been toned down by 35% since commit `a9bd0ed`, but no earlier version of this document mentioned it. It is now described in sections 9.3 and 9.7.

### 0.2.0 - 2026-11-16 - all bus feeds loaded (`00f72af`, `8500cbe`, `fb1882e`; [design at this version](versions/DESIGN-v0.2.0.md))

The five NYC Transit borough bus feeds were loaded alongside the MTA Bus Company feed, and the loader was made faster.

| Measure | 0.1.1 | 0.2.0 |
| --- | --- | --- |
| Routes (bus) | 121 (92) | 374 (345) |
| Bus stops | 2,758 | 13,465 |
| Route lines | 421 | 1,503 |
| Line points | about 55,000 | about 142,000 |
| Proximity links | 3,229 | 26,582 |
| Most links on one place | 12 | 25 |
| Stations with a nearby bus stop | 140 of 496 | 435 of 496 |
| Bus route groups | 6 | 9 |
| Database size | 11 MB | 17 MB |
| `/api/lines`, raw and gzipped | 1.3 MB, 147 KB | 3.3 MB, 364 KB |
| `/api/bus/stops`, raw and gzipped | 500 KB, 61 KB | 2.3 MB, 304 KB |
| `stop_times` rows read by the loader | 1.6 million | 8.0 million |
| Full load | about 4 s | 4.4 s |
| Backend tests | 42 | 63 |

What changed in behavior:

- The loader takes several bus folders, with a repeatable `--bus-dir` and a `--workers` option. The earlier folder wins where feeds overlap, and the default order puts the NYC Transit feeds first. The `DEFAULT_BUS_DIR` setting became `DEFAULT_BUS_DIRS`.
- A stop that appears in several feeds is merged into one: it takes the first feed's name and position, and the union of the routes.
- Only routes that have trips are kept, and the 52 shuttle bus routes (type 711) are skipped. Stops that only skipped routes served are dropped.
- New route groups: Manhattan local, Staten Island local and Staten Island express. The X routes join Brooklyn express.
- The sidebar's bus groups now start collapsed. They had started expanded since commit `392a156`.
- The loader prints the time spent in each phase.

What was removed or loosened:

- A bus route with an unrecognized prefix used to stop the load with an error. It is now listed under "Other bus" with a warning.
- Bus stops that no route serves are no longer loaded. In the current feeds there were none.

Internal changes:

- `stop_times.txt` is read as bytes instead of with the csv module, one process parses each bus feed, and the stop-to-route mapping is done afterwards (section 4.5).
- New synthetic-feed tests cover the merge rules, and the shared fixtures now load all six bus feeds.

Document changes: sections 3.0, 3.3, 4.1, 4.2, 4.3, 4.5 (new), 5.2, 5.3, 6.3, 7.3, 9.6, 10.3, 11.1, 12 and 13 were updated.

### 0.1.1 - 2026-11-16 - data sources and borough feed analysis (`2d54078`, `40eaba1`; [design at this version](versions/DESIGN-v0.1.1.md))

The system's behavior did not change in this version.
The only code change was in `.gitignore`, which now ignores every `/gtfs*/` folder, so the new feed downloads cannot be committed by accident.

Document changes:

- New section 3.0 lists every MTA feed with its download URL. All ten URLs were checked on 2026-11-16 and returned HTTP 200. It also quotes the MTA's notes on how the bus files are split and the free-use terms.
- A note was added about an unrelated `gtfs/` folder, which holds Los Angeles Metrolink data and is not used.
- New section 3.3 analyzes the five borough bus feeds: a route list shared by every file, 52 placeholder shuttle routes, one stop id scheme across feeds, and 104 routes the loader could not yet read.
- The limitations section now says why bus coverage was partial.
- The README gained a "Data sources" section.

### 0.1.0 - 2026-11-16 - first version (`67b777b`; [design at this version](versions/DESIGN-v0.1.0.md))

The first complete description of the system, as it stood at commit `9647e40`.
It covered the subway feed and the MTA Bus Company feed only, the Postgres schema and loader, the proximity links, the API with its Redis cache and browser caching, the frontend, the decision log, and the known limitations.
