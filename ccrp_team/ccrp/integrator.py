"""Adaptive RK4 step doubling and event-time refinement.

Surface functions must be continuous within a step; max_step controls event
resolution as well as the integration tolerance. Descending surface crossings
are selected, including a receiver plane coincident with the terrain.
"""
from dataclasses import dataclass

from .types import State, positive, finite


@dataclass(frozen=True)
class IntegrationConfig:
    max_step: float = 0.08
    min_step: float = 1e-6
    position_atol: float = 1e-6
    velocity_atol: float = 1e-6
    rtol: float = 1e-7
    event_time_tolerance: float = 1e-7
    event_distance_tolerance: float = 1e-7
    aux_atol: float = 1e-7
    max_fall_time: float = 60.0
    max_steps: int = 100000

    def __post_init__(self):
        for name, value in vars(self).items():
            positive(name, value)
        if self.min_step > self.max_step or type(self.max_steps) is not int:
            raise ValueError("invalid integration step bounds")


@dataclass(frozen=True)
class Flight:
    status: str
    release: State
    end: State
    accepted_steps: int
    rejected_steps: int
    max_error_ratio: float

    @property
    def reached(self):
        return self.status == "target"

    @property
    def duration(self):
        return self.end.time - self.release.time


def derivative(dynamics, state):
    """Return (acceleration, auxiliary rate); point-mass models have no aux."""
    method = getattr(dynamics, "derivative", None)
    if method is not None:
        acceleration, rate = method(state)
        rate = tuple(rate)
        if len(rate) != len(state.aux):
            raise ValueError("auxiliary rate length must match auxiliary state")
        return acceleration, rate
    if state.aux:
        raise ValueError("auxiliary state requires a dynamics derivative")
    return dynamics.acceleration(state), ()


def _aux(base, rate, dt):
    return tuple(x + r * dt for x, r in zip(base, rate))


def rk4(state, dt, dynamics):
    p, v, t, q = state.position, state.velocity, state.time, state.aux
    a1, r1 = derivative(dynamics, state)
    s2 = State(t + dt / 2, p + v * (dt / 2), v + a1 * (dt / 2), _aux(q, r1, dt / 2))
    a2, r2 = derivative(dynamics, s2)
    s3 = State(t + dt / 2, p + s2.velocity * (dt / 2), v + a2 * (dt / 2), _aux(q, r2, dt / 2))
    a3, r3 = derivative(dynamics, s3)
    s4 = State(t + dt, p + s3.velocity * dt, v + a3 * dt, _aux(q, r3, dt))
    a4, r4 = derivative(dynamics, s4)
    aux = tuple(x + (k1 + 2 * k2 + 2 * k3 + k4) * (dt / 6) for x, k1, k2, k3, k4 in zip(q, r1, r2, r3, r4))
    normalize = getattr(dynamics, "normalize", None)
    result = State(t + dt, p + (v + s2.velocity * 2 + s3.velocity * 2 + s4.velocity) * (dt / 6),
                   v + (a1 + a2 * 2 + a3 * 2 + a4) * (dt / 6), aux)
    return normalize(result) if normalize is not None and aux else result


def bind(dynamics, release, carrier_state=None):
    """Attach release-relative context (deployment clocks, rotor wake, attitude).

    A model without ``bind`` is release-independent and is returned unchanged.
    """
    method = getattr(dynamics, "bind", None)
    if method is None:
        return dynamics, release
    return method(release, carrier_state)


class Integrator:
    def __init__(self, config=None):
        self.config = config or IntegrationConfig()

    def _advance(self, state, dt, dynamics):
        half = rk4(state, dt / 2, dynamics)
        return rk4(half, dt / 2, dynamics)

    def _error(self, full, refined, start):
        cfg = self.config
        ratios = []
        for name, atol in (("position", cfg.position_atol), ("velocity", cfg.velocity_atol)):
            for x, y, z in zip(getattr(full, name).values(), getattr(refined, name).values(), getattr(start, name).values()):
                ratios.append(abs(y - x) / (15 * (atol + cfg.rtol * max(abs(z), abs(y)))))
        for x, y in zip(full.aux, refined.aux):
            ratios.append(abs(y - x) / (15 * (cfg.aux_atol + cfg.rtol * abs(y))))
        return max(ratios)

    def _crossing(self, start, end, surface, dynamics):
        d0, d1 = surface.distance(start), surface.distance(end)
        finite("surface distance", d0, d1)
        if not (d0 > 0 and d1 <= 0):
            return None
        low, high = 0.0, end.time - start.time
        while high - low > self.config.event_time_tolerance:
            mid = (low + high) / 2
            if surface.distance(self._advance(start, mid, dynamics)) > 0:
                low = mid
            else:
                high = mid
        return self._advance(start, (low + high) / 2, dynamics)

    def integrate(self, release, dynamics, target, terrain=None, carrier_state=None):
        cfg = self.config
        dynamics, release = bind(dynamics, release, carrier_state)
        breaks = sorted(t for t in getattr(dynamics, "breakpoints", lambda: ())() if t > release.time)
        current = release
        accepted = rejected = 0
        peak = 0.0
        initial_target = target.distance(release)
        finite("target distance", initial_target)
        if terrain is not None:
            ground = terrain.distance(release)
            finite("terrain distance", ground)
            if ground <= 0 and abs(initial_target) > cfg.event_distance_tolerance:
                return Flight("terrain", release, release, 0, 0, 0)
        if abs(initial_target) <= cfg.event_distance_tolerance:
            probe = self._advance(release, cfg.min_step, dynamics)
            if target.distance(probe) < initial_target:
                return Flight("target", release, release, 0, 0, 0)
        dt = cfg.max_step
        end_time = release.time + cfg.max_fall_time
        for _ in range(cfg.max_steps):
            dt = min(dt, end_time - current.time)
            while breaks and breaks[0] <= current.time + cfg.event_time_tolerance:
                breaks.pop(0)
            if breaks:
                # Land exactly on model discontinuities such as canopy line stretch.
                dt = min(dt, breaks[0] - current.time)
            if dt <= cfg.event_time_tolerance:
                return Flight("timeout", release, current, accepted, rejected, peak)
            full = rk4(current, dt, dynamics)
            refined = self._advance(current, dt, dynamics)
            error = self._error(full, refined, current)
            if error > 1:
                rejected += 1
                if dt <= cfg.min_step * (1 + 1e-9):
                    return Flight("tolerance", release, current, accepted, rejected, peak)
                dt = max(cfg.min_step, dt * max(0.1, 0.9 * error ** -0.2))
                continue
            accepted += 1
            peak = max(peak, error)
            # Check both halves so an upward crossing does not hide a later descent.
            mid = self._advance(current, dt / 2, dynamics)
            for left, right in ((current, mid), (mid, refined)):
                hit = self._crossing(left, right, target, dynamics)
                ground_hit = self._crossing(left, right, terrain, dynamics) if terrain is not None else None
                if ground_hit is not None and (hit is None or ground_hit.time < hit.time - cfg.event_time_tolerance):
                    return Flight("terrain", release, ground_hit, accepted, rejected, peak)
                if hit is not None:
                    return Flight("target", release, hit, accepted, rejected, peak)
            current = refined
            dt = min(cfg.max_step, dt * (2 if error < 1e-12 else min(2, 0.9 * error ** -0.2)))
        return Flight("step_limit", release, current, accepted, rejected, peak)
