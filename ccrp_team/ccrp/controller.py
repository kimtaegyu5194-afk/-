from dataclasses import dataclass, replace
import math

from .physics import KinematicCarrier
from .scheduler import Phase, Reservation
from .solver import Solution
from .types import Vec3, finite, positive


@dataclass(frozen=True)
class Observation:
    state: object
    acceleration: Vec3 = Vec3()
    position_error: float = 0.0
    velocity_error: float = 0.0
    time_error: float = 0.0
    prediction_error: float = 0.0
    fix: int = 0
    valid: bool = True

    def __post_init__(self):
        for name in ("position_error", "velocity_error", "time_error", "prediction_error"):
            positive(name, getattr(self, name), zero=True)
        if type(self.fix) is not int or self.fix < 0:
            raise ValueError("invalid fix quality")


@dataclass(frozen=True)
class ControllerConfig:
    mechanism_delay: float = 0.1
    lead_time: float = 0.05
    booking_window: float = 1.0
    max_age: float = 0.3
    max_position_error: float = 0.2
    max_velocity_error: float = 0.2
    max_time_error: float = 0.01
    max_prediction_error: float = 0.1
    min_fix: int = 0
    min_speed: float = 0.1
    max_speed: float = 100.0
    min_height: float = 0.1
    max_height: float = 1000.0
    max_acceleration: float = 5.0
    max_heading_error: float = 0.15
    max_vertical_speed: float = 5.0
    prediction_horizon: float = 20.0
    # Reuse a distribution assessment this long (s) while the planned release
    # moves less than assessment_release_shift_s; 0 recomputes every cycle.
    assessment_reuse_s: float = 0.0
    assessment_release_shift_s: float = 0.01

    def __post_init__(self):
        for name, value in vars(self).items():
            if name == "min_fix":
                if type(value) is not int or value < 0:
                    raise ValueError("invalid min_fix")
            else:
                positive(name, value, zero=name in ("mechanism_delay", "assessment_reuse_s"))
        if self.min_speed >= self.max_speed or self.min_height >= self.max_height:
            raise ValueError("invalid controller range")


class Controller:
    """Fresh-observation receding prediction; no integration of old forecasts."""
    def __init__(self, solver, executor, dynamics, target, terrain=None, delta_v=Vec3(), config=None,
                 carrier_factory=None, arrival_policy=None, clock=None,release_window=None,event_sink=None):
        self.solver, self.executor = solver, executor
        self.dynamics, self.target, self.terrain, self.delta_v = dynamics, target, terrain, delta_v
        self.config = config or ControllerConfig()
        self.carrier_factory = carrier_factory or (lambda observation, horizon: KinematicCarrier(
            observation.state, observation.acceleration, horizon))
        self.arrival_policy = arrival_policy
        self.clock = clock
        self.release_window=release_window
        if release_window is not None:
            finite("release window",*release_window)
            if len(release_window)!=2 or release_window[0]>=release_window[1]:
                raise ValueError("invalid release window")
        self.last_assessment = None
        self.cached_assessment = None
        self.version = 0
        self.last_solution = None
        self.events = []
        self.event_sink=event_sink

    def _time(self, logical_now):
        now = logical_now if self.clock is None else self.clock()
        finite("controller clock", now)
        return now

    def _committed(self, now, carrier, observation):
        pending = self.executor.reservation
        try:
            state = carrier.state_at(pending.release_at)
            initial = type(state)(state.time, state.position, state.velocity+self.delta_v)
            flight = self.solver.integrator.integrate(initial, self.dynamics, self.target.surface, self.terrain,
                                                     carrier_state=state)
            evaluation=self.solver.evaluate_arrival(flight.end.position,self.target)
            allowed=flight.reached and (not self.solver.config.enforce_arrival_limits or
                                      evaluation["within_receiver"] and evaluation["within_center_limit"])
            reason = "committed_arrival_error" if flight.reached else flight.status
            along,across=self.target.path_errors(flight.end.position)
            self.last_solution=Solution("ready" if allowed else reason,now,state,flight,along,across,1,evaluation)
            if allowed and self.arrival_policy is not None:
                self.last_assessment = self.arrival_policy.assess(flight.release, observation, self.dynamics,
                                                               self.target, self.solver.integrator, self.terrain,
                                                               carrier_state=state)
                allowed = self.last_assessment["allowed"]
                if not allowed:
                    reason = "arrival_uncertainty"
        except (ValueError, OverflowError):
            allowed, reason = False, "committed_prediction_invalid"
        checked_at = self._time(now)
        fault = "clock_regression" if checked_at < now else self._gate(checked_at, observation)
        if fault:
            allowed, reason = False, fault
        self.executor.tick(checked_at, permitted=allowed, reason=reason)
        return self._result(checked_at, "reservation_frozen" if allowed else reason)

    def _gate(self, now, obs):
        cfg = self.config
        if not obs.valid:
            return "observation_invalid"
        if not 0 <= now - obs.state.time <= cfg.max_age:
            return "observation_stale"
        if obs.fix < cfg.min_fix:
            return "fix_quality"
        for name in ("position_error", "velocity_error", "time_error", "prediction_error"):
            if getattr(obs, name) > getattr(cfg, "max_" + name):
                return name
        state = obs.state
        along, across = state.velocity.dot(self.target.approach), state.velocity.dot(self.target.normal)
        in_plane = state.velocity - self.target.normal * across
        speed = in_plane.norm()
        if not cfg.min_speed <= speed <= cfg.max_speed:
            return "speed_range"
        heading = math.acos(max(-1.0, min(1.0, along / speed)))
        if heading > cfg.max_heading_error:
            return "heading_range"
        height = self.target.surface.distance(state)
        if not cfg.min_height <= height <= cfg.max_height:
            return "height_range"
        if abs(across) > cfg.max_vertical_speed or obs.acceleration.norm() > cfg.max_acceleration:
            return "motion_range"
        return None

    def update(self, now, observation):
        finite("controller now", now)
        self.last_assessment = None
        self.executor.contact(now, self.executor.session)
        fault = self._gate(now, observation)
        if fault:
            self.executor.tick(now, permitted=False, reason=fault)
            return self._result(now, fault)
        if self.executor.phase in (Phase.ACTUATING, Phase.CONFIRMED, Phase.FAILED, Phase.CANCELLED):
            self.executor.tick(now)
            return self._result(now, self.executor.phase.value)
        carrier = self.carrier_factory(observation, self.config.prediction_horizon)
        pending = self.executor.reservation
        if self.executor.phase == Phase.RESERVED and now > pending.send_by:
            # Validate the committed release, not a different freshly optimized
            # release which can no longer be booked.
            return self._committed(now, carrier, observation)
        hint = self.last_solution.release.time if self.last_solution is not None and self.last_solution.release is not None else None
        options={} if self.release_window is None else {"release_window":self.release_window}
        solution = self.solver.solve(now, carrier, self.dynamics, self.target, self.terrain, self.delta_v, hint,**options)
        completed_at = self._time(now)
        fault = "clock_regression" if completed_at < now else self._gate(completed_at, observation)
        if fault:
            self.executor.tick(completed_at, permitted=False, reason=fault)
            return self._result(completed_at, fault)
        now = completed_at
        solution = replace(solution, now=now)
        self.last_solution = solution
        if self.executor.phase == Phase.RESERVED and now > self.executor.reservation.send_by:
            return self._committed(now, carrier, observation)
        if not solution.valid:
            # The old reservation may be at/after its actuation instant. Evaluate
            # its gate before treating a newly passed release solution as a fault.
            self.executor.tick(now, permitted=False, reason=solution.status)
            return self._result(now, solution.status)
        cfg = self.config
        actuate_at = solution.release.time - cfg.mechanism_delay
        deadline = actuate_at - cfg.lead_time
        if actuate_at - now > cfg.booking_window:
            self.executor.tick(now)
            return self._result(now, "tracking")
        if now > deadline:
            # A rejected late update does not cancel the accepted reservation.
            self.executor.tick(now)
            return self._result(now, "reservation_frozen" if self.executor.reservation else "send_deadline")
        if self.arrival_policy is not None:
            cached = self.cached_assessment
            if (cached is not None and cfg.assessment_reuse_s > 0 and 0 <= now - cached[0] <= cfg.assessment_reuse_s
                    and abs(cached[1] - solution.release.time) <= cfg.assessment_release_shift_s):
                self.last_assessment = {**cached[2], "reused_from": cached[0]}
            else:
                self.last_assessment = self.arrival_policy.assess(solution.flight.release, observation, self.dynamics,
                                                               self.target, self.solver.integrator, self.terrain,
                                                               carrier_state=solution.release)
                self.cached_assessment = (now, solution.release.time, self.last_assessment)
            if not self.last_assessment["allowed"]:
                checked_at = self._time(now)
                self.executor.tick(checked_at, permitted=False, reason="arrival_uncertainty")
                return self._result(checked_at, "arrival_uncertainty")
        submitted_at = self._time(now)
        fault = "clock_regression" if submitted_at < now else self._gate(submitted_at, observation)
        if fault:
            self.executor.tick(submitted_at, permitted=False, reason=fault)
            return self._result(submitted_at, fault)
        now = submitted_at
        self.last_solution = replace(solution, now=now)
        if now > deadline:
            if self.executor.phase == Phase.RESERVED:
                return self._committed(now, carrier, observation)
            self.executor.tick(now)
            return self._result(now, "send_deadline")
        self.version += 1
        reservation = Reservation(self.executor.session, self.version, solution.release.time,
                                  cfg.mechanism_delay, deadline,
                                  actuate_at + self.executor.config.late_tolerance,
                                  actuate_at + self.executor.config.late_tolerance)
        receipt = self.executor.submit(reservation, now, sent_at=now)
        self.executor.tick(now)
        return self._result(now, receipt.reason)

    def _result(self, now, reason):
        result = {"time": now, "reason": reason, "phase": self.executor.phase.value,
                  "solution": None if self.last_solution is None else self.last_solution.summary(),
                  "arrival_assessment": self.last_assessment}
        self.events.append(result)
        if self.event_sink is not None:self.event_sink(result)
        return result
