import type { Route } from '../types'

interface Props {
  route: Route
  /** Height in px. Subway bullets are circles of this diameter; bus bullets are pills. */
  size?: number
}

/** The MTA's route "bullet": a colored circle, a diamond for subway express variants, or a bus pill. */
export function Bullet({ route, size = 22 }: Props) {
  const bus = route.mode === 'bus'
  const diamond = route.is_express_variant
  const label = diamond ? route.short_name.slice(0, -1) : route.short_name
  const fontScale = bus ? 0.5 : label.length > 2 ? 0.36 : label.length > 1 ? 0.48 : 0.58
  return (
    <span
      className={`bullet${diamond ? ' bullet-diamond' : ''}${bus ? ' bullet-bus' : ''}`}
      style={{
        height: size,
        ...(bus ? { minWidth: size, padding: `0 ${Math.round(size * 0.32)}px` } : { width: size }),
        background: route.color,
        color: route.text_color,
        fontSize: size * fontScale,
      }}
      title={`${route.short_name} - ${route.long_name}`}
      role="img"
      aria-label={`${route.short_name} ${bus ? 'bus' : 'train'}`}
    >
      <span className="bullet-label">{label}</span>
    </span>
  )
}
