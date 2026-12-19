# -*- coding: utf-8 -*-
"""NW1 계산 핵심(순수 함수 · DB 0).

규범 = docs/prereg_2026-09-14_news_disclosure_surge.md(🔒 5ea3a72)
     + docs/prereg_2026-09-14_news_disclosure_surge_amendment_2026-12-19.md(이하 «개정문» · § 번호는 개정문 것).
이 파일의 식은 개정문 §2·§3 을 한 줄씩 옮긴 것이다. 규칙·문턱을 바꾸지 말 것(개정문 §4-4).
"""
from __future__ import annotations

import datetime as dt
import math
from collections import defaultdict
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np

# ── 고정값(개정문 · 동결 문서) ─────────────────────────────────────────────
STRATS = ('book_pullback_ma20', 'daytrading_3methods_breakout', 'minervini_volume_dryup')  # 전략 번호 0·1·2(§2-5)
SHORT = ('ma20', 'daytrading', 'minervini')
EPS = 0.5                     # ε (%p · 동결 L332)
N_SEED = 100                  # 시드 0~99 (동결 L287·L314)
RNG_BASE = 20261219           # §2-5 · §3-C2
K_CANON = (5, 5, 3)           # (반증-K) K 정본 ma20·daytrading·minervini (동결 L371)
K_NEW = (10, 10, 6)           # 09-18 발효 = scan_date 09-17 부터
K_SWITCH = dt.date(2026, 9, 17)
NEFF = 0.915                  # N_eff = N × (1 − 0.085) (동결 L376)
A9_TH = 0.305                 # §2-3 규칙 4
G4A_TH = 1.00                 # §2-3 규칙 2
G4B_TH = 200.0                # §2-3 규칙 3
Z_MDE = 3.4174                # §2-7 (z_.995 + z_.80)
K2_MIN = 30                   # §2-6 (문턱 30 = 동결 G1-b 의 전략별 n ≥ 30)
K2_ALPHA = 0.05
C2_BAND = (0.04, 0.16)
C2_ALPHA = 0.10
C2_KINDS = (1, 2, 4)          # G-종목 · G-날짜 · G-AR
N_FAKE = 100
R4 = 'R4_증권신고_발행'
D1 = 'D1_거래정지_상폐'
C3_CUT = dt.date(2026, 9, 3)


# ── 뉴스 건수(§2-1) ──────────────────────────────────────────────────────
def news_counts(rows: Iterable[Tuple[str, dt.date, str, Optional[str]]]):
    """rows = (stock_code, pub_date, source, dtype(dart 만 · 그 밖 None)).

    반환: v1 · v3 · raw_exR4(중복 제거 전 · R4 제외) 세 dict[(code, pd)] = 건수.
    v1 = 그날 dart 행의 서로 다른 dtype 수 + 그날 dart 가 아닌 행 수 (R4 행은 버림).
    v3 = 같은 dart 몫 + (dart 가 아닌 행이 있으면 1) — 인쇄 전용.
    """
    dart_types: Dict[Tuple[str, dt.date], set] = defaultdict(set)
    dart_raw: Dict[Tuple[str, dt.date], int] = defaultdict(int)
    press: Dict[Tuple[str, dt.date], int] = defaultdict(int)
    for code, pd, src, dtype in rows:
        k = (code.strip(), pd)
        if src == 'dart':
            if dtype == R4:
                continue
            dart_types[k].add(dtype)
            dart_raw[k] += 1
        else:
            press[k] += 1
    v1, v3, raw = {}, {}, {}
    for k in set(dart_types) | set(press):
        d = len(dart_types.get(k, ()))
        p = press.get(k, 0)
        v1[k] = d + p
        v3[k] = d + (1 if p else 0)
        raw[k] = dart_raw.get(k, 0) + p
    return v1, v3, raw


def by_code(counts: Dict[Tuple[str, dt.date], int]) -> Dict[str, Dict[dt.date, int]]:
    out: Dict[str, Dict[dt.date, int]] = defaultdict(dict)
    for (code, pd), c in counts.items():
        out[code][pd] = c
    return out


def window_sum(bc: Dict[str, Dict[dt.date, int]], code: str, a: dt.date, b: dt.date) -> int:
    m = bc.get(code)
    if not m:
        return 0
    return sum(c for d, c in m.items() if a <= d <= b)


def s1_flag(n3: int, b60: int) -> bool:
    """§2-2 S1 = b60 > 0 ∧ n3 × 20 / b60 ≥ 3 (정수로 비교 · n3×20 ≥ 3×b60)."""
    return b60 > 0 and n3 * 20 >= 3 * b60


def features(ledger: Sequence[Tuple[int, dt.date, str, int]], bc) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """ledger 행 = (전략 번호, scan_date, code, rank). n3=[D−3,D−1] · b60=[D−63,D−4] 달력일."""
    n3 = np.zeros(len(ledger), dtype=np.int64)
    b60 = np.zeros(len(ledger), dtype=np.int64)
    for i, (_, d, code, _) in enumerate(ledger):
        n3[i] = window_sum(bc, code, d - dt.timedelta(days=3), d - dt.timedelta(days=1))
        b60[i] = window_sum(bc, code, d - dt.timedelta(days=63), d - dt.timedelta(days=4))
    s1 = np.array([s1_flag(int(a), int(b)) for a, b in zip(n3, b60)], dtype=bool)
    return n3, b60, s1


# ── A1 끝 날짜 규칙 ───────────────────────────────────────────────────────
def largest_gap(ts: Sequence[dt.datetime]) -> Tuple[dt.datetime, dt.datetime]:
    s = sorted(ts)
    best = max(range(1, len(s)), key=lambda i: s[i] - s[i - 1])
    return s[best - 1], s[best]


def a1_last_clean(scan_dates: Iterable[dt.date], gap_start: dt.datetime, gap_end: dt.datetime) -> dt.date:
    """창 [D−63, D−1] 이 공백 날짜(gap_start 날 ~ gap_end 날)와 하루도 겹치지 않는 scan_date 중 공백 이전의 마지막."""
    g0, g1 = gap_start.date(), gap_end.date()
    before = [d for d in scan_dates if d - dt.timedelta(days=1) < g0]   # 창 끝(D−1)이 공백 첫날보다 앞 = 겹침 0
    return max(before)


# ── 달·G2·G3(§2-8) ───────────────────────────────────────────────────────
def month_key(d: dt.date) -> str:
    return d.strftime('%Y-%m')


def monthly_table(strat: np.ndarray, dates: Sequence[dt.date], flag: np.ndarray):
    """반환: {키: {월: (후보-일, TRUE)}} · 키 = 0·1·2·'pool'."""
    tab: Dict[object, Dict[str, List[int]]] = defaultdict(lambda: defaultdict(lambda: [0, 0]))
    for s, d, f in zip(strat, dates, flag):
        m = month_key(d)
        for key in (int(s), 'pool'):
            tab[key][m][0] += 1
            tab[key][m][1] += int(bool(f))
    return {k: {m: tuple(v) for m, v in sorted(t.items())} for k, t in tab.items()}


def g2_g3(tab_one: Dict[str, Tuple[int, int]]) -> Dict[str, float]:
    rates = {m: (t / n if n else 0.0) for m, (n, t) in tab_one.items()}
    tot = sum(t for n, t in tab_one.values())
    raw_share = max((t / tot for n, t in tab_one.values()), default=0.0) if tot else 0.0
    rs = sum(rates.values())
    norm_share = max((r / rs for r in rates.values()), default=0.0) if rs else 0.0
    mn, mx = min(rates.values()), max(rates.values())
    ratio = math.inf if mn == 0 else mx / mn
    return dict(g2_raw=raw_share, g2_norm=norm_share, g3=ratio,
                g2_flag=bool(raw_share > 0.5 or norm_share > 0.5), g3_flag=bool(ratio > 3.0))


# ── (반증-K)(§2-8) ───────────────────────────────────────────────────────
def k_for(s: int, d: dt.date, version: str) -> int:
    if version == 'canon':
        return K_CANON[s]
    return K_NEW[s] if d >= K_SWITCH else K_CANON[s]


def refute_k(perday: Dict[dt.date, int], days: Sequence[dt.date], s: int) -> Dict[str, float]:
    """perday = 그 전략의 날별 N(순위≤20 행 수) · days = 합집합 달력(N=0 날 포함)."""
    out = {}
    for ver in ('canon', 'bytime'):
        for nv in ('N', 'Neff'):
            hit = 0
            for d in days:
                n = perday.get(d, 0)
                n_use = n * NEFF if nv == 'Neff' else n
                if n_use <= k_for(s, d, ver) + 2:
                    hit += 1
            out[f'{ver}_{nv}'] = hit / len(days) if days else 0.0
    out['flag'] = bool(any(v > 0.5 for v in out.values()))
    return out


# ── 에피소드(§2-6) ───────────────────────────────────────────────────────
def episodes(strat: np.ndarray, code: Sequence[str], day_idx: np.ndarray) -> np.ndarray:
    """(전략, 종목)마다 합집합 달력 순번 차가 1 이 아니면 새 에피소드. 반환 = 첫 행 여부(제외 «전» 원장 기준)."""
    n = len(strat)
    order = sorted(range(n), key=lambda i: (int(strat[i]), code[i], int(day_idx[i])))
    first = np.zeros(n, dtype=bool)
    prev = None
    for i in order:
        key = (int(strat[i]), code[i])
        if prev is None or prev[0] != key or int(day_idx[i]) - prev[1] != 1:
            first[i] = True
        prev = (key, int(day_idx[i]))
    return first


# ── 결과 Y · 제외(§2-3) ──────────────────────────────────────────────────
def _bar_ok(b) -> bool:
    return b is not None and b[0] is not None and b[1] is not None and b[0] > 0 and b[1] > 0


def y_and_exclusion(d: dt.date, code: str, cal: Sequence[dt.date], cal_i: Dict[dt.date, int], price) -> dict:
    """price[(code, date)] = (open, close, volume). 반환 = y · rule(0 유지 · 1 봉 결측 · 2 G4a · 3 G4b · 4 A9) ·
    a9(규칙 4 조건 자체가 참인가 · 규칙 1 이 아닐 때만 의미) · flag_t(첫 깃발 봉 날) · prior5 · zero_vol."""
    i = cal_i[d]
    res = dict(y=None, rule=0, a9=False, flag_t=None, prior5=None, zero_vol=False)
    if i + 6 >= len(cal):           # D+6 가 캘린더 밖 = 봉 없음
        res['rule'] = 1
        return res
    win = [cal[i + k] for k in range(0, 7)]
    bars = [price.get((code, x)) for x in win]
    # 규칙 1 — [D, D+6] 의 봉이 하나라도 없거나 open·close 가 NULL/0 이하(개정문 §2-3 · 쓸 수 없는 봉 = 없는 봉)
    if not all(_bar_ok(b) for b in bars):
        res['rule'] = 1
        return res
    y = (bars[6][1] / bars[1][0] - 1.0) * 100.0
    res['y'] = y
    res['zero_vol'] = any(b[2] == 0 for b in bars[1:])
    b_m1 = price.get((code, cal[i - 1])) if i - 1 >= 0 else None
    b_m6 = price.get((code, cal[i - 6])) if i - 6 >= 0 else None
    if _bar_ok(b_m1) and _bar_ok(b_m6):
        res['prior5'] = b_m1[1] / b_m6[1] - 1.0
    for t in range(1, 7):
        prev_close = bars[t - 1][1]
        o, c = bars[t][0], bars[t][1]
        if abs(o / prev_close - 1.0) > A9_TH or abs(c / prev_close - 1.0) > A9_TH:
            res['a9'] = True
            res['flag_t'] = win[t]
            break
    if res['prior5'] is not None and res['prior5'] > G4A_TH:
        res['rule'] = 2
    elif abs(y) > G4B_TH:
        res['rule'] = 3
    elif res['a9']:
        res['rule'] = 4
    return res


def a9_reason(code: str, d: dt.date, flag_t: dt.date, cal: Sequence[dt.date], cal_i, price,
              jm_dates: Dict[str, List[dt.date]], ce_dates: Dict[str, List[dt.date]]) -> str:
    """§2-3 A9 까닭(인쇄용 · 순서대로 첫 번째)."""
    i = cal_i[d]
    if any(d - dt.timedelta(days=63) <= x <= cal[i + 6] for x in jm_dates.get(code, ())):
        return '정리매매'
    if any(price[(code, cal[i + k])][2] == 0 for k in range(1, 7)):
        return '정지·재개'
    tb = price.get((code, cal[cal_i[flag_t] - 1]))
    if tb is None or tb[2] == 0:
        return '정지·재개'
    if any(d <= x <= cal[i + 6] for x in ce_dates.get(code, ())):
        return '기업행사 공시'
    return '모름'


# ── 통계량(§2-4) ─────────────────────────────────────────────────────────
def delta_by_strategy(y: np.ndarray, lab: np.ndarray, strat: np.ndarray) -> Tuple[Dict[int, float], Dict[int, int], float]:
    """y·lab·strat = 유지 행만. Δ_s = mean(TRUE) − mean(FALSE) · Δ_pool = Σ n_s Δ_s / Σ n_s."""
    ds, ns = {}, {}
    for s in range(3):
        m = strat == s
        t, f = m & lab, m & ~lab
        if t.sum() == 0 or f.sum() == 0:
            continue
        ds[s] = float(y[t].mean() - y[f].mean())
        ns[s] = int(m.sum())
    pool = sum(ns[s] * ds[s] for s in ds) / sum(ns.values()) if ds else float('nan')
    return ds, ns, pool


# ── 귀무 R(§2-5) ─────────────────────────────────────────────────────────
def r_null(y: np.ndarray, lab: np.ndarray, strat: np.ndarray, dates: Sequence[dt.date], codes: Sequence[str],
           n_seed: int = N_SEED) -> Tuple[np.ndarray, np.ndarray]:
    """반환 = (R_i[100], R_{s,i}[100, 3] · 빠진 전략은 nan). lab 은 k_{s,m} 을 세는 데만 쓴다."""
    idx_sm: Dict[int, List[Tuple[str, np.ndarray, int]]] = {}
    ns = {}
    for s in range(3):
        m = np.where(strat == s)[0]
        if len(m) == 0 or lab[m].sum() == 0 or (~lab[m]).sum() == 0:
            continue
        ns[s] = len(m)
        rows = sorted(m, key=lambda i: (dates[i], codes[i]))
        bym: Dict[str, List[int]] = defaultdict(list)
        for i in rows:
            bym[month_key(dates[i])].append(i)
        idx_sm[s] = [(mo, np.array(bym[mo]), int(lab[np.array(bym[mo])].sum())) for mo in sorted(bym)]
    r_s = np.full((n_seed, 3), np.nan)
    for i in range(n_seed):
        for s in sorted(idx_sm):
            rng = np.random.default_rng([RNG_BASE, i, s])
            chosen = []
            for _, arr, k in idx_sm[s]:
                if k == 0:
                    continue
                pick = rng.choice(len(arr), size=k, replace=False)
                chosen.append(arr[pick])
            ch = np.concatenate(chosen)
            m = np.where(strat == s)[0]
            mask = np.zeros(len(y), dtype=bool)
            mask[ch] = True
            rest = m[~mask[m]]
            r_s[i, s] = y[ch].mean() - y[rest].mean()
    tot = sum(ns.values())
    r = np.array([sum(ns[s] * r_s[i, s] for s in ns) / tot for i in range(n_seed)])
    return r, r_s


def r_test(delta_obs: float, r: np.ndarray) -> Dict[str, float]:
    rbar = float(np.mean(r))
    cnt = int(np.sum(np.abs(r - rbar) >= abs(delta_obs - rbar)))
    return dict(rbar=rbar, count=cnt, p=(1 + cnt) / (len(r) + 1), passed=bool(cnt == 0))


# ── K2 이진판(§2-6) ──────────────────────────────────────────────────────
def k2_rows(first: np.ndarray, kept: np.ndarray, lab: np.ndarray, strat: np.ndarray,
            dates: Sequence[dt.date]) -> np.ndarray:
    """쓸 행 = 유지된 첫 행 중 같은 (전략, scan_date) 안에 TRUE·FALSE 가 둘 다 있는 날의 행. 반환 = 행 번호."""
    cand = np.where(first & kept)[0]
    grp: Dict[Tuple[int, dt.date], List[int]] = defaultdict(list)
    for i in cand:
        grp[(int(strat[i]), dates[i])].append(i)
    out = []
    for key, ids in grp.items():
        t = int(lab[ids].sum())
        if 0 < t < len(ids):
            out.extend(ids)
    return np.array(sorted(out), dtype=np.int64)


def _k2_parts(rows: np.ndarray, lab: np.ndarray, y: np.ndarray, strat: np.ndarray, dates, code_id: np.ndarray,
              min_n: int):
    """전략별 날 안 편차(ẍ, ÿ)와 포함 여부. Δ 는 계산하지 않는다."""
    parts = {}
    for s in range(3):
        r = rows[strat[rows] == s]
        if len(r) == 0:
            continue
        x = lab[r].astype(float)
        t = int(x.sum())
        if t < min_n or (len(r) - t) < min_n:
            continue
        days = {}
        did = np.array([days.setdefault(dates[i], len(days)) for i in r])
        cnt = np.bincount(did)
        xd = x - (np.bincount(did, weights=x) / cnt)[did]
        yd = y[r] - (np.bincount(did, weights=y[r]) / cnt)[did]
        parts[s] = dict(r=r, xd=xd, yd=yd, sxx=float((xd ** 2).sum()), D=len(days), e=len(r), cl=code_id[r])
    return parts


def _cr1(parts, resid: Dict[int, np.ndarray], n_codes: int) -> Optional[float]:
    if not parts:
        return None
    e_tot = sum(p['e'] for p in parts.values())
    psi = np.zeros(n_codes)
    used = np.zeros(n_codes, dtype=bool)
    for s, p in parts.items():
        a = p['e'] / e_tot
        psi += a * np.bincount(p['cl'], weights=p['xd'] * resid[s], minlength=n_codes) / p['sxx']
        used[p['cl']] = True
    G = int(used.sum())
    N = e_tot
    K = sum(1 + p['D'] for p in parts.values())
    if G < 2 or N <= K:
        return None
    v = G / (G - 1) * (N - 1) / (N - K) * float((psi ** 2).sum())   # Σψ_g² 만(Σψ_g 는 만들지 않음)
    return math.sqrt(v)


def k2_fit(rows, lab, y, strat, dates, code_id, n_codes, min_n: int = K2_MIN) -> dict:
    """§2-6 적합 — Δ_s · Δ_K2 · SE(적합 잔차 CR1) · p. 2b 와 C2(가짜)에서만 부른다."""
    parts = _k2_parts(rows, lab, y, strat, dates, code_id, min_n)
    if not parts:
        return dict(included=[], delta=float('nan'), se=None, p=float('nan'), delta_s={})
    e_tot = sum(p['e'] for p in parts.values())
    ds = {s: float((p['xd'] * p['yd']).sum() / p['sxx']) for s, p in parts.items()}
    delta = sum(p['e'] / e_tot * ds[s] for s, p in parts.items())
    resid = {s: p['yd'] - ds[s] * p['xd'] for s, p in parts.items()}
    se = _cr1(parts, resid, n_codes)
    pval = math.erfc(abs(delta) / se / math.sqrt(2)) if se else float('nan')
    return dict(included=sorted(parts), delta=float(delta), se=se, p=pval, delta_s=ds,
                e={s: p['e'] for s, p in parts.items()}, D={s: p['D'] for s, p in parts.items()})


def k2_se0(rows, lab, y, strat, dates, code_id, n_codes, min_n: int = K2_MIN) -> Optional[float]:
    """§2-7 SE0 — 귀무 잔차(ÿ) CR1. Σẍÿ·Δ 를 만들지 않는다(⑬)."""
    parts = _k2_parts(rows, lab, y, strat, dates, code_id, min_n)
    if not parts:
        return None
    return _cr1(parts, {s: p['yd'] for s, p in parts.items()}, n_codes)


def k2_pass(fit: dict, delta_obs: float, rbar: float) -> bool:
    if not fit['included'] or not (fit['p'] < K2_ALPHA):
        return False
    sg = [np.sign(fit['delta']), np.sign(delta_obs), np.sign(delta_obs - rbar)]
    return bool(all(v != 0 for v in sg) and sg[0] == sg[1] == sg[2])


# ── MDE(§2-7) ────────────────────────────────────────────────────────────
def mde(se0: Optional[float], sigma: float, n1: int, n0: int) -> Dict[str, Optional[float]]:
    m_iid = Z_MDE * sigma * math.sqrt(1.0 / n1 + 1.0 / n0)
    m_k2 = Z_MDE * se0 if se0 is not None else None
    return dict(mde_k2=m_k2, mde_iid=m_iid, mde=max(m_iid, m_k2) if m_k2 is not None else m_iid)


# ── 판정 순서(§2-9) ──────────────────────────────────────────────────────
FIRST_LINE = {
    '가': '순위 층에서 정보다',
    '다': '방향은 있으나 달력·수집기와 구별 불가',
}


def decide_label(g1_pass: bool, delta_obs: float, rbar: float, r_pass: bool, k2_ok: bool,
                 g2_flag: bool, g3_flag: bool, mde_val: float,
                 c1_pass: Optional[bool] = None, c2_pass: Optional[bool] = None) -> Dict[str, str]:
    """c1_pass·c2_pass = None 이면 그 절이 없는 것(§3)."""
    if not g1_pass:
        return dict(label='바-N', first='G1 미달 — 검정하지 않음(성적 안 봄)', base='바-N')
    if abs(delta_obs) < EPS:
        lab = '마-N'
    elif abs(delta_obs - rbar) < EPS or not (r_pass and k2_ok):
        lab = '나-N'
    elif g2_flag or g3_flag:
        lab = '다-N'
    else:
        lab = '가-N'
    base = lab
    if lab == '마-N':
        first = '모른다(검정력 없음)' if mde_val > EPS else 'ε 보다 작다(L346 의 «없다» · 검정력 있음)'
    elif lab == '나-N':
        first = '모른다(검정력 없음)' if mde_val > EPS else '모른다(귀무 통과 실패 또는 S1 몫 |Δ_obs − R̄| < ε)'
    else:
        first = FIRST_LINE['다' if lab == '다-N' else '가']
    if lab in ('다-N', '가-N') and c1_pass is False:
        lab, first = '나-N', '모른다(강건성)'
    if c2_pass is False:
        first = f'모른다(도구) — 원래 라벨 {lab}'
    return dict(label=lab, first=first, base=base)


# ── C1(§3-C1) ────────────────────────────────────────────────────────────
def c1_check(delta_obs: float, variants: Dict[str, float]) -> bool:
    return bool(all((not math.isnan(v)) and np.sign(v) == np.sign(delta_obs) and np.sign(v) != 0 and abs(v) >= EPS
                    for v in variants.values()))


# ── C2 가짜 이진 특징(§3-C2) ─────────────────────────────────────────────
def fake_scores(kind: int, i: int, codes_sorted: Sequence[str], union_days: Sequence[dt.date],
                row_code: Sequence[str], row_date: Sequence[dt.date]) -> np.ndarray:
    """행 = 유지 행(전략 번호, scan_date, stock_code 순). 반환 = 행 점수."""
    rng = np.random.default_rng([RNG_BASE, kind, i])
    n = len(row_code)
    if kind == 1:
        xg = rng.standard_normal(len(codes_sorted))
        cmap = dict(zip(codes_sorted, xg))
        return np.array([cmap[c] for c in row_code])
    if kind == 2:
        a = rng.standard_normal(len(union_days))
        e = rng.standard_normal(n)
        dmap = dict(zip(union_days, a))
        return np.array([dmap[d] for d in row_date]) + e
    if kind == 4:
        T = len(union_days)
        dpos = {d: k for k, d in enumerate(union_days)}
        # 종목 순서대로 한 종목씩 x_0, ε_1..ε_{T−1} 를 차례로 뽑는 것과 같은 흐름(C 순서로 채움 · 시험이 확인)
        z = rng.standard_normal((len(codes_sorted), T))
        x = np.empty_like(z)
        x[:, 0] = z[:, 0]
        for t in range(1, T):
            x[:, t] = 0.9 * x[:, t - 1] + math.sqrt(1 - 0.81) * z[:, t]
        cpos = {c: k for k, c in enumerate(codes_sorted)}
        return np.array([x[cpos[c], dpos[d]] for c, d in zip(row_code, row_date)])
    raise ValueError(kind)


def topk_label(score: np.ndarray, strat: np.ndarray, dates: Sequence[dt.date], codes: Sequence[str],
               k_sm: Dict[Tuple[int, str], int]) -> np.ndarray:
    """(s, m) 마다 점수 상위 k_{s,m} 행 = TRUE · 같으면 (scan_date, stock_code) 앞이 앞."""
    lab = np.zeros(len(score), dtype=bool)
    grp: Dict[Tuple[int, str], List[int]] = defaultdict(list)
    for i in range(len(score)):
        grp[(int(strat[i]), month_key(dates[i]))].append(i)
    for key, ids in grp.items():
        k = k_sm.get(key, 0)
        if k <= 0:
            continue
        ids_sorted = sorted(ids, key=lambda j: (-score[j], dates[j], codes[j]))
        lab[ids_sorted[:k]] = True
    return lab


def c2_gate(rates: Dict[int, float]) -> bool:
    return bool(all(C2_BAND[0] <= rates[k] <= C2_BAND[1] for k in C2_KINDS))


# ── P5(§2-9 인쇄만) ──────────────────────────────────────────────────────
def quintile(prior: np.ndarray) -> np.ndarray:
    import pandas as pd
    pct = pd.Series(prior).rank(pct=True, method='average').to_numpy()
    return 1 + sum((pct > t).astype(int) for t in (0.2, 0.4, 0.6, 0.8))


def p5_ratio(y: np.ndarray, lab: np.ndarray, prior: np.ndarray, delta_s: float) -> Optional[float]:
    ok = ~np.isnan(prior)
    if ok.sum() == 0 or delta_s == 0:
        return None
    q = quintile(prior[ok])
    yy, ll = y[ok], lab[ok]
    num, den = 0.0, 0
    for k in range(1, 6):
        m = q == k
        t, f = m & ll, m & ~ll
        if t.sum() and f.sum():
            num += m.sum() * (yy[t].mean() - yy[f].mean())
            den += int(m.sum())
    if den == 0:
        return None
    return abs(num / den) / abs(delta_s)
