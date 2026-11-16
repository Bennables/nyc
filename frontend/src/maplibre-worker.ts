import { setWorkerUrl } from 'maplibre-gl'
// Let Vite bundle the worker (and its shared chunk) as one standalone file; the package's own
// sibling-file lookup is not emitted by Vite in either dev or production builds.
import workerUrl from 'maplibre-gl/dist/maplibre-gl-worker.mjs?worker&url'

setWorkerUrl(workerUrl)
