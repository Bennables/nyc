/** Bus colors are toned down so the subway, drawn in the MTA's full colors, stays the focus. */
export const BUS_MUTE = 0.35

/** Reduce a hex color's saturation by `amount` (0 keeps it, 1 turns it grey), keeping its hue and lightness. */
export function mute(hex: string, amount: number): string {
  const m = /^#([0-9a-f]{6})$/i.exec(hex)
  if (!m) return hex
  const n = parseInt(m[1], 16)
  const [r, g, b] = [(n >> 16) & 255, (n >> 8) & 255, n & 255].map((v) => v / 255)

  const max = Math.max(r, g, b)
  const min = Math.min(r, g, b)
  const l = (max + min) / 2
  const d = max - min
  const s = d === 0 ? 0 : d / (1 - Math.abs(2 * l - 1))
  let h = 0
  if (d !== 0) {
    if (max === r) h = ((g - b) / d) % 6
    else if (max === g) h = (b - r) / d + 2
    else h = (r - g) / d + 4
    h *= 60
    if (h < 0) h += 360
  }

  const s2 = s * (1 - amount)
  const c = (1 - Math.abs(2 * l - 1)) * s2
  const x = c * (1 - Math.abs(((h / 60) % 2) - 1))
  const off = l - c / 2
  const [r1, g1, b1] =
    h < 60 ? [c, x, 0] : h < 120 ? [x, c, 0] : h < 180 ? [0, c, x] : h < 240 ? [0, x, c] : h < 300 ? [x, 0, c] : [c, 0, x]
  const out = [r1, g1, b1].map((v) => Math.round((v + off) * 255).toString(16).padStart(2, '0'))
  return `#${out.join('')}`
}
