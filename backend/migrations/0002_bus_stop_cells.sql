-- Grid cells for loading bus stops by map area.
-- A cell is 1/20 of a degree square (about 5.5 km by 4.2 km in New York). Its index is
-- floor(coordinate * 20), computed by Postgres so the app and the database can never disagree.
-- Multiplying by a whole number (not dividing by 0.05) keeps the result identical in
-- Postgres, Python and JavaScript, so a browser can work out which cells cover its screen.
ALTER TABLE bus_stop
    ADD COLUMN cell_x integer GENERATED ALWAYS AS (floor(lon * 20)::integer) STORED,
    ADD COLUMN cell_y integer GENERATED ALWAYS AS (floor(lat * 20)::integer) STORED;

CREATE INDEX bus_stop_cell_idx ON bus_stop (cell_x, cell_y);
