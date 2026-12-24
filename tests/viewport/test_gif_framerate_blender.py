from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import importlib
import tempfile

fixture = Path(__file__).resolve().parents[1] / 'core' / 'test_addon_registration_blender.py'
exec(compile(fixture.read_text().split('addon_utils.disable(MODULE')[0], str(fixture), 'exec'))
capture = importlib.import_module(MODULE + '.source.viewport.viewport_capture')
# Frame Rate option -> captured frames and GIF playback FPS (60 FPS plays at 50, the GIF maximum).
for mode, end, count, fps in (('30', 1, 1, 30), ('30', 60, 30, 30), ('30_HALF', 60, 60, 30),
                              ('60', 60, 60, 50), ('60', 61, 61, 50)):
    operator = SimpleNamespace(gif_fps=mode, _gif_status=lambda *args: None)
    wm = SimpleNamespace(progress_begin=lambda *args: None,
                         event_timer_add=lambda *args, **kwargs: object(),
                         modal_handler_add=lambda *args: None)
    context = SimpleNamespace(scene=SimpleNamespace(frame_start=1, frame_end=end, frame_current=7, frame_subframe=0.25),
                              window_manager=wm, window=None)
    with patch.object(capture, '_new_temp_path', return_value='unused.gif'), \
         patch.object(capture, '_new_gif_encoder', return_value=object()) as encoder:
        assert capture.SUB_OP_gif_or_photo._begin_gif(operator, context) == {'RUNNING_MODAL'}
        encoder.assert_called_once_with('unused.gif', fps)
        assert operator._gif_total == count, (mode, operator._gif_total)
        assert operator._gif_original == (7, 0.25)
        capture.SUB_OP_gif_or_photo._stop_gif_timer(operator, context)

# The dialog defaults to the option that plays like the timeline.
assert [item[0] for item in capture.GIF_MODE_ITEMS] == ['60', '30_HALF', '30']
assert set(capture.GIF_MODE_NOTES) == set(capture.GIF_MODES) == {'60', '30_HALF', '30'}
for fps, fps_base, expected in ((30, 1.0, '30_HALF'), (60, 1.0, '60'), (24, 1.0, '60'), (30000, 1001.0, '30_HALF')):
    render = SimpleNamespace(fps=fps, fps_base=fps_base)
    assert capture.gif_mode_for_scene(SimpleNamespace(render=render)) == expected, (fps, fps_base)
with patch.object(capture, 'NativeGifEncoder') as encoder:
    capture._new_gif_encoder('unused.gif')
    encoder.assert_called_once_with('unused.gif', fps=50)
with patch.object(capture, 'NativeGifEncoder', side_effect=RuntimeError('unavailable')), \
     patch.object(capture, 'PillowGifEncoder') as encoder:
    capture._new_gif_encoder('unused.gif', 30)
    encoder.assert_called_once_with('unused.gif', fps=30)

# Check the GIF's stored delays through the actual native encoder.
with tempfile.TemporaryDirectory() as directory:
    for fps, expected in ((30, [3, 4, 3] * 10), (50, [2] * 50)):
        path = Path(directory) / f'timing_{fps}.gif'
        encoder = capture.NativeGifEncoder(str(path), fps)
        try:
            for index in range(fps):
                encoder.add_frame(1, 1, bytes([index, 0, 0, 255]))
            encoder.finish()
        finally:
            encoder.cancel()
        controls = path.read_bytes().split(b'\x21\xf9\x04')[1:]
        assert [int.from_bytes(block[1:3], 'little') for block in controls] == expected

# The capture trajectory must match normal 60 Hz playback with the timeline stopped.
live = importlib.import_module(MODULE + '.source.swing.live_physics')
swing_ops = importlib.import_module(MODULE + '.source.swing.operators')
labels = importlib.import_module(MODULE + '.source.core.param_labels')

scene = bpy.context.scene
scene.frame_start, scene.frame_end = 1, 25
scene.render.fps = 60
scene.frame_set(1)
arm_data = bpy.data.armatures.new('GifSwingArm')
arm = bpy.data.objects.new('GifSwingArm', arm_data)
bpy.context.collection.objects.link(arm)
bpy.context.view_layer.objects.active = arm
arm.select_set(True)
bpy.ops.object.mode_set(mode='EDIT')
parent = None
for name, head, tail in (
    ('Hip', (0, 0, 0), (0, 0, 2)),
    ('S_Ribbon1', (0, 0, 2), (1, 0, 2)),
    ('S_Ribbon1_null', (1, 0, 2), (2, 0, 2)),
):
    b = arm_data.edit_bones.new(name)
    b.head, b.tail, b.parent = head, tail, parent
    parent = b
bpy.ops.object.mode_set(mode='POSE')
with patch.object(labels, 'add_hash_label'), patch.object(swing_ops, 'save_swing_bone_chain_hashes'):
    assert bpy.ops.sub.swing_bone_chain_add(start_bone_name='S_Ribbon1', end_bone_name='S_Ribbon1') == {'FINISHED'}

arm.sub_live_swing_enabled = True
arm.sub_live_swing_wind = (0.0, 150.0, 0.0)
original_tip = arm.pose.bones['S_Ribbon1_null'].head.copy()

# Reference trajectory from normal 60 Hz playback (frames 1..25).
state = live._state(bpy.context, arm)
scene.frame_set(1)
live._advance(bpy.context, state, command='RESET')
with patch.object(live, '_playback_active', return_value=True):
    for f in range(2, 26):
        scene.frame_set(f)
ref_end_tip = arm.pose.bones['S_Ribbon1_null'].head.copy()
assert (ref_end_tip - original_tip).length > 0.05

# Record with timeline playback stopped.
captured_tips = []


class DummyEncoder:
    def add_frame(self, _w, _h, _rgba):
        captured_tips.append(arm.pose.bones['S_Ribbon1_null'].head.copy())

    def finish(self):
        pass

    def cancel(self):
        pass


class DummyOp:
    gif_fps = '60'
    report = lambda self, *_a, **_kw: None
    _gif_progress = capture.SUB_OP_gif_or_photo._gif_progress
    _stop_gif_timer = capture.SUB_OP_gif_or_photo._stop_gif_timer
    _restore_after_gif = capture.SUB_OP_gif_or_photo._restore_after_gif
    _release_gif_gl = capture.SUB_OP_gif_or_photo._release_gif_gl
    _finish_gif = capture.SUB_OP_gif_or_photo._finish_gif
    _cancel_gif = capture.SUB_OP_gif_or_photo._cancel_gif
    _tick_gif = capture.SUB_OP_gif_or_photo._tick_gif


wm = SimpleNamespace(
    windows=(),
    progress_begin=lambda *a: None,
    progress_update=lambda *a: None,
    progress_end=lambda *a: None,
    event_timer_add=lambda *a, **kw: object(),
    event_timer_remove=lambda *a: None,
    modal_handler_add=lambda *a: None,
)
ctx = SimpleNamespace(
    scene=scene,
    view_layer=bpy.context.view_layer,
    window_manager=wm,
    window=None,
    screen=SimpleNamespace(is_animation_playing=False, areas=()),
    workspace=None,
)
for mode, count in (('30', 13), ('30_HALF', 25), ('60', 25)):
    scene.frame_set(10)
    captured_tips.clear()
    op = DummyOp()
    op.gif_fps = mode
    with patch.object(capture, '_new_temp_path', return_value='unused.gif'), \
         patch.object(capture, '_new_gif_encoder', return_value=DummyEncoder()), \
         patch.object(capture, 'capture_rgba', return_value=(2, 2, b'\x00' * 16)), \
         patch.object(capture, 'copy_to_clipboard', return_value=True), \
         patch.object(capture.os.path, 'isfile', return_value=True):
        assert capture.SUB_OP_gif_or_photo._begin_gif(op, ctx) == {'RUNNING_MODAL'}
        assert live._capture_playing is True
        res = {'RUNNING_MODAL'}
        while res == {'RUNNING_MODAL'}:
            res = op._tick_gif(ctx)
        assert res == {'FINISHED'}
        assert live._capture_playing is False
    assert len(captured_tips) == count
    assert (captured_tips[-1] - captured_tips[0]).length > 0.05, 'GIF must capture live swing motion'
    assert (captured_tips[-1] - ref_end_tip).length < 1e-4, (captured_tips[-1], ref_end_tip)

# Cancelling a GIF mid-way must also clear _capture_playing cleanly.
op2 = DummyOp()
with patch.object(capture, '_new_temp_path', return_value='unused2.gif'), \
     patch.object(capture, '_new_gif_encoder', return_value=DummyEncoder()):
    assert capture.SUB_OP_gif_or_photo._begin_gif(op2, ctx) == {'RUNNING_MODAL'}
    assert live._capture_playing is True
    assert op2._cancel_gif(ctx) == {'CANCELLED'}
    assert live._capture_playing is False

# Blender calls cancel() directly on external abort, without an Esc event.
progress = importlib.import_module(MODULE + '.source.core.progress')
with patch.object(capture, '_new_temp_path', return_value='unused3.gif'), patch.object(
        capture, '_new_gif_encoder', return_value=DummyEncoder()):
    op = DummyOp()
    assert capture.SUB_OP_gif_or_photo._begin_gif(op, ctx) == {'RUNNING_MODAL'}
    assert progress.operation_in_progress()
    assert capture.SUB_OP_gif_or_photo.execute(DummyOp(), ctx) == {'CANCELLED'}
    capture.SUB_OP_gif_or_photo.cancel(op, ctx)
    assert not progress.operation_in_progress()
    assert not live._capture_playing

arm.sub_live_swing_enabled = False
print('60 / 30 half / 30 full FPS GIF timing, encoder, and 60 Hz live swing physics capture tests passed')
