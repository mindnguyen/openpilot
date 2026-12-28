"""
The jetlink adapter and its hook lines, held to the checks jetlink publishes
for a fork (jetlink_repo/docs/porting.md, "The fork's tests"), and to the two
things the adapter does differently from stock: MADS and Blendful.
"""
import os
from unittest import mock

import jetlink.openpilot
from jetlink.openpilot.testing import check_adapter, check_fallback, check_seam

from openpilot.common.basedir import BASEDIR
from openpilot.common.params import Params
from openpilot.common.test import OpenpilotTestCase
from openpilot.sunnypilot import jetlink_adapter

# what the resident owner must not import
HEAVY = ('openpilot.common.params', 'openpilot.common.swaglog', 'openpilot.cereal')
MODELDS = ('openpilot/selfdrive/modeld/modeld.py', 'openpilot/sunnypilot/modeld_v2/modeld.py')
# every hook the fork's lines call, but attach(), which waits for a yes from prepare()
FALLBACK_HOOKS = ('should_run', 'status', 'reason', 'prepare', 'handed_over', 'state', 'shutdown_step', 'runtime', 'swap_events')


class TestJetlinkAdapter(OpenpilotTestCase):
  def test_the_adapter(self):
    assert jetlink_adapter.API == jetlink.openpilot.API
    assert check_adapter(jetlink_adapter, heavy=HEAVY) == []

  def test_the_modeld_seam(self):
    for modeld in MODELDS:
      assert check_seam(os.path.join(BASEDIR, modeld)) == [], modeld

  def test_the_fallback(self):
    # OpenpilotTestCase runs each test under a prefix of its own, which link_on() reads
    for link in (0, 1):
      Params().put("JetlinkLink", link, block=True)
      assert jetlink_adapter.link_on() == bool(link)
      assert check_fallback(jetlink_adapter._NoJetlink('jetlink is missing'), FALLBACK_HOOKS, link_on=jetlink_adapter.link_on) == []

  def test_engaged_is_openpilot_or_mads(self):
    # the rule selfdrived passes its swap tracker: self.enabled or self.mads.enabled
    from openpilot.cereal import messaging
    op = jetlink_adapter.adapter()
    sm = {service: getattr(messaging.new_message(service), service) for service in op.IN_CONTROL_SERVICES}
    assert op.engaged(sm) is False
    sm['selfdriveState'].enabled = True
    assert op.engaged(sm) is True
    sm['selfdriveState'].enabled = False
    # MADS with its lateral paused (a stop, a blinker, the brake) is still enabled
    sm['selfdriveStateSP'].mads.enabled = True
    assert op.engaged(sm) is True
    sm['selfdriveStateSP'].mads.enabled = False
    assert op.engaged(sm) is False

  def test_the_action_function_is_stock_modelds_plus_blendful(self):
    import numpy as np
    from openpilot.cereal import log
    from openpilot.selfdrive.modeld import modeld
    # adding Blendful after stock's action function equals adding it before its
    # smoothing, as modeld_v2 does, only while stock leaves the curvature unsmoothed
    assert modeld.LAT_SMOOTH_SECONDS == 0.0
    action = jetlink_adapter.adapter().action_function()
    prev = log.ModelDataV2.Action(desiredCurvature=0.002, desiredAcceleration=0.1)
    for v_ego in (0.1, 20.0):
      output = {'action': np.array([[0.001 * max(2.5, v_ego) ** 2, 0.5]], dtype=np.float32)}
      stock = modeld.get_action_from_model(output, prev, 0.3, 0.3, v_ego)
      assert action(output, prev, 0.3, 0.3, v_ego).to_dict() == stock.to_dict(), "no callback: stock modeld's answer"
      blendful = mock.Mock(return_value=0.0005)
      blended = action(output, prev, 0.3, 0.3, v_ego, blendful)
      blendful.assert_called_once_with(stock.desiredCurvature)
      correction = 0.0005 if v_ego > modeld.MIN_LAT_CONTROL_SPEED else 0.0
      self.assertAlmostEqual(blended.desiredCurvature, stock.desiredCurvature + correction, places=6)
      assert blended.desiredAcceleration == stock.desiredAcceleration
