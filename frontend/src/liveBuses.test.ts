import assert from 'node:assert/strict'
import { afterEach, describe, it, mock } from 'node:test'
import { BUS_DELAY_S, BusFleet, busFeatures, type BusRecord } from './liveBuses.ts'
import { TrainStore } from './liveTrains.ts'
import type { Route } from './types.ts'

const bus = (over: Partial<BusRecord> = {}): BusRecord => ({
  id: 'bus:MTA NYCT_1',
  route: 'M15',
  bearing: 90,
  ts: 130,
  t0: 100,
  t1: 130,
  path: [
    [-74.0, 40.7],
    [-73.99, 40.7],
  ],
  ...over,
})

const m15 = { id: 'M15', short_name: 'M15', color: '#00aeef', text_color: '#ffffff', mode: 'bus' } as Route
const routes = new Map([['M15', m15]])
const near = (actual: number, expected: number, tolerance = 1e-9) =>
  assert.ok(Math.abs(actual - expected) <= tolerance, `${actual} is not within ${tolerance} of ${expected}`)

afterEach(() => mock.restoreAll())

describe('a delayed store', () => {
  it('runs behind the server by the delay', () => {
    mock.method(Date, 'now', () => 0)
    const store = new TrainStore<BusRecord>(60)
    store.applySnapshot({ rev: 1, now: 1_000, trains: [] })
    near(store.now(), 940, 0.001)
  })

  it('has no delay by default, as for trains', () => {
    mock.method(Date, 'now', () => 0)
    const store = new TrainStore()
    store.applySnapshot({ rev: 1, now: 1_000, trains: [] })
    near(store.now(), 1_000, 0.001)
  })
})

describe('BusFleet', () => {
  it('keeps one store for each group and hands back the same one', () => {
    const fleet = new BusFleet()
    assert.equal(fleet.store('Queens local'), fleet.store('Queens local'))
    assert.notEqual(fleet.store('Queens local'), fleet.store('Bronx local'))
  })

  it('counts the buses of every group', () => {
    const fleet = new BusFleet()
    fleet.store('a').applySnapshot({ rev: 1, now: 1, trains: [bus({ id: 'bus:1' }), bus({ id: 'bus:2' })] })
    fleet.store('b').applySnapshot({ rev: 1, now: 1, trains: [bus({ id: 'bus:3' })] })
    assert.equal(fleet.size, 3)
  })

  it('forgets a group, and its buses, when it is dropped', () => {
    const fleet = new BusFleet()
    fleet.store('a').applySnapshot({ rev: 1, now: 1, trains: [bus()] })
    fleet.drop('a')
    assert.equal(fleet.size, 0)
    assert.equal([...fleet.all()].length, 0)
  })

  it('shows the buses of a group again from scratch after it is dropped and wanted again', () => {
    const fleet = new BusFleet()
    fleet.store('a').applySnapshot({ rev: 1, now: 1, trains: [bus()] })
    fleet.drop('a')
    assert.equal(fleet.store('a').size, 0)
  })
})

describe('busFeatures', () => {
  const fleetWith = (...records: BusRecord[]) => {
    const fleet = new BusFleet()
    fleet.store('Manhattan local').applySnapshot({ rev: 1, now: 190, trains: records })
    return fleet
  }

  it('draws a bus where it was a minute ago: a point on the stretch it really drove', () => {
    mock.method(Date, 'now', () => 0)
    // The server says it is 175 s, so the map shows 115 s, half way along 100 to 130.
    const fleet = new BusFleet()
    fleet.store('Manhattan local').applySnapshot({ rev: 1, now: 100 + BUS_DELAY_S + 15, trains: [bus()] })
    const { features } = busFeatures(fleet, new Set(['M15']), routes)
    near(features[0].geometry.coordinates[0], -73.995, 1e-9)
    near(features[0].geometry.coordinates[1], 40.7)
  })

  it('carries the route colors and the full route name as the label', () => {
    mock.method(Date, 'now', () => 0)
    const { features } = busFeatures(fleetWith(bus()), new Set(['M15']), routes)
    assert.deepEqual(
      { ...features[0].properties, bearing: undefined },
      { id: 'bus:MTA NYCT_1', route_id: 'M15', color: '#00aeef', text_color: '#ffffff', label: 'M15', bearing: undefined },
    )
  })

  it('only draws buses on the routes being shown, and on routes the app knows', () => {
    mock.method(Date, 'now', () => 0)
    const fleet = fleetWith(bus({ id: 'bus:1' }), bus({ id: 'bus:2', route: 'M20' }), bus({ id: 'bus:3', route: 'ZZ' }))
    const known = new Map([...routes, ['M20', { ...m15, id: 'M20', short_name: 'M20' }]])
    assert.deepEqual(busFeatures(fleet, new Set(['M15']), known).features.map((f) => f.properties.id), ['bus:1'])
    assert.equal(busFeatures(fleet, new Set(['M15', 'M20', 'ZZ']), known).features.length, 2)
    assert.equal(busFeatures(fleet, new Set(), known).features.length, 0)
  })

  it('points a moving bus along its path and a standing bus the way it last reported', () => {
    mock.method(Date, 'now', () => 0)
    const moving = busFeatures(fleetWith(bus({ bearing: 10 })), new Set(['M15']), routes).features[0]
    near(moving.properties.bearing ?? NaN, 90, 1e-6) // east along the path, not the reported 10
    const standing = busFeatures(
      fleetWith(bus({ bearing: 200, path: [[-74.0, 40.7]], t0: 130 })),
      new Set(['M15']),
      routes,
    ).features[0]
    assert.equal(standing.properties.bearing, 200)
  })

  it('leaves out the heading of a standing bus that never gave one', () => {
    mock.method(Date, 'now', () => 0)
    const f = busFeatures(fleetWith(bus({ bearing: null, path: [[-74.0, 40.7]], t0: 130 })), new Set(['M15']), routes)
    assert.ok(!('bearing' in f.features[0].properties))
  })
})
