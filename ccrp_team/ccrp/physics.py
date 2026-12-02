"""Replaceable motion models; no FC, GNSS, actuators or wall-clock access."""
from dataclasses import dataclass, replace
import math
from typing import Protocol

from .types import State, Vec3, finite, positive


class Dynamics(Protocol):
    def acceleration(self, state: State) -> Vec3: ...


class Carrier(Protocol):
    def state_at(self, time: float) -> State: ...


def bind_wind(wind, release, carrier_state=None):
    """Bind a release-relative wind component (e.g. rotor wake) if it has one."""
    method = getattr(wind, "bind", None)
    return wind if method is None else method(release, carrier_state)


def relative_scale(rng, sigma):
    """Multiplicative 1-sigma perturbation, truncated to stay physical."""
    positive("relative sigma", sigma, zero=True)
    return max(0.05, 1 + rng.gauss(0, sigma)) if sigma else 1.0


def perturb_wind(wind, rng, spec):
    method = getattr(wind, "perturbed", None)
    return wind if method is None else method(rng, spec)


@dataclass(frozen=True)
class ConstantWind:
    velocity: Vec3 = Vec3()

    def __call__(self, time, position):
        return self.velocity


@dataclass(frozen=True)
class LayeredWind:
    """Sorted (world z, world velocity) samples, linear between layers."""
    layers: tuple

    def __post_init__(self):
        if not self.layers:
            raise ValueError("wind layers required")
        previous = -float("inf")
        for altitude, wind in self.layers:
            finite("wind altitude", altitude)
            if altitude <= previous or not isinstance(wind, Vec3):
                raise ValueError("wind layers must be strictly increasing and contain Vec3")
            previous = altitude

    def __call__(self, time, position):
        z = position.z
        if z <= self.layers[0][0]:
            return self.layers[0][1]
        for (z0, v0), (z1, v1) in zip(self.layers, self.layers[1:]):
            if z <= z1:
                return v0 + (v1 - v0) * ((z - z0) / (z1 - z0))
        return self.layers[-1][1]


@dataclass(frozen=True)
class Ballistic:
    """Fixed payload; drag uses air-relative velocity in the world frame."""
    mass: float = 1.0
    cda: float = 0.01
    density: float = 1.225
    gravity: Vec3 = Vec3(0, 0, -9.80665)
    wind: object = ConstantWind()

    def __post_init__(self):
        positive("mass", self.mass)
        positive("cda", self.cda, zero=True)
        positive("density", self.density, zero=True)
        if not isinstance(self.gravity, Vec3) or not callable(self.wind):
            raise ValueError("gravity Vec3 and callable wind required")

    def acceleration(self, state):
        relative = state.velocity - self.wind(state.time, state.position)
        return self.gravity - relative * (self.density * self.cda / (2 * self.mass) * relative.norm())

    def bind(self, release, carrier_state=None):
        wind = bind_wind(self.wind, release, carrier_state)
        return (self if wind is self.wind else replace(self, wind=wind)), release

    def perturbed(self, rng, spec):
        """Sample payload properties; ``spec`` is a PhysicalUncertainty."""
        changes = {"mass": self.mass * relative_scale(rng, spec.mass_rel_sigma),
                   "cda": self.cda * relative_scale(rng, spec.cda_rel_sigma)}
        changes.update(self._perturbed_fields(rng, spec))
        changes["wind"] = perturb_wind(self.wind, rng, spec)
        return replace(self, **changes)

    def _perturbed_fields(self, rng, spec):
        return {}


@dataclass(frozen=True)
class LinearDrag(Ballistic):
    """F_drag=-drag_coefficient*(v-w); coefficient is fixed in kg/s."""
    drag_coefficient: float = 0.2

    def __post_init__(self):
        super().__post_init__()
        positive("linear drag coefficient", self.drag_coefficient, zero=True)

    def acceleration(self, state):
        return self.gravity - (state.velocity-self.wind(state.time, state.position))*(self.drag_coefficient/self.mass)

    def _perturbed_fields(self, rng, spec):
        return {"drag_coefficient": self.drag_coefficient * relative_scale(rng, spec.cda_rel_sigma)}


@dataclass(frozen=True)
class KinematicCarrier:
    initial: State
    acceleration: Vec3 = Vec3()
    horizon: float = 30.0

    def __post_init__(self):
        positive("prediction horizon", self.horizon)

    def state_at(self, time):
        dt = time - self.initial.time
        if dt < -1e-9 or dt > self.horizon + 1e-9:
            raise ValueError("carrier prediction outside horizon")
        return State(time, self.initial.position + self.initial.velocity * dt + self.acceleration * (0.5 * dt * dt),
                     self.initial.velocity + self.acceleration * dt)
