"""
Left lane change confirmed on the Android app (param AppLaneChange, off by default).

commaview suggests an overtake, the driver taps OK in the app and commaview writes one request to REQUEST_PATH:

  {"id": 123456, "dir": "left", "t": <time.monotonic()>}          start
  {"id": 123456, "dir": "left", "t": <...>, "cancel": true}       the driver tapped cancel

The tap is only a request.  Every condition is checked here, on the car's own signals, from the tap until the car starts to
move, because the request comes over Wi-Fi: a clear blind spot, no driver input against it, and the turn signal really
flashing for SIGNAL_TIME first.  Anything else cancels.
"""
import json
import os
import time

from openpilot.common.constants import CV

REQUEST_PATH = "/dev/shm/params/LaneChangeRequest"
REQUEST_MAX_AGE = 1.0  # s, a request is acted on at once or never
SIGNAL_TIME = 3.0      # s the lamps flash before the car starts to move
LAMP_TIMEOUT = 1.5     # s without seeing a lamp lit (one flash cycle is 0.84 s)
MIN_SPEED = 60 * CV.KPH_TO_MS


class AppLaneChange:
  def __init__(self, path: str = REQUEST_PATH):
    self.path = path
    self.enabled = False
    self.id = 0
    self.state = "idle"  # idle, signaling, changing, done, cancelled
    self.reason = ""
    self._mtime = None
    self._t_start = 0.0
    self._t_lamp = 0.0

  @property
  def signaling(self) -> bool:
    return self.state == "signaling"

  def _read(self, now: float):
    """The request, once, if it was written less than REQUEST_MAX_AGE ago."""
    try:
      mtime = os.stat(self.path).st_mtime_ns
      if mtime == self._mtime:
        return None
      self._mtime = mtime
      with open(self.path) as f:
        rec = json.load(f)
      if rec["dir"] != "left" or not 0.0 <= now - float(rec["t"]) <= REQUEST_MAX_AGE:
        return None
      return int(rec["id"]), rec.get("cancel") is True
    except (OSError, ValueError, KeyError, TypeError):
      return None

  def _blocked(self, cs, cs_sp, lateral_active, left_edge, lane_change_off) -> str:
    if not lateral_active:
      return "not_steering"
    if lane_change_off:
      return "lane_change_off"
    if cs_sp is None:
      return "no_data"
    if cs.vEgo < MIN_SPEED:
      return "too_slow"
    if cs.leftBlinker or cs.rightBlinker:
      return "stalk"
    if cs.brakePressed:
      return "brake"
    if cs.leftBlindspot:
      return "blindspot"
    if left_edge:
      return "road_edge"
    if cs.steeringPressed and cs.steeringTorque < 0:
      return "steering"
    return ""

  def update(self, cs, cs_sp, lateral_active: bool, left_edge: bool, lane_change_off: bool, busy: bool, now: float | None = None) -> bool:
    """Runs at model rate.  True on the one tick the lane change may start.  busy: another lane change is under way."""
    now = time.monotonic() if now is None else now
    req = self._read(now)

    if not self.enabled:
      if self.signaling:
        self._end("cancelled", "disabled")
      return False

    reason = self._blocked(cs, cs_sp, lateral_active, left_edge, lane_change_off)

    if self.signaling:
      if req == (self.id, True):
        reason = reason or "driver_cancel"
      if cs_sp is not None and cs_sp.leftBlinkerLamp:
        self._t_lamp = now
      if not reason and now - self._t_lamp > LAMP_TIMEOUT:
        reason = "no_lamp"
      if reason:
        self._end("cancelled", reason)
      elif now - self._t_start >= SIGNAL_TIME:
        self.state = "changing"
        return True
    elif req and not req[1] and req[0] != self.id and not busy:
      self.id = req[0]
      if reason:
        self._end("cancelled", reason)
      else:
        self.state, self.reason = "signaling", ""
        self._t_start = self._t_lamp = now
    return False

  def finished(self, lateral_active: bool) -> None:
    """The lane change state machine is back to off."""
    if self.state == "changing":
      self._end(*(("done", "") if lateral_active else ("cancelled", "not_steering")))

  def _end(self, state: str, reason: str) -> None:
    self.state, self.reason = state, reason
