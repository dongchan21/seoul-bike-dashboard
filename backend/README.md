# 실시간 따릉이 재고 수집기

Python 3.10 이상, 표준 라이브러리만 사용한다. 추가 pip 설치가 없다.

## 실행

프로젝트 폴더에서 다음을 실행한다.

```powershell
Set-Location 'D:\졸업프로젝트'
Copy-Item .env .env
# .env를 편집해 SEOUL_API_KEY에 발급받은 키 입력. 이미 .env가 있으면 복사 생략.
python -m backend.collect --once
python -m backend.collect --status
python -m backend.collect
```

마지막 명령은 즉시 한 번 수집하고 다음 5분 경계마다 반복한다. Ctrl+C로 종료한다.
Python 명령이 없다면 정상 설치된 Python 3.10 이상 실행 파일 경로를 사용한다.
현재 환경의 py 실행기는 이전 Microsoft Store Python 경로를 가리켜 실행되지 않았다.
키는 채팅이나 프런트엔드 코드에 붙이지 않는다.

키 발급·서비스 사용 신청: [서울 열린데이터광장 공식 데이터](https://data.seoul.go.kr/dataList/OA-15493/A/1/datasetView.do).
공식 예시의 HTTP 주소 openapi.seoul.go.kr:8088을 사용한다. 인증키가 URL 경로로 전송되므로 요청 URL은 로그에 남기지 않는다.

## 저장 위치

- data/inventory/raw/YYYY-MM-DD/실행ID/: 페이지별 원본 응답 gzip. 유효하지 않은 JSON 응답도 보존.
- data/inventory/inventory.sqlite3: 실행 이력과 대여소별 관측.
- runs: success / partial / failed / running, 건수, 오류 코드.
- observations: 실행별 재고·좌표·거치대 수·원본 거치율·수신 시각.
- slots: 성공한 실행만 5분 슬롯에 연결.
- latest_inventory 뷰: 마지막으로 완주한 수집의 모든 대여소.

원본과 DB 모두 기본적으로 D 프로젝트 내부에 저장된다. --data-dir로 다른 디스크를 지정할 수 있다.
데이터는 자동 삭제하지 않으므로 주기적으로 용량을 확인한다.

## 안정성 규칙

- 요청당 최대 1,000건. 짧은 마지막 페이지 또는 INFO-200까지 계속 요청한다.
- 총 대여소 수를 2,000으로 고정하지 않으며 list_total_count를 전역 합계로 가정하지 않는다.
- 네트워크·일시적 HTTP 오류·깨진 JSON은 최대 3회 재시도한다. 인증 오류는 재시도하지 않는다.
- 부분 실패는 partial로 보존하고 최신 성공 결과를 교체하지 않는다.
- 같은 슬롯의 성공 수집은 다시 실행해도 건너뛴다. 실패한 슬롯은 --once 재실행으로 재시도할 수 있다.
- 프로세스 잠금으로 같은 저장소의 중복 수집을 방지한다. 종료 시 OS가 잠금을 해제한다.
- 페이지 간 중복 ID, 비정상 숫자, 빈 전체 결과를 성공으로 처리하지 않는다.
- 0대는 유효한 재고다. 거치대보다 많은 자전거도 원본 그대로 저장한다.
- 원본에 관측 시각이 없으므로 source_observed_at은 NULL이다. fetched_at을 원본 관측 시각으로 꾸미지 않는다.
- 모든 저장 시각과 원본 폴더 날짜는 UTC다. 한국 시간은 +9시간이다.
- 여러 페이지는 순서대로 수집되므로 정확히 동시에 관측된 스냅샷은 아니다. 목록 변경으로 인한 누락까지 완전히 보장하지는 않는다.
- PC 절전·종료 중에는 수집하지 못한다. 현재 상태 API로 지난 시점 재고를 복원할 수 없다.

## 검증

```powershell
python -m unittest backend.test_collect -v
```

테스트는 가짜 API 응답으로 페이지 순회, 중복 실행, 부분 실패·복구, 잘못된 숫자를 검증한다.
실제 API 검증은 본인 키를 설정한 후 --once로 수행해야 한다.
success와 0보다 큰 rows를 확인한 뒤 --status로 실행 이력을 점검한다.
현재 React 화면은 FastAPI를 통해 이 DB의 최신 재고와 강남구 예측 결과를 표시한다.

## 과거 평균 기준 모델 백테스트

강남구 1년 데이터의 앞 8개월을 학습, 다음 2개월을 검증, 마지막 2개월을 테스트로 자동 분리한다. 검증·테스트 행으로 평균을 만들지 않으므로 미래 정보 누수가 없다.

```powershell
Set-Location 'D:\졸업프로젝트'
.\.venv\Scripts\python.exe -m backend.evaluate_baseline
```

기본 평가는 서로 크게 겹치는 표본을 반복 집계하지 않도록 30분 간격으로 예측한다. 운영 주기와 똑같이 모든 5분 시점을 평가하려면 다음 옵션을 사용한다.

```powershell
.\.venv\Scripts\python.exe -m backend.evaluate_baseline --origin-step-minutes 5
```

결과는 `reports/baseline-evaluation/`에 저장된다.

- `evaluation.json`: 기간·학습량·커버리지·전체 지표
- `overall.csv`: 모델별 MAE·RMSE·WAPE
- `by_time_bucket.csv`: 출근·낮·퇴근·야간 지표
- `by_station.csv`: 대여소별 지표
- `SUMMARY.md`: 실제 실행 결과와 해석

비교 모델은 수요 0, 직전 30분 반복, 대여소·요일·5분 시점 과거 평균의 세 가지다. `stockChange30m`은 반납량에서 대여량을 뺀 흐름 기반 재고 변화이며 실제 재고 스냅숏 자체가 아니다.

## 실제 재고 스냅숏 평가

수집 DB에서 정확히 30분 차이인 성공 스냅숏을 연결해 대시보드의 평균 기반 예상 재고와 실제 재고를 비교한다. 모델 학습 종료일 이전의 시점은 미래 정보 누수를 막기 위해 기본적으로 제외한다.

```powershell
Set-Location 'D:\졸업프로젝트'
.\.venv\Scripts\python.exe -m backend.evaluate_inventory
```

다음 결과가 `reports/inventory-evaluation/`에 생성된다.

- 실제 재고 MAE·RMSE
- 현재 재고 유지 기준과 평균 모델 비교
- 부족·정상·과잉 Precision·Recall·F1과 혼동행렬
- 실제 0대 품절과 만차 탐지 성능
- 시간대별·대여소별 재고 오차

`--include-training-period` 옵션은 학습 종료일 이전 스냅숏도 포함하지만 데이터 누수가 생길 수 있으므로 공식 평가에는 사용하지 않는다.

## 수집 연속성 점검

최근 7일의 성공 슬롯을 5분 간격 기대값과 비교해 누락률, 가장 긴 누락 구간, 마지막 성공 후 경과 시간을 계산한다.

```powershell
Set-Location 'D:\졸업프로젝트'
.\.venv\Scripts\python.exe -m backend.collection_health --days 7
```

기본 기준은 최근 성공 10분 이내, 수집률 95% 이상이다. 운영 자동 점검에서는 다음 스크립트를 사용할 수 있다.

```powershell
.\scripts\check_collection_health.ps1
```

로그인할 때 수집기를 자동으로 시작하고 중단 시 재시작하는 Windows 작업 스케줄러 등록 스크립트도 제공한다. 이 명령은 실제 PC 설정을 변경하므로 사용자가 직접 실행한다.

```powershell
.\scripts\install_collector_task.ps1
Start-ScheduledTask -TaskName 'SeoulBikeInventoryCollector'
```

## LightGBM 기본 비교 모델

머신러닝 의존성을 설치한 뒤 대여소·시간·요일·월·계절 주기·주말·공휴일·출퇴근 구분으로 향후 30분 대여량과 반납량을 각각 학습한다.

```powershell
.\.venv\Scripts\python.exe -m pip install -r backend\requirements-ml.txt
.\.venv\Scripts\python.exe -m backend.train_lightgbm
```

학습 데이터는 평균 모델과 동일하게 약 8개월·2개월·2개월로 시간순 분리한다. 모델 파일은 `models/calendar-lightgbm-v1/`, 평가 결과는 `reports/calendar-lightgbm-v1/`에 저장된다. 모델 파일은 용량과 재생성 가능성을 고려해 Git에서 제외한다.

첫 실험 결과 달력 변수만 사용한 LightGBM은 과거 평균보다 대여·반납 MAE가 각각 약 6.4% 높아 운영 API에 연결하지 않았다. 자세한 결과는 `reports/calendar-lightgbm-v1/SUMMARY.md`에 기록했다.

## 과거 날씨 수집과 날씨 모델

인증키 없이 재현 가능한 Open-Meteo Historical Weather API의 ERA5 시간별 재분석 자료를 사용한다. 강남구 중심 좌표 한 지점의 기온·습도·강수·비·눈·풍속·기상 코드를 원본 JSON과 별도 SQLite에 저장한다.

```powershell
.\.venv\Scripts\python.exe -m backend.download_weather `
  --start-date 2025-10-09 `
  --end-date 2026-10-08

.\.venv\Scripts\python.exe -m backend.train_lightgbm `
  --weather-db data\weather\weather.sqlite3
```

- 원본: `data/weather/raw/`
- 정규화 DB: `data/weather/weather.sqlite3`
- 모델: `models/weather-lightgbm-v1/`
- 평가: `reports/weather-lightgbm-v1/`

날씨는 30분 예측 시작 시각이 속한 시간의 값만 결합한다. ERA5 강수량은 공식 문서상 앞선 1시간의 합계이므로 미래 30분의 강수 정답을 입력하지 않는다.

실제 적재 결과 8,760시간의 날씨가 결측 없이 연결됐다. 날씨 모델은 과거 평균보다 대여·반납 RMSE를 약 4.8~4.9% 낮췄지만 대여 MAE는 약 4.9% 높았다. 모든 핵심 지표가 개선되지 않아 운영 API에는 연결하지 않았다.

- Open-Meteo Historical Weather API: <https://open-meteo.com/en/docs/historical-weather-api>
- 기상청 API허브 ASOS: <https://apihub.kma.go.kr/apiList.do?apiSeq=2> — 별도 인증키가 필요하며 향후 공식 관측 공급자로 교체할 수 있다.
# Recent inventory-change model readiness

Before training a model with the latest 5/10/30-minute inventory changes, verify that
enough exact snapshot windows have accumulated:

```powershell
python -m backend.train_inventory_lag
```

The command writes `reports/inventory-lag-readiness/readiness.json` and `SUMMARY.md`.
One eligible origin requires snapshots for the same station at -30, -10, -5, 0, and
+30 minutes. Training is intentionally held until at least 14 distinct dates and 200
eligible origin slots are available, preventing a misleading result from a few hours
of continuous collection. Once both conditions are met, the same command automatically
trains `inventory-lag-lightgbm-v1`, performs a chronological train/validation/test split,
and compares it with a zero-change forecast. Add `--readiness-only` to inspect without
training. Run it with the project virtual environment so Python and ML dependencies match:

```powershell
.\.venv\Scripts\python.exe -m backend.train_inventory_lag --readiness-only
```

Only station IDs present in the Gangnam prediction database are included in training.

# Risk-aware quantile demand model

Train 10th/50th/90th percentile forecasts for 30-minute rentals and returns:

```powershell
.\.venv\Scripts\python.exe -m backend.train_quantile_lightgbm
```

The model combines calendar, ERA5 weather, and train-only historical distribution
features (mean, standard deviation, q10, q50, q90). Reports include median MAE/RMSE,
pinball loss, 80% interval coverage, and interval width. Production inference must
replace ERA5 reanalysis with weather forecasts.

After training, export the lookup, calibration, and weather-climatology assets used by
FastAPI:

```powershell
.\.venv\Scripts\python.exe -m backend.train_quantile_lightgbm --export-assets-only
```

When the assets exist under `models/demand-quantile-lightgbm-v1`, `/api/stations`
automatically adds calibrated rental/return q10/q50/q90 forecasts, conservative stock
bounds, risk level, and the minimum movement needed to keep the range within 20–80%
capacity. The former 50%-target quantity remains available as
`legacyRecommendedQuantity` for comparison. Current weather uses a saved month/hour
climatology fallback and is explicitly labeled; connect a short-term forecast before
operational deployment.

# 누락 재고 보완 및 재평가 (2026-11-26)

서울시 OA-20447은 최근 7일의 시간별 재고만 제공합니다. 수집하지 않은 과거 5분 재고를
완전히 복원할 수는 없습니다. 시간별 자료는 별도 DB에 저장하며 5분 표본으로 복제하거나
보간하지 않습니다. 날짜가 지난 자료는 대여·반납 이력만으로 재고를 정확히 역산하지 않습니다.

```powershell
cd D:\졸업프로젝트
.\.venv\Scripts\python.exe -m backend.recover_inventory --collect-now
```

이 명령은 최근 7일 내 완료된 167개 시간 구간을 수집하고, 현재 재고를 1회 수집한 다음
기존 5분 기록의 학습 준비도와 모델 비교를 실행합니다. 원본 응답은 gzip으로 보관합니다.
성공한 시간 구간은 다음 실행에서 건너뛰며, 실패·빈 구간은 재시도합니다.
현재 미완료 시간과 보존 경계 시간은 제외합니다. 오래된 누락은 `gap-audit.json`에 남습니다.

- 시간별 보완 DB: `data/inventory_hourly/hourly.sqlite3` (OA-20447, 시간 정밀도 60분)
- 기존 실시간 DB: `data/inventory/inventory.sqlite3` (서로 병합하지 않음)
- 보고서: `reports/inventory-recovery/`의 `hourly-backfill.json`, `gap-audit.json`,
  `readiness/`, `comparison/SUMMARY.md`
- 다운로드 없이 재검사: `python -m backend.recover_inventory --skip-download`
- 시간별 자료만 수집: `python -m backend.backfill_inventory_hourly`

모델 비교는 30분 정각 격자에서 실제 t와 t+30분이 모두 있는 공통 표본에 한합니다.
현재 재고 유지, 과거 평균, 분위수 중심값을 비교합니다. 최근 재고 LightGBM은 유효 날짜가
부족하면 학습하지 않습니다. 권장 규칙 비교는 관측된 미래 재고에 가상의 초기 이동량을 더하는
독립 시나리오 계산이며, 실제 품절 감소·반납 실패 감소·하루 운송량을 나타내지 않습니다.
분위수 중심 예측은 같게 둔 채 `quantile-50`과 `quantile-risk`를 비교합니다.

5분 재고를 계속 모으려면 별도 터미널에서 다음을 실행해 두세요.

```powershell
.\.venv\Scripts\python.exe -m backend.collect
```

`--collect-now`는 한 번만 수집합니다. 자동 로그인 수집이 필요하면 기존
`scripts/install_collector_task.ps1`을 직접 실행해 등록할 수 있습니다.
이번 작업에서는 자동 실행 작업을 새로 등록하지 않았습니다. PC가 꺼지거나 절전 상태이면
로컬 수집은 계속되지 않으므로 상시 수집에는 별도의 실행 환경이 필요합니다.

공식 명세: https://data.seoul.go.kr/dataList/OA-20447/A/1/datasetView.do
서비스명 `bikeListHist`, 요청 시간 `yyyyMMddHH`, 페이지당 최대 1,000행.
실제 응답 루트는 `getStationListHist`이며, `list_total_count`가 페이지 행 수를 반환하는
것을 확인해 마지막 짧은 페이지까지 읽도록 구현했습니다.
