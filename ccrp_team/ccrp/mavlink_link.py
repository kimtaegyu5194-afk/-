"""MAVLink boundary for a companion computer next to a PX4/ArduPilot FC.

Works with a ``pymavlink`` connection (``mavutil.mavlink_connection``) or any
object with the same ``recv_match``/``mav.*_send`` surface. No pymavlink import
happens here, so the core stays dependency-free.

Timeline: the executor clock is the companion computer's monotonic clock.
TIMESYNC round trips estimate the FC boot clock offset; every FC timestamp is
mapped onto the executor clock before it reaches the controller.

Frames: LOCAL_POSITION_NED is converted to ENU. The receiver target must be
given in the same local frame (``LocalENU`` converts survey coordinates).

Quality: the observation is the EKF-fused LOCAL_POSITION_NED, so its 1-sigma
errors come from the EKF itself: ODOMETRY pose/velocity covariance first, then
ESTIMATOR_STATUS accuracies, then raw GPS_RAW_INT ``h_acc``/``v_acc``/``vel_acc``
(raw receiver accuracy overstates the fused error several times), then the
configured defaults.
"""
from dataclasses import dataclass
import math

from .clocks import ClockSync
from .controller import Observation
from .frames import ned_to_enu
from .types import State, Vec3, positive

MAV_CMD_DO_GRIPPER = 211
MAV_CMD_DO_SET_SERVO = 183
GRIPPER_ACTION_RELEASE = 0


@dataclass(frozen=True)
class MavlinkConfig:
    position_sigma_m: float = 0.5
    velocity_sigma_m_s: float = 0.2
    acceleration_tau_s: float = 0.15
    # 10 Hz keeps the drift fit on a short window: Gazebo's real-time factor
    # wanders a few percent, which bends the FC-to-companion clock line by
    # several ms within a couple of seconds (SITL flight, 2026-11-06).
    timesync_period_s: float = 0.1
    max_message_age_s: float = 0.3
    gripper_instance: int = 1
    servo_channel: int | None = None
    servo_release_pwm: int = 1900

    def __post_init__(self):
        for name in ("position_sigma_m", "velocity_sigma_m_s", "timesync_period_s", "max_message_age_s"):
            positive(name, getattr(self, name))
        positive("acceleration filter", self.acceleration_tau_s, zero=True)


class MavlinkObservationSource:
    def __init__(self, connection, clock, config=None, clock_sync=None, fix_quality=None):
        self.connection, self.clock = connection, clock
        self.config = config or MavlinkConfig()
        self.sync = clock_sync or ClockSync(max_rtt=0.05, max_age=1.0, max_uncertainty=0.005)
        self.fix_quality = fix_quality
        self.position_sigma = self.config.position_sigma_m
        self.velocity_sigma = self.config.velocity_sigma_m_s
        self.fix = 0
        self.quality_source = "default"
        self.acceleration = Vec3()
        self.previous = None
        self.last_timesync = None
        self.pending_sync = {}
        self.dropped = []

    def _send_timesync(self, now):
        stamp = int(now * 1e9)
        self.pending_sync[stamp] = now
        self.connection.mav.timesync_send(0, stamp)
        self.last_timesync = now

    def _fc_to_local(self, fc_seconds, now):
        # ClockSync stores remote - local; invert for FC -> executor.
        return fc_seconds - self.sync.estimate(now).offset

    def poll(self, now):
        if self.last_timesync is None or now - self.last_timesync >= self.config.timesync_period_s:
            self._send_timesync(now)
        observations = []
        while True:
            message = self.connection.recv_match(blocking=False)
            if message is None:
                break
            kind = message.get_type()
            if kind == "TIMESYNC" and message.tc1 != 0 and message.ts1 in self.pending_sync:
                sent = self.pending_sync.pop(message.ts1)
                # The round trip ends when the reply arrived, not when this poll
                # drained it; a poll period of queueing would read as round trip
                # and fail the clock sync. TimestampedLink stamps arrival.
                received = getattr(message, "_ccrp_received", None)
                self.sync.add(sent, message.tc1 * 1e-9, self.clock() if received is None else received)
            elif kind == "GPS_RAW_INT":
                self.fix = int(message.fix_type)
                if self.quality_source in ("default", "gps"):
                    h_acc = getattr(message, "h_acc", 0) or 0
                    v_acc = getattr(message, "v_acc", 0) or 0
                    vel_acc = getattr(message, "vel_acc", 0) or 0
                    if h_acc > 0:
                        self.position_sigma = max(h_acc, v_acc) / 1000.0
                        self.quality_source = "gps"
                    if vel_acc > 0:
                        self.velocity_sigma = vel_acc / 1000.0
            elif kind == "ODOMETRY":
                pose = list(getattr(message, "pose_covariance", ()) or ())
                twist = list(getattr(message, "velocity_covariance", ()) or ())
                # Upper-triangular 6x6: x, y, z variances at indices 0, 6, 11.
                if len(pose) >= 12 and all(math.isfinite(pose[i]) and pose[i] >= 0 for i in (0, 6, 11)):
                    self.position_sigma = math.sqrt(max(pose[i] for i in (0, 6, 11)))
                    self.quality_source = "ekf_odometry"
                if len(twist) >= 12 and all(math.isfinite(twist[i]) and twist[i] >= 0 for i in (0, 6, 11)):
                    self.velocity_sigma = math.sqrt(max(twist[i] for i in (0, 6, 11)))
            elif kind == "ESTIMATOR_STATUS" and self.quality_source != "ekf_odometry":
                accuracy = max(message.pos_horiz_accuracy, message.pos_vert_accuracy)
                if math.isfinite(accuracy) and accuracy > 0:
                    self.position_sigma = accuracy
                    self.quality_source = "ekf_status"
            elif kind == "LOCAL_POSITION_NED":
                try:
                    stamp = self._fc_to_local(message.time_boot_ms / 1000.0, now)
                except ValueError as exc:
                    self.dropped.append({"time": now, "reason": str(exc)})
                    continue
                observation = self._observation(stamp, message, now)
                if observation is not None:
                    observations.append(observation)
        return observations

    def _observation(self, stamp, message, now):
        position = ned_to_enu(Vec3(message.x, message.y, message.z))
        velocity = ned_to_enu(Vec3(message.vx, message.vy, message.vz))
        if self.previous is not None:
            dt = stamp - self.previous.time
            if dt <= 0:
                self.dropped.append({"time": now, "reason": "non_increasing_fc_time"})
                return None
            raw = (velocity - self.previous.velocity) / dt
            tau = self.config.acceleration_tau_s
            alpha = 1.0 if tau == 0 else 1 - math.exp(-dt / tau)
            self.acceleration = self.acceleration + (raw - self.acceleration) * alpha
        state = State(stamp, position, velocity)
        self.previous = state
        try:
            uncertainty = self.sync.estimate(now).uncertainty
        except ValueError:
            uncertainty = float("inf")
        valid = math.isfinite(uncertainty) and now - stamp <= self.config.max_message_age_s
        return Observation(state, self.acceleration, self.position_sigma, self.velocity_sigma,
                           uncertainty if math.isfinite(uncertainty) else 0.0, 0.0,
                           self.fix if self.fix_quality is None else self.fix_quality, valid)


class TimestampedLink:
    """Receive thread over a pymavlink connection that stamps each message on arrival.

    ``message._ccrp_received`` holds the executor-clock arrival time, so clock
    sync round trips are not lengthened by how often the consumer polls.
    Exposes ``recv_match(blocking=False)``, ``mav``, ``target_system``/``target_component``
    and ``latest`` (newest message per type) for other threads.
    """
    def __init__(self, connection, clock, max_inbox=5000, timeout_s=0.005):
        import collections
        import threading
        self.connection, self.clock, self.timeout_s = connection, clock, timeout_s
        self.mav = connection.mav
        self.lock = threading.Lock()
        self.inbox = collections.deque(maxlen=max_inbox)
        self.latest = {}
        self.closed = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    @property
    def target_system(self):return self.connection.target_system

    @property
    def target_component(self):return self.connection.target_component

    def _run(self):
        while not self.closed.is_set():
            message = self.connection.recv_match(blocking=True, timeout=self.timeout_s)
            if message is None:
                continue
            message._ccrp_received = self.clock()
            with self.lock:
                self.inbox.append(message)
                self.latest[message.get_type()] = message

    def recv_match(self, blocking=False, type=None, timeout=None):
        with self.lock:
            while self.inbox:
                message = self.inbox.popleft()
                if type is None or message.get_type() == type:
                    return message
        return None

    def clear(self):
        with self.lock:
            self.inbox.clear()

    def close(self):
        self.closed.set()
        self.thread.join(1)


class MavlinkReleaseActuator:
    """Send the release command; physical confirmation comes from ``switch``.

    ``switch(now) -> list[float]`` must report the instant the payload actually
    left (executor timeline). A COMMAND_ACK only proves the FC accepted the
    command, so it is logged but never treated as separation.
    """
    def __init__(self, connection, config=None, switch=None):
        self.connection = connection
        self.config = config or MavlinkConfig()
        self.switch = switch
        self.sent = []
        self.acks = []

    def command(self, reservation, now):
        cfg = self.config
        target = (self.connection.target_system, self.connection.target_component)
        if cfg.servo_channel is not None:
            self.connection.mav.command_long_send(*target, MAV_CMD_DO_SET_SERVO, 0,
                                                  cfg.servo_channel, cfg.servo_release_pwm, 0, 0, 0, 0, 0)
            kind = "servo"
        else:
            self.connection.mav.command_long_send(*target, MAV_CMD_DO_GRIPPER, 0,
                                                  cfg.gripper_instance, GRIPPER_ACTION_RELEASE, 0, 0, 0, 0, 0)
            kind = "gripper"
        self.sent.append({"time": now, "kind": kind, "version": reservation.version})

    def confirmations(self, now):
        return [] if self.switch is None else list(self.switch(now))
