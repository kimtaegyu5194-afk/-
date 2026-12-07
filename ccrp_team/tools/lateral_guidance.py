"""선회 투하용 예측 기반 횡방향 유도 (오프라인 하네스 전용).

CCRP 는 '언제 놓을지'(진행방향)만 정한다. 선회 중 기체가 명령 선회율을 정확히 따르지
못하면 예측 착지점(IP) 곡선 자체가 그물을 지나지 않아 타이밍으로는 못 맞춘다.
여기서는 선회율 보정량 u 를 매 주기 갱신해 IP 의 횡방향 오차 e_y 를 0 으로 만든다.

  ψ̇_cmd(t) = ψ̇_c(t) + u(t)

  1) 현재 u 를 투하 시점까지 유지한다고 보고 CCRP 솔버로 진행방향 근(along = 0)을 찾고,
     그때의 횡방향 오차 e_y(u) 를 얻는다.
  2) 수치 미분 ∂e_y/∂u ≈ [e_y(u+δ) − e_y(u)] / δ 로 Newton 갱신:
        u ← sat(u − k · e_y / (∂e_y/∂u))
  3) t_go < t_freeze 이면 u 를 고정한다 (투하 예약 동결 이후 명령 변화가 궤적을 바꾸지 않도록).

참값 기체(GuidedCarrier)는 명령을 지연 Δt_lag 후 (1+ε) 배로 따라간다.
"""
from bisect import bisect_right
from dataclasses import replace
import math

from ccrp.motion import ManeuverCarrier
from ccrp.physics import KinematicCarrier
from ccrp.solver import ReleaseSolver
from ccrp.types import State, Vec3


class GuidedCarrier:
    """명령에 반응하는 참값 기체. 속력 V 일정, 비행경로각 γ, 방위각 ψ 를 적분한다.

    ψ̇_true(t) = (1+ε_ψ)·[ψ̇_c·1{t_on ≤ t−lag < t_off} + u(t−lag)]
    γ̇_true(t) = (1+ε_θ)·θ̇_c·1{t_on ≤ t−lag < t_off}
    """

    def __init__(self, initial, t_on, t_off, yaw_c, pitch_c, eps_yaw=0.0, eps_pitch=0.0,
                 lag=0.0, horizon=30.0, dt=0.002):
        self.initial, self.horizon = initial, horizon
        self.t_on, self.t_off = t_on, t_off
        self.yaw_c, self.pitch_c = yaw_c, pitch_c
        self.k_yaw, self.k_pitch, self.lag, self.dt = 1 + eps_yaw, 1 + eps_pitch, lag, dt
        v = initial.velocity
        self.speed = v.norm()
        self.cmd_t, self.cmd_u = [-math.inf], [0.0]
        gamma, psi = math.atan2(v.z, math.hypot(v.x, v.y)), math.atan2(v.y, v.x)
        p = initial.position
        self.hist = [(initial.time, (p.x, p.y, p.z), gamma, psi)]
        self.times = [initial.time]

    # ---- 명령
    def set_command(self, t, u):
        if u != self.cmd_u[-1]:
            self.cmd_t.append(t)
            self.cmd_u.append(u)

    def _u_at(self, t):
        return self.cmd_u[bisect_right(self.cmd_t, t) - 1]

    def rates(self, t):
        tc = t - self.lag
        active = self.t_on <= tc < self.t_off
        yaw = self.k_yaw * ((self.yaw_c if active else 0.0) + self._u_at(tc))
        pitch = self.k_pitch * (self.pitch_c if active else 0.0)
        return yaw, pitch

    # ---- 적분
    def _step(self, t, p, gamma, psi, h):
        yaw, pitch = self.rates(t + h / 2)
        gm, pm = gamma + pitch * h / 2, psi + yaw * h / 2
        s = self.speed
        v = (s * math.cos(gm) * math.cos(pm), s * math.cos(gm) * math.sin(pm), s * math.sin(gm))
        return (t + h, (p[0] + v[0] * h, p[1] + v[1] * h, p[2] + v[2] * h),
                gamma + pitch * h, psi + yaw * h)

    def _advance(self, t_end):
        while self.hist[-1][0] < t_end - 1e-12:
            t, p, g, s = self.hist[-1]
            self.hist.append(self._step(t, p, g, s, min(self.dt, t_end - t)))
            self.times.append(self.hist[-1][0])

    def _sample(self, time):
        if time > self.hist[-1][0]:
            self._advance(time)
            return self.hist[-1]
        i = max(0, bisect_right(self.times, time) - 1)
        t, p, g, s = self.hist[i]
        return self._step(t, p, g, s, time - t) if time > t else self.hist[i]

    def state_at(self, time):
        _, p, gamma, psi = self._sample(time)
        s = self.speed
        v = Vec3(s * math.cos(gamma) * math.cos(psi), s * math.cos(gamma) * math.sin(psi),
                 s * math.sin(gamma))
        return State(time, Vec3(*p), v)

    def acceleration_at(self, time):
        _, _, gamma, psi = self._sample(time)
        yaw, pitch = self.rates(time)
        s = self.speed
        return Vec3(s * (-pitch * math.sin(gamma) * math.cos(psi) - yaw * math.cos(gamma) * math.sin(psi)),
                    s * (-pitch * math.sin(gamma) * math.sin(psi) + yaw * math.cos(gamma) * math.cos(psi)),
                    s * pitch * math.cos(gamma))


class TwoPhaseCarrier:
    """기동 전 접근 구간에서도 u 를 반영하는 예측 carrier.

    [t, t_on): ψ̇ = u (직선 + 보정 선회),  [t_on, t_off): ψ̇ = ψ̇_c + u, θ̇ = θ̇_c,  이후 직선.
    """

    def __init__(self, state, u_yaw, yaw, pitch, start, duration, horizon):
        self.initial, self.horizon, self.start = state, horizon, start
        self.first = ManeuverCarrier(state, u_yaw, 0.0, start, horizon, 0.0)
        self.second = ManeuverCarrier(self.first.state_at(state.time + start), yaw, pitch, duration,
                                      max(horizon - start, 1e-6), 0.0)

    def state_at(self, time):
        if time - self.initial.time < self.start:
            return self.first.state_at(time)
        return self.second.state_at(time)

    def acceleration_at(self, time):
        if time - self.initial.time < self.start:
            return self.first.acceleration_at(time)
        return self.second.acceleration_at(time)


def measured_rates(state, a):
    v = state.velocity
    h, s = math.hypot(v.x, v.y), v.norm()
    if h < 0.01 or s < 0.01:
        return 0.0, 0.0
    return (v.x * a.y - v.y * a.x) / (h * h), (a.z - v.z * v.dot(a) / (s * s)) / h


class GuidedSetpointPredictor:
    """setpoint(+잔차 보정) 예측기 + 예측 기반 횡방향 유도.

    carrier_factory(observation, horizon) 인터페이스를 따르며, 호출될 때마다
    (1) 잔차 r̂ 갱신, (2) 유도 갱신 → 참값 기체에 명령 전달, (3) 예측 carrier 반환.
    """

    def __init__(self, truth, t_on, t_off, yaw_c, pitch_c, solver, dynamics, target, terrain, delta_v,
                 release_window=None, correction_tau=0.5, assumed_lag=0.1, gain=0.7, u_max=0.15,
                 step_max=0.05, delta_u=0.01, deadband=0.03, t_freeze=0.35, enabled=True,
                 deadband_straight=None, correction_mode="additive", min_rate=0.05, eps_max=0.3,
                 from_start=False):
        self.truth = truth
        self.from_start = from_start      # True: 기동 전 접근 구간부터 유도
        self.t_on, self.t_off, self.yaw_c, self.pitch_c = t_on, t_off, yaw_c, pitch_c
        cfg = replace(solver.config, enforce_arrival_limits=False)
        self.solver = ReleaseSolver(cfg, solver.integrator)
        self.dynamics, self.target, self.terrain, self.delta_v = dynamics, target, terrain, delta_v
        self.window = release_window
        self.tau, self.lag = correction_tau, assumed_lag
        self.gain, self.u_max, self.step_max, self.delta_u = gain, u_max, step_max, delta_u
        self.deadband, self.t_freeze, self.enabled = deadband, t_freeze, enabled
        # 공칭 선회가 없는 구간(직선)의 불감대. None 이면 deadband 와 같음.
        self.deadband_straight = deadband if deadband_straight is None else deadband_straight
        self.u = 0.0
        self.u_hist_t, self.u_hist = [-math.inf], [0.0]
        self.r_yaw = self.r_pitch = 0.0          # additive: r̂ [rad/s]
        self.e_yaw = self.e_pitch = 0.0          # multiplicative: ε̂ (실제/명령 − 1)
        # additive: ψ̇_pred = ψ̇_cmd + r̂ (명령이 0 이어도 잡음이 그대로 들어감)
        # multiplicative: ψ̇_pred = (1 + ε̂)·ψ̇_cmd, ε̂ 는 |ψ̇_cmd| ≥ min_rate 일 때만 갱신
        if correction_mode not in ("additive", "multiplicative"):
            raise ValueError("correction_mode must be additive or multiplicative")
        self.mode, self.min_rate, self.eps_max = correction_mode, min_rate, eps_max
        self.last_t = None
        self.frozen = False
        self.log = []

    def _deadband_at(self, t):
        turning = self.t_on <= t < self.t_off and abs(self.yaw_c) > 1e-9
        return self.deadband if turning else self.deadband_straight

    def command_at(self, t):
        active = self.t_on <= t < self.t_off
        u = self.u_hist[bisect_right(self.u_hist_t, t) - 1]
        return (self.yaw_c if active else 0.0) + u, (self.pitch_c if active else 0.0)

    def _pred(self, yaw_cmd, pitch_cmd):
        if self.mode == "multiplicative":
            return (1 + self.e_yaw) * yaw_cmd, (1 + self.e_pitch) * pitch_cmd
        return yaw_cmd + self.r_yaw, pitch_cmd + self.r_pitch

    def _carrier(self, state, horizon, u):
        t = state.time
        if t >= self.t_off:
            # 공칭 기동 종료 후에는 보정량 u 만으로 선회 (유도가 계속 작동할 수 있도록)
            yaw, _ = self._pred(u, 0.0)
            if abs(yaw) < 1e-12:
                return KinematicCarrier(state, Vec3(), horizon)
            return ManeuverCarrier(state, yaw, 0.0, horizon, horizon, 0.0)
        start = max(0.0, self.t_on - t)
        if start > 0 and self.from_start:
            # 기동 전 + 접근 구간 유도: 접근 구간에도 u 가 들어간다고 예측
            u_yaw, _ = self._pred(u, 0.0)
            yaw, pitch = self._pred(self.yaw_c + u, self.pitch_c)
            return TwoPhaseCarrier(state, u_yaw, yaw, pitch, start, self.t_off - self.t_on, horizon)
        if start > 0:
            # 기동 전: 직선 구간 뒤에 기동이 시작된다고 예측 (u 는 기동 구간에서만 사용)
            yaw, pitch = self._pred(self.yaw_c, self.pitch_c)
            return ManeuverCarrier(state, yaw, pitch, self.t_off - self.t_on, horizon, start)
        yaw, pitch = self._pred(self.yaw_c + u, self.pitch_c)
        return ManeuverCarrier(state, yaw, pitch, self.t_off - t, horizon, 0.0)

    def _lateral_error(self, state, horizon, u):
        options = {} if self.window is None else {"release_window": self.window}
        # 센서 바람 모드: 컨트롤러가 매 주기 갱신하는 추정 바람을 그대로 쓴다
        dynamics = self.dynamics_source.dynamics if getattr(self, "dynamics_source", None) else self.dynamics
        sol = self.solver.solve(state.time, self._carrier(state, horizon, u), dynamics, self.target,
                                self.terrain, self.delta_v, **options)
        if sol.release is None or sol.across_error is None or sol.status not in ("ready", "cross_track",
                                                                                  "arrival_error"):
            return None, None
        return sol.across_error, sol.t_go

    def __call__(self, observation, horizon):
        state = observation.state
        t = state.time
        # (1) 잔차 보정: 측정 율 − (가정 지연만큼 늦춘) 명령 율
        if self.tau > 0:
            m_yaw, m_pitch = measured_rates(state, observation.acceleration)
            c_yaw, c_pitch = self.command_at(t - self.lag)
            dt = 0.05 if self.last_t is None else max(0.0, t - self.last_t)
            alpha = 1 - math.exp(-dt / self.tau) if dt > 0 else 0.0
            if self.mode == "multiplicative":
                lim = self.eps_max
                if abs(c_yaw) >= self.min_rate:
                    obs = max(-lim, min(lim, m_yaw / c_yaw - 1))
                    self.e_yaw += (obs - self.e_yaw) * alpha
                if abs(c_pitch) >= self.min_rate:
                    obs = max(-lim, min(lim, m_pitch / c_pitch - 1))
                    self.e_pitch += (obs - self.e_pitch) * alpha
            else:
                self.r_yaw += ((m_yaw - c_yaw) - self.r_yaw) * alpha
                self.r_pitch += ((m_pitch - c_pitch) - self.r_pitch) * alpha
            self.last_t = t
        # (2) 횡방향 유도: 기동 시작 이후, 동결 전까지
        if self.enabled and not self.frozen and (self.from_start or t >= self.t_on):
            e0, t_go = self._lateral_error(state, horizon, self.u)
            if e0 is not None:
                if t_go is not None and t_go < self.t_freeze:
                    self.frozen = True
                elif abs(e0) > self._deadband_at(t):
                    e1, _ = self._lateral_error(state, horizon, self.u + self.delta_u)
                    if e1 is not None and abs(e1 - e0) > 1e-6:
                        step = -e0 * self.delta_u / (e1 - e0)
                        step = max(-self.step_max, min(self.step_max, self.gain * step))
                        self.u = max(-self.u_max, min(self.u_max, self.u + step))
                        self.u_hist_t.append(t)
                        self.u_hist.append(self.u)
                        self.truth.set_command(t, self.u)
                self.log.append({"t": t, "e_y": e0, "t_go": t_go, "u": self.u})
        # (3) 예측 carrier (현재 명령 기준)
        return self._carrier(state, horizon, self.u)
