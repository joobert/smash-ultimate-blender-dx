"""Shared progress: percentage and count, nesting, throttled redraws and Esc.

Run with Blender --background --factory-startup --python-exit-code 1
--python this_file.
"""
from pathlib import Path
fixture = Path(__file__).with_name('test_addon_registration_blender.py')
exec(compile(fixture.read_text(encoding='utf-8').split('addon_utils.disable(MODULE')[0], str(fixture), 'exec'))

from types import SimpleNamespace

progress = importlib.import_module(MODULE + '.source.core.progress')
Progress = progress.Progress

# The bottom bar follows the outer operation even when the mouse badge is off.
bars, hints = [], []
row = SimpleNamespace(progress=lambda **kwargs: bars.append(kwargs))
header = SimpleNamespace(layout=SimpleNamespace(row=lambda **kwargs: row,
                                               label=lambda **kwargs: hints.append(kwargs['text'])))
window = SimpleNamespace(as_pointer=lambda: -1)
status_context = SimpleNamespace(window=window, region=SimpleNamespace(tag_redraw=lambda: None))
for modal in (False, True):
    with Progress(total=2, label='Batch', modal=modal, cursor_badge=False, cancellable=modal) as batch:
        progress._Root.status_window = window
        with Progress(label='Inner') as inner:
            inner.set_fraction(0.5)
            progress._draw_status_progress(header, status_context)
            assert bars[-1] == dict(factor=0.25, type='BAR', text='Batch   25%   1 / 2')
            assert hints == (['Esc to stop'] if modal else [])
    assert progress._Root.status_window is None
    progress._draw_status_progress(header, status_context)
assert len(bars) == 2
progress._clear_status_regions()

# Closing a window invalidates its RNA handle before modal cleanup.
from unittest.mock import Mock, patch
progress._draw_status_progress(header, SimpleNamespace(window=None))
with Progress(total=1, label='Closing') as closing:
    progress._Root.status_window = SimpleNamespace(as_pointer=Mock(side_effect=ReferenceError))
assert not progress.operation_in_progress() and progress._Root.status_window is None

# Count and percentage for a flat batch.
with Progress(total=40, label='Exporting') as batch:
    batch.update(11, 'a00wait1')
    headline, detail = progress.badge_lines()
    assert headline == '27%   12 / 40', headline
    assert 'Exporting' in detail and 'a00wait1' in detail, detail
assert progress._stack == [] and progress.badge_lines() == ('', '')

# A nested step fills its parent's current item; the count stays the batch's.
with Progress(total=4, label='Batch') as outer:
    outer.update(1, 'second')
    with Progress(label='Baking') as inner:
        inner.set_fraction(0.5)
        assert abs(progress.overall_fraction() - 0.375) < 1e-9, progress.overall_fraction()
        headline, detail = progress.badge_lines()
        assert headline == '37%   2 / 4', headline
        assert 'Baking' in detail and 'second' in detail, detail
    outer.update(4)
    assert progress.overall_fraction() == 1.0
    assert progress.badge_lines()[0] == '100%   4 / 4'

# Fraction-only work shows just a percentage, and update_current reaches it.
with Progress(label='Model') as only:
    progress.update_current(0.65, 'textures')
    assert progress.badge_lines()[0] == '65%'
progress.update_current(0.5)  # no progress running: harmless

# Esc latches on the outermost step and every nested step sees it.
presses = []
progress.escape_pressed = lambda: bool(presses and presses.pop())
with Progress(total=3, cancellable=True) as batch:
    assert not batch.cancel_requested
    with Progress() as inner:
        presses.append(True)
        assert inner.cancel_requested
    assert batch.cancel_requested  # stays latched after the key is released
    assert 'Stopping' in progress.badge_lines()[1]
with Progress(total=3) as batch:
    presses.append(True)
    assert not batch.cancel_requested

# Forced redraws are throttled by interval and by their own cost.
now = [100.0]
redraws = []
progress.clock = lambda: now[0]
progress._locate_cursor = lambda context: None
progress._add_draw_handlers = lambda: None
progress._remove_draw_handlers = lambda: None
progress._redraw_all = lambda context: None


def fake_redraw(context):
    redraws.append(now[0])
    now[0] += 0.05  # each redraw costs 50 ms


progress._redraw_cursor_region = fake_redraw
progress._show_badge = lambda: True
with Progress(total=100) as batch:
    assert len(redraws) == 1  # entering forces one
    for step in range(100):
        now[0] += 0.01
        batch.update(step)
    # 50 ms per redraw at a 10% budget means one every 0.5 s at most.
    gaps = [b - a for a, b in zip(redraws, redraws[1:])]
    assert all(gap >= 0.5 - 1e-9 for gap in gaps), gaps
    assert len(redraws) <= 4, redraws

# The old decorator still works on top of the new helper.
export_progress = importlib.import_module(MODULE + '.source.core.export_progress')


@export_progress.export_progress
def exporter():
    assert len(progress._stack) == 1
    return 'done'


assert exporter() == 'done' and progress._stack == []

# A step started inside within() fills that slice of its parent, so a nested
# exporter finishing never flashes the whole operation to 100%.
seen = []
real_refresh = progress._Root.refresh.__func__
progress._Root.refresh = classmethod(lambda cls, force=False: (seen.append(progress.overall_fraction()),
                                                                 real_refresh(cls, force))[1])


@export_progress.export_progress
def nested_exporter():
    progress.update_current(0.5)
    assert abs(progress.overall_fraction() - 0.525) < 1e-9, progress.overall_fraction()


with Progress(label='Model') as model:
    progress.update_current(0.45)
    seen.clear()
    with progress.within(0.45, 0.60):
        nested_exporter()
    assert max(seen) <= 0.60 + 1e-9 and seen == sorted(seen), seen
    progress.update_current(0.65)
    # Without within(), a nested step still fills the whole of a fraction-only parent.
    with Progress() as plain:
        plain.set_fraction(0.25)
        assert abs(progress.overall_fraction() - 0.25) < 1e-9

# The texture export reports its own 0..1, whatever its caller does around it.
export_nutexb = importlib.import_module(MODULE + '.source.model.material.texture.export_nutexb')
material = bpy.data.materials.new('ProgressTextures')
material.sub_matl_data.shader_label = 'SFX_PBS_0100000008008269_opaque'
for param, name in (('Texture0', 'progress_col'), ('Texture4', 'progress_nor')):
    texture = material.sub_matl_data.textures.add()
    texture.param_id_name = texture.node_name = param
    texture.image = bpy.data.images.new(name, 4, 4)
    texture.image.pack()
out = Path(tempfile.mkdtemp(prefix='sub_progress_textures_'))
seen.clear()
export_nutexb.export_nutexb_from_blender_materials(SimpleNamespace(report=lambda *args: None), {material}, out)
assert (out / 'progress_col.nutexb').is_file() and (out / 'progress_nor.nutexb').is_file()
# Halfway after one of two textures, never going backwards.
assert any(abs(value - 0.5) < 1e-9 for value in seen) and seen == sorted(seen), seen
progress._Root.refresh = classmethod(real_refresh)

# Cancel before any work, then cancel after the first light set has loaded.
stage = importlib.import_module(MODULE + '.source.stage.render_folder')
with tempfile.TemporaryDirectory() as directory:
    light = Path(directory) / 'light'
    light.mkdir()
    for i in range(2):
        (light / f'light{i}.nuanmb').touch()
    op = SimpleNamespace(directory=directory, report=Mock())
    steps = stage.SUB_OP_import_stage_render_folder.batch_steps(op, bpy.context)
    next(steps)
    progress._stack[0].request_cancel()
    assert progress.finish_steps(steps) == {'CANCELLED'}
    # Cancelling after only "missing" SHPC entries must also return CANCELLED.
    steps = stage.SUB_OP_import_stage_render_folder.batch_steps(op, bpy.context)
    next(steps)
    next(steps)
    progress._stack[0].request_cancel()
    assert progress.finish_steps(steps) == {'CANCELLED'}
    collection = object()
    with patch.object(stage.light_nuanmb, 'import_stage_light', return_value=(collection, 1, 1)), patch.object(
            stage.light_nuanmb, 'set_active_light_set') as activate:
        steps = stage._import_steps(bpy.context, directory)
        for _ in range(len(stage.SHPC_ROLES) + 2):
            next(steps)
        progress._stack[0].request_cancel()
        report = progress.finish_steps(steps)
        assert report[-1] == ('light/light0.nuanmb', 'loaded')
        activate.assert_called_once_with(bpy.context, collection)
assert not progress.operation_in_progress()

# Non-cancellable BatchOperator steps ignore ESC presses rather than aborting.
cancelled_op = Mock()
batch_stub = SimpleNamespace(cancel=cancelled_op)
with Progress(total=1, label='Locked', cancellable=False):
    assert progress.BatchOperator.modal(batch_stub, bpy.context, SimpleNamespace(type='ESC', value='PRESS')) == {'RUNNING_MODAL'}
    assert not cancelled_op.called
    assert progress.operation_in_progress()

print('PROGRESS PASSED')
profile.cleanup()
