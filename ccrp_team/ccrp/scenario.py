"""Portable example input; the core also accepts arbitrary Dynamics/Carrier objects."""
from dataclasses import dataclass
import json
import math

from .types import State, Vec3
from .physics import Ballistic, LinearDrag, ConstantWind, KinematicCarrier, LayeredWind
from .events import HeightField
from .solver import Target, ReleaseSolver, SolverConfig
from .integrator import Integrator, IntegrationConfig
from .controller import ControllerConfig
from .motion import ManeuverCarrier, forecast
from .payloads import StagedDragPayload, DragStage, RigidBodyPayload, PhysicalUncertainty
from .downwash import RotorWake, DownwashWind


DYNAMICS_KINDS = ("quadratic_drag", "vacuum", "linear_drag", "staged_drag", "rigid_body")


def drag_stages(body):
    stages = []
    if "parachute" in body:
        chute = body["parachute"]
        stages.append(DragStage(chute["deploy_delay_s"], chute.get("inflation_time_s", 0.5),
                                chute["cda_m2"] + body.get("cda", 0.0), chute.get("inflation_exponent", 2.0),
                                chute.get("opening_overshoot", 1.0)))
    for stage in body.get("stages", []):
        stages.append(DragStage(stage["start_s"], stage.get("duration_s", 0.0), stage["cda_m2"],
                                stage.get("exponent", 2.0), stage.get("overshoot", 1.0)))
    return tuple(stages)


def rotor_wake(data):
    raw = data.get("downwash")
    if not raw or not raw.get("enabled", True):
        return None
    thrust = raw.get("thrust_n")
    if thrust is None:
        thrust = raw["carrier_mass_kg"] * abs(Vec3.of(data.get("gravity", (0, 0, -9.80665))).z)
    return RotorWake(thrust, raw["disk_area_m2"], raw.get("rotor_height_m", 0.3),
                     raw.get("density", data["payload"].get("density", 1.225)),
                     raw.get("decay_start_m", 2.0), raw.get("decay_length_m", 3.0),
                     raw.get("edge_fraction", 0.25), raw.get("strength", 1.0))


def physical_uncertainty(data):
    raw = data.get("physical_uncertainty")
    return None if not raw else PhysicalUncertainty(**raw)


@dataclass(frozen=True)
class Scenario:
    carrier: object
    dynamics: object
    target: object
    terrain: object
    delta_v: Vec3
    solver: object
    controller_config: object
    raw: dict

    def acceleration_at(self, time):
        method = getattr(self.carrier,"acceleration_at",None)
        return method(time) if method else self.carrier.acceleration

    def predict(self, observation=None, horizon=None):
        state = self.carrier.initial if observation is None else observation.state
        acceleration = self.acceleration_at(state.time) if observation is None else observation.acceleration
        return forecast(state,acceleration,horizon or self.controller_config.prediction_horizon,
                        self.raw.get("prediction_kind","constant_acceleration"))


def from_dict(data):
    c, body, target = data["carrier"], data["payload"], data["target"]
    state = State(c.get("time", 0.0), Vec3.of(c["position"]), Vec3.of(c["velocity"]))
    horizon = data.get("solver", {}).get("horizon", 20.0)
    motion = c.get("motion",{})
    if motion.get("kind","kinematic")=="coordinated_rates":
        carrier = ManeuverCarrier(state,math.radians(motion.get("yaw_rate_deg_s",0)),
                                  math.radians(motion.get("pitch_rate_deg_s",0)),
                                  motion.get("duration",8),horizon,motion.get("start_delay",0))
    elif motion.get("kind","kinematic")=="kinematic":
        carrier = KinematicCarrier(state, Vec3.of(c.get("acceleration", (0, 0, 0))), horizon)
    else:
        raise ValueError("unknown carrier motion")
    if data.get("prediction_kind","constant_acceleration") not in ("constant_acceleration","coordinated_rates"):
        raise ValueError("unknown motion predictor")
    if "wind_layers" in data:
        wind = LayeredWind(tuple((z, Vec3.of(v)) for z, v in data["wind_layers"]))
    else:
        wind = ConstantWind(Vec3.of(data.get("wind", (0, 0, 0))))
    wake = rotor_wake(data)
    if wake is not None:
        wind = DownwashWind(wind, wake)
    kind = data.get("dynamics_kind", "quadratic_drag")
    arguments = dict(mass=body["mass"], cda=body.get("cda", 0.0), density=body.get("density", 1.225),
                     gravity=Vec3.of(data.get("gravity", (0, 0, -9.80665))), wind=wind)
    if kind == "linear_drag":
        dynamics = LinearDrag(**arguments, drag_coefficient=body["drag_coefficient"])
    elif kind == "staged_drag":
        dynamics = StagedDragPayload(**arguments, stages=drag_stages(body))
    elif kind == "rigid_body":
        rigid = body["rigid_body"]
        attitude = rigid.get("initial_attitude_deg")
        dynamics = RigidBodyPayload(**arguments, inertia_kg_m2=Vec3.of(rigid["inertia_kg_m2"]),
                                    cda_body_m2=Vec3.of(rigid["cda_body_m2"]),
                                    cp_offset_m=Vec3.of(rigid.get("cp_offset_m", (0, 0, 0))),
                                    damping_m4=Vec3.of(rigid.get("damping_m4", (1e-4, 1e-4, 1e-4))),
                                    still_air_damping_n_m_s=rigid.get("still_air_damping_n_m_s", 0.0),
                                    initial_attitude_rad=None if attitude is None else tuple(math.radians(a) for a in attitude),
                                    tipoff_rate_rad_s=Vec3(*(math.radians(a) for a in rigid.get("tipoff_rate_deg_s", (0, 0, 0)))))
    elif kind in ("quadratic_drag", "vacuum"):
        if kind == "vacuum":
            arguments["cda"] = 0.0
        dynamics = Ballistic(**arguments)
    else:
        raise ValueError("unsupported dynamics_kind")
    angle = math.radians(target.get("orientation_deg", 0.0))
    approach_angle = math.radians(target.get("approach_deg", 0.0))
    receiver = Target(Vec3.of(target.get("center", (0, 0, 0))),
                      Vec3(math.cos(angle), math.sin(angle), 0),
                      Vec3(-math.sin(angle), math.cos(angle), 0),
                      target.get("length", 1.0) / 2, target.get("width", 1.0) / 2,
                      approach=Vec3(math.cos(approach_angle), math.sin(approach_angle), 0))
    height = data.get("ground_height", 0.0)
    terrain = None if height is None else HeightField(lambda x, y: height)
    integrator = Integrator(IntegrationConfig(**data.get("integrator", {})))
    solver = ReleaseSolver(SolverConfig(**data.get("solver", {})), integrator)
    controller_config = ControllerConfig(**data.get("controller", {}))
    return Scenario(carrier, dynamics, receiver, terrain, Vec3.of(body.get("delta_v", (0, 0, 0))),
                    solver, controller_config, data)


def load(path):
    with open(path, encoding="utf-8-sig") as stream:
        return from_dict(json.load(stream))
