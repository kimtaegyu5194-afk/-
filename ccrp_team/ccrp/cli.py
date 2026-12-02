import argparse
from dataclasses import asdict
import json
from pathlib import Path

from .scenario import load
from .experiments import monte_carlo, calibrate_delay, calibrate_drag
from .controller import Observation, Controller
from .scheduler import Executor, Reservation
from .types import State, Vec3
from .wind import arrival_policy


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False) + "\n", encoding="utf-8")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Independent CCRP calculation and experiments")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("solve", "monte-carlo", "replay", "plan"):
        command = commands.add_parser(name)
        command.add_argument("scenario")
        command.add_argument("--out")
        if name == "monte-carlo":
            command.add_argument("--trials", type=int, default=100)
            command.add_argument("--seed", type=int, default=1234)
            command.add_argument("--reference-step", type=float, default=0.003)
        if name == "replay":
            command.add_argument("observations", help="JSONL observations already in the executor clock")
    delay = commands.add_parser("calibrate-delay")
    delay.add_argument("records")
    delay.add_argument("--out")
    drag = commands.add_parser("calibrate-drag")
    drag.add_argument("scenario")
    drag.add_argument("records")
    drag.add_argument("--lower", type=float, default=0.0)
    drag.add_argument("--upper", type=float, default=0.1)
    drag.add_argument("--out")
    args = parser.parse_args(argv)
    try:
        if args.command in ("calibrate-delay", "calibrate-drag"):
            records = [json.loads(line) for line in Path(args.records).read_text(encoding="utf-8").splitlines() if line.strip()]
            if args.command == "calibrate-delay":
                result = calibrate_delay(records)
            else:
                scenario = load(args.scenario)
                result = calibrate_drag(records, scenario.dynamics, scenario.target, scenario.solver.integrator,
                                        args.lower, args.upper)
        else:
            scenario = load(args.scenario)
            if args.command == "solve":
                solution = scenario.solver.solve(scenario.carrier.initial.time, scenario.predict(), scenario.dynamics,
                                                 scenario.target, scenario.terrain, scenario.delta_v,
                                                 release_window=scenario.raw.get("lab_release_window"))
                result = solution.summary()
                if solution.release is not None:
                    cfg = scenario.controller_config
                    result.update(t_actuate=solution.release.time - cfg.mechanism_delay,
                                  t_deadline=solution.release.time - cfg.mechanism_delay - cfg.lead_time)
            elif args.command == "plan":
                from .planner import plan_approach
                import math
                initial = scenario.carrier.initial
                velocity = initial.velocity
                plan = plan_approach(scenario.solver.integrator, scenario.dynamics, scenario.target, scenario.terrain,
                                     velocity.horizontal().norm(), math.atan2(velocity.y, velocity.x),
                                     scenario.target.surface.distance(initial), scenario.delta_v,
                                     vertical_speed=velocity.z)
                result = plan.summary()
            elif args.command == "monte-carlo":
                result, rows = monte_carlo(scenario, args.trials, args.seed, reference_step=args.reference_step)
                if args.out:
                    output = Path(args.out)
                    output.mkdir(parents=True, exist_ok=True)
                    write_json(output / "summary.json", result)
                    write_json(output / "scenario.json", scenario.raw)
                    (output / "trials.jsonl").write_text("".join(json.dumps(r, allow_nan=False) + "\n" for r in rows), encoding="utf-8")
            else:
                commands_out = []
                executor = Executor("replay", lambda r: commands_out.append(asdict(r)))
                controller = Controller(scenario.solver, executor, scenario.dynamics, scenario.target,
                                        scenario.terrain, scenario.delta_v, scenario.controller_config,
                                        carrier_factory=lambda obs,horizon:scenario.predict(obs,horizon),
                                        arrival_policy=arrival_policy(scenario.raw,scenario.raw.get("lab_noise",{})),
                                        release_window=scenario.raw.get("lab_release_window"))
                source = Path(args.observations).read_text(encoding="utf-8").splitlines()
                last_now = -float("inf")
                for line in source:
                    if not line.strip():
                        continue
                    row = json.loads(line)
                    now = row["now"]
                    if now < last_now:
                        raise ValueError("replay must be ordered in executor time")
                    last_now = now
                    observation = Observation(State(row["time"], Vec3.of(row["position"]), Vec3.of(row["velocity"])),
                                              Vec3.of(row.get("acceleration", (0, 0, 0))),
                                              **row.get("quality", {}))
                    controller.update(now, observation)
                    if "confirmed_at" in row:
                        executor.confirm(row["confirmed_at"])
                result = {"engine": "offline_replay", "phase": executor.phase.value,
                          "actuation_commands": commands_out, "executor_events": executor.events,
                          "controller_events": controller.events}
        if args.out and args.command != "monte-carlo":
            write_json(args.out, result)
        print(json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False))
        return 0
    except (ValueError, KeyError, TypeError, OSError) as exc:
        parser.exit(2, "ccrp: " + str(exc) + "\n")


if __name__ == "__main__":
    raise SystemExit(main())
