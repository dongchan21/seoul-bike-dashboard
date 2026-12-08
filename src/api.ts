export type DataQuality = 'normal' | 'incomplete' | 'delayed'

export interface InventoryStatus {
  runId: string
  slot: string
  startedAt: string
  finishedAt: string
  stationCount: number
  ageSeconds: number
  dataQuality: DataQuality
  collectionCoverage24h: number
  successfulSlots24h: number
  expectedSlots24h: number
  lastRunStatus: string | null
  lastRunError: string | null
  predictionModel: {
    modelVersion: string
    trainedAt: string
    trainingStart: string
    trainingEnd: string
    trainingRows: number
    stationCount: number
    horizonMinutes: number
    method: string
  } | null
  riskModel: {
    modelVersion: string
    trainingStart: string
    trainingEnd: string
    trainingRows: number
    stationCount: number
    horizonMinutes: number
    predictionResolutionMinutes: number
    method: string
    weatherSource: string
  } | null
}

export interface LiveStation {
  stationId: string
  stationName: string
  capacity: number
  currentBikes: number
  occupancyRate: number
  latitude: number
  longitude: number
  fetchedAt: string
  slot: string
  predictionAvailable: boolean
  district: string | null
  address: string | null
  expectedRentals30m: number | null
  expectedReturns30m: number | null
  expectedBikes30m: number | null
  riskPredictionAvailable: boolean
  expectedRentalsP10: number | null
  expectedRentalsP90: number | null
  expectedReturnsP10: number | null
  expectedReturnsP90: number | null
  expectedBikesLow: number | null
  expectedBikesHigh: number | null
  riskLevel: 'low' | 'high' | 'critical' | null
  legacyRecommendedQuantity: number
  recommendationMethod: string | null
  weatherSource: string | null
  predictionResolutionMinutes: number | null
  forecastStatus: 'shortage' | 'normal' | 'surplus' | null
  recommendedAction: 'replenish' | 'collect' | 'none' | null
  recommendedQuantity: number
  priority: number | null
  predictionAsOf: string | null
  modelVersion: string | null
}

export interface InventoryPoint {
  currentBikes: number
  occupancyRate: number
  fetchedAt: string
  slot: string
}

export const isDemo = import.meta.env.MODE === 'demo'

type DemoSnapshot = {
  stations: LiveStation[]
  status: InventoryStatus
  history: Record<string, InventoryPoint[]>
}

let snapshot: Promise<DemoSnapshot> | undefined

function readSnapshot() {
  snapshot ??= readJson<DemoSnapshot>(`${import.meta.env.BASE_URL}snapshot.json`).catch(error => {
    snapshot = undefined
    throw error
  })
  return snapshot
}

async function readJson<T>(path: string, signal?: AbortSignal): Promise<T> {
  const response = await fetch(path, { signal })
  if (!response.ok) {
    const body = await response.json().catch(() => null) as { detail?: string } | null
    throw new Error(body?.detail ?? `요청에 실패했습니다. (HTTP ${response.status})`)
  }
  return response.json() as Promise<T>
}

export async function fetchInventory(signal?: AbortSignal) {
  if (isDemo) {
    const { stations, status } = await readSnapshot()
    return { stations, status }
  }
  const [stations, status] = await Promise.all([
    readJson<LiveStation[]>('/api/stations', signal),
    readJson<InventoryStatus>('/api/status', signal),
  ])
  return { stations, status }
}

export async function fetchStationHistory(stationId: string, signal?: AbortSignal) {
  if (isDemo) {
    const { history } = await readSnapshot()
    signal?.throwIfAborted()
    return history[stationId] ?? []
  }
  return readJson<InventoryPoint[]>(
    `/api/stations/${encodeURIComponent(stationId)}/history?limit=13`,
    signal,
  )
}
