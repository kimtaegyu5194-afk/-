"""
CCRP 자세별 오차 분석 시뮬레이터 (Gazebo/PX4 구현 검증용 독립 모델)

목적
  - 등속/상승/하강/가속/선회/상승선회 투하에서 CCRP 오차가 어디서 생기는지 분리
  - 보정 기법(t_go 예약 투하, 가속도 기반 지연 보상, 레버암 보상)의 효과를 정량 비교

좌표계: 월드 ENU (x 동, y 북, z 위), 목표(그물) 높이 z = 0
물리 모델: 질점 + 2차 항력 + 일정 바람
    m dv/dt = m g - 1/2 rho Cd A |v - w| (v - w)

실행:  python3 ccrp_sim.py --n 200 --preset clean
"""

import argparse
import math
import random

G = 9.81


# ---------------------------------------------------------------- 벡터 유틸
def add(a, b):
    return (a[0] + b[0], a[1] + b[1], a[2] + b[2])


def sub(a, b):
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def mul(a, s):
    return (a[0] * s, a[1] * s, a[2] * s)


def dot(a, b):
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def cross(a, b):
    return (a[1] * b[2] - a[2] * b[1],
            a[2] * b[0] - a[0] * b[2],
            a[0] * b[1] - a[1] * b[0])


def norm(a):
    return math.sqrt(dot(a, a))


def unit(a):
    n = norm(a)
    return mul(a, 1.0 / n) if n > 1e-12 else (0.0, 0.0, 0.0)


# ---------------------------------------------------------------- 낙하 모델
def drop(p0, v0, wind, k, dt=0.01):
    """화물 낙하 궤적 적분 (RK4). k = rho*Cd*A/(2m).
    z = 0 도달 시점의 (x, y) 착지점과 낙하시간 t_f 반환."""
    def f(v):
        vr = sub(v, wind)
        s = norm(vr)
        return (-k * s * vr[0], -k * s * vr[1], -G - k * s * vr[2])

    p, v, t = p0, v0, 0.0
    while True:
        k1v = f(v);                       k1p = v
        k2v = f(add(v, mul(k1v, dt / 2))); k2p = add(v, mul(k1v, dt / 2))
        k3v = f(add(v, mul(k2v, dt / 2))); k3p = add(v, mul(k2v, dt / 2))
        k4v = f(add(v, mul(k3v, dt)));     k4p = add(v, mul(k3v, dt))
        pn = add(p, mul(add(add(k1p, mul(k2p, 2)), add(mul(k3p, 2), k4p)), dt / 6))
        vn = add(v, mul(add(add(k1v, mul(k2v, 2)), add(mul(k3v, 2), k4v)), dt / 6))
        if pn[2] <= 0.0:
            r = p[2] / (p[2] - pn[2])          # 선형 보간으로 z=0 교차점
            return (p[0] + r * (pn[0] - p[0]), p[1] + r * (pn[1] - p[1])), t + r * dt
        p, v, t = pn, vn, t + dt


# ---------------------------------------------------------------- 드론 기동
class Maneuver:
    """해석적 기동 궤적. t_star 에서 고도 h_rel 을 지나도록 구성.
    V: 수평속도, vz: 수직속도, a_t: 진행방향 가속도, psi_dot: 선회 각속도"""

    def __init__(self, name, V=10.0, vz=0.0, a_t=0.0, psi_dot=0.0,
                 h_rel=10.0, t_star=2.0):
        self.name, self.V, self.vz, self.a_t, self.psi_dot = name, V, vz, a_t, psi_dot
        self.z0 = h_rel - vz * t_star
        self.t_star = t_star

    def state(self, t):
        """위치 p, 속도 v, 가속도 a, 각속도 omega, 기수각 psi"""
        z, vz = self.z0 + self.vz * t, self.vz
        if abs(self.psi_dot) < 1e-9:               # 직선 (가속 포함)
            V = self.V + self.a_t * t
            x = self.V * t + 0.5 * self.a_t * t * t
            return ((x, 0.0, z), (V, 0.0, vz), (self.a_t, 0.0, 0.0),
                    (0.0, 0.0, 0.0), 0.0)
        R, w = self.V / self.psi_dot, self.psi_dot  # 등속 원운동
        psi = w * t
        p = (R * math.sin(psi), R * (1 - math.cos(psi)), z)
        v = (self.V * math.cos(psi), self.V * math.sin(psi), vz)
        a = (-self.V * w * math.sin(psi), self.V * w * math.cos(psi), 0.0)
        return p, v, a, (0.0, 0.0, w), psi


def hook_offset_world(a, psi, r_b):
    """멀티콥터 자세: 추력축 z_b // (a + g ẑ), 기수 psi.
    기체좌표 후크 오프셋 r_b 를 월드좌표로 회전."""
    zb = unit(add(a, (0.0, 0.0, G)))
    h = (math.cos(psi), math.sin(psi), 0.0)
    xb = unit(sub(h, mul(zb, dot(h, zb))))
    yb = cross(zb, xb)
    return add(add(mul(xb, r_b[0]), mul(yb, r_b[1])), mul(zb, r_b[2]))


def hook_state(p, v, a, omega, psi, r_b):
    r = hook_offset_world(a, psi, r_b)
    return add(p, r), add(v, cross(omega, r))


# ---------------------------------------------------------------- CCRP 변형
VARIANTS = {
    # 이름: (지연보상, 투하판정, 레버암, v_z 반영)
    "B0 기본(등속 지연보상, 문턱 판정)": ("vel", "thr", "fixed", True),
    "H1 [가설] v_z 누락":               ("vel", "thr", "fixed", False),
    "B1 + t_go 예약 투하":              ("vel", "tgo", "fixed", True),
    "B2 + 가속도 지연보상":             ("acc", "tgo", "fixed", True),
    "B3 + 자세 레버암 보상":            ("acc", "tgo", "full", True),
}

MANEUVERS = [
    Maneuver("등속",       V=10.0),
    Maneuver("상승",       V=10.0, vz=+2.0),
    Maneuver("하강",       V=10.0, vz=-2.0),
    Maneuver("가속",       V=6.0,  a_t=2.0),
    Maneuver("선회 R=20m", V=10.0, psi_dot=0.5),
    Maneuver("상승+선회",  V=10.0, vz=+2.0, psi_dot=0.5),
]

PRESETS = {
    # 상태추정 노이즈, 지연 지터, 바람 등
    "clean": dict(sig_p=0.0, sig_v=0.0, sig_a=0.0, sig_tau=0.005,
                  wind=(0.0, 0.0, 0.0), sig_wind=0.0, cd_err=0.0),
    "rtk":   dict(sig_p=0.02, sig_v=0.05, sig_a=0.2, sig_tau=0.01,
                  wind=(2.0, 1.0, 0.0), sig_wind=0.3, cd_err=0.05),
    "gps":   dict(sig_p=1.0, sig_v=0.1, sig_a=0.2, sig_tau=0.01,
                  wind=(2.0, 1.0, 0.0), sig_wind=0.3, cd_err=0.05),
}


def run_once(man, variant, cfg, rng, P):
    comp, trig, lever, use_vz = variant
    tau, f = P["tau"], P["rate"]
    k_true = P["k"] * (1 + rng.gauss(0, cfg["cd_err"]))
    wind_true = cfg["wind"]
    wind_est = tuple(w + rng.gauss(0, cfg["sig_wind"]) for w in wind_true[:2]) + (0.0,)
    pos_bias = (rng.gauss(0, cfg["sig_p"]), rng.gauss(0, cfg["sig_p"]),
                rng.gauss(0, cfg["sig_p"]) * 0.5)

    # 목표: 정확히 t* 에 래치가 열렸을 때의 실제 착지점 (=이상적 투하 시 명중)
    ps, vs, as_, ws, psis = man.state(man.t_star)
    hp, hv = hook_state(ps, vs, as_, ws, psis, P["r_b"])
    target, _ = drop(hp, hv, wind_true, P["k"])
    target = (target[0], target[1], 0.0)

    t_k = man.t_star - tau - 0.8 + rng.uniform(0, 1.0 / f)   # 판정 주기 위상 무작위
    prev_ip, t_cmd = None, None
    while t_k < man.t_star + 1.0:
        p, v, a, om, psi = man.state(t_k)
        p = add(add(p, pos_bias), tuple(rng.gauss(0, cfg["sig_p"] * 0.1) for _ in range(3)))
        v = add(v, tuple(rng.gauss(0, cfg["sig_v"]) for _ in range(3)))
        a = add(a, tuple(rng.gauss(0, cfg["sig_a"]) for _ in range(3)))

        # (1) 지연 tau 이후 래치 열림 시점의 상태 예측
        if comp == "acc":
            pr = add(add(p, mul(v, tau)), mul(a, 0.5 * tau * tau))
            vr = add(v, mul(a, tau))
            psi_r = psi + om[2] * tau
        else:
            pr, vr, psi_r = add(p, mul(v, tau)), v, psi
        # (2) 후크 위치/속도
        if lever == "full":
            pr, vr = hook_state(pr, vr, a, om, psi_r, P["r_b"])
        else:
            pr = add(pr, (0.0, 0.0, P["r_b"][2]))   # 수직 오프셋만 고정 적용
        if not use_vz:
            vr = (vr[0], vr[1], 0.0)
        # (3) 예측 착지점
        ip_xy, _ = drop(pr, vr, wind_est, P["k"])
        ip = (ip_xy[0], ip_xy[1], 0.0)

        if prev_ip is not None:
            d_ip = sub(ip, prev_ip)
            s = norm(d_ip) * f                      # IP 이동 속도
            u = unit(d_ip)
        else:
            s, u = math.hypot(v[0], v[1]), unit((v[0], v[1], 0.0))
        d = dot(sub(target, ip), u)                 # 목표까지 남은 진행방향 거리

        if trig == "thr" and d <= 0.0:
            t_cmd = t_k
            break
        if trig == "tgo" and prev_ip is not None and d <= s / f:
            t_cmd = t_k + max(d, 0.0) / s           # 주기 사이 정확한 시각에 예약
            break
        prev_ip = ip
        t_k += 1.0 / f
    if t_cmd is None:
        return None

    # 실제 투하
    t_r = t_cmd + tau + rng.gauss(0, cfg["sig_tau"])
    p, v, a, om, psi = man.state(t_r)
    hp, hv = hook_state(p, v, a, om, psi, P["r_b"])
    hit_xy, _ = drop(hp, hv, wind_true, k_true)

    e = (hit_xy[0] - target[0], hit_xy[1] - target[1], 0.0)
    u_al = unit((vs[0], vs[1], 0.0))                # t* 시점 진행방향 기준
    u_cr = (-u_al[1], u_al[0], 0.0)
    return dot(e, u_al), dot(e, u_cr), e


def stats(results, half):
    n = len(results)
    al = [r[0] for r in results]
    cr = [r[1] for r in results]
    rad = sorted(math.hypot(r[2][0], r[2][1]) for r in results)
    mean = lambda x: sum(x) / len(x)
    std = lambda x: math.sqrt(sum((xi - mean(x)) ** 2 for xi in x) / max(len(x) - 1, 1))
    hits = sum(1 for r in results if abs(r[2][0]) <= half and abs(r[2][1]) <= half)
    return dict(m_al=mean(al), m_cr=mean(cr), s_al=std(al), s_cr=std(cr),
                cep=rad[n // 2], hit=100.0 * hits / n)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=200, help="자세/변형 당 몬테카를로 횟수")
    ap.add_argument("--preset", choices=PRESETS.keys(), default="clean")
    ap.add_argument("--tau", type=float, default=0.10, help="공칭 투하 지연 [s]")
    ap.add_argument("--rate", type=float, default=10.0, help="CCRP 판정 주기 [Hz]")
    ap.add_argument("--seed", type=int, default=1)
    args = ap.parse_args()

    m, Cd, A, rho = 0.5, 1.05, 0.04, 1.225
    P = dict(tau=args.tau, rate=args.rate, k=rho * Cd * A / (2 * m),
             r_b=(0.0, 0.0, -0.15))                 # 후크: CG 아래 0.15 m
    half = 0.5 - 0.1                                # 1 m 그물, 0.2 m 박스
    cfg = PRESETS[args.preset]
    rng = random.Random(args.seed)

    print(f"## preset={args.preset}, N={args.n}, tau={args.tau}s, rate={args.rate}Hz, "
          f"명중 기준 |e_x|,|e_y| <= {half} m\n")
    print("| 자세 | 변형 | 진행 평균 | 횡 평균 | 진행 σ | 횡 σ | CEP | 명중률 |")
    print("|---|---|---|---|---|---|---|---|")
    for man in MANEUVERS:
        for vname, var in VARIANTS.items():
            res = [r for r in (run_once(man, var, cfg, rng, P) for _ in range(args.n)) if r]
            s = stats(res, half)
            print(f"| {man.name} | {vname} | {s['m_al']:+.2f} | {s['m_cr']:+.2f} | "
                  f"{s['s_al']:.2f} | {s['s_cr']:.2f} | {s['cep']:.2f} | {s['hit']:.0f}% |")


if __name__ == "__main__":
    main()
