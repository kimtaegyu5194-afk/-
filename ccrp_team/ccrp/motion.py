"""Analytic, constant-speed turns and flight-path pitch changes in ENU."""
from dataclasses import dataclass
import math

from .physics import KinematicCarrier
from .types import State, Vec3, finite, positive


def _integral(phase, rate, dt, sine=False):
    # Midpoint/sinc form avoids cancellation for tiny angular rates.
    half = rate*dt/2
    sinc = 1 if abs(half)<1e-12 else math.sin(half)/half
    return dt*sinc*(math.sin(phase+half) if sine else math.cos(phase+half))


@dataclass(frozen=True)
class ManeuverCarrier:
    initial: State
    yaw_rate: float = 0.0
    pitch_rate: float = 0.0
    duration: float = 8.0
    horizon: float = 30.0
    start_delay: float = 0.0

    def __post_init__(self):
        finite("angular rates", self.yaw_rate, self.pitch_rate)
        positive("maneuver duration", self.duration)
        positive("motion horizon", self.horizon)
        positive("maneuver start delay",self.start_delay,zero=True)

    def angles_at(self, time):
        dt = time-self.initial.time
        if dt < -1e-9 or dt>self.horizon+1e-9:
            raise ValueError("carrier prediction outside horizon")
        dt = max(0,min(dt-self.start_delay,self.duration))
        v = self.initial.velocity
        return (math.atan2(v.z, math.hypot(v.x,v.y))+self.pitch_rate*dt,
                math.atan2(v.y,v.x)+self.yaw_rate*dt)

    def state_at(self, time):
        pitch, yaw = self.angles_at(time)
        dt = max(0,time-self.initial.time)
        lead = min(dt,self.start_delay)
        active = max(0,min(dt-self.start_delay,self.duration))
        v = self.initial.velocity
        speed = v.norm()
        p0, y0 = math.atan2(v.z,math.hypot(v.x,v.y)), math.atan2(v.y,v.x)
        x = .5*speed*(_integral(p0+y0,self.pitch_rate+self.yaw_rate,active)
                         +_integral(p0-y0,self.pitch_rate-self.yaw_rate,active))
        y = .5*speed*(_integral(y0+p0,self.yaw_rate+self.pitch_rate,active,True)
                         +_integral(y0-p0,self.yaw_rate-self.pitch_rate,active,True))
        z = speed*_integral(p0,self.pitch_rate,active,True)
        velocity = Vec3(speed*math.cos(pitch)*math.cos(yaw),speed*math.cos(pitch)*math.sin(yaw),speed*math.sin(pitch))
        return State(time,self.initial.position+self.initial.velocity*lead+Vec3(x,y,z)
                     +velocity*max(0,dt-self.start_delay-active),velocity)

    def acceleration_at(self, time):
        pitch, yaw = self.angles_at(time)
        if time-self.initial.time<self.start_delay or time-self.initial.time>=self.start_delay+self.duration:
            return Vec3()
        s, p, r = self.initial.velocity.norm(), self.pitch_rate, self.yaw_rate
        return Vec3(s*(-math.sin(pitch)*p*math.cos(yaw)-math.cos(pitch)*math.sin(yaw)*r),
                    s*(-math.sin(pitch)*p*math.sin(yaw)+math.cos(pitch)*math.cos(yaw)*r),
                    s*math.cos(pitch)*p)


def forecast(state, acceleration, horizon, kind="constant_acceleration"):
    """Fit to this observation only; no access to future laboratory motion."""
    if kind=="constant_acceleration":
        return KinematicCarrier(state,acceleration,horizon)
    if kind!="coordinated_rates":
        raise ValueError("unknown motion predictor")
    v = state.velocity
    horizontal, speed = math.hypot(v.x,v.y), v.norm()
    if horizontal<.01 or speed<.01 or abs(v.dot(acceleration)/speed)>.05:
        return KinematicCarrier(state,acceleration,horizon)
    yaw_rate = (v.x*acceleration.y-v.y*acceleration.x)/(horizontal*horizontal)
    pitch_rate = (acceleration.z-v.z*v.dot(acceleration)/(speed*speed))/horizontal
    pitch = math.atan2(v.z,horizontal)
    duration = horizon
    if abs(pitch_rate)>1e-9:
        duration = min(horizon,max(.01,(math.radians(80)-math.copysign(1,pitch_rate)*pitch)/abs(pitch_rate)))
    return ManeuverCarrier(state,yaw_rate,pitch_rate,duration,horizon)
