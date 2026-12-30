import json
import os
import tempfile
import time
from types import SimpleNamespace

from openpilot.cereal import log
from openpilot.common.realtime import DT_MDL
from openpilot.common.test import OpenpilotTestCase
from openpilot.selfdrive.controls.lib.desire_helper import DesireHelper
from openpilot.sunnypilot.selfdrive.controls.lib.app_lane_change import SIGNAL_TIME

State = log.LaneChangeState
Direction = log.LaneChangeDirection


class TestAppLaneChange(OpenpilotTestCase):
  def setup_method(self):
    self.path = os.path.join(tempfile.mkdtemp(), "req")
    self.now = 1000.0
    self.new()

  def new(self, enabled=True, timer=3):
    if os.path.exists(self.path):
      os.remove(self.path)
    self.DH = DesireHelper()
    self.DH.app_lane_change.path = self.path
    self.DH.alc.update_params = lambda: None
    self.DH.alc.app_lane_change_enabled = enabled
    self.DH.alc.lane_change_set_timer = timer
    self.lat, self.prob, self.edge, self.sp_ok = True, 0.0, False, True
    self.cs = SimpleNamespace(vEgo=25.0, leftBlinker=False, rightBlinker=False, brakePressed=False, leftBlindspot=False,
                              rightBlindspot=False, steeringPressed=False, steeringTorque=0.0)
    self.lamp = True
    self.sp = SimpleNamespace(leftBlinkerLamp=False, rightBlinkerLamp=False)

  def request(self, rid=7, age=0.0, **kw):
    with open(self.path, "w") as f:
      json.dump({"id": rid, "dir": "left", "t": self.now - age, **kw}, f)
    self.mt = getattr(self, "mt", 1) + 1
    os.utime(self.path, ns=(self.mt, self.mt))

  def tick(self, secs=DT_MDL):
    real = time.monotonic
    try:
      for _ in range(max(1, round(secs / DT_MDL))):
        self.now += DT_MDL
        time.monotonic = lambda: self.now
        flashing = self.lamp and self.DH.lane_change_state != State.off
        self.sp.leftBlinkerLamp = flashing and self.now % 0.84 < 0.42
        self.DH.update(self.cs, self.lat, self.prob, self.edge, False, carstate_sp=self.sp if self.sp_ok else None)
    finally:
      time.monotonic = real

  def app(self):
    return self.DH.app_lane_change.state, self.DH.app_lane_change.reason

  def test_full_change(self):
    self.tick(1)
    self.request()
    self.tick()
    self.assertEqual((self.DH.lane_change_state, self.DH.lane_change_direction), (State.preLaneChange, Direction.left))
    self.tick(SIGNAL_TIME - 0.2)
    self.assertEqual((self.DH.lane_change_state, self.DH.desire), (State.preLaneChange, log.Desire.none))
    self.tick(0.3)
    self.assertEqual((self.DH.lane_change_state, self.DH.desire), (State.laneChangeStarting, log.Desire.laneChangeLeft))
    self.prob = 0.8
    self.tick(3)
    self.assertEqual(self.app(), ("changing", ""))
    self.prob = 0.0
    self.tick(0.1)
    self.assertEqual((self.DH.lane_change_state, self.DH.desire, self.app()), (State.off, log.Desire.none, ("done", "")))
    self.tick(20)  # one request is one lane change
    self.assertEqual(self.DH.lane_change_state, State.off)

  def test_refused_and_cancelled(self):
    def cs(**kw):
      return lambda: self.cs.__dict__.update(kw)
    cases = {
      "blindspot": cs(leftBlindspot=True), "brake": cs(brakePressed=True), "stalk": cs(rightBlinker=True), "too_slow": cs(vEgo=12.0),
      "steering": cs(steeringPressed=True, steeringTorque=-100.0),
      "road_edge": lambda: setattr(self, "edge", True), "not_steering": lambda: setattr(self, "lat", False),
      "no_data": lambda: setattr(self, "sp_ok", False),
    }
    for reason, fault in cases.items():
      with self.subTest(reason=reason, when="before"):
        self.new()
        self.tick(1)
        fault()
        self.tick(1.2)
        self.request()
        self.tick()
        # the stalk has a lane change of its own under way: the request is not even considered
        self.assertEqual(self.app(), ("idle", "") if reason == "stalk" else ("cancelled", reason))
      with self.subTest(reason=reason, when="signaling"):
        self.new()
        self.tick(1)
        self.request()
        self.tick(1.5)
        self.assertEqual(self.app()[0], "signaling")
        fault()
        self.tick(1.2)
        self.assertEqual(self.app(), ("cancelled", reason))
        if reason != "stalk":  # test_stalk_takes_over
          self.assertEqual((self.DH.lane_change_state, self.DH.lane_change_direction), (State.off, Direction.none))
          self.assertEqual(self.DH.desire, log.Desire.none)

  def test_no_lamp(self):
    self.lamp = False
    self.request()
    self.tick(SIGNAL_TIME + 1)
    self.assertEqual((self.app(), self.DH.lane_change_state), (("cancelled", "no_lamp"), State.off))

  def test_driver_cancel(self):
    self.request()
    self.tick(1)
    self.request(rid=8, cancel=True)  # someone else's cancel
    self.tick(0.2)
    self.assertEqual(self.app()[0], "signaling")
    self.request(cancel=True)
    self.tick()
    self.assertEqual((self.app(), self.DH.lane_change_state), (("cancelled", "driver_cancel"), State.off))

  def test_ignored_requests(self):
    for name, kw in {"old": {"age": 1.5}, "future": {"age": -5.0}, "right": {"dir": "right"}, "cancel only": {"cancel": True}}.items():
      with self.subTest(name):
        self.new()
        self.request(**kw)
        self.tick(4)
        self.assertEqual((self.app()[0], self.DH.lane_change_state), ("idle", State.off))
    for text in ("", "{", "[]", "null", '{"id": 1}', '{"id": "x", "dir": "left", "t": 1}'):
      with self.subTest(text):
        self.new()
        self.request()
        with open(self.path, "w") as f:
          f.write(text)
        self.tick(4)
        self.assertEqual(self.app()[0], "idle")

  def test_off(self):
    self.new(enabled=False)
    self.request()
    self.tick(4)
    self.assertEqual((self.app()[0], self.DH.lane_change_state), ("idle", State.off))
    self.new(timer=-1)
    self.request()
    self.tick(4)
    self.assertEqual((self.app(), self.DH.lane_change_state), (("cancelled", "lane_change_off"), State.off))

  def test_stalk_takes_over(self):
    self.request()
    self.tick(1)
    self.cs.leftBlinker = True
    self.tick()
    self.assertEqual((self.app(), self.DH.lane_change_state), (("cancelled", "stalk"), State.preLaneChange))
    self.tick(1.2)
    self.assertEqual(self.DH.lane_change_state, State.laneChangeStarting)
