"""
The small model's reset on a hand-back from Jetlink's big model (the adapter's
small_reset), on numpy stand-ins for the tensors: no tinygrad and no cereal.

Both modelds swap each recurrent state with its next_ output after every
frame, so the reset must zero both tensors of a pair. What this shows: with
either tensor the live one, a hand-back leaves every buffer the next frame
reads as a freshly constructed model has it, in place. What it cannot show:
the real TinyJit on the device's GPU buffers, and that nothing compiles on the
frame thread; jetlink's reset_queues is trusted for those.
"""
import ast
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np

from jetlink.openpilot.testing import FakeTensor, fake_tinygrad

from openpilot.sunnypilot import jetlink_adapter

ROOT = Path(__file__).resolve().parents[4]
SHAPES = {'state_img_q': (3, 2), 'state_feat_q': (4, 1)}


def make_small(shape: str):
  """A small model as far as the reset reads it. 'stock' keeps the buffers on
  the ModelState (selfdrive/modeld), 'v2' on its adapter (a modeld_v2 native
  bundle). Returns the model and whatever holds the buffers."""
  pairs = {name: f'next_{name}' for name in SHAPES}
  state = SimpleNamespace(
    state_pairs=pairs,
    input_queues={name: FakeTensor(np.zeros(SHAPES[name], np.float32)) for name in pairs},
    outputs={'outputs': FakeTensor(np.zeros((1, 4), np.float32)),
             **{next_name: FakeTensor(np.zeros(SHAPES[name], np.float32)) for name, next_name in pairs.items()}},
    packed_input=np.zeros(32, np.uint8))
  if shape == 'stock':
    state.prev_desire = np.zeros(8, np.float32)
    return state, state
  state.is_native = True
  return SimpleNamespace(adapter=state, prev_desire=np.zeros(8, np.float32)), state


def run_frame(model, state, value: int) -> dict[str, np.ndarray]:
  """One frame as both modelds run it: the model reads each state and writes the
  shifted one into its next_ output, then the pair is swapped (ModelState.run,
  NativeTinygradAdapter.commit_state). Returns the states the next frame reads."""
  state.packed_input[:] = value
  model.prev_desire[:] = value
  state.outputs['outputs'].assign(value)
  for name, next_name in state.state_pairs.items():
    shifted = np.roll(state.input_queues[name].numpy(), -1, axis=0)
    shifted[-1] = value
    state.outputs[next_name].assign(shifted)
  for name, next_name in state.state_pairs.items():
    state.input_queues[name], state.outputs[next_name] = state.outputs[next_name], state.input_queues[name]
  return {name: state.input_queues[name].numpy().copy() for name in state.state_pairs}


def buffers(state) -> set[tuple[int, int]]:
  return {(id(t), id(t.array)) for t in (*state.input_queues.values(), *state.outputs.values())}


def assigned(path: Path, cls: str) -> set[str]:
  """Every self.<attr> a class of `path` assigns."""
  node = next(n for n in ast.parse(path.read_text()).body if isinstance(n, ast.ClassDef) and n.name == cls)
  return {n.attr for n in ast.walk(node) if isinstance(n, ast.Attribute) and isinstance(n.ctx, ast.Store)
          and isinstance(n.value, ast.Name) and n.value.id == 'self'}


class TestSmallReset(unittest.TestCase):
  def setUp(self):
    patch = mock.patch.dict(sys.modules, fake_tinygrad())
    patch.start()
    self.addCleanup(patch.stop)
    self.op = jetlink_adapter.adapter()

  def test_a_hand_back_starts_from_a_fresh_models_state(self):
    for shape in ('stock', 'v2'):
      first = run_frame(*make_small(shape), 9)  # what a fresh model's first frame leaves
      for frames in range(5):  # the big model takes over after this many small frames: both swap positions
        with self.subTest(shape=shape, frames=frames):
          model, state = make_small(shape)
          held = buffers(state)
          reset = self.op.small_reset(model)  # captured once, before the frame loop
          assert reset is not None
          for _ in range(3):  # repeated hand-backs; the frame after each flips the position again
            for frame in range(frames):
              run_frame(model, state, 1 + frame)
            reset()
            for name in state.state_pairs:
              np.testing.assert_array_equal(state.input_queues[name].numpy(), 0)
            np.testing.assert_array_equal(state.packed_input, 0)
            np.testing.assert_array_equal(model.prev_desire, 0)
            # in place: the tensors the model's JIT is linked to, and nothing but its history
            assert buffers(state) == held
            if frames:
              np.testing.assert_array_equal(state.outputs['outputs'].numpy(), frames)
            after = run_frame(model, state, 9)
            for name in first:
              np.testing.assert_array_equal(after[name], first[name])

  def test_a_legacy_bundle_is_left_to_jetlink(self):
    # no next_ outputs and no swap: jetlink's own reset knows its queues and numpy inputs
    adapter = SimpleNamespace(is_native=False, input_queues={'img_q': FakeTensor(np.ones(4))}, numpy_inputs={'desire': np.ones(8)})
    assert self.op.small_reset(SimpleNamespace(adapter=adapter, prev_desire=np.ones(8))) is None

  def test_it_reads_what_the_model_states_have(self):
    # by name, off the source: a sync that renames one hands every hand-back to jetlink's own reset, without a word
    adapters = ROOT / 'openpilot/sunnypilot/modeld_v2/model_adapters.py'
    state = {'input_queues', 'state_pairs', 'packed_input', 'outputs'}
    for path, cls, names in ((ROOT / 'openpilot/selfdrive/modeld/modeld.py', 'ModelState', state | {'prev_desire'}),
                             (ROOT / 'openpilot/sunnypilot/modeld_v2/modeld.py', 'ModelState', {'adapter', 'prev_desire'}),
                             (adapters, 'NativeTinygradAdapter', state)):
      with self.subTest(cls, path=path.name):
        assert names <= assigned(path, cls)
