"""Isolated Gazebo Harmonic laboratory. Importing this module starts nothing.

The fixture uses a scripted carrier (not a flight controller), the portable
CCRP controller/executor, and Gazebo physics for the released payload. Force
application is independent of the predictor's acceleration/integration code.
"""
import argparse
from dataclasses import asdict
import importlib.util
import json
import math
import os
from pathlib import Path
import random
import re
import shutil
import subprocess
import sys
import time
import uuid
import xml.etree.ElementTree as ET

from .cli import write_json
from .controller import Controller, Observation
from .physics import LinearDrag
from .wind_sensing import SensorConfig,SensorRig,WindEstimator
from .wind_input import wind_input_mode,initial_wind_model
from .uncertainty import SampledArrivalPolicy
from .wind import perturbed_model, sigma_vector, arrival_policy
from .recording import TrialJournal
from .provenance import capture,ensure_unchanged
from .ideal_release import MODE,calculated_state,compare_initial_state,plan_exact_events,record_carrier
from .experiments import percentile
from .scenario import load
from .scheduler import Executor, ExecutorConfig, Phase
from .types import State, Vec3, positive
from .integrator import bind as bind_dynamics
from .lab_forces import lab_loads, _to_world, _to_body
from .payloads import RigidBodyPayload, euler_from_quat


def lab_drag_force(model, time, position, velocity):
    """Simulator force law, independent of Dynamics.acceleration/RK4."""
    wind = model.wind(time, position)
    relative = tuple(v-w for v, w in zip(velocity.values(), wind.values()))
    coefficient = model.drag_coefficient if isinstance(model, LinearDrag) else 0.5*model.density*model.cda*math.sqrt(sum(u*u for u in relative))
    return Vec3(*(-coefficient*u for u in relative))


def iteration_budget(horizon, step):
    """A fixed physics step must never evaluate the carrier beyond its horizon."""
    return max(0,math.floor((horizon+1e-9)/step))


def active_experiments(proc_root=Path("/proc")):
    """Read process metadata only; never signal processes or contact a world."""
    if not proc_root.is_dir():
        return []
    active = []
    for entry in proc_root.iterdir():
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        try:
            args = (entry / "cmdline").read_bytes().split(b"\0")
            args = [s.decode(errors="replace") for s in args if s]
        except (OSError, PermissionError):
            continue
        if not args:
            continue
        command = " ".join(args)
        executable = Path(args[0]).name
        is_ccrp_world = "ccrp.gazebo" in args and "run" in args
        is_gz = executable in ("gz", "gz-sim-server", "gzserver") or command.startswith("gz sim ") or is_ccrp_world
        is_px4 = executable == "px4"
        is_lab = any(Path(arg).name == "recovery_lab.py" for arg in args[:4])
        if is_gz or is_px4 or is_lab:
            active.append({"pid": int(entry.name), "kind": "gazebo" if is_gz else "px4" if is_px4 else "recovery_lab"})
    return sorted(active, key=lambda value: value["pid"])


def availability(proc_root=Path("/proc")):
    running = active_experiments(proc_root)
    return {"can_start": os.name == "posix" and proc_root.is_dir() and not running,
            "active_experiments": running, "server_started": False}


def prepare(scenario_path, output, step=0.001, control_period=0.05, seed=1234,
            position_sigma=0.0, velocity_sigma=0.0, mechanism_sigma=0.0, clock_sigma=0.0,
            show_gui=False,wind_sigma=0.0,gust_sigma=0.0,gust_period_s=2.0,implementation=None):
    if not isinstance(show_gui, bool):
        raise ValueError("show_gui must be a boolean")
    positive("physics step", step)
    positive("control period", control_period)
    if control_period < step:
        raise ValueError("control period must not be shorter than physics step")
    for name, value in (("position_sigma", position_sigma), ("velocity_sigma", velocity_sigma),
                        ("mechanism_sigma", mechanism_sigma), ("clock_sigma", clock_sigma)):
        positive(name, value, zero=True)
    sigma_vector(wind_sigma);sigma_vector(gust_sigma);positive("gust period",gust_period_s)
    scenario = load(scenario_path)
    mode=wind_input_mode(scenario.raw)
    if mode=='sensor':SensorConfig(**scenario.raw.get('wind_sensor',{}))
    if not 0 <= scenario.carrier.initial.time <= 1e9:
        raise ValueError("invalid fixture epoch")
    output = Path(output).resolve()
    output.mkdir(parents=True, exist_ok=False)
    session = "ccrp_" + uuid.uuid4().hex
    snapshot = output / "scenario.json"
    write_json(snapshot, scenario.raw)
    world = ET.Element("sdf", version="1.9")
    w = ET.SubElement(world, "world", name=session)
    ET.SubElement(w, "gravity").text = " ".join(map(str, scenario.dynamics.gravity.values()))
    physics = ET.SubElement(w, "physics", name="ccrp_physics", type="ignored")
    ET.SubElement(physics, "max_step_size").text = str(step)
    ET.SubElement(physics, "real_time_factor").text = "0"
    ET.SubElement(w, "plugin", filename="gz-sim-physics-system", name="gz::sim::systems::Physics")
    model = ET.SubElement(w, "model", name="payload")
    ET.SubElement(model, "pose").text = " ".join(map(str, (*scenario.carrier.initial.position.values(), 0, 0, 0)))
    link = ET.SubElement(model, "link", name="body")
    inertial = ET.SubElement(link, "inertial")
    ET.SubElement(inertial, "mass").text = str(scenario.dynamics.mass)
    inertia = ET.SubElement(inertial, "inertia")
    rigid = isinstance(scenario.dynamics, RigidBodyPayload)
    values = scenario.dynamics.inertia_kg_m2.values() if rigid else (0.001 * scenario.dynamics.mass,)*3
    for axis, value in zip(("ixx", "iyy", "izz"), values):
        ET.SubElement(inertia, axis).text = repr(float(value))
    for axis in ("ixy", "ixz", "iyz"):
        ET.SubElement(inertia, axis).text = "0"
    # Point-centre arrival is measured at the receiver plane; no catcher collision
    # or shape-dependent contact is part of this laboratory.
    visual = ET.SubElement(link, "visual", name="payload_marker")
    sphere = ET.SubElement(ET.SubElement(visual, "geometry"), "sphere")
    ET.SubElement(sphere, "radius").text = "0.05"
    receiver = ET.SubElement(w, "model", name="receiver_marker")
    ET.SubElement(receiver, "static").text = "true"
    yaw = math.atan2(scenario.target.along.y, scenario.target.along.x)
    ET.SubElement(receiver, "pose").text = " ".join(map(str, (*scenario.target.center.values(), 0, 0, yaw)))
    marker = ET.SubElement(ET.SubElement(receiver, "link", name="marker"), "visual", name="receiver")
    box = ET.SubElement(ET.SubElement(marker, "geometry"), "box")
    ET.SubElement(box, "size").text = f"{2*scenario.target.half_along} {2*scenario.target.half_across} 0.01"
    if show_gui:
        from .viewer import decorate
        decorate(w, scenario, output)
    ET.ElementTree(world).write(output / "world.sdf", encoding="utf-8", xml_declaration=True)
    manifest = {"format": 1, "session": session, "partition": session,
                "release_mode":MODE,
                "wind_input_mode":mode,
                "implementation":implementation or capture(),
                "world": "world.sdf", "scenario": "scenario.json", "step": step,
                "control_period": control_period, "seed": seed, "show_gui": show_gui,
                "noise": {"position_sigma": position_sigma, "velocity_sigma": velocity_sigma,
                          "mechanism_sigma": mechanism_sigma, "clock_sigma": clock_sigma,
                          "wind_sigma":sigma_vector(wind_sigma).values(),"gust_sigma":sigma_vector(gust_sigma).values(),
                          "gust_period_s":gust_period_s},
                "state": "prepared_not_run", "gazebo_run": False,
                "engine": "gz-sim8_TestFixture", "carrier": "scripted_kinematics"}
    write_json(output / "manifest.json", manifest)
    return output / "manifest.json"


def run_fixture(manifest_path, concurrent=False, cpu=None, stop_file=None):
    check = availability()
    if not check["can_start"] and not concurrent:
        raise RuntimeError("Gazebo start blocked: " + json.dumps(check))
    if concurrent and (os.name != "posix" or not hasattr(os, "sched_setaffinity")):
        raise RuntimeError("isolated concurrent mode requires Linux CPU affinity")
    manifest_path = Path(manifest_path).resolve()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    root = manifest_path.parent
    if manifest.get("format") != 1 or re.fullmatch(r"ccrp_[0-9a-f]{32}", manifest.get("partition", "")) is None:
        raise ValueError("invalid CCRP manifest")
    if manifest.get("session") != manifest["partition"]:
        raise ValueError("session and partition must match")
    lock = root / ".run.lock"
    descriptor = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(descriptor, "w") as stream:
            stream.write(str(os.getpid()))
        resources = {"concurrent": concurrent, "existing_experiments": check["active_experiments"]}
        if concurrent:
            allowed = os.sched_getaffinity(0)
            selected = max(allowed) if cpu is None else cpu
            if selected not in allowed:
                raise ValueError("requested CPU is not allowed")
            os.sched_setaffinity(0, {selected})
            os.nice(10)
            resources.update(cpu_affinity=sorted(os.sched_getaffinity(0)), nice=os.nice(0))
        return _execute_fixture(manifest_path, manifest, resources, stop_file)
    finally:
        lock.unlink()


def _execute_fixture(manifest_path, manifest, resources, stop_file=None):
    root = manifest_path.parent
    def child(name):
        resolved = (root / manifest[name]).resolve()
        if root not in resolved.parents:
            raise ValueError("manifest path escapes experiment folder")
        return resolved
    scenario = load(child("scenario"))
    if manifest.get("implementation") is not None:ensure_unchanged(manifest["implementation"])
    world_path = child("world")
    if ET.parse(world_path).getroot().find("world").get("name") != manifest["session"]:
        raise ValueError("world name must match the isolated session")
    # Process-local environment, set before importing any Gazebo library.
    os.environ["GZ_PARTITION"] = manifest["partition"]
    os.environ["GZ_IP"] = "127.0.0.1"
    os.environ["GZ_SIM_RESOURCE_PATH"] = str(root)
    from gz.sim8 import TestFixture, World, Model, Link, world_entity
    from gz.math7 import Vector3d, Pose3d

    output = root / ("run_" + uuid.uuid4().hex)
    output.mkdir()
    rng = random.Random(manifest["seed"])
    step = manifest["step"]
    control_period = manifest["control_period"]
    noise = manifest["noise"]
    mode=wind_input_mode(scenario.raw)
    sensor_config=SensorConfig(**scenario.raw.get('wind_sensor',{})) if mode=='sensor' else None
    wind_sensor=SensorRig(sensor_config,manifest['seed']+49979687) if mode=='sensor' else None
    wind_estimator=WindEstimator(sensor_config) if mode=='sensor' else None
    estimated_dynamics=initial_wind_model(scenario.raw,scenario.dynamics)
    wind_source='gnss_attitude_3d_airspeed' if mode=='sensor' else 'configured_wind'
    # A separate RNG prevents enabling wind from changing sensor/delay draws.
    actual_dynamics,wind_realization=perturbed_model(scenario.dynamics,random.Random(manifest["seed"]+32452843),
        noise.get("wind_sigma",0),noise.get("gust_sigma",0),noise.get("gust_period_s",2),scenario.carrier.initial.time)
    requested_jitter=rng.gauss(0,noise['mechanism_sigma'])
    requested_clock_error=rng.gauss(0,noise['clock_sigma'])
    delay=scenario.controller_config.mechanism_delay
    clock_error=0.0
    begin=time.monotonic()
    context = {"now": scenario.carrier.initial.time, "next_control": scenario.carrier.initial.time,
               "release_due": None, "released": False, "done": False, "last": None,
               "model": None, "link": None, "previous": None, "result": None,
               "next_log": 0.0, "actuation": None, "release": None}
    observations = []
    trajectory = []
    carrier_trace = []
    computation_times = []
    journal=TrialJournal(output,{"manifest":manifest,"scenario":scenario.raw,"resources":resources,
        "python":sys.version,"wind_realization":wind_realization,"sampled_mechanism_delay_s":delay,
        "sampled_clock_error_s":clock_error,"nominal_center_limit_m":scenario.solver.config.max_arrival_error,
        "observation_source":"synthetic_core_inputs","carrier_source":"scripted_kinematics",
        "wind_source":wind_source,"wind_input_mode":mode,
        "wind_sensor_config":None if sensor_config is None else asdict(sensor_config),
        "wind_sensor_hardware":"virtual 3-axis air-relative velocity sensor, GNSS and attitude" if mode=='sensor' else None,
        "release_mode":MODE,"requested_mechanism_jitter_s":requested_jitter,"requested_clock_error_s":requested_clock_error,
        "applied_mechanism_jitter_s":0.0,"applied_clock_error_s":0.0,
        "logical_clock":"CCRP logical seconds; native elapsed time starts at calculated release.time"})
    shutil.copyfile(world_path,output/'world.sdf')
    write_json(output/'scenario.json',scenario.raw)
    write_json(output/'manifest.json',manifest)

    def compact(assessment):
        return None if assessment is None else {k:v for k,v in assessment.items() if k!="sample_records"}

    def controller_event(event):
        row=dict(event)
        if event.get("arrival_assessment") is not None:
            assessment=event["arrival_assessment"]
            assessment_id=journal.append("assessments",{"time":event["time"],"nominal_prediction":event["solution"],
                                                       "assessment":assessment})
            row["arrival_assessment"]={**compact(assessment),"assessment_id":assessment_id}
            context["latest_assessment"]=row["arrival_assessment"]
        journal.append("controller",row)

    def executor_event(event):
        pending=executor.reservation
        journal.append("executor",{**event,"reservation":None if pending is None else
            {**asdict(pending),"actuate_at":pending.actuate_at}})

    def actuate(reservation):
        context["actuation"] = context["now"]
        context["release_due"] = reservation.release_at
        context["planned_release"] = calculated_state(controller.last_solution,reservation)
        context["actuation_prediction"] = None if controller.last_solution is None else controller.last_solution.summary()
        context["actuation_assessment"] = compact(controller.last_assessment)
        journal.append("actuation",{"time":context["now"],"reservation":asdict(reservation),
            "prediction":context["actuation_prediction"],"assessment":controller.last_assessment,
            "actuation_time_error_s":context["now"]-reservation.actuate_at})

    executor = Executor(manifest["session"], actuate,
                        ExecutorConfig(late_tolerance=max(0.005, 2*step), contact_timeout=0.5),event_sink=executor_event)
    controller = Controller(scenario.solver, executor, estimated_dynamics, scenario.target,
                            scenario.terrain, scenario.delta_v, scenario.controller_config,
                            carrier_factory=lambda obs,horizon:scenario.predict(obs,horizon),
                            arrival_policy=arrival_policy(scenario.raw,{} if mode=='sensor' else noise,manifest["seed"]),
                            clock=lambda: context["now"],release_window=scenario.raw.get("lab_release_window"),event_sink=controller_event)
    plan_exact_events(scenario,actual_dynamics,manifest,rng,context,controller,executor,journal,
                      observations,carrier_trace,computation_times,stop_file,wind_sensor,wind_estimator)
    planned=context.get('planned_release') if not context['done'] else None
    if planned is not None:
        native_world=ET.parse(output/'world.sdf')
        attitude=euler_from_quat(planned.aux[:4]) if len(planned.aux)==7 else (0,0,0)
        native_world.getroot().find("world/model[@name='payload']/pose").text=' '.join(map(repr,(*planned.position.values(),*attitude)))
        native_world.write(output/'world.sdf',encoding='utf-8',xml_declaration=True)
        carrier_truth=scenario.carrier.state_at(planned.time)
        # The environment (rotor wake, deployment clock) is bound to the true
        # carrier at the calculated release; the predictor bound its own copy.
        context['actual_bound']=bind_dynamics(actual_dynamics,planned,carrier_truth)[0]
        write_json(output/'calculated_release.json',{'time':planned.time,'position':planned.position.values(),'velocity':planned.velocity.values(),'aux':planned.aux,
            'mode':MODE,'prediction':context['actuation_prediction'],'native_clock_origin_s':planned.time})
    fixture = TestFixture(str(output/'world.sdf')) if planned is not None else None
    vector = lambda value: Vector3d(*value.values())

    def pre(info, ecm):
        if info.paused or context["done"]:
            return
        dt = info.dt.total_seconds()
        if dt <= 0:
            return
        elapsed=info.sim_time.total_seconds()-dt
        now=planned.time+elapsed
        context["now"]=now
        if not carrier_trace or now-carrier_trace[-1]["time"]>=.02-1e-9:
            record_carrier(scenario,actual_dynamics,now,journal,carrier_trace,controller.dynamics)
        if context["model"] is None:
            model=Model(World(world_entity(ecm)).model_by_name(ecm,"payload"))
            link=Link(model.canonical_link(ecm));link.enable_velocity_checks(ecm)
            context["model"],context["link"]=model,link
        model,link=context["model"],context["link"]
        if manifest.get("show_gui",False):
            carrier_view=Model(World(world_entity(ecm)).model_by_name(ecm,"carrier_view"))
            state=scenario.carrier.state_at(now)
            angles=getattr(scenario.carrier,"angles_at",None)
            pitch,yaw=angles(now) if angles else (math.atan2(state.velocity.z,state.velocity.horizontal().norm()),math.atan2(state.velocity.y,state.velocity.x))
            carrier_view.set_world_pose_cmd(ecm,Pose3d(state.position.x,state.position.y,state.position.z+.6,0,-pitch,yaw))
        pose,velocity=link.world_pose(ecm),link.world_linear_velocity(ecm)
        if pose is None or velocity is None:
            context["done"]=True;context["result"]={"status":"initial_condition_failed","hit":False,"reason":"native_state_unavailable"};return
        position=Vec3(pose.pos().x(),pose.pos().y(),pose.pos().z())
        measured_v=Vec3(velocity.x(),velocity.y(),velocity.z())
        rot=pose.rot();orientation=(rot.w(),rot.x(),rot.y(),rot.z())
        native_w=link.world_angular_velocity(ecm)
        measured_w=Vec3() if native_w is None else Vec3(native_w.x(),native_w.y(),native_w.z())
        bound=context["actual_bound"]
        rigid=len(planned.aux)==7
        if not context["released"]:
            impulse_force=(planned.velocity-measured_v)*(scenario.dynamics.mass/dt)
            realized=State(now,position,measured_v+impulse_force*(dt/scenario.dynamics.mass),planned.aux)
            check=compare_initial_state(planned,realized)
            context["initial_condition"]=check
            if not check["valid"]:
                context["done"]=True;context["result"]={"status":"initial_condition_failed","hit":False};return
            impulse_torque=Vec3()
            aero_w=measured_w
            if rigid:
                target_w=_to_world(orientation,Vec3(*planned.aux[4:7]))
                inertia=scenario.dynamics.inertia_kg_m2
                delta_b=_to_body(orientation,target_w-measured_w)
                impulse_torque=_to_world(orientation,Vec3(inertia.x*delta_b.x,inertia.y*delta_b.y,inertia.z*delta_b.z))*(1/dt)
                context["planned_world_rate"]=target_w
                aero_w=target_w
            drag_force,aero_torque=lab_loads(bound,planned.time,now,position,planned.velocity,orientation,aero_w)
            link.add_world_wrench(ecm,vector(impulse_force+drag_force),vector(impulse_torque+aero_torque))
            context["initial_acceleration"]=actual_dynamics.gravity+drag_force/scenario.dynamics.mass
            context["initial_check_pending"]=True
            context["released"]=True;context["release"]=realized;context["previous"]=realized
            executor.confirm(now)
            journal.append("physics_input",{"time":now,"dt":dt,"phase":"release_impulse","position":position.values(),
                "velocity":realized.velocity.values(),"native_velocity_before_impulse":measured_v.values(),
                "drag_force_N":drag_force.values(),"impulse_N_s":(impulse_force*dt).values(),"applied_force_N":(impulse_force+drag_force).values(),
                "orientation_wxyz":orientation,"aero_torque_N_m":aero_torque.values(),"angular_impulse_N_m_s":(impulse_torque*dt).values()})
            journal.append("separation",{"time":now,"position":realized.position.values(),"velocity":realized.velocity.values(),
                "calculated_position":planned.position.values(),"calculated_velocity":planned.velocity.values(),
                "reserved_release_at":planned.time,"release_time_error_s":check["time_error_s"],
                "position_error_m":check["position_error_m"],"velocity_error_m_s":check["velocity_error_m_s"],
                "actual_mechanism_delay_s":now-context["actuation"],"release_mode":MODE,
                "estimated_wind":controller.dynamics.wind(now,position).values(),"actual_wind":actual_dynamics.wind(now,position).values()})
        else:
            force,torque=lab_loads(bound,planned.time,now,position,measured_v,orientation,measured_w)
            journal.append("physics_input",{"time":now,"dt":dt,"phase":"fall","position":position.values(),
                "velocity":measured_v.values(),"applied_force_N":force.values(),
                "orientation_wxyz":orientation,"angular_velocity_world":measured_w.values(),"applied_torque_N_m":torque.values()})
            link.add_world_wrench(ecm,vector(force),vector(torque))

    def post(info, ecm):
        if context["done"] or not context["released"]:
            return
        now = planned.time + info.sim_time.total_seconds()
        link = context["link"]
        pose, velocity = link.world_pose(ecm), link.world_linear_velocity(ecm)
        if pose is None or velocity is None:
            return
        state = State(now, Vec3(pose.pos().x(), pose.pos().y(), pose.pos().z()),
                      Vec3(velocity.x(), velocity.y(), velocity.z()))
        if context.pop("initial_check_pending",False):
            inferred=state.velocity-context["initial_acceleration"]*info.dt.total_seconds()
            realized=State(planned.time,context["release"].position,inferred,planned.aux)
            check=compare_initial_state(planned,realized)
            check["native_velocity_verified"]=True
            if "planned_world_rate" in context:
                native_w=link.world_angular_velocity(ecm)
                rate=Vec3(native_w.x(),native_w.y(),native_w.z())
                # One step of aerodynamic/gyroscopic torque is the only allowed difference.
                check["angular_rate_error_rad_s"]=(rate-context["planned_world_rate"]).norm()
                check["valid"]=check["valid"] and check["angular_rate_error_rad_s"]<=5e-2
            context["initial_condition"]=check;context["release"]=realized
            journal.append("initial_condition",{"time":planned.time,"expected":asdict(planned),"realized":asdict(realized),
                "native_first_step_velocity":state.velocity.values(),"native_inferred_initial_velocity":inferred.values(),**check})
            if not check["valid"]:
                context["done"]=True;context["result"]={"status":"initial_condition_failed","hit":False};return
        rot=pose.rot();native_w=link.world_angular_velocity(ecm)
        physics_row={"time":now,"position":state.position.values(),"velocity":state.velocity.values(),
                     "orientation_wxyz":(rot.w(),rot.x(),rot.y(),rot.z()),
                     "angular_velocity_world":None if native_w is None else (native_w.x(),native_w.y(),native_w.z()),
                     "estimated_wind":controller.dynamics.wind(now,state.position).values(),
                     "actual_wind":actual_dynamics.wind(now,state.position).values()}
        journal.append("physics",physics_row)
        if now >= context["next_log"]:
            trajectory.append(physics_row)
            journal.append("trajectory",physics_row)
            context["next_log"] = now + 0.02
        previous = context["previous"]
        events = []
        for name, surface in (("target", scenario.target.surface), ("terrain", scenario.terrain)):
            if surface is None:
                continue
            before, after = surface.distance(previous), surface.distance(state)
            if before > 0 and after <= 0:
                f = before / (before - after)
                at = previous.time + (state.time-previous.time)*f
                point = previous.position + (state.position-previous.position)*f
                events.append((at, 0 if name == "target" else 1, name, point))
        context["previous"] = state
        if events:
            events.sort(key=lambda event: (round(event[0], 7), event[1]))
            at, _, status, point = events[0]
            along, across = scenario.target.errors(point)
            context["result"] = {"status": status, "arrival_at": at, "arrival": point.values(),
                                 "e_along": along, "e_across": across,
                                 "radius": math.hypot(along, across),
                                 "hit": status == "target" and scenario.target.contains(point)}
            journal.append("arrival",{"time":at,**context["result"]})
            context["done"] = True

    show_gui=False
    gui_pid=None
    if fixture is not None:
        fixture.on_pre_update(pre)
        fixture.on_post_update(post)
        fixture.finalize()
        server = fixture.server()
        max_iterations = iteration_budget(scenario.carrier.initial.time+scenario.carrier.horizon-planned.time,step)
        iterations = 0
        from .viewer import view
        show_gui = manifest.get("show_gui", False)
        gui_pid = None
        if show_gui:
            if not server.run(True, 1, False):
                raise RuntimeError("Gazebo scene setup failed")
            iterations = 1
        with view(root/"gui.config", output/"gui.log", show_gui, stop_file) as gui:
            gui_pid = None if gui is None else gui.pid
            playback_start = time.monotonic()
            while not context["done"] and iterations < max_iterations:
                if stop_file is not None and Path(stop_file).exists():
                    context["result"] = {"status": "stopped", "hit": False}
                    break
                if gui is not None and gui.poll() is not None:
                    context["result"] = {"status": "stopped", "reason": "viewer_closed", "hit": False}
                    break
                count = min(20 if show_gui else 100, max_iterations - iterations)
                if not server.run(True, count, False):
                    raise RuntimeError("Gazebo server failed")
                iterations += count
                if show_gui:
                    due = playback_start+iterations*step
                    while time.monotonic()<due and gui.poll() is None:
                        if stop_file is not None and Path(stop_file).exists():
                            break
                        time.sleep(max(0, min(due-time.monotonic(), .05)))
            hold_until = time.monotonic()+3 if show_gui else 0
            while time.monotonic()<hold_until and gui.poll() is None:
                if stop_file is not None and Path(stop_file).exists():
                    break
                time.sleep(.05)
    result = context["result"] or {"status": "simulation_horizon", "hit": False}
    result.update(engine="gz-sim8_TestFixture", gazebo_run=fixture is not None, carrier="scripted_kinematics",
                  release_mode=MODE,initial_condition=context.get("initial_condition"),
                  applied_mechanism_jitter_s=0.0,applied_clock_error_s=0.0,
                  requested_mechanism_jitter_s=requested_jitter,requested_clock_error_s=requested_clock_error,
                  session=manifest["session"], partition=manifest["partition"], seed=manifest["seed"],
                  viewer={"enabled": show_gui, "pid": gui_pid, "paced": show_gui},
                  physics_step_s=step, control_period_s=control_period,
                  wall_time_s=time.monotonic()-begin, actuated_at=context["actuation"],
                  confirmed_at=None if context["release"] is None else context["release"].time,
                  actual_mechanism_delay_s=delay, clock_error_s=clock_error,
                  prediction=context.get("actuation_prediction") or (None if controller.last_solution is None else controller.last_solution.summary()),
                  resources=resources, noise=noise, dynamics_kind=scenario.raw.get("dynamics_kind", "quadratic_drag"),
                  motion=scenario.raw["carrier"].get("motion",{"kind":"kinematic"}),
                  wind_realization=wind_realization,
                  wind_source=wind_source,wind_input_mode=mode,wind_estimate=context.get('wind_estimate'),
                  wind_sensor_config=None if sensor_config is None else asdict(sensor_config),
                  arrival_assessment=context.get("actuation_assessment") or context.get("latest_assessment"),
                  uncertainty_mode="none" if controller.arrival_policy is None else ("enforce" if controller.arrival_policy.enforce else "log_only"),
                  prediction_kind=scenario.raw.get("prediction_kind","constant_acceleration"),
                  last_controller_reason=controller.events[-1]["reason"] if controller.events else None,
                  computation_time_s={"count": len(computation_times),
                                      "p95": percentile(computation_times, 0.95),
                                      "max": max(computation_times, default=0.0)})
    if result["prediction"] and result["prediction"]["p_release"] is not None:
        pred=result["prediction"]
        pred.update(objective=scenario.solver.config.objective,center_limit_m=scenario.solver.config.max_arrival_error)
        pred["distribution_mode"]=result["uncertainty_mode"]
        pred["release_mode"]=MODE
        pred['wind_source']=wind_source
        pred['wind_input_mode']=mode
        pred['wind_estimate_valid']=bool(context.get('wind_estimate',{}).get('valid')) if mode=='sensor' else True
        pred.update(release_range_m=(Vec3.of(pred["p_release"])-scenario.target.center).horizontal().norm(),
                    t_actuate=pred["t_release"]-scenario.controller_config.mechanism_delay,
                    t_deadline=pred["t_release"]-scenario.controller_config.mechanism_delay-scenario.controller_config.lead_time)
    result["last_executor_event"] = executor.events[-1] if executor.events else None
    arrivals = [Vec3.of(e["solution"]["p_arrival"]) for e in controller.events
               if e.get("solution") and e["solution"].get("p_arrival") is not None]
    result["arrival_prediction_span_m"] = max(((p-arrivals[0]).norm() for p in arrivals),default=0)
    forecast_errors = []
    for event in controller.events:
        prediction = event.get("solution")
        if not prediction or prediction.get("t_release") is None:
            continue
        try:
            actual = scenario.carrier.state_at(prediction["t_release"])
            forecast_errors.append({"observed_at":event["time"],"release_at":actual.time,
                                    "position_error_m":(Vec3.of(prediction["p_release"])-actual.position).norm(),
                                    "velocity_error_m_s":(Vec3.of(prediction["v_release"])-actual.velocity).norm()})
        except ValueError:
            continue
    result["forecast_error"] = {"max_position_m":max((e["position_error_m"] for e in forecast_errors),default=None),
                                "max_velocity_m_s":max((e["velocity_error_m_s"] for e in forecast_errors),default=None)}
    result["controller_reason_counts"] = {reason: sum(e["reason"] == reason for e in controller.events)
                                           for reason in sorted({e["reason"] for e in controller.events})}
    if context["release"] is not None:
        release = context["release"]
        # Keep the estimate used to book the release, and report its age at
        # release separately from the time of the last estimator update.
        estimate=context.get('wind_estimate')
        if estimate is not None:
            result['wind_estimate_at_release']={**estimate,'time':release.time,
                'age_s':release.time-estimate['sampled_at'],
                'valid_at_release':estimate['valid'] and release.time-estimate['sampled_at']<=sensor_config.max_age_s}
        carrier_truth=scenario.carrier.state_at(release.time)
        replay = scenario.solver.integrator.integrate(release, actual_dynamics, scenario.target.surface, scenario.terrain,carrier_state=carrier_truth)
        estimated_replay = scenario.solver.integrator.integrate(release,controller.dynamics,scenario.target.surface,scenario.terrain,carrier_state=carrier_truth)
        result["wind_at_release"]={"estimated_m_s":controller.dynamics.wind(release.time,release.position).values(),
                                   "actual_m_s":actual_dynamics.wind(release.time,release.position).values()}
        result["wind_arrival_shift_m"]=(replay.end.position-estimated_replay.end.position).horizontal().norm()
        result["actual_release"] = {"time": release.time, "position": release.position.values(),
                                    "velocity": release.velocity.values()}
        motion=scenario.raw["carrier"].get("motion",{})
        phase=release.time-scenario.carrier.initial.time-motion.get("start_delay",0)
        active=0<=phase<motion.get("duration",0)
        result["released_during_maneuver"]=active
        result["release_yaw_rate_deg_s"]=motion.get("yaw_rate_deg_s",0) if active else 0
        result["release_pitch_rate_deg_s"]=motion.get("pitch_rate_deg_s",0) if active else 0
        result["release_condition_prediction"] = {"status": replay.status, "position": replay.end.position.values(),
                                                   "time": replay.end.time}
        if result.get("arrival") is not None:
            result["integration_residual_m"] = (Vec3.of(result["arrival"])-replay.end.position).norm()
            result["integration_time_residual_s"] = result["arrival_at"]-replay.end.time
            record = {"release": {"time": release.time, "position": release.position.values(),
                              "velocity": release.velocity.values(), "aux": release.aux},
                  "arrival": {"time": result["arrival_at"], "position": result["arrival"]}}
            (output / "calibration.jsonl").write_text(json.dumps(record)+"\n", encoding="utf-8")
    result["distribution_exceeded"] = bool((result.get("arrival_assessment") or {}).get("would_withhold"))
    result["nominal_receiver_miss"]=(result.get("prediction") or {}).get("within_receiver") is False
    result["nominal_center_exceeded"]=(result.get("prediction") or {}).get("within_center_limit") is False
    result["logging"]={"schema":1,"raw_physics_step_s":step,"append_only":True,"artifact_manifest":"artifacts.json"}
    write_json(output / "summary.json", result)
    for filename, values in (("observations.jsonl", observations), ("trajectory.jsonl", trajectory),
                             ("carrier.jsonl",carrier_trace),
                             ("forecast-errors.jsonl",forecast_errors),
                             ("controller.jsonl", controller.events), ("executor.jsonl", executor.events)):
        if not (output/filename).exists():
            (output / filename).write_text("".join(json.dumps(row, allow_nan=False)+"\n" for row in values), encoding="utf-8")
    journal.finish(result["status"])
    if result["status"]=="initial_condition_failed":
        raise RuntimeError("Gazebo did not realize the calculated initial condition; raw logs retained")
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description="Isolated Gazebo CCRP laboratory; no existing world is controlled")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check")
    prep = sub.add_parser("prepare")
    prep.add_argument("scenario")
    prep.add_argument("--out", required=True)
    prep.add_argument("--step", type=float, default=0.001)
    prep.add_argument("--seed", type=int, default=1234)
    run = sub.add_parser("run")
    run.add_argument("manifest")
    run.add_argument("--concurrent", action="store_true", help="Use a separate partition, one CPU and reduced priority")
    run.add_argument("--cpu", type=int)
    run.add_argument("--stop-file", help="Stop only this fixture when the file appears")
    batch = sub.add_parser("batch")
    batch.add_argument("scenario")
    batch.add_argument("--out", required=True)
    batch.add_argument("--trials", type=int, default=10)
    batch.add_argument("--seed", type=int, default=1234)
    batch.add_argument("--concurrent", action="store_true")
    batch.add_argument("--cpu", type=int)
    args = parser.parse_args(argv)
    try:
        if args.command == "check":
            print(json.dumps(availability(), indent=2))
            return 0
        if args.command == "prepare":
            manifest = prepare(args.scenario, args.out, args.step, seed=args.seed)
            print(json.dumps({"manifest": str(manifest), "gazebo_run": False}, indent=2))
            return 0
        if args.command == "run":
            print(json.dumps(run_fixture(args.manifest, args.concurrent, args.cpu, args.stop_file), indent=2))
            return 0
        if not availability()["can_start"] and not args.concurrent:
            raise RuntimeError("existing experiment active; batch not started")
        if args.trials < 1:
            raise ValueError("positive trial count required")
        output = Path(args.out).resolve()
        output.mkdir(parents=True, exist_ok=False)
        results = []
        for trial in range(args.trials):
            manifest = prepare(args.scenario, output / f"trial_{trial:05d}", seed=args.seed+trial,
                               position_sigma=0.05, velocity_sigma=0.03,
                               mechanism_sigma=0.005, clock_sigma=0.002)
            command = [sys.executable, "-m", "ccrp.gazebo", "run", str(manifest)]
            if args.concurrent:
                command.append("--concurrent")
                if args.cpu is not None:
                    command.extend(["--cpu", str(args.cpu)])
            completed = subprocess.run(command,
                                       capture_output=True, text=True, timeout=300)
            (manifest.parent / "stdout.log").write_text(completed.stdout, encoding="utf-8")
            (manifest.parent / "stderr.log").write_text(completed.stderr, encoding="utf-8")
            summaries = list(manifest.parent.glob("run_*/summary.json"))
            if completed.returncode or len(summaries) != 1:
                raise RuntimeError(f"trial {trial} failed; see {manifest.parent}")
            results.append(json.loads(summaries[0].read_text(encoding="utf-8")))
            write_json(output / "progress.json", {"completed": len(results), "total": args.trials})
        radii = [r["radius"] for r in results if "radius" in r]
        summary = {"engine": "gz-sim8_TestFixture", "gazebo_run": True, "trials": args.trials,
                   "seed": args.seed, "hits": sum(r.get("hit", False) for r in results),
                   "hit_fraction_all_trials": sum(r.get("hit", False) for r in results)/args.trials,
                   "p95_radial_error_m": percentile(radii, 0.95), "results": results}
        write_json(output / "summary.json", summary)
        print(json.dumps(summary, indent=2))
        return 0
    except (ValueError, RuntimeError, OSError, ImportError, KeyError) as exc:
        parser.exit(2, "ccrp-gazebo: " + str(exc) + "\n")


if __name__ == "__main__":
    raise SystemExit(main())
