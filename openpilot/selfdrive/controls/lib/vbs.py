"""VBS, Vehicle Brakes Smoothly: ease the brake as the car rolls to a stop, then hold.

Stock longcontrol, once the planner says should_stop, keeps the last brake request
(or walks it down to stopAccel) while the car is still rolling. The brake is then at
its strongest just as the wheels stop, so the car dips and rocks back.

While the car still rolls, ask for the plan's brake instead, never lighter than
ROLL_LIGHT, moving at a bounded jerk, so the car arrives at the stop on a light
brake. Once it stands, go to stopAccel as stock does, to hold. A plan that brakes
harder than URGENT, or a roll that does not end within MAX_ROLL_S, goes straight
back to the stock behaviour.

Trial on the Volkswagen MQB Evo long path, switched by param VBS (1 on, 0 stock stop).
Adapted from the "limo stop" in qmpilot's vf_limo_stop.py, written there for VinFast
(MIT, https://github.com/qmpilot-vn/openpilot).
"""

ROLL_V = 0.02         # [m/s] under this, or standstill, the car has stopped
ROLL_LIGHT = -0.2     # [m/s²] lightest brake asked while rolling, so it still stops
URGENT = -0.8         # [m/s²] a plan harder than this is followed as stock does
JERK = 1.0            # [m/s³] how fast the rolling brake may change
MAX_ROLL_S = 2.5      # [s] a stop still rolling after this falls back to stock
STOP_RATE = 1.0       # [m/s³] stock walk-down rate to stopAccel


class VehicleBrakesSmoothly:
  def __init__(self, dt: float):
    self.dt = dt
    self.reset()

  def reset(self):
    self.rolled = 0.0
    self.held = False

  def update(self, last_output: float, a_target: float, *, v_ego: float, standstill: bool, stop_accel: float) -> float:
    """Output for one frame of longcontrol's stopping state."""
    rolling = not standstill and v_ego > ROLL_V
    if not rolling:
      self.held = True
    else:
      self.rolled += self.dt

    if rolling and not self.held and self.rolled <= MAX_ROLL_S and a_target >= URGENT:
      target = min(a_target, ROLL_LIGHT)
      step = JERK * self.dt
      return float(min(max(target, last_output - step), last_output + step, 0.0))

    # stopped, urgent, or rolling too long: stock, keep or walk down to stopAccel
    output = last_output
    if output > stop_accel:
      output = max(min(output, 0.0) - STOP_RATE * self.dt, stop_accel)
    if a_target < URGENT:
      output = min(output, a_target)
    return float(output)
