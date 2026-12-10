# Public Procurement Tracker

공공기관 발주 **공사(100억원 이상)** 입찰공고·낙찰·체결계약을 월 1회 자동 수집하고, **공사이행보증서 발급 대상**(법정 의무 300억↑·대형공사 / 유력 선택 100~300억)을 자동 분류·리포트하는 파이프라인입니다.

## 수집 기준 및 보증등급 분류
- 대상 업종: **공사만** (종합·전문·전기·통신·소방 / 감리·CM·설계 등 비공사 용역 오탐 자동 차단)
- 금액 기준: **추정가격 또는 총계약금액 ≥ 100억원** (장기계속공사는 금차/총계약금액 중 큰 값 기준)
- 자동 보증등급(`guarantee_tier`):
  - **의무(법정)**: 300억↑ 또는 대형공사(일괄·턴키·대안·기술제안)
  - **유력(선택)**: 100억~300억 경쟁입찰 (종합심사·적격심사·장기계속 등)
  - **참고(수의계약)** / **참고(변경계약)** / **미확정(금액미공개)** / **제외(취소)**
- 월간 스케줄: **매월 2일 09:00 KST** (직전 달력 월 전체, KST 기준 안전 계산)
- 분기 백필: **매분기 첫째달(1·4·7·10월) 3일 09:00 KST** (직전 3개월)

## 지원 소스 (기본 실행 12개 + 레거시 폴백 1개)

| 소스 | 기관 | 수집 범위 | 비고 |
|---|---|---|---|
| `g2b` (기본) | 조달청 나라장터 (전국) | 공고·낙찰·계약 | **공사 전용 OpenAPI 3종** (`15129394`·`15129397`·`15129427`), 7일 분할 |
| `kr_rail` | 국가철도공단 | 공고·낙찰·계약 | `g2b` 1회 조회 공유 (`g2b`와 이중 집계 자동 차단) |
| `lh` | 한국토지주택공사 | 공고·개찰·계약 | `cstrtnJobGbNm` 용역 차단, 공동수급 컨소시엄 중복 자동 병합 |
| `kepco` | 한국전력공사 | 공고 | `bigdata.kepco.co.kr` 공용 세션·8초 레이트리미터 적용 |
| `kowepo` | 한국서부발전 | 공고 | 한전 빅데이터 API (`COM02`) |
| `kospo` | 한국남부발전 | 공고·계약 | 공고=한전(`COM04`), 계약=odcloud(`15095366`) |
| `komipo` | 한국중부발전 | 공고·계약 | 공고=한전(`COM05`), 계약=odcloud(`15003748`) |
| `koen` | 한국남동발전 | 공고·계약 | 공고=한전(`COM06`), 계약=번들 엑셀(`data/koen/*.xlsx`) |
| `ewp` | 한국동서발전 | 공고·계약 | 공고=한전(`COM08`), 계약=odcloud(`15065323`) |
| `ex` | 한국도로공사 | 계약 | `data.ex.co.kr` 계약공개 OpenAPI |
| `kwater` | 한국수자원공사 | 공고 | `ebid.kwater.or.kr` 비로그인 XHR |
| `kogas` | 한국가스공사 | 공고 | `bid.kogas.or.kr` 비로그인 스크래핑 (최근 진행 공고 위주) |
| `g2b_opnstd` (폴백) | 조달청 개방표준 | 공고·계약 | `--sources g2b_opnstd` 명시 지정 시만 실행 (2026-11-10 7일/1일 제한 반영) |

## 사전 준비 (공공데이터포털 활용신청)

`G2B_API_KEY` 하나로 아래 조달청 **공사 전용 API 3종**에 활용신청(자동승인)이 되어 있어야 합니다:
1. **조달청_나라장터 입찰공고정보서비스** — `https://www.data.go.kr/data/15129394/openapi.do` (`BidPublicInfoService02`)
2. **조달청_나라장터 낙찰정보서비스** — `https://www.data.go.kr/data/15129397/openapi.do` (`ScsbidInfoService`)
3. **조달청_나라장터 계약정보서비스** — `https://www.data.go.kr/data/15129427/openapi.do` (`CntrctInfoService`)

## 실행 방법

```bash
pip install -r requirements.txt
export G2B_API_KEY=...
export LH_API_KEY=...
export KEPCO_API_KEY=...
export EX_API_KEY=...

# 직전 달력 월 자동 수집 (KST 기준)
python -m src.run_monthly --month auto

# 특정 월 지정 수집
python -m src.run_monthly --month 2026-05

# 특정 소스만 실행
python -m src.run_monthly --month 2026-05 --sources g2b,lh,kr_rail

# 짧은 기간 스모크 테스트
python -m src.run_monthly --since 2026-06-01 --until 2026-06-07 --sources g2b
```

## 산출물 (2-트랙 리포트 + 누적 DB)

실행 후 `output/` 아래에 다음 파일이 생성되며, GitHub Actions에서는 아티팩트(`procurement-report-*`) 및 **Step Summary**로 바로 확인할 수 있습니다.

- `output/all_contracts_{label}.csv` — **전체 소스 통합 체결 공사계약(100억↑)**, 보증등급·실질규모순 정렬
- `output/all_notices_pipeline_{label}.csv` (`all_joined_{label}.csv` 호환 포함) — **전체 소스 통합 입찰공고 파이프라인(100억↑, 취소 제외)** + 누적 DB 크로스-월 낙찰·계약 조인
- `output/procurement_summary_{label}.xlsx` — **4시트 엑셀 리포트** (`요약`, `체결계약(100억↑)`, `입찰공고_파이프라인(100억↑)`, `금액미공개_공사공고`)
- `output/summary_{label}.md` — 요약 KPI + 상위 체결계약 + 소스별 현황 마크다운
- `procurement.db` — GitHub Release `db-latest`로 월간/분기 간 누적 유지되어 2~6개월 시차가 있는 공고↔낙찰↔계약 조인을 자동 연결합니다 (`awards`/`contracts` 멱등 적재).

## GitHub Actions 시크릿 및 보안

| 시크릿 | 용도 |
|---|---|
| `G2B_API_KEY` | 나라장터 공사전용 3종 + 국가철도공단 + 발전사 odcloud |
| `LH_API_KEY` | LH e-Bid OpenAPI |
| `KEPCO_API_KEY` | 한전 + 발전 5사 빅데이터 OpenAPI |
| `EX_API_KEY` | 한국도로공사 전자조달 계약공개 OpenAPI |

> 모든 HTTP 예외·로그·DB `error_message`·`schema-monitor` GitHub Issue 본문은 `redact_secrets()`로 `serviceKey`/`apiKey`/`key` 쿼리 파라미터를 자동 마스킹합니다.

## 디렉토리
```
src/
  adapters/            발주처별 어댑터 (g2b_cnstwk, g2b_opnstd, kr_rail, lh, kepco, kepco_family, genco_odcloud, genco_file, ex, kwater, kogas)
  http_client.py       공용 HTTP 클라이언트 (재시도·응답검증·호스트 레이트리미터·시크릿 마스킹)
  guarantee_classifier.py  공사이행보증서 등급 분류·공종 판별·비공사 오탐 차단
  long_term_detector.py    장기계속/계속비/차수계약 감지기
  db.py                SQLite 스키마·마이그레이션·멱등 적재·누적 조인 조회
  reporter.py          통합 CSV·4시트 Excel·Markdown 요약 생성기
  run_monthly.py       월간/분기 수집 오케스트레이터
  schema_monitor.py    장애·스키마 드리프트·0건 이상 감지 (이슈 중복 방지)
data/koen/             남동발전 연도별 계약 번들 엑셀
tests/                 단위·통합 테스트 (CI 자동 실행)
.github/workflows/     monthly.yml, quarterly_backfill.yml, schema_monitor.yml, ci.yml
```
