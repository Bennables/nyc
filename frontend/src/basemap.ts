import type { StyleSpecification } from 'maplibre-gl'
import { useEffect, useState } from 'react'
import type { Theme } from './theme'

export const BASEMAP_URL: Record<Theme, string> = {
  light: 'https://basemaps.cartocdn.com/gl/positron-gl-style/style.json',
  dark: 'https://basemaps.cartocdn.com/gl/dark-matter-gl-style/style.json',
}

/**
 * Basemap layers removed to keep the map calm, so the transit lines are what stands out.
 * Matched against CARTO's layer ids (the light and dark styles use the same ids).
 * Kept: water, parks, major roads, airports, borough boundaries, and city and neighborhood names.
 */
const HIDDEN_LAYERS: RegExp[] = [
  /^(road|bridge|tunnel)_(minor|service|path)/, // side streets, alleys, footpaths
  /^(tunnel_)?rail/, // railroads
  /^building/, // building outlines
  /^housenumber$/,
  /^poi_/, // stadium and park labels
  /^roadname_(minor|sec)$/, // names of side streets (major road names stay)
  /^place_(hamlet|villages)$/, // tiny place names
  /^waterway_label$/, // creek and canal names
  /^watername_lake/, // pond names
]

export function simplifyStyle(style: StyleSpecification): StyleSpecification {
  return { ...style, layers: style.layers.filter((l) => !HIDDEN_LAYERS.some((re) => re.test(l.id))) }
}

const loads = new Map<Theme, Promise<StyleSpecification | string>>()

/** The simplified style, or the original style URL if it cannot be fetched (full detail, but a map). */
function loadStyle(theme: Theme): Promise<StyleSpecification | string> {
  let p = loads.get(theme)
  if (!p) {
    p = fetch(BASEMAP_URL[theme])
      .then((res) => {
        if (!res.ok) throw new Error(`basemap style failed: ${res.status}`)
        return res.json() as Promise<StyleSpecification>
      })
      .then(simplifyStyle)
      .catch((e: unknown) => {
        console.warn('Using the full-detail basemap:', e)
        loads.delete(theme) // allow a retry next time
        return BASEMAP_URL[theme]
      })
    loads.set(theme, p)
  }
  return p
}

/** The basemap style for a theme, or null while it loads. */
export function useBasemapStyle(theme: Theme): StyleSpecification | string | null {
  const [styles, setStyles] = useState<Partial<Record<Theme, StyleSpecification | string>>>({})
  const ready = styles[theme]

  useEffect(() => {
    if (ready) return
    let cancelled = false
    loadStyle(theme).then((style) => {
      if (!cancelled) setStyles((prev) => ({ ...prev, [theme]: style }))
    })
    return () => {
      cancelled = true
    }
  }, [theme, ready])

  return ready ?? null
}
