-- The distinct ordered lists of stations that subway trips call at, so the direction of a ride
-- can be worked out from its two stations (see app/patterns.py). A route has one or more patterns
-- in each direction: a local and an express are two, and so is each branch.
CREATE TABLE route_pattern (
    route_id   text    NOT NULL REFERENCES route ON DELETE CASCADE,
    direction  text    NOT NULL CHECK (direction IN ('N', 'S')),
    pattern_no integer NOT NULL,
    position   integer NOT NULL,
    station_id text    NOT NULL REFERENCES subway_station ON DELETE CASCADE,
    PRIMARY KEY (route_id, direction, pattern_no, position)
);
