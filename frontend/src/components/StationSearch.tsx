import { useEffect, useId, useMemo, useState } from 'react'
import { api } from '../api'
import type { Mode, PlacePreview, Route, Selection, StopHit } from '../types'
import type { TransitData } from '../useTransitData'
import { Bullet } from './Bullet'

interface Props {
  data: TransitData
  routes: Map<string, Route>
  onSelectPlace: (sel: Selection) => void
  onSelectRoute: (id: string) => void
}

type Result =
  | { key: string; kind: 'route'; route: Route }
  | {
      key: string
      kind: 'place'
      mode: Mode
      id: string
      name: string
      routeIds: string[]
      preview?: PlacePreview
    }

const MAX_ROUTES = 3
const MAX_STATIONS = 5
const SEARCH_DELAY_MS = 200
const MIN_STOP_QUERY = 2

const normalize = (s: string) =>
  s.toLowerCase().normalize('NFD').replace(/[̀-ͯ]/g, '')
const compact = (s: string) => normalize(s).replace(/[^a-z0-9]/g, '')

/**
 * Bus stops are not all in the browser, so the server searches them. Typing waits a moment
 * before asking, and an answer to an out-of-date query is dropped.
 */
function useStopSearch(query: string): { hits: StopHit[]; pending: boolean } {
  const text = query.trim()
  const enabled = text.length >= MIN_STOP_QUERY
  const [state, setState] = useState<{ query: string; hits: StopHit[] }>({ query: '', hits: [] })

  useEffect(() => {
    if (!enabled) return
    const ctrl = new AbortController()
    const timer = setTimeout(() => {
      api
        .searchStops(text, ctrl.signal)
        .then((hits) => setState({ query: text, hits }))
        .catch((e: unknown) => {
          if (!(e instanceof DOMException && e.name === 'AbortError')) console.error(e)
        })
    }, SEARCH_DELAY_MS)
    return () => {
      clearTimeout(timer)
      ctrl.abort()
    }
  }, [text, enabled])

  if (!enabled) return { hits: [], pending: false }
  // Hits for an earlier query are not shown as if they matched this one.
  return state.query === text ? { hits: state.hits, pending: false } : { hits: [], pending: true }
}

/** Prefix matches first, then substring matches. */
function rank<T>(items: { key: string; item: T }[], q: string, limit: number): T[] {
  const starts: T[] = []
  const contains: T[] = []
  for (const { key, item } of items) {
    if (key.startsWith(q)) starts.push(item)
    else if (key.includes(q)) contains.push(item)
  }
  return [...starts, ...contains].slice(0, limit)
}

export function StationSearch({ data, routes, onSelectPlace, onSelectRoute }: Props) {
  const [query, setQuery] = useState('')
  const [cursor, setCursor] = useState(0)
  const listId = useId()

  const index = useMemo(
    () => ({
      routes: data.routes.map((r) => ({ key: compact(r.short_name), long: normalize(r.long_name), item: r })),
      stations: data.stations.features.map((f) => ({ key: normalize(f.properties.name), item: f.properties })),
    }),
    [data],
  )

  const stopSearch = useStopSearch(query)

  const results = useMemo<Result[]>(() => {
    const q = normalize(query.trim())
    if (!q) return []
    const qc = compact(q)
    // "q58" matches route names; longer text also matches a route's long name.
    const starts = index.routes.filter((r) => qc && r.key.startsWith(qc))
    const contains = index.routes.filter(
      (r) => !starts.includes(r) && ((qc && r.key.includes(qc)) || r.long.includes(q)),
    )
    const routeHits = [...starts, ...contains].slice(0, MAX_ROUTES).map((r) => r.item)
    const out: Result[] = routeHits.map((route) => ({ key: `route-${route.id}`, kind: 'route', route }))
    for (const s of rank(index.stations, q, MAX_STATIONS))
      out.push({ key: `subway-${s.id}`, kind: 'place', mode: 'subway', id: s.id, name: s.name, routeIds: s.route_ids })
    for (const s of stopSearch.hits)
      out.push({
        key: `bus-${s.id}`,
        kind: 'place',
        mode: 'bus',
        id: s.id,
        name: s.name,
        routeIds: s.route_ids,
        preview: { name: s.name, lat: s.lat, lon: s.lon, route_ids: s.route_ids },
      })
    return out
  }, [index, query, stopSearch.hits])

  const choose = (r: Result) => {
    if (r.kind === 'route') onSelectRoute(r.route.id)
    else onSelectPlace({ mode: r.mode, id: r.id, preview: r.preview })
    setQuery('')
    setCursor(0)
  }

  const onKeyDown = (e: React.KeyboardEvent<HTMLInputElement>) => {
    if (e.key === 'ArrowDown') {
      e.preventDefault()
      setCursor((c) => Math.min(c + 1, results.length - 1))
    } else if (e.key === 'ArrowUp') {
      e.preventDefault()
      setCursor((c) => Math.max(c - 1, 0))
    } else if (e.key === 'Enter' && results[cursor]) {
      choose(results[cursor])
    } else if (e.key === 'Escape') {
      setQuery('')
    }
  }

  return (
    <div className="search">
      <input
        type="search"
        role="combobox"
        aria-expanded={results.length > 0}
        aria-controls={listId}
        aria-activedescendant={results[cursor] ? `${listId}-${results[cursor].key}` : undefined}
        aria-label="Search stations, bus stops and routes"
        placeholder="Search stations, stops, routes"
        autoComplete="off"
        value={query}
        onChange={(e) => {
          setQuery(e.target.value)
          setCursor(0)
        }}
        onKeyDown={onKeyDown}
      />
      {query.trim() && (
        <ul className="search-results" id={listId} role="listbox">
          {results.length === 0 && stopSearch.pending && <li className="search-empty">Searching...</li>}
          {results.length === 0 && !stopSearch.pending && (
            <li className="search-empty">Nothing matches "{query.trim()}"</li>
          )}
          {results.map((r, i) => (
            <li
              key={r.key}
              id={`${listId}-${r.key}`}
              role="option"
              aria-selected={i === cursor}
              className={i === cursor ? 'is-cursor' : undefined}
              onMouseEnter={() => setCursor(i)}
              onMouseDown={(e) => e.preventDefault()}
              onClick={() => choose(r)}
            >
              {r.kind === 'route' ? (
                <>
                  <span className="result-name">
                    <Bullet route={r.route} size={20} /> {r.route.long_name}
                  </span>
                  <span className="muted">Route</span>
                </>
              ) : (
                <>
                  <span className="result-name">
                    {r.name}
                    {r.mode === 'bus' && <span className="muted"> · Bus stop</span>}
                  </span>
                  <span className="bullet-row">
                    {r.routeIds.slice(0, 4).map((id) => {
                      const route = routes.get(id)
                      return route ? <Bullet key={id} route={route} size={18} /> : null
                    })}
                    {r.routeIds.length > 4 && <span className="muted">+{r.routeIds.length - 4}</span>}
                  </span>
                </>
              )}
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}
