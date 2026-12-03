"""바람 추정 정확도(σ_w) 측정과 개선 실험.

팀의 SensorRig(가상 3축 대기속도 센서 + GNSS + 자세) 와 WindEstimator 를 캠페인 궤적에 그대로
돌려 공칭 투하 시점 t_r 의 추정 바람 ŵ 을 얻는다. 화물이 실제로 겪는 것은 낙하 동안의 평균 바람이므로
오차를 두 가지로 잰다.

  e_inst = ŵ(t_r) − w(t_r)                       (순간 오차)
  e_fall = ŵ(t_r) − mean_{t∈[t_r, t_r+t_f]} w(t)  (낙하 평균 오차, 착지점에 영향을 주는 값)

σ_w = 수평 2축 e_fall 의 RMS (축별). 낙하시간 제한 t_f,max = 0.3 / σ_w 와 연결된다.

개선안
  tau          : WindEstimator 1차 필터 시상수 (기본 0.35 s)
  calibrate    : 임무 전 360° 선회 보정 비행으로 대기속도 센서 바이어스 b (기체 좌표) 를 최소제곱 추정해 제거
                 측정식  m_k = g_k − R_k·a_k = w − R_k·b + 잡음  →  [I, −R_k]·[w; b] = m_k

사용 예:
  python3 tools/wind_study.py --cases 300 --gust 0 0.3 0.6 --tau 0.35 1 2 4
"""
import argparse
import copy
import math
import random
import statistics
import sys
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from ccrp.campaign import make_cases, PROFILES                       # noqa: E402
from ccrp.motion import ManeuverCarrier                              # noqa: E402
from ccrp.reference import reference_flight                          # noqa: E402
from ccrp.scenario import from_dict                                  # noqa: E402
from ccrp.types import State, Vec3                                   # noqa: E402
from ccrp.wind import perturbed_model                                # noqa: E402
from ccrp.wind_sensing import SensorConfig, SensorRig, WindEstimator, body_to_enu  # noqa: E402

BASE = {
    "carrier": {"position": [0, 0, 30], "velocity": [10, 0, 0]},
    "payload": {"mass": 0.5, "cda": 0.042},
    "target": {"center": [0, 0, 0], "length": 1.0, "width": 1.0},
    "ground_height": 0.0,
    "wind": [3.0, 2.0, 0.0],
    "controller": {"mechanism_delay": 0.1, "lead_time": 0.05},
    "wind_input_mode": "sensor",
}


class InitWindEstimator(WindEstimator):
    """개선 1: 콜드 스타트 수정. 첫 측정을 그대로 초기값으로 쓴다 (팀 원본은 ŵ=0 에서 작은 α 로 시작)."""

    def update(self, packet, now):
        first = self.count == 0
        accepted = super().update(packet, now)
        if accepted and first:
            self.wind = packet.ground_velocity_enu - body_to_enu(packet.air_velocity_body, packet.attitude_rad)
        return accepted


class BiasCorrectedRig(SensorRig):
    """보정된 바이어스 b̂ 를 대기속도 측정값에서 빼는 센서 (보정 후 운용)."""

    def __init__(self, config, seed, bias_hat):
        super().__init__(config, seed)
        self.bias_hat = bias_hat

    def measure(self, state, environment_wind, attitude):
        packet = super().measure(state, environment_wind, attitude)
        return replace(packet, air_velocity_body=packet.air_velocity_body - self.bias_hat)


def solve_linear(a, b):
    """작은 정사각 선형계 a·x = b (가우스 소거, 부분 피벗)."""
    n = len(b)
    m = [row[:] + [b[i]] for i, row in enumerate(a)]
    for c in range(n):
        p = max(range(c, n), key=lambda r: abs(m[r][c]))
        m[c], m[p] = m[p], m[c]
        for r in range(n):
            if r != c and m[c][c] != 0:
                f = m[r][c] / m[c][c]
                for k in range(c, n + 1):
                    m[r][k] -= f * m[c][k]
    return [m[i][n] / m[i][i] for i in range(n)]


def calibrate_bias(config, seed, wind, speed=8.0, yaw_rate_deg=30.0, duration=15.0, altitude=30.0):
    """임무 전 보정 비행: 일정 속도로 선회하며 m_k = w − R_k·b 를 [w; b] 6 미지수 최소제곱으로 푼다.
    같은 seed 의 SensorRig 를 써서 임무 비행과 같은 센서(같은 바이어스)를 재현한다."""
    rig = SensorRig(config, seed)
    carrier = ManeuverCarrier(State(0.0, Vec3(0, 0, altitude), Vec3(speed, 0, 0)),
                              math.radians(yaw_rate_deg), 0.0, duration, duration + 1)
    packets = rig.advance(duration, carrier, wind)
    packets += rig.pending
    ata = [[0.0] * 6 for _ in range(6)]
    atb = [0.0] * 6
    for p in packets:
        cols = [body_to_enu(e, p.attitude_rad) for e in (Vec3(1, 0, 0), Vec3(0, 1, 0), Vec3(0, 0, 1))]
        m = p.ground_velocity_enu - body_to_enu(p.air_velocity_body, p.attitude_rad)
        mv = m.values()
        for axis in range(3):                      # 행: m_axis = w_axis − Σ_j R[axis][j]·b_j
            row = [0.0] * 6
            row[axis] = 1.0
            for j in range(3):
                row[3 + j] = -cols[j].values()[axis]
            for r in range(6):
                atb[r] += row[r] * mv[axis]
                for c in range(6):
                    ata[r][c] += row[r] * row[c]
    # 사전 정보 b ~ N(0, σ_b²) 로 정규화: λ = σ_m² / σ_b². 수평 선회에서는 b_z 와 w_z 를 구분할 수
    # 없으므로(기체 z축이 늘 연직) 관측되지 않는 b_z 는 사전값 0 으로 수축된다.
    sigma_m2 = config.airspeed_sigma_m_s ** 2 + config.gnss_velocity_sigma_m_s ** 2
    lam = sigma_m2 / max(config.airspeed_bias_sigma_m_s ** 2, 1e-12)
    for k in range(3, 6):
        ata[k][k] += lam
    for k in range(6):
        ata[k][k] += 1e-9
    x = solve_linear(ata, atb)
    return Vec3(*x[3:]), rig.bias


def fall_mean_wind(wind, carrier, t_r, t_f, samples=40):
    """낙하 동안 화물이 지나는 위치에서의 평균 바람 (위치는 기체 위치로 근사, 바람장이 수평 균일)."""
    p = carrier.state_at(t_r).position
    acc = Vec3()
    for i in range(samples):
        t = t_r + t_f * (i + 0.5) / samples
        acc = acc + wind(t, p)
    return acc * (1.0 / samples)


def nominal(case):
    sc = from_dict(case["scenario"])
    t_r = sc.carrier.initial.time + case["conditions"]["nominal_time"]
    st = sc.carrier.state_at(t_r)
    status, arrival = reference_flight(State(t_r, st.position, st.velocity + sc.delta_v), sc.dynamics,
                                       sc.target.surface, sc.terrain, 0.004)
    return sc, t_r, (arrival.time - t_r if status == "target" else None)


def run(cases, gust, tau, calibrate, seed0, gust_period, init=False):
    rows = []
    for i, (case, sc, t_r, t_f) in enumerate(cases):
        if t_f is None:
            continue
        seed = seed0 + i
        actual, _ = perturbed_model(sc.dynamics, random.Random(seed + 32452843), 0.0, gust, gust_period,
                                    sc.carrier.initial.time)
        cfg = SensorConfig(filter_tau_s=tau)
        if calibrate:
            b_hat, b_true = calibrate_bias(cfg, seed + 49979687, actual.wind)
            rig = BiasCorrectedRig(cfg, seed + 49979687, b_hat)
        else:
            rig = SensorRig(cfg, seed + 49979687)
        est = InitWindEstimator(cfg) if init else WindEstimator(cfg)
        t, dt = sc.carrier.initial.time, 0.05
        while t <= t_r + 1e-9:
            for packet in rig.advance(t, sc.carrier, actual.wind):
                est.update(packet, t)
            t += dt
        w_hat = est.wind
        w_now = actual.wind(t_r, sc.carrier.state_at(t_r).position)
        w_fall = fall_mean_wind(actual.wind, sc.carrier, t_r, t_f)
        rows.append({"profile": case["profile"], "t_f": t_f,
                     "inst": (w_hat - w_now).values(), "fall": (w_hat - w_fall).values()})
    return rows


def rms_h(rows, key):
    v = [r[key][k] ** 2 for r in rows for k in (0, 1)]
    return math.sqrt(sum(v) / len(v)) if v else float("nan")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cases", type=int, default=300)
    ap.add_argument("--seed", type=int, default=11)
    ap.add_argument("--gust", type=float, nargs="*", default=[0.0, 0.3, 0.6])
    ap.add_argument("--gust-period", type=float, default=2.0)
    ap.add_argument("--tau", type=float, nargs="*", default=[0.35, 1.0, 2.0, 4.0])
    ap.add_argument("--calibrate", choices=("both", "off", "on"), default="both")
    ap.add_argument("--init", choices=("both", "off", "on"), default="both", help="첫 측정 초기화")
    ap.add_argument("--by-profile", action="store_true")
    args = ap.parse_args()

    campaign = {"profiles": list(PROFILES), "prediction_kind": "coordinated_rates"}
    raw_cases = make_cases(copy.deepcopy(BASE), campaign, args.cases, args.seed)
    cases = [(c, *nominal(c)) for c in raw_cases]
    calib = {"both": (False, True), "off": (False,), "on": (True,)}[args.calibrate]

    print(f"시행 {len(cases)}개, 평균 바람 {BASE['wind']}, 돌풍 주기 {args.gust_period} s")
    inits = {"both": (False, True), "off": (False,), "on": (True,)}[args.init]
    print("| 돌풍 σ_g [m/s] | 초기화 | 바이어스 보정 | 필터 τ [s] | σ_w 순간 [m/s] | **σ_w 낙하평균 [m/s]** | t_f,max = 0.3/σ_w [s] |")
    print("|---|---|---|---|---|---|---|")
    for gust in args.gust:
      for ini in inits:
        for cal in calib:
            for tau in args.tau:
                rows = run(cases, gust, tau, cal, args.seed * 7919, args.gust_period, ini)
                inst, fall = rms_h(rows, "inst"), rms_h(rows, "fall")
                print(f"| {gust} | {'O' if ini else 'X'} | {'O' if cal else 'X'} | {tau} | {inst:.3f} | **{fall:.3f}** | {0.3 / fall:.1f} |",
                      flush=True)
                if args.by_profile:
                    for p in PROFILES:
                        g = [r for r in rows if r["profile"] == p]
                        print(f"|  | | | {p} | {rms_h(g, 'inst'):.3f} | {rms_h(g, 'fall'):.3f} | |")


if __name__ == "__main__":
    main()
