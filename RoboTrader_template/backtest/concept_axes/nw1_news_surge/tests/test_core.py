# -*- coding: utf-8 -*-
"""nw1_core 시험 — 개정문 §2·§3 식을 손계산·행렬식과 대조(합성 자료만)."""
import datetime as dt
import math

import numpy as np
import pytest

import nw1_core as C

D = dt.date


# ── 뉴스 건수 · S1 ───────────────────────────────────────────────────────
def test_news_counts_v1_dedup_and_r4():
    d = D(2026, 7, 1)
    rows = [('000001', d, 'dart', 'E2_계약_투자'), ('000001', d, 'dart', 'E2_계약_투자'),   # 같은 dtype 2행 → 1
            ('000001', d, 'dart', 'R1_지분변동보고'),                                      # 다른 dtype → +1
            ('000001', d, 'dart', C.R4),                                                # R4 버림
            ('000001', d, 'naver_finance', None), ('000001', d, 'hankyung', None),        # 언론 2행 → 2
            ('000002 ', d, 'dart', C.R4)]                                               # R4 뿐 → 없음
    v1, v3, raw = C.news_counts(rows)
    assert v1[('000001', d)] == 4
    assert v3[('000001', d)] == 3          # 언론 하루 1
    assert raw[('000001', d)] == 5         # 중복 제거 전(R4 제외)
    assert ('000002', d) not in v1


def test_s1_flag_boundary():
    assert C.s1_flag(3, 20) is True        # 3×20 = 60 = 3×20 → 경계 포함
    assert C.s1_flag(2, 20) is False
    assert C.s1_flag(5, 0) is False        # b60 = 0 → FALSE
    assert C.s1_flag(0, 0) is False


def test_features_windows():
    d = D(2026, 7, 10)
    counts = {('A', d - dt.timedelta(days=1)): 2, ('A', d - dt.timedelta(days=3)): 1,
              ('A', d): 9,                                   # D 당일 = 창 밖
              ('A', d - dt.timedelta(days=4)): 10,           # b60 시작
              ('A', d - dt.timedelta(days=63)): 10,          # b60 끝
              ('A', d - dt.timedelta(days=64)): 99}          # 창 밖
    n3, b60, s1 = C.features([(0, d, 'A', 1)], C.by_code(counts))
    assert (n3[0], b60[0]) == (3, 20) and bool(s1[0]) is True


# ── A1 ─────────────────────────────────────────────────────────────────
def test_a1_last_clean_and_gap():
    ts = [dt.datetime(2026, 11, 18, 9), dt.datetime(2026, 11, 19, 16, 6, 14), dt.datetime(2026, 12, 18, 11, 0, 10),
          dt.datetime(2026, 12, 18, 12)]
    gs, ge = C.largest_gap(ts)
    assert gs == dt.datetime(2026, 11, 19, 16, 6, 14) and ge == dt.datetime(2026, 12, 18, 11, 0, 10)
    days = [D(2026, 11, 18), D(2026, 11, 19), D(2026, 11, 20), D(2026, 12, 17)]
    assert C.a1_last_clean(days, gs, ge) == D(2026, 11, 19)


# ── G2·G3 · (반증-K) · 에피소드 ─────────────────────────────────────────
def test_g2_g3_inf_and_flags():
    t = C.monthly_table(np.array([0, 0, 0, 0]), [D(2026, 6, 1), D(2026, 6, 2), D(2026, 7, 1), D(2026, 7, 2)],
                        np.array([True, False, False, False]))
    g = C.g2_g3(t[0])
    assert g['g3'] == math.inf and g['g3_flag'] is True and g['g2_flag'] is True


def test_refute_k_versions_and_n0():
    days = [D(2026, 9, 15), D(2026, 9, 16), D(2026, 9, 17), D(2026, 9, 18)]
    perday = {days[0]: 20, days[1]: 5, days[2]: 12}           # 마지막 날 N=0
    r = C.refute_k(perday, days, 0)                           # ma20: canon K=5 · 시점별 09-17~ 10
    assert r['canon_N'] == pytest.approx(2 / 4)               # 5≤7 · 0≤7
    assert r['bytime_N'] == pytest.approx(3 / 4)              # 5≤7 · 12≤12 · 0≤12
    assert r['bytime_Neff'] == pytest.approx(3 / 4)
    assert r['flag'] is True


def test_episodes_union_calendar_no_break_on_missing_day():
    strat = np.array([0, 0, 0, 0])
    codes = ['A', 'A', 'A', 'B']
    day_idx = np.array([0, 1, 3, 1])                          # 순번 1 → 3 은 끊김
    assert C.episodes(strat, codes, day_idx).tolist() == [True, False, True, True]


# ── 제외(§2-3) ───────────────────────────────────────────────────────────
def _price_line(cal, code, closes, opens=None, vols=None):
    pr = {}
    for k, d in enumerate(cal):
        o = opens[k] if opens else closes[k]
        pr[(code, d)] = (o, closes[k], vols[k] if vols else 1000)
    return pr


def test_exclusion_rules_and_order():
    cal = [D(2026, 6, 1) + dt.timedelta(days=k) for k in range(20)]
    ci = {d: k for k, d in enumerate(cal)}
    d = cal[8]
    base = [100.0] * 20
    pr = _price_line(cal, 'X', base)
    r = C.y_and_exclusion(d, 'X', cal, ci, pr)
    assert r['rule'] == 0 and r['y'] == pytest.approx(0.0)
    # 30.00% 상한가 = 걸리지 않음 · 35% = A9
    c30 = base[:]; c30[10] = 130.0
    for k in range(11, 20):
        c30[k] = 130.0
    assert C.y_and_exclusion(d, 'X', cal, ci, _price_line(cal, 'X', c30))['rule'] == 0
    c35 = base[:]; c35[11] = 135.0
    r = C.y_and_exclusion(d, 'X', cal, ci, _price_line(cal, 'X', c35))
    assert r['rule'] == 4 and r['flag_t'] == cal[11]
    # 봉 결측 = 규칙 1(다른 규칙보다 먼저)
    pr2 = _price_line(cal, 'X', c35)
    del pr2[('X', cal[12])]
    assert C.y_and_exclusion(d, 'X', cal, ci, pr2)['rule'] == 1
    # G4a: close(D−1)/close(D−6) − 1 > 1 → 규칙 2(A9 보다 먼저)
    g = base[:]; g[7] = 250.0
    for k in range(8, 20):
        g[k] = 250.0
    g[11] = 400.0
    assert C.y_and_exclusion(d, 'X', cal, ci, _price_line(cal, 'X', g))['rule'] == 2
    # G4b: |Y| > 200 → 규칙 3
    h = base[:]
    for k in range(9, 20):
        h[k] = 100.0
    h[14] = 320.0
    ph = _price_line(cal, 'X', h, opens=[100.0] * 20)
    for k in range(10, 15):
        ph[('X', cal[k])] = (100.0 * 1.25 ** (k - 9), 100.0 * 1.25 ** (k - 9), 1000)
    r = C.y_and_exclusion(d, 'X', cal, ci, ph)
    assert r['y'] > 200 and r['rule'] == 3


def test_a9_reason_order():
    cal = [D(2026, 6, 1) + dt.timedelta(days=k) for k in range(20)]
    ci = {d: k for k, d in enumerate(cal)}
    d = cal[8]
    pr = _price_line(cal, 'X', [100.0] * 20)
    assert C.a9_reason('X', d, cal[10], cal, ci, pr, {'X': [cal[12]]}, {}) == '정리매매'
    pr0 = dict(pr)
    pr0[('X', cal[11])] = (100.0, 100.0, 0)
    assert C.a9_reason('X', d, cal[12], cal, ci, pr0, {}, {}) == '정지·재개'
    assert C.a9_reason('X', d, cal[10], cal, ci, pr, {}, {'X': [cal[9]]}) == '기업행사 공시'
    assert C.a9_reason('X', d, cal[10], cal, ci, pr, {}, {}) == '모름'


# ── R(§2-5) ─────────────────────────────────────────────────────────────
def test_r_test_centered_formula():
    r = np.array([1.0, 2.0, 3.0, 4.0, 5.0])                  # R̄ = 3
    t = C.r_test(3.5, r)                                     # |Δ−R̄| = 0.5 → |r−3| ≥ 0.5: 1,2,4,5 → 4
    assert t['rbar'] == 3.0 and t['count'] == 4 and t['p'] == pytest.approx(5 / 6) and t['passed'] is False
    t = C.r_test(9.0, r)
    assert t['count'] == 0 and t['passed'] is True and t['p'] == pytest.approx(1 / 6)


def test_r_null_deterministic_and_month_strata(synth):
    inp, _ = synth
    y = np.random.default_rng(1).normal(size=len(inp['s1']))
    r1, rs1 = C.r_null(y, inp['s1'], inp['strat'], inp['dates'], inp['codes'], n_seed=5)
    r2, _ = C.r_null(y, inp['s1'], inp['strat'], inp['dates'], inp['codes'], n_seed=5)
    assert np.array_equal(r1, r2)
    # 손으로 같은 뽑기를 재현(전략 0 · 시드 0)
    s = 0
    m = np.where(inp['strat'] == s)[0]
    rows = sorted(m, key=lambda i: (inp['dates'][i], inp['codes'][i]))
    rng = np.random.default_rng([C.RNG_BASE, 0, s])
    ch = []
    for mo in sorted({C.month_key(inp['dates'][i]) for i in rows}):
        arr = np.array([i for i in rows if C.month_key(inp['dates'][i]) == mo])
        k = int(inp['s1'][arr].sum())
        if k:
            ch.extend(arr[rng.choice(len(arr), size=k, replace=False)])
    rest = [i for i in m if i not in set(ch)]
    assert rs1[0, s] == pytest.approx(y[ch].mean() - y[rest].mean())


# ── K2(§2-6) ─────────────────────────────────────────────────────────────
def _sandwich_one_strategy(x, y, day, cl):
    """[S1, 날 더미] OLS 의 S1 계수와 CR1 SE(행렬식 · K = 1 + 날 수)."""
    days = sorted(set(day))
    X = np.column_stack([x] + [(np.array(day) == d).astype(float) for d in days])
    beta, *_ = np.linalg.lstsq(X, y, rcond=None)
    u = y - X @ beta
    XtXi = np.linalg.inv(X.T @ X)
    meat = np.zeros((X.shape[1], X.shape[1]))
    for g in sorted(set(cl)):
        m = np.array(cl) == g
        sg = X[m].T @ u[m]
        meat += np.outer(sg, sg)
    N, K, G = len(y), X.shape[1], len(set(cl))
    V = G / (G - 1) * (N - 1) / (N - K) * XtXi @ meat @ XtXi
    return beta[0], math.sqrt(V[0, 0])


def test_k2_matches_matrix_ols_and_cr1():
    rng = np.random.default_rng(3)
    n = 200
    day = [D(2026, 6, 1) + dt.timedelta(days=int(k)) for k in rng.integers(0, 12, n)]
    cl = rng.integers(0, 40, n)
    x = (rng.random(n) < 0.3).astype(bool)
    y = rng.normal(size=n) + 0.7 * x + np.array([d.day for d in day]) * 0.1
    rows = C.k2_rows(np.ones(n, bool), np.ones(n, bool), x, np.zeros(n, int), day)
    fit = C.k2_fit(rows, x, y, np.zeros(n, int), day, cl, 40, min_n=1)
    b, se = _sandwich_one_strategy(x[rows].astype(float), y[rows], [day[i] for i in rows], cl[rows])
    assert fit['delta'] == pytest.approx(b, rel=1e-9) and fit['se'] == pytest.approx(se, rel=1e-9)
    assert fit['p'] == pytest.approx(math.erfc(abs(b) / se / math.sqrt(2)))


def test_k2_hand_example_and_pooling():
    d1, d2 = D(2026, 6, 1), D(2026, 6, 2)
    # 전략 0: 날 1 = (T 3, F 1) · 날 2 = (T 5, F 2, F 4) → ẍ·ÿ 로 Δ_0 = 2 + ... 손계산
    lab = np.array([1, 0, 1, 0, 0], bool)
    y = np.array([3.0, 1.0, 5.0, 2.0, 4.0])
    st = np.zeros(5, int)
    day = [d1, d1, d2, d2, d2]
    # 날 1: x̄=.5 ȳ=2 → ẍ=(.5,−.5) ÿ=(1,−1) · 날 2: x̄=1/3 ȳ=11/3 → ẍ=(2/3,−1/3,−1/3) ÿ=(4/3,−5/3,1/3)
    sxy = .5 * 1 + .5 * 1 + (2 / 3) * (4 / 3) + (1 / 3) * (5 / 3) - (1 / 3) * (1 / 3)
    sxx = .25 + .25 + 4 / 9 + 1 / 9 + 1 / 9
    rows = C.k2_rows(np.ones(5, bool), np.ones(5, bool), lab, st, day)
    fit = C.k2_fit(rows, lab, y, st, day, np.arange(5), 5, min_n=1)
    assert fit['delta'] == pytest.approx(sxy / sxx)
    # 풀링 = e_s 가중
    lab2 = np.concatenate([lab, lab])
    y2 = np.concatenate([y, y + np.array([1.0, 0, 0, 0, 0])])
    st2 = np.array([0] * 5 + [1] * 5)
    rows2 = C.k2_rows(np.ones(10, bool), np.ones(10, bool), lab2, st2, day + day)
    fit2 = C.k2_fit(rows2, lab2, y2, st2, day + day, np.arange(10), 10, min_n=1)
    assert fit2['delta'] == pytest.approx(0.5 * fit2['delta_s'][0] + 0.5 * fit2['delta_s'][1])


def test_k2_rows_mixed_days_and_min_n():
    d1, d2 = D(2026, 6, 1), D(2026, 6, 2)
    lab = np.array([1, 0, 1, 1], bool)
    rows = C.k2_rows(np.ones(4, bool), np.ones(4, bool), lab, np.zeros(4, int), [d1, d1, d2, d2])
    assert rows.tolist() == [0, 1]                            # 날 2 는 TRUE 뿐 → 빠짐
    fit = C.k2_fit(rows, lab, np.arange(4.0), np.zeros(4, int), [d1, d1, d2, d2], np.arange(4), 4)
    assert fit['included'] == [] and math.isnan(fit['p'])    # TRUE 1 < 30 → 전략 빠짐 → 셋 다 빠짐


def test_k2_se0_uses_null_residual():
    rng = np.random.default_rng(5)
    n = 150
    day = [D(2026, 6, 1) + dt.timedelta(days=int(k)) for k in rng.integers(0, 8, n)]
    cl = rng.integers(0, 30, n)
    x = rng.random(n) < 0.3
    y = rng.normal(size=n) + 2.0 * x
    rows = C.k2_rows(np.ones(n, bool), np.ones(n, bool), x, np.zeros(n, int), day)
    se0 = C.k2_se0(rows, x, y, np.zeros(n, int), day, cl, 30, min_n=1)
    fit = C.k2_fit(rows, x, y, np.zeros(n, int), day, cl, 30, min_n=1)
    assert se0 > fit['se']                                     # 효과가 있으면 귀무 잔차 SE 가 더 크다


def test_k2_pass_sign_rule():
    fit = dict(included=[0], p=0.01, delta=0.8)
    assert C.k2_pass(fit, 0.9, 0.2) is True
    assert C.k2_pass(fit, 0.9, 1.2) is False                   # Δ_obs − R̄ 음수 → 부호 불일치
    assert C.k2_pass(dict(included=[0], p=0.2, delta=0.8), 0.9, 0.2) is False


# ── MDE · 판정 ──────────────────────────────────────────────────────────
def test_mde_max_rule():
    m = C.mde(0.2, 9.0, 700, 3900)
    iid = 3.4174 * 9.0 * math.sqrt(1 / 700 + 1 / 3900)
    assert m['mde_iid'] == pytest.approx(iid) and m['mde_k2'] == pytest.approx(3.4174 * 0.2)
    assert m['mde'] == pytest.approx(max(iid, 3.4174 * 0.2))
    assert C.mde(None, 9.0, 700, 3900)['mde'] == pytest.approx(iid)


@pytest.mark.parametrize('kw,label,first', [
    (dict(g1_pass=False), '바-N', 'G1 미달'),
    (dict(delta_obs=0.3), '마-N', '모른다(검정력 없음)'),
    (dict(delta_obs=0.3, mde_val=0.4), '마-N', 'ε 보다 작다'),
    (dict(r_pass=False), '나-N', '모른다(검정력 없음)'),
    (dict(k2_ok=False), '나-N', '모른다(검정력 없음)'),
    (dict(rbar=0.8), '나-N', '모른다(검정력 없음)'),            # |Δ−R̄| = 0.2 < ε
    (dict(r_pass=False, mde_val=0.4), '나-N', '모른다(귀무 통과 실패 또는 S1 몫'),
    (dict(), '다-N', '방향은 있으나'),                           # 기본 = G3 병기
    (dict(g3_flag=False), '가-N', '순위 층에서 정보다'),
    (dict(g3_flag=False, c1_pass=False), '나-N', '모른다(강건성)'),
    (dict(c1_pass=False), '나-N', '모른다(강건성)'),
    (dict(c2_pass=False), '다-N', '모른다(도구)'),
    (dict(delta_obs=0.3, mde_val=0.4, c2_pass=False), '마-N', '모른다(도구)'),
])
def test_decide_label_all_branches(kw, label, first):
    base = dict(g1_pass=True, delta_obs=1.0, rbar=0.0, r_pass=True, k2_ok=True, g2_flag=False, g3_flag=True,
                mde_val=1.2, c1_pass=None, c2_pass=None)
    base.update(kw)
    out = C.decide_label(**base)
    assert out['label'] == label and out['first'].startswith(first)


def test_c1_check():
    assert C.c1_check(1.0, {'d1': 0.7, 'noA9': 0.6}) is True
    assert C.c1_check(1.0, {'d1': 0.4, 'noA9': 0.6}) is False       # |Δ| < ε
    assert C.c1_check(1.0, {'d1': -0.7, 'noA9': 0.6}) is False      # 부호
    assert C.c1_check(-1.0, {'d1': -0.7, 'noA9': -0.9}) is True


# ── C2 ─────────────────────────────────────────────────────────────────
def test_c2_topk_counts_match_k_sm(synth):
    inp, _ = synth
    ksm = {}
    for s, d, f in zip(inp['strat'], inp['dates'], inp['s1']):
        if f:
            ksm[(int(s), C.month_key(d))] = ksm.get((int(s), C.month_key(d)), 0) + 1
    for kind in C.C2_KINDS:
        sc = C.fake_scores(kind, 1, inp['code_list'], inp['union_days'], inp['codes'], inp['dates'])
        lab = C.topk_label(sc, inp['strat'], inp['dates'], inp['codes'], ksm)
        got = {}
        for s, d, f in zip(inp['strat'], inp['dates'], lab):
            if f:
                got[(int(s), C.month_key(d))] = got.get((int(s), C.month_key(d)), 0) + 1
        assert got == ksm


def test_c2_ar_block_equals_sequential_draws():
    """§3-C2 G-AR 문구(한 종목씩 x_0, ε_1… 차례로)와 코드의 C 순서 일괄 뽑기가 같은 흐름인지."""
    rng1 = np.random.default_rng([C.RNG_BASE, 4, 7])
    z = rng1.standard_normal((3, 5))
    rng2 = np.random.default_rng([C.RNG_BASE, 4, 7])
    seq = np.array([[rng2.standard_normal() for _ in range(5)] for _ in range(3)])
    assert np.array_equal(z, seq)


def test_c2_gate_band():
    assert C.c2_gate({1: 0.10, 2: 0.04, 4: 0.16}) is True
    assert C.c2_gate({1: 0.10, 2: 0.03, 4: 0.10}) is False
    assert C.c2_gate({1: 0.17, 2: 0.10, 4: 0.10}) is False


# ── P5 ─────────────────────────────────────────────────────────────────
def test_p5_quintile_rule():
    q = C.quintile(np.array([1.0, 2, 3, 4, 5, 6, 7, 8, 9, 10]))
    assert q.tolist() == [1, 1, 2, 2, 3, 3, 4, 4, 5, 5]
    y = np.array([1.0, 0, 1, 0, 1, 0, 1, 0, 1, 0])
    lab = np.array([1, 0, 1, 0, 1, 0, 1, 0, 1, 0], bool)
    assert C.p5_ratio(y, lab, np.arange(10.0), 1.0) == pytest.approx(1.0)
