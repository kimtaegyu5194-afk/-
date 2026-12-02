"""MAVLink-style midpoint offset samples; all public values are seconds."""
from dataclasses import dataclass
import statistics

from .types import finite, positive


@dataclass(frozen=True)
class ClockEstimate:
    offset: float
    uncertainty: float
    measured_at: float


class ClockSync:
    def __init__(self, capacity=32, max_rtt=0.1, max_age=2.0, max_uncertainty=0.02, min_drift_span=0.5,
                 rtt_margin=0.001):
        if type(capacity) is not int or capacity < 1:
            raise ValueError("clock capacity must be positive")
        for name, value in (("max_rtt", max_rtt), ("max_age", max_age), ("max_uncertainty", max_uncertainty),
                            ("min_drift_span", min_drift_span)):
            positive(name, value)
        self.capacity, self.max_rtt, self.max_age, self.max_uncertainty = capacity, max_rtt, max_age, max_uncertainty
        self.min_drift_span = min_drift_span
        positive("rtt_margin", rtt_margin, zero=True)
        self.rtt_margin = rtt_margin
        self.samples = []

    def add(self, local_send, remote_stamp, local_receive):
        finite("clock timestamps", local_send, remote_stamp, local_receive)
        rtt = local_receive - local_send
        if rtt < 0 or rtt > self.max_rtt:
            return False
        self.samples.append((rtt, remote_stamp - (local_send + local_receive) / 2, local_receive))
        self.samples = self.samples[-self.capacity:]
        return True

    def estimate(self, now):
        finite("clock now", now)
        fresh = [s for s in self.samples if 0 <= now - s[2] <= self.max_age]
        if not fresh:
            raise ValueError("clock_sync_stale")
        # A reply held back inside the FC (PX4 answers on its own loop tick, so
        # round trips come in ~5 ms steps) is asymmetric and biases the midpoint
        # by up to half its round trip. Like NTP, trust the near-minimum round
        # trips; fall back to the shorter half when too few of them are fresh.
        shortest = min(s[0] for s in fresh)
        best = [s for s in fresh if s[0] <= shortest + self.rtt_margin]
        if len(best) < 2:
            best = sorted(fresh)[:max(1, (len(fresh) + 1) // 2)]
        times = [s[2] for s in best]
        if len(best) >= 3 and max(times) - min(times) >= self.min_drift_span:
            # The two clocks run at slightly different rates (FC crystal, or a
            # simulator below real time): fit offset = a + rate * t and predict
            # it at ``now`` instead of lagging behind with a median.
            mean_t = statistics.fmean(times); mean_o = statistics.fmean(s[1] for s in best)
            spread = sum((t - mean_t) ** 2 for t in times)
            rate = sum((s[2] - mean_t) * (s[1] - mean_o) for s in best) / spread
            fit = lambda t: mean_o + rate * (t - mean_t)
            offset = fit(now)
            uncertainty = max(s[0] / 2 + abs(s[1] - fit(s[2])) for s in best)
        else:
            offset = statistics.median(s[1] for s in best)
            uncertainty = max(s[0] / 2 + abs(s[1] - offset) for s in best)
        if uncertainty > self.max_uncertainty:
            raise ValueError("clock_sync_uncertain")
        return ClockEstimate(offset, uncertainty, max(s[2] for s in best))

    def to_executor(self, local_stamp, now):
        finite("local stamp", local_stamp)
        return local_stamp + self.estimate(now).offset

    def reset(self):
        self.samples.clear()
