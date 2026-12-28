"""
Jetlink on this fork: the adapter jetlink runs over, and the hooks manager,
modeld, selfdrived and hardwared call (jetlink_repo/docs/porting.md).

jetlink (the jetlink_repo submodule) runs the large driving model on a Jetson,
PC, Mac or phone on the USB-C port. Its stock adapter (jetlink.openpilot.stock)
knows stock openpilot's paths; Adapter below is that with this fork's
modeld_v2 and MADS. The hooks never raise and answer as if the link were off
when jetlink is not checked out, fails, or speaks another API.

The native big model (the chestnut and its eGPU dock) is not jetlink's
business: modeld, hardwared and selfdrived handle it as before, and jetlink
keeps the link off while one is fitted.

manager imports this module to build its process list and runs it as jetlinkd,
the gadget owner. So the top level imports the standard library only;
everything else is imported where it is used.
"""
import functools
import os

API = 4              # the jetlink.openpilot API this adapter is written to
OWNER = 'jetlinkd'   # manager's name for the gadget owner


def _adapter_class():
  from jetlink.openpilot.stock import Stock

  class Adapter(Stock):
    """Stock openpilot, but for what follows."""
    # MADS's state rides on selfdriveStateSP; engaged() below reads it
    IN_CONTROL_SERVICES = ('carState', 'selfdriveState', 'selfdriveStateSP')

    def small_reset(self, small):
      # stock modeld's ModelState and modeld_v2's native adapter swap each recurrent
      # state with its next_ output after every frame, so the state the next frame
      # reads is either tensor of the pair. jetlink's own reset holds only the
      # input_queues entries it saw before the frame loop, which after an odd number
      # of small frames are the outputs, and a hand-back then resumes from the
      # history of before the swap: zero both, as zoompilot's adapter does. A legacy
      # bundle swaps nothing and is left to jetlink (None)
      state = getattr(small, 'adapter', small)  # modeld_v2 keeps them on its adapter
      if not all(hasattr(state, name) for name in ('input_queues', 'state_pairs', 'packed_input', 'outputs')):
        return super().small_reset(small)
      from jetlink.openpilot.warp import reset_queues
      queues = [q for name, next_name in state.state_pairs.items() for q in (state.input_queues[name], state.outputs[next_name])]
      return reset_queues(queues, (state.packed_input,), getattr(small, 'prev_desire', None))

    def model_constants(self):
      # modeld_tinygrad (modeld_v2) reads its own ModelConstants off the model
      from openpilot.sunnypilot.modeld_v2.constants import ModelConstants
      return ModelConstants

    def action_function(self):
      # modeld_v2 calls the model's action function with Blendful's update as a
      # sixth argument, which stock modeld's does not take: without this the
      # first frame of a joined big model is a TypeError. The correction is
      # added to stock's curvature, and not below the lateral control speed,
      # where stock holds the previous curvature. modeld_v2's ModelState adds
      # it before its smoothing; that is the same only while stock smooths no
      # curvature (LAT_SMOOTH_SECONDS 0), which the adapter's test pins
      from openpilot.selfdrive.modeld.modeld import MIN_LAT_CONTROL_SPEED, get_action_from_model

      def get_action(model_output, prev_action, lat_action_t, long_action_t, v_ego, blendful=None):
        action = get_action_from_model(model_output, prev_action, lat_action_t, long_action_t, v_ego)
        if blendful is not None:
          correction = blendful(action.desiredCurvature)
          if v_ego > MIN_LAT_CONTROL_SPEED:
            action.desiredCurvature += correction
        return action
      return get_action

    def engaged(self, sm) -> bool:
      # selfdrived's rule for the swap events: self.enabled or self.mads.enabled,
      # as it publishes them. MADS counts with its lateral paused (a stop, a
      # blinker, the brake): it steers again on its own
      return bool(sm['selfdriveState'].enabled or sm['selfdriveStateSP'].mads.enabled)

  return Adapter


def adapter():
  return _adapter_class()()


def owner_config():
  return _adapter_class().owner_config()


def main():
  _adapter_class().main()


def link_on() -> bool:
  """The Jetlink setting, read as a file, so it works with no jetlink at all."""
  prefix = os.environ.get('OPENPILOT_PREFIX', '')
  root = os.environ.get('PARAMS_ROOT') or ('/data/params' if os.path.isfile('/AGNOS') else
                                           os.path.expanduser(f'~/.comma{prefix}/params'))
  try:
    with open(os.path.join(root, os.environ.get('OPENPILOT_PREFIX', 'd'), 'JetlinkLink')) as f:
      return f.read().strip() not in ('', '0')
  except OSError:
    return False


def _cloudlog():
  from openpilot.common.swaglog import cloudlog
  return cloudlog


class _NoJetlink:
  """The hooks with no usable jetlink checkout: the link off on every one."""

  def __init__(self, why):
    self._why = why

  def should_run(self, started, params, CP):
    return False

  def status(self):
    return None

  def reason(self):
    return self._why if link_on() else None

  def prepare(self, chestnut):
    return False

  def handed_over(self, model):
    return False

  def state(self, model):
    return 'none'

  def shutdown_step(self, should_shutdown, reason=''):
    # a wanted power-off goes ahead: no jetlink must keep a comma on
    return should_shutdown

  def runtime(self):
    return None

  def swap_events(self, tick_s):
    return None


@functools.cache
def hooks():
  """What every hook line calls, one per process. Never raises."""
  try:
    from jetlink.openpilot.hooks import Hooks
    return Hooks(API, adapter, link_on=link_on, log=_cloudlog)
  except Exception as e:
    try:
      from jetlink.openpilot.hooks import Off
    except Exception:
      return _NoJetlink(f"jetlink is missing: {e}")
    return Off(str(e), link_on=link_on)


def should_run(started, params, CP) -> bool:
  return hooks().should_run(started, params, CP)
