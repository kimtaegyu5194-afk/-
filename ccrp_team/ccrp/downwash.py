"""Multirotor wake felt by a payload right after release.

Momentum (actuator-disk) theory gives the induced velocity at the rotor,
``v_h = sqrt(T / (2 rho A))``. In forward flight the Glauert relation
``v_i^2 = (-V^2 + sqrt(V^4 + 4 v_h^4)) / 2`` reduces it. Below the disk the
axial wake speed follows the classical actuator-disk profile
``w(d) = v_i (1 + d / sqrt(d^2 + R^2))`` and the slipstream contracts so the
mass flow is preserved, ``r(d) = R sqrt(v_i / w(d))``. Past ``decay_start_m``
turbulent mixing is represented by an exponential decay.

The wake is shed by the carrier, so it lags the carrier and is advected by the
ambient air. A point at depth ``d`` below the rotor plane sees the slipstream
column emitted ``d / w(d/2)`` seconds earlier. The carrier is assumed to keep
its release velocity for the short (~1 s) interval the wake matters.

This is an engineering model for prediction and laboratory forcing. Its
coefficients belong to an airframe and must be fitted from flight records.
"""
from dataclasses import dataclass, replace
import math

from .types import State, Vec3, finite, positive


@dataclass(frozen=True)
class RotorWake:
    thrust_n: float
    disk_area_m2: float
    rotor_height_m: float = 0.3
    density: float = 1.225
    decay_start_m: float = 2.0
    decay_length_m: float = 3.0
    edge_fraction: float = 0.25
    strength: float = 1.0

    def __post_init__(self):
        for name in ("thrust_n", "disk_area_m2", "density", "decay_length_m", "edge_fraction"):
            positive(name, getattr(self, name))
        positive("rotor height", self.rotor_height_m, zero=True)
        positive("decay start", self.decay_start_m, zero=True)
        positive("wake strength", self.strength, zero=True)
        if self.edge_fraction >= 1:
            raise ValueError("wake edge fraction must be below one")

    @property
    def radius_m(self):
        return math.sqrt(self.disk_area_m2 / math.pi)

    @property
    def hover_induced_m_s(self):
        return math.sqrt(self.thrust_n / (2 * self.density * self.disk_area_m2))

    def induced_m_s(self, airspeed):
        finite("airspeed", airspeed)
        vh2 = self.hover_induced_m_s ** 2
        return math.sqrt(max(0.0, (-airspeed ** 2 + math.sqrt(airspeed ** 4 + 4 * vh2 * vh2)) / 2))

    def axial(self, induced, depth):
        r = self.radius_m
        w = induced * (1 + depth / math.sqrt(depth * depth + r * r))
        if depth > self.decay_start_m:
            w *= math.exp(-(depth - self.decay_start_m) / self.decay_length_m)
        return w * self.strength

    def column_radius(self, induced, depth):
        r = self.radius_m
        ideal = induced * (1 + depth / math.sqrt(depth * depth + r * r))
        return r * math.sqrt(induced / ideal) if ideal > 0 else r

    def profile(self, radial, radius):
        """Smooth top hat: 1 in the core, cosine taper over the edge band."""
        inner = radius * (1 - self.edge_fraction)
        outer = radius * (1 + self.edge_fraction)
        if radial <= inner:
            return 1.0
        if radial >= outer:
            return 0.0
        return 0.5 * (1 + math.cos(math.pi * (radial - inner) / (outer - inner)))


@dataclass(frozen=True)
class DownwashWind:
    """Ambient wind plus the carrier's rotor wake (zero until bound)."""
    ambient: object
    wake: RotorWake
    carrier_time: float | None = None
    carrier_position: Vec3 | None = None
    carrier_velocity: Vec3 | None = None

    def bind(self, release, carrier_state=None):
        from .physics import bind_wind
        carrier = carrier_state or release
        return replace(self, ambient=bind_wind(self.ambient, release, carrier_state),
                       carrier_time=carrier.time, carrier_position=carrier.position,
                       carrier_velocity=carrier.velocity)

    def perturbed(self, rng, spec):
        from .physics import perturb_wind, relative_scale
        scale = relative_scale(rng, spec.downwash_rel_sigma)
        return replace(self, ambient=perturb_wind(self.ambient, rng, spec),
                       wake=replace(self.wake, strength=self.wake.strength * scale))

    def wake_velocity(self, time, position):
        if self.carrier_time is None or self.wake.strength == 0:
            return Vec3()
        rotor_z = self.carrier_position.z + self.wake.rotor_height_m
        depth = rotor_z - position.z
        if depth <= 0:
            return Vec3()
        ambient = self.ambient(self.carrier_time, self.carrier_position)
        airspeed = (self.carrier_velocity - ambient).horizontal().norm()
        induced = self.wake.induced_m_s(airspeed)
        if induced <= 0:
            return Vec3()
        travel = depth / max(1e-3, self.wake.axial(induced, depth / 2) / max(self.wake.strength, 1e-9))
        emitted = time - travel
        centre = (self.carrier_position + self.carrier_velocity * (emitted - self.carrier_time)
                  + ambient.horizontal() * travel)
        radial = (position - centre).horizontal().norm()
        shape = self.wake.profile(radial, self.wake.column_radius(induced, depth))
        return Vec3(0, 0, -self.wake.axial(induced, depth) * shape)

    def __call__(self, time, position):
        return self.ambient(time, position) + self.wake_velocity(time, position)


def replace_ambient(wind, ambient):
    """Swap the estimated ambient field while keeping a configured rotor wake."""
    if isinstance(wind, DownwashWind):
        return replace(wind, ambient=ambient)
    return ambient


def ambient_of(wind):
    return wind.ambient if isinstance(wind, DownwashWind) else wind
