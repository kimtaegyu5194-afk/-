"""Clock-independent reservation executor. Call tick using executor time.

This is the portable state machine, not an implicit thread or a hard real-time
driver. Hardware adapters must provide their own clock, deadline wakeup and
physical release confirmation.
"""
from dataclasses import dataclass
from enum import Enum

from .types import finite, positive


class Phase(str, Enum):
    IDLE = "idle"
    RESERVED = "reserved"
    ACTUATING = "actuating"
    CONFIRMED = "confirmed"
    CANCELLED = "cancelled"
    FAILED = "failed"


@dataclass(frozen=True)
class Reservation:
    session: str
    version: int
    release_at: float
    mechanism_delay: float
    send_by: float
    expires_at: float
    valid_until: float

    def __post_init__(self):
        if not self.session or type(self.version) is not int or self.version < 1:
            raise ValueError("session and positive version required")
        finite("reservation times", self.release_at, self.send_by, self.expires_at, self.valid_until)
        positive("mechanism delay", self.mechanism_delay, zero=True)
        if self.send_by > self.actuate_at or self.expires_at < self.actuate_at or self.valid_until < self.actuate_at:
            raise ValueError("inconsistent reservation times")

    @property
    def actuate_at(self):
        return self.release_at - self.mechanism_delay


@dataclass(frozen=True)
class ExecutorConfig:
    late_tolerance: float = 0.005
    confirmation_timeout: float = 1.0
    contact_timeout: float = 0.5

    def __post_init__(self):
        positive("late tolerance", self.late_tolerance, zero=True)
        positive("confirmation timeout", self.confirmation_timeout)
        positive("contact timeout", self.contact_timeout)


@dataclass(frozen=True)
class Receipt:
    accepted: bool
    reason: str
    version: int


class Executor:
    def __init__(self, session, actuate, config=None, after_actuation_fault=None,event_sink=None):
        if not session:
            raise ValueError("executor session required")
        self.session = session
        self.actuate = actuate
        self.config = config or ExecutorConfig()
        self.after_actuation_fault = after_actuation_fault
        self.phase = Phase.IDLE
        self.reservation = None
        self.highest_version = 0
        self.last_message = None
        self.events = []
        self.event_sink=event_sink
        self.actuated_at = self.confirmed_at = None
        self.last_contact = None
        self.post_actuation_faulted = False
        self.last_tick = None

    def contact(self, now, session):
        finite("contact time", now)
        if session != self.session or (self.last_contact is not None and now < self.last_contact):
            return False
        self.last_contact = now
        return True

    def _event(self, now, event, **details):
        record={"time": now, "event": event, **details}
        self.events.append(record)
        if self.event_sink is not None:self.event_sink(record)

    def submit(self, reservation, now, sent_at):
        finite("executor time", now, sent_at)
        r = reservation
        if r.session != self.session:
            return Receipt(False, "wrong_session", r.version)
        if r.version < self.highest_version:
            return Receipt(False, "old_version", r.version)
        if r.version == self.highest_version:
            if r == self.last_message and self.phase == Phase.RESERVED:
                return Receipt(True, "duplicate", r.version)
            return Receipt(False, "version_conflict_or_terminal", r.version)
        if self.phase in (Phase.ACTUATING, Phase.CONFIRMED, Phase.FAILED, Phase.CANCELLED):
            return Receipt(False, "terminal", r.version)
        # Arrival may follow send_by; sender deadline includes transport latency.
        if sent_at > now or sent_at > r.send_by:
            return Receipt(False, "send_deadline", r.version)
        if now >= r.actuate_at:
            return Receipt(False, "past_actuation", r.version)
        if now > min(r.valid_until, r.expires_at):
            return Receipt(False, "expired", r.version)
        self.reservation = self.last_message = r
        self.highest_version = r.version
        self.phase = Phase.RESERVED
        self.contact(now, r.session)
        self._event(now, "accepted", version=r.version, actuate_at=r.actuate_at)
        return Receipt(True, "accepted", r.version)

    def cancel(self, now, reason, version=None, session=None):
        finite("executor time", now)
        if session is not None and session != self.session:
            return False
        if version is not None:
            if type(version) is not int or version < self.highest_version:
                return False
            self.highest_version = version
        if self.phase in (Phase.IDLE, Phase.RESERVED):
            self.phase = Phase.CANCELLED
            self._event(now, "cancelled", reason=reason)
            return True
        if self.phase == Phase.ACTUATING and not self.post_actuation_faulted:
            self.post_actuation_faulted = True
            self._event(now, "fault_after_actuation", reason=reason)
            if self.after_actuation_fault is not None:
                self.after_actuation_fault(reason)
        return False

    def tick(self, now, permitted=True, reason="execution_gate"):
        finite("executor time", now)
        if self.last_tick is not None and now < self.last_tick:
            if self.phase not in (Phase.CONFIRMED, Phase.FAILED, Phase.CANCELLED):
                if self.phase == Phase.ACTUATING:
                    self.cancel(now, "clock_regression")
                self.phase = Phase.FAILED
                self._event(now, "clock_regression")
            return self.phase
        self.last_tick = now
        r = self.reservation
        if self.phase == Phase.RESERVED:
            if not permitted:
                self.cancel(now, reason)
            elif self.last_contact is None or now - self.last_contact > self.config.contact_timeout:
                self.cancel(now, "contact_timeout")
            elif now > min(r.valid_until, r.expires_at):
                self.cancel(now, "expired")
            elif now >= r.actuate_at:
                if now - r.actuate_at > self.config.late_tolerance:
                    self.phase = Phase.FAILED
                    self._event(now, "missed_actuation")
                else:
                    # Commit the one-shot before invoking a potentially failing driver.
                    self.phase = Phase.ACTUATING
                    self.actuated_at = now
                    self._event(now, "actuating", version=r.version)
                    try:
                        self.actuate(r)
                    except Exception as exc:
                        self.phase = Phase.FAILED
                        self._event(now, "driver_error", reason=str(exc))
        if self.phase == Phase.ACTUATING:
            if not permitted:
                self.cancel(now, reason)
            if now > r.release_at + self.config.confirmation_timeout:
                self.phase = Phase.FAILED
                self._event(now, "confirmation_timeout")
        return self.phase

    def confirm(self, time):
        finite("confirmation time", time)
        if self.phase != Phase.ACTUATING or time < self.actuated_at:
            return False
        if time > self.reservation.release_at + self.config.confirmation_timeout:
            self.phase = Phase.FAILED
            self._event(time, "confirmation_timeout")
            return False
        self.phase = Phase.CONFIRMED
        self.confirmed_at = time
        self._event(time, "confirmed", release_time_error=time - self.reservation.release_at,
                    observed_mechanism_delay=time - self.actuated_at)
        return True
