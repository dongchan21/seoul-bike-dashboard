import { useEffect, useMemo, useRef, useState } from 'react'
import { AlertCircle, ArrowDownToLine, ArrowRight, ArrowUpFromLine, Bike, CheckCircle2, Clock3, Database, MapPin, RefreshCw, Search, SlidersHorizontal, Truck, WifiOff } from 'lucide-react'
import { fetchInventory, fetchStationHistory, isDemo, type InventoryPoint, type InventoryStatus, type LiveStation } from './api'
import type { Status } from './types'
import { LeafletStationMap } from './LeafletStationMap'

const statusMeta: Record<Status, { label: string; icon: string }> = {
  shortage: { label: '부족 예상', icon: '▼' },
  normal: { label: '정상 예상', icon: '●' },
  surplus: { label: '과잉 예상', icon: '▲' },
}

const stationStatus = (station: LiveStation): Status => {
  if (station.predictionAvailable && station.forecastStatus) return station.forecastStatus
  if (station.currentBikes === 0 || (station.capacity > 0 && station.occupancyRate <= 20)) return 'shortage'
  if (station.capacity > 0 && station.occupancyRate >= 80) return 'surplus'
  return 'normal'
}
const kst = (value?: string | null) => value ? new Intl.DateTimeFormat('ko-KR', { timeZone: 'Asia/Seoul', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit' }).format(new Date(value)) : '—'
const amount = (value: number | null) => value === null ? '—' : value.toFixed(1)
const range = (low: number | null, high: number | null) => low === null || high === null ? '—' : `${low.toFixed(1)} ~ ${high.toFixed(1)}`
const collectionHealthLabel = (status: InventoryStatus | null) => {
  if (!status) return '수집 상태 확인 중'
  if (status.dataQuality === 'normal') return '정상 수집'
  if (status.dataQuality === 'delayed') return '10분 이상 지연'
  return `24시간 수집률 ${(status.collectionCoverage24h * 100).toFixed(1)}%`
}

function distance(a: LiveStation, b: LiveStation) {
  const R=6371,dLat=(b.latitude-a.latitude)*Math.PI/180,dLon=(b.longitude-a.longitude)*Math.PI/180
  const x=Math.sin(dLat/2)**2+Math.cos(a.latitude*Math.PI/180)*Math.cos(b.latitude*Math.PI/180)*Math.sin(dLon/2)**2
  return R*2*Math.atan2(Math.sqrt(x),Math.sqrt(1-x))
}

function StatCard({title,value,unit,sub,tone='',icon}:{title:string;value:string|number;unit?:string;sub:string;tone?:string;icon:React.ReactNode}) {
  return <article className={`stat-card ${tone}`}><div className="stat-head"><span>{title}</span><i>{icon}</i></div><div className="stat-value">{value}<small>{unit}</small></div><p>{sub}</p></article>
}

function InventoryForecastChart({points,capacity,expected}:{points:InventoryPoint[];capacity:number;expected:number|null}) {
  if(points.length<2)return <div className="empty compact"><Clock3/><h3>{isDemo ? '이 시점의 연속 재고 이력이 부족합니다' : '재고 이력을 수집 중입니다'}</h3><p>연속된 실제 관측이 두 번 이상 있으면 추이가 표시됩니다.</p></div>
  const W=600,H=175,pad=22,total=18
  const max=Math.max(capacity,...points.map(point=>point.currentBikes),expected??0,1)
  const xy=(index:number,value:number)=>`${pad+index/total*(W-pad*2)},${H-pad-value/max*(H-pad*2)}`
  const actual=points.map((point,index)=>xy(index+12-(points.length-1),point.currentBikes)).join(' ')
  const projected=expected===null?'':`${xy(12,points.at(-1)?.currentBikes??0)} ${xy(18,expected)}`
  return <div className="chart"><svg viewBox={`0 0 ${W} ${H}`} preserveAspectRatio="none">
    {[.25,.5,.75].map(value=><line key={value} x1={pad} x2={W-pad} y1={H*value} y2={H*value} className="grid"/>)}
    <line x1={pad+12/total*(W-pad*2)} x2={pad+12/total*(W-pad*2)} y1={12} y2={H-pad} className="now-line"/>
    <polyline points={actual} className="past-line"/>{projected&&<polyline points={projected} className="future-line"/>}
  </svg><div className="chart-axis"><span>-60분</span><span>-30분</span><b>현재</b><span>+15분</span><span>+30분</span></div></div>
}

export default function LiveApp(){
  const [stations,setStations]=useState<LiveStation[]>([]),[runStatus,setRunStatus]=useState<InventoryStatus|null>(null),[selected,setSelected]=useState(''),[history,setHistory]=useState<InventoryPoint[]>([])
  const [filter,setFilter]=useState<'all'|Status>('all'),[query,setQuery]=useState(''),[sort,setSort]=useState<'priority'|'expected'|'name'>('priority'),[page,setPage]=useState(1)
  const [loading,setLoading]=useState(true),[error,setError]=useState('')
  const fetching = useRef(false)
  const load = async (background = false) => {
    if (fetching.current) return
    fetching.current = true
    if (!background) setLoading(true)
    try {
      const result = await fetchInventory()
      setStations(result.stations)
      setRunStatus(result.status)
      setError('')
      const predicted = result.stations.filter(station => station.predictionAvailable)
      setSelected(current => predicted.some(station => station.stationId === current)
        ? current : predicted[0]?.stationId ?? result.stations[0]?.stationId ?? '')
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : '데이터를 불러오지 못했습니다.')
    } finally {
      fetching.current = false
      setLoading(false)
    }
  }
  useEffect(() => {
    void load()
    if (isDemo) return
    const timer = window.setInterval(() => void load(true), 5 * 60 * 1000)
    return () => window.clearInterval(timer)
  }, [])
  useEffect(()=>{if(!selected)return;const controller=new AbortController();fetchStationHistory(selected,controller.signal).then(setHistory).catch(reason=>{if((reason as Error).name!=='AbortError')setHistory([])});return()=>controller.abort()},[selected,runStatus?.runId])

  const modeled=useMemo(()=>stations.filter(station=>station.predictionAvailable),[stations])
  const displayStations=modeled.length?modeled:stations
  const filtered=useMemo(()=>{const result=displayStations.filter(station=>(filter==='all'||stationStatus(station)===filter)&&`${station.stationName} ${station.stationId}`.toLowerCase().includes(query.toLowerCase()));result.sort((a,b)=>sort==='expected'?(a.expectedBikes30m??a.currentBikes)-(b.expectedBikes30m??b.currentBikes):sort==='priority'?(a.priority??9999)-(b.priority??9999):a.stationName.localeCompare(b.stationName,'ko'));return result},[displayStations,filter,query,sort])
  useEffect(()=>setPage(1),[filter,query,sort])
  const pageSize=50,pageCount=Math.max(1,Math.ceil(filtered.length/pageSize)),rows=filtered.slice((page-1)*pageSize,page*pageSize),current=displayStations.find(station=>station.stationId===selected)
  const shortages=displayStations.filter(station=>stationStatus(station)==='shortage'),surpluses=displayStations.filter(station=>stationStatus(station)==='surplus')
  const totalRecommended=shortages.reduce((total,station)=>total+station.recommendedQuantity,0)
  const nearbyCandidates=current?displayStations.filter(station=>station.stationId!==current.stationId&&stationStatus(station)===(stationStatus(current)==='shortage'?'surplus':'shortage')).sort((a,b)=>distance(a,current)-distance(b,current)).slice(0,4):[]

  if(error&&stations.length===0)return <div className="app-shell"><header className="topbar"><div className="brand"><span className="brand-mark"><Bike/></span><div><strong>따릉이 운영 관제</strong><small>수요 예측 · 재배치 지원</small></div></div></header><main><section className="panel empty error-state"><WifiOff/><h2>{isDemo ? '데모 데이터를 열 수 없습니다' : '백엔드에 연결할 수 없습니다'}</h2><p>{error}</p><button onClick={()=>void load()}>다시 시도</button></section></main></div>
  return <div className="app-shell">
    <header className="topbar"><div className="brand"><span className="brand-mark"><Bike/></span><div><strong>따릉이 운영 관제</strong><small>강남구 30분 위험도 예측</small></div></div><div className="top-actions"><span className="demo-badge live"><Database/> {isDemo ? '실측 데이터 데모' : 'LIVE + QUANTILE'}</span>{!isDemo && <button className="refresh" onClick={()=>void load()} disabled={loading}><RefreshCw className={loading?'spin':''}/>{loading?'조회 중':'재고·예측 새로고침'}</button>}</div></header>
    <main>
      <div className="page-title"><div><p className="eyebrow">GANGNAM BIKE OPERATIONS</p><h1>30분 후 재고 위험 현황</h1><p>{isDemo ? '표시된 기준 시각에 저장한 재고와 예측 결과입니다.' : '실시간 재고와 보정된 q10·q50·q90 수요 범위로 최소 재배치량을 계산합니다.'}</p></div><div className="sync"><span className="live-dot"/> 기준 시각 <b>{kst(runStatus?.slot)}</b><small>모델 {runStatus?.riskModel?.modelVersion??runStatus?.predictionModel?.modelVersion??'연결 안 됨'}</small></div></div>
      {error&&<div className="inline-alert"><AlertCircle/>{error} · 이전 정상 데이터를 표시합니다.</div>}
      {!loading&&modeled.length===0&&<div className="inline-alert"><AlertCircle/>예측 DB를 찾지 못해 현재 재고 상태만 표시합니다. data/gangnam/gangnam.sqlite3를 확인해 주세요.</div>}
      <section className="stats-grid"><StatCard icon={<MapPin/>} title="예측 대상 대여소" value={modeled.length.toLocaleString()} unit="개소" sub="강남구·모델 ID 일치 기준"/><StatCard icon={<ArrowDownToLine/>} title="부족 위험" value={shortages.length.toLocaleString()} unit="개소" tone="danger" sub="보수적 하한이 20% 이하"/><StatCard icon={<ArrowUpFromLine/>} title="반납 실패 위험" value={surpluses.length.toLocaleString()} unit="개소" tone="blue" sub="보수적 상한이 80% 이상"/><StatCard icon={<Truck/>} title="위험 기반 이동량" value={totalRecommended.toLocaleString()} unit="대" tone="teal" sub="20~80% 유지 최소 수량"/></section>
      <section className="top-grid"><article className="panel map-panel"><div className="panel-head"><div><h2>강남구 예측 대여소</h2><p>마커 색상은 현재 재고가 아니라 30분 후 예상 상태입니다.</p></div><span className="count">표시 {filtered.length.toLocaleString()}개</span></div><LeafletStationMap stations={filtered} selected={selected} onSelect={setSelected}/></article>
        <article className="panel selected-card">{current?<><div className="panel-head"><div><p className="eyebrow">SELECTED STATION</p><h2>{current.stationName}</h2><p>{current.district??'모델 범위 외'} · {current.stationId}</p></div><span className={`status-pill ${stationStatus(current)}`}>{statusMeta[stationStatus(current)].icon} {statusMeta[stationStatus(current)].label}</span></div><div className="stock-flow"><div><small>현재 재고</small><strong>{current.currentBikes}<em>대</em></strong></div><ArrowRight/><div><small>30분 후 중앙값</small><strong className={(current.expectedBikes30m??0)<0?'negative':''}>{amount(current.expectedBikes30m)}<em>대</em></strong></div></div>{current.riskPredictionAvailable&&<div className="risk-band"><span>예상 재고 범위</span><strong>{range(current.expectedBikesLow,current.expectedBikesHigh)}대</strong><em className={current.riskLevel??'low'}>{current.riskLevel==='critical'?'매우 높은 위험':current.riskLevel==='high'?'높은 위험':'낮은 위험'}</em></div>}<div className="mini-grid"><div><ArrowUpFromLine/><span>대여 중앙값 / q90<strong>{amount(current.expectedRentals30m)} / {amount(current.expectedRentalsP90)}대</strong></span></div><div><ArrowDownToLine/><span>반납 중앙값 / q90<strong>{amount(current.expectedReturns30m)} / {amount(current.expectedReturnsP90)}대</strong></span></div></div><div className={`recommend ${stationStatus(current)}`}><Truck/><div><small>위험도 기반 운영 권장</small><strong>{current.recommendedAction==='replenish'?`${current.recommendedQuantity}대 보충`:current.recommendedAction==='collect'?`${current.recommendedQuantity}대 수거`:'재배치 불필요'}</strong>{current.riskPredictionAvailable&&<small>기존 50% 규칙 {current.legacyRecommendedQuantity}대 · 최소 이동량 적용</small>}</div></div><span className={`health ${runStatus?.dataQuality==='normal'?'ok':'delayed'}`}>{runStatus?.dataQuality==='normal'?<CheckCircle2/>:<Clock3/>}{isDemo ? '저장된 재고 스냅샷' : collectionHealthLabel(runStatus)}</span></>:<div className="empty"><Search/><h3>대여소를 선택해 주세요</h3></div>}</article>
      </section>
      <section className="panel table-panel"><div className="panel-head"><div><h2>위험 기반 재배치 우선순위</h2><p>q10·q90 재고 범위가 20~80%를 벗어나는 최소 수량입니다.</p></div><span className="count">{filtered.length.toLocaleString()}개 결과</span></div><div className="filters"><label className="search"><Search/><input value={query} onChange={event=>setQuery(event.target.value)} placeholder="대여소명 또는 ID 검색"/></label><select value={filter} onChange={event=>setFilter(event.target.value as typeof filter)}><option value="all">전체 상태</option><option value="shortage">▼ 부족 위험</option><option value="surplus">▲ 반납 실패 위험</option><option value="normal">● 정상 예상</option></select><label className="sort"><SlidersHorizontal/><select value={sort} onChange={event=>setSort(event.target.value as typeof sort)}><option value="priority">우선순위순</option><option value="expected">예상 재고 낮은순</option><option value="name">대여소명순</option></select></label></div>
        <div className="table-scroll"><table><thead><tr><th>순위</th><th>대여소</th><th>현재 재고</th><th>대여 q50 / q90</th><th>반납 q50 / q90</th><th>30분 중앙값</th><th>예상 범위</th><th>위험 기반 권장</th><th>상태</th><th>수집 시각</th></tr></thead><tbody>{rows.map(station=>{const state=stationStatus(station);return <tr key={station.stationId} className={selected===station.stationId?'active':''} onClick={()=>setSelected(station.stationId)}><td><b className="rank">{station.priority??'—'}</b></td><td><strong>{station.stationName}</strong><small>{station.district} · {station.stationId}</small></td><td>{station.currentBikes}<small> / {station.capacity}</small></td><td>{amount(station.expectedRentals30m)} / {amount(station.expectedRentalsP90)}대</td><td>{amount(station.expectedReturns30m)} / {amount(station.expectedReturnsP90)}대</td><td><b className={(station.expectedBikes30m??0)<0?'negative':''}>{amount(station.expectedBikes30m)}대</b></td><td>{range(station.expectedBikesLow,station.expectedBikesHigh)}대</td><td>{station.recommendedQuantity?<b>{station.recommendedQuantity}대 {station.recommendedAction==='replenish'?'보충':'수거'}</b>:'—'}<small>기존 {station.legacyRecommendedQuantity}대</small></td><td><span className={`status-pill ${state}`}>{statusMeta[state].icon} {statusMeta[state].label}</span></td><td><span className="time-cell"><CheckCircle2/>{kst(station.fetchedAt)}</span></td></tr>})}</tbody></table>{filtered.length===0&&<div className="empty"><Search/><h3>조건에 맞는 대여소가 없습니다</h3><p>검색어나 필터를 변경해 주세요.</p><button onClick={()=>{setQuery('');setFilter('all')}}>필터 초기화</button></div>}</div>
        {filtered.length>0&&<div className="pagination"><button disabled={page===1} onClick={()=>setPage(value=>value-1)}>이전</button><span>{page} / {pageCount}</span><button disabled={page===pageCount} onClick={()=>setPage(value=>value+1)}>다음</button></div>}
      </section>
      {current&&<section className="bottom-grid" id="detail"><article className="panel detail-panel"><div className="panel-head"><div><p className="eyebrow">INVENTORY FORECAST</p><h2>{current.stationName} 재고 추이</h2><p>최근 실제 재고와 분위수 기반 30분 중앙값 예측</p></div><span className="count">{current.modelVersion??'MODEL N/A'}</span></div><InventoryForecastChart points={history} capacity={current.capacity} expected={current.expectedBikes30m}/><div className="chart-legend"><span><i/>실제 재고</span><span><i className="future"/>30분 중앙값</span></div><div className="detail-metrics risk"><div><small>재고 하한</small><strong>{amount(current.expectedBikesLow)}대</strong></div><div><small>재고 중앙값</small><strong>{amount(current.expectedBikes30m)}대</strong></div><div><small>재고 상한</small><strong>{amount(current.expectedBikesHigh)}대</strong></div><div><small>위험 기반 이동</small><strong>{current.recommendedQuantity}대</strong></div></div></article><article className="panel routes-panel"><div className="panel-head"><div><h2>인접 재배치 후보</h2><p>{stationStatus(current)==='shortage'?'가까운 수거 가능 대여소':'가까운 보충 필요 대여소'}</p></div><span className="count">{nearbyCandidates.length}개 후보</span></div><div className="route-list">{nearbyCandidates.map((station,index)=><button className="candidate-card" key={station.stationId} onClick={()=>setSelected(station.stationId)}><span className="route-num">{index+1}</span><span><b>{station.stationName}</b><small>{distance(station,current).toFixed(2)}km · 범위 {range(station.expectedBikesLow,station.expectedBikesHigh)}대</small></span><span className={`status-pill ${stationStatus(station)}`}>{station.recommendedQuantity}대 {station.recommendedAction==='collect'?'수거':'보충'}</span><MapPin/></button>)}{nearbyCandidates.length===0&&<div className="empty compact"><Truck/><h3>연결 가능한 반대 상태 대여소가 없습니다</h3><p>정상 상태 대여소는 재배치 후보에서 제외합니다.</p></div>}</div></article></section>}
    </main>
    {loading&&<div className="loading-overlay"><div><RefreshCw className="spin"/><b>{isDemo ? '저장된 재고와 예측 결과를 불러오는 중입니다' : '실시간 재고와 분위수 예측을 결합하는 중입니다'}</b><span>보정된 q10·q50·q90과 위험 기반 이동량을 계산합니다.</span></div></div>}
    <footer><AlertCircle/> 분위수 모델은 30분 구간 단위이며, 현재 날씨는 과거 같은 월·시간 평균을 임시 사용합니다. 실제 운영 전 단기 예보 연동이 필요합니다.</footer>
  </div>
}
