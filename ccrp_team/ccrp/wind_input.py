"""Explicit experiment choice: CCRP prescribed inputs or drone sensor inputs."""
from dataclasses import replace

from .physics import ConstantWind
from .downwash import replace_ambient


def wind_input_mode(raw):
    mode=raw.get('wind_input_mode','configured')
    if mode not in ('configured','sensor'):
        raise ValueError('wind_input_mode must be configured or sensor')
    return mode


def initial_wind_model(raw,dynamics):
    return replace(dynamics,wind=replace_ambient(dynamics.wind,ConstantWind())) if wind_input_mode(raw)=='sensor' else dynamics
