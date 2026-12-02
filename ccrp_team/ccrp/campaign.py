"""Seeded condition sampling. Cases are never rejected to improve hit rates."""
import copy
import math
import random

from .motion import ManeuverCarrier
from .types import State, Vec3, finite
from .reference import reference_flight
from .scenario import from_dict
from .wind_input import wind_input_mode,initial_wind_model


PROFILES = ("straight","diagonal","turn","climb","pitch_up","turn_climb")
DEFAULT_RANGES = {"height_agl":[10,60], "speed":[4,14], "heading_deg":[-180,180], "climb_speed":[.5,3],
                  "yaw_rate_deg_s":[5,20], "pitch_rate_deg_s":[2,8],
                  "nominal_time":[2,4],"lead_in_s":[2,4],
                  "wind_e":[-5,5],"wind_n":[-5,5],"wind_u":[-1,1]}
REMOVED_TARGET_RANGES = {"target_e","target_n","receiver_angle_deg"}


def validate(config):
    if type(config.get('randomize_wind',False)) is not bool:
        raise ValueError('randomize_wind must be a boolean')
    ranges = copy.deepcopy(DEFAULT_RANGES)
    # Old saved requests remain readable; removed target ranges cannot randomize
    # a new run when the user loads and reuses one of those requests.
    ranges.update({k:v for k,v in config.get("ranges",{}).items() if k not in REMOVED_TARGET_RANGES})
    for name, pair in ranges.items():
        if name not in DEFAULT_RANGES or not isinstance(pair,(list,tuple)) or len(pair)!=2:
            raise ValueError("invalid campaign range: "+name)
        finite(name,*pair)
        if pair[0]>pair[1]:
            raise ValueError("campaign minimum exceeds maximum: "+name)
    for name in ("height_agl","speed","climb_speed","yaw_rate_deg_s","pitch_rate_deg_s","nominal_time","lead_in_s"):
        if ranges[name][0]<=0:
            raise ValueError("campaign range must be positive: "+name)
    if ranges["speed"][0]<.1:
        raise ValueError("minimum total speed must be at least .1 m/s")
    if max(abs(x) for x in ranges["heading_deg"])>360:
        raise ValueError("heading range must stay within -360..360 degrees")
    profiles = config.get("profiles",list(PROFILES))
    if not profiles or len(set(profiles))!=len(profiles) or any(p not in PROFILES for p in profiles):
        raise ValueError("select at least one known maneuver, without duplicates")
    if any(p in profiles for p in ("climb","turn_climb")) and ranges["climb_speed"][1]>=ranges["speed"][0]:
        raise ValueError("climb speed must be below the minimum total speed")
    if config.get("prediction_kind","coordinated_rates") not in ("constant_acceleration","coordinated_rates"):
        raise ValueError("unknown campaign predictor")
    limits = {"max_acceleration":8.0,"max_vertical_speed":15.0,"max_heading_error":math.pi}
    limits.update(config.get("limits",{}))
    for name,value in limits.items():
        finite(name,value)
        if name not in ("max_acceleration","max_vertical_speed","max_heading_error") or value<=0:
            raise ValueError("invalid campaign gate: "+name)
    return ranges,profiles,limits


def make_cases(base, config, trials, seed):
    ranges,profiles,limits = validate(config)
    order = random.Random(seed)
    schedule = []
    while len(schedule)<trials:
        cycle = list(profiles)
        order.shuffle(cycle)
        schedule.extend(cycle)
    cases = []
    for index,profile in enumerate(schedule[:trials]):
        rng = random.Random(seed*1000003+index)
        sample = lambda key:rng.uniform(*ranges[key])
        raw = copy.deepcopy(base)
        height,speed = sample("height_agl"),sample("speed")
        heading = sample("heading_deg")
        if profile in ("straight","diagonal"):
            offset = 0 if profile=="straight" else 45
            headings = [d for d in range(-360+offset,361,90) if ranges["heading_deg"][0]<=d<=ranges["heading_deg"][1]]
            if headings:
                heading = rng.choice(headings)
        climb = sample("climb_speed") if profile in ("climb","turn_climb") else 0.0
        yaw_rate = sample("yaw_rate_deg_s")*rng.choice((-1,1)) if profile in ("turn","turn_climb") else 0.0
        pitch_rate = sample("pitch_rate_deg_s") if profile in ("pitch_up","turn_climb") else 0.0
        gamma = math.asin(climb/speed)
        duration = 8 if pitch_rate==0 else min(8,max(.1,(75-math.degrees(gamma))/pitch_rate))
        theta = math.radians(heading)
        velocity = Vec3(speed*math.cos(gamma)*math.cos(theta),speed*math.cos(gamma)*math.sin(theta),climb)
        ground = raw.get("ground_height")
        ground = 0 if ground is None else ground
        initial = State(raw["carrier"].get("time",0),Vec3(0,0,ground+height),velocity)
        # A straight lead-in allows state/booking updates before the active
        # maneuver. Route alignment uses the separate midpoint reference with
        # drag and wind, never the release solver or its RK4 integrator.
        lead_in = max(sample("lead_in_s"),raw.get("controller",{}).get("mechanism_delay",.1)
                      +raw.get("controller",{}).get("lead_time",.05)+.5)
        requested_nominal = sample("nominal_time")
        active_time = min(requested_nominal,.7*duration)
        nominal_time = lead_in+active_time
        carrier = ManeuverCarrier(initial,math.radians(yaw_rate),math.radians(pitch_rate),duration,300,lead_in)
        nominal = carrier.state_at(initial.time+nominal_time)
        random_wind=config.get('randomize_wind',False)
        if random_wind:
            raw['wind']=[sample('wind_e'),sample('wind_n'),sample('wind_u')]
            raw.pop('wind_layers',None)
        target_e,target_n,target_z = raw["target"].get("center",[0,0,0])
        reference = from_dict(raw)
        mode=wind_input_mode(raw)
        planning_dynamics=initial_wind_model(raw,reference.dynamics)
        release = State(nominal.time,nominal.position,nominal.velocity+reference.delta_v)
        status,arrival = reference_flight(release,planning_dynamics,reference.target.surface,reference.terrain,step=.004)
        if status!="target":
            raise ValueError("approach reference did not reach receiver plane: "+status)
        position = Vec3(target_e-arrival.position.x,target_n-arrival.position.y,initial.position.z)
        fall = arrival.time-nominal.time
        horizon = max(raw.get("solver",{}).get("horizon",15),nominal_time+fall+3)
        window=(initial.time+lead_in+min(.5,.15*duration),initial.time+lead_in+.95*duration)
        raw["carrier"].update(position=position.values(),velocity=velocity.values(),acceleration=[0,0,0],
                              motion={"kind":"coordinated_rates","yaw_rate_deg_s":yaw_rate,
                                      "pitch_rate_deg_s":pitch_rate,"duration":duration,"start_delay":lead_in})
        raw["target"].update(center=[target_e,target_n,target_z],
                             approach_deg=math.degrees(math.atan2(nominal.velocity.y,nominal.velocity.x)))
        raw.setdefault("solver",{})["horizon"] = horizon
        raw.setdefault("controller",{}).update(limits,prediction_horizon=horizon)
        raw["prediction_kind"] = config.get("prediction_kind","coordinated_rates")
        raw["lab_release_window"] = window
        conditions = {"profile":profile,"height_agl":height,"speed":speed,"heading_deg":heading,
                      "target_mode":"fixed",
                      "target":[target_e,target_n,target_z],"climb_speed":climb,
                      "yaw_rate_deg_s":yaw_rate,"pitch_rate_deg_s":pitch_rate,
                      "nominal_time":nominal_time,"requested_active_time":requested_nominal,
                      "lead_in_s":lead_in,"release_window":window,"seed":seed,"trial":index+1,
                      "wind_input_mode":mode,
                      "planning":"independent_midpoint_zero_wind_prior" if mode=='sensor' else 'independent_midpoint_configured_wind'}
        conditions.update(wind_mode='random' if random_wind else 'fixed_profile' if 'wind_layers' in raw else 'fixed',
                          environment_wind=reference.dynamics.wind(initial.time,initial.position).values())
        cases.append({"trial":index+1,"profile":profile,"conditions":conditions,"scenario":raw})
    return cases
