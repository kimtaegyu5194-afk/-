"""Search in release time, propagating the carrier and payload separately."""
from dataclasses import dataclass, replace
import math

from .events import Plane
from .integrator import Integrator
from .physics import Ballistic,LinearDrag,ConstantWind,LayeredWind,KinematicCarrier
from .motion import ManeuverCarrier
from .types import State, Vec3, positive, finite


@dataclass(frozen=True)
class Target:
    center: Vec3 = Vec3()
    along: Vec3 = Vec3(1, 0, 0)
    across: Vec3 = Vec3(0, 1, 0)
    half_along: float = 0.5
    half_across: float = 0.5
    surface: object = None
    approach: Vec3 | None = None

    def __post_init__(self):
        positive("target half length", self.half_along)
        positive("target half width", self.half_across)
        if abs(self.along.norm() - 1) > 1e-6 or abs(self.across.norm() - 1) > 1e-6 or abs(self.along.dot(self.across)) > 1e-6:
            raise ValueError("target axes must be orthonormal")
        if self.surface is None:
            a, b = self.along, self.across
            normal = Vec3(a.y*b.z-a.z*b.y, a.z*b.x-a.x*b.z, a.x*b.y-a.y*b.x)
            object.__setattr__(self, "surface", Plane(self.center, normal))
        if self.approach is None:
            object.__setattr__(self, "approach", self.along)
        if abs(self.approach.norm() - 1) > 1e-6 or abs(self.approach.dot(self.normal)) > 1e-6:
            raise ValueError("approach must be a unit vector tangent to receiver plane")

    @property
    def normal(self):
        a, b = self.along, self.across
        return Vec3(a.y*b.z-a.z*b.y, a.z*b.x-a.x*b.z, a.x*b.y-a.y*b.x)

    def path_errors(self, point):
        n, a = self.normal, self.approach
        across = Vec3(n.y*a.z-n.z*a.y, n.z*a.x-n.x*a.z, n.x*a.y-n.y*a.x)
        error = point - self.center
        return error.dot(a), error.dot(across)

    def errors(self, point):
        error = point - self.center
        return error.dot(self.along), error.dot(self.across)

    def contains(self, point):
        along, across = self.errors(point)
        return abs(along) <= self.half_along and abs(across) <= self.half_across


@dataclass(frozen=True)
class SolverConfig:
    horizon: float = 20.0
    samples: int = 25
    max_iterations: int = 60
    time_tolerance: float = 1e-6
    position_tolerance: float = 1e-4
    min_speed: float = 0.1
    allow_below_target: bool = False
    max_arrival_error: float = 1e6
    objective: str = "along_track"
    enforce_arrival_limits: bool = True

    def __post_init__(self):
        for name in ("horizon", "time_tolerance", "position_tolerance", "min_speed", "max_arrival_error"):
            positive(name, getattr(self, name))
        if type(self.samples) is not int or self.samples < 2 or type(self.max_iterations) is not int or self.max_iterations < 1:
            raise ValueError("invalid root search budget")
        if self.objective not in ("along_track", "center"):
            raise ValueError("unknown release objective")
        if type(self.enforce_arrival_limits) is not bool:
            raise ValueError("arrival limit enforcement must be boolean")


@dataclass(frozen=True)
class Solution:
    status: str
    now: float
    release: State | None = None
    flight: object = None
    along_error: float | None = None
    across_error: float | None = None
    evaluations: int = 0
    arrival_evaluation: dict | None = None

    @property
    def valid(self):
        return self.status == "ready"

    @property
    def t_go(self):
        return None if self.release is None else self.release.time - self.now

    @property
    def arrival_error(self):
        return None if self.along_error is None else math.hypot(self.along_error, self.across_error)

    def summary(self):
        summary={"status": self.status, "now": self.now, "t_go": self.t_go,
                "t_release": None if self.release is None else self.release.time,
                "p_release": None if self.release is None else self.release.position.values(),
                "v_release": None if self.release is None else self.release.velocity.values(),
                "p_arrival": None if self.flight is None else self.flight.end.position.values(),
                "t_fall": None if self.flight is None else self.flight.duration,
                "e_along": self.along_error, "e_across": self.across_error,
                "e_arrival": self.arrival_error, "evaluations": self.evaluations}
        if self.arrival_evaluation is not None:summary.update(self.arrival_evaluation)
        return summary


def translation_invariant(dynamics):
    """True when the fall displacement does not depend on release time or
    horizontal position: release-relative clocks (canopy), carrier-bound rotor
    wake and steady, horizontally uniform ambient wind all qualify."""
    from .payloads import StagedDragPayload, RigidBodyPayload
    from .downwash import DownwashWind
    wind = dynamics.wind if hasattr(dynamics, "wind") else None
    if type(wind) is DownwashWind:
        wind = wind.ambient
    return (type(dynamics) in (Ballistic, LinearDrag, StagedDragPayload, RigidBodyPayload)
            and type(wind) in (ConstantWind, LayeredWind))


class ReleaseSolver:
    def __init__(self, config=None, integrator=None):
        self.config = config or SolverConfig()
        self.integrator = integrator or Integrator()

    def evaluate_arrival(self,point,target):
        along,across=target.errors(point)
        return {"within_receiver":target.contains(point),
                "within_center_limit":math.hypot(along,across)<=self.config.max_arrival_error,
                "arrival_limits_enforced":self.config.enforce_arrival_limits,
                "center_limit_m":self.config.max_arrival_error}

    def _refine_near(self, evaluate, score, center, value, start, end, step=0.05, iterations=6):
        cfg = self.config
        for _ in range(iterations):
            if value is None:
                return None
            left, right = center-step, center+step
            if left < start or right > end:
                return None
            low, high = evaluate(left), evaluate(right)
            if low is None or high is None:
                return None
            s0, sl, sh = score(value), score(low), score(high)
            curvature = sl-2*s0+sh
            if not curvature > 0:
                return None
            offset = step*(sl-sh)/(2*curvature)
            if abs(offset) > 4*step:
                return None
            center += offset
            if not start+cfg.time_tolerance < center < end-cfg.time_tolerance:
                return None
            value = evaluate(center)
            if value is not None and (abs(offset) <= cfg.time_tolerance or score(value) <= cfg.position_tolerance**2):
                return value
        return None

    def solve(self, now, carrier, dynamics, target, terrain=None, delta_v=Vec3(), release_hint=None,release_window=None):
        finite("now", now)
        cfg = self.config
        evaluations = 0
        failures = []
        rejected = []
        try:
            current = carrier.state_at(now)
        except ValueError:
            return Solution("prediction_horizon", now)
        # The direction used here belongs to the caller-defined receiver plane.
        speed = math.hypot(current.velocity.dot(target.along), current.velocity.dot(target.across))
        if speed < cfg.min_speed:
            return Solution("speed_low", now)

        def evaluate(time):
            nonlocal evaluations
            evaluations += 1
            try:
                release = carrier.state_at(time)
                if not cfg.allow_below_target and target.surface.distance(release) < -self.integrator.config.event_distance_tolerance:
                    failures.append("below_target")
                    return None
                initial = State(time, release.position, release.velocity + delta_v)
                flight = self.integrator.integrate(initial, dynamics, target.surface, terrain, carrier_state=release)
                if not flight.reached:
                    failures.append(flight.status)
                    return None
                along, across = target.path_errors(flight.end.position)
                return release, flight, along, across
            except (ValueError, OverflowError) as exc:
                failures.append("model_invalid")
                return None

        def finish(value):
            release, flight, along, across = value
            status = "ready"
            evaluation=self.evaluate_arrival(flight.end.position,target)
            if cfg.enforce_arrival_limits and not evaluation["within_receiver"]:
                status = "cross_track"
            elif cfg.enforce_arrival_limits and not evaluation["within_center_limit"]:
                status = "arrival_error"
            elif cfg.objective == "along_track" and abs(along) > cfg.position_tolerance:
                status = "root_not_converged"
            return Solution(status, now, release, flight, along, across, evaluations,evaluation)

        horizon = cfg.horizon
        if hasattr(carrier, "horizon") and hasattr(carrier, "initial"):
            horizon = min(horizon, carrier.initial.time + carrier.horizon - now)
        if horizon <= 0:
            return Solution("prediction_horizon", now)
        start,end=now,now+horizon
        if release_window is not None:
            finite("release window",*release_window)
            if len(release_window)!=2 or release_window[0]>=release_window[1]:
                raise ValueError("invalid release window")
            start,end=max(start,release_window[0]),min(end,release_window[1])
            if end<=start:
                return Solution("release_window_closed",now)
        if cfg.objective == "center":
            # Exact translation symmetry: a level straight carrier, horizontal
            # plane and time/horizontal-position invariant wind have identical
            # fall displacement at every release time. Still integrate the final
            # candidate and check its terrain/receiver/center admission gates.
            straight=(type(carrier) is KinematicCarrier and carrier.acceleration.norm()==0 or
                      type(carrier) is ManeuverCarrier and carrier.yaw_rate==0 and carrier.pitch_rate==0)
            symmetric=(straight and abs(current.velocity.z)<1e-12 and translation_invariant(dynamics)
                       and type(target.surface) is Plane
                       and abs(target.surface.normal.unit().z)>1-1e-12 and abs(target.normal.z)>1-1e-12)
            if symmetric:
                first=evaluate(start)
                if first is not None:
                    along,across=target.path_errors(first[1].end.position)
                    a,b=target.path_errors(target.center+current.velocity)
                    time=max(start,min(end,start-(along*a+across*b)/(a*a+b*b)))
                    value=evaluate(time)
                    if value is not None:
                        result=finish(value)
                        if result.valid or result.status=="arrival_error":return result
            # Minimize both receiver-plane components, not only the along-track
            # zero. Scan the complete interval before refining each local basin.
            def score(value):
                return float("inf") if value is None else value[2]**2+value[3]**2
            if release_hint is not None and start <= release_hint <= end:
                hinted=evaluate(release_hint)
                if score(hinted)<=cfg.position_tolerance**2 and finish(hinted).valid:
                    return finish(hinted)
                # Warm start: the miss-distance score is near quadratic in release
                # time, so a few parabolic steps around the previous minimum replace
                # a full horizon scan. Any doubt falls through to the global search.
                local=self._refine_near(evaluate,score,release_hint,hinted,start,end)
                if local is not None:
                    result=finish(local)
                    if result.valid:
                        return result
            samples=[(start+(end-start)*i/(cfg.samples-1),None) for i in range(cfg.samples)]
            samples=[(t,evaluate(t)) for t,_ in samples]
            candidates=[(v,False,True) for _,v in samples if v is not None]
            ratio=(math.sqrt(5)-1)/2
            for i in range(1,len(samples)-1):
                if samples[i][1] is None or not (score(samples[i][1])<=score(samples[i-1][1]) and score(samples[i][1])<=score(samples[i+1][1])):
                    continue
                left,right=samples[i-1][0],samples[i+1][0]
                x1,x2=right-ratio*(right-left),left+ratio*(right-left)
                f1,f2=evaluate(x1),evaluate(x2)
                best=min((samples[i][1],f1,f2),key=score)
                for _ in range(cfg.max_iterations):
                    if right-left<=cfg.time_tolerance or score(best)<=cfg.position_tolerance**2:
                        break
                    if score(f1)<score(f2):
                        right,x2,f2=x2,x1,f1
                        x1=right-ratio*(right-left);f1=evaluate(x1)
                        if score(f1)<score(best):best=f1
                    else:
                        left,x1,f1=x1,x2,f2
                        x2=left+ratio*(right-left);f2=evaluate(x2)
                        if score(f2)<score(best):best=f2
                converged=right-left<=cfg.time_tolerance or score(best)<=cfg.position_tolerance**2
                if best is not None:candidates.append((best,True,converged))
            if not candidates:
                return Solution(failures[0] if failures else "no_valid_trajectory",now,evaluations=evaluations)
            # A sampled interior point alone is not an optimized minimum.
            solutions=[]
            for value,refined,converged in candidates:
                solution=finish(value)
                interior=start+cfg.time_tolerance<value[0].time<end-cfg.time_tolerance
                if solution.valid and interior and score(value)>cfg.position_tolerance**2 and not refined:
                    solution=replace(solution,status="minimum_not_converged")
                if solution.valid and not converged:
                    solution=replace(solution,status="minimum_not_converged")
                solutions.append(solution)
            valid=[s for s in solutions if s.valid]
            if valid:
                best=min(valid,key=lambda s:(s.arrival_error,s.release.time))
                unresolved=[s for s in solutions if s.status=="minimum_not_converged" and s.arrival_error<best.arrival_error]
                if unresolved:best=min(unresolved,key=lambda s:s.arrival_error)
                return replace(best,evaluations=evaluations)
            best=min(solutions or [replace(finish(min((v for v,_,_ in candidates),key=score)),status="minimum_not_converged")],key=lambda s:s.arrival_error)
            return replace(best,evaluations=evaluations)
        if release_hint is not None and start <= release_hint <= end:
            hinted = evaluate(release_hint)
            if hinted is not None and abs(hinted[2]) <= cfg.position_tolerance:
                candidate=finish(hinted)
                if candidate.valid:
                    return candidate
                rejected.append(candidate)
        previous = None
        previous_time = None
        saw_negative = saw_positive = False
        for index in range(cfg.samples):
            time = start + (end-start) * index / (cfg.samples - 1)
            value = evaluate(time)
            if value is None:
                previous = previous_time = None
                continue
            residual = value[2]
            saw_negative |= residual < 0
            saw_positive |= residual > 0
            if abs(residual) <= cfg.position_tolerance:
                candidate=finish(value)
                if candidate.valid:
                    return candidate
                rejected.append(candidate)
            if previous is not None and previous[2] * residual < 0:
                left, right, left_value, right_value = previous_time, time, previous, value
                best = min((left_value, right_value), key=lambda item: abs(item[2]))
                for _ in range(cfg.max_iterations):
                    # Safeguarded interpolation is exact for constant-speed vacuum
                    # motion and retains bracket contraction for nonlinear models.
                    fraction = -left_value[2] / (right_value[2] - left_value[2])
                    fraction = max(0.05, min(0.95, fraction))
                    mid = left + (right - left) * fraction
                    candidate = evaluate(mid)
                    if candidate is None:
                        return Solution("invalid_bracket", now, evaluations=evaluations)
                    best = min((best, candidate), key=lambda item: abs(item[2]))
                    if abs(candidate[2]) <= cfg.position_tolerance:
                        best=candidate
                        break
                    if left_value[2] * candidate[2] < 0:
                        right, right_value = mid, candidate
                    else:
                        left, left_value = mid, candidate
                    if right - left <= cfg.time_tolerance:
                        break
                candidate=finish(best)
                if candidate.valid:
                    return candidate
                # A curved pass can cross the along-track plane more than once.
                # Keep searching when an earlier crossing misses laterally.
                rejected.append(candidate)
            previous, previous_time = value, time
        if rejected:
            best=min(rejected,key=lambda s:s.arrival_error if s.arrival_error is not None else float("inf"))
            return replace(best,evaluations=evaluations)
        if not saw_negative and not saw_positive and failures:
            status = failures[0]
        elif saw_positive and not saw_negative:
            status = "passed_or_unreachable"
        else:
            status = "no_root_in_horizon"
        return Solution(status, now, evaluations=evaluations)
