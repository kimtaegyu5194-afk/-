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

from ccrp.campaign import make_cases, PROFILES                       # noqa: E402
from ccrp.controller import Controller                               # noqa: E402
from ccrp.ideal_release import calculated_state, plan_exact_events   # noqa: E402
from ccrp.reference import reference_flight                          # noqa: E402
from ccrp.scenario import from_dict                                  # noqa: E402
from ccrp.scheduler import Executor, ExecutorConfig                  # noqa: E402
from ccrp.types import State, Vec3                                   # noqa: E402
from ccrp.wind import perturbed_model, arrival_policy                # noqa: E402
from ccrp.wind_input import initial_wind_model                       # noqa: E402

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


def run_case(case, seed, noise, control_period):
    scenario = from_dict(case["scenario"])
    if noise.get("accel_sigma", 0) or noise.get("accel_bias_sigma", 0):
        scenario = NoisyAccelScenario(scenario, noise.get("accel_sigma", 0),
                                      noise.get("accel_bias_sigma", 0), random.Random(seed + 7777),
                                      noise.get("accel_filter_tau", 0))
    actual, _ = perturbed_model(scenario.dynamics, random.Random(seed + 32452843),
                                noise.get("wind_sigma", 0), noise.get("gust_sigma", 0),
                                noise.get("gust_period_s", 2), scenario.carrier.initial.time)
    estimated = initial_wind_model(scenario.raw, scenario.dynamics)
    context = {"now": scenario.carrier.initial.time, "release_due": None, "done": False}

    def actuate(reservation):
        context["release_due"] = reservation.release_at
        context["planned"] = calculated_state(controller.last_solution, reservation)
        context["solution"] = controller.last_solution.summary()

    executor = Executor("offline", actuate, ExecutorConfig(late_tolerance=0.005, contact_timeout=0.5))
    controller = Controller(scenario.solver, executor, estimated, scenario.target, scenario.terrain,
                            scenario.delta_v, scenario.controller_config,
                            carrier_factory=lambda obs, h: scenario.predict(obs, h),
                            arrival_policy=arrival_policy(scenario.raw, noise, seed),
                            clock=lambda: context["now"],
                            release_window=scenario.raw.get("lab_release_window"))
    manifest = {"noise": {"position_sigma": noise.get("position_sigma", 0),
                          "velocity_sigma": noise.get("velocity_sigma", 0)},
                "control_period": control_period, "seed": seed}
    plan_exact_events(scenario, actual, manifest, random.Random(seed), context, controller, executor,
                      Journal(), [], [], [])
    row = {"profile": case["profile"], "conditions": case["conditions"]}
    planned = context.get("planned")
    if planned is None:
        reasons = [e["reason"] for e in controller.events]
        row.update(launched=False, reason=(context.get("result") or {}).get("status"),
                   last_reason=reasons[-1] if reasons else None)
        return row
    truth = scenario.carrier.state_at(planned.time)
    truth_release = State(planned.time, truth.position, truth.velocity + scenario.delta_v)
    target = scenario.target
    out = {}
    for name, start in (("ideal", planned), ("truth", truth_release)):
        status, arrival = reference_flight(start, actual, target.surface, scenario.terrain, 0.002,
                                           carrier_state=truth)
        along, across = target.path_errors(arrival.position)
        out[name] = {"status": status, "e_along": along, "e_across": across,
                     "radius": math.hypot(along, across),
                     "hit": status == "target" and target.contains(arrival.position)}
    row.update(launched=True, release_time=planned.time, ideal=out["ideal"], truth=out["truth"],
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
    ap.add_argument("--control-period", type=float, default=0.05)
    ap.add_argument("--base", help="기본 시나리오 JSON (없으면 내장 BASE)")
    ap.add_argument("--out")
    args = ap.parse_args()

    base = json.loads(Path(args.base).read_text()) if args.base else copy.deepcopy(BASE)
    campaign = {"profiles": args.profiles, "prediction_kind": args.prediction_kind}
    cases = make_cases(base, campaign, args.trials, args.seed)
    noise = {"position_sigma": args.position_sigma, "velocity_sigma": args.velocity_sigma,
             "wind_sigma": args.wind_sigma, "accel_sigma": args.accel_sigma,
             "accel_bias_sigma": args.accel_bias_sigma, "accel_filter_tau": args.accel_filter_tau}
    rows = []
    for i, case in enumerate(cases):
        rows.append(run_case(case, args.seed + i, noise, args.control_period))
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
