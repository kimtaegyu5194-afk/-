"""C2 ③ 보정 리허설 (PQ10 모선 + PQ3 자선): 맞바람 통과로 β, 제자리 투하로 하강풍 세기 k.

가짜 실측 기록을 '참값'(CdA·k)으로 만들고 field_analysis 의 맞춤 함수로 되찾는다.
잡음: 낙하시간 측정 σ_t(분리 감지·착지 시각), 바람 추정 오차, 착지 위치 측정 오차.

    python3 tools/downwash_rehearsal.py --reps 20 --jobs 4
"""
import argparse
import json
import math
import random
import statistics as st
import sys
from multiprocessing import Pool
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from field_analysis import fit_cda, fit_downwash_k          # noqa: E402
from ccrp.scenario import from_dict                          # noqa: E402
from ccrp.types import State, Vec3                           # noqa: E402

SCEN = str(Path(__file__).resolve().parents[1] / "field" / "scenario_pq3.json")
BASE = json.loads(Path(SCEN).read_text(encoding="utf-8"))


def fly(cda, k, pos, vel, wind):
    b = dict(BASE, payload=dict(BASE["payload"], cda=cda), downwash=dict(BASE["downwash"], strength=k),
             wind=[wind[0], wind[1], 0.0])
    s = from_dict(b)
    f = s.solver.integrator.integrate(State(0.0, Vec3(*pos), Vec3(*vel)), s.dynamics, s.target.surface, s.terrain)
    return f.end.time, f.end.position


def records(rng, cda_t, k_t, n_cal, n_hover, sig_t, sig_w, sig_x, h=10.0):
    rows = []
    for _ in range(n_cal):                       # 맞바람 통과: V_g 10 m/s, 바람 3~5 m/s 정면
        ws = rng.uniform(3, 5)
        w_true = (-ws, 0.0)
        w_est = (w_true[0] + rng.gauss(0, sig_w), rng.gauss(0, sig_w))
        t, p = fly(cda_t, k_t, (0, 0, h), (10.0, 0, 0), w_true)
        rows.append({"stage": "calibration", "release": {"time": 0.0, "position": [0, 0, h], "velocity": [10.0, 0, 0]},
                     "arrival": {"time": t, "position": [p.x + rng.gauss(0, sig_x), p.y + rng.gauss(0, sig_x), 0.0]},
                     "wind_estimate": list(w_est), "mass": 0.63})
    for _ in range(n_hover):                     # 제자리 투하: V = 0, 약한 바람 |w| ≤ 2
        a, m = rng.uniform(0, 2 * math.pi), rng.uniform(0, 2)
        w_true = (m * math.cos(a), m * math.sin(a))
        w_est = (w_true[0] + rng.gauss(0, sig_w), w_true[1] + rng.gauss(0, sig_w))
        t, p = fly(cda_t, k_t, (0, 0, h), (0, 0, 0), w_true)
        rows.append({"stage": "hover", "release": {"time": 0.0, "position": [0, 0, h], "velocity": [0, 0, 0]},
                     "arrival": {"time": t + rng.gauss(0, sig_t), "position": [p.x, p.y, 0.0]},
                     "wind_estimate": list(w_est), "mass": 0.63})
    return rows


def one(job):
    k_t, b_scale, n_h, rep, sig_t = job
    rng = random.Random(1000 * rep + int(100 * k_t) + int(10 * b_scale) + n_h)
    cda_t = BASE["payload"]["cda"] * b_scale
    rows = records(rng, cda_t, k_t, 12, n_h, sig_t, 0.2, 0.02)
    cal = [r for r in rows if r["stage"] == "calibration"]
    hov = [r for r in rows if r["stage"] == "hover"]
    cda_hat = fit_cda(cal, SCEN, iterations=28)[0]
    k_hat = fit_downwash_k(hov, SCEN, cda_hat, iterations=24, base=BASE)[0]
    k_nob = fit_downwash_k(hov, SCEN, BASE["payload"]["cda"], iterations=24, base=BASE)[0]   # β 보정 없이
    return {"k": k_t, "b": b_scale, "n": n_h, "sig_t": sig_t, "cda_err": cda_hat / cda_t - 1,
            "dk": k_hat - k_t, "dk_nob": k_nob - k_t}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--reps", type=int, default=20)
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--out")
    a = ap.parse_args()
    jobs = [(k, b, n, r, 0.02) for k in (0.3, 0.6, 1.0, 1.3) for b in (1.0, 1.3) for n in (5, 10) for r in range(a.reps)]
    jobs += [(1.0, 1.0, 10, r, 0.05) for r in range(a.reps)]          # 시각 측정이 거칠 때 (50 ms)
    with Pool(a.jobs) as p:
        res = []
        for i, x in enumerate(p.imap_unordered(one, jobs), 1):
            res.append(x)
            print(f"\r{i}/{len(jobs)}", end="", file=sys.stderr, flush=True)
    print(file=sys.stderr)
    if a.out:
        Path(a.out).write_text("\n".join(json.dumps(x) for x in res))
    rms = lambda v: math.sqrt(st.mean(x * x for x in v))                       # noqa: E731
    print("| 참 k | 참 β 배율 | 제자리 n | σ_t | β 오차 RMS | k 오차 평균 | k 오차 RMS | |Δk| ≤ 0.07 비율 | β 보정 없이 k 오차 평균 |")
    print("|---|---|---|---|---|---|---|---|---|")
    keys = sorted({(x["k"], x["b"], x["n"], x["sig_t"]) for x in res})
    for key in keys:
        S = [x for x in res if (x["k"], x["b"], x["n"], x["sig_t"]) == key]
        ok = sum(abs(x["dk"]) <= 0.07 for x in S)
        print(f"| {key[0]} | ×{key[1]} | {key[2]} | {1000 * key[3]:.0f} ms | {100 * rms([x['cda_err'] for x in S]):.1f}% | "
              f"{st.mean(x['dk'] for x in S):+.3f} | {rms([x['dk'] for x in S]):.3f} | {ok}/{len(S)} | "
              f"{st.mean(x['dk_nob'] for x in S):+.3f} |")


if __name__ == "__main__":
    main()
