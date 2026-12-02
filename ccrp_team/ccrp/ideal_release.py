"""Core-test adapter: exact logical events, then controlled free-flight inputs."""
import time
from dataclasses import replace
from pathlib import Path

from .controller import Observation
from .scheduler import Phase
from .types import State,Vec3
from .physics import ConstantWind
from .downwash import replace_ambient
from .wind import arrival_policy


MODE='ideal_calculated_state'


def calculated_state(solution,reservation):
    if solution is None or not solution.valid or solution.flight is None:
        raise ValueError('a valid calculated release state is required')
    state=solution.flight.release
    if abs(state.time-reservation.release_at)>1e-9:
        raise ValueError('calculated state does not belong to the accepted reservation')
    # Flight.release already includes delta_v. Never apply it a second time.
    return state


def compare_initial_state(expected,actual,position_tolerance=1e-9,velocity_tolerance=1e-8):
    errors={'time_error_s':actual.time-expected.time,
            'position_error_m':(actual.position-expected.position).norm(),
            'velocity_error_m_s':(actual.velocity-expected.velocity).norm()}
    errors['valid']=errors['time_error_s']==0 and errors['position_error_m']<=position_tolerance and errors['velocity_error_m_s']<=velocity_tolerance
    return errors


def record_carrier(scenario,actual_dynamics,now,journal,trace,estimated_dynamics=None):
    truth=scenario.carrier.state_at(now)
    row={'time':now,'position':truth.position.values(),'velocity':truth.velocity.values(),
         'acceleration':scenario.acceleration_at(now).values(),
         'estimated_wind':(estimated_dynamics or scenario.dynamics).wind(now,truth.position).values(),
         'actual_wind':actual_dynamics.wind(now,truth.position).values()}
    trace.append(row);journal.append('carrier',row)


def plan_exact_events(scenario,actual_dynamics,manifest,rng,context,controller,executor,journal,
                      observations,carrier_trace,computation_times,stop_file=None,wind_sensor=None,wind_estimator=None):
    """No Gazebo or device step may quantize a core calculation's initial state."""
    epoch=scenario.carrier.initial.time
    end=epoch+scenario.carrier.horizon
    noise=manifest['noise'];period=manifest['control_period']
    control_index=trace_index=0
    now=epoch
    while now<=end:
        context['now']=now
        if stop_file is not None and Path(stop_file).exists():
            context['result']={'status':'stopped','hit':False};context['done']=True;return
        if now+1e-12>=epoch+trace_index*.02:
            record_carrier(scenario,actual_dynamics,now,journal,carrier_trace,controller.dynamics);trace_index+=1
        if now+1e-12>=epoch+control_index*period and context['release_due'] is None:
            truth=scenario.carrier.state_at(now)
            wind_record=None
            if wind_sensor is not None:
                for packet in wind_sensor.advance(now,scenario.carrier,actual_dynamics.wind):
                    accepted=wind_estimator.update(packet,now)
                    journal.append('wind_sensor',{**packet.record(),'processed_at':now,'accepted':accepted})
                wind_record=wind_estimator.record(now)
                journal.append('wind_estimator',wind_record)
                controller.dynamics=replace(controller.dynamics,wind=replace_ambient(controller.dynamics.wind,ConstantWind(wind_estimator.wind)))
                controller.arrival_policy=arrival_policy(scenario.raw,{'wind_sigma':wind_estimator.sigma.values()},manifest['seed'])
                context['wind_estimate']=wind_record
            p_noise=Vec3(*(rng.gauss(0,noise['position_sigma']) for _ in range(3)))
            v_noise=Vec3(*(rng.gauss(0,noise['velocity_sigma']) for _ in range(3)))
            observed=State(now,truth.position+p_noise,truth.velocity+v_noise)
            quality={'position_error':noise['position_sigma'],'velocity_error':noise['velocity_sigma'],'time_error':0.0}
            quality.update(scenario.raw.get('lab_quality',{}))
            if wind_record is not None and not wind_record['valid']:quality['valid']=False
            stale=False
            for fault in scenario.raw.get('lab_faults',[]):
                if now<fault['at']:continue
                if fault['kind']=='stale':stale=True
                elif fault['kind']=='invalid':quality['valid']=False
                elif fault['kind']=='position_jump':observed=State(now,observed.position+Vec3.of(fault['offset']),observed.velocity)
                else:raise ValueError('unknown laboratory fault')
            acceleration=scenario.acceleration_at(now)
            observation=Observation(observed,acceleration,**quality)
            row={'now':now,'time':now,'position':observed.position.values(),'velocity':observed.velocity.values(),
                 'quality':quality,'acceleration':acceleration.values(),'fix':observation.fix,'valid':observation.valid,
                 'sensor_timestamps':{'state':now},'agl_m':observed.position.z-(scenario.raw.get('ground_height') or 0),
                 'receiver_height_difference_m':observed.position.z-scenario.target.center.z,'processed':not stale,
                 'truth_position':truth.position.values(),'truth_velocity':truth.velocity.values(),
                 'estimated_wind':controller.dynamics.wind(now,truth.position).values(),
                 'wind_estimate':wind_record,
                 'actual_wind':actual_dynamics.wind(now,truth.position).values()}
            journal.append('observations',row)
            if not stale:
                began=time.perf_counter();controller.update(now,observation)
                computation_times.append(time.perf_counter()-began);observations.append(row)
                journal.append('computation',{'time':now,'wall_duration_s':computation_times[-1]})
            control_index+=1
        executor.tick(now)
        if executor.phase in (Phase.CANCELLED,Phase.FAILED):
            context['done']=True;context['result']={'status':'aborted','phase':executor.phase.value,'hit':False}
            journal.append('abort',{'time':now,'phase':executor.phase.value,'last_event':executor.events[-1]});return
        if context['release_due'] is not None and now>=context['release_due']:
            return
        if now>=end:break
        candidates=[end,epoch+trace_index*.02]
        if context['release_due'] is None:candidates.append(epoch+control_index*period)
        else:candidates.append(context['release_due'])
        if executor.phase==Phase.RESERVED:candidates.append(executor.reservation.actuate_at)
        future=[t for t in candidates if t>now+1e-12]
        if not future:break
        now=min(future)
    context['done']=True;context['result']={'status':'simulation_horizon','hit':False}
