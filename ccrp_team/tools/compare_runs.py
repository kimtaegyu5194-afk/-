"""두 캠페인 결과(rows.jsonl)를 같은 시행끼리 짝지어 비교한다.

사용 예:
  python3 tools/compare_runs.py runs/w0.2_off runs/w0.2_on
"""
import json
import math
import statistics as st
import sys
from pathlib import Path


def load(path):
    return [json.loads(line) for line in Path(path, "rows.jsonl").read_text().splitlines() if line.strip()]


def summary(rows, label):
    launched = [r for r in rows if r["launched"]]
    if not launched:
        print(f"{label:<10} 투하 0/{len(rows)}")
        return
    radii = sorted(r["truth"]["radius"] for r in launched)
    hits = sum(r["truth"]["hit"] for r in launched)
    strict = sum(abs(r["truth"]["e_along"]) <= 0.4 and abs(r["truth"]["e_across"]) <= 0.4 for r in launched)
    print(f"{label:<10} 투하 {len(launched)}/{len(rows)}  명중(반폭 0.5) {hits}  명중(반폭 0.4) {strict}  "
          f"중앙 r {radii[len(radii)//2]:.3f}  p95 r {radii[int(.95*(len(radii)-1))]:.3f}  최대 r {radii[-1]:.3f}  "
          f"|진행| 평균 {st.mean(abs(r['truth']['e_along']) for r in launched):.3f}  "
          f"|횡| 평균 {st.mean(abs(r['truth']['e_across']) for r in launched):.3f}")


def by_profile(rows, label):
    print(f"\n[{label}] 자세별")
    print("| 자세 | 투하 | 명중(0.5) | 중앙 r | 최대 r | 평균 t_f |")
    print("|---|---|---|---|---|---|")
    for p in ("straight", "diagonal", "turn", "climb", "pitch_up", "turn_climb"):
        g = [r for r in rows if r["profile"] == p]
        L = [r for r in g if r["launched"]]
        if not L:
            print(f"| {p} | 0/{len(g)} | – | – | – | – |")
            continue
        rad = sorted(r["truth"]["radius"] for r in L)
        print(f"| {p} | {len(L)}/{len(g)} | {sum(r['truth']['hit'] for r in L)} | {rad[len(rad)//2]:.3f} | "
              f"{rad[-1]:.3f} | {st.mean(r['t_fall'] for r in L):.2f} |")


def by_tfall(rows, label):
    print(f"\n[{label}] 낙하시간 구간별")
    for lo, hi in ((0, 2.5), (2.5, 3.5), (3.5, 4.5), (4.5, 9)):
        g = [r for r in rows if r["launched"] and lo <= r["t_fall"] < hi]
        if g:
            rad = sorted(r["truth"]["radius"] for r in g)
            print(f"  t_f {lo:.1f}~{hi:.1f} s: N={len(g):2d}  명중 {sum(r['truth']['hit'] for r in g)}/{len(g)}  "
                  f"중앙 r {rad[len(rad)//2]:.3f}  최대 r {rad[-1]:.3f}")


def paired(a, b):
    pairs = [(x, y) for x, y in zip(a, b) if x["launched"] and y["launched"]]
    if not pairs:
        return
    d = [y["truth"]["radius"] - x["truth"]["radius"] for x, y in pairs]
    better = sum(v < -0.01 for v in d)
    worse = sum(v > 0.01 for v in d)
    print(f"\n짝 비교 (두 실행 모두 투하한 {len(pairs)}회): 두 번째가 더 좋음 {better}, 더 나쁨 {worse}, "
          f"Δr 평균 {st.mean(d):+.3f} m, 중앙 {st.median(d):+.3f} m")


if __name__ == "__main__":
    runs = [(p, load(p)) for p in sys.argv[1:]]
    for path, rows in runs:
        summary(rows, Path(path).name)
    for path, rows in runs:
        by_profile(rows, Path(path).name)
        by_tfall(rows, Path(path).name)
    if len(runs) == 2:
        paired(runs[0][1], runs[1][1])
