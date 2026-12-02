"""Empirical uncertainty propagation through caller-supplied physical cases.

The reported spread is conditional on the supplied samples, not a measured
real-world accuracy claim. Any Dynamics implementation can be supplied per case.
"""
from dataclasses import dataclass
import math
import random
import statistics

from .experiments import percentile
from .types import State, Vec3, positive


@dataclass(frozen=True)
class PredictionCase:
    release: State
    dynamics: object
    carrier_state: State | None = None


def release_samples(release, dynamics, count=100, seed=1234,
                    position_sigma=Vec3(), velocity_sigma=Vec3()):
    if type(count) is not int or count < 2:
        raise ValueError("at least two uncertainty samples required")
    for name, vector in (("position_sigma", position_sigma), ("velocity_sigma", velocity_sigma)):
        for value in vector.values():
            positive(name, value, zero=True)
    rng = random.Random(seed)
    for _ in range(count):
        p = Vec3(*(rng.gauss(0, s) for s in position_sigma.values()))
        v = Vec3(*(rng.gauss(0, s) for s in velocity_sigma.values()))
        yield PredictionCase(State(release.time, release.position+p, release.velocity+v), dynamics)


def estimate_spread(cases, target, integrator, terrain=None, retain_samples=False):
    errors = []
    statuses = {}
    total = hits = 0
    records=[]
    for case in cases:
        total += 1
        result = integrator.integrate(case.release, case.dynamics, target.surface, terrain,
                                      carrier_state=case.carrier_state)
        statuses[result.status] = statuses.get(result.status, 0) + 1
        if retain_samples:
            field=getattr(case.dynamics,"wind",None)
            environment={}
            for name in ("bias","gust_sigma","phase","period","epoch"):
                value=getattr(field,name,None)
                if value is not None:environment[name]=value.values() if hasattr(value,"values") else value
            records.append({"sample":total,"status":result.status,"hit":result.reached and target.contains(result.end.position),
                "release":{"time":case.release.time,"position":case.release.position.values(),"velocity":case.release.velocity.values()},
                "end":{"time":result.end.time,"position":result.end.position.values(),"velocity":result.end.velocity.values()},
                "receiver_error_m":target.errors(result.end.position) if result.reached else None,
                "wind_at_release_m_s":field(case.release.time,case.release.position).values() if callable(field) else None,
                "wind_perturbation":environment})
        if result.reached:
            errors.append(target.errors(result.end.position))
            hits += target.contains(result.end.position)
    if total < 2:
        raise ValueError("at least two uncertainty cases required")
    if len(errors) < 2:
        summary={"samples": total, "statuses": statuses, "valid": False,"hit_fraction_all_cases": hits/total}
        if retain_samples:summary["sample_records"]=records
        return summary
    mean = [statistics.mean(e[i] for e in errors) for i in (0, 1)]
    covariance = [[sum((e[i]-mean[i])*(e[j]-mean[j]) for e in errors)/(len(errors)-1)
                   for j in (0, 1)] for i in (0, 1)]
    summary={"samples": total, "statuses": statuses, "valid": True,
            "mean_error_m": mean, "covariance_m2": covariance,
            "p95_target_radius_m": percentile([math.hypot(*e) for e in errors], 0.95),
            "receiver_axis_quantiles_m": [[percentile([e[i] for e in errors], q) for q in (0.025, 0.975)]
                                          for i in (0, 1)],
            "hit_fraction_all_cases": hits/total}
    if retain_samples:summary["sample_records"]=records
    return summary


@dataclass(frozen=True)
class SampledArrivalPolicy:
    """Conditional admission policy using isotropic 1-sigma observation errors.

    Position/velocity errors are sampled at observation time, including their
    correlation after propagation to release. Time and prediction errors are
    propagated as additional perturbations. Environment uncertainty may be
    supplied through model_case(index, rng, base_dynamics).
    """
    samples: int = 25
    min_hit_fraction: float = 0.95
    seed: int = 1234
    model_case: object = None
    enforce: bool = True
    retain_samples: bool = False
    physical: object = None
    # Distribution samples need millimetre, not micrometre, accuracy; a looser
    # tolerance keeps a 25-sample assessment inside a real-time control cycle.
    sample_position_atol_m: float | None = None

    def __post_init__(self):
        if type(self.samples) is not int or self.samples < 2:
            raise ValueError("at least two policy samples required")
        if not 0 < self.min_hit_fraction <= 1:
            raise ValueError("invalid required hit fraction")
        if self.sample_position_atol_m is not None and not (0 < self.sample_position_atol_m <= .05):
            raise ValueError("sample tolerance must be in (0, 0.05] m")
        if type(self.enforce) is not bool or type(self.retain_samples) is not bool:
            raise ValueError("uncertainty switches must be booleans")

    def assess(self, release, observation, dynamics, target, integrator, terrain=None, carrier_state=None):
        rng = random.Random(self.seed)
        dt = max(0.0, release.time-observation.state.time)

        def cases():
            for index in range(self.samples):
                p = Vec3(*(rng.gauss(0, observation.position_error) for _ in range(3)))
                v = Vec3(*(rng.gauss(0, observation.velocity_error) for _ in range(3)))
                extra = Vec3(*(rng.gauss(0, observation.prediction_error) for _ in range(3)))
                clock = rng.gauss(0, observation.time_error)
                position = release.position + p + v*dt + extra + release.velocity*clock
                velocity = release.velocity + v + observation.acceleration*clock
                model = dynamics if self.model_case is None else self.model_case(index, rng, dynamics)
                # Rigid-body attitude/rates stay with the release; physical
                # property errors are sampled per case when configured.
                sample = State(release.time, position, velocity, release.aux)
                if self.physical is not None and self.physical.active:
                    model, sample = self.physical.sample(rng, model, sample)
                carrier = None
                if carrier_state is not None:
                    carrier = State(carrier_state.time, carrier_state.position + (position-release.position),
                                    carrier_state.velocity + (velocity-release.velocity))
                yield PredictionCase(sample, model, carrier)

        if self.sample_position_atol_m is not None:
            from dataclasses import replace as _replace
            from .integrator import Integrator
            tol = self.sample_position_atol_m
            integrator = Integrator(_replace(integrator.config, position_atol=tol, velocity_atol=tol,
                                             rtol=max(integrator.config.rtol, tol*1e-2),
                                             max_step=max(integrator.config.max_step, .25),
                                             event_time_tolerance=max(integrator.config.event_time_tolerance, tol*1e-2)))
        spread = estimate_spread(cases(), target, integrator, terrain,self.retain_samples)
        within=spread["valid"] and spread["hit_fraction_all_cases"] >= self.min_hit_fraction
        spread["within_distribution_limit"] = within
        spread["would_withhold"] = not within
        spread["mode"] = "enforce" if self.enforce else "log_only"
        spread["allowed"] = within or not self.enforce
        spread["seed"] = self.seed
        spread["required_hit_fraction"] = self.min_hit_fraction
        spread["release_at"] = release.time
        spread["observed_at"] = observation.state.time
        return spread
