"""Independent fixed-step midpoint reference, for offline checks only.

It intentionally does not call the predictor's integrator, event locator or
Ballistic.acceleration. It is not Gazebo and is labelled as such in reports.
"""
from .types import State, Vec3, positive
from .physics import Ballistic, LinearDrag


def _rigid_rates(model, release_time, t, p, v, q, w_body):
    """Independent 6-DOF right-hand side using the simulator force law."""
    from .lab_forces import lab_loads, _to_world, _to_body
    norm = sum(x*x for x in q) ** 0.5
    q = tuple(x / norm for x in q)
    omega_world = _to_world(q, Vec3(*w_body))
    force, torque_world = lab_loads(model, release_time, t, Vec3(*p), Vec3(*v), q, omega_world)
    torque = _to_body(q, torque_world).values()
    i = model.inertia_kg_m2.values()
    wx, wy, wz = w_body
    h = (i[0]*wx, i[1]*wy, i[2]*wz)
    gyro = (wy*h[2]-wz*h[1], wz*h[0]-wx*h[2], wx*h[1]-wy*h[0])
    wdot = tuple((torque[k]-gyro[k])/i[k] for k in range(3))
    qw, qx, qy, qz = q
    qdot = (0.5*(-qx*wx-qy*wy-qz*wz), 0.5*(qw*wx+qy*wz-qz*wy), 0.5*(qw*wy-qx*wz+qz*wx), 0.5*(qw*wz+qx*wy-qy*wx))
    a = [g + f / model.mass for g, f in zip(model.gravity.values(), force.values())]
    return a, qdot, wdot


def reference_flight(release, model, target, terrain=None, step=0.002, max_time=60.0, carrier_state=None):
    positive("reference step", step)
    positive("reference max time", max_time)
    from .integrator import bind
    from .payloads import RigidBodyPayload, StagedDragPayload
    from .downwash import DownwashWind
    # Binding only fixes environment context (wake, deployment clock, attitude).
    model, state = bind(model, release, carrier_state)
    if isinstance(model, RigidBodyPayload) or isinstance(model, StagedDragPayload) or isinstance(model.wind, DownwashWind)             or type(model) not in (Ballistic, LinearDrag):
        return _general_reference(state, model, target, terrain, step, max_time)

    def acceleration(time, p, v):
        wind = model.wind(time, Vec3(*p)).values()
        relative = [v[i] - wind[i] for i in range(3)]
        magnitude = sum(x*x for x in relative) ** 0.5
        factor = model.drag_coefficient/model.mass if isinstance(model, LinearDrag) else 0.5 * model.density * model.cda / model.mass * magnitude
        return [g - factor * u for g, u in zip(model.gravity.values(), relative)]

    for _ in range(int(max_time / step) + 1):
        p, v, t = state.position.values(), state.velocity.values(), state.time
        a0 = acceleration(t, p, v)
        pm = [x + u * step / 2 for x, u in zip(p, v)]
        vm = [u + a * step / 2 for u, a in zip(v, a0)]
        am = acceleration(t + step / 2, pm, vm)
        nxt = State(t + step, Vec3(*(x + u * step for x, u in zip(p, vm))),
                    Vec3(*(u + a * step for u, a in zip(v, am))))
        events = []
        for name, surface in (("target", target), ("terrain", terrain)):
            if surface is None:
                continue
            before, after = surface.distance(state), surface.distance(nxt)
            if before > 0 and after <= 0:
                fraction = before / (before - after)
                event = State(t + fraction * step, state.position + (nxt.position - state.position) * fraction,
                              state.velocity + (nxt.velocity - state.velocity) * fraction)
                events.append((event.time, 0 if name == "target" else 1, name, event))
        if events:
            events.sort(key=lambda event: (round(event[0], 7), event[1]))
            return events[0][2], events[0][3]
        state = nxt
    return "timeout", state


def _general_reference(state, model, target, terrain, step, max_time):
    from .lab_forces import lab_loads
    from .payloads import RigidBodyPayload
    rigid = isinstance(model, RigidBodyPayload)
    release_time = state.time
    aux = state.aux

    def rates(t, p, v, x):
        if rigid:
            a, qdot, wdot = _rigid_rates(model, release_time, t, p, v, x[:4], x[4:])
            return a, tuple(qdot) + tuple(wdot)
        force, _ = lab_loads(model, release_time, t, Vec3(*p), Vec3(*v))
        return [g + f / model.mass for g, f in zip(model.gravity.values(), force.values())], ()

    for _ in range(int(max_time / step) + 1):
        p, v, t = state.position.values(), state.velocity.values(), state.time
        a0, x0 = rates(t, p, v, aux)
        pm = [x + u * step / 2 for x, u in zip(p, v)]
        vm = [u + a * step / 2 for u, a in zip(v, a0)]
        auxm = tuple(x + r * step / 2 for x, r in zip(aux, x0))
        am, xm = rates(t + step / 2, pm, vm, auxm)
        new_aux = tuple(x + r * step for x, r in zip(aux, xm))
        if rigid:
            n = sum(x*x for x in new_aux[:4]) ** 0.5
            new_aux = tuple(x / n for x in new_aux[:4]) + new_aux[4:]
        nxt = State(t + step, Vec3(*(x + u * step for x, u in zip(p, vm))),
                    Vec3(*(u + a * step for u, a in zip(v, am))), new_aux)
        events = []
        for name, surface in (("target", target), ("terrain", terrain)):
            if surface is None:
                continue
            before, after = surface.distance(state), surface.distance(nxt)
            if before > 0 and after <= 0:
                fraction = before / (before - after)
                event = State(t + fraction * step, state.position + (nxt.position - state.position) * fraction,
                              state.velocity + (nxt.velocity - state.velocity) * fraction, nxt.aux)
                events.append((event.time, 0 if name == "target" else 1, name, event))
        if events:
            events.sort(key=lambda event: (round(event[0], 7), event[1]))
            return events[0][2], events[0][3]
        state, aux = nxt, new_aux
    return "timeout", state
