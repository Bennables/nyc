import assert from 'node:assert/strict'
import { afterEach, describe, it, mock } from 'node:test'
import { displayAt, FOLLOW_REDRAW_MS, GLIDE_S, outlook, placeAt, positionAt, redrawIntervalMs, REDRAW_MS, track, TrainStore, trainFeatures, type Track, type TrainRecord } from './liveTrains.ts'
import type { Route } from './types.ts'

const record = (over: Partial<TrainRecord> = {}): TrainRecord => ({
  id: 'ace:t1',
  route: 'A',
  dir: 'S',
  from: 'A01',
  to: 'A02',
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

describe('placeAt heading', () => {
  const going = (to: [number, number]) =>
    track(record({ path: [[-74.0, 40.7], to] }))
  const heading = (to: [number, number]) => placeAt(going(to), 150).bearing

  it('points along the compass: north 0, east 90, south 180, west 270', () => {
    near(heading([-74.0, 40.71]) ?? NaN, 0, 1e-6)
    near(heading([-73.99, 40.7]) ?? NaN, 90, 1e-6)
    near(heading([-74.0, 40.69]) ?? NaN, 180, 1e-6)
    near(heading([-74.01, 40.7]) ?? NaN, 270, 1e-6)
  })

  it('is the reverse when the same track is travelled the other way', () => {
    const there = placeAt(track(record()), 150).bearing ?? NaN
    const back = placeAt(track(record({ path: [...record().path].reverse() })), 150).bearing ?? NaN
    near(((there + 180) % 360) - back, 0, 1e-6)
  })

  it('turns with the track: each stretch of a bend has its own heading', () => {
    const bend = track(
      record({
        path: [
          [-74.0, 40.7],
          [-74.0, 40.71], // north
          [-73.99, 40.71], // then east
        ],
      }),
    )
    near(placeAt(bend, 110).bearing ?? NaN, 0, 1e-6)
    near(placeAt(bend, 190).bearing ?? NaN, 90, 1e-6)
  })

  it('faces the way it will go before it leaves, and the way it came once it has arrived', () => {
    const t = track(record())
    assert.equal(placeAt(t, 0).bearing, placeAt(t, 150).bearing)
    assert.equal(placeAt(t, 9999).bearing, placeAt(t, 150).bearing)
  })

  it('has no heading when it has nowhere to go', () => {
    assert.equal(placeAt(track(record({ path: [[-73.97, 40.7]] })), 150).bearing, null)
    // Two copies of the same point are one point.
    assert.equal(placeAt(track(record({ path: [[-73.97, 40.7], [-73.97, 40.7]] })), 150).bearing, null)
  })

  it('agrees with positionAt', () => {
    const t = track(record())
    assert.deepEqual(placeAt(t, 130).position, positionAt(t, 130))
  })
})

describe('displayAt', () => {
  const t = (glide?: Track['glide']) => ({ ...track(record()), glide })
  const from: [number, number] = [-74.0, 40.71] // a bit north of where the track starts

  it('is where placeAt puts the train when nothing was replaced', () => {
    assert.deepEqual(displayAt(t(), 150), placeAt(t(), 150))
  })

  it('starts at the old position and ends on the new track after GLIDE_S seconds', () => {
    const glide = { from, startedAt: 150 }
    assert.deepEqual(displayAt(t(glide), 150).position, from)
    assert.deepEqual(displayAt(t(glide), 150 + GLIDE_S).position, placeAt(t(), 150 + GLIDE_S).position)
    assert.deepEqual(displayAt(t(glide), 9999), placeAt(t(), 9999))
  })

  it('moves smoothly: no step bigger than a small share of the gap between frames', () => {
    const glide = { from, startedAt: 150 }
    let last = displayAt(t(glide), 150).position
    for (let now = 150.05; now <= 150 + GLIDE_S; now += 0.05) {
      const p = displayAt(t(glide), now).position
      assert.ok(Math.hypot(p[0] - last[0], p[1] - last[1]) < 0.0007, `jump at ${now}`)
      last = p
    }
  })

  it('is half way at the middle of the glide, between the old position and the moving target', () => {
    const glide = { from, startedAt: 150 }
    const mid = 150 + GLIDE_S / 2
    const [tx, ty] = placeAt(t(), mid).position
    const [x, y] = displayAt(t(glide), mid).position
    near(x, (from[0] + tx) / 2)
    near(y, (from[1] + ty) / 2)
  })

  it('does not run backwards if the clock is a little behind when the glide began', () => {
    assert.deepEqual(displayAt(t({ from, startedAt: 151 }), 150).position, from)
  })

  it('keeps the heading of the new track', () => {
    assert.equal(displayAt(t({ from, startedAt: 150 }), 151).bearing, placeAt(t(), 151).bearing)
  })
})

describe('outlook', () => {
  it('names the next stop and counts down to it while the train is between stations', () => {
    const t = track(record({ t0: 100, t1: 200 }))
    assert.deepEqual(outlook(t, 150), { nextStop: 'A02', arriveInS: 50, standingAt: null, leaveInS: null })
  })

  it('says when a train that has not left yet will leave, and when it will arrive', () => {
    const t = track(record({ t0: 100, t1: 200 }))
    assert.deepEqual(outlook(t, 70), { nextStop: 'A02', arriveInS: 130, standingAt: 'A01', leaveInS: 30 })
  })

  it('never counts below zero for a train that is running late', () => {
    const t = track(record({ t0: 100, t1: 200 }))
    assert.equal(outlook(t, 260).arriveInS, 0)
  })

  it('has no next stop for a train standing at the end of its line', () => {
    const t = track(record({ from: 'A04', to: 'A04', path: [[-73.97, 40.7]], t0: 100, t1: 100 }))
    assert.deepEqual(outlook(t, 150), { nextStop: null, arriveInS: null, standingAt: 'A04', leaveInS: null })
  })

  it('still has a next stop when the station it came from is not known', () => {
    const t = track(record({ from: 'A02', to: 'A02', path: [[-73.99, 40.7]], t0: 100, t1: 160 }))
    assert.deepEqual(outlook(t, 120), { nextStop: 'A02', arriveInS: 40, standingAt: null, leaveInS: null })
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

describe('TrainStore gliding', () => {
  afterEach(() => mock.restoreAll())
  const clock = (ms: number) => mock.method(Date, 'now', () => ms)
  const shifted = (over: Partial<TrainRecord> = {}) => record({ t0: 150, t1: 250, ...over }) // runs 50 s late

  it('draws a corrected train where it was, then eases onto the new prediction', () => {
    clock(0)
    const store = new TrainStore()
    store.applySnapshot({ rev: 1, now: 150, trains: [record()] })
    const before = placeAt(store.tracks.get('ace:t1')!, 150).position // half way
    store.applyUpdate({ rev: 2, now: 150, set: [shifted()], remove: [] }) // now it has not left yet
    const t = store.tracks.get('ace:t1')!
    assert.deepEqual(displayAt(t, 150).position, before)
    assert.notDeepEqual(displayAt(t, 150).position, placeAt(t, 150).position)
    assert.deepEqual(displayAt(t, 150 + GLIDE_S), placeAt(t, 150 + GLIDE_S))
  })

  it('starts from where the train is drawn when another update comes mid-glide', () => {
    clock(0)
    const store = new TrainStore()
    store.applySnapshot({ rev: 1, now: 150, trains: [record()] })
    store.applyUpdate({ rev: 2, now: 150, set: [shifted()], remove: [] })
    const drawn = displayAt(store.tracks.get('ace:t1')!, 152).position
    clock(2000)
    store.applyUpdate({ rev: 3, now: 152, set: [shifted({ t0: 140, t1: 240 })], remove: [] })
    near(displayAt(store.tracks.get('ace:t1')!, store.now()).position[0], drawn[0], 1e-6)
    near(displayAt(store.tracks.get('ace:t1')!, store.now()).position[1], drawn[1], 1e-6)
  })

  it('does not make trains that come back in a snapshot jump', () => {
    clock(0)
    const store = new TrainStore()
    store.applySnapshot({ rev: 1, now: 150, trains: [record()] })
    const before = placeAt(store.tracks.get('ace:t1')!, 150).position
    store.applySnapshot({ rev: 9, now: 150, trains: [shifted()] })
    assert.deepEqual(displayAt(store.tracks.get('ace:t1')!, 150).position, before)
  })

  it('does not glide a train that has just appeared', () => {
    clock(0)
    const store = new TrainStore()
    store.applySnapshot({ rev: 1, now: 100, trains: [] })
    store.applyUpdate({ rev: 2, now: 100, set: [record()], remove: [] })
    assert.equal(store.tracks.get('ace:t1')?.glide, undefined)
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
      id: 'ace:t1',
      route_id: 'A',
      color: '#0062cf',
      text_color: '#ffffff',
      label: 'A',
      bearing: 90,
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

describe('redrawIntervalMs', () => {
  it('redraws once a second, and ten times a second while a train is followed', () => {
    assert.equal(redrawIntervalMs(false), REDRAW_MS)
    assert.equal(REDRAW_MS, 1000)
    assert.equal(redrawIntervalMs(true), FOLLOW_REDRAW_MS)
    assert.ok(FOLLOW_REDRAW_MS < REDRAW_MS)
  })
})
