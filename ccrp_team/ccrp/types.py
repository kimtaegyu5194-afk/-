from dataclasses import dataclass
import math


def finite(name, *values):
    if any(isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x)
           for x in values):
        raise ValueError(name + " must be finite numbers")


def positive(name, value, zero=False):
    finite(name, value)
    if value < 0 or (not zero and value == 0):
        raise ValueError(name + (" must be nonnegative" if zero else " must be positive"))


@dataclass(frozen=True)
class Vec3:
    x: float = 0.0
    y: float = 0.0
    z: float = 0.0

    def __post_init__(self):
        finite("vector", self.x, self.y, self.z)

    # Arithmetic on validated vectors skips re-validation for speed. A
    # non-finite result (overflow) is still caught: every integration ends in
    # finite() checks on surface distances, and Vec3(...) built by callers is
    # always validated.
    def __add__(self, other):
        return _vec(self.x + other.x, self.y + other.y, self.z + other.z)

    def __sub__(self, other):
        return _vec(self.x - other.x, self.y - other.y, self.z - other.z)

    def __mul__(self, scalar):
        return _vec(self.x * scalar, self.y * scalar, self.z * scalar)

    __rmul__ = __mul__

    def __truediv__(self, scalar):
        return self * (1.0 / scalar)

    def dot(self, other):
        return self.x * other.x + self.y * other.y + self.z * other.z

    def norm(self):
        return math.sqrt(self.dot(self))

    def unit(self):
        if self.norm() == 0:
            raise ValueError("zero direction")
        return self / self.norm()

    def horizontal(self):
        return Vec3(self.x, self.y, 0.0)

    def values(self):
        return (self.x, self.y, self.z)

    @classmethod
    def of(cls, value):
        return value if isinstance(value, cls) else cls(*value)


def _vec(x, y, z):
    vector = object.__new__(Vec3)
    vector.__dict__.update(x=x, y=y, z=z)
    return vector


@dataclass(frozen=True)
class State:
    time: float
    position: Vec3
    velocity: Vec3
    # Model-owned continuous state integrated with position/velocity, e.g. a
    # rigid body's quaternion and body rates. Point-mass models leave it empty.
    aux: tuple = ()

    def __post_init__(self):
        finite("state time", self.time)
        if not isinstance(self.position, Vec3) or not isinstance(self.velocity, Vec3):
            raise ValueError("state position and velocity must be Vec3")
        if not isinstance(self.aux, tuple):
            object.__setattr__(self, "aux", tuple(self.aux))
        if self.aux:
            finite("auxiliary state", *self.aux)
