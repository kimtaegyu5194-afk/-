"""Approach planning: where the carrier must be, and along which track.

Release timing can only remove the along-track error. Crosswind drift (large
for parachutes) must be removed by flying a laterally offset track. Given an
approach heading, ground speed and release height, this module finds the
release point whose predicted arrival is the receiver centre, then the straight
approach line through it. The carrier's flight controller flies that line and
the CCRP solver times the release on it.

The fall displacement is computed by the same Integrator and Dynamics as the
solver (bound to the release, so rotor wake and deployment clocks apply) and
refined by fixed-point iteration, which handles terrain and wind fields that
vary with horizontal position.
"""
from dataclasses import dataclass
import math

from .types import State, Vec3, finite, positive


@dataclass(frozen=True)
class ApproachPlan:
    status: str
    release_position: Vec3 | None
    release_velocity: Vec3 | None
    arrival: Vec3 | None
    arrival_error_m: float | None
    fall_time_s: float | None
    track_start: Vec3 | None
    heading_rad: float
    iterations: int

    def summary(self):
        values = lambda v: None if v is None else v.values()
        return {"status": self.status, "release_position": values(self.release_position),
                "release_velocity": values(self.release_velocity), "arrival": values(self.arrival),
                "arrival_error_m": self.arrival_error_m, "fall_time_s": self.fall_time_s,
                "track_start": values(self.track_start), "heading_deg": math.degrees(self.heading_rad),
                "iterations": self.iterations}


def plan_approach(integrator, dynamics, target, terrain=None, speed=8.0, heading_rad=0.0,
                  release_height=30.0, delta_v=Vec3(), run_in_m=60.0, release_time=0.0,
                  tolerance_m=1e-3, max_iterations=12, vertical_speed=0.0):
    """Release point and straight track for a level (or constant-climb) pass."""
    finite("approach", speed, heading_rad, release_height, run_in_m, release_time, vertical_speed)
    positive("approach speed", speed)
    positive("run-in", run_in_m, zero=True)
    direction = Vec3(math.cos(heading_rad), math.sin(heading_rad), 0)
    velocity = direction * speed + Vec3(0, 0, vertical_speed)
    point = Vec3(target.center.x, target.center.y, target.center.z + release_height)
    flight = None
    for iteration in range(1, max_iterations + 1):
        carrier = State(release_time, point, velocity)
        release = State(release_time, point, velocity + delta_v)
        flight = integrator.integrate(release, dynamics, target.surface, terrain, carrier_state=carrier)
        if not flight.reached:
            return ApproachPlan(flight.status, point, velocity, None, None, None, None, heading_rad, iteration)
        miss = (flight.end.position - target.center).horizontal()
        if miss.norm() <= tolerance_m:
            break
        point = point - miss
    else:
        iteration = max_iterations
    miss = (flight.end.position - target.center).horizontal().norm()
    status = "ready" if miss <= tolerance_m else "not_converged"
    return ApproachPlan(status, point, velocity, flight.end.position, miss, flight.duration,
                        point - direction * run_in_m, heading_rad, iteration)


def best_heading(integrator, dynamics, target, terrain=None, speed=8.0, release_height=30.0,
                 delta_v=Vec3(), headings=36, **options):
    """Into-wind approach usually minimises sensitivity; report all headings.

    Returns plans sorted by fall-time-weighted crosswind sensitivity proxy:
    the horizontal distance between the release point and the receiver.
    Shorter throws are less sensitive to wind and timing errors.
    """
    if type(headings) is not int or headings < 1:
        raise ValueError("heading count must be positive")
    plans = []
    for index in range(headings):
        heading = 2 * math.pi * index / headings
        plan = plan_approach(integrator, dynamics, target, terrain, speed, heading, release_height, delta_v, **options)
        if plan.status == "ready":
            plans.append(plan)
    return sorted(plans, key=lambda p: (p.release_position - target.center).horizontal().norm())


@dataclass(frozen=True)
class MissionPlan:
    """Wind-adapted approach for the capstone airdrop (offline-validated rules).

    status: "ready", "no_go_wind" (|w| above the validated limit),
    "below_min_height" (release would start under h_min) or the approach status.
    """
    status: str
    wind_speed: float
    heading_rad: float
    speed: float
    release_height: float
    approach: ApproachPlan | None
    mode: str = "tail"

    def summary(self):
        return {"status": self.status, "wind_speed": self.wind_speed,
                "heading_deg": math.degrees(self.heading_rad), "speed": self.speed,
                "release_height": self.release_height, "mode": self.mode,
                "approach": None if self.approach is None else self.approach.summary()}


def mission_speed(wind_speed, gain=1.4, v_min=3.5, v_max=9.0):
    """Ground speed V_g = clip(K·|w̄|, V_min, V_max).

    Drag-coefficient error sensitivity vanishes near V* ≈ 2|w̄| on a tailwind pass;
    K = 1.9 before the β calibration drop and K = 1.4 after it.
    """
    finite("mission speed", wind_speed, gain, v_min, v_max)
    positive("minimum speed", v_min)
    if v_max < v_min:
        raise ValueError("maximum speed must not be below minimum speed")
    return min(v_max, max(v_min, gain * abs(wind_speed)))


def airspeed_floor_speed(wind_along, airspeed=7.0, v_min=3.5, v_max=9.0):
    """Ground speed V_g = clip(V_a + w_∥, V_min, V_max) for an air-relative speed V_a.

    w_∥ is the mean-wind component along the track (+ tailwind, − headwind).
    With V_a ≳ 7 m/s the child drone leaves the carrier's rotor wake quickly, so the
    landing point stops depending on the wake strength k (∂x/∂k → 0; 43번 검증).
    """
    finite("airspeed floor", wind_along, airspeed, v_min, v_max)
    positive("minimum speed", v_min)
    if v_max < v_min:
        raise ValueError("maximum speed must not be below minimum speed")
    return min(v_max, max(v_min, airspeed + wind_along))


def wind_limit_for_gust(gust_sigma, calm_limit=7.0):
    """Mean-wind go/no-go limit from the hover-measured gust level σ_g.

    limit = calm_limit for σ_g ≤ 0.3 m/s, minus 10·(σ_g − 0.3) up to σ_g = 0.6 m/s;
    above 0.6 m/s no airdrop was validated, so the limit is zero (no-go).
    calm_limit = 7 m/s for the 18 m box payload (A3 sweep: 7 → 4 m/s),
    9 m/s for the PQ3 child drone at 10–12 m (PQ3 sweep: 9 → 6 m/s).
    """
    finite("gust sigma", gust_sigma)
    finite("calm limit", calm_limit)
    if gust_sigma <= 0.3:
        return float(calm_limit)
    if gust_sigma <= 0.6:
        return calm_limit - 10.0 * (gust_sigma - 0.3)
    return 0.0


def plan_mission(integrator, dynamics, target, wind_estimate, terrain=None, release_height=18.0,
                 min_height=10.0, wind_limit=None, gust_sigma=0.3, gain=1.4, v_min=3.5, v_max=9.0,
                 calm_heading_rad=0.0, calm_wind=0.3, calm_wind_limit=7.0, **options):
    """Tailwind approach with wind-scaled speed, minimum height and a wind go/no-go.

    wind_estimate: mean horizontal wind (east, north) measured in a hover just before
    the run. The pass is flown downwind (heading = wind direction), which minimises
    the air-relative speed V_a = |V_g − w| and so the drag-error sensitivity ∝ V_a².
    gust_sigma: wind standard deviation seen in the same hover; sets the go/no-go
    limit through wind_limit_for_gust unless wind_limit is given.
    calm_wind_limit: 7 m/s for the 18 m box payload, 9 m/s for PQ3 at 10–12 m.
    V_max stays 9 m/s: raising it to 12 m/s did not lower the error at |w| 7–9 m/s.

    options (optional keywords, the rest go to plan_approach):
      approach_mode: "tail" (default, above), "head" (into-wind pass at
        V_g = clip(airspeed − |w̄|, V_min, V_max)) or "head_first" (head, and the
        tail rule when the head plan is not ready or accept(plan) is False;
        MissionPlan.mode is then "tail_fallback"). Recommended for the PQ10 → PQ3
        drop: the air-relative speed V_a ≥ 7 m/s carries PQ3 out of the rotor wake,
        so wake-strength errors no longer move the landing point (43번).
      airspeed: V_a for the head pass (7 m/s).
      accept: callable(MissionPlan) → bool, e.g. a manoeuvre check that the climb
        keeps the release above min_height.
    """
    wx, wy = float(wind_estimate[0]), float(wind_estimate[1])
    approach_mode = options.pop("approach_mode", "tail")
    if approach_mode not in ("tail", "head", "head_first"):
        raise ValueError("approach mode must be 'tail', 'head' or 'head_first'")
    airspeed = options.pop("airspeed", 7.0)
    accept = options.pop("accept", None)
    if approach_mode != "tail":
        # 43번: 맞바람 진입 + 대기속도 하한 V_a → 하강풍 세기 k 오차가 착지점에 안 들어감
        args = (integrator, dynamics, target, wind_estimate, terrain, release_height, min_height, wind_limit,
                gust_sigma, gain, v_min, v_max, calm_heading_rad, calm_wind, calm_wind_limit)
        head = _plan_head(*args, airspeed=airspeed, **options)
        ok = head.status == "ready" and (accept is None or accept(head))
        if ok or approach_mode == "head" or head.status == "no_go_wind":
            return head
        # head_first: 맞바람 계획이 안 되면(최저 고도 등) 기존 뒷바람 규칙으로 대체
        tail = plan_mission(*args, approach_mode="tail", **options)
        return MissionPlan(tail.status, tail.wind_speed, tail.heading_rad, tail.speed, tail.release_height,
                           tail.approach, "tail_fallback")
    if wind_limit is None:
        wind_limit = wind_limit_for_gust(gust_sigma, calm_wind_limit)
    finite("wind estimate", wx, wy, release_height, min_height, wind_limit)
    w = math.hypot(wx, wy)
    heading = math.atan2(wy, wx) if w > calm_wind else calm_heading_rad
    speed = mission_speed(w, gain, v_min, v_max)
    if w > wind_limit:
        return MissionPlan("no_go_wind", w, heading, speed, release_height, None)
    if release_height < min_height:
        return MissionPlan("below_min_height", w, heading, speed, release_height, None)
    approach = plan_approach(integrator, dynamics, target, terrain, speed, heading, release_height, **options)
    return MissionPlan(approach.status, w, heading, speed, release_height, approach)


def _plan_head(integrator, dynamics, target, wind_estimate, terrain, release_height, min_height, wind_limit,
               gust_sigma, gain, v_min, v_max, calm_heading_rad, calm_wind, calm_wind_limit, airspeed=7.0,
               **options):
    """Into-wind pass at V_g = clip(V_a − |w̄|, V_min, V_max) (see plan_mission)."""
    wx, wy = float(wind_estimate[0]), float(wind_estimate[1])
    if wind_limit is None:
        wind_limit = wind_limit_for_gust(gust_sigma, calm_wind_limit)
    finite("wind estimate", wx, wy, release_height, min_height, wind_limit)
    w = math.hypot(wx, wy)
    heading = math.atan2(-wy, -wx) if w > calm_wind else calm_heading_rad
    speed = airspeed_floor_speed(-w if w > calm_wind else 0.0, airspeed, v_min, v_max)
    if w > wind_limit:
        return MissionPlan("no_go_wind", w, heading, speed, release_height, None, "head")
    if release_height < min_height:
        return MissionPlan("below_min_height", w, heading, speed, release_height, None, "head")
    approach = plan_approach(integrator, dynamics, target, terrain, speed, heading, release_height, **options)
    return MissionPlan(approach.status, w, heading, speed, release_height, approach, "head")
