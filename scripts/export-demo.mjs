import { writeFile } from 'node:fs/promises'

const api = process.env.DEMO_API_URL ?? 'http://127.0.0.1:5173'
const fiveMinutes = 300_000

async function get(path) {
  const response = await fetch(new URL(path, api), { signal: AbortSignal.timeout(30_000) })
  if (!response.ok) throw new Error(`${path} returned HTTP ${response.status}`)
  return response.json()
}

async function capture() {
  const status = await get('/api/status')
  const stations = (await get('/api/stations')).filter(station => station.predictionAvailable)
  if (!stations.length) throw new Error('No modeled stations available')
  if (stations.some(station => Date.parse(station.slot) !== Date.parse(status.slot))) return

  const history = {}
  for (let start = 0; start < stations.length; start += 8) {
    await Promise.all(stations.slice(start, start + 8).map(async ({ stationId }) => {
      const points = await get(`/api/stations/${encodeURIComponent(stationId)}/history?limit=13`)
      const byTime = new Map(points.map(point => [Date.parse(point.slot), point]))
      const recent = []
      for (let time = Date.parse(status.slot); recent.length < 13 && byTime.has(time); time -= fiveMinutes) {
        recent.push(byTime.get(time))
      }
      history[stationId] = recent.reverse()
    }))
  }
  if ((await get('/api/status')).runId !== status.runId) return
  const { lastRunError, ...publicStatus } = status
  return { stations, status: { ...publicStatus, lastRunError: null }, history }
}

let data
for (let attempt = 0; attempt < 3 && !data; attempt++) data = await capture()
if (!data) throw new Error('Collection changed during export. Run the script again.')
await writeFile(new URL('../dist/snapshot.json', import.meta.url), JSON.stringify(data))
console.log(`Exported ${data.stations.length} modeled stations at ${data.status.slot}`)
