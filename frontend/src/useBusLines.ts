import { useEffect, useMemo, useRef, useState } from 'react'
import { api } from './api'
import { BUS_MUTE, mute } from './color'
import type { LineCollection, LineProps, Route } from './types'
import type { Feature, LineString } from 'geojson'

type LineFeature = Feature<LineString, LineProps>

/**
 * Bus lines for the routes the user has picked. A route's line is fetched the first time the
 * route is picked, then kept, so picking it again is instant.
 */
export function useBusLines(active: ReadonlySet<string>, routeById: ReadonlyMap<string, Route>) {
  const [loaded, setLoaded] = useState<ReadonlyMap<string, LineFeature[]>>(new Map())
  const [failed, setFailed] = useState<ReadonlySet<string>>(new Set())
  const requested = useRef(new Set<string>())

  useEffect(() => {
    for (const id of active) {
      if (routeById.get(id)?.mode !== 'bus' || requested.current.has(id)) continue
      requested.current.add(id)
      api
        .busRouteLine(id)
        .then((fc) => {
          const features = fc.features.map((f) => ({
            ...f,
            properties: { ...f.properties, color: mute(f.properties.color, BUS_MUTE) },
          }))
          setLoaded((prev) => new Map(prev).set(id, features))
        })
        .catch((e: unknown) => {
          console.error(e)
          requested.current.delete(id) // picking the route again tries again
          setFailed((prev) => new Set(prev).add(id))
        })
    }
  }, [active, routeById])

  const lines = useMemo<LineCollection>(
    () => ({ type: 'FeatureCollection', features: [...loaded.values()].flat() }),
    [loaded],
  )
  /** Picked bus routes whose line has not arrived yet. */
  const loading = useMemo(
    () =>
      new Set([...active].filter((id) => routeById.get(id)?.mode === 'bus' && !loaded.has(id) && !failed.has(id))),
    [active, routeById, loaded, failed],
  )

  return { lines, loading, failed }
}
