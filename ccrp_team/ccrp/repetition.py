"""Repeat whole experiment batches, with cooperative stop and durable per-cycle logs."""
from bisect import insort
from collections import Counter,deque
import copy
import json
import math
from pathlib import Path
import time

from .cli import write_json
from .types import finite
from .provenance import ensure_unchanged
from .wind_input import wind_input_mode

RECENT_RESULTS=200


def settings(request):
    repeat=request.get("repeat",{})
    count=repeat.get("count",1)
    if isinstance(count,bool) or not isinstance(count,int) or not 0<=count<=100000:
        raise ValueError("repeat count must be an integer in 0..100000; 0 means unlimited")
    hours,interval=repeat.get("hours",0),repeat.get("interval_s",0)
    finite("repeat timing",hours,interval)
    if not 0<=hours<=168 or not 0<=interval<=86400:
        raise ValueError("repeat timing outside supported range")
    resample=repeat.get("resample",True)
    if not isinstance(resample,bool):
        raise ValueError("repeat resample must be a boolean")
    trials=request.get("trials",1)
    if isinstance(trials,bool) or not isinstance(trials,int) or not 1<=trials<=10000:
        raise ValueError("trials must be an integer in 1..10000")
    seed=request.get("seed",1234)
    if isinstance(seed,bool) or not isinstance(seed,int) or seed<0:
        raise ValueError("seed must be a nonnegative integer")
    return count,hours,interval,resample,trials,seed


class Totals:
    def __init__(self):
        self.count=0
        self.completed=self.launched=self.hits=self.withheld=self.missed=0
        self.distribution_exceeded_releases=0
        self.nominal_receiver_miss_releases=self.nominal_center_exceeded_releases=0
        self.reasons=Counter()
        self.radii=[]
        self.radius_sum=0.0
        self.groups={}
        self.modes=set()

    def add(self,row,group=True):
        self.count+=1
        self.modes.add(row.get('wind_input_mode','sensor' if row.get('wind_source')=='gnss_attitude_3d_airspeed' else 'configured'))
        complete=row.get("status")!="stopped"
        launched=row.get("confirmed_at") is not None or row.get("actual_release") is not None
        hit=bool(row.get("hit"))
        self.completed+=complete
        self.launched+=launched
        self.distribution_exceeded_releases+=launched and bool(row.get("distribution_exceeded"))
        self.nominal_receiver_miss_releases+=launched and bool(row.get("nominal_receiver_miss"))
        self.nominal_center_exceeded_releases+=launched and bool(row.get("nominal_center_exceeded"))
        self.hits+=hit
        self.withheld+=complete and not launched
        self.missed+=complete and launched and not hit
        if complete and not launched:
            self.reasons[row.get("last_controller_reason") or row.get("status","unknown")]+=1
        if "radius" in row:
            insort(self.radii,row["radius"])
            self.radius_sum+=row["radius"]
        if group:
            name=row.get("case",{}).get("profile","fixed")
            self.groups.setdefault(name,Totals()).add(row,False)

    def summary(self):
        p95=None
        if self.radii:
            index=(len(self.radii)-1)*.95
            left,right=math.floor(index),math.ceil(index)
            p95=self.radii[left]+(self.radii[right]-self.radii[left])*(index-left)
        return {"completed":self.completed,"launched":self.launched,"hits":self.hits,
                "wind_input_mode":next(iter(self.modes)) if len(self.modes)==1 else 'mixed' if self.modes else None,
                "distribution_exceeded_releases":self.distribution_exceeded_releases,
                "nominal_receiver_miss_releases":self.nominal_receiver_miss_releases,
                "nominal_center_exceeded_releases":self.nominal_center_exceeded_releases,
                "withheld":self.withheld,"missed":self.missed,
                "hit_fraction_completed":self.hits/self.completed if self.completed else None,
                "hit_fraction_launched":self.hits/self.launched if self.launched else None,
                "mean_radial_error_m":self.radius_sum/len(self.radii) if self.radii else None,
                "p95_radial_error_m":p95,"withheld_reasons":dict(self.reasons),
                "by_profile":{k:v.summary() for k,v in self.groups.items()}}


def run_repeated(request_path, output, request, batch, notify=None, implementation=None):
    count,hours,interval,resample,trials,seed=settings(request)
    output=Path(output).resolve()
    output.mkdir(parents=True,exist_ok=False)
    notify=notify or (lambda row:print(json.dumps(row,ensure_ascii=False),flush=True))
    stop=Path(request_path).with_suffix(".stop")
    began=time.monotonic()
    deadline=began+hours*3600 if hours else None
    total=Totals()
    recent=deque(maxlen=RECENT_RESULTS)
    current_cycle=finished_cycles=0
    prediction=None
    status="running"
    write_json(output/"request.json",request)
    if implementation is not None:
        write_json(output/"implementation.json",implementation)

    def summary():
        data=total.summary()
        if not total.count:data['wind_input_mode']=wind_input_mode(request.get('scenario',{}))
        if implementation is not None:
            data["implementation"]=implementation
        data.update(engine="gz-sim8_TestFixture",gazebo_run=bool(total.count),status=status,
                    requested=trials*count if count else None,results=list(recent),
                    results_total=total.count,results_retained=len(recent),recent_limit=RECENT_RESULTS,
                    prediction=prediction,repeat={"count":count,"hours":hours,"interval_s":interval,
                     "resample":resample,"current_cycle":current_cycle,"completed_cycles":finished_cycles,
                     "trials_per_cycle":trials,"elapsed_s":time.monotonic()-began})
        return data

    def publish():
        data=summary()
        write_json(output/"summary.json",data)
        return {k:v for k,v in data.items() if k!="results"}

    try:
        while not count or current_cycle<count:
            if stop.exists():
                status="stopped"
                break
            if deadline is not None and time.monotonic()>=deadline:
                status="time_limit"
                break
            if implementation is not None:
                ensure_unchanged(implementation)
            current_cycle+=1
            cycle_request=copy.deepcopy(request)
            cycle_request.pop("repeat",None)
            # Fresh realizations for repeated measurements; scenario reuse is a
            # separate choice from sensor/mechanism noise realizations.
            cycle_request["seed"]=seed+(current_cycle-1)*trials
            cycle_request["case_seed"]=cycle_request["seed"] if resample else seed
            cycle_input=output/("cycle_%06d-input.json"%current_cycle)
            cycle_output=output/("cycle_%06d"%current_cycle)
            write_json(cycle_input,cycle_request)
            notify({"event":"cycle_started","cycle":current_cycle,"cycles":count or None,
                    "trials_per_cycle":trials,"summary":publish()})

            def forward(message):
                nonlocal prediction
                message=dict(message)
                message.update(cycle=current_cycle,cycles=count or None)
                if message["event"]=="prediction":
                    prediction=message["prediction"]
                elif message["event"]=="trial":
                    result=message["result"]
                    if result.get('wind_input_mode',wind_input_mode(request.get('scenario',{})))!=wind_input_mode(request.get('scenario',{})):
                        raise RuntimeError('Mixed wind input modes cannot enter one experiment')
                    if implementation is not None and result.get("implementation")!=implementation:
                        raise RuntimeError("Mixed CCRP implementations cannot enter one experiment")
                    prediction=result.get("prediction") or prediction
                    result.update(cycle=current_cycle,trial_in_cycle=message["index"],global_index=total.count+1)
                    total.add(result)
                    recent.append(result)
                    with (output/"trials.jsonl").open("a",encoding="utf-8") as stream:
                        stream.write(json.dumps({"global_index":total.count,"cycle":current_cycle,
                            "trial_in_cycle":message["index"],"result_file":result.get("result_file"),
                            "status":result["status"],"hit":result.get("hit",False)},allow_nan=False)+"\n")
                    message["global_index"]=total.count
                    message["summary"]=publish()
                elif message["event"]=="complete":
                    return  # Only the outer job emits its terminal event.
                notify(message)

            cycle=batch(cycle_input,cycle_output,forward,stop_path=stop,deadline=deadline)
            if cycle["status"]=="complete":
                finished_cycles+=1
            with (output/"cycles.jsonl").open("a",encoding="utf-8") as stream:
                stream.write(json.dumps({"cycle":current_cycle,"path":str(cycle_output),
                    "seed":cycle_request["seed"],"case_seed":cycle_request["case_seed"],
                    "status":cycle["status"],"completed":cycle["completed"]})+"\n")
            notify({"event":"cycle_finished","cycle":current_cycle,"cycles":count or None,"summary":publish()})
            if cycle["status"] in ("stopped","time_limit"):
                status=cycle["status"]
                break
            if count and current_cycle>=count:
                status="complete"
                break
            until=time.monotonic()+interval
            if interval:
                notify({"event":"repeat_wait","cycle":current_cycle,"seconds":interval,"summary":publish()})
            while time.monotonic()<until and not stop.exists():
                if deadline is not None and time.monotonic()>=deadline:
                    break
                time.sleep(max(0,min(.05,until-time.monotonic())))
        if stop.exists():
            status="stopped"
        elif status=="running":
            status="time_limit" if deadline is not None and time.monotonic()>=deadline else "complete"
    except BaseException:
        status="failed"
        publish()
        raise
    data=summary()
    write_json(output/"summary.json",data)
    notify({"event":"complete","summary":data})
    return data
