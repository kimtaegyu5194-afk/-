from dataclasses import dataclass
from typing import Protocol

from .types import State, Vec3, positive


class Surface(Protocol):
    def distance(self, state: State) -> float: ...


@dataclass(frozen=True)
class Plane:
    point: Vec3 = Vec3()
    normal: Vec3 = Vec3(0, 0, 1)

    def __post_init__(self):
        positive("plane normal", self.normal.norm())

    def distance(self, state):
        return (state.position - self.point).dot(self.normal.unit())


@dataclass(frozen=True)
class HeightField:
    """Callable height(x,y); contact occurs from positive clearance to <=0."""
    height: object

    def distance(self, state):
        return state.position.z - self.height(state.position.x, state.position.y)
