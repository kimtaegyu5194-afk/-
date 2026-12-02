"""Real-time driver for a companion computer: one clock, deadline wakeups.

The portable ``Controller``/``Executor`` never read a clock or sleep. This
runner owns the executor timeline (``time.monotonic`` by default), polls an
observation source, recomputes at the control period and wakes for the
actuation instant with a coarse sleep followed by a short spin, so the
actuation command is issued within the scheduling jitter of the host.

Devices are protocols, so the same loop runs against MAVLink, a bench rig or
the fakes used in the tests:

- ``source.poll(now) -> list[Observation]`` with states already on the
  executor timeline;
- ``actuator.command(reservation, now)`` sends the physical release command;
- ``actuator.confirmations(now) -> list[float]`` returns physical separation
  times (switch, load cell, break-beam) on the executor timeline.
"""
from dataclasses import dataclass, field
import time as _time

from .scheduler import Phase
from .types import positive


@dataclass(frozen=True)
class RealtimeConfig:
    control_period_s: float = 0.05
    tick_period_s: float = 0.002
    spin_window_s: float = 0.002
    max_runtime_s: float = 120.0

    def __post_init__(self):
        for name, value in vars(self).items():
            positive(name, value)


class RealtimeRunner:
    def __init__(self, controller, executor, source, actuator, config=None,
                 clock=_time.monotonic, sleep=_time.sleep, event_sink=None, spin=None):
        self.controller, self.executor = controller, executor
        self.source, self.actuator = source, actuator
        self.config = config or RealtimeConfig()
        self.clock, self.sleep = clock, sleep
        self.spin = spin or (lambda: None)
        self.event_sink = event_sink
        self.timing = []
        self.stop_requested = False
        self.latest = None
        # Worst recent control compute; a reserved actuation must never wait on it.
        self.compute_estimate = 0.0
        # The executor calls back synchronously at the actuation instant.
        executor.actuate = self._actuate

    def _record(self, kind, **values):
        row = {"kind": kind, **values}
        if self.event_sink is not None:
            self.event_sink(row)
        return row

    def _actuate(self, reservation):
        issued = self.clock()
        self.actuator.command(reservation, issued)
        sent = self.clock()
        row = self._record("actuation", planned=reservation.actuate_at, issued=issued, sent=sent,
                           lateness_s=issued - reservation.actuate_at, command_duration_s=sent - issued)
        self.timing.append(row)

    def stop(self):
        self.stop_requested = True

    def _wait_until(self, deadline):
        """Coarse sleep, then spin, so wakeup jitter does not delay a deadline."""
        while True:
            remaining = deadline - self.clock()
            if remaining <= 0:
                return
            coarse = remaining - self.config.spin_window_s
            # Below ~0.1 ms a sleep cannot be honoured; busy-wait instead.
            if coarse > 1e-4:
                self.sleep(min(coarse, self.config.tick_period_s))
            else:
                self.spin()

    def _actuation_too_close(self, now):
        """True when a control update could still be running at the booked instant.

        The last committed check already gated this reservation; starting another
        one that overruns the actuation instant turns an on-time drop into a miss.
        """
        pending = self.executor.reservation
        if self.executor.phase != Phase.RESERVED or pending is None:
            return False
        guard = 1.5 * self.compute_estimate + self.config.spin_window_s
        return pending.actuate_at - now < guard

    def step(self, now):
        for observation in self.source.poll(now):
            self.latest = observation
        if self.latest is not None and self.executor.phase in (Phase.IDLE, Phase.RESERVED) and not self._actuation_too_close(self.clock()):
            began = self.clock()
            result = self.controller.update(began, self.latest)
            duration = self.clock() - began
            self.compute_estimate = max(duration, 0.9 * self.compute_estimate)
            # Overruns are recorded; the controller already re-reads the clock
            # and rejects bookings whose send deadline passed during compute.
            self._record("control", time=result["time"], reason=result["reason"], phase=result["phase"],
                         compute_s=duration, overrun=duration > self.config.control_period_s)
        now = self.clock()
        self.executor.tick(now)
        for confirmed in self.actuator.confirmations(now):
            if self.executor.confirm(confirmed):
                self._record("confirmed", time=confirmed)

    def run(self):
        start = self.clock()
        next_control = start
        while not self.stop_requested:
            now = self.clock()
            if now - start > self.config.max_runtime_s:
                self._record("runtime_limit", time=now)
                break
            if now >= next_control:
                self.step(now)
                next_control += self.config.control_period_s
                if next_control < now:
                    # Overrun: skip missed cycles rather than burst.
                    next_control = now + self.config.control_period_s
            else:
                self.executor.tick(now)
                for confirmed in self.actuator.confirmations(now):
                    self.executor.confirm(confirmed)
            if self.executor.phase in (Phase.CONFIRMED, Phase.FAILED, Phase.CANCELLED):
                break
            wake = next_control
            pending = self.executor.reservation
            if self.executor.phase == Phase.RESERVED and pending is not None:
                wake = min(wake, pending.actuate_at)
            elif self.executor.phase == Phase.ACTUATING:
                wake = min(wake, self.clock() + self.config.tick_period_s)
            self._wait_until(wake)
        return {"phase": self.executor.phase.value, "timing": self.timing,
                "events": self.executor.events}
