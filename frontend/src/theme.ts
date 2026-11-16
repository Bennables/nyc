import { useEffect, useState } from 'react'

export type Theme = 'light' | 'dark'

const QUERY = '(prefers-color-scheme: dark)'

export function useSystemTheme(): Theme {
  const [theme, setTheme] = useState<Theme>(() => (window.matchMedia(QUERY).matches ? 'dark' : 'light'))
  useEffect(() => {
    const mq = window.matchMedia(QUERY)
    const onChange = (e: MediaQueryListEvent) => setTheme(e.matches ? 'dark' : 'light')
    mq.addEventListener('change', onChange)
    return () => mq.removeEventListener('change', onChange)
  }, [])
  return theme
}

export const BASEMAP: Record<Theme, string> = {
  light: 'https://basemaps.cartocdn.com/gl/positron-gl-style/style.json',
  dark: 'https://basemaps.cartocdn.com/gl/dark-matter-gl-style/style.json',
}

export const MAP_COLORS: Record<Theme, { casing: string; stationFill: string; stationStroke: string; label: string; labelHalo: string; transfer: string; selected: string; busStopFill: string; busStopStroke: string; busCasing: string }> = {
  light: { casing: '#ffffff', stationFill: '#ffffff', stationStroke: '#1f2328', label: '#1f2328', labelHalo: '#ffffff', transfer: '#1f2328', selected: '#0b6bcb', busStopFill: '#ffffff', busStopStroke: '#57606a', busCasing: '#ffffff' },
  dark: { casing: '#0d1117', stationFill: '#0d1117', stationStroke: '#f0f3f6', label: '#f0f3f6', labelHalo: '#0d1117', transfer: '#f0f3f6', selected: '#58a6ff', busStopFill: '#0d1117', busStopStroke: '#9198a1', busCasing: 'rgba(255, 255, 255, 0.4)' },
}
