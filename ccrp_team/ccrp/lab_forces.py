"""Simulator-side aerodynamic loads, written independently of the predictor.

Gazebo integrates translation and rotation itself; this module only turns the
native pose/velocity it reports into forces and torques. It deliberately does
not call ``Dynamics.acceleration``, ``derivative``, ``cda_at`` or ``loads`` so
that agreement with the predictor is a real cross-check.
"""
import math

from .physics import LinearDrag
from .payloads import RigidBodyPayload, StagedDragPayload
from .types import Vec3


def _stage_area(body_cda, stages, tau):
    area = body_cda
    for stage in stages:
        t = tau - stage.start_s
        if t < 0:
            break
        if stage.duration_s <= 0:
            area = stage.cda_m2
            continue
        lasting = stage.duration_s * (2.0 if stage.overshoot > 1 else 1.0)
        grown = area + (stage.cda_m2 - area) * (t / stage.duration_s if t < stage.duration_s else 1.0) ** stage.exponent
        if t < lasting:
            if stage.overshoot > 1:
                grown += (stage.overshoot - 1) * stage.cda_m2 * math.sin(math.pi * t / lasting) ** 2
            return grown
        area = stage.cda_m2
    return area


def _to_body(q, v):
    w, x, y, z = q
    # Rotation matrix rows of R^T (world -> body).
    r = ((1-2*(y*y+z*z), 2*(x*y+w*z), 2*(x*z-w*y)),
         (2*(x*y-w*z), 1-2*(x*x+z*z), 2*(y*z+w*x)),
         (2*(x*z+w*y), 2*(y*z-w*x), 1-2*(x*x+y*y)))
    return Vec3(*(row[0]*v.x + row[1]*v.y + row[2]*v.z for row in r))


def _to_world(q, v):
    w, x, y, z = q
    r = ((1-2*(y*y+z*z), 2*(x*y-w*z), 2*(x*z+w*y)),
         (2*(x*y+w*z), 1-2*(x*x+z*z), 2*(y*z-w*x)),
         (2*(x*z-w*y), 2*(y*z+w*x), 1-2*(x*x+y*y)))
    return Vec3(*(row[0]*v.x + row[1]*v.y + row[2]*v.z for row in r))


def lab_loads(model, release_time, time, position, velocity, orientation=None, angular_velocity_world=None):
    """Return (world force N, world torque N m) on the payload's centre of mass."""
    wind = model.wind(time, position)
    air = Vec3(*(v - w for v, w in zip(velocity.values(), wind.values())))
    speed = math.sqrt(air.x*air.x + air.y*air.y + air.z*air.z)
    if isinstance(model, RigidBodyPayload):
        if orientation is None or angular_velocity_world is None:
            raise ValueError("rigid-body loads need native orientation and angular velocity")
        u = _to_body(orientation, air)
        omega = _to_body(orientation, angular_velocity_world)
        half = 0.5 * model.density
        f = Vec3(*(-half * c * speed * ui for c, ui in zip(model.cda_body_m2.values(), u.values())))
        cp = model.cp_offset_m
        torque = Vec3(cp.y*f.z - cp.z*f.y, cp.z*f.x - cp.x*f.z, cp.x*f.y - cp.y*f.x)
        torque = Vec3(*(t - half * speed * d * w - model.still_air_damping_n_m_s * w
                        for t, d, w in zip(torque.values(), model.damping_m4.values(), omega.values())))
        return _to_world(orientation, f), _to_world(orientation, torque)
    if isinstance(model, LinearDrag):
        coefficient = model.drag_coefficient
    elif isinstance(model, StagedDragPayload):
        coefficient = 0.5 * model.density * _stage_area(model.cda, model.stages, time - release_time) * speed
    else:
        coefficient = 0.5 * model.density * model.cda * speed
    return Vec3(*(-coefficient * u for u in air.values())), Vec3()
