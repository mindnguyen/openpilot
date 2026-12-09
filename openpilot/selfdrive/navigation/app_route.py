"""A route the driver picked on the HMI app, handed to navd through commaview.

The app previews up to three routes from OSRM (OpenStreetMap data) and draws them on an OpenStreetMap base map.
When the driver starts one, commaview writes it here before it sets NavDestination:

  /data/navd_app_route.json
  {"version": 1, "source": "osrm", "created": <unix s>, "destination": [lon, lat],
   "route": <one OSRM route object: distance, duration, legs[].steps[] with geometry (geojson), maneuver, name,
             intersections[0].lanes>}

navd takes it instead of asking its provider when it is new (the file changed since navd last looked), it goes to
the current NavDestination and the car is near it.  A route without the file, or one that does not match, comes
from the provider as before.  commaview removes the file for a destination set without a route and on clear.
"""
import json
import os
import time

import numpy as np

from openpilot.selfdrive.navigation import providers
from openpilot.selfdrive.navigation.route import along_path, local_meters

APP_ROUTE_PATH = os.environ.get("NAVD_APP_ROUTE", "/data/navd_app_route.json")
DEST_MATCH_M = 30.0     # the route's destination and NavDestination are the same place
START_MATCH_M = 150.0   # the car is at most this far from the route (it was planned from where the car was)
MAX_AGE_S = 12 * 3600   # an older file is a leftover


def stamp(path: str | None = None):
  """What identifies the file's current content, or None when there is none (commaview replaces the file by a
  rename, so the inode changes with every new route)."""
  try:
    st = os.stat(path or APP_ROUTE_PATH)
    return st.st_ino, st.st_mtime_ns, st.st_size
  except OSError:
    return None


def read(path: str | None = None) -> dict | None:
  try:
    with open(path or APP_ROUTE_PATH) as f:
      doc = json.load(f)
    return doc if isinstance(doc, dict) else None
  except (OSError, ValueError):
    return None


def destination_of(doc: dict | None):
  dest = (doc or {}).get("destination")
  if isinstance(dest, list) and len(dest) == 2 and all(isinstance(x, (int, float)) for x in dest):
    return (float(dest[0]), float(dest[1]))
  return None


def same_place(a, b) -> bool:
  return a is not None and b is not None and float(np.linalg.norm(local_meters(a, b))) <= DEST_MATCH_M


def steps_for(doc: dict | None, destination, position, now: float | None = None) -> tuple[list[dict] | None, str]:
  """(navd steps, "") when the app route fits this destination and car position, else (None, why not)."""
  if not doc:
    return None, "no app route"
  if doc.get("version") != 1 or not isinstance(doc.get("route"), dict):
    return None, "unknown format"
  now = time.time() if now is None else now  # noqa: TID251  commaview stamps the file with wall-clock time
  created = doc.get("created")
  if not isinstance(created, (int, float)) or now - created > MAX_AGE_S:  # (a clock set by GPS may jump back)
    return None, "too old"
  if not same_place(destination_of(doc), destination):
    return None, "another destination"
  steps = providers.osrm_route_steps(doc["route"])
  if not steps:
    return None, "empty route"
  if position is not None:
    path = np.concatenate([np.asarray(s["geometry"]["coordinates"], dtype=np.float64).reshape((-1, 2)) for s in steps])
    if len(path) < 2 or along_path(path, position)[1] > START_MATCH_M:
      return None, "car not on the route"
  return steps, ""
