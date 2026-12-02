"""Release-bound payload models beyond a constant-drag point mass.

``StagedDragPayload`` covers parachutes, reefed canopies and streamers: the
effective drag area changes with time since release. ``RigidBodyPayload`` is
a 6-DOF body whose aerodynamic force depends on attitude and acts at a centre
of pressure, so tumbling, weathervaning and tip-off rates are predicted.

Both are bound at release by the integrator (``bind``), so the same object is
used for every candidate release time in the solver.
"""
from dataclasses import dataclass, field, replace
import math

from .physics import Ballistic, bind_wind, relative_scale
from .types import State, Vec3, finite, positive


# ---------------------------------------------------------------- staged drag

@dataclass(frozen=True)
class DragStage:
    """From ``start_s`` after release, ramp the total CdA to ``cda_m2``.

    The ramp follows ``(tau / duration)^exponent``; an exponent near 2 is the
    usual canopy-area growth during inflation, 1 is a linear ramp. A zero
    duration is an instantaneous change. ``overshoot`` > 1 models the opening
    shock as a transient CdA peak that decays back over ``duration_s``.
    """
    start_s: float
    duration_s: float
    cda_m2: float
    exponent: float = 2.0
    overshoot: float = 1.0

    def __post_init__(self):
        positive("stage start", self.start_s, zero=True)
        positive("stage duration", self.duration_s, zero=True)
        positive("stage CdA", self.cda_m2, zero=True)
        positive("stage exponent", self.exponent)
        if not isinstance(self.overshoot, (int, float)) or self.overshoot < 1:
            raise ValueError("stage overshoot must be at least one")


@dataclass(frozen=True)
class StagedDragPayload(Ballistic):
    """``cda`` is the payload alone; ``stages`` add canopy area after release."""
    stages: tuple = ()
    release_time: float | None = None

    def __post_init__(self):
        super().__post_init__()
        object.__setattr__(self, "stages", tuple(self.stages))
        previous_end = 0.0
        for stage in self.stages:
            if not isinstance(stage, DragStage):
                raise ValueError("stages must be DragStage values")
            if stage.start_s < previous_end - 1e-12:
                raise ValueError("drag stages must not overlap")
            previous_end = stage.start_s + stage.duration_s * (2 if stage.overshoot > 1 else 1)
        if self.release_time is not None:
            finite("release time", self.release_time)

    def bind(self, release, carrier_state=None):
        return replace(self, release_time=release.time,
                       wind=bind_wind(self.wind, release, carrier_state)), release

    def breakpoints(self):
        if self.release_time is None:
            return ()
        points = []
        for stage in self.stages:
            points.append(self.release_time + stage.start_s)
            points.append(self.release_time + stage.start_s + stage.duration_s)
            if stage.overshoot > 1:
                points.append(self.release_time + stage.start_s + 2 * stage.duration_s)
        return tuple(points)

    def cda_at(self, time):
        if self.release_time is None:
            raise ValueError("staged payload must be bound to a release")
        tau = time - self.release_time
        level = self.cda
        for stage in self.stages:
            local = tau - stage.start_s
            if local < 0:
                return level
            if stage.duration_s == 0:
                level = stage.cda_m2
                continue
            value = level + (stage.cda_m2 - level) * min(1.0, local / stage.duration_s) ** stage.exponent
            span = stage.duration_s * (2 if stage.overshoot > 1 else 1)
            if stage.overshoot > 1 and local < span:
                # Opening shock: transient peak at full inflation, then relax.
                value += (stage.overshoot - 1) * stage.cda_m2 * math.sin(math.pi * local / span) ** 2
            if local < span:
                return value
            level = stage.cda_m2
        return level

    def acceleration(self, state):
        relative = state.velocity - self.wind(state.time, state.position)
        return self.gravity - relative * (self.density * self.cda_at(state.time) / (2 * self.mass) * relative.norm())

    def _perturbed_fields(self, rng, spec):
        stages = []
        for stage in self.stages:
            delay = max(0.0, stage.start_s + rng.gauss(0, spec.deploy_delay_sigma_s))
            stages.append(replace(stage, start_s=delay,
                                  duration_s=stage.duration_s * relative_scale(rng, spec.inflation_rel_sigma),
                                  cda_m2=stage.cda_m2 * relative_scale(rng, spec.cda_rel_sigma)))
        # Keep the sampled stages ordered and non-overlapping.
        fixed, end = [], 0.0
        for stage in stages:
            stage = replace(stage, start_s=max(stage.start_s, end))
            fixed.append(stage)
            end = stage.start_s + stage.duration_s * (2 if stage.overshoot > 1 else 1)
        return {"stages": tuple(fixed)}


# ---------------------------------------------------------------- rigid body

def quat_multiply(a, b):
    aw, ax, ay, az = a
    bw, bx, by, bz = b
    return (aw*bw - ax*bx - ay*by - az*bz,
            aw*bx + ax*bw + ay*bz - az*by,
            aw*by - ax*bz + ay*bw + az*bx,
            aw*bz + ax*by - ay*bx + az*bw)


def quat_normalize(q):
    n = math.sqrt(sum(x*x for x in q))
    if n == 0:
        raise ValueError("zero quaternion")
    return tuple(x / n for x in q)


def rotate(q, v):
    """Body -> world for unit quaternion q=(w,x,y,z)."""
    w, x, y, z = q
    vx, vy, vz = v.values()
    # v' = v + 2w(q x v) + 2 q x (q x v)
    cx, cy, cz = y*vz - z*vy, z*vx - x*vz, x*vy - y*vx
    dx, dy, dz = y*cz - z*cy, z*cx - x*cz, x*cy - y*cx
    return Vec3(vx + 2*(w*cx + dx), vy + 2*(w*cy + dy), vz + 2*(w*cz + dz))


def rotate_inverse(q, v):
    w, x, y, z = q
    return rotate((w, -x, -y, -z), v)


def quat_from_euler(roll, pitch, yaw):
    """ZYX (yaw-pitch-roll) Euler angles, ENU world, body x forward, z up."""
    cr, sr = math.cos(roll/2), math.sin(roll/2)
    cp, sp = math.cos(pitch/2), math.sin(pitch/2)
    cy, sy = math.cos(yaw/2), math.sin(yaw/2)
    return (cr*cp*cy + sr*sp*sy, sr*cp*cy - cr*sp*sy, cr*sp*cy + sr*cp*sy, cr*cp*sy - sr*sp*cy)


def euler_from_quat(q):
    w, x, y, z = q
    roll = math.atan2(2*(w*x + y*z), 1 - 2*(x*x + y*y))
    pitch = math.asin(max(-1.0, min(1.0, 2*(w*y - z*x))))
    yaw = math.atan2(2*(w*z + x*y), 1 - 2*(y*y + z*z))
    return roll, pitch, yaw


def cross(a, b):
    return Vec3(a.y*b.z - a.z*b.y, a.z*b.x - a.x*b.z, a.x*b.y - a.y*b.x)


@dataclass(frozen=True)
class RigidBodyPayload(Ballistic):
    """6-DOF payload with per-body-axis drag acting at a centre of pressure.

    Aerodynamic force in body axes is ``F_i = -1/2 rho CdA_i |u| u_i`` for the
    air-relative body velocity ``u``; it acts at ``cp_offset_m`` from the
    centre of mass, which creates the weathervane/tumbling moment. Rotational
    damping is ``-1/2 rho |u| D_i w_i`` with ``D_i`` in m^4, plus an optional
    still-air term in N m s/rad.

    ``aux`` is ``(qw, qx, qy, qz, p, q, r)``: body->world quaternion and body
    rates in rad/s. If the release state has no aux, attitude is taken from
    ``initial_attitude_rad`` or else aligned with the carrier's ground track,
    and the body rates are ``tipoff_rate_rad_s``.
    """
    inertia_kg_m2: Vec3 = Vec3(0.01, 0.01, 0.01)
    cda_body_m2: Vec3 = Vec3(0.01, 0.015, 0.015)
    cp_offset_m: Vec3 = Vec3()
    damping_m4: Vec3 = Vec3(1e-4, 1e-4, 1e-4)
    still_air_damping_n_m_s: float = 0.0
    initial_attitude_rad: tuple | None = None
    tipoff_rate_rad_s: Vec3 = Vec3()

    def __post_init__(self):
        super().__post_init__()
        for name in ("inertia_kg_m2",):
            for value in getattr(self, name).values():
                positive(name, value)
        for name in ("cda_body_m2", "damping_m4"):
            for value in getattr(self, name).values():
                positive(name, value, zero=True)
        positive("still air damping", self.still_air_damping_n_m_s, zero=True)
        i = self.inertia_kg_m2
        if i.x > i.y + i.z + 1e-12 or i.y > i.x + i.z + 1e-12 or i.z > i.x + i.y + 1e-12:
            raise ValueError("principal inertias violate the triangle inequality")
        if self.initial_attitude_rad is not None:
            object.__setattr__(self, "initial_attitude_rad", tuple(self.initial_attitude_rad))
            if len(self.initial_attitude_rad) != 3:
                raise ValueError("initial attitude needs roll, pitch, yaw")
            finite("initial attitude", *self.initial_attitude_rad)

    def initial_aux(self, release, carrier_state=None):
        if self.initial_attitude_rad is not None:
            q = quat_from_euler(*self.initial_attitude_rad)
        else:
            carrier = carrier_state or release
            v = carrier.velocity
            yaw = math.atan2(v.y, v.x) if v.horizontal().norm() > 1e-9 else 0.0
            q = quat_from_euler(0.0, 0.0, yaw)
        return q + self.tipoff_rate_rad_s.values()

    def bind(self, release, carrier_state=None):
        bound = replace(self, wind=bind_wind(self.wind, release, carrier_state))
        if len(release.aux) == 7:
            return bound, release
        if release.aux:
            raise ValueError("rigid body release needs a 7-element auxiliary state")
        return bound, State(release.time, release.position, release.velocity, self.initial_aux(release, carrier_state))

    def normalize(self, state):
        q = quat_normalize(state.aux[:4])
        return State(state.time, state.position, state.velocity, q + tuple(state.aux[4:]))

    def loads(self, state):
        """World force (N) at the CoM and body torque (N m) about the CoM."""
        q = quat_normalize(state.aux[:4])
        omega = Vec3(*state.aux[4:7])
        air = state.velocity - self.wind(state.time, state.position)
        u = rotate_inverse(q, air)
        speed = u.norm()
        half_rho = 0.5 * self.density
        force_b = Vec3(*(-half_rho * c * speed * ui for c, ui in zip(self.cda_body_m2.values(), u.values())))
        torque_b = cross(self.cp_offset_m, force_b)
        torque_b = torque_b - Vec3(*(half_rho * speed * d * w for d, w in zip(self.damping_m4.values(), omega.values())))
        torque_b = torque_b - omega * self.still_air_damping_n_m_s
        return rotate(q, force_b), torque_b

    def derivative(self, state):
        if len(state.aux) != 7:
            raise ValueError("rigid body state must be bound at release")
        force, torque = self.loads(state)
        q = quat_normalize(state.aux[:4])
        omega = Vec3(*state.aux[4:7])
        i = self.inertia_kg_m2
        momentum = Vec3(i.x*omega.x, i.y*omega.y, i.z*omega.z)
        gyro = torque - cross(omega, momentum)
        omega_dot = Vec3(gyro.x / i.x, gyro.y / i.y, gyro.z / i.z)
        qdot = tuple(0.5 * x for x in quat_multiply(q, (0.0,) + omega.values()))
        return self.gravity + force / self.mass, qdot + omega_dot.values()

    def acceleration(self, state):
        return self.derivative(state)[0]

    def _perturbed_fields(self, rng, spec):
        cda = Vec3(*(c * relative_scale(rng, spec.cda_rel_sigma) for c in self.cda_body_m2.values()))
        tipoff = self.tipoff_rate_rad_s + Vec3(*(rng.gauss(0, spec.tipoff_rate_sigma_rad_s) for _ in range(3)))
        cp = self.cp_offset_m + Vec3(*(rng.gauss(0, spec.cp_offset_sigma_m) for _ in range(3)))
        return {"cda_body_m2": cda, "tipoff_rate_rad_s": tipoff, "cp_offset_m": cp}


# ---------------------------------------------------------------- uncertainty

@dataclass(frozen=True)
class PhysicalUncertainty:
    """1-sigma payload/release property errors for distribution estimates."""
    mass_rel_sigma: float = 0.0
    cda_rel_sigma: float = 0.0
    delta_v_sigma_m_s: Vec3 = Vec3()
    deploy_delay_sigma_s: float = 0.0
    inflation_rel_sigma: float = 0.0
    downwash_rel_sigma: float = 0.0
    tipoff_rate_sigma_rad_s: float = 0.0
    cp_offset_sigma_m: float = 0.0

    def __post_init__(self):
        if not isinstance(self.delta_v_sigma_m_s, Vec3):
            object.__setattr__(self, "delta_v_sigma_m_s", Vec3.of(self.delta_v_sigma_m_s)
                               if isinstance(self.delta_v_sigma_m_s, (list, tuple))
                               else Vec3(*(self.delta_v_sigma_m_s,) * 3))
        for name, value in vars(self).items():
            for item in (value.values() if isinstance(value, Vec3) else (value,)):
                positive(name, item, zero=True)

    @property
    def active(self):
        return any((v.norm() if isinstance(v, Vec3) else v) > 0 for v in vars(self).values())

    def sample(self, rng, dynamics, release):
        """Return (perturbed dynamics, release with separation velocity error)."""
        method = getattr(dynamics, "perturbed", None)
        model = dynamics if method is None else method(rng, self)
        dv = Vec3(*(rng.gauss(0, s) for s in self.delta_v_sigma_m_s.values()))
        return model, State(release.time, release.position, release.velocity + dv, release.aux)
