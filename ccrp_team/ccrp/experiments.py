from dataclasses import replace
import hashlib
import json
import math
import random
import statistics

from .physics import ConstantWind, KinematicCarrier, LinearDrag
from .reference import reference_flight
from .types import State, Vec3, positive
from .wind import perturbed_model,arrival_policy


def percentile(values, fraction):
    if not values:
        return None
    ordered = sorted(values)
    at = (len(ordered) - 1) * fraction
    low, high = math.floor(at), math.ceil(at)
    return ordered[low] + (ordered[high] - ordered[low]) * (at - low)


def monte_carlo(scenario, trials=100, seed=1234, position_sigma=0.05, velocity_sigma=0.03,
                wind_sigma=0.2, mechanism_sigma=0.005, clock_sigma=0.002, reference_step=0.003,
                gust_sigma=0.0,gust_period_s=2.0):
    if type(trials) is not int or trials < 1:
        raise ValueError("positive trial count required")
    for name, value in (("position_sigma", position_sigma), ("velocity_sigma", velocity_sigma),
                        ("wind_sigma", wind_sigma), ("gust_sigma",gust_sigma), ("mechanism_sigma", mechanism_sigma), ("clock_sigma", clock_sigma)):
        positive(name, value, zero=True)
    rng = random.Random(seed)
    rows = []
    radii = []
    errors = []
    initial = scenario.carrier.initial
    now = initial.time
    policy=arrival_policy(scenario.raw,{"wind_sigma":wind_sigma,"gust_sigma":gust_sigma,"gust_period_s":gust_period_s},seed)
    for index in range(trials):
        vector_noise = lambda sigma: Vec3(*(rng.gauss(0, sigma) for _ in range(3)))
        observed = State(now, initial.position + vector_noise(position_sigma), initial.velocity + vector_noise(velocity_sigma))
        actual_model,wind_realization=perturbed_model(scenario.dynamics,random.Random(seed+32452843+index),
                                                     wind_sigma,gust_sigma,gust_period_s,now)
        estimated_model=scenario.dynamics
        from .motion import forecast
        carrier = forecast(observed,scenario.acceleration_at(now),scenario.carrier.horizon,
                           scenario.raw.get("prediction_kind","constant_acceleration"))
        solution = scenario.solver.solve(now, carrier, estimated_model, scenario.target, scenario.terrain, scenario.delta_v,
                                         release_window=scenario.raw.get("lab_release_window"))
        row = {"trial": index, "prediction": solution.summary(), "launched": False, "hit": False}
        row["wind_realization"]=wind_realization
        requested_jitter = rng.gauss(0, mechanism_sigma)
        requested_clock_error = rng.gauss(0, clock_sigma)
        row.update(requested_mechanism_jitter_s=requested_jitter,requested_clock_error_s=requested_clock_error,
                   release_mode='ideal_calculated_state')
        if solution.valid and policy is not None:
            from .controller import Observation
            row["arrival_assessment"]=policy.assess(solution.flight.release,
                Observation(observed,scenario.acceleration_at(now),position_error=position_sigma,
                            velocity_error=velocity_sigma,time_error=clock_sigma),
                scenario.dynamics,scenario.target,scenario.solver.integrator,scenario.terrain,carrier_state=solution.release)
            if not row["arrival_assessment"]["allowed"]:
                row["abort"]="arrival_uncertainty"
                rows.append(row)
                continue
        if solution.valid:
            cfg = scenario.controller_config
            # Execution noise belongs to the later application adapter.
            if solution.t_go >= cfg.mechanism_delay + cfg.lead_time and solution.release.time >= now:
                release = solution.flight.release
                status, arrival = reference_flight(release, actual_model, scenario.target.surface, scenario.terrain, reference_step,
                                                  carrier_state=solution.release)
                along, across = scenario.target.errors(arrival.position)
                radius = math.hypot(along, across)
                hit = status == "target" and scenario.target.contains(arrival.position)
                row.update(launched=True, hit=hit, observed_status=status, arrival=arrival.position.values(),
                           e_along=along, e_across=across, radius=radius,
                           release_time_error=0.0, mechanism_jitter=0.0, clock_error=0.0,
                           actual_release={"time":release.time,"position":release.position.values(),"velocity":release.velocity.values()},
                           initial_condition={"valid":True,"time_error_s":0.0,"position_error_m":0.0,"velocity_error_m_s":0.0})
                row["wind_at_release"]={"estimated_m_s":scenario.dynamics.wind(release.time,release.position).values(),
                                        "actual_m_s":actual_model.wind(release.time,release.position).values()}
                errors.append((along, across))
                radii.append(radius)
            else:
                row["abort"] = "deadline_or_delay_range"
        rows.append(row)
    launched = sum(r["launched"] for r in rows)
    hits = sum(r["hit"] for r in rows)
    digest = hashlib.sha256(json.dumps(scenario.raw, sort_keys=True).encode()).hexdigest()
    summary = {"engine": "independent_offline_midpoint", "gazebo_run": False, "seed": seed,
               "release_mode":"ideal_calculated_state","applied_mechanism_jitter_s":0.0,"applied_clock_error_s":0.0,
               "trials": trials, "launched": launched, "aborted": trials - launched, "hits": hits,
               "hit_fraction_all_trials": hits / trials,
               "hit_fraction_launched": hits / launched if launched else None,
               "mean_radial_error_m": statistics.mean(radii) if radii else None,
               "p95_radial_error_m": percentile(radii, 0.95),
               "bias_receiver_axes_m": [statistics.mean(e[i] for e in errors) for i in (0, 1)] if errors else None,
               "config_sha256": digest, "reference_step_s": reference_step,
               "noise_sigma": {"position_m": position_sigma, "velocity_m_s": velocity_sigma,
                               "wind_m_s": wind_sigma,"gust_m_s":gust_sigma,"gust_period_s":gust_period_s,
                               "mechanism_s": mechanism_sigma, "clock_s": clock_sigma},
               "fixed_payload": {"mass": scenario.dynamics.mass, "cda": scenario.dynamics.cda,
                                 "delta_v": scenario.delta_v.values()},
               "dynamics_kind": scenario.raw.get("dynamics_kind", "quadratic_drag")}
    if isinstance(scenario.dynamics, LinearDrag):
        summary["fixed_payload"]["drag_coefficient"] = scenario.dynamics.drag_coefficient
    return summary, rows


def calibrate_delay(records, holdout_every=5):
    """Fit one constant on training logs; evaluate an untouched deterministic split."""
    if holdout_every < 2 or len(records) < holdout_every * 2:
        raise ValueError("at least two holdout groups required")
    observed = []
    for record in records:
        delay = record["confirmed_at"] - record["actuated_at"]
        positive("observed delay", delay, zero=True)
        observed.append(delay)
    train = [v for i, v in enumerate(observed) if i % holdout_every]
    holdout = [v for i, v in enumerate(observed) if not i % holdout_every]
    fitted = statistics.mean(train)
    return {"mechanism_delay": fitted, "training_count": len(train), "holdout_count": len(holdout),
            "training_jitter_std_s": statistics.pstdev(train),
            "holdout_bias_s": statistics.mean(v - fitted for v in holdout),
            "holdout_rmse_s": math.sqrt(statistics.mean((v - fitted)**2 for v in holdout))}


def calibrate_drag(records, model, target, integrator, lower=0.0, upper=0.1,
                   holdout_every=5, iterations=25):
    """Fit fixed effective CdA from observed releases/arrivals; never mutate model.

    Each record has release:{time,position,velocity} and arrival:{time,position}.
    Timing residual is scaled by 1 m/s in the objective. Wind and mass are held
    fixed. This scalar fit assumes a unimodal loss inside the supplied bounds.
    """
    if isinstance(model, LinearDrag):
        raise ValueError("CdA calibration requires the quadratic-drag model")
    positive("CdA lower bound", lower, zero=True)
    positive("CdA upper bound", upper)
    if lower >= upper or holdout_every < 2 or len(records) < 2*holdout_every or iterations < 1:
        raise ValueError("invalid calibration bounds, split or record count")
    parsed = []
    for row in records:
        r, end = row["release"], row["arrival"]
        release = State(r["time"], Vec3.of(r["position"]), Vec3.of(r["velocity"]))
        expected = State(end["time"], Vec3.of(end["position"]), Vec3())
        if expected.time <= release.time:
            raise ValueError("arrival must follow release")
        parsed.append((release, expected))
    training = [r for i, r in enumerate(parsed) if i % holdout_every]
    holdout = [r for i, r in enumerate(parsed) if not i % holdout_every]

    def loss(cda, values):
        candidate = replace(model, cda=cda)
        errors = []
        for release, expected in values:
            flight = integrator.integrate(release, candidate, target.surface)
            if not flight.reached:
                return float("inf")
            errors.append((flight.end.position-expected.position).norm()**2 + (flight.end.time-expected.time)**2)
        return statistics.mean(errors)

    ratio = (math.sqrt(5)-1)/2
    left, right = lower, upper
    x1, x2 = right-ratio*(right-left), left+ratio*(right-left)
    f1, f2 = loss(x1, training), loss(x2, training)
    for _ in range(iterations):
        if f1 < f2:
            right, x2, f2 = x2, x1, f1
            x1 = right-ratio*(right-left)
            f1 = loss(x1, training)
        else:
            left, x1, f1 = x1, x2, f2
            x2 = left+ratio*(right-left)
            f2 = loss(x2, training)
    candidates = [(value, loss(value, training)) for value in (lower, upper, x1, x2)]
    fitted, score = min(candidates, key=lambda item: item[1])
    if not math.isfinite(score):
        raise ValueError("no valid calibration trajectory")
    return {"cda": fitted, "mass_fixed": model.mass, "training_count": len(training),
            "holdout_count": len(holdout), "training_loss": score,
            "holdout_loss_before": loss(model.cda, holdout), "holdout_loss_after": loss(fitted, holdout),
            "bounds": [lower, upper], "iterations": iterations}
