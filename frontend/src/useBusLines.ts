import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { api } from './api'
import { BUS_MUTE, mute } from './color'
import type { LineCollection, LineProps, Route } from './types'
import type { Feature, LineString } from 'geojson'

type LineFeature = Feature<LineString, LineProps>

const muted = (features: LineFeature[]): LineFeature[] =>
  features.map((f) => ({ ...f, properties: { ...f.properties, color: mute(f.properties.color, BUS_MUTE) } }))

/**
 * Bus lines, fetched on request and then kept.
 *
 * Two things ask for them. Opening a route group in the sidebar loads every line in the group in
 * one request. Picking a route loads just that route's line, unless its group has been asked for
 * already, so picking it from search is fast even while its group is still on the way.
 */
export function useBusLines(
  active: ReadonlySet<string>,
  openGroups: ReadonlySet<string>,
  routeById: ReadonlyMap<string, Route>,
) {
  const [loaded, setLoaded] = useState<ReadonlyMap<string, LineFeature[]>>(new Map())
  const [failed, setFailed] = useState<ReadonlySet<string>>(new Set())
  const [loadingGroups, setLoadingGroups] = useState<ReadonlySet<string>>(new Set())
  const requestedRoutes = useRef(new Set<string>())
  const requestedGroups = useRef(new Set<string>())

  /** The bus routes of each group. */
  const groupRoutes = useMemo(() => {
    const map = new Map<string, string[]>()
    for (const r of routeById.values())
      if (r.mode === 'bus') map.set(r.group, [...(map.get(r.group) ?? []), r.id])
    return map
  }, [routeById])

  const addLoaded = useCallback((entries: [string, LineFeature[]][]) => {
    setLoaded((prev) => new Map([...prev, ...entries]))
    setFailed((prev) => {
      const done = new Set(entries.map(([id]) => id))
      return [...prev].some((id) => done.has(id)) ? new Set([...prev].filter((id) => !done.has(id))) : prev
    })
  }, [])

  useEffect(() => {
    for (const group of openGroups) {
      const ids = groupRoutes.get(group)
      if (!ids || requestedGroups.current.has(group)) continue
      requestedGroups.current.add(group)
      setLoadingGroups((prev) => new Set(prev).add(group))
      api
        .busGroupLines(group)
        .then((fc) => {
          const byRoute = new Map<string, LineFeature[]>(ids.map((id) => [id, []]))
          for (const f of muted(fc.features)) byRoute.get(f.properties.route_id)?.push(f)
          for (const id of ids) requestedRoutes.current.add(id)
          addLoaded([...byRoute])
        })
        .catch((e: unknown) => {
          console.error(e)
          requestedGroups.current.delete(group) // opening the group again tries again
          setFailed((prev) => new Set([...prev, ...ids]))
        })
        .finally(() => setLoadingGroups((prev) => new Set([...prev].filter((g) => g !== group))))
    }

    for (const id of active) {
      const route = routeById.get(id)
      if (route?.mode !== 'bus' || requestedRoutes.current.has(id) || requestedGroups.current.has(route.group))
        continue
      requestedRoutes.current.add(id)
      api
        .busRouteLine(id)
        .then((fc) => addLoaded([[id, muted(fc.features)]]))
        .catch((e: unknown) => {
          console.error(e)
          requestedRoutes.current.delete(id) // picking the route again tries again
          setFailed((prev) => new Set(prev).add(id))
        })
    }
  }, [active, openGroups, routeById, groupRoutes, addLoaded])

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

  return { lines, loading, failed, loadingGroups }
}
