-- Seconds the MTA gives to change trains inside one station: the transfers.txt rows from a station
-- to itself (see docs/DESIGN.md section 15.8). NULL when the feed has no row for the station.
ALTER TABLE subway_station ADD COLUMN in_station_transfer_s integer CHECK (in_station_transfer_s >= 0);
