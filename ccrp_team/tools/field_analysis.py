"""실기 투하 기록 분석 (C2 실측 계획).

입력: 투하 한 번당 한 줄짜리 JSONL. 필드는 docs/field_measurement_plan_c2.md §6 참고.

    python3 tools/field_analysis.py field/day1.jsonl [field/day2.jsonl ...] [--scenario s.json]

출력 (단계별):
  - 투하 기구 지연: 평균(보상값), σ_t와 95% 상한, 합격(σ_t 상한 ≤ 10 ms)
  - 바람 측정: 제자리 비행 추정값 − 기준 풍속계 편향(세기, 방향), σ_g 비교
  - β 보정: 기존 calibrate_drag(CdA)로 맞춘 값과 보유 데이터 수 (--scenario 필요)
  - 정확도: 진행·횡방향 오차 σ와 95% 상한(카이제곱), 박스·그물 성공과 Wilson 95% 하한
"""
import argparse
import json
import math
import statistics as st
import sys
from pathlib import Path
from statistics import NormalDist

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

BOX, NET, SIGMA_REQ, JITTER_REQ = 0.4, 0.5, 0.18, 0.010


def chi2q(p, df):
    """Wilson–Hilferty 근사 카이제곱 분위수."""
    z = NormalDist().inv_cdf(p)
    return df * (1 - 2 / (9 * df) + z * math.sqrt(2 / (9 * df))) ** 3


def sigma_bounds(values):
    n = len(values)
    if n < 3:
        return None
    s = st.stdev(values)
    return s, s * math.sqrt((n - 1) / chi2q(0.975, n - 1)), s * math.sqrt((n - 1) / chi2q(0.025, n - 1))


def wilson(k, n, z=1.96):
    if n == 0:
        return float("nan"), float("nan")
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return c - h, c + h


def errors(row):
    """착지점 오차를 진행방향(투하 순간 대지 속도 방향)과 횡방향으로 나눈다."""
    land, target = row["arrival"]["position"], row.get("target", [0.0, 0.0, 0.0])
    vx, vy = row["release"]["velocity"][:2]
    v = math.hypot(vx, vy)
    ux, uy = (vx / v, vy / v) if v > 0.3 else (1.0, 0.0)   # 제자리 투하는 동쪽 기준
    dx, dy = land[0] - target[0], land[1] - target[1]
    return dx * ux + dy * uy, -dx * uy + dy * ux


def report_delay(rows):
    d = [r["confirmed_at"] - r["actuated_at"] for r in rows if "confirmed_at" in r and "actuated_at" in r]
    print(f"\n[1] 투하 기구 지연 (n={len(d)})")
    if len(d) < 3:
        print("    자료 부족 (최소 3, 계획 50)")
        return
    b = sigma_bounds(d)
    ok = b[2] <= JITTER_REQ
    print(f"    평균 {1000 * st.mean(d):.1f} ms (mechanism_delay로 보상), σ_t {1000 * b[0]:.1f} ms "
          f"[95% {1000 * b[1]:.1f}, {1000 * b[2]:.1f}] → {'합격' if ok else '불합격'} (상한 ≤ {1000 * JITTER_REQ:.0f} ms)")


def report_wind(rows):
    W = [r for r in rows if r.get("wind_estimate") and r.get("wind_reference")]
    print(f"\n[2] 제자리 비행 바람 측정 vs 기준 풍속계 (n={len(W)})")
    if len(W) < 3:
        print("    자료 부족 (계획 15회 이상)")
        return
    ex = [r["wind_estimate"][0] - r["wind_reference"][0] for r in W]
    ey = [r["wind_estimate"][1] - r["wind_reference"][1] for r in W]
    vec = math.sqrt(st.mean(a * a + b * b for a, b in zip(ex, ey)))
    dm = [math.hypot(*r["wind_estimate"][:2]) - math.hypot(*r["wind_reference"][:2]) for r in W]
    dth = []
    for r in W:
        e, f = r["wind_estimate"][:2], r["wind_reference"][:2]
        if math.hypot(*f) >= 2.0:          # 약한 바람의 방향은 의미가 작다
            a = math.degrees(math.atan2(e[1], e[0]) - math.atan2(f[1], f[0]))
            dth.append((a + 180) % 360 - 180)
    print(f"    벡터 오차 RMS {vec:.2f} m/s | 세기 편향 {st.mean(dm):+.2f} m/s"
          + (f" | 방향(|w| ≥ 2 m/s, n={len(dth)}) 편향 {st.mean(dth):+.1f}°, σ {st.stdev(dth):.1f}°" if len(dth) >= 3 else ""))
    ok = vec <= 0.5 and abs(st.mean(dm)) <= 0.3 and (len(dth) < 3 or st.stdev(dth) <= 15)
    print(f"    합격 기준: 벡터 RMS ≤ 0.5 m/s, |세기 편향| ≤ 0.3 m/s, 방향 σ ≤ 15° → {'합격' if ok else '불합격'}")
    G = [(r["gust_estimate"], r["gust_reference"]) for r in W if "gust_estimate" in r and "gust_reference" in r]
    if len(G) >= 3:
        ratio = [g / h for g, h in G if h > 0]
        print(f"    σ_g 비율 (드론/풍속계) 평균 {st.mean(ratio):.2f} → A3 표의 σ_g 환산에 사용")


def fit_cda(R, scenario_path, wind_key="wind_estimate", lower=0.01, upper=0.12, iterations=40):
    """투하마다 그때 잰 바람을 넣고 CdA 하나를 맞춘다 (수평 착지 오차 제곱합 최소, 황금분할).

    팀 코드 calibrate_drag는 바람을 시나리오 값 하나로 고정하므로, 바람이 매번 다른 실측에는 이 함수를 쓴다.
    """
    from ccrp.scenario import from_dict
    from ccrp.types import State, Vec3
    base = json.loads(Path(scenario_path).read_text(encoding="utf-8"))

    def residuals(cda, rows):
        out = []
        for r in rows:
            b = dict(base, payload=dict(base["payload"], cda=cda, mass=r.get("mass", base["payload"]["mass"])))
            w = r.get(wind_key) or [0.0, 0.0]
            b["wind"] = [w[0], w[1], 0.0]
            s = from_dict(b)
            rel = r["release"]
            f = s.solver.integrator.integrate(State(rel["time"], Vec3.of(rel["position"]), Vec3.of(rel["velocity"])),
                                              s.dynamics, s.target.surface, s.terrain)
            if not f.reached:
                return None
            land = r["arrival"]["position"]
            out.append((f.end.position.x - land[0], f.end.position.y - land[1]))
        return out

    def loss(cda, rows):
        res = residuals(cda, rows)
        return float("inf") if res is None else st.mean(a * a + b * b for a, b in res)

    g = (math.sqrt(5) - 1) / 2
    lo, hi = lower, upper
    x1, x2 = hi - g * (hi - lo), lo + g * (hi - lo)
    f1, f2 = loss(x1, R), loss(x2, R)
    for _ in range(iterations):
        if f1 < f2:
            hi, x2, f2 = x2, x1, f1
            x1 = hi - g * (hi - lo)
            f1 = loss(x1, R)
        else:
            lo, x1, f1 = x1, x2, f2
            x2 = lo + g * (hi - lo)
            f2 = loss(x2, R)
    cda = (lo + hi) / 2
    return cda, residuals(cda, R), base["payload"]["cda"]


def fall_time_residuals(k, cda, rows, base, wind_key="wind_estimate"):
    """제자리 투하: 모델 낙하시간(하강풍 세기 k, CdA) − 실측 낙하시간 (분리 감지 → 착지)."""
    from ccrp.scenario import from_dict
    from ccrp.types import State, Vec3
    out = []
    for r in rows:
        b = dict(base, payload=dict(base["payload"], cda=cda, mass=r.get("mass", base["payload"]["mass"])),
                 downwash=dict(base["downwash"], strength=k))
        w = r.get(wind_key) or [0.0, 0.0]
        b["wind"] = [w[0], w[1], 0.0]
        s = from_dict(b)
        rel = r["release"]
        f = s.solver.integrator.integrate(State(rel["time"], Vec3.of(rel["position"]), Vec3.of(rel["velocity"])),
                                          s.dynamics, s.target.surface, s.terrain)
        if not f.reached:
            return None
        out.append((f.end.time - rel["time"]) - (r["arrival"]["time"] - rel["time"]))
    return out


def fit_downwash_k(R, scenario_path, cda=None, lower=0.0, upper=2.0, iterations=30, base=None):
    """모선 하강풍 세기 배율 k를 제자리 투하 낙하시간으로 맞춘다 (황금분할, 최소제곱).

    맞바람 통과는 하강풍 영향이 거의 없어(t_f 민감도 0) β만 정하고, 제자리 투하는 k에 가장 민감하다
    (PQ10·PQ3: dt_f/dk ≈ −0.39 s, dt_f/dβ ≈ −0.12 s). 그래서 β를 먼저 맞추고 그 CdA로 k를 맞춘다.
    """
    base = base or json.loads(Path(scenario_path).read_text(encoding="utf-8"))
    cda = base["payload"]["cda"] if cda is None else cda

    def loss(k, rows):
        res = fall_time_residuals(k, cda, rows, base)
        return float("inf") if res is None else st.mean(e * e for e in res)

    g = (math.sqrt(5) - 1) / 2
    lo, hi = lower, upper
    x1, x2 = hi - g * (hi - lo), lo + g * (hi - lo)
    f1, f2 = loss(x1, R), loss(x2, R)
    for _ in range(iterations):
        if f1 < f2:
            hi, x2, f2 = x2, x1, f1
            x1 = hi - g * (hi - lo)
            f1 = loss(x1, R)
        else:
            lo, x1, f1 = x1, x2, f2
            x2 = lo + g * (hi - lo)
            f2 = loss(x2, R)
    k = (lo + hi) / 2
    return k, fall_time_residuals(k, cda, R, base)


def jackknife(fit, rows):
    loo = [fit(rows[:i] + rows[i + 1:]) for i in range(len(rows))]
    n = len(loo)
    return math.sqrt((n - 1) / n * sum((c - st.mean(loo)) ** 2 for c in loo))


def report_downwash(rows, scenario_path, cda):
    base = json.loads(Path(scenario_path).read_text(encoding="utf-8"))
    if "downwash" not in base:
        return
    R = [r for r in rows if r.get("stage") == "hover" and "arrival" in r]
    print(f"\n[3-b] 모선 하강풍 세기 k (제자리 투하 n={len(R)}, CdA {cda:.4f} 사용)")
    if len(R) < 4:
        print("    자료 부족 (계획: 제자리 10회)")
        return
    k, res = fit_downwash_k(R, scenario_path, cda, base=base)
    se = jackknife(lambda sub: fit_downwash_k(sub, scenario_path, cda, iterations=22, base=base)[0], R)
    rr = math.sqrt(st.mean(e * e for e in res))
    ok = se <= 0.035
    print(f"    k = {k:.3f} ± {se:.3f} (jackknife), 낙하시간 잔차 RMS {1000 * rr:.1f} ms "
          f"→ {'합격' if ok else '추가 투하 필요'} (표준오차 ≤ 0.035, 허용 |Δk| ≤ 0.07)")
    print(f"    계획 시나리오의 downwash.strength 를 {k:.3f} 로 바꿔서 임무에 쓰세요")


def report_drag(rows, scenario_path):
    R = [r for r in rows if r.get("stage") in ("hover", "calibration") and "arrival" in r]
    print(f"\n[3] β(CdA) 보정 투하 (n={len(R)}: 제자리 {sum(r['stage'] == 'hover' for r in R)}, 맞바람 통과 "
          f"{sum(r['stage'] == 'calibration' for r in R)})")
    if not scenario_path:
        print("    --scenario 가 없어 맞춤을 건너뜀")
        return
    if len(R) < 4:
        print("    자료 부족 (계획: 제자리 10 + 맞바람 통과 8)")
        return
    has_wake = "downwash" in json.loads(Path(scenario_path).read_text(encoding="utf-8"))
    head_cda = None
    for name, sub in (("맞바람 통과만", [r for r in R if r["stage"] == "calibration"]), ("전체", R)):
        if len(sub) < 4 or (has_wake and name == "전체"):
            continue                       # 하강풍이 있으면 제자리 투하는 k 맞춤에만 씀 (β와 섞임)
        cda, res, prior = fit_cda(sub, scenario_path)
        # 한 번 빼고 맞추기(leave-one-out)로 불확도 추정
        loo = [fit_cda(sub[:i] + sub[i + 1:], scenario_path, iterations=25)[0] for i in range(len(sub))]
        n = len(loo)
        se = math.sqrt((n - 1) / n * sum((c - st.mean(loo)) ** 2 for c in loo))
        rr = math.sqrt(st.mean(a * a + b * b for a, b in res))
        ok = se / cda <= 0.01
        print(f"    {name:8s} n={len(sub):2d} CdA {cda:.4f} (초기값 대비 {100 * (cda / prior - 1):+.1f}%), "
              f"표준오차 {100 * se / cda:.2f}% (jackknife), 잔차 RMS {rr:.3f} m → {'합격' if ok else '추가 투하 필요'} (≤ 1%)")
        if name == "맞바람 통과만":
            head_cda = cda
    if has_wake:
        report_downwash(rows, scenario_path, head_cda if head_cda is not None
                        else json.loads(Path(scenario_path).read_text(encoding="utf-8"))["payload"]["cda"])


def report_accuracy(rows):
    print("\n[4] 투하 정확도")
    stages = sorted({r.get("stage", "?") for r in rows if "arrival" in r and r.get("stage") not in ("hover", "calibration")})
    for stage in stages:
        R = [r for r in rows if r.get("stage") == stage and "arrival" in r]
        ea = [errors(r) for r in R]
        a, x = [p for p, _ in ea], [q for _, q in ea]
        box = sum(abs(p) <= BOX and abs(q) <= BOX for p, q in ea)
        net = sum(abs(p) <= NET and abs(q) <= NET for p, q in ea)
        lo = wilson(box, len(R))[0]
        line = f"    {stage:12s} n={len(R):3d} 박스 {box}/{len(R)} (Wilson 하한 {100 * lo:.1f}%) 그물 {net}"
        ba, bx = sigma_bounds(a), sigma_bounds(x)
        if ba and bx:
            ok = ba[2] <= SIGMA_REQ and bx[2] <= SIGMA_REQ
            line += (f" | 평균 {st.mean(a):+.3f}/{st.mean(x):+.3f} σ {ba[0]:.3f}/{bx[0]:.3f}"
                     f" 95% 상한 {ba[2]:.3f}/{bx[2]:.3f} → {'합격' if ok else '불합격'}")
        print(line)
        profiles = sorted({r.get("profile", "?") for r in R})
        if len(profiles) > 1:
            for p in profiles:
                P = [errors(r) for r in R if r.get("profile") == p]
                if len(P) >= 3:
                    print(f"      {p:10s} n={len(P):2d} σ {st.stdev([u for u, _ in P]):.3f}/{st.stdev([v for _, v in P]):.3f}")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("records", nargs="+")
    ap.add_argument("--scenario", help="β 맞춤용 시나리오 JSON (질량·CdA 초기값)")
    args = ap.parse_args(argv)
    rows = [json.loads(line) for path in args.records for line in Path(path).read_text(encoding="utf-8").splitlines()
            if line.strip()]
    print(f"기록 {len(rows)}건 ({', '.join(args.records)})")
    report_delay(rows)
    report_wind(rows)
    report_drag(rows, args.scenario)
    report_accuracy(rows)


if __name__ == "__main__":
    main()
