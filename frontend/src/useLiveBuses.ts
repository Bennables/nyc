import { useEffect, useRef, useState } from 'react'
import { BusFleet } from './liveBuses'
import { openStream, type LiveStatus } from './liveStream'

export interface LiveBuses {
  /** Where the buses are kept. It changes many times a second, so it is not React state. */
  fleet: BusFleet
  status: LiveStatus
  /** How many buses are on the map, refreshed about once a second. */
  count: number
}

const COUNT_REFRESH_MS = 1_000

/** The worst of the connections: offline beats connecting beats live. Nothing open is live. */
function overall(statuses: ReadonlyMap<string, LiveStatus>): LiveStatus {
  const all = [...statuses.values()]
  if (all.includes('offline')) return 'offline'
  if (all.includes('connecting')) return 'connecting'
  return 'live'
}

/**
 * The live buses of the route groups in `groups`, one stream per group. A group's stream opens
 * when it is first wanted and closes, with its buses, when it is not wanted any more, so the
 * browser only receives the groups it shows. Other groups keep their connections as groups come
 * and go.
 */
export function useLiveBuses(groups: ReadonlySet<string>): LiveBuses {
  const [fleet] = useState(() => new BusFleet())
  const [statuses, setStatuses] = useState<ReadonlyMap<string, LiveStatus>>(new Map())
  const [count, setCount] = useState(0)
  const open = useRef(new Map<string, () => void>())
  const wanted = [...groups].sort().join('|')

  useEffect(() => {
    const want = new Set(wanted ? wanted.split('|') : [])
    for (const [group, close] of open.current) {
      if (want.has(group)) continue
      close()
      open.current.delete(group)
      fleet.drop(group)
      setStatuses((prev) => new Map([...prev].filter(([g]) => g !== group)))
    }
    for (const group of want) {
      if (open.current.has(group)) continue
      const close = openStream(`/api/live/buses/${encodeURIComponent(group)}`, fleet.store(group), (status) =>
        setStatuses((prev) => new Map(prev).set(group, status)),
      )
      open.current.set(group, close)
    }
  }, [wanted, fleet])

  // Closing everything when the page goes away. It is separate so that a change of groups does not.
  useEffect(() => {
    const connections = open.current
    return () => {
      for (const [group, close] of connections) {
        close()
        fleet.drop(group)
      }
      connections.clear()
    }
  }, [fleet])

  useEffect(() => {
    const counter = setInterval(() => setCount(fleet.size), COUNT_REFRESH_MS)
    return () => clearInterval(counter)
  }, [fleet])

  return { fleet, status: overall(statuses), count: groups.size > 0 ? count : 0 }
}
