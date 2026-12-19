# NW1 2a(가격 조각 · 제외 · σ · MDE · R_i · C2 · 실패 조건) — 2026-12-19T13:50:19

- 1부 커밋 `baffc64af367c481768a6f65ec837e9167917888` · 러너 HEAD `d5272a33a4547303a09a8400fca6b0e18638dc52` · numpy 2.0.2 · Python 3.9.13
- 가격 조각 `stage_2a_price_slice.csv` sha256 `3045ad3d5597528302e4f7e2a88504307e9de0a8327a1fe5a56b45098e38ce10` — 표기(독립 검증이 sha256 을 맞출 때): 머리줄 `stock_code,date,open,close,volume` · 행 = (stock_code, date) 오름차순 · open·close = Python repr(float(x)) · volume = 정수 표기(int · bigint 그대로) · NULL = 빈칸 · 줄끝 \n · UTF-8 · 범위 = 후보-일마다 캘린더 [D−6, D+6] 의 (종목, 날) 합집합 중 DB 에 행이 있는 것
- R_i `stage_2a_r_null.csv` sha256 `26a5fb8da2a3d8ee10a7dbe132133c0ff811c7bf8e7799730494ecda2db5f36c` — 머리줄 `i,R_pool,R_ma20,R_daytrading,R_minervini` · 실수 = Python repr(float) · 줄끝 \n · UTF-8
- 🔴 S1 의 Δ_s·Δ_obs·Δ_K2·Σψ_g 는 계산하지 않았다(개정문 ⑬).

## 제외(§2-3)
| 전략 | 후보-일 | 제외 | 비율 | 봉 결측 | G4a | G4b | A9 | 유지 TRUE | 거래량 0(TRUE/FALSE) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| ma20 | 1858 | 3 | 0.16% | 0 | 0 | 0 | 3 | 272 | 0/10 |
| daytrading | 1436 | 25 | 1.74% | 0 | 24 | 0 | 1 | 248 | 2/19 |
| minervini | 1290 | 0 | 0.00% | 0 | 0 | 0 | 0 | 173 | 0/0 |

### 제외 행 전부
| 전략 | 종목 | scan_date | S1 | 규칙 | A9 까닭 |
|---|---|---|---|---:|---|
| ma20 | 340570 | 2026-07-30 | TRUE | 4 | 기업행사 공시 |
| ma20 | 290650 | 2026-10-22 | FALSE | 4 | 기업행사 공시 |
| ma20 | 290650 | 2026-10-23 | FALSE | 4 | 기업행사 공시 |
| daytrading | 079650 | 2026-06-17 | TRUE | 2 |  |
| daytrading | 079650 | 2026-06-22 | FALSE | 2 |  |
| daytrading | 002990 | 2026-06-30 | FALSE | 2 |  |
| daytrading | 270520 | 2026-06-30 | FALSE | 2 |  |
| daytrading | 228340 | 2026-06-30 | FALSE | 2 |  |
| daytrading | 270520 | 2026-07-01 | FALSE | 2 |  |
| daytrading | 003680 | 2026-07-14 | FALSE | 2 |  |
| daytrading | 003680 | 2026-07-15 | FALSE | 2 |  |
| daytrading | 005360 | 2026-07-15 | FALSE | 2 |  |
| daytrading | 011090 | 2026-07-16 | FALSE | 2 |  |
| daytrading | 002680 | 2026-07-20 | FALSE | 2 |  |
| daytrading | 148780 | 2026-08-05 | FALSE | 2 |  |
| daytrading | 226340 | 2026-08-06 | TRUE | 2 |  |
| daytrading | 148780 | 2026-08-06 | FALSE | 2 |  |
| daytrading | 226340 | 2026-08-07 | TRUE | 2 |  |
| daytrading | 226340 | 2026-08-11 | FALSE | 2 |  |
| daytrading | 377220 | 2026-08-11 | FALSE | 2 |  |
| daytrading | 090150 | 2026-08-19 | FALSE | 2 |  |
| daytrading | 900270 | 2026-08-26 | TRUE | 2 |  |
| daytrading | 417310 | 2026-08-26 | FALSE | 4 | 모름 |
| daytrading | 300120 | 2026-08-27 | TRUE | 2 |  |
| daytrading | 043200 | 2026-08-28 | TRUE | 2 |  |
| daytrading | 224060 | 2026-09-10 | TRUE | 2 |  |
| daytrading | 368600 | 2026-10-26 | FALSE | 2 |  |
| daytrading | 18064K | 2026-11-06 | FALSE | 2 |  |

## σ · MDE(§2-7)
- σ = 15.3583%p · n1/n0 = 693/3863 · SE0_K2 = 0.8216911382138522
- MDE_K2 = 2.8080472957320186 · MDE_iid = 2.1652 · **MDE = 2.8080%p** (ε 0.5)

## C2 관문(가짜 이진 특징 3종 × 100 · K2 p<0.10 거부율 · 띠 0.04~0.16)
- 종류 1: K2 거부율 0.10(p<0.05 0.04 · p 없음 0) · 인쇄만 R 거부율 0.30
- 종류 2: K2 거부율 0.10(p<0.05 0.06 · p 없음 0) · 인쇄만 R 거부율 0.35
- 종류 4: K2 거부율 0.14(p<0.05 0.08 · p 없음 0) · 인쇄만 R 거부율 0.29
- **C2 = 통과**

## 실패 조건(§4-2)
- 없음 → 2b 진행 가능
