#!/usr/bin/env python3
import os

import numpy as np
import requests

import openpilot.cereal.messaging as messaging
from openpilot.common.api import API_HOST, Api
from openpilot.common.params import Params
from openpilot.common.realtime import Ratekeeper
from openpilot.common.swaglog import cloudlog
from openpilot.selfdrive.navigation.helpers import latest_gps_source
from openpilot.selfdrive.navigation.route import along_path, local_meters
from openpilot.selfdrive.navigation import app_route, providers

REROUTE_DISTANCE = 25
MANEUVER_TRANSITION_THRESHOLD = 10
REROUTE_COUNTER_MIN = 3
ROUTE_RESEND_PERIOD = 10  # updates (seconds); a restarted mapsd gets the route within this
RECOMPUTE_HOLD = 10  # updates (seconds) between route requests
STATIONARY_SPEED = 1.0  # m/s: parked off the route, do not reroute (every request costs provider quota)


def set_banner(instruction, banners, distance_to_maneuver):
  """Fill the banner fields from the banner to show now: the last one still ahead of the ego, else the first."""
  if not banners:
    return
  banner = next((b for b in reversed(banners) if distance_to_maneuver < b['distanceAlongGeometry']), banners[0])
  instruction.showFull = distance_to_maneuver < banner['distanceAlongGeometry']
  primary = banner['primary']
  instruction.maneuverPrimaryText = primary.get('text') or ''
  instruction.maneuverType = primary.get('type') or ''
  instruction.maneuverModifier = primary.get('modifier') or ''
  if banner.get('secondary') is not None:
    instruction.maneuverSecondaryText = banner['secondary'].get('text') or ''
  # lane guidance (Mapbox "lane" components; VietMap uses the same dialect)
  lanes = providers.banner_lanes(banner)
  lane_list = instruction.init('lanes', len(lanes))
  for i, ln in enumerate(lanes):
    lane_list[i].directions = ln['directions']
    lane_list[i].active = ln['active']
    lane_list[i].activeDirection = ln['activeDirection']


class RouteEngine:
  def __init__(self, sm, pm, params=None):
    self.sm = sm
    self.pm = pm
    self.params = params if params is not None else Params()

    self.last_position = None  # (longitude, latitude)
    self.last_bearing = None
    self.last_speed = 0.0

    self.nav_destination = None
    self.step_idx = None
    self.route = None
    self.route_geometry = None  # an (n, 2) array of (longitude, latitude) per step

    self.recompute_hold = 0
    self.reroute_counter = 0

    self.route_source = None  # the provider of the current route, "app" for the one picked on the HMI app
    self.app_route_stamp = None  # the app route file navd last took or refused (app_route.stamp())
    self.app_route_peek = (None, None)  # (stamp, destination) of the file as last read, so it is read once

    self.mapbox_token = os.environ.get("MAPBOX_TOKEN")
    self.provider_cfg = providers.load_config()
    self.provider = providers.provider_name(self.provider_cfg, self.mapbox_token)
    self.api = Api(self.params.get("DongleId")) if self.provider == "comma" else None
    self.comma_host = API_HOST.rstrip('/') + '/v1/nav'
    cloudlog.warning(f"navd route provider: {self.provider}")

  def update(self):
    self.sm.update(0)

    source = latest_gps_source(self.sm)
    if source is not None:
      gps = self.sm[source]
      self.last_position, self.last_bearing = (gps.longitude, gps.latitude), gps.bearingDeg
      self.last_speed = float(gps.speed)
    route = self.route
    try:
      self.recompute_route(gps_ok=source is not None)
      self.send_instruction()
    except Exception:
      cloudlog.exception("navd.failed_to_compute")
    # mapsd dedupes repeats, so a periodic resend is how a restarted mapsd gets the route
    if self.route is not route or self.sm.frame % ROUTE_RESEND_PERIOD == 0:
      self.send_route()

  def recompute_route(self, gps_ok: bool):
    if self.last_position is None:
      return

    destination = self.params.get("NavDestination")
    if destination is None:
      self.clear_route()
      self.recompute_hold = 0
      return
    new_destination = (destination['longitude'], destination['latitude'])
    # a route picked on the app that navd has not looked at yet: take it now, also for the same destination
    app_new = self.app_route_pending(new_destination)

    # Don't recompute when GPS drifts in tunnels
    if not gps_ok and self.step_idx is not None:
      return
    # Parked away from the route (driveway, car park) with the same destination: rerouting every 10 s only burns
    # provider requests (HERE: 3 reroutes in 20 s while parked, 01/11/2026); the first move triggers it anyway
    if self.step_idx is not None and new_destination == self.nav_destination and self.last_speed < STATIONARY_SPEED and not app_new:
      return

    self.recompute_hold -= 1
    if (self.should_recompute() or new_destination != self.nav_destination or app_new) and (self.recompute_hold <= 0 or app_new):
      self.recompute_hold = RECOMPUTE_HOLD
      self.calculate_route(new_destination)
      self.reroute_counter = 0

  def app_route_pending(self, destination) -> bool:
    """A new app route file for this destination (commaview writes the file, then NavDestination: until the
    destination follows, the file waits)."""
    current = app_route.stamp()
    if current is None or current == self.app_route_stamp:
      return False
    if self.app_route_peek[0] != current:
      self.app_route_peek = (current, app_route.destination_of(app_route.read()))
    return app_route.same_place(self.app_route_peek[1], destination)

  def calculate_route(self, destination):
    assert self.last_position is not None
    cloudlog.warning(f"Calculating route {self.last_position} -> {destination}")
    same_destination = destination == self.nav_destination
    self.nav_destination = destination

    # the route the driver picked on the app, once per file: a reroute off it is computed again below
    current = app_route.stamp()
    if current is not None and current != self.app_route_stamp and self.app_route_pending(destination):
      self.app_route_stamp = current
      steps, why = app_route.steps_for(app_route.read(), destination, self.last_position)
      if steps:
        self.set_route(steps, "app")
        return
      cloudlog.warning(f"navd app route not used: {why}")

    lang = self.params.get('LanguageSetting')
    if lang is not None:
      lang = lang.replace('main_', '')

    # the provider config file can change while driving (key added, provider switched)
    self.provider_cfg = providers.load_config()
    self.provider = providers.provider_name(self.provider_cfg, self.mapbox_token)
    provider = self.provider
    # off the route the app picked (OpenStreetMap): reroute on OpenStreetMap too, so the new route still lies on
    # the roads of the app's map ("app_reroute": "provider" in the config uses the configured provider instead)
    if same_destination and self.route_source in ("app", "osrm") and self.provider_cfg.get("app_reroute", "osrm") == "osrm":
      provider = "osrm"
    comma_token = None
    if provider == "comma":
      if self.api is None:
        self.api = Api(self.params.get("DongleId"))
      comma_token = self.api.get_token()

    url, params = providers.build_request(self.provider_cfg, provider, self.last_position, destination,
                                          self.last_bearing, lang, comma_token=comma_token,
                                          mapbox_env_token=self.mapbox_token, comma_host=self.comma_host)
    try:
      resp = requests.get(url, params=params, timeout=10)
      if resp.status_code != 200:
        cloudlog.event("API request failed", status_code=resp.status_code, text=resp.text[:500], provider=provider, error=True)
      resp.raise_for_status()

      r = resp.json()
      steps = providers.route_steps(provider, r, near=self.last_position)
      if steps:
        self.set_route(steps, provider)
      else:
        cloudlog.warning(f"Got empty route response from {provider}: {str(r)[:200]}")
        self.clear_route()

    except (requests.exceptions.RequestException, ValueError, KeyError, TypeError):
      cloudlog.exception(f"failed to get route from {provider}")
      self.clear_route()

  def set_route(self, steps, source):
    self.route = steps
    self.route_geometry = [np.array(step['geometry']['coordinates'], dtype=np.float64).reshape((-1, 2)) for step in self.route]
    self.step_idx = 0
    self.route_source = source
    cloudlog.warning(f"navd route from {source}: {len(steps)} steps, {sum(s['distance'] for s in steps) / 1000:.1f} km")

  def send_instruction(self):
    msg = messaging.new_message('navInstruction', valid=True)

    if self.step_idx is None:
      msg.valid = False
      self.pm.send('navInstruction', msg)
      return

    assert self.route is not None and self.route_geometry is not None and self.last_position is not None
    step = self.route[self.step_idx]
    along_geometry, _ = along_path(self.route_geometry[self.step_idx], self.last_position)
    distance_to_maneuver_along_geometry = step['distance'] - along_geometry

    # Banner instructions are for the following maneuver step, don't use empty last step
    banner_step = step
    if not len(banner_step['bannerInstructions']) and self.step_idx == len(self.route) - 1:
      banner_step = self.route[max(self.step_idx - 1, 0)]

    # Current instruction
    msg.navInstruction.maneuverDistance = distance_to_maneuver_along_geometry
    msg.navInstruction.speedLimit = providers.limit_at(step, along_geometry)  # HERE spans; 0 for other providers
    set_banner(msg.navInstruction, banner_step['bannerInstructions'], distance_to_maneuver_along_geometry)

    # Total remaining distance and time: the rest of this step, then every step after it
    remaining = 1.0 - along_geometry / max(step['distance'], 1)
    future = self.route[self.step_idx + 1:]
    msg.navInstruction.distanceRemaining = step['distance'] * remaining + sum(s['distance'] for s in future)
    msg.navInstruction.timeRemaining = step['duration'] * remaining + sum(s['duration'] for s in future)

    self.pm.send('navInstruction', msg)

    # Transition to next route segment
    if distance_to_maneuver_along_geometry < -MANEUVER_TRANSITION_THRESHOLD:
      if self.step_idx + 1 < len(self.route):
        self.step_idx += 1
        self.recompute_hold = 0
      else:
        cloudlog.warning("Destination reached")

        # Clear route if driving away from destination
        if np.linalg.norm(local_meters(self.last_position, self.nav_destination)) > REROUTE_DISTANCE:
          self.params.remove("NavDestination")
          self.clear_route()

  def send_route(self):
    coords = np.concatenate(self.route_geometry) if self.route_geometry is not None else np.empty((0, 2))
    msg = messaging.new_message('navRoute', valid=True)
    msg.navRoute.coordinates = [{'longitude': lon, 'latitude': lat} for lon, lat in coords.tolist()]
    self.pm.send('navRoute', msg)

  def clear_route(self):
    self.route = None
    self.route_geometry = None
    self.step_idx = None
    self.nav_destination = None
    self.route_source = None

  def should_recompute(self):
    if self.step_idx is None:
      return True

    assert self.route is not None and self.route_geometry is not None and self.last_position is not None
    # Don't recompute in last segment, assume destination is reached
    if self.step_idx == len(self.route) - 1:
      return False

    # TODO: Check for going wrong way in segment
    if along_path(self.route_geometry[self.step_idx], self.last_position)[1] > REROUTE_DISTANCE:
      self.reroute_counter += 1
    else:
      self.reroute_counter = 0
    return self.reroute_counter > REROUTE_COUNTER_MIN


def main():
  pm = messaging.PubMaster(['navInstruction', 'navRoute'])
  sm = messaging.SubMaster(['gpsLocation', 'gpsLocationExternal'])

  rk = Ratekeeper(1.0)
  route_engine = RouteEngine(sm, pm)
  while True:
    route_engine.update()
    rk.keep_time()


if __name__ == "__main__":
  main()
