"""File-backed experiment jobs for the capstone desktop application.

Each Gazebo trial has a fresh process and partition. The stop file is scoped to
this job; no PX4, existing bridge or unrelated simulator receives a command.
"""
import argparse
import json
import math
from pathlib import Path
import subprocess
import sys
import time

from .cli import write_json
from .experiments import percentile
from .scenario import from_dict
from .provenance import capture, ensure_unchanged
from .wind_input import wind_input_mode,initial_wind_model


def aggregate(results, requested, stopped=False, groups=True):
    radii = [row["radius"] for row in results if "radius" in row]
    launched = sum(row.get("confirmed_at") is not None or row.get("actual_release") is not None for row in results)
    hits = sum(bool(row.get("hit")) for row in results)
    completed = len([row for row in results if row.get("status") != "stopped"])
    summary = {"engine": "gz-sim8_TestFixture", "gazebo_run": bool(results),
            "status": "stopped" if stopped else "complete", "requested": requested,
            "completed": completed, "launched": launched, "hits": hits,
            "hit_fraction_completed": hits/completed if completed else None,
            "hit_fraction_launched": hits/launched if launched else None,
            "mean_radial_error_m": sum(radii)/len(radii) if radii else None,
            "p95_radial_error_m": percentile(radii, .95), "results": results}
    withheld = [r for r in results if r.get("status")!="stopped" and r.get("confirmed_at") is None and r.get("actual_release") is None]
    summary["withheld"] = len(withheld)
    summary["missed"] = sum(r.get("status")!="stopped" and not r.get("hit",False) and
                             (r.get("confirmed_at") is not None or r.get("actual_release") is not None) for r in results)
    modes={r.get('wind_input_mode','sensor' if r.get('wind_source')=='gnss_attitude_3d_airspeed' else 'configured') for r in results}
    summary['wind_input_mode']=next(iter(modes)) if len(modes)==1 else 'mixed' if modes else None
    summary["distribution_exceeded_releases"]=sum(bool(r.get("distribution_exceeded")) and
        (r.get("confirmed_at") is not None or r.get("actual_release") is not None) for r in results)
    for name in ("nominal_receiver_miss","nominal_center_exceeded"):
        summary[name+"_releases"]=sum(bool(r.get(name)) and
            (r.get("confirmed_at") is not None or r.get("actual_release") is not None) for r in results)
    reasons = [r.get("last_controller_reason") or r.get("status","unknown") for r in withheld]
    summary["withheld_reasons"] = {k:reasons.count(k) for k in sorted(set(reasons))}
    if groups:
        names = sorted({r.get("case",{}).get("profile","fixed") for r in results})
        summary["by_profile"] = {name:aggregate([r for r in results if r.get("case",{}).get("profile","fixed")==name],
                                               sum(r.get("case",{}).get("profile","fixed")==name for r in results),
                                               stopped,False) for name in names}
        for group in summary["by_profile"].values():
            group.pop("results")
    return summary


def predict(scenario):
    mode=wind_input_mode(scenario.raw)
    dynamics=initial_wind_model(scenario.raw,scenario.dynamics)
    solution = scenario.solver.solve(scenario.carrier.initial.time, scenario.predict(),
                                     dynamics, scenario.target, scenario.terrain, scenario.delta_v,
                                     release_window=scenario.raw.get("lab_release_window"))
    prediction = solution.summary()
    prediction.update(objective=scenario.solver.config.objective,center_limit_m=scenario.solver.config.max_arrival_error)
    prediction["distribution_mode"]="enforce" if scenario.raw.get("uncertainty_policy",{}).get("enforce",False) else "log_only"
    prediction["release_mode"]="ideal_calculated_state"
    prediction['wind_input_mode']=mode
    prediction['wind_source']='unobserved_zero_prior' if mode=='sensor' else 'configured_wind'
    prediction['wind_estimate_valid']=mode=='configured'
    if solution.release is not None:
        cfg = scenario.controller_config
        prediction.update(t_actuate=solution.release.time-cfg.mechanism_delay,
                          t_deadline=solution.release.time-cfg.mechanism_delay-cfg.lead_time,
                          release_range_m=math.hypot(solution.release.position.x-scenario.target.center.x,
                                                     solution.release.position.y-scenario.target.center.y))
    return prediction


def _run_batch(request_path, output, notify=None, stop_path=None, deadline=None, implementation=None):
    output = Path(output).resolve()
    output.mkdir(parents=True, exist_ok=False)
    notify = notify or (lambda row: print(json.dumps(row, ensure_ascii=False), flush=True))
    stop = Path(stop_path) if stop_path is not None else Path(request_path).with_suffix(".stop")
    request = json.loads(Path(request_path).read_text(encoding="utf-8-sig"))
    implementation = implementation or capture(request.get("desktop_version","unknown"))
    ensure_unchanged(implementation)
    write_json(output / "implementation.json", implementation)
    write_json(output / "request.json", request)
    scenario = from_dict(request["scenario"])
    mode = request.get("mode", "solve")
    show_gui = request.get("show_gazebo", False)
    if not isinstance(show_gui, bool):
        raise ValueError("show_gazebo must be a boolean")
    if mode not in ("solve", "gazebo"):
        raise ValueError("unknown desktop experiment mode")
    trials, seed = request.get("trials", 1), request.get("seed", 1234)
    if isinstance(trials, bool) or not isinstance(trials, int) or not 1 <= trials <= 10000:
        raise ValueError("trials must be an integer in 1..10000")
    prediction = predict(scenario)
    write_json(output / "prediction.json", prediction)
    notify({"event": "prediction", "prediction": prediction})
    if mode == "solve":
        ensure_unchanged(implementation)
        summary = {"engine": "ccrp_prediction", "gazebo_run": False, "status": "complete",
                   "prediction": prediction, "results": [], "implementation":implementation}
        write_json(output / "summary.json", summary)
        notify({"event": "complete", "summary": summary})
        return summary
    # Importing the laboratory is harmless; native Gazebo imports occur only in
    # the child trial, after its isolated environment and affinity are set.
    from .gazebo import prepare
    noise = request.get("noise", {})
    results = []
    campaign = request.get("campaign",{})
    if not isinstance(campaign.get("enabled",False),bool):
        raise ValueError("campaign enabled must be a boolean")
    if campaign.get("enabled",False):
        from .campaign import make_cases
        cases = make_cases(scenario.raw,campaign,trials,request.get("case_seed",seed))
    else:
        cases = [{"trial":i+1,"profile":"fixed","scenario":scenario.raw} for i in range(trials)]
    (output/"cases.jsonl").write_text("".join(json.dumps(c,allow_nan=False)+"\n" for c in cases),encoding="utf-8")
    _scenario_file(output, scenario.raw)
    for trial in range(trials):
        if stop.exists():
            break
        if deadline is not None and time.monotonic()>=deadline:
            break
        ensure_unchanged(implementation)
        case = cases[trial]
        trial_scenario = from_dict(case["scenario"])
        case_prediction = predict(trial_scenario)
        case_input = output/("case_%05d.json"%trial)
        write_json(case_input,case["scenario"])
        notify({"event":"prediction","prediction":case_prediction,"case":case})
        manifest = prepare(case_input,
                           output / ("trial_%05d" % trial),
                           step=request.get("step", .001), seed=seed+trial,
                           position_sigma=noise.get("position_sigma", 0),
                           velocity_sigma=noise.get("velocity_sigma", 0),
                           mechanism_sigma=noise.get("mechanism_sigma", 0),
                           clock_sigma=noise.get("clock_sigma", 0), show_gui=show_gui,
                           wind_sigma=noise.get("wind_sigma",0),gust_sigma=noise.get("gust_sigma",0),
                           gust_period_s=noise.get("gust_period_s",2),implementation=implementation)
        notify({"event": "trial_started", "index": trial+1, "total": trials, "show_gazebo": show_gui,"case":case})
        command = [sys.executable, "-m", "ccrp.gazebo", "run", str(manifest),
                   "--concurrent", "--stop-file", str(stop)]
        with (manifest.parent / "stdout.log").open("w", encoding="utf-8") as stdout, \
             (manifest.parent / "stderr.log").open("w", encoding="utf-8") as stderr:
            process = subprocess.Popen(command, stdout=stdout, stderr=stderr)
            try:
                process.wait(timeout=300)
            except BaseException:
                # Only a process created by this job is eligible for cleanup.
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                raise
        files = list(manifest.parent.glob("run_*/summary.json"))
        if process.returncode or len(files) != 1:
            raise RuntimeError("Gazebo trial failed; see " + str(manifest.parent / "stderr.log"))
        result = json.loads(files[0].read_text(encoding="utf-8"))
        # A source update during the child run cannot enter this job's totals.
        # The raw native logs remain in the trial directory for inspection.
        ensure_unchanged(implementation)
        result["implementation"] = implementation
        write_json(files[0], result)
        result["result_file"] = str(files[0])
        result["case"] = case
        result["initial_prediction"] = case_prediction
        results.append(result)
        partial = aggregate(results, trials, stop.exists())
        partial["implementation"] = implementation
        if not stop.exists():
            partial["status"] = "running"
        partial["prediction"] = result.get("prediction") or case_prediction
        write_json(output / "summary.json", partial)
        notify({"event": "trial", "index": trial+1, "total": trials, "result": result,
                "summary":{k:v for k,v in partial.items() if k!="results"}})
        if result.get("status") == "stopped":
            break
    summary = aggregate(results, trials, stop.exists() or any(r.get("status")=="stopped" for r in results))
    summary["implementation"] = implementation
    if summary["status"]!="stopped" and len(results)<trials and deadline is not None and time.monotonic()>=deadline:
        summary["status"] = "time_limit"
    summary["prediction"] = (results[-1].get("prediction") or results[-1]["initial_prediction"]) if results else prediction
    write_json(output / "summary.json", summary)
    notify({"event": "complete", "summary": summary})
    return summary


def run_job(request_path, output, notify=None):
    """Old requests remain single batches; repeated jobs use a bounded journal."""
    request=json.loads(Path(request_path).read_text(encoding="utf-8-sig"))
    implementation=capture(request.get("desktop_version","unknown"))
    if request.get("mode","solve")=="solve" or "repeat" not in request:
        return _run_batch(request_path,output,notify,implementation=implementation)
    from .repetition import run_repeated
    def batch(*args,**kwargs):
        return _run_batch(*args,**kwargs,implementation=implementation)
    return run_repeated(request_path,output,request,batch,notify,implementation=implementation)


def _scenario_file(output, raw):
    path = output / "scenario.json"
    write_json(path, raw)
    return path


def main(argv=None):
    parser = argparse.ArgumentParser(description="Capstone desktop CCRP experiment job")
    parser.add_argument("--request", required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    existed = Path(args.out).exists()
    try:
        run_job(args.request, args.out)
        return 0
    except Exception as exc:
        # A failure always has a durable machine-readable record for the UI.
        output = Path(args.out)
        if not existed and output.is_dir() and not (output / "error.json").exists():
            write_json(output / "error.json", {"error": str(exc)})
            summary_path = output / "summary.json"
            if summary_path.exists():
                summary = json.loads(summary_path.read_text(encoding="utf-8"))
                summary.update(status="failed", error=str(exc))
                write_json(summary_path, summary)
        print(json.dumps({"event": "error", "error": str(exc)}, ensure_ascii=False), flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
