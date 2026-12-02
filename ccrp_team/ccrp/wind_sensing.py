"""Virtual sensor boundary and observation-only onboard wind estimator.

The laboratory has a scripted carrier, so the air-relative velocity sensor is
virtual hardware, not a claim that a PX4 IMU can measure 3D wind directly.
Only SensorRig samples the environment. WindEstimator consumes sensor packets.
"""
from dataclasses import dataclass
import math
import random

from .types import Vec3, finite, positive


@dataclass(frozen=True)
class SensorConfig:
    period_s: float = .1
    latency_s: float = .1
    airspeed_sigma_m_s: float = .15
    airspeed_bias_sigma_m_s: float = .05
    gnss_velocity_sigma_m_s: float = .05
    attitude_sigma_deg: float = .3
    filter_tau_s: float = .35
    max_age_s: float = .5
    min_samples: int = 3

    def __post_init__(self):
        for name, value in vars(self).items():
            if name == 'min_samples':
                if type(value) is not int or value < 1:
                    raise ValueError('min_samples must be a positive integer')
            else:
                positive(name, value, zero=name not in ('period_s','max_age_s'))


def body_to_enu(value, attitude):
    """Rz(yaw) Ry(pitch) Rx(roll), body x-forward/y-left/z-up."""
    roll,pitch,yaw=attitude
    cr,sr,cp,sp,cy,sy=math.cos(roll),math.sin(roll),math.cos(pitch),math.sin(pitch),math.cos(yaw),math.sin(yaw)
    x,y,z=value.values()
    y,z=cr*y-sr*z,sr*y+cr*z
    x,z=cp*x+sp*z,-sp*x+cp*z
    return Vec3(cy*x-sy*y,sy*x+cy*y,z)


def enu_to_body(value, attitude):
    axes=[body_to_enu(v,attitude) for v in (Vec3(1,0,0),Vec3(0,1,0),Vec3(0,0,1))]
    return Vec3(*(value.dot(axis) for axis in axes))


@dataclass(frozen=True)
class WindPacket:
    sampled_at: float
    received_at: float
    ground_velocity_enu: Vec3
    air_velocity_body: Vec3
    attitude_rad: tuple
    sigma_m_s: float

    def __post_init__(self):
        finite('sensor times',self.sampled_at,self.received_at)
        if self.received_at < self.sampled_at:raise ValueError('sensor reception precedes measurement')
        finite('attitude',*self.attitude_rad)
        if len(self.attitude_rad)!=3:raise ValueError('three attitude angles required')
        positive('sensor sigma',self.sigma_m_s,zero=True)

    def record(self):
        return {'sampled_at':self.sampled_at,'received_at':self.received_at,
                'ground_velocity_enu_m_s':self.ground_velocity_enu.values(),
                'air_velocity_body_m_s':self.air_velocity_body.values(),
                'attitude_rad':self.attitude_rad,'sigma_m_s':self.sigma_m_s}


class SensorRig:
    """Truth is private to this simulated hardware; never included in a packet."""
    def __init__(self,config=None,seed=1234):
        self.config=config or SensorConfig();self.rng=random.Random(seed)
        self.bias=self._noise(self.config.airspeed_bias_sigma_m_s)
        self.pending=[];self.index=0

    def _noise(self,sigma):return Vec3(*(self.rng.gauss(0,sigma) for _ in range(3)))

    def measure(self,state,environment_wind,attitude):
        cfg=self.config
        relative=state.velocity-environment_wind
        air=enu_to_body(relative,attitude)+self.bias+self._noise(cfg.airspeed_sigma_m_s)
        ground=state.velocity+self._noise(cfg.gnss_velocity_sigma_m_s)
        sigma_angle=math.radians(cfg.attitude_sigma_deg)
        measured_attitude=tuple(a+self.rng.gauss(0,sigma_angle) for a in attitude)
        sigma=math.sqrt(cfg.airspeed_sigma_m_s**2+cfg.airspeed_bias_sigma_m_s**2+
                        cfg.gnss_velocity_sigma_m_s**2+(air.norm()*sigma_angle)**2)
        return WindPacket(state.time,state.time+cfg.latency_s,ground,air,measured_attitude,sigma)

    def advance(self,now,carrier,environment_wind):
        epoch=carrier.initial.time
        while epoch+self.index*self.config.period_s<=now+1e-10:
            t=epoch+self.index*self.config.period_s;state=carrier.state_at(t)
            # The fixture has no 6-DOF flight controller: this is the attitude
            # of the virtual sensor mount, aligned with the flight path.
            pitch=math.atan2(state.velocity.z,state.velocity.horizontal().norm())
            yaw=math.atan2(state.velocity.y,state.velocity.x)
            self.pending.append(self.measure(state,environment_wind(t,state.position),(0,-pitch,yaw)))
            self.index+=1
        due=[p for p in self.pending if p.received_at<=now+1e-10]
        self.pending=[p for p in self.pending if p.received_at>now+1e-10]
        return due


class WindEstimator:
    """No environment, scenario, carrier or truth callback is accepted here."""
    def __init__(self,config=None):
        self.config=config or SensorConfig();self.wind=Vec3();self.sigma=Vec3(5,5,5)
        self.count=0;self.sampled_at=None;self.received_at=None;self.innovation=Vec3()

    def update(self,packet,now):
        if (packet.received_at>now+1e-10 or now-packet.sampled_at>self.config.max_age_s or
            self.sampled_at is not None and packet.sampled_at<=self.sampled_at):return False
        measurement=packet.ground_velocity_enu-body_to_enu(packet.air_velocity_body,packet.attitude_rad)
        dt=self.config.period_s if self.sampled_at is None else packet.sampled_at-self.sampled_at
        alpha=1 if self.config.filter_tau_s==0 else 1-math.exp(-dt/self.config.filter_tau_s)
        self.innovation=measurement-self.wind
        self.wind=self.wind+self.innovation*alpha
        floor=packet.sigma_m_s
        self.sigma=Vec3(*(math.sqrt((1-alpha)*s*s+alpha*d*d+floor*floor*alpha)
                          for s,d in zip(self.sigma.values(),self.innovation.values())))
        self.sampled_at=packet.sampled_at;self.received_at=packet.received_at;self.count+=1
        return True

    def record(self,now):
        age=None if self.sampled_at is None else now-self.sampled_at
        valid=self.count>=self.config.min_samples and age is not None and 0<=age<=self.config.max_age_s
        return {'time':now,'source':'gnss_attitude_3d_airspeed','wind_enu_m_s':self.wind.values(),
                'sigma_enu_m_s':self.sigma.values(),'sampled_at':self.sampled_at,'received_at':self.received_at,
                'age_s':age,'samples':self.count,'valid':valid,'innovation_m_s':self.innovation.values()}
