import json
import os
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from openpilot.selfdrive.navigation import app_route as A
from openpilot.selfdrive.navigation import providers as P
from openpilot.selfdrive.navigation.navd import REROUTE_COUNTER_MIN, RouteEngine

M = 1 / 111319.49  # about a meter of latitude, in degrees


def _step(mtype, modifier, name, coords, distance, lanes=None, exit_no=None):
  mv = {"type": mtype, "modifier": modifier, "location": coords[0]}
  if exit_no is not None:
    mv["exit"] = exit_no
  inter = [{"location": coords[0], "lanes": lanes}] if lanes else [{"location": coords[0]}]
  return {"distance": distance, "duration": distance / 10, "name": name, "maneuver": mv,
          "geometry": {"type": "LineString", "coordinates": coords}, "intersections": inter}


def _route():
  # north 300 m on A (a road name change half way), then right onto B for 200 m, then arrive
  lon, lat = 106.68, 10.80
  a1 = [[lon, lat], [lon, lat + 150 * M]]
  a2 = [[lon, lat + 150 * M], [lon, lat + 300 * M]]
  b = [[lon, lat + 300 * M], [lon + 200 * M, lat + 300 * M]]
  lanes = [{"valid": False, "indications": ["left"]}, {"valid": True, "indications": ["straight", "right"]}]
  steps = [
    _step("depart", "", "Lê Quang Định", a1, 150.0),
    _step("new name", "straight", "Nguyễn Văn Nghi", a2, 150.0),
    _step("turn", "right", "Phan Đăng Lưu", b, 200.0, lanes=lanes),
    _step("arrive", "", "Phan Đăng Lưu", [b[-1], b[-1]], 0.0),
  ]
  return {"distance": 500.0, "duration": 50.0, "legs": [{"steps": steps}]}


def test_osrm_steps_merge_passive_and_banner():
  steps = P.osrm_route_steps({"routes": [_route()]})
  assert [s["maneuver"]["type"] for s in steps] == ["depart", "turn", "arrive"]
  first = steps[0]
  assert first["distance"] == 300.0 and len(first["geometry"]["coordinates"]) == 3  # the shared point once
  banner = first["bannerInstructions"][0]
  assert banner["primary"] == {"text": "Phan Đăng Lưu", "type": "turn", "modifier": "right"}
  assert banner["secondary"]["text"] == "Rẽ phải vào Phan Đăng Lưu"
  assert banner["distanceAlongGeometry"] == 300.0
  lanes = P.banner_lanes(banner)
  assert lanes == [{"directions": ["left"], "active": False, "activeDirection": "none"},
                   {"directions": ["straight", "right"], "active": True, "activeDirection": "right"}]
  # consecutive steps share their boundary point: the maneuver points navRoute consumers look for
  assert steps[0]["geometry"]["coordinates"][-1] == steps[1]["geometry"]["coordinates"][0]
  assert steps[-1]["bannerInstructions"] == []


def test_osrm_steps_accept_a_bare_route():
  assert len(P.osrm_route_steps(_route())) == 3
  assert P.osrm_route_steps({"code": "NoRoute", "routes": []}) == []
  assert P.route_steps("osrm", {"routes": [_route()]})[1]["name"] == "Phan Đăng Lưu"


def test_vi_instruction():
  assert P.vi_instruction("turn", "left", "Lê Lợi") == "Rẽ trái vào Lê Lợi"
  assert P.vi_instruction("turn", "slight right") == "Chếch phải"
  assert P.vi_instruction("turn", "uturn") == "Quay đầu"
  assert P.vi_instruction("roundabout", "right", "", 2) == "Vào vòng xuyến, ra lối thứ 2"
  assert P.vi_instruction("fork", "slight left") == "Đi theo nhánh trái"
  assert P.vi_instruction("arrive", "right", "X") == "Đến nơi, bên phải"


def test_osrm_request_and_provider_name():
  url, q = P.build_request({}, "osrm", (106.70, 10.77), (106.72, 10.80), 90.0, "vi")
  assert url == P.OSRM_HOST + "/route/v1/driving/106.700000,10.770000;106.720000,10.800000"
  assert q["steps"] == "true" and q["geometries"] == "geojson" and q["overview"] == "full" and q["bearings"] == "90,45;"
  assert P.provider_name({"provider": "osrm"}, None) == "osrm"


def _doc(route=None, dest=None, created=None):
  r = route or _route()
  last = r["legs"][0]["steps"][-1]["geometry"]["coordinates"][-1]
  return {"version": 1, "source": "osrm", "created": time.time() if created is None else created,  # noqa: TID251
          "destination": dest or list(last), "route": r}


def test_app_route_matches_destination_and_car():
  doc = _doc()
  dest = tuple(doc["destination"])
  start = tuple(doc["route"]["legs"][0]["steps"][0]["geometry"]["coordinates"][0])
  steps, why = A.steps_for(doc, dest, start)
  assert why == "" and steps is not None and len(steps) == 3
  # 20 m from the destination is the same place, 100 m is not
  assert A.steps_for(doc, (dest[0], dest[1] + 20 * M), start)[0] is not None
  assert A.steps_for(doc, (dest[0], dest[1] + 100 * M), start) == (None, "another destination")
  # the car 400 m away from the route: the route was planned somewhere else
  assert A.steps_for(doc, dest, (start[0] - 400 * M, start[1])) == (None, "car not on the route")
  old = time.time() - 13 * 3600  # noqa: TID251
  assert A.steps_for(_doc(created=old), dest, start) == (None, "too old")
  assert A.steps_for({"version": 2, "route": {}}, dest, start) == (None, "unknown format")
  assert A.steps_for(None, dest, start) == (None, "no app route")


def test_app_route_file(tmp_path):
  path = str(tmp_path / "navd_app_route.json")
  assert A.stamp(path) is None and A.read(path) is None
  with open(path, "w") as f:
    json.dump(_doc(), f)
  s1 = A.stamp(path)
  assert s1 is not None and A.destination_of(A.read(path)) is not None
  os.utime(path, ns=(s1[0] + 1_000_000, s1[0] + 1_000_000))
  assert A.stamp(path) != s1


START = (106.68, 10.80)
DEST = (106.68 + 200 * M, 10.80 + 300 * M)  # where _route() ends


def osrm_response(route):
  response = MagicMock(status_code=200)
  response.json.return_value = {"code": "Ok", "routes": [route]}
  return response


class TestNavdAppRoute(unittest.TestCase):
  def setUp(self):
    self.tmp = tempfile.TemporaryDirectory()
    self.path = os.path.join(self.tmp.name, "navd_app_route.json")
    patcher = patch.object(A, "APP_ROUTE_PATH", self.path)
    patcher.start()
    self.addCleanup(patcher.stop)
    self.addCleanup(self.tmp.cleanup)

    self.values = {"NavDestination": {"longitude": DEST[0], "latitude": DEST[1]}, "LanguageSetting": "main_vi"}
    params = MagicMock()
    params.get.side_effect = self.values.get
    params.remove.side_effect = lambda key: self.values.pop(key, None)
    self.sm = MagicMock()
    self.sm.valid = dict.fromkeys(("gpsLocation", "gpsLocationExternal"), True)
    self.sm.logMonoTime = dict.fromkeys(self.sm.valid, time.monotonic_ns())
    self.sm.recv_time = dict.fromkeys(self.sm.valid, time.monotonic())
    self.sm.__getitem__.return_value = SimpleNamespace(hasFix=True, longitude=START[0], latitude=START[1], bearingDeg=0, speed=0.0)
    with patch("openpilot.selfdrive.navigation.providers.load_config", return_value={"provider": "here", "here_apikey": "k"}):
      self.engine = RouteEngine(self.sm, MagicMock(), params=params)
    self.engine.last_position, self.engine.last_bearing = START, 0.0
    cfg = patch("openpilot.selfdrive.navigation.providers.load_config", return_value={"provider": "here", "here_apikey": "k"})
    cfg.start()
    self.addCleanup(cfg.stop)

  def write_app_route(self, route=None, destination=DEST):
    tmp = self.path + ".tmp"
    with open(tmp, "w") as f:
      json.dump({"version": 1, "source": "osrm", "created": time.time(), "destination": list(destination),  # noqa: TID251
                 "route": route or _route()}, f)
    os.replace(tmp, self.path)

  def test_app_route_replaces_the_provider(self):
    self.write_app_route()
    with patch("requests.get") as get:
      self.engine.recompute_route(gps_ok=True)
      get.assert_not_called()
    self.assertEqual(self.engine.route_source, "app")
    route = self.engine.route
    assert route is not None
    self.assertEqual([s["maneuver"]["type"] for s in route], ["depart", "turn", "arrive"])
    self.engine.send_instruction()
    self.assertEqual(self.engine.step_idx, 0)
    # the next seconds: nothing new to do, nothing asked of the provider
    with patch("requests.get") as get:
      for _ in range(15):
        self.engine.recompute_route(gps_ok=True)
      get.assert_not_called()

  def test_file_waits_for_its_destination(self):
    self.values["NavDestination"] = {"longitude": START[0] + 0.01, "latitude": START[1]}
    self.write_app_route()  # commaview writes the file, then NavDestination: navd may look in between
    with patch("requests.get") as get:
      get.return_value.status_code = 500
      get.return_value.raise_for_status.side_effect = __import__("requests").HTTPError("x")
      self.engine.recompute_route(gps_ok=True)
      self.assertEqual(get.call_count, 1)  # the old destination still goes to the provider
    self.values["NavDestination"] = {"longitude": DEST[0], "latitude": DEST[1]}
    with patch("requests.get") as get:
      self.engine.recompute_route(gps_ok=True)
      get.assert_not_called()
    self.assertEqual(self.engine.route_source, "app")

  def test_new_route_for_the_same_destination_while_parked(self):
    self.write_app_route()
    self.engine.recompute_route(gps_ok=True)
    first = self.engine.route
    other = _route()
    other["legs"][0]["steps"][2]["name"] = "Hoàng Văn Thụ"
    self.write_app_route(other)
    with patch("requests.get") as get:
      self.engine.recompute_route(gps_ok=True)  # recompute_hold and the stationary rule do not hold it back
      get.assert_not_called()
    self.assertIsNot(self.engine.route, first)
    route = self.engine.route
    assert route is not None
    self.assertEqual(route[1]["name"], "Hoàng Văn Thụ")

  def test_reroute_off_the_app_route_goes_to_osrm(self):
    self.write_app_route()
    self.engine.recompute_route(gps_ok=True)
    self.engine.last_position = (START[0] - 100 * M, START[1] + 50 * M)  # 100 m west of the road, moving
    self.engine.last_speed = 8.0
    self.engine.recompute_hold = 0
    with patch("requests.get", return_value=osrm_response(_route())) as get:
      for _ in range(REROUTE_COUNTER_MIN + 1):
        self.engine.recompute_route(gps_ok=True)
      self.assertEqual(get.call_count, 1)
    self.assertTrue(get.call_args.args[0].startswith("https://router.project-osrm.org/route/v1/driving/"))
    self.assertEqual(self.engine.route_source, "osrm")

  def test_app_route_from_elsewhere_is_refused_once(self):
    self.engine.last_position = (START[0] - 0.01, START[1])  # 1 km from where the route starts
    self.write_app_route()
    with patch("requests.get") as get:
      get.return_value.raise_for_status.side_effect = __import__("requests").HTTPError("x")
      self.engine.recompute_route(gps_ok=True)
      self.assertEqual(get.call_count, 1)
      self.assertTrue(get.call_args.args[0].startswith("https://router.hereapi.com"))  # the configured provider
    self.assertIsNone(self.engine.route_source)
    with patch.object(A, "read", wraps=A.read) as read:
      for _ in range(5):
        self.engine.app_route_pending((DEST[0], DEST[1]))
      read.assert_not_called()  # a refused file is not read again every second


if __name__ == "__main__":
  unittest.main()
