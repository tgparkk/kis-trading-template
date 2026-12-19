# -*- coding: utf-8 -*-
"""NW1 러너 — 개정문(docs/prereg_2026-09-14_news_disclosure_surge_amendment_2026-12-19.md) §4 단계 그대로.

단계(--stage):
  gate  1부 · 수익 0 · G1~G6 · (반증-K) · A1 재계산 · 입력 sha256 → results/gate_2026-12-19.{md,json}
  synth 합성 Y 시험(실제 원장·S1 + 시드 고정 가짜 Y · 가격 0) → results/synth_2026-12-19.md
  2a    --gate-commit SHA · 가격 조각·제외·σ·MDE·R_i·C2·실패 조건(Δ 계산 0) → results/stage_2a.{md,json} 외
  2b    --gate-commit SHA --a2-commit SHA · Δ·R̄·p_R·K2·라벨·C1·C3·인쇄만 → results/stage_2b.{md,json}
모든 단계: numpy 2.0.2 · Python 3.9.13 이 아니면 멈춤 · results/run_log.jsonl 에 시작·끝·오류를 적는다(오류도 1회).
사용(워크트리 루트에서): <봇 venv python> -X utf8 RoboTrader_template/backtest/concept_axes/nw1_news_surge/run_nw1.py --stage gate
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import platform
import subprocess
import sys
import traceback
from collections import Counter, defaultdict

import numpy as np

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import nw1_core as C  # noqa: E402
import nw1_data as D  # noqa: E402

RES = os.path.join(HERE, 'results')
REL = 'RoboTrader_template/backtest/concept_axes/nw1_news_surge/results'
GATE_JSON, GATE_MD = 'gate_2026-12-19.json', 'gate_2026-12-19.md'
A2_JSON, A2_MD = 'stage_2a.json', 'stage_2a.md'
B2_JSON, B2_MD = 'stage_2b.json', 'stage_2b.md'
PRICE_CSV, RNULL_CSV = 'stage_2a_price_slice.csv', 'stage_2a_r_null.csv'
RUN_LOG = 'run_log.jsonl'
NUMPY_VER, PY_VER = '2.0.2', '3.9.13'


# ── 공통 ─────────────────────────────────────────────────────────────────
def versions() -> dict:
    return dict(numpy=np.__version__, python=platform.python_version())


def check_versions():
    v = versions()
    if v['numpy'] != NUMPY_VER or v['python'] != PY_VER:
        raise SystemExit(f'판 불일치 — 멈춤: {v} (필요 numpy {NUMPY_VER} · Python {PY_VER})')


def git(*args) -> str:
    return subprocess.run(['git', *args], cwd=D.ROOT, capture_output=True, text=True, encoding='utf-8',
                          check=True).stdout.strip()


def log_event(stage: str, event: str, **kw):
    os.makedirs(RES, exist_ok=True)
    rec = dict(stage=stage, event=event, at=dt.datetime.now().isoformat(timespec='seconds'), **kw)
    with open(os.path.join(RES, RUN_LOG), 'a', encoding='utf-8') as f:
        f.write(json.dumps(rec, ensure_ascii=False, default=str) + '\n')


def prior_events(stage: str, event: str) -> int:
    p = os.path.join(RES, RUN_LOG)
    if not os.path.exists(p):
        return 0
    n = 0
    for line in open(p, encoding='utf-8'):
        r = json.loads(line)
        n += int(r.get('stage') == stage and r.get('event') == event)
    return n


def jdump(obj) -> str:
    def conv(o):
        if isinstance(o, (np.integer,)):
            return int(o)
        if isinstance(o, (np.floating,)):
            return float(o)
        if isinstance(o, (np.bool_,)):
            return bool(o)
        if isinstance(o, (dt.date, dt.datetime)):
            return o.isoformat()
        if isinstance(o, float) and math.isinf(o):
            return 'inf'
        return str(o)

    def clean(o):
        if isinstance(o, dict):
            return {str(k): clean(v) for k, v in o.items()}
        if isinstance(o, (list, tuple)):
            return [clean(v) for v in o]
        if isinstance(o, float) and (math.isinf(o) or math.isnan(o)):
            return 'inf' if math.isinf(o) else 'nan'
        return o

    return json.dumps(clean(obj), ensure_ascii=False, indent=1, default=conv)


def write(name: str, text: str):
    os.makedirs(RES, exist_ok=True)
    with open(os.path.join(RES, name), 'w', encoding='utf-8', newline='\n') as f:
        f.write(text)


# ── 입력 ─────────────────────────────────────────────────────────────────
def build_inputs(cur) -> dict:
    case = D.dart_case()
    cal = D.load_calendar(cur)
    snap_days = D.load_snapshot_days(cur)
    gs, ge = C.largest_gap(D.naver_gap(cur))
    a1_end = C.a1_last_clean(snap_days, gs, ge)
    ledger = D.load_ledger(cur, D.W1)
    news_rows = D.load_news_rows(cur, case)
    v1, v3, raw = C.news_counts(news_rows)
    bc1, bc3, bcr = C.by_code(v1), C.by_code(v3), C.by_code(raw)
    n3, b60, s1 = C.features(ledger, bc1)
    n3v3, b60v3, s1v3 = C.features(ledger, bc3)
    n3r, b60r, s1r = C.features(ledger, bcr)
    union_days = sorted(d for d in snap_days if D.W0 <= d <= D.W1)
    upos = {d: k for k, d in enumerate(union_days)}
    strat = np.array([r[0] for r in ledger])
    dates = [r[1] for r in ledger]
    codes = [r[2] for r in ledger]
    day_idx = np.array([upos[d] for d in dates])
    first = C.episodes(strat, codes, day_idx)
    code_list = sorted(set(codes))
    cpos = {c: k for k, c in enumerate(code_list)}
    code_id = np.array([cpos[c] for c in codes], dtype=np.int64)
    shas = dict(calendar=D.sha256_bytes(D.calendar_bytes(cal)), ledger=D.sha256_bytes(D.ledger_bytes(ledger)),
                news_v1=D.sha256_bytes(D.news_bytes(v1)))
    return dict(case=case, cal=cal, cal_i={d: k for k, d in enumerate(cal)}, snap_days=snap_days, gap=(gs, ge),
                a1_end=a1_end, ledger=ledger, v1=v1, bc1=bc1, n3=n3, b60=b60, s1=s1, s1v3=s1v3,
                n3v3=n3v3, b60v3=b60v3, n3r=n3r, b60r=b60r, s1r=s1r, union_days=union_days, strat=strat,
                dates=dates, codes=codes, day_idx=day_idx, first=first, code_list=code_list, code_id=code_id,
                shas=shas)


# ── 1부 · 게이트 ─────────────────────────────────────────────────────────
def gate_compute(inp: dict, db_extra: dict) -> dict:
    strat, s1, dates = inp['strat'], inp['s1'], inp['dates']
    res = dict(a1=dict(gap_start=inp['gap'][0], gap_end=inp['gap'][1], last_clean_scan_date=inp['a1_end'],
                       matches_1119=inp['a1_end'] == D.W1))
    g1 = {}
    ok_all, tot_t = True, 0
    for s in range(3):
        m = strat == s
        n, t = int(m.sum()), int((m & s1).sum())
        c = t / n if n else 0.0
        g1[C.SHORT[s]] = dict(n=n, true=t, c=c, g1a=c >= 0.10, g1b=t >= 30)
        ok_all &= (c >= 0.10 and t >= 30)
        tot_t += t
    g1['pool'] = dict(true=tot_t, n=len(s1), g1b_pool=tot_t >= 100)
    g1['pass'] = bool(ok_all and tot_t >= 100)
    res['g1_v1'] = g1
    res['g1_v3_print'] = {C.SHORT[s]: dict(n=int((strat == s).sum()), true=int(((strat == s) & inp['s1v3']).sum()))
                          for s in range(3)}
    for name, flag in (('v1', s1), ('v3_print', inp['s1v3'])):
        tab = C.monthly_table(strat, dates, flag)
        gg = {}
        for key in (0, 1, 2, 'pool'):
            lab = C.SHORT[key] if key != 'pool' else 'pool'
            gg[lab] = dict(months={m: dict(n=v[0], true=v[1]) for m, v in tab[key].items()}, **C.g2_g3(tab[key]))
        gg['g2_flag_any'] = bool(any(gg[k]['g2_flag'] for k in ('ma20', 'daytrading', 'minervini', 'pool')))
        gg['g3_flag_any'] = bool(any(gg[k]['g3_flag'] for k in ('ma20', 'daytrading', 'minervini', 'pool')))
        res[f'g2g3_{name}'] = gg
    # G5
    g5 = {}
    for s in range(3):
        m = np.where(strat == s)[0]
        cs = {inp['codes'][i] for i in m}
        never = [c for c in cs if not inp['bc1'].get(c)]
        g5[C.SHORT[s]] = dict(stocks=len(cs), stocks_never_news=len(never),
                              cand_zero_n3_b60=int(sum(1 for i in m if inp['n3'][i] + inp['b60'][i] == 0)),
                              cand_b60_zero=int(sum(1 for i in m if inp['b60'][i] == 0)), cand=len(m))
    g5['dart_rows'] = db_extra['dart_rows']
    g5['dart_unlinked'] = db_extra['dart_unlinked']
    res['g5'] = g5
    res['g6'] = dict(dart_linked_exR4=db_extra['dart_linked_exR4'], dart_amend=db_extra['dart_amend'],
                     sum_n3_b60_before=int((inp['n3r'] + inp['b60r']).sum()),
                     sum_n3_b60_after=int((inp['n3'] + inp['b60']).sum()),
                     s1_true_before=int(inp['s1r'].sum()), s1_true_after=int(s1.sum()))
    res['g7'] = '해당 없음(피처 3 연기)'
    # (반증-K)
    rk = {}
    for s in range(3):
        perday = Counter(d for d, ss in zip(dates, strat) if ss == s)
        r = C.refute_k(perday, inp['union_days'], s)
        days_nz = [d for d in inp['union_days'] if perday.get(d, 0) > 0]
        r['print_N0_excluded_bytime_N'] = C.refute_k(perday, days_nz, s)['bytime_N'] if days_nz else None
        if s == 2:
            for lab, a, b in (('TT_before_0825', D.W0, dt.date(2026, 8, 24)), ('TT_after_0825', dt.date(2026, 8, 25), D.W1),
                              ('text_before_0922', D.W0, dt.date(2026, 9, 21)), ('text_after_0922', dt.date(2026, 9, 22), D.W1)):
                dd = [d for d in inp['union_days'] if a <= d <= b]
                r[f'print_{lab}_bytime_N'] = C.refute_k(perday, dd, s)['bytime_N']
        r['N_median'] = float(np.median([perday.get(d, 0) for d in inp['union_days']]))
        rk[C.SHORT[s]] = r
    res['refute_k'] = rk
    # 에피소드 · K2 쓸 첫 행(제외 전)
    kept_all = np.ones(len(s1), dtype=bool)
    rows = C.k2_rows(inp['first'], kept_all, s1, strat, dates)
    ep = {}
    for s in range(3):
        m = strat == s
        r = rows[strat[rows] == s]
        ep[C.SHORT[s]] = dict(episodes=int((inp['first'] & m).sum()), first_true=int((inp['first'] & m & s1).sum()),
                              usable_true=int(s1[r].sum()), usable_false=int(len(r) - s1[r].sum()),
                              usable_days=len({dates[i] for i in r}))
    res['episodes_pre_exclusion'] = ep
    res['union_days'] = len(inp['union_days'])
    return res


def gate_md(res: dict, meta: dict) -> str:
    L = ['# NW1 1부 게이트(수익 0) — ' + meta['run_at'], '',
         f"- 규범: 동결 `5ea3a72` + 개정문 `{meta['amendment']}` · 러너 HEAD `{meta['head']}` · numpy {meta['versions']['numpy']} · Python {meta['versions']['python']}",
         f"- 뉴스 자름 created_at < {D.CUTOFF} · dart_cls sha256 `{D.DART_CLS_SHA}`(일치)",
         '- 입력 sha256: ' + ' · '.join(f'{k} `{v}`' for k, v in meta['input_sha256'].items()),
         f"- DB 지문: {meta['fingerprint']}", '']
    a1 = res['a1']
    L += ['## A1 끝 날짜 재계산',
          f"- 네이버 최대 공백 = {a1['gap_start']} → {a1['gap_end']} · 공백과 창이 겹치지 않는 마지막 scan_date = **{a1['last_clean_scan_date']}** · 11-19 와 같음 = **{a1['matches_1119']}**", '']
    g1 = res['g1_v1']
    L += ['## G1(v1 · 06-05~11-19 · 순위≤20)', '| 전략 | 후보-일 | S1 TRUE | c | G1-a | G1-b |', '|---|---:|---:|---:|---|---|']
    for k in ('ma20', 'daytrading', 'minervini'):
        v = g1[k]
        L.append(f"| {k} | {v['n']} | {v['true']} | {100 * v['c']:.2f}% | {'통과' if v['g1a'] else '미달'} | {'통과' if v['g1b'] else '미달'} |")
    L += [f"- 풀링 TRUE {g1['pool']['true']} / {g1['pool']['n']} · **G1 = {'통과' if g1['pass'] else '미달'}**",
          '- 인쇄만 v3: ' + ' · '.join(f"{k} {v['true']}/{v['n']}" for k, v in res['g1_v3_print'].items()), '']
    for name in ('v1', 'v3_print'):
        gg = res[f'g2g3_{name}']
        L += [f'## G2·G3({name} · 달 = scan_date 달력월 · 부분월 포함)', '| 키 | 달별 TRUE/후보-일 | G2 원시 | G2 정규화 | G3 |', '|---|---|---:|---:|---:|']
        for k in ('ma20', 'daytrading', 'minervini', 'pool'):
            v = gg[k]
            mm = ' · '.join(f"{m[5:]} {x['true']}/{x['n']}" for m, x in v['months'].items())
            g3 = '∞' if v['g3'] == math.inf else f"{v['g3']:.2f}"
            L.append(f"| {k} | {mm} | {100 * v['g2_raw']:.1f}% | {100 * v['g2_norm']:.1f}% | {g3} |")
        L += [f"- G2 병기 = {gg['g2_flag_any']} · **G3 병기 = {gg['g3_flag_any']}**(넷 중 하나라도 > 3.0 · L1·L2 모든 라벨)", '']
    g5, g6 = res['g5'], res['g6']
    L += ['## G5 · G6(인쇄)']
    for k in ('ma20', 'daytrading', 'minervini'):
        v = g5[k]
        L.append(f"- {k}: 고유 종목 {v['stocks']} 중 뉴스 0 = {v['stocks_never_news']} · 후보-일 {v['cand']} 중 n3+b60=0 {v['cand_zero_n3_b60']} · b60=0 {v['cand_b60_zero']}")
    L += [f"- dart 행(04-03~11-18) {g5['dart_rows']} 중 종목 미연결 {g5['dart_unlinked']}",
          f"- G6: dart 연결(R4 제외) {g6['dart_linked_exR4']} 중 정정본 {g6['dart_amend']} · 후보-일 n3+b60 합 {g6['sum_n3_b60_before']} → {g6['sum_n3_b60_after']} · S1 TRUE {g6['s1_true_before']} → {g6['s1_true_after']}",
          f"- G7: {res['g7']}", '']
    L += ['## (반증-K)(판정 판본 넷 · N=0 날 포함 · 합집합 달력 ' + str(res['union_days']) + '일)',
          '| 전략 | K정본·N | K정본·N_eff | K시점별·N | K시점별·N_eff | 하나라도 >50% | N 중앙값 |', '|---|---:|---:|---:|---:|---|---:|']
    for k in ('ma20', 'daytrading', 'minervini'):
        v = res['refute_k'][k]
        L.append(f"| {k} | {100 * v['canon_N']:.1f}% | {100 * v['canon_Neff']:.1f}% | {100 * v['bytime_N']:.1f}% | {100 * v['bytime_Neff']:.1f}% | {v['flag']} | {v['N_median']} |")
    mv = res['refute_k']['minervini']
    L += [f"- 인쇄만: minervini TT 전/후(08-25) {100 * mv['print_TT_before_0825_bytime_N']:.1f}% / {100 * mv['print_TT_after_0825_bytime_N']:.1f}% · 문면 09-22 전/후 {100 * mv['print_text_before_0922_bytime_N']:.1f}% / {100 * mv['print_text_after_0922_bytime_N']:.1f}% · N=0 날 뺀 판(K시점별·N) " +
          ' · '.join(f"{k} {100 * res['refute_k'][k]['print_N0_excluded_bytime_N']:.1f}%" for k in ('ma20', 'daytrading', 'minervini')), '']
    L += ['## 에피소드 · K2 쓸 첫 행(제외 «전» · 수익 0)']
    for k, v in res['episodes_pre_exclusion'].items():
        L.append(f"- {k}: 에피소드 {v['episodes']} · 첫 행 TRUE {v['first_true']} · 쓸 첫 행 TRUE/FALSE {v['usable_true']}/{v['usable_false']} · 쓸 날 {v['usable_days']}")
    L += ['', '🔴 수익·가격 값 조회 0(daily_prices 는 KOSPI 날짜·max(date) 만) · 점수 열 0.']
    return '\n'.join(L) + '\n'


def stage_gate(args):
    if os.path.exists(os.path.join(RES, GATE_JSON)) and not args.rerun_reason:
        raise SystemExit('게이트 산출이 이미 있다 — 멈춤(다시 돌리려면 --rerun-reason)')
    conn = D.connect()
    cur = conn.cursor()
    inp = build_inputs(cur)
    if not inp['a1_end'] == D.W1:
        raise SystemExit(f"A1 재계산 끝 날짜 {inp['a1_end']} ≠ 2026-11-19 — 멈춤")
    res = gate_compute(inp, D.g5_g6_db(cur, inp['case']))
    meta = dict(run_at=dt.datetime.now().isoformat(timespec='seconds'), head=git('rev-parse', 'HEAD'),
                amendment='docs/prereg_2026-09-14_news_disclosure_surge_amendment_2026-12-19.md',
                versions=versions(), cutoff=D.CUTOFF, dart_cls_sha256=D.DART_CLS_SHA, input_sha256=inp['shas'],
                fingerprint=D.fingerprint(cur), rerun_reason=args.rerun_reason)
    write(GATE_JSON, jdump(dict(meta=meta, result=res)))
    write(GATE_MD, gate_md(res, meta))
    return res


# ── 2a · 2b 공통 ─────────────────────────────────────────────────────────
def gate_from_commit(sha: str) -> dict:
    git('cat-file', '-e', f'{sha}^{{commit}}')
    return json.loads(git('show', f'{sha}:{REL}/{GATE_JSON}'))


def verify_inputs(inp: dict, gate: dict):
    """입력 sha256 · A1 · 판을 1부와 대조. 하나라도 다르면 멈춤(Y 를 읽기 «전»)."""
    exp = gate['meta']['input_sha256']
    bad = {k: (inp['shas'][k], exp.get(k)) for k in inp['shas'] if inp['shas'][k] != exp.get(k)}
    if bad:
        raise SystemExit(f'입력 sha256 불일치 — 멈춤: {bad}')
    if str(inp['a1_end']) != str(gate['result']['a1']['last_clean_scan_date']) or inp['a1_end'] != D.W1:
        raise SystemExit('A1 불일치 — 멈춤')
    if gate['meta']['versions'] != versions():
        raise SystemExit(f"판 불일치(1부 {gate['meta']['versions']} vs 지금 {versions()}) — 멈춤")


def needed_pairs(inp: dict):
    cal, cal_i = inp['cal'], inp['cal_i']
    pairs = set()
    for d, c in zip(inp['dates'], inp['codes']):
        i = cal_i[d]
        for k in range(-6, 7):
            if 0 <= i + k < len(cal):
                pairs.add((c, cal[i + k]))
    return sorted(pairs)


def exclusions(inp: dict, price) -> dict:
    """§2-3 — 행마다 y · 규칙 · prior5 · 깃발 봉 · 거래량 0."""
    out = [C.y_and_exclusion(d, c, inp['cal'], inp['cal_i'], price) for d, c in zip(inp['dates'], inp['codes'])]
    rule = np.array([r['rule'] for r in out])
    y = np.array([r['y'] if r['y'] is not None else np.nan for r in out])
    prior = np.array([r['prior5'] if r['prior5'] is not None else np.nan for r in out])
    return dict(rows=out, rule=rule, kept=rule == 0, y=y, prior=prior,
                zero_vol=np.array([r['zero_vol'] for r in out]))


def k_sm(inp: dict, kept: np.ndarray):
    out = Counter()
    for i in np.where(kept & inp['s1'])[0]:
        out[(int(inp['strat'][i]), C.month_key(inp['dates'][i]))] += 1
    return dict(out)


def sub(inp: dict, mask: np.ndarray):
    idx = np.where(mask)[0]
    return idx, inp['strat'][idx], [inp['dates'][i] for i in idx], [inp['codes'][i] for i in idx]


def c2_run(inp: dict, ex: dict, r: np.ndarray, n_fake: int = None) -> dict:
    """§3-C2 — 가짜 이진 특징 3종 × n_fake(기본 100). S1 의 Δ 는 만들지 않는다(가짜만)."""
    n_fake = n_fake or C.N_FAKE
    kept = ex['kept']
    order = sorted(np.where(kept)[0], key=lambda i: (int(inp['strat'][i]), inp['dates'][i], inp['codes'][i]))
    order = np.array(order, dtype=np.int64)
    st_o = inp['strat'][order]
    d_o = [inp['dates'][i] for i in order]
    c_o = [inp['codes'][i] for i in order]
    y_o = ex['y'][order]
    ksm = k_sm(inp, kept)
    codes_sorted = sorted(set(c_o))
    out = {}
    for kind in C.C2_KINDS:
        rej10 = rej05 = nan_n = r_rej10 = 0
        for i in range(1, n_fake + 1):
            sc = C.fake_scores(kind, i, codes_sorted, inp['union_days'], c_o, d_o)
            lab_o = C.topk_label(sc, st_o, d_o, c_o, ksm)
            lab = np.zeros(len(inp['s1']), dtype=bool)
            lab[order] = lab_o
            rows = C.k2_rows(inp['first'], kept, lab, inp['strat'], inp['dates'])
            fit = C.k2_fit(rows, lab, ex['y'], inp['strat'], inp['dates'], inp['code_id'], len(inp['code_list']))
            p = fit['p']
            if not (isinstance(p, float) and p == p):
                nan_n += 1
            else:
                rej10 += int(p < C.C2_ALPHA)
                rej05 += int(p < 0.05)
            _, _, dpool = C.delta_by_strategy(y_o, lab_o, st_o)
            r_rej10 += int(C.r_test(dpool, r)['count'] <= 9)
        out[kind] = dict(k2_rej10=rej10 / n_fake, k2_rej05=rej05 / n_fake, k2_nan=nan_n, r_rej10_print=r_rej10 / n_fake)
    rates = {k: out[k]['k2_rej10'] for k in C.C2_KINDS}
    return dict(per_kind=out, passed=C.c2_gate(rates))


def compute_2a(inp: dict, price, jm, ce, with_c2: bool = True) -> dict:
    """2a 계산 — S1 의 Δ_s·Δ_obs·Δ_K2·Σψ_g·Σẍÿ 를 만들지 않는다(개정문 ⑬)."""
    ex = exclusions(inp, price)
    s1, strat = inp['s1'], inp['strat']
    kept = ex['kept']
    per = {}
    stop = []
    for s in range(3):
        m = strat == s
        n = int(m.sum())
        cnt = Counter(int(x) for x in ex['rule'][m])
        excl = n - cnt.get(0, 0)
        t_kept = int((m & kept & s1).sum())
        per[C.SHORT[s]] = dict(cand=n, excluded=excl, share=excl / n if n else 0.0,
                               by_rule={k: cnt.get(k, 0) for k in (1, 2, 3, 4)}, true_kept=t_kept,
                               zero_vol_true=int((m & kept & s1 & ex['zero_vol']).sum()),
                               zero_vol_false=int((m & kept & ~s1 & ex['zero_vol']).sum()))
        if excl / n > 0.05:
            stop.append(f'제외 5% 초과({C.SHORT[s]} {excl}/{n})')
        if t_kept < 10:
            stop.append(f'TRUE < 10({C.SHORT[s]} {t_kept})')
    jm_dates, ce_dates = defaultdict(list), defaultdict(list)
    for c, d in jm:
        jm_dates[c].append(d)
    for c, d in ce:
        ce_dates[c].append(d)
    listing = []
    for i, r in enumerate(ex['rows']):
        if r['rule'] == 0:
            continue
        reason = ''
        if r['rule'] == 4:
            reason = C.a9_reason(inp['codes'][i], inp['dates'][i], r['flag_t'], inp['cal'], inp['cal_i'], price,
                                 jm_dates, ce_dates)
        listing.append(dict(strategy=C.SHORT[int(strat[i])], stock_code=inp['codes'][i], scan_date=inp['dates'][i],
                            s1=bool(s1[i]), rule=int(r['rule']), a9_reason=reason))
    yk = ex['y'][kept]
    sigma = float(np.std(yk, ddof=1))
    n1, n0 = int((kept & s1).sum()), int((kept & ~s1).sum())
    rows = C.k2_rows(inp['first'], kept, s1, strat, inp['dates'])
    se0 = C.k2_se0(rows, s1, ex['y'], strat, inp['dates'], inp['code_id'], len(inp['code_list']))
    md = C.mde(se0, sigma, n1, n0)
    idx, st_k, d_k, c_k = sub(inp, kept)
    r, r_s = C.r_null(ex['y'][idx], s1[idx], st_k, d_k, c_k)
    c2 = c2_run(inp, ex, r) if with_c2 else None
    return dict(ex=ex, per_strategy=per, stop=stop, listing=listing, sigma=sigma, n1=n1, n0=n0, se0=se0, mde=md,
                r=r, r_s=r_s, c2=c2)


def rnull_bytes(r: np.ndarray, r_s: np.ndarray) -> bytes:
    lines = ['i,R_pool,R_ma20,R_daytrading,R_minervini\n']
    for i in range(len(r)):
        lines.append(f'{i},{repr(float(r[i]))},' + ','.join(repr(float(x)) for x in r_s[i]) + '\n')
    return ''.join(lines).encode('utf-8')


def parse_rnull(b: bytes):
    rows = [ln.split(',') for ln in b.decode('utf-8').splitlines()[1:]]
    r = np.array([float(x[1]) for x in rows])
    r_s = np.array([[float(v) for v in x[2:5]] for x in rows])
    return r, r_s


def stage_2a(args):
    if not args.gate_commit:
        raise SystemExit('2a 는 --gate-commit 이 필요하다')
    if prior_events('2a', 'y_read') and not args.rerun_reason:
        raise SystemExit('2a 가 이미 Y 를 읽었다 — 멈춤(§4-2 재시작 조건이면 --rerun-reason)')
    gate = gate_from_commit(args.gate_commit)
    conn = D.connect()
    cur = conn.cursor()
    inp = build_inputs(cur)
    verify_inputs(inp, gate)
    if not gate['result']['g1_v1']['pass']:
        raise SystemExit('G1 미달 — (바-N) · Y 를 열지 않는다')
    unlock = D.PriceUnlock(args.gate_commit, inputs_verified=True)
    pairs = needed_pairs(inp)
    log_event('2a', 'y_read', pairs=len(pairs))
    price = D.fetch_price_slice(cur, pairs, unlock)
    pb = D.price_bytes(price)
    write(PRICE_CSV, pb.decode('utf-8'))
    jm = [(c, d) for c, d, j in D.load_dart_d1(cur, inp['case'], D.NEWS_D0, dt.date(2026, 11, 30)) if j]
    ce = D.load_corp_events(cur, D.W0, dt.date(2026, 11, 30))
    out = compute_2a(inp, price, jm, ce)
    rb = rnull_bytes(out['r'], out['r_s'])
    write(RNULL_CSV, rb.decode('utf-8'))
    a2 = dict(meta=dict(run_at=dt.datetime.now().isoformat(timespec='seconds'), head=git('rev-parse', 'HEAD'),
                        gate_commit=args.gate_commit, versions=versions(), input_sha256=inp['shas'],
                        price_slice_sha256=D.sha256_bytes(pb), r_null_sha256=D.sha256_bytes(rb),
                        rerun_reason=args.rerun_reason),
              per_strategy=out['per_strategy'], stop=out['stop'], listing=out['listing'], sigma=out['sigma'],
              n1=out['n1'], n0=out['n0'], se0=out['se0'], mde=out['mde'], c2=out['c2'])
    write(A2_JSON, jdump(a2))
    write(A2_MD, a2_md(a2))
    return a2


def a2_md(a2: dict) -> str:
    L = ['# NW1 2a(가격 조각 · 제외 · σ · MDE · R_i · C2 · 실패 조건) — ' + a2['meta']['run_at'], '',
         f"- 1부 커밋 `{a2['meta']['gate_commit']}` · 가격 조각 sha256 `{a2['meta']['price_slice_sha256']}` · R_i sha256 `{a2['meta']['r_null_sha256']}`",
         '- 🔴 S1 의 Δ_s·Δ_obs·Δ_K2·Σψ_g 는 계산하지 않았다(개정문 ⑬).', '', '## 제외(§2-3)',
         '| 전략 | 후보-일 | 제외 | 비율 | 봉 결측 | G4a | G4b | A9 | 유지 TRUE | 거래량 0(TRUE/FALSE) |', '|---|---:|---:|---:|---:|---:|---:|---:|---:|---|']
    for k, v in a2['per_strategy'].items():
        b = v['by_rule']
        L.append(f"| {k} | {v['cand']} | {v['excluded']} | {100 * v['share']:.2f}% | {b[1]} | {b[2]} | {b[3]} | {b[4]} | {v['true_kept']} | {v['zero_vol_true']}/{v['zero_vol_false']} |")
    L += ['', '### 제외 행 전부', '| 전략 | 종목 | scan_date | S1 | 규칙 | A9 까닭 |', '|---|---|---|---|---:|---|']
    for r in a2['listing']:
        L.append(f"| {r['strategy']} | {r['stock_code']} | {r['scan_date']} | {'TRUE' if r['s1'] else 'FALSE'} | {r['rule']} | {r['a9_reason']} |")
    md = a2['mde']
    L += ['', '## σ · MDE(§2-7)', f"- σ = {a2['sigma']:.4f}%p · n1/n0 = {a2['n1']}/{a2['n0']} · SE0_K2 = {a2['se0']}",
          f"- MDE_K2 = {md['mde_k2']} · MDE_iid = {md['mde_iid']:.4f} · **MDE = {md['mde']:.4f}%p** (ε 0.5)"]
    if a2['c2']:
        L += ['', '## C2 관문(가짜 이진 특징 3종 × 100 · K2 p<0.10 거부율 · 띠 0.04~0.16)']
        for k, v in a2['c2']['per_kind'].items():
            L.append(f"- 종류 {k}: K2 거부율 {v['k2_rej10']:.2f}(p<0.05 {v['k2_rej05']:.2f} · p 없음 {v['k2_nan']}) · 인쇄만 R 거부율 {v['r_rej10_print']:.2f}")
        L.append(f"- **C2 = {'통과' if a2['c2']['passed'] else '실패 → 라벨 상한 「모른다(도구)」'}**")
    L += ['', '## 실패 조건(§4-2)', '- ' + ('없음 → 2b 진행 가능' if not a2['stop'] else '🔴 걸림: ' + ' · '.join(a2['stop']) + ' → 2b 를 돌리지 않고 「모른다(실패 조건)」로 닫는다')]
    return '\n'.join(L) + '\n'


def compute_2b(inp: dict, price, a2: dict, r: np.ndarray, d1_rows, gate: dict,
               with_c1: bool = True, with_c3: bool = True) -> dict:
    ex = exclusions(inp, price)
    s1, strat, dates = inp['s1'], inp['strat'], inp['dates']
    kept = ex['kept']
    listing_now = [(C.SHORT[int(strat[i])], inp['codes'][i], str(dates[i]), int(ex['rule'][i]))
                   for i in range(len(s1)) if ex['rule'][i] != 0]
    listing_2a = [(x['strategy'], x['stock_code'], str(x['scan_date']), int(x['rule'])) for x in a2['listing']]
    if listing_now != listing_2a:
        raise SystemExit('제외 목록이 2a 와 다르다 — 멈춤')
    idx = np.where(kept)[0]
    y_k, l_k, s_k = ex['y'][idx], s1[idx], strat[idx]
    ds, ns, dobs = C.delta_by_strategy(y_k, l_k, s_k)
    rt = C.r_test(dobs, r)
    rows = C.k2_rows(inp['first'], kept, s1, strat, dates)
    fit = C.k2_fit(rows, s1, ex['y'], strat, dates, inp['code_id'], len(inp['code_list']))
    k2_ok = C.k2_pass(fit, dobs, rt['rbar'])
    g = gate['result']['g2g3_v1']
    res = dict(delta_s={C.SHORT[s]: v for s, v in ds.items()}, n_s={C.SHORT[s]: v for s, v in ns.items()},
               delta_obs=dobs, r=rt, k2=fit, k2_pass=k2_ok, mde=a2['mde'])
    c1 = None
    if with_c1:
        d1_set = defaultdict(list)
        for c, d, _ in d1_rows:
            d1_set[c].append(d)
        has_d1 = np.array([any(d - dt.timedelta(days=3) <= x <= d - dt.timedelta(days=1) for x in d1_set.get(c, ()))
                           for d, c in zip(dates, inp['codes'])])
        m1 = kept & ~has_d1
        _, _, v_d1 = C.delta_by_strategy(ex['y'][m1], s1[m1], strat[m1])
        m2 = (ex['rule'] == 0) | (ex['rule'] == 4)
        _, _, v_na9 = C.delta_by_strategy(ex['y'][m2], s1[m2], strat[m2])
        c1 = dict(delta_d1=v_d1, removed_d1=int((kept & has_d1).sum()), delta_noA9=v_na9,
                  added_noA9=int((ex['rule'] == 4).sum()), passed=C.c1_check(dobs, {'d1': v_d1, 'noA9': v_na9}))
    c2_pass = a2['c2']['passed'] if a2.get('c2') else None
    lab = C.decide_label(gate['result']['g1_v1']['pass'], dobs, rt['rbar'], rt['passed'], k2_ok,
                         g['g2_flag_any'], g['g3_flag_any'], a2['mde']['mde'],
                         c1_pass=None if c1 is None else c1['passed'], c2_pass=c2_pass)
    res.update(c1=c1, label=lab, l2_open=lab['label'] == '가-N')
    # 인쇄만
    sd = {s: float(np.std(y_k[s_k == s], ddof=1)) for s in ds}
    res['std_delta_print'] = sum(ns[s] * ds[s] / sd[s] for s in ds) / sum(ns.values())
    res['mde_fit_print'] = C.Z_MDE * fit['se'] if fit['se'] else None
    p = {}
    if 1 in ds:
        p['P2_daytrading'] = '맞음' if ds[1] <= -C.EPS else ('반증' if ds[1] >= C.EPS else '어느 쪽도 아님')
    if 2 in ds:
        p['P3_minervini'] = '맞음' if abs(ds[2]) < C.EPS else '반증'
    for s in (1, 2):
        if s in ds:
            m = kept & (strat == s)
            rr = C.p5_ratio(ex['y'][m], s1[m], ex['prior'][m], ds[s])
            p[f'P5_{C.SHORT[s]}_ratio'] = rr
            p[f'P5_{C.SHORT[s]}'] = None if rr is None else ('맞음' if rr < 0.5 else ('반증' if rr >= 0.8 else '어느 쪽도 아님'))
    res['predictions_print'] = p
    if with_c3:
        seg = {}
        for lab_s, f in (('le_0903', lambda d: d <= C.C3_CUT), ('0904_1119', lambda d: d > C.C3_CUT)):
            m = kept & np.array([f(d) for d in dates])
            dss, nss, dp = C.delta_by_strategy(ex['y'][m], s1[m], strat[m])
            seg[lab_s] = dict(delta_obs=dp, delta_s={C.SHORT[s]: v for s, v in dss.items()})
        res['c3'] = seg
    return res


def stage_2b(args):
    if not (args.gate_commit and args.a2_commit):
        raise SystemExit('2b 는 --gate-commit 과 --a2-commit 이 필요하다')
    if prior_events('2b', 'y_read') and not args.rerun_reason:
        raise SystemExit('2b 가 이미 돌았다 — 멈춤(§4-4 버그 재실행이면 --rerun-reason)')
    gate = gate_from_commit(args.gate_commit)
    git('merge-base', '--is-ancestor', args.gate_commit, args.a2_commit)
    a2 = json.loads(git('show', f'{args.a2_commit}:{REL}/{A2_JSON}'))
    if a2['meta']['gate_commit'] != args.gate_commit:
        raise SystemExit('2a 의 1부 커밋이 다르다 — 멈춤')
    if a2['stop']:
        raise SystemExit(f"2a 실패 조건이 걸려 있다 — 2b 금지: {a2['stop']}")
    pb = git_bytes(args.a2_commit, f'{REL}/{PRICE_CSV}')
    rb = git_bytes(args.a2_commit, f'{REL}/{RNULL_CSV}')
    if D.sha256_bytes(pb) != a2['meta']['price_slice_sha256'] or D.sha256_bytes(rb) != a2['meta']['r_null_sha256']:
        raise SystemExit('가격 조각·R_i sha256 불일치 — 멈춤')
    conn = D.connect()
    cur = conn.cursor()
    inp = build_inputs(cur)
    verify_inputs(inp, gate)
    if a2['meta']['versions'] != versions():
        raise SystemExit('2a 와 판이 다르다 — 멈춤')
    log_event('2b', 'y_read')
    price = D.parse_price_bytes(pb)
    r, _ = parse_rnull(rb)
    d1_rows = D.load_dart_d1(cur, inp['case'], D.NEWS_D0, D.W1)
    res = compute_2b(inp, price, a2, r, d1_rows, gate)
    out = dict(meta=dict(run_at=dt.datetime.now().isoformat(timespec='seconds'), head=git('rev-parse', 'HEAD'),
                         gate_commit=args.gate_commit, a2_commit=args.a2_commit, versions=versions(),
                         rerun_reason=args.rerun_reason), result=res)
    write(B2_JSON, jdump(out))
    write(B2_MD, b2_md(out, gate))
    return out


def git_bytes(sha: str, path: str) -> bytes:
    return subprocess.run(['git', 'show', f'{sha}:{path}'], cwd=D.ROOT, capture_output=True, check=True).stdout


def b2_md(out: dict, gate: dict) -> str:
    r = out['result']
    lab = r['label']
    L = ['# NW1 2b 판정 — ' + out['meta']['run_at'], '', f"## 판정문 첫 줄: **{lab['first']}**", f"- 라벨 {lab['label']}(순서상 {lab['base']})", '',
         f"- Δ_obs = {r['delta_obs']:.4f}%p · R̄ = {r['r']['rbar']:.4f} · Δ_obs − R̄ = {r['delta_obs'] - r['r']['rbar']:.4f} · R 개수 {r['r']['count']} · p_R = {r['r']['p']:.4f} · R 통과 {r['r']['passed']}",
         f"- K2: Δ_K2 = {r['k2']['delta']:.4f} · SE = {r['k2']['se']} · p = {r['k2']['p']:.4f} · 포함 전략 {r['k2']['included']} · K2 통과 {r['k2_pass']}",
         f"- MDE = {r['mde']['mde']:.4f}%p(2a) · G3 병기 {gate['result']['g2g3_v1']['g3_flag_any']} · G2 병기 {gate['result']['g2g3_v1']['g2_flag_any']}",
         f"- C1: {r['c1']}", f"- L2 열림 = {r['l2_open']} · 전략별 Δ_s(점추정만 · 판정 아님): {r['delta_s']}",
         f"- 인쇄만: 표준화 Δ {r['std_delta_print']:.4f} · 적합 잔차 MDE {r['mde_fit_print']} · 예측 {r['predictions_print']} · C3 {r.get('c3')}"]
    return '\n'.join(L) + '\n'


# ── 합성 시험(가격 0) ───────────────────────────────────────────────────
def synth_y(inp: dict, seed: int, effect: float) -> np.ndarray:
    rng = np.random.default_rng([777, seed])
    cu = {c: v for c, v in zip(inp['code_list'], rng.standard_normal(len(inp['code_list'])) * 3.0)}
    du = {d: v for d, v in zip(inp['union_days'], rng.standard_normal(len(inp['union_days'])) * 3.0)}
    e = rng.standard_normal(len(inp['s1'])) * 9.0
    return np.array([cu[c] + du[d] for c, d in zip(inp['codes'], inp['dates'])]) + e + effect * inp['s1']


def synth_one(inp: dict, y: np.ndarray) -> dict:
    s1, strat, dates = inp['s1'], inp['strat'], inp['dates']
    ds, ns, dobs = C.delta_by_strategy(y, s1, strat)
    r, _ = C.r_null(y, s1, strat, dates, inp['codes'])
    rt = C.r_test(dobs, r)
    rows = C.k2_rows(inp['first'], np.ones(len(s1), dtype=bool), s1, strat, dates)
    fit = C.k2_fit(rows, s1, y, strat, dates, inp['code_id'], len(inp['code_list']))
    return dict(dobs=dobs, rbar=rt['rbar'], p_r=rt['p'], r_pass=rt['passed'], k2_delta=fit['delta'], p_k2=fit['p'],
                k2_pass=C.k2_pass(fit, dobs, rt['rbar']))


def stage_synth(args):
    conn = D.connect()
    cur = conn.cursor()
    inp = build_inputs(cur)
    L = ['# NW1 합성 시험(실제 원장·S1 + 시드 고정 가짜 Y · 가격 0) — ' + dt.datetime.now().isoformat(timespec='seconds'), '',
         '- 가짜 Y = 종목 효과 N(0,3²) + 날 효과 N(0,3²) + 잡음 N(0,9²) (+ 심은 효과 × S1) · 시드 `default_rng([777, seed])`',
         f"- 입력 sha256 {inp['shas']}", '']
    nulls = [synth_one(inp, synth_y(inp, sd, 0.0)) for sd in range(1, 41)]
    pk2 = np.array([x['p_k2'] for x in nulls])
    L += ['## 효과 0 판 40개',
          f"- R 통과(개수 0) {sum(x['r_pass'] for x in nulls)}/40 · p_R < 0.10 {sum(x['p_r'] < 0.10 for x in nulls)}/40",
          f"- K2 p<0.05 {int((pk2 < 0.05).sum())}/40 · p<0.10 {int((pk2 < 0.10).sum())}/40 · p 사분위 {np.round(np.quantile(pk2, [0.25, 0.5, 0.75]), 3).tolist()}",
          f"- R̄ 평균 {np.mean([x['rbar'] for x in nulls]):.3f} · Δ_obs 평균 {np.mean([x['dobs'] for x in nulls]):.3f}", '']
    planted = [synth_one(inp, synth_y(inp, 100 + sd, 1.5)) for sd in range(1, 6)]
    L += ['## +1.5%p 심은 판 5개']
    for x in planted:
        L.append(f"- Δ_obs {x['dobs']:.3f} · R̄ {x['rbar']:.3f} · p_R {x['p_r']:.4f} · Δ_K2 {x['k2_delta']:.3f} · p_K2 {x['p_k2']:.4f} · K2 통과 {x['k2_pass']}")
    # C2 를 효과 0 판 하나에 (가짜 30개씩 · 속도)
    y0 = synth_y(inp, 1, 0.0)
    ex = dict(kept=np.ones(len(inp['s1']), dtype=bool), y=y0)
    r0, _ = C.r_null(y0, inp['s1'], inp['strat'], inp['dates'], inp['codes'])
    c2 = c2_run(inp, ex, r0, n_fake=30)
    L += ['', '## C2(효과 0 판 1개 · 가짜 30개씩 · 인쇄)'] + [f'- 종류 {k}: {v}' for k, v in c2['per_kind'].items()]
    write('synth_2026-12-19.md', '\n'.join(L) + '\n')
    return nulls, planted, c2


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument('--stage', required=True, choices=['gate', 'synth', '2a', '2b'])
    ap.add_argument('--gate-commit')
    ap.add_argument('--a2-commit')
    ap.add_argument('--rerun-reason', help='개정문 §4-2·§4-4 재실행 사유(기록용)')
    args = ap.parse_args(argv)
    check_versions()
    log_event(args.stage, 'start', argv=sys.argv[1:], head=git('rev-parse', 'HEAD'), versions=versions())
    fn = dict(gate=stage_gate, synth=stage_synth, **{'2a': stage_2a, '2b': stage_2b})[args.stage]
    try:
        fn(args)
    except BaseException as e:   # 오류·멈춤도 1회로 센다(개정문 ⑬)
        log_event(args.stage, 'error', error=repr(e)[:500], tb=traceback.format_exc()[-1500:])
        raise
    log_event(args.stage, 'end')


if __name__ == '__main__':
    main()
