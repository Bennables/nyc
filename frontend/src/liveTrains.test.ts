import assert from 'node:assert/strict'
import { afterEach, describe, it, mock } from 'node:test'
import { positionAt, track, TrainStore, trainFeatures, type TrainRecord } from './liveTrains.ts'
import type { Route } from './types.ts'

const record = (over: Partial<TrainRecord> = {}): TrainRecord => ({
  id: 'ace:t1',
  route: 'A',
  path: [
    [-74.0, 40.7],
    [-73.98, 40.7],
  ],
  t0: 100,
  t1: 200,
  ...over,
})

const near = (actual: number, expected: number, tolerance = 1e-9) =>
  assert.ok(Math.abs(actual - expected) <= tolerance, `${actual} is not within ${tolerance} of ${expected}`)

describe('positionAt', () => {
  it('waits at the start until the train leaves and stays at the end once it arrives', () => {
    const t = track(record())
    assert.deepEqual(positionAt(t, 0), [-74.0, 40.7])
    assert.deepEqual(positionAt(t, 100), [-74.0, 40.7])
    assert.deepEqual(positionAt(t, 200), [-73.98, 40.7])
    assert.deepEqual(positionAt(t, 9999), [-73.98, 40.7])
  })

  it('is part way along in proportion to the time', () => {
    const t = track(record())
    const [lon, lat] = positionAt(t, 125)
    near(lon, -73.995)
    near(lat, 40.7)
  })

  it('measures by distance along the path, not by how many points there are', () => {
    // One short stretch and one stretch four times as long: halfway in time is 2.5 short stretches.
    const t = track(
      record({
        path: [
          [-74.0, 40.7],
          [-73.99, 40.7],
          [-73.95, 40.7],
        ],
      }),
    )
    const [lon] = positionAt(t, 150)
    near(lon, -73.975)
  })

  it('follows a bend', () => {
    const t = track(
      record({
        path: [
          [-74.0, 40.7],
          [-74.0, 40.71],
          [-73.99, 40.71],
        ],
      }),
    )
    const [lon, lat] = positionAt(t, 110) // still on the first leg
    assert.equal(lon, -74.0)
    assert.ok(lat > 40.7 && lat < 40.71)
  })

  it('does not move a train with a single point', () => {
    const t = track(record({ path: [[-73.97, 40.7]] }))
    assert.deepEqual(positionAt(t, 150), [-73.97, 40.7])
  })

  it('does not divide by zero for a path with no length', () => {
    const t = track(
      record({
        path: [
          [-73.97, 40.7],
          [-73.97, 40.7],
        ],
      }),
    )
    assert.deepEqual(positionAt(t, 150), [-73.97, 40.7])
  })
})

describe('TrainStore', () => {
  afterEach(() => mock.restoreAll())

  it('replaces everything on a snapshot', () => {
    const store = new TrainStore()
    store.applySnapshot({ rev: 1, now: 100, trains: [record({ id: 'a' }), record({ id: 'b' })] })
    store.applySnapshot({ rev: 5, now: 100, trains: [record({ id: 'c' })] })
    assert.deepEqual([...store.tracks.keys()], ['c'])
  })

  it('sets, replaces and removes trains on an update', () => {
    const store = new TrainStore()
    store.applySnapshot({ rev: 1, now: 100, trains: [record({ id: 'a' }), record({ id: 'b' })] })
    store.applyUpdate({ rev: 2, now: 101, set: [record({ id: 'a', t1: 300 }), record({ id: 'c' })], remove: ['b'] })
    assert.deepEqual([...store.tracks.keys()].sort(), ['a', 'c'])
    assert.equal(store.tracks.get('a')?.t1, 300)
    assert.equal(store.size, 2)
  })

  it("uses the server's clock, not the browser's", () => {
    mock.method(Date, 'now', () => 5_000_000) // the browser thinks it is 5000 s
    const store = new TrainStore()
    store.applySnapshot({ rev: 1, now: 1_000, trains: [] }) // the server says 1000 s
    near(store.now(), 1_000, 0.001)
    mock.method(Date, 'now', () => 5_010_000)
    near(store.now(), 1_010, 0.001)
  })

  it('smooths small differences in message delay instead of jumping to them', () => {
    mock.method(Date, 'now', () => 0)
    const store = new TrainStore()
    store.applySnapshot({ rev: 1, now: 100, trains: [] })
    store.applyUpdate({ rev: 2, now: 100.5, set: [], remove: [] })
    assert.ok(store.now() > 100 && store.now() < 100.5)
  })
})

describe('trainFeatures', () => {
  const route = { id: 'A', short_name: 'A', color: '#0062cf', text_color: '#ffffff' } as Route

  it('places each train at its position with its route colors', () => {
    const store = new TrainStore()
    store.applySnapshot({ rev: 1, now: 100, trains: [record()] })
    const { features } = trainFeatures(store, 150, new Map([['A', route]]))
    assert.equal(features.length, 1)
    assert.deepEqual(features[0].properties, {
      route_id: 'A',
      color: '#0062cf',
      text_color: '#ffffff',
      label: 'A',
    })
    near(features[0].geometry.coordinates[0], -73.99)
  })

  it('leaves out trains on routes the map does not know', () => {
    const store = new TrainStore()
    store.applySnapshot({ rev: 1, now: 100, trains: [record(), record({ id: 'x', route: 'ZZ' })] })
    assert.equal(trainFeatures(store, 150, new Map([['A', route]])).features.length, 1)
  })

  it('shortens labels that would not fit inside the marker', () => {
    const sir = { id: 'SI', short_name: 'SIR', color: '#0039a6', text_color: '#ffffff' } as Route
    const store = new TrainStore()
    store.applySnapshot({ rev: 1, now: 100, trains: [record({ route: 'SI' })] })
    const { features } = trainFeatures(store, 150, new Map([['SI', sir]]))
    assert.equal(features[0].properties.label, 'S')
  })
})
