import type { FeatureCollection, LineString, Point } from 'geojson'

export type Mode = 'subway' | 'bus'

export interface Route {
  id: string
  mode: Mode
  group: string
  short_name: string
  long_name: string
  description: string
  color: string
  text_color: string
  is_express_variant: boolean
}

export interface StationProps {
  id: string
  name: string
  route_ids: string[]
  has_transfers: boolean
}

export interface BusStopProps {
  id: string
  name: string
  route_ids: string[]
}

export interface LineProps {
  route_id: string
  mode: Mode
  color: string
}

export type StationCollection = FeatureCollection<Point, StationProps>
export type BusStopCollection = FeatureCollection<Point, BusStopProps>
/** The answer to a request for several grid cells, keyed by "x:y". */
export interface BusStopCells {
  cells: Record<string, BusStopCollection>
}
export type LineCollection = FeatureCollection<LineString, LineProps>

export interface Transfer {
  station_id: string
  station_name: string
  min_transfer_time: number
  route_ids: string[]
}

/** A stop or station within walking distance that adds a route (derived by proximity). */
export interface Nearby {
  mode: Mode
  id: string
  name: string
  lat: number
  lon: number
  distance_m: number
  min_transfer_time: number
  route_ids: string[]
}

export interface StationDetail {
  id: string
  name: string
  lat: number
  lon: number
  route_ids: string[]
  transfers: Transfer[]
  nearby: Nearby[]
}

export interface BusStopDetail {
  id: string
  name: string
  lat: number
  lon: number
  route_ids: string[]
  nearby: Nearby[]
}

export type PlaceDetail = (StationDetail | BusStopDetail) & { mode: Mode }

/** A bus stop found by name search. */
export interface StopHit {
  id: string
  name: string
  lat: number
  lon: number
  route_ids: string[]
}

export interface Summary {
  subway_routes: number
  bus_routes: number
  subway_stations: number
  bus_stops: number
}

/**
 * What is known about a place before its details have loaded. Bus stops are loaded on demand,
 * so whatever selected one (a search result, a click, a nearby list) hands over this much.
 */
export interface PlacePreview {
  name: string
  lat: number
  lon: number
  route_ids: string[]
}

/** What is currently selected on the map. Subway and bus ids are separate id spaces. */
export interface Selection {
  mode: Mode
  id: string
  preview?: PlacePreview
}
