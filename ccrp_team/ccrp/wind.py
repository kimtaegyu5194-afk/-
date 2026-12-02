"""Seeded wind estimation bias and smooth, time-correlated laboratory gusts."""
from dataclasses import dataclass, replace
import math
import random

from .types import Vec3, positive


def sigma_vector(value):
    vector=value if isinstance(value,Vec3) else Vec3.of(value) if isinstance(value,(list,tuple)) else Vec3(value,value,value)
    for component in vector.values():positive("wind sigma",component,zero=True)
    return vector


@dataclass(frozen=True)
class PerturbedWind:
    base: object
    bias: Vec3
    gust_sigma: Vec3
    phase: Vec3
    period: float = 2.0
    epoch: float = 0.0

    def __call__(self,time,position):
        angle=2*math.pi*(time-self.epoch)/self.period
        gust=Vec3(*(math.sqrt(2)*s*math.sin(angle+p) for s,p in zip(self.gust_sigma.values(),self.phase.values())))
        return self.base(time,position)+self.bias+gust

    def bind(self,release,carrier_state=None):
        from .physics import bind_wind
        base=bind_wind(self.base,release,carrier_state)
        return self if base is self.base else replace(self,base=base)

    def perturbed(self,rng,spec):
        from .physics import perturb_wind
        base=perturb_wind(self.base,rng,spec)
        return self if base is self.base else replace(self,base=base)


def perturbed_model(model,rng,wind_sigma=0.0,gust_sigma=0.0,gust_period_s=2.0,epoch=0.0):
    positive("gust period",gust_period_s)
    sigma,gust=sigma_vector(wind_sigma),sigma_vector(gust_sigma)
    bias=Vec3(*(rng.gauss(0,s) for s in sigma.values()))
    phase=Vec3(*(rng.uniform(0,2*math.pi) for _ in range(3)))
    field=PerturbedWind(model.wind,bias,gust,phase,gust_period_s,epoch)
    return replace(model,wind=field),{"bias_m_s":bias.values(),"gust_sigma_m_s":gust.values(),
                                    "phase_rad":phase.values(),"gust_period_s":gust_period_s,"epoch":epoch}


def arrival_policy(raw,noise=None,seed=1234):
    from .uncertainty import SampledArrivalPolicy
    noise=noise or {}
    wind=sigma_vector(noise.get("wind_sigma",0))
    gust=sigma_vector(noise.get("gust_sigma",0))
    config=dict(raw.get("uncertainty_policy",{}))
    from .scenario import physical_uncertainty
    physical=physical_uncertainty(raw)
    if physical is not None:config.setdefault("physical",physical)
    # Experimental adapters observe the spread unless enforcement was explicit.
    config.setdefault("enforce",False)
    config.setdefault("retain_samples",True)
    if wind.norm()==0 and gust.norm()==0:
        return SampledArrivalPolicy(**config) if "uncertainty_policy" in raw or physical is not None else None
    period=noise.get("gust_period_s",2)
    positive("gust period",period)
    epoch=raw["carrier"].get("time",0)
    config.setdefault("samples",25)
    config.setdefault("min_hit_fraction",.95)
    config.setdefault("seed",seed+104729)
    def model_case(index,rng,base):
        return perturbed_model(base,rng,wind,gust,period,epoch)[0]
    return SampledArrivalPolicy(**config,model_case=model_case)
