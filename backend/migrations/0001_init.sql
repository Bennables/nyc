-- NYC transit map schema. Applied by app/db.py in the connection's search_path schema.

CREATE TABLE route (
    id                 text PRIMARY KEY,
    mode               text    NOT NULL CHECK (mode IN ('subway', 'bus')),
    route_group        text    NOT NULL,
    short_name         text    NOT NULL,
    long_name          text    NOT NULL,
    description        text    NOT NULL,
    color              text    NOT NULL,
    text_color         text    NOT NULL,
    sort_order         integer NOT NULL UNIQUE,
    is_express_variant boolean NOT NULL
);

CREATE TABLE subway_station (
    id   text PRIMARY KEY,
    name text NOT NULL,
    lat  double precision NOT NULL,
    lon  double precision NOT NULL
);

CREATE TABLE subway_station_route (
    station_id text NOT NULL REFERENCES subway_station ON DELETE CASCADE,
    route_id   text NOT NULL REFERENCES route ON DELETE CASCADE,
    PRIMARY KEY (station_id, route_id)
);

-- Official walking transfers from the MTA's transfers.txt (between different stations).
CREATE TABLE subway_transfer (
    from_station_id   text    NOT NULL REFERENCES subway_station ON DELETE CASCADE,
    to_station_id     text    NOT NULL REFERENCES subway_station ON DELETE CASCADE,
    min_transfer_time integer NOT NULL,
    PRIMARY KEY (from_station_id, to_station_id)
);

CREATE TABLE bus_stop (
    id   text PRIMARY KEY,
    name text NOT NULL,
    lat  double precision NOT NULL,
    lon  double precision NOT NULL
);

CREATE TABLE bus_stop_route (
    stop_id  text NOT NULL REFERENCES bus_stop ON DELETE CASCADE,
    route_id text NOT NULL REFERENCES route ON DELETE CASCADE,
    PRIMARY KEY (stop_id, route_id)
);

-- Simplified route geometry, one row per distinct line shape: coords is [[lon, lat], ...].
CREATE TABLE line (
    id       integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    route_id text  NOT NULL REFERENCES route ON DELETE CASCADE,
    coords   jsonb NOT NULL
);
CREATE INDEX line_route_id_idx ON line (route_id);

-- Derived by proximity (see app/proximity.py). Directional: a row means "from here you can
-- walk to the target and reach a route you cannot reach from here". The endpoints live in
-- different tables, so referential integrity is checked by the loader, not a foreign key.
CREATE TABLE proximity_link (
    from_mode    text    NOT NULL CHECK (from_mode IN ('subway', 'bus')),
    from_id      text    NOT NULL,
    to_mode      text    NOT NULL CHECK (to_mode IN ('subway', 'bus')),
    to_id        text    NOT NULL,
    distance_m   real    NOT NULL,
    walk_seconds integer NOT NULL,
    PRIMARY KEY (from_mode, from_id, to_mode, to_id)
);

-- One row recording the loaded dataset. `version` keys the Redis response cache.
CREATE TABLE dataset_meta (
    id        boolean PRIMARY KEY DEFAULT true CHECK (id),
    version   bigint      NOT NULL,
    loaded_at timestamptz NOT NULL DEFAULT now(),
    params    jsonb       NOT NULL DEFAULT '{}'
);

-- Uniform views over both modes so link targets can be resolved with one join.
CREATE VIEW place AS
    SELECT 'subway'::text AS mode, id, name, lat, lon FROM subway_station
    UNION ALL
    SELECT 'bus'::text, id, name, lat, lon FROM bus_stop;

CREATE VIEW place_route AS
    SELECT 'subway'::text AS mode, station_id AS place_id, route_id FROM subway_station_route
    UNION ALL
    SELECT 'bus'::text, stop_id, route_id FROM bus_stop_route;
