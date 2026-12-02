"""Boundary conversions only. Geodetic heights are ellipsoidal, in metres."""
import math
from dataclasses import dataclass

from .types import Vec3, finite


def ned_to_enu(vector):
    return Vec3(vector.y, vector.x, -vector.z)


def enu_to_ned(vector):
    return Vec3(vector.y, vector.x, -vector.z)


def ecef(latitude, longitude, altitude):
    finite("geodetic coordinates", latitude, longitude, altitude)
    if not -90 <= latitude <= 90 or not -180 <= longitude <= 180:
        raise ValueError("invalid latitude/longitude")
    lat, lon = math.radians(latitude), math.radians(longitude)
    e2 = 6.6943799901413165e-3
    radius = 6378137.0 / math.sqrt(1 - e2 * math.sin(lat) ** 2)
    return Vec3((radius + altitude) * math.cos(lat) * math.cos(lon),
                (radius + altitude) * math.cos(lat) * math.sin(lon),
                (radius * (1 - e2) + altitude) * math.sin(lat))


@dataclass(frozen=True)
class LocalENU:
    latitude: float
    longitude: float
    altitude: float

    def __post_init__(self):
        ecef(self.latitude, self.longitude, self.altitude)

    def _rotate(self, delta):
        lat, lon = math.radians(self.latitude), math.radians(self.longitude)
        return Vec3(-math.sin(lon)*delta.x + math.cos(lon)*delta.y,
                    -math.sin(lat)*math.cos(lon)*delta.x - math.sin(lat)*math.sin(lon)*delta.y + math.cos(lat)*delta.z,
                    math.cos(lat)*math.cos(lon)*delta.x + math.cos(lat)*math.sin(lon)*delta.y + math.sin(lat)*delta.z)

    def from_geodetic(self, latitude, longitude, altitude):
        return self._rotate(ecef(latitude, longitude, altitude) - ecef(self.latitude, self.longitude, self.altitude))

    def from_local_ned(self, position, origin_latitude, origin_longitude, origin_altitude):
        """Apply both origin translation and the rotation between tangent planes."""
        origin = self.from_geodetic(origin_latitude, origin_longitude, origin_altitude)
        lat, lon = math.radians(origin_latitude), math.radians(origin_longitude)
        n, e, d = position.values()
        earth_delta = Vec3(-math.sin(lat)*math.cos(lon)*n - math.sin(lon)*e - math.cos(lat)*math.cos(lon)*d,
                           -math.sin(lat)*math.sin(lon)*n + math.cos(lon)*e - math.cos(lat)*math.sin(lon)*d,
                           math.cos(lat)*n - math.sin(lat)*d)
        return origin + self._rotate(earth_delta)

    def vector_from_local_ned(self, vector, origin_latitude, origin_longitude):
        # A vector has no origin translation.
        zero = self.from_local_ned(Vec3(), origin_latitude, origin_longitude, self.altitude)
        return self.from_local_ned(vector, origin_latitude, origin_longitude, self.altitude) - zero
