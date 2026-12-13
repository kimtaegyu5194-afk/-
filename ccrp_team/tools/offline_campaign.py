"""Gazebo 없이 팀 CCRP 코어로 자세별 캠페인을 재현하는 오프라인 하네스.

ccrp.campaign.make_cases 와 ccrp.ideal_release.plan_exact_events 를 그대로 사용하고,
Gazebo 대신 독립 midpoint 적분기(ccrp.reference.reference_flight)로 낙하를 계산한다.

같은 투하 예약에 대해 두 가지 착지점을 비교한다.
  ideal : 화물을 '계산된' 투하 상태에서 출발 (현재 Gazebo 랩의 ideal_calculated_state)
  truth : 화물을 그 시각의 '진짜' 기체 상태 + delta_v 에서 출발 (실기에서 일어날 일)

사용 예:
  python3 tools/offline_campaign.py --trials 60 --seed 7 --out runs/base
"""
import argparse
import copy
import json
import math
import random
import statistics
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from ccrp.campaign import make_cases, PROFILES                       # noqa: E402
from ccrp.controller import Controller                               # noqa: E402
from ccrp.ideal_release import calculated_state, plan_exact_events   # noqa: E402
from ccrp.motion import ManeuverCarrier                              # noqa: E402
from ccrp.physics import KinematicCarrier                            # noqa: E402
from dataclasses import replace                                      # noqa: E402
from lateral_guidance import GuidedCarrier, GuidedSetpointPredictor  # noqa: E402
from ccrp.solver import ReleaseSolver                                # noqa: E402


class FallLimitedSolver(ReleaseSolver):
    """안전 게이트: 예측 낙하시간 t_f 가 t_f,max 를 넘는 투하 해는 'fall_time_limit' 으로 보류."""

    def __init__(self, limit, config=None, integrator=None):
        super().__init__(config, integrator)
        self.limit = limit

    def solve(self, *args, **kwargs):
        result = super().solve(*args, **kwargs)
        if result.valid and result.flight is not None and result.flight.duration > self.limit:
            return replace(result, status="fall_time_limit")
        return result


def nominal_fall_time(case):
    """캠페인이 계획한 공칭 투하 시점에서의 낙하시간 (독립 midpoint 적분기)."""
    sc = from_dict(case["scenario"])
    t_rel = sc.carrier.initial.time + case["conditions"]["nominal_time"]
    st = sc.carrier.state_at(t_rel)
    release = State(t_rel, st.position, st.velocity + sc.delta_v)
    status, arrival = reference_flight(release, sc.dynamics, sc.target.surface, sc.terrain, 0.004)
    return arrival.time - t_rel if status == "target" else float("inf")


def predicted_release(case, margin=0.0):
    """평균 바람(임무 전 선회 보정으로 추정한 값) 기준으로 CCRP 가 실제로 고를 투하 시각과 그때의 낙하시간.
    캠페인은 센서 모드에서 바람 0 으로 표적을 배치하므로, 실제 투하 시각은 공칭 시각과 다르다."""
    sc = from_dict(case["scenario"])
    ws, we = case["conditions"]["release_window"]
    t0 = sc.carrier.initial.time

    def flight(t):
        try:
            st = sc.carrier.state_at(t)
        except ValueError:                                     # 기체 예측 범위(horizon) 밖: 이 시각엔 투하 불가
            return None, None
        status, arr = reference_flight(State(t, st.position, st.velocity + sc.delta_v), sc.dynamics,
                                       sc.target.surface, sc.terrain, 0.01)
        return (sc.target.path_errors(arr.position)[0], arr.time - t) if status == "target" else (None, None)

    lo = t0 + ws - 1.5                                         # 창 앞쪽도 조금 탐색 (창을 벗어나는지 판정용)
    prev_t, prev_e = None, None
    t = lo
    while t <= t0 + we:
        e, _ = flight(t)
        if e is not None and prev_e is not None and prev_e * e <= 0:
            a_, b_ = prev_t, t
            for _ in range(12):
                m = 0.5 * (a_ + b_)
                em, _ = flight(m)
                if em is None:
                    break
                if prev_e * em <= 0:
                    b_ = m
                else:
                    a_, prev_e = m, em
            tr = 0.5 * (a_ + b_)
            return tr - t0, flight(tr)[1]
        prev_t, prev_e = t, e
        t += 0.2
    return None, None


def align_cross_track(case):
    """접근 경로 횡오프셋: 평균 바람으로 예측한 투하 시각의 횡오차만큼 기체 시작 위치를 옆으로 옮긴다.
    바람장이 수평 균일하고 지면이 평평하므로 궤적 전체를 평행이동하면 착지점도 같은 만큼 이동한다."""
    tr, _ = predicted_release(case)
    if tr is None:
        return case
    sc = from_dict(case["scenario"])
    t = sc.carrier.initial.time + tr
    st = sc.carrier.state_at(t)
    status, arr = reference_flight(State(t, st.position, st.velocity + sc.delta_v), sc.dynamics,
                                   sc.target.surface, sc.terrain, 0.004)
    if status != "target":
        return case
    _, across = sc.target.path_errors(arr.position)
    c0 = sc.target.path_errors(sc.target.center)[1]
    ax = sc.target.path_errors(sc.target.center + Vec3(1, 0, 0))[1] - c0
    ay = sc.target.path_errors(sc.target.center + Vec3(0, 1, 0))[1] - c0
    k = across / (ax * ax + ay * ay)
    pos = case["scenario"]["carrier"]["position"]
    case["scenario"]["carrier"]["position"] = [pos[0] - k * ax, pos[1] - k * ay, pos[2]]
    case["conditions"]["planned_cross_offset_m"] = -across
    return case


def plan_pulled(case, regen, t_max, h_min, iterations, margin=0.4):
    """상승 계열: 예측 투하 시각을 투하 창 시작 + margin 으로 당기고(상승이 쌓이기 전),
    그 시각의 낙하시간이 t_max 이하가 되는 가장 높은 고도를 찾는다."""
    c = case["conditions"]
    lead = c["lead_in_s"]
    a0 = c["nominal_time"] - lead
    ws = c["release_window"][0] - case["scenario"]["carrier"].get("time", 0.0)

    def place(h):
        """고도 h 에서 예측 투하가 창 시작 + margin 에 오도록 공칭 시점 a 를 맞춘다 (2회 반복)."""
        a = a0
        cand = regen(h, a)
        for _ in range(3):
            tr, tf = predicted_release(cand)
            if tr is None:
                return cand, None, None
            shift = tr - (lead + a)                          # 바람에 의한 투하 시각 이동 Δ
            a_new = min(a0, max(0.1, ws + margin - lead - shift))
            if abs(a_new - a) < 0.02:
                break
            a = a_new
            cand = regen(h, a)
        cand = align_cross_track(cand)
        tr, tf = predicted_release(cand)
        return cand, tr, tf

    def feasible(h):
        cand, tr, tf = place(h)
        return cand, tr is not None and tf <= t_max and tr >= ws + margin - 0.15

    h0 = c["height_agl"]
    cand, ok = feasible(h0)
    if ok:
        best = cand
    else:
        lo, hi = h_min, h0
        best, ok_lo = feasible(h_min)
        if not ok_lo:
            return None
        for _ in range(iterations):
            mid = 0.5 * (lo + hi)
            cand, ok = feasible(mid)
            if ok:
                lo, best = mid, cand
            else:
                hi = mid
    best["conditions"]["planned_from_active_time"] = a0
    return best


def plan_fall_time(base, campaign, cases, trials, seed, t_max_all, h_min=2.0, iterations=10, pull_window=False,
                   pull_margin=0.4, fallback=None, lead_options=None, heading_rel=None,
                   plan_speed=None, plan_wind_err=None, floor_policy="lower", relax_max=3.0, only=None, climb_max=None):
    """임무 계획: 공칭 t_f ≤ t_max 가 되도록 각 시행을 다시 생성.
    고도·투하 시점 외 조건(속도·자세·기동·바람)은 같은 난수열이라 그대로 유지된다.

    pull_window=False: 초기 고도만 낮춘다 (가장 높은 가능 고도).
    pull_window=True : 먼저 공칭 투하 시점을 기동 초반으로 당긴다(상승 중 고도·상승률이 쌓이기 전에 투하).
                       당겨서 낙하시간이 줄어드는 시행(상승 계열)에만 적용하고, 그래도 부족하면 고도를 낮춘다."""
    planned = []
    def speed_for(wx, wy):
        """대지 속도 V_g 계획
          숫자               : V_g = 그 값
          "wind+X"           : V_g = |w̄| + X
          "auto[:K:VMIN:VMAX]": V_g = clip(K·|w̄|, VMIN, VMAX)   기본 K=1.9, VMIN=3.5, VMAX=9
              K·|w̄| ≈ β 민감도 0 속도 V* (수평 감속 ↔ 낙하시간 연장 상쇄, 검증 V* ≈ 1.93|w̄|)
              VMIN: 바람이 약하면 V* → 0 이지만 상승률(≤3 m/s)보다 빨라야 하고, 느릴수록 β·지터에 유리
              VMAX: 강풍(|w̄|=6)에서 V*≈11.4 m/s 는 지터·기본 오차(∝V)가 커서 최악 RMS 0.151 m,
                    9 m/s 상한이면 0.121 m (β 민감도 RMS 0.88 → 허용 |Δβ/β| ≈ 12% 로 충분)"""
        if plan_speed is None:
            return None
        spec, w_mag = str(plan_speed), math.hypot(wx, wy)
        if spec.startswith("auto"):
            parts = (spec.split(":")[1:] + [None] * 3)[:3]
            k_v, v_min, v_max = float(parts[0] or 1.9), float(parts[1] or 3.5), float(parts[2] or 9.0)
            return min(max(k_v * w_mag, v_min), v_max)
        if spec.startswith("air"):
            # "air:VA[:VMIN:VMAX]": 대기속도 V_a ≥ VA 를 유지 (모선 하강풍 후류를 빨리 벗어나게)
            #   진행방향 바람 성분 w_∥ = |w̄|·cos(heading_rel) (0° = 뒷바람) → V_g = clip(VA + w_∥, VMIN, VMAX)
            parts = (spec.split(":")[1:] + [None] * 3)[:3]
            va, v_min, v_max = float(parts[0] or 7.0), float(parts[1] or 3.5), float(parts[2] or 9.0)
            w_par = w_mag * math.cos(math.radians(heading_rel or 0.0))
            return min(max(va + w_par, v_min), v_max)
        if spec.startswith("wind"):
            return w_mag + float(spec[5:] or 0)
        return float(spec)

    for i, case in enumerate(cases):
        if only is not None and i not in only:   # 대체 진입 계획: 지정한 시행만 다시 계획
            planned.append(case)
            continue
        c0 = case["conditions"]
        # 시행별 평균풍 (무작위 바람 설정이면 시행마다 다름)
        wx, wy = (case["scenario"].get("wind") or base.get("wind") or [0, 0, 0])[:2]
        if plan_wind_err:
            # 계획용 평균풍 추정 오차 (방위·속도 선택에만 사용; 실제 바람·기체 추정기는 그대로)
            #   θ̂ = θ + N(0, σθ),  |ŵ| = max(0, |w̄| + N(0, σm))
            s_th, s_m = plan_wind_err
            r_w = random.Random(seed * 7919 + i)
            th = math.atan2(wy, wx) + math.radians(r_w.gauss(0, s_th))
            m = max(0.0, math.hypot(wx, wy) + r_w.gauss(0, s_m))
            wx, wy = m * math.cos(th), m * math.sin(th)
        psi_wind = math.degrees(math.atan2(wy, wx))   # 바람이 불어가는 방향 (뒷바람 진입 = 이 방향으로 비행)
        v_plan = speed_for(wx, wy)

        def regen(h, active=None, lead=None):
            cfg = copy.deepcopy(campaign)
            cfg.setdefault("ranges", {})["height_agl"] = [h, h]
            if active is not None:
                cfg["ranges"]["nominal_time"] = [active, active]
            if lead is not None:
                cfg["ranges"]["lead_in_s"] = [lead, lead]   # 같은 난수열: 접근 구간 길이만 바뀜
            if v_plan is not None:
                cfg["ranges"]["speed"] = [v_plan, v_plan]     # 같은 난수열(uniform 1회 소비 그대로)
            if climb_max is not None and c0["climb_speed"] > climb_max:
                # 강풍 상승 기동: 모선 상승률 V_z 를 climb_max 로 제한 (같은 난수열, uniform 1회 소비 그대로)
                cfg["ranges"]["climb_speed"] = [climb_max, climb_max]
            if campaign.get("randomize_wind"):
                # 무작위 바람: 다시 생성해도 이 시행의 평균풍은 그대로 (방위 고정 시 난수열이 밀려도 바람 유지)
                we, wn, wu = (case["scenario"].get("wind") or [0, 0, 0])[:3]
                cfg["ranges"].update(wind_e=[we, we], wind_n=[wn, wn], wind_u=[wu, wu])
            if heading_rel is not None or v_plan is not None:
                # 직선 계열은 방위 고정 시 rng.choice 를 건너뛰어 난수열이 밀린다 → 나머지 조건을 원래 값으로 고정
                if lead is None:
                    cfg["ranges"]["lead_in_s"] = [c0["lead_in_s"]] * 2
                if active is None:
                    cfg["ranges"]["nominal_time"] = [c0["requested_active_time"]] * 2
            if heading_rel is not None:
                # 투하 시점 방위 ψ_r = ψ_wind + Δψ  →  ψ0 = ψ_r − ψ̇·t_active
                req = c0["requested_active_time"] if active is None else active
                V = v_plan if v_plan is not None else c0["speed"]
                q = c0["pitch_rate_deg_s"]          # 기동 길이는 상승각 γ = asin(V_z/V) 에 따라 달라짐
                dur = 8 if q == 0 else min(8, max(.1, (75 - math.degrees(math.asin(c0["climb_speed"] / V))) / q))
                t_act = min(req, 0.7 * dur)
                psi0 = psi_wind + heading_rel - c0["yaw_rate_deg_s"] * t_act
                psi0 = (psi0 + 180.0) % 360.0 - 180.0
                cfg["ranges"]["heading_deg"] = [psi0, psi0]
            return make_cases(base, cfg, i + 1, seed)[i]

        if heading_rel is not None or v_plan is not None or climb_max is not None:
            case = regen(c0["height_agl"])
            case["conditions"]["heading_rel_wind"] = heading_rel
            case["conditions"]["plan_speed"] = v_plan
            case["conditions"]["plan_wind"] = [wx, wy]

        def lower_altitude(active):
            lo, hi, best = h_min, h0, regen(h_min, active)
            for _ in range(iterations):
                mid = 0.5 * (lo + hi)
                cand = regen(mid, active)
                if nominal_fall_time(cand) <= t_max:
                    lo, best = mid, cand
                else:
                    hi = mid
            return best

        c = case["conditions"]
        h0 = c["height_agl"]
        t_max = t_max_all.get(case["profile"]) if isinstance(t_max_all, dict) else t_max_all
        tf0 = nominal_fall_time(case)
        if tf0 <= t_max:
            planned.append(case)
            continue
        best = None
        if pull_window and case["profile"] in ("climb", "pitch_up", "turn_climb"):
            margin = pull_margin.get(case["profile"], 0.4) if isinstance(pull_margin, dict) else pull_margin
            best = plan_pulled(case, regen, t_max, h_min, iterations, margin)
            # 계획 불가 시 단계적 완화: (t_max', margin') 목록을 차례로 시도
            for k, (t_fb, m_fb) in enumerate((fallback or {}).get(case["profile"], [])):
                if best is not None:
                    break
                best = plan_pulled(case, regen, t_fb, h_min, iterations, m_fb)
                if best is not None:
                    best["conditions"]["plan_fallback"] = [t_fb, m_fb, k]
            # 그래도 불가: 임무 계획에서 접근 구간을 줄여 '상승이 쌓이기 전'에 기동·투하
            #   h_r ≈ h0 + V_z·(t_lead + t_r)  →  t_lead 를 줄이면 투하 고도가 V_z·Δt_lead 만큼 낮아진다
            for lead in (lead_options or {}).get(case["profile"], []):
                if best is not None or lead >= c["lead_in_s"]:
                    continue
                short = regen(h0, None, lead)
                tries = [(t_max, margin)] + list((fallback or {}).get(case["profile"], []))
                for k, (t_fb, m_fb) in enumerate(tries):
                    best = plan_pulled(short, lambda h, a=None, L=lead: regen(h, a, L), t_fb, h_min,
                                       iterations, m_fb)
                    if best is not None:
                        best["conditions"]["plan_lead_in"] = [c["lead_in_s"], lead, t_fb, m_fb]
                        break
        if best is None and floor_policy != "lower" and pull_window \
                and case["profile"] in ("climb", "pitch_up", "turn_climb"):
            # 최저 고도 h_min 을 지키면 t_f ≤ t_max 계획 불가 (상승이 h_min 위에서 쌓임)
            #   relax: 낙하시간 목표를 0.1 s 씩 늘려 h_min 이상에서 계획 → 실행 게이트도 t/0.9 로 함께 완화
            #   skip : 이 시행(자세)으로는 투하하지 않음 (임무 계획에서 거절)
            if floor_policy == "relax":
                leads = [None] + [L for L in (lead_options or {}).get(case["profile"], []) if L < c["lead_in_s"]]
                t = t_max
                while best is None and t < relax_max - 1e-9:
                    t = round(t + 0.1, 3)
                    for L in leads:
                        src = case if L is None else regen(h0, None, L)
                        rg = regen if L is None else (lambda h, a=None, L=L: regen(h, a, L))
                        best = plan_pulled(src, rg, t, h_min, iterations, margin)
                        if best is not None:
                            best["conditions"].update(plan_relaxed_tf=t, fall_gate_override=round(t / 0.9, 3),
                                                      plan_relaxed_lead=L)
                            break
            if best is None:
                best = regen(h_min)
                best["conditions"]["plan_skip"] = "min_height"
        if best is None:
            best = lower_altitude(None)
        best["conditions"]["planned_from_height"] = h0
        best["conditions"]["plan_min_height"] = h_min
        if heading_rel is not None or v_plan is not None:   # 다시 계획한 시행에도 계획 조건 기록
            best["conditions"].update(heading_rel_wind=heading_rel, plan_speed=v_plan, plan_wind=[wx, wy])
        planned.append(best)
    return planned


from ccrp.reference import reference_flight                          # noqa: E402
from ccrp.scenario import from_dict                                  # noqa: E402
from ccrp.scheduler import Executor, ExecutorConfig                  # noqa: E402
from ccrp.types import State, Vec3                                   # noqa: E402
from ccrp.wind import perturbed_model, arrival_policy                # noqa: E402
from ccrp.wind_input import initial_wind_model                       # noqa: E402
from ccrp.downwash import DownwashWind, ambient_of                   # noqa: E402

BASE = {
    "carrier": {"position": [0, 0, 30], "velocity": [10, 0, 0]},
    "payload": {"mass": 0.5, "cda": 0.042},
    "target": {"center": [0, 0, 0], "length": 1.0, "width": 1.0},
    "ground_height": 0.0,
    "wind": [0, 0, 0],
    "controller": {"mechanism_delay": 0.1, "lead_time": 0.05},
}


class Journal:
    def __init__(self):
        self.rows = defaultdict(list)

    def append(self, kind, row):
        self.rows[kind].append(row)
        return len(self.rows[kind])


class StateFilter:
    """관측 상태 필터 (축별 2상태 칼만, 가속도계를 입력으로 사용).

      예측:  p ← p + v·Δt + ½a·Δt²,  v ← v + a·Δt,   Q = σ_a²·G·Gᵀ,  G = [½Δt², Δt]ᵀ
      갱신:  z = [p_meas, v_meas],  R = diag(σ_p², σ_v²)
    관측 잡음이 백색일 때 예약 시점의 착지점 흔들림 √(σ_p² + (σ_v·t_f)²) 을 줄인다.
    """

    def __init__(self, sigma_p, sigma_v, sigma_a):
        self.r = (max(sigma_p, 1e-6) ** 2, max(sigma_v, 1e-6) ** 2)
        self.qa = sigma_a ** 2
        self.t = None

    def __call__(self, obs):
        st, a = obs.state, obs.acceleration
        z = (st.position.values(), st.velocity.values())
        if self.t is None:
            self.t = st.time
            self.x = [[z[0][i], z[1][i]] for i in range(3)]
            self.P = [[self.r[0], 0.0, 0.0, self.r[1]] for _ in range(3)]
            return obs
        dt = max(0.0, st.time - self.t)
        self.t = st.time
        av = a.values()
        rp, rv = self.r
        q11, q12, q22 = self.qa * dt ** 4 / 4, self.qa * dt ** 3 / 2, self.qa * dt ** 2
        out_p, out_v = [], []
        for i in range(3):
            p, v = self.x[i]
            p, v = p + v * dt + 0.5 * av[i] * dt * dt, v + av[i] * dt
            a11, a12, a21, a22 = self.P[i]
            # P ← F P Fᵀ + Q,  F = [[1, dt], [0, 1]]
            b11 = a11 + dt * (a21 + a12) + dt * dt * a22 + q11
            b12 = a12 + dt * a22 + q12
            b22 = a22 + q22
            # K = P (P + R)⁻¹  (H = I)
            s11, s12, s22 = b11 + rp, b12, b22 + rv
            det = s11 * s22 - s12 * s12
            i11, i12, i22 = s22 / det, -s12 / det, s11 / det
            k11, k12 = b11 * i11 + b12 * i12, b11 * i12 + b12 * i22
            k21, k22 = b12 * i11 + b22 * i12, b12 * i12 + b22 * i22
            ep, ev = z[0][i] - p, z[1][i] - v
            p, v = p + k11 * ep + k12 * ev, v + k21 * ep + k22 * ev
            # P ← (I − K) P
            c11 = (1 - k11) * b11 - k12 * b12
            c12 = (1 - k11) * b12 - k12 * b22
            c22 = -k21 * b12 + (1 - k22) * b22
            self.P[i] = [c11, c12, c12, c22]
            self.x[i] = [p, v]
            out_p.append(p)
            out_v.append(v)
        return replace(obs, state=State(st.time, Vec3(*out_p), Vec3(*out_v)))


class CorrelatedObsNoise:
    """상관 관측 오차 (A5): 축별 1차 Gauss-Markov 과정을 관측 위치·속도에 더한다.

      b(t+Δt) = b(t)·e^(−Δt/τ) + σ·√(1 − e^(−2Δt/τ))·N(0, 1),   b(0) ~ N(0, σ²)
    τ가 낙하시간보다 길면 투하 순간에는 사실상 고정 편향이라 상태 필터로 줄지 않는다.
    vertical=False 이면 수평 성분에만 넣는다 (기압·거리센서 고도 가정).
    """

    def __init__(self, rng, pos=(0.0, 1.0), vel=(0.0, 1.0), vertical=True):
        self.rng, self.pos, self.vel, self.vertical = rng, pos, vel, vertical
        self.t = None
        self.bp = [rng.gauss(0, pos[0]) for _ in range(3)]
        self.bv = [rng.gauss(0, vel[0]) for _ in range(3)]

    def _step(self, b, sigma, tau, dt):
        if sigma <= 0:
            return b
        a = math.exp(-dt / tau)
        return [x * a + sigma * math.sqrt(1 - a * a) * self.rng.gauss(0, 1) for x in b]

    def __call__(self, obs):
        st = obs.state
        if self.t is not None:
            dt = max(0.0, st.time - self.t)
            self.bp = self._step(self.bp, self.pos[0], self.pos[1], dt)
            self.bv = self._step(self.bv, self.vel[0], self.vel[1], dt)
        self.t = st.time
        m = 1.0 if self.vertical else 0.0
        dp = Vec3(self.bp[0], self.bp[1], self.bp[2] * m)
        dv = Vec3(self.bv[0], self.bv[1], self.bv[2] * m)
        return replace(obs, state=State(st.time, st.position + dp, st.velocity + dv))


class NoisyAccelScenario:
    """관측 가속도 = 참값 + 바이어스 b_a + 백색 노이즈(σ_a, IMU 50 Hz 격자).
    filter_tau > 0 이면 1차 저역통과(EMA) 후 출력. 참값 궤적은 그대로."""
    RATE = 50.0

    def __init__(self, scenario, sigma, bias_sigma, rng, filter_tau=0.0):
        self._s, self._sigma, self._rng, self._tau = scenario, sigma, rng, filter_tau
        self._bias = Vec3(*(rng.gauss(0, bias_sigma) for _ in range(3)))
        self._k, self._filt = None, None

    def __getattr__(self, name):
        return getattr(self._s, name)

    def _raw(self, t):
        return (self._s.acceleration_at(t) + self._bias
                + Vec3(*(self._rng.gauss(0, self._sigma) for _ in range(3))))

    def acceleration_at(self, time):
        k_now = int(math.floor(time * self.RATE + 1e-9))
        if self._k is None:
            self._k, self._filt = k_now, self._raw(k_now / self.RATE)
        dt = 1.0 / self.RATE
        alpha = 1.0 if self._tau <= 0 else 1 - math.exp(-dt / self._tau)
        while self._k < k_now:
            self._k += 1
            self._filt = self._filt + (self._raw(self._k / self.RATE) - self._filt) * alpha
        return self._filt


def measured_rates(state, a):
    """관측 v, a 로부터 coordinated-turn 선회율 ψ̇, 피치율 θ̇ [rad/s] (ccrp.motion.forecast 와 같은 식)."""
    v = state.velocity
    h, s = math.hypot(v.x, v.y), v.norm()
    if h < 0.01 or s < 0.01:
        return 0.0, 0.0
    yaw = (v.x * a.y - v.y * a.x) / (h * h)
    pitch = (a.z - v.z * v.dot(a) / (s * s)) / h
    return yaw, pitch


class SetpointPredictor:
    """PX4 궤적 setpoint(명령된 기동)를 예측 입력으로 쓰는 carrier_factory.

    명령: t_on 부터 duration 동안 일정 선회율 ψ̇_c, 피치율 θ̇_c (캠페인 기동과 같은 형태).
    관측 시각 t 에서 남은 명령 구간만큼 ManeuverCarrier 를 관측 상태에 고정해 외삽한다.
    correction_tau > 0 이면 보정형: 잔차 r = (측정 율 - 명령 율) 을 EMA(τ_c)로 걸러
    명령 율에 더한다 (명령 = 사전정보, 측정 = 추종오차 보정). 잡음은 걸러지고 기동 시작
    순간의 계단 변화는 명령이 이미 알고 있으므로 필터 지연이 생기지 않는다.
    """

    def __init__(self, t_on, duration, yaw_rate, pitch_rate, correction_tau=0.0):
        self.t_on, self.t_off = t_on, t_on + duration
        self.yaw_c, self.pitch_c = yaw_rate, pitch_rate
        self.tau = correction_tau
        self.r_yaw = self.r_pitch = 0.0
        self.last_t = None

    def command_at(self, t):
        return (self.yaw_c, self.pitch_c) if self.t_on <= t < self.t_off else (0.0, 0.0)

    def __call__(self, observation, horizon):
        state = observation.state
        t = state.time
        if self.tau > 0:
            m_yaw, m_pitch = measured_rates(state, observation.acceleration)
            c_yaw, c_pitch = self.command_at(t)
            dt = 0.05 if self.last_t is None else max(0.0, t - self.last_t)
            alpha = 1 - math.exp(-dt / self.tau) if dt > 0 else 0.0
            self.r_yaw += ((m_yaw - c_yaw) - self.r_yaw) * alpha
            self.r_pitch += ((m_pitch - c_pitch) - self.r_pitch) * alpha
            self.last_t = t
        if t >= self.t_off:
            return KinematicCarrier(state, Vec3(), horizon)
        start_delay = max(0.0, self.t_on - t)
        duration = self.t_off - max(t, self.t_on)
        return ManeuverCarrier(state, self.yaw_c + self.r_yaw, self.pitch_c + self.r_pitch,
                               duration, horizon, start_delay)


def apply_tracking_error(case, rng, rate_error_rel, onset_lag):
    """실제 기체가 명령을 완벽히 따르지 못하는 효과: 율 스케일 오차와 기동 시작 지연."""
    raw = copy.deepcopy(case["scenario"])
    motion = raw["carrier"]["motion"]
    if rate_error_rel:
        motion["yaw_rate_deg_s"] *= 1 + rng.gauss(0, rate_error_rel)
        motion["pitch_rate_deg_s"] *= 1 + rng.gauss(0, rate_error_rel)
    if onset_lag:
        motion["start_delay"] = motion.get("start_delay", 0) + onset_lag
    return raw


def _disable_logging_arrival_policy():
    import ccrp.ideal_release as ideal_release
    ideal_release.arrival_policy = lambda *a, **k: None


def make_wind_sensor(mode, seed, actual):
    """팀 센서 기반 바람 추정 (mode='team') 또는 개선안 (mode='improved': 첫 측정 초기화 + 선회 보정 + τ 2 s)."""
    from wind_study import InitWindEstimator, BiasCorrectedRig, calibrate_bias
    from ccrp.wind_sensing import SensorConfig, SensorRig, WindEstimator
    sensor_seed = seed + 49979687
    if mode == "team":
        cfg = SensorConfig()
        return SensorRig(cfg, sensor_seed), WindEstimator(cfg)
    cfg = SensorConfig(filter_tau_s=2.0)
    b_hat, _ = calibrate_bias(cfg, sensor_seed, actual.wind)
    return BiasCorrectedRig(cfg, sensor_seed, b_hat), InitWindEstimator(cfg)


def _scale_wake(wind, k):
    """PerturbedWind(base=DownwashWind) 안의 하강풍 세기만 k배."""
    if isinstance(wind, DownwashWind):
        return replace(wind, wake=replace(wind.wake, strength=wind.wake.strength * k))
    if hasattr(wind, "base"):
        return replace(wind, base=_scale_wake(wind.base, k))
    return wind


def run_case(case, seed, noise, control_period, predictor="measured", correction_tau=0.0,
             rate_error_rel=0.0, onset_lag=0.0, guidance_gain=0.7, guidance_options=None, fall_gate=None,
             wind_sensor=None, state_filter=0.0, mech_jitter=0.0, mech_bias=0.0,
             beta_scale=1.0, beta_sigma=0.0):
    if case["conditions"].get("plan_skip"):
        # 임무 계획 단계에서 거절된 시행 (예: 최저 고도를 지키면 낙하시간 제한을 못 맞춤)
        return {"profile": case["profile"], "conditions": case["conditions"], "launched": False,
                "reason": "plan_" + case["conditions"]["plan_skip"],
                "last_reason": "plan_" + case["conditions"]["plan_skip"]}
    if case["conditions"].get("fall_gate_override"):
        fall_gate = case["conditions"]["fall_gate_override"]     # 계획에서 완화한 낙하시간 게이트
    command = case["scenario"]["carrier"]["motion"]          # 명령 = 캠페인이 계획한 기동
    t0 = case["scenario"]["carrier"].get("time", 0.0)
    guided = predictor.startswith("guided")
    if guided:
        # 참값 = 명령(기동 + 유도 보정)에 지연 후 (1+ε) 배로 반응하는 기체
        scenario = from_dict(case["scenario"])
        rng = random.Random(seed + 999)
        eps_y = rng.gauss(0, rate_error_rel) if rate_error_rel else 0.0
        eps_p = rng.gauss(0, rate_error_rel) if rate_error_rel else 0.0
        t_on = t0 + command.get("start_delay", 0.0)
        truth_carrier = GuidedCarrier(scenario.carrier.initial, t_on, t_on + command.get("duration", 8.0),
                                      math.radians(command.get("yaw_rate_deg_s", 0.0)),
                                      math.radians(command.get("pitch_rate_deg_s", 0.0)),
                                      eps_y, eps_p, onset_lag, scenario.carrier.horizon)
        scenario = replace(scenario, carrier=truth_carrier)
    else:
        truth_raw = apply_tracking_error(case, random.Random(seed + 999), rate_error_rel, onset_lag)
        scenario = from_dict(truth_raw)                      # 참값 = 추종오차가 섞인 실제 기동
    if isinstance(fall_gate, dict):
        fall_gate = fall_gate.get(case["profile"])
    if fall_gate:
        scenario = replace(scenario, solver=FallLimitedSolver(fall_gate, scenario.solver.config,
                                                              scenario.solver.integrator))
    if noise.get("accel_sigma", 0) or noise.get("accel_bias_sigma", 0):
        scenario = NoisyAccelScenario(scenario, noise.get("accel_sigma", 0),
                                      noise.get("accel_bias_sigma", 0), random.Random(seed + 7777),
                                      noise.get("accel_filter_tau", 0))
    actual, _ = perturbed_model(scenario.dynamics, random.Random(seed + 32452843),
                                noise.get("wind_sigma", 0), noise.get("gust_sigma", 0),
                                noise.get("gust_period_s", 2), scenario.carrier.initial.time)
    # 실제 화물의 탄도 계수 오차: 가속도는 C_dA/m 비로만 정해지므로 β = C_dA/m 배율 하나로 표현
    #   β_actual = β_model · k,  k = beta_scale · (1 + N(0, beta_sigma))   (솔버 모델은 그대로)
    k_beta = beta_scale * (1.0 + random.Random(seed + 515151).gauss(0.0, beta_sigma)) if beta_sigma else beta_scale
    if k_beta != 1.0:
        actual = replace(actual, cda=actual.cda * k_beta)
    k_wake = noise.get("downwash_truth_scale", 1.0)
    if k_wake != 1.0:
        actual = replace(actual, wind=_scale_wake(actual.wind, k_wake))
    estimated = initial_wind_model(scenario.raw, scenario.dynamics)
    if noise.get("downwash_unmodeled"):
        # 계획·예측은 하강풍을 모름 (실제 낙하에만 하강풍)
        estimated = replace(estimated, wind=ambient_of(estimated.wind))
    rig = estimator = None
    if wind_sensor:
        _disable_logging_arrival_policy()
        rig, estimator = make_wind_sensor(wind_sensor, seed, actual)
    context = {"now": scenario.carrier.initial.time, "release_due": None, "done": False}

    def actuate(reservation):
        context["release_due"] = reservation.release_at
        context["planned"] = calculated_state(controller.last_solution, reservation)
        context["solution"] = controller.last_solution.summary()

    if predictor == "measured":
        factory = lambda obs, h: scenario.predict(obs, h)                    # noqa: E731
    elif guided:
        t_on = t0 + command.get("start_delay", 0.0)
        factory = GuidedSetpointPredictor(
            truth_carrier, t_on, t_on + command.get("duration", 8.0),
            math.radians(command.get("yaw_rate_deg_s", 0.0)), math.radians(command.get("pitch_rate_deg_s", 0.0)),
            scenario.solver, estimated, scenario.target, scenario.terrain, scenario.delta_v,
            scenario.raw.get("lab_release_window"), correction_tau, onset_lag,
            gain=guidance_gain, enabled=(predictor == "guided"), **(guidance_options or {}))
    elif predictor == "oracle":
        # 대조군: 참값 기동을 완벽히 아는 예측기 (관측 시각 이후 참값 궤적 그대로)
        factory = lambda obs, h: scenario.carrier                            # noqa: E731
    else:
        factory = SetpointPredictor(t0 + command.get("start_delay", 0.0), command.get("duration", 8.0),
                                    math.radians(command.get("yaw_rate_deg_s", 0.0)),
                                    math.radians(command.get("pitch_rate_deg_s", 0.0)),
                                    correction_tau if predictor == "setpoint_corrected" else 0.0)
    executor = Executor("offline", actuate, ExecutorConfig(late_tolerance=0.005, contact_timeout=0.5))
    controller = Controller(scenario.solver, executor, estimated, scenario.target, scenario.terrain,
                            scenario.delta_v, scenario.controller_config,
                            carrier_factory=factory,
                            # 팀 기본값 enforce=False 라 기록용(25회 몬테카를로/주기)이므로 센서 모드에서는 끔
                            arrival_policy=None if wind_sensor else arrival_policy(scenario.raw, noise, seed),
                            clock=lambda: context["now"],
                            release_window=scenario.raw.get("lab_release_window"))
    if guided:
        factory.dynamics_source = controller
    if noise.get("corr_pos") or noise.get("corr_vel"):
        corr = CorrelatedObsNoise(random.Random(seed + 31337), tuple(noise.get("corr_pos") or (0.0, 1.0)),
                                  tuple(noise.get("corr_vel") or (0.0, 1.0)), noise.get("corr_vertical", True))
        raw_update_c = controller.update
        controller.update = lambda now, obs: raw_update_c(now, corr(obs))
    if state_filter:
        filt = StateFilter(noise.get("position_sigma", 0), noise.get("velocity_sigma", 0), state_filter)
        raw_update = controller.update
        controller.update = lambda now, obs: raw_update(now, filt(obs))
    manifest = {"noise": {"position_sigma": noise.get("position_sigma", 0),
                          "velocity_sigma": noise.get("velocity_sigma", 0)},
                "control_period": control_period, "seed": seed}
    plan_exact_events(scenario, actual, manifest, random.Random(seed), context, controller, executor,
                      Journal(), [], [], [], wind_sensor=rig, wind_estimator=estimator)
    row = {"profile": case["profile"], "conditions": case["conditions"]}
    if estimator is not None and context.get("planned") is not None:
        t_r, t_f = context["planned"].time, context["solution"]["t_fall"]
        w_fall = Vec3()
        for k in range(40):
            w_fall = w_fall + actual.wind(t_r + t_f * (k + 0.5) / 40, context["planned"].position) * (1 / 40)
        w_hat = controller.dynamics.wind(t_r, context["planned"].position)
        row["wind_error_fall"] = (w_hat - w_fall).values()
    if guided:
        last = factory.log[-1] if factory.log else {}
        row["guidance"] = {"u_final": factory.u, "frozen": factory.frozen, "updates": len(factory.u_hist) - 1,
                           "last_e_y": last.get("e_y"), "max_abs_u": max(abs(u) for u in factory.u_hist),
                           "last_update_t": factory.u_hist_t[-1] if len(factory.u_hist_t) > 1 else None}
    planned = context.get("planned")
    if planned is None:
        reasons = [e["reason"] for e in controller.events]
        row.update(launched=False, reason=(context.get("result") or {}).get("status"),
                   last_reason=reasons[-1] if reasons else None)
        return row
    # 투하 기구 타이밍 오차: 실제 분리 시각 t_sep = t_r + δt,  δt ~ N(μ_t, σ_t²)
    # (컨트롤러는 공칭 기계 지연을 보상하므로 δt 는 공칭값에서 벗어난 편차)
    dt_mech = 0.0
    if mech_jitter or mech_bias:
        dt_mech = mech_bias + random.Random(seed + 424242).gauss(0.0, mech_jitter)
    t_sep = planned.time + dt_mech
    truth = scenario.carrier.state_at(t_sep)
    truth_release = State(t_sep, truth.position, truth.velocity + scenario.delta_v)
    target = scenario.target
    out = {}
    for name, start in (("ideal", planned), ("truth", truth_release)):
        status, arrival = reference_flight(start, actual, target.surface, scenario.terrain, 0.002,
                                           carrier_state=truth)
        along, across = target.path_errors(arrival.position)
        out[name] = {"status": status, "e_along": along, "e_across": across,
                     "radius": math.hypot(along, across),
                     "hit": status == "target" and target.contains(arrival.position)}
    # 진단: 솔버 자체 오차 — 예측 투하 상태를 '추정' 동역학으로 낙하시킨 착지 오차 (0 이어야 정상)
    st_e, arr_e = reference_flight(planned, controller.dynamics, target.surface, scenario.terrain, 0.002,
                                   carrier_state=truth)
    if arr_e is not None:
        a_e, c_e = target.path_errors(arr_e.position)
        out["ideal_est"] = {"status": st_e, "e_along": a_e, "e_across": c_e}
        sol = controller.last_solution
        if sol is not None and sol.flight is not None:
            a_s, c_s = target.path_errors(sol.flight.end.position)
            out["ideal_est"].update(sol_now=sol.now, sol_along=a_s, sol_across=c_s,
                                    sol_release_t=sol.flight.release.time,
                                    sol_wind=controller.dynamics.wind(sol.now, planned.position).values())
    if guided and row["guidance"]["last_update_t"] is not None:
        row["guidance"]["last_update_before_release_s"] = planned.time - row["guidance"]["last_update_t"]
    row.update(launched=True, release_time=planned.time, ideal=out["ideal"], truth=out["truth"],
               ideal_est=out.get("ideal_est"), mech_dt=dt_mech, beta_k=k_beta,
               forecast_pos_err=(planned.position - truth.position).norm(),
               forecast_vel_err=(planned.velocity - truth.velocity - scenario.delta_v).norm(),
               t_fall=context["solution"]["t_fall"],
               maneuver_elapsed=planned.time - case["conditions"]["lead_in_s"])
    return row


def summarize(rows):
    by = defaultdict(list)
    for r in rows:
        by[r["profile"]].append(r)
    table = {}
    for profile in PROFILES:
        group = by.get(profile, [])
        if not group:
            continue
        launched = [r for r in group if r["launched"]]
        entry = {"n": len(group), "launched": len(launched),
                 "withheld": {k: sum(1 for r in group if not r["launched"] and r.get("last_reason") == k)
                              for k in {r.get("last_reason") for r in group if not r["launched"]}}}
        for mode in ("ideal", "truth"):
            radii = sorted(r[mode]["radius"] for r in launched)
            if not radii:
                continue
            entry[mode] = {"hit": sum(r[mode]["hit"] for r in launched) / len(launched),
                           "mean_along": statistics.mean(r[mode]["e_along"] for r in launched),
                           "mean_across": statistics.mean(r[mode]["e_across"] for r in launched),
                           "median_r": radii[len(radii) // 2],
                           "p95_r": radii[min(len(radii) - 1, int(0.95 * len(radii)))],
                           "max_r": radii[-1]}
        if launched:
            entry["max_forecast_vel_err"] = max(r["forecast_vel_err"] for r in launched)
        table[profile] = entry
    return table


def print_table(table):
    print("| 자세 | 투하/전체 | 모드 | 명중률 | 진행 평균 | 횡 평균 | 중앙 r | p95 r | 최대 r |")
    print("|---|---|---|---|---|---|---|---|---|")
    for profile, e in table.items():
        for mode in ("ideal", "truth"):
            if mode not in e:
                continue
            m = e[mode]
            print(f"| {profile} | {e['launched']}/{e['n']} | {mode} | {100*m['hit']:.0f}% | "
                  f"{m['mean_along']:+.3f} | {m['mean_across']:+.3f} | {m['median_r']:.3f} | "
                  f"{m['p95_r']:.3f} | {m['max_r']:.3f} |")
        if e["withheld"]:
            print(f"| {profile} | 보류 사유 | {e['withheld']} | | | | | | |")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--trials", type=int, default=60)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--profiles", nargs="*", default=list(PROFILES))
    ap.add_argument("--prediction-kind", default="coordinated_rates")
    ap.add_argument("--position-sigma", type=float, default=0.0)
    ap.add_argument("--velocity-sigma", type=float, default=0.0)
    ap.add_argument("--wind-sigma", type=float, default=0.0)
    ap.add_argument("--accel-sigma", type=float, default=0.0, help="관측 가속도 백색 노이즈 [m/s²]")
    ap.add_argument("--accel-bias-sigma", type=float, default=0.0, help="관측 가속도 바이어스 [m/s²]")
    ap.add_argument("--accel-filter-tau", type=float, default=0.0, help="가속도 저역통과 시상수 [s]")
    ap.add_argument("--predictor", choices=("measured", "setpoint", "setpoint_corrected", "oracle", "guided", "guided_off"),
                    default="measured", help="기체 궤적 예측 입력")
    ap.add_argument("--correction-tau", type=float, default=0.5, help="setpoint_corrected 잔차 필터 [s]")
    ap.add_argument("--rate-error-rel", type=float, default=0.0, help="실제 율/명령 율 상대오차 σ")
    ap.add_argument("--onset-lag", type=float, default=0.0, help="실제 기동 시작 지연 [s]")
    ap.add_argument("--guidance-gain", type=float, default=0.7, help="횡방향 유도 Newton 이득 k")
    ap.add_argument("--guidance-deadband", type=float, default=0.03, help="선회 구간 불감대 [m]")
    ap.add_argument("--guidance-deadband-straight", type=float, default=None, help="직선 구간 불감대 [m]")
    ap.add_argument("--guidance-freeze", type=float, default=0.35, help="u 동결 t_go [s]")
    ap.add_argument("--correction-mode", choices=("additive", "multiplicative"), default="additive",
                    help="guided 예측기 추종오차 보정 방식")
    ap.add_argument("--fall-gate", type=float, default=None, help="안전 게이트 t_f,max [s]")
    ap.add_argument("--plan-fall-max", type=float, default=None,
                    help="임무 계획: 공칭 t_f 가 이 값 이하가 되도록 초기 고도를 낮춤 [s]")
    ap.add_argument("--plan-pull-window", action="store_true",
                    help="임무 계획: 고도를 낮추기 전에 공칭 투하 시점을 기동(상승) 초반으로 당김")
    ap.add_argument("--plan-pull-margin", type=float, default=0.4,
                    help="당긴 투하 시각 = 투하 창 시작 + 이 값 [s]")
    ap.add_argument("--plan-pull-margins", nargs="*", default=None, metavar="PROFILE=SEC",
                    help="자세별 여유값 (예: climb=0.8 pitch_up=0.8 turn_climb=0.6). 지정 안 한 자세는 --plan-pull-margin")
    ap.add_argument("--profile-fall-gate", nargs="*", default=None, metavar="PROFILE=SEC",
                    help="자세별 낙하시간 게이트 (예: turn_climb=2.5). 계획 목표는 0.9 배")
    ap.add_argument("--plan-fallback", nargs="*", metavar="PROFILE=TMAX:MARGIN",
                    help="창 당김 계획 불가 시 차례로 시도할 완화 (낙하시간 목표:여유)")
    ap.add_argument("--state-filter", type=float, default=0.0, metavar="SIGMA_A",
                    help="관측 위치·속도 칼만 필터 (가속도 공정잡음 σ_a [m/s²], 0=끔)")
    ap.add_argument("--plan-lead-in", nargs="*", metavar="PROFILE=SEC,SEC,...",
                    help="창 당김·폴백 모두 불가 시 접근 구간을 이 길이들로 차례로 줄여 재계획")
    ap.add_argument("--mech-jitter", type=float, default=0.0, metavar="SIGMA_S",
                    help="투하 기구 분리 시각 지터 σ_t [s]")
    ap.add_argument("--mech-bias", type=float, default=0.0, metavar="MU_S",
                    help="투하 기구 지연의 보상 안 된 고정 편향 μ_t [s]")
    ap.add_argument("--beta-scale", type=float, default=1.0,
                    help="실제 화물 탄도 계수 β=C_dA/m 의 고정 배율 (모델 대비, 질량 +10%%는 1/1.1)")
    ap.add_argument("--beta-sigma", type=float, default=0.0,
                    help="투하마다 무작위로 바뀌는 β 의 상대 표준편차")
    ap.add_argument("--only-run", nargs="*", help="이 자세만 실행 (케이스 생성은 전체와 동일)")
    ap.add_argument("--guidance-from-start", action="store_true", help="횡방향 유도를 기동 전 접근 구간부터 켬")
    ap.add_argument("--plan-heading", type=float, default=None,
                    help="투하 시점 진행 방위를 평균풍 방향 기준 Δψ[deg]로 계획 (0=뒷바람, 90=옆바람, 180=맞바람)")
    ap.add_argument("--plan-speed", default=None,
                    help="대지 속도 V_g 고정 [m/s], 'wind+X' (= |평균풍| + X), "
                         "'auto[:K:VMIN:VMAX]' (= clip(K·|평균풍|, VMIN, VMAX), 기본 1.9:3.5:9)")
    ap.add_argument("--plan-alt", nargs=2, metavar=("HEADING", "SPEED"), action="append", default=None,
                    help="1순위 진입(--plan-heading/--plan-speed)이 최저 고도 때문에 계획 불가(plan_skip)인 시행만 "
                         "이 진입으로 다시 계획. 여러 번 주면 차례로 시도. 예: --plan-heading 180 --plan-speed air:7 "
                         "--plan-alt 135 air:7 --plan-alt 0 auto:1.4")
    ap.add_argument("--plan-only", action="store_true", help="임무 계획 결과만 출력하고 종료")
    ap.add_argument("--plan-min-height", type=float, default=2.0,
                    help="임무 계획 최저 고도 [m] (접근 시작 고도 하한; 상승 계열은 이 위에서 상승)")
    ap.add_argument("--min-height-policy", choices=["lower", "relax", "skip"], default="lower",
                    help="최저 고도에서 낙하시간 계획 불가 시: lower=기존(그대로 하한 고도), "
                         "relax=낙하시간 목표·게이트 완화, skip=투하 거절")
    ap.add_argument("--plan-wind-error", type=float, nargs=2, default=None, metavar=("SIG_DEG", "SIG_MS"),
                    help="계획(방위·속도 선택)용 평균풍에 방향 N(0,σθ[deg])·세기 N(0,σm[m/s]) 오차")
    ap.add_argument("--random-wind", type=float, default=None, metavar="A",
                    help="시행마다 수평 평균풍을 E, N 각각 U(-A, A) 로 무작위 (수직 0)")
    ap.add_argument("--wind-mean", type=float, nargs=2, default=None, help="평균 바람 E N [m/s]")
    ap.add_argument("--corr-pos", type=float, nargs=2, metavar=("SIGMA_M", "TAU_S"), default=None,
                    help="상관 위치 관측 오차 (Gauss-Markov σ, τ)")
    ap.add_argument("--corr-vel", type=float, nargs=2, metavar=("SIGMA_MS", "TAU_S"), default=None,
                    help="상관 속도 관측 오차 (Gauss-Markov σ, τ)")
    ap.add_argument("--corr-horizontal-only", action="store_true", help="상관 오차를 수평 성분에만")
    ap.add_argument("--gust-sigma", type=float, default=0.0, help="돌풍 크기 [m/s]")
    ap.add_argument("--gust-period", type=float, default=2.0)
    ap.add_argument("--wind-sensor", choices=("off", "team", "improved"), default="off",
                    help="센서 기반 바람 추정 (off: 참 평균바람 + --wind-sigma 편향)")
    ap.add_argument("--control-period", type=float, default=0.05)
    ap.add_argument("--payload", type=float, nargs=2, metavar=("MASS_KG", "CDA_M2"), default=None,
                    help="화물 질량·항력면적 (기본 0.5 kg, 0.042 m²; PQ3 자선: 0.63 kg, 약 0.035 m²)")
    ap.add_argument("--height-range", type=float, nargs=2, metavar=("LO", "HI"), default=None,
                    help="진입 시작 고도 범위 [m] (기본 10~60)")
    ap.add_argument("--downwash", type=float, nargs=2, metavar=("CARRIER_MASS_KG", "DISK_AREA_M2"), default=None,
                    help="운반기 로터 하강풍(ccrp.downwash.RotorWake)을 켬. 추력 = 질량·g, 디스크 면적 합")
    ap.add_argument("--downwash-unmodeled", action="store_true",
                    help="실제 낙하에만 하강풍을 넣고 계획·예측 모델은 하강풍을 모름")
    ap.add_argument("--downwash-truth-scale", type=float, default=1.0,
                    help="실제 하강풍 세기 배율 (모델 대비, 모델 오차)")
    ap.add_argument("--base", help="기본 시나리오 JSON (없으면 내장 BASE)")
    ap.add_argument("--out")
    args = ap.parse_args()

    base = json.loads(Path(args.base).read_text()) if args.base else copy.deepcopy(BASE)
    if args.wind_mean:
        base["wind"] = [args.wind_mean[0], args.wind_mean[1], 0.0]
    if args.wind_sensor != "off":
        base["wind_input_mode"] = "sensor"
    if args.payload:
        base["payload"] = dict(base.get("payload", {}), mass=args.payload[0], cda=args.payload[1])
    campaign = {"profiles": args.profiles, "prediction_kind": args.prediction_kind}
    if args.random_wind is not None:
        # 시행별 평균풍 w̄ = (U(−A, A), U(−A, A), 0)  (실제 바람 = w̄ + 돌풍, 계획기는 w̄ 를 안다고 가정)
        a = args.random_wind
        campaign.update(randomize_wind=True, ranges={"wind_e": [-a, a], "wind_n": [-a, a], "wind_u": [0.0, 0.0]})
    if args.height_range:
        campaign.setdefault("ranges", {})["height_agl"] = list(args.height_range)
    if args.downwash:
        base["downwash"] = {"carrier_mass_kg": args.downwash[0], "disk_area_m2": args.downwash[1]}
    cases = make_cases(base, campaign, args.trials, args.seed)
    fall_gate, plan_max = args.fall_gate, args.plan_fall_max
    if args.profile_fall_gate:
        over = {k: float(v) for k, v in (x.split("=") for x in args.profile_fall_gate)}
        fall_gate = {p: over.get(p, args.fall_gate) for p in PROFILES}
        plan_max = {p: (0.9 * over[p] if p in over else args.plan_fall_max) for p in PROFILES}
    fallback = {}
    for x in args.plan_fallback or []:
        prof, spec = x.split("=")
        t_fb, m_fb = spec.split(":")
        fallback.setdefault(prof, []).append((float(t_fb), float(m_fb)))
    cases_raw = cases
    if args.plan_fall_max:
        cases = plan_fall_time(base, campaign, cases, args.trials, args.seed, plan_max,
                               pull_window=args.plan_pull_window,
                               pull_margin=({**{p: args.plan_pull_margin for p in PROFILES},
                                             **{k: float(v) for k, v in (x.split("=") for x in args.plan_pull_margins)}}
                                            if args.plan_pull_margins else args.plan_pull_margin),
                               fallback=fallback,
                               lead_options={k: [float(x) for x in v.split(",")]
                                             for k, v in (x.split("=") for x in args.plan_lead_in or [])},
                               heading_rel=args.plan_heading, plan_speed=args.plan_speed,
                               plan_wind_err=args.plan_wind_error,
                               h_min=args.plan_min_height, floor_policy=args.min_height_policy)
    if args.plan_fall_max:
        plan_kw = dict(pull_window=args.plan_pull_window,
                       pull_margin=({**{p: args.plan_pull_margin for p in PROFILES},
                                     **{k: float(v) for k, v in (x.split("=") for x in args.plan_pull_margins)}}
                                    if args.plan_pull_margins else args.plan_pull_margin),
                       fallback=fallback,
                       lead_options={k: [float(x) for x in v.split(",")]
                                     for k, v in (x.split("=") for x in args.plan_lead_in or [])},
                       plan_wind_err=args.plan_wind_error,
                       h_min=args.plan_min_height, floor_policy=args.min_height_policy)
    if args.plan_fall_max and args.plan_alt:
        # 맞바람 우선 → 계획 불가 시행만 대체 진입을 차례로: 같은 난수열이라 바람·고도 조건은 그대로
        for hd, sp in args.plan_alt:
            sp, _, vz = sp.partition("@vz")        # 예: air:7@vz2.0 → 상승률 V_z ≤ 2.0 m/s 로 제한
            skipped = {i for i, c in enumerate(cases) if c["conditions"].get("plan_skip")}
            if not skipped:
                break
            alt = plan_fall_time(base, campaign, cases_raw, args.trials, args.seed, plan_max,
                                 heading_rel=float(hd), plan_speed=sp, only=skipped,
                                 climb_max=float(vz) if vz else None, **plan_kw)
            for i in skipped:
                alt[i]["conditions"]["plan_alt"] = [float(hd), sp] + ([float(vz)] if vz else [])
                cases[i] = alt[i]
            print(f"대체 진입 계획 {len(skipped)}건 (Δψ {hd}°, {sp}), "
                  f"여전히 불가 {sum(1 for i in skipped if cases[i]['conditions'].get('plan_skip'))}건",
                  file=sys.stderr)
    if args.plan_only:
        # 계획 결과만 출력 (시뮬레이션 없이): 시행별 계획 고도·완화·거절 여부
        for c in cases:
            k = c["conditions"]
            print(json.dumps({"profile": c["profile"], "trial": k["trial"], "h0": round(k["height_agl"], 2),
                              "from": k.get("planned_from_height"), "lead": round(k["lead_in_s"], 2),
                              "Vz": round(k["climb_speed"], 2), "tf_nom": round(nominal_fall_time(c), 3),
                              **{x: k.get(x) for x in ("plan_fallback", "plan_lead_in", "plan_relaxed_tf",
                                                       "fall_gate_override", "plan_relaxed_lead", "plan_skip", "plan_alt")}},
                             ensure_ascii=False))
        return
    noise = {"position_sigma": args.position_sigma, "velocity_sigma": args.velocity_sigma,
             "wind_sigma": args.wind_sigma, "accel_sigma": args.accel_sigma,
             "accel_bias_sigma": args.accel_bias_sigma, "accel_filter_tau": args.accel_filter_tau,
             "gust_sigma": args.gust_sigma, "gust_period_s": args.gust_period,
             "corr_pos": args.corr_pos, "corr_vel": args.corr_vel, "corr_vertical": not args.corr_horizontal_only,
             "downwash_unmodeled": args.downwash_unmodeled, "downwash_truth_scale": args.downwash_truth_scale}
    rows = []
    for i, case in enumerate(cases):
        if args.only_run and case["profile"] not in args.only_run:
            continue                                     # 케이스 생성·난수열은 그대로, 실행만 생략
        rows.append(run_case(case, args.seed + i, noise, args.control_period, args.predictor,
                             args.correction_tau, args.rate_error_rel, args.onset_lag, args.guidance_gain,
                             {"deadband": args.guidance_deadband,
                              "deadband_straight": args.guidance_deadband_straight,
                              "t_freeze": args.guidance_freeze,
                              "correction_mode": args.correction_mode,
                              "from_start": args.guidance_from_start}, fall_gate,
                             None if args.wind_sensor == "off" else args.wind_sensor, args.state_filter,
                             args.mech_jitter, args.mech_bias, args.beta_scale, args.beta_sigma))
        print(f"\r{i+1}/{len(cases)}", end="", file=sys.stderr, flush=True)
    print(file=sys.stderr)
    table = summarize(rows)
    print_table(table)
    if args.out:
        out = Path(args.out)
        out.mkdir(parents=True, exist_ok=True)
        (out / "rows.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
        (out / "summary.json").write_text(json.dumps(table, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
