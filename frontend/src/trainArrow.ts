import type { Map as MaplibreMap } from 'maplibre-gl'

/**
 * The arrow that shows which way a train is heading. It is a small triangle pointing up (north),
 * drawn outside the train's marker, and the map turns it to the train's heading. The image is
 * centred on the marker so that turning it keeps it in place: the marker's centre is the image's
 * centre, and the triangle sits `BASE_FROM_CENTRE` to `TIP_FROM_CENTRE` px out from it.
 *
 * The arrow is filled with the route's label color and outlined in the route's color. It lies along
 * the track, which has the route's color, so a fill of the route's own color would vanish into it.
 * There is one image per pair of colors, named `train-arrow|<fill>|<outline>`, drawn the first time the map asks for it
 * (`styleimagemissing`), and again after the map changes style, which discards added images.
 */
export const ARROW_PREFIX = 'train-arrow|'

const SIZE = 40 // css px; the marker's centre is at (20, 20)
const PIXEL_RATIO = 2
const BASE_FROM_CENTRE = 12
const TIP_FROM_CENTRE = 18.5
const HALF_WIDTH = 5
const OUTLINE = 1.6

function draw(fill: string, outline: string): ImageData {
  const canvas = document.createElement('canvas')
  canvas.width = canvas.height = SIZE * PIXEL_RATIO
  const ctx = canvas.getContext('2d', { willReadFrequently: true })
  if (!ctx) throw new Error('no 2d canvas')
  ctx.scale(PIXEL_RATIO, PIXEL_RATIO)
  const c = SIZE / 2
  ctx.beginPath()
  ctx.moveTo(c, c - TIP_FROM_CENTRE)
  ctx.lineTo(c + HALF_WIDTH, c - BASE_FROM_CENTRE)
  ctx.lineTo(c - HALF_WIDTH, c - BASE_FROM_CENTRE)
  ctx.closePath()
  ctx.lineJoin = 'round'
  ctx.lineWidth = OUTLINE
  ctx.strokeStyle = outline
  ctx.stroke()
  ctx.fillStyle = fill
  ctx.fill()
  return ctx.getImageData(0, 0, canvas.width, canvas.height)
}

/** Teach the map to draw its arrow images whenever a layer asks for one it does not have yet. */
export function drawArrowsOnDemand(map: MaplibreMap) {
  map.on('styleimagemissing', (e) => {
    if (!e.id.startsWith(ARROW_PREFIX) || map.hasImage(e.id)) return
    const [fill, outline] = e.id.slice(ARROW_PREFIX.length).split('|')
    map.addImage(e.id, draw(fill, outline), { pixelRatio: PIXEL_RATIO })
  })
}
