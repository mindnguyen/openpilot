"""Set speed in dash units: with openpilot longitudinal the planner gets the set speed converted to real speed."""
from openpilot.cereal import custom
from opendbc.car.structs import car, CarStateIC
from openpilot.common.constants import CV
from openpilot.selfdrive.car.cruise import VCruiseHelper, V_CRUISE_INITIAL, V_CRUISE_UNSET, CLUSTER_RATIO_MIN

ButtonEvent = car.CarState.ButtonEvent
ButtonType = car.CarState.ButtonEvent.Type
DASH = 1.047  # Teramont X: dash speed / real speed


def near(a, b, tol=1e-6):
  return abs(a - b) <= tol


def make(pcm_cruise=False, pcm_cruise_speed=True):
  helper = VCruiseHelper(car.CarParams(pcmCruise=pcm_cruise), custom.CarParamsSP(pcmCruiseSpeed=pcm_cruise_speed))
  for _ in range(2):
    helper.update_v_cruise(car.CarState(cruiseState={"available": False}), CarStateIC(), enabled=False, is_metric=True)
  return helper


def state(real_kph, dash=DASH, a_ego=0.0, **kw):
  v = real_kph * CV.KPH_TO_MS
  return car.CarState(vEgo=v, vEgoCluster=v * dash, aEgo=a_ego, cruiseState={"available": True}, **kw)


def drive(helper, real_kph, seconds, enabled=True, dash=DASH, a_ego=0.0):
  for _ in range(int(seconds * 100)):
    helper.update_v_cruise(state(real_kph, dash, a_ego), CarStateIC(), enabled=enabled, is_metric=True)


def press(helper, btn, real_kph, **kw):
  for pressed in (True, False):
    CS = state(real_kph, **kw)
    CS.buttonEvents = [ButtonEvent(type=btn, pressed=pressed)]
    helper.update_v_cruise(CS, CarStateIC(), enabled=True, is_metric=True)


class TestSetSpeedInDashUnits:
  def test_ratio_is_learned_while_driving(self):
    h = make()
    assert h.cluster_ratio == 1.0
    drive(h, 60, 1, enabled=False)
    assert near(h.cluster_ratio, 1 / DASH, 1e-3)

  def test_set_92_holds_dash_92(self):
    h = make()
    drive(h, 80, 2, enabled=False)
    h.initialize_v_cruise(state(80), V_CRUISE_INITIAL)
    assert h.v_cruise_kph == round(80 * DASH)          # Set takes the number the driver sees
    while h.v_cruise_kph < 92:
      press(h, ButtonType.accelCruise, 80)
    assert h.v_cruise_kph == 92
    assert h.v_cruise_cluster_kph == 92                 # shown on the comma and on the dash
    assert near(h.v_cruise_real_kph, 92 / DASH, 0.1)   # 87.9 real = 92 on the dash
    assert near(h.v_cruise_real_kph * DASH, 92, 0.1)

  def test_set_at_current_speed_does_not_change_speed(self):
    h = make()
    drive(h, 91.9, 2, enabled=False)                    # dash shows 96.2
    h.initialize_v_cruise(state(91.9), V_CRUISE_INITIAL)
    assert h.v_cruise_kph == 96
    assert near(h.v_cruise_real_kph, 91.9, 0.3)

  def test_no_dash_offset_no_change(self):
    h = make()
    drive(h, 80, 2, enabled=False, dash=1.0)
    h.initialize_v_cruise(state(80, dash=1.0), V_CRUISE_INITIAL)
    assert h.cluster_ratio == 1.0
    assert h.v_cruise_real_kph == h.v_cruise_kph == 80

  def test_car_without_dash_speed(self):
    h = make()
    for _ in range(200):
      CS = car.CarState(vEgo=80 * CV.KPH_TO_MS, cruiseState={"available": True})   # vEgoCluster = 0
      h.update_v_cruise(CS, CarStateIC(), enabled=False, is_metric=True)
    h.initialize_v_cruise(car.CarState(vEgo=80 * CV.KPH_TO_MS), V_CRUISE_INITIAL)
    assert h.cluster_ratio == 1.0
    assert h.v_cruise_real_kph == h.v_cruise_kph == 80

  def test_real_target_is_never_raised_and_drop_is_limited(self):
    h = make()
    drive(h, 80, 2, enabled=False, dash=0.9)            # dash reading low: ignored
    assert h.cluster_ratio == 1.0
    h = make()
    drive(h, 80, 2, enabled=False, dash=1.5)            # broken dash value: at most 10% lower
    assert h.cluster_ratio == CLUSTER_RATIO_MIN

  def test_not_learned_at_low_speed_or_while_accelerating(self):
    h = make()
    drive(h, 20, 2, enabled=False)
    assert h.cluster_ratio == 1.0
    drive(h, 80, 2, enabled=False, a_ego=1.0)
    assert h.cluster_ratio == 1.0

  def test_unset_is_passed_through(self):
    h = make()
    drive(h, 80, 2, enabled=False)
    assert h.v_cruise_kph == V_CRUISE_UNSET or h.v_cruise_real_kph == h.v_cruise_kph * h.cluster_ratio
    h.v_cruise_kph = V_CRUISE_UNSET
    assert h.v_cruise_real_kph == V_CRUISE_UNSET
    h.v_cruise_kph = -1
    assert h.v_cruise_real_kph == -1

  def test_pcm_cruise_untouched(self):
    h = make(pcm_cruise=True)
    for _ in range(200):
      CS = state(80)
      CS.cruiseState.speed = 25.0
      CS.cruiseState.speedCluster = 26.0
      h.update_v_cruise(CS, CarStateIC(), enabled=True, is_metric=True)
    assert near(h.v_cruise_real_kph, 25.0 * CV.MS_TO_KPH)
    assert near(h.v_cruise_cluster_kph, 26.0 * CV.MS_TO_KPH)

  def test_gas_override_set_uses_dash_speed(self):
    h = make()
    drive(h, 60, 2, enabled=False)
    h.initialize_v_cruise(state(60), V_CRUISE_INITIAL)   # 63 on the dash
    drive(h, 60, 0.1)
    press(h, ButtonType.decelCruise, 100, gasPressed=True)   # driver at 104.7 on the dash presses Set-
    assert near(h.v_cruise_kph, 100 * DASH, 0.1)
