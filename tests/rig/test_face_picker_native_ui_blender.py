from pathlib import Path
from types import SimpleNamespace
import importlib

fixture = Path(__file__).with_name('test_face_picker_selection_blender.py')
exec(compile(fixture.read_text(), str(fixture), 'exec'))


class Layout:
    def __init__(self):
        self.props = []
    def row(self, **kwargs):
        return self
    def prop(self, data, name, **kwargs):
        self.props.append((name, kwargs))
    def separator(self):
        pass
    def label(self, **kwargs):
        pass


original_grid = face.draw_expression_grid
calls = []
face.draw_expression_grid = lambda *args, **kwargs: calls.append(kwargs)
try:
    picker.active_mode = 'BONE'
    layout = Layout()
    face.draw_popup_picker_layout(layout, bpy.context)
    assert [name for name, _ in layout.props] == [
        'active_mode', 'insert_keyframes', 'select_affected_bones', 'columns', 'organize_by']
    assert not dict(layout.props)['select_affected_bones'].get('toggle', False)
    assert calls and calls[0]['scale'] > 0
    picker.active_mode = 'VIS'
    layout = Layout()
    face.draw_popup_picker_layout(layout, bpy.context)
    assert 'select_affected_bones' not in dict(layout.props)
finally:
    face.draw_expression_grid = original_grid
area = bpy.context.area or bpy.context.screen.areas[0]
old_type = area.type
try:
    face._configure_picker_area(area)
    assert area.type == 'IMAGE_EDITOR'
    assert area.spaces.active.image is None
    assert not area.spaces.active.show_region_header
    assert not area.spaces.active.show_region_ui
    assert not area.spaces.active.show_region_toolbar
finally:
    area.type = old_type
print('Native face picker layout tests passed')


# The dedicated canvas has no dependency on Properties panel polling.
assert not hasattr(face, '_picker_panel_polls')
assert face._picker_window_region(bpy.context.screen.areas[0]) is not None
print('Dedicated canvas editor tests passed')

# Exercise the whole canvas, including the theme colors passed to GPU uniforms.
from unittest.mock import patch


class Shader:
    def bind(self):
        pass
    def uniform_float(self, name, value):
        assert name == 'color' and len(value) == 4, value


class Batch:
    def draw(self, shader):
        pass


def rectangle(x, y, width, height, color):
    assert len(color) == 4, color


scissors = []
scissor_enabled = []
state = SimpleNamespace(
    scissor_get=lambda: (0, 0, 540, 820),
    scissor_set=lambda *bounds: scissors.append(bounds),
    scissor_test_set=lambda enabled: scissor_enabled.append(enabled),
)
labels = []
with patch.object(face.gpu, 'state', state),      patch.object(face, '_draw_rect', rectangle), \
     patch.object(face, '_draw_label', lambda text, *args: labels.append(text)), \
     patch.object(face, '_ui_shader', lambda: Shader()), \
     patch.object(face, 'batch_for_shader', lambda *args, **kwargs: Batch()):
    picker.active_mode = 'BONE'
    for keyframes in (True, False):
        picker.insert_keyframes = keyframes
        labels.clear()
        face._draw_picker_canvas(bpy.context, SimpleNamespace(width=540, height=820), picker)
        assert 'Keyframes' in labels
        assert 'Select Affected Bones' in labels
        kinds = {hit['kind'] for hit in face._picker_hits}
        assert {'keyframes', 'select_affected_bones', 'expression'} <= kinds, kinds
        assert expr.name in labels
    for index in range(18):
        extra = picker.expressions.add()
        extra.expression_id = f'scroll-{index}'
        extra.mode = face.EXPRESSION_MODE_BONE
    face._picker_scroll = 150
    scissors.clear()
    face._draw_picker_canvas(bpy.context, SimpleNamespace(width=540, height=820), picker)
    x, bottom, width, height = scissors[0]
    top = bottom + height
    assert top < 820 and height > 0
    for hit in face._picker_hits:
        if hit['kind'] == 'expression':
            assert hit['y'] >= bottom
            assert hit['y'] + hit['h'] <= top + 1
        elif hit['kind'] == 'keyframes':
            assert hit['y'] > top
    assert scissors[-1] == (0, 0, 540, 820)
    assert scissor_enabled[-1] is False
print('Full canvas draw and theme color regression tests passed')

items = [SimpleNamespace(name=name, mode=face.EXPRESSION_MODE_BONE)
         for name in ['ReachR', 'OpenL', 'FistR', 'OpenR', 'FistL', 'ReachL']]
fake = SimpleNamespace(expressions=items, organize_by='MOVE')
assert [e.name for e in face.expressions_for_mode(fake, 'BONE')] == [
    'FistL', 'FistR', 'OpenL', 'OpenR', 'ReachL', 'ReachR']
fake.organize_by = 'SIDE'
assert [e.name for e in face.expressions_for_mode(fake, 'BONE')] == [
    'FistL', 'OpenL', 'ReachL', 'FistR', 'OpenR', 'ReachR']
fake.organize_by = 'ALPHABETICAL'
assert [e.name for e in face.expressions_for_mode(fake, 'BONE')] == sorted([e.name for e in items], key=str.casefold)
assert items[0].name == 'ReachR'
print('Expression organization tests passed')


class Screen(dict):
    areas = [SimpleNamespace(type='VIEW_3D')]


def window(pointer):
    return SimpleNamespace(screen=Screen(), as_pointer=lambda: pointer)


main, opener, popup = window(1), window(2), window(3)
wm = SimpleNamespace(windows=[main, opener])
context = SimpleNamespace(window=opener, window_manager=wm)
calls = []


def open_child():
    calls.append(context.window)
    wm.windows.append(popup)


with (
    patch.object(face, 'get_armature', return_value=obj),
    patch.object(face.bpy, 'ops', SimpleNamespace(wm=SimpleNamespace(window_new=open_child))),
    patch.object(face, '_configure_picker_area'),
    patch.object(face, '_schedule_picker_configure'),
    patch.object(face, '_start_picker_canvas') as start_canvas,
):
    opened, created = face.open_face_picker_window(context)
    assert opened is popup and created
    assert calls == [opener] and face.find_face_picker_window(context) is popup
    assert face.open_face_picker_window(context) == (popup, False)
    assert calls == [opener] and start_canvas.call_count == 2
    assert not main.screen and not opener.screen
    wm.windows.remove(popup)
    face.bpy.ops.wm.window_new = lambda: {'CANCELLED'}
    assert face.open_face_picker_window(context) == (None, False)
    assert not main.screen and not opener.screen
print('Picker asks Blender to create and reuse a child window')

# Compact default window geometry, clamping, and saved-rect restoration.
x, y, w, h = face._compute_picker_window_rect(
    owner_rect=(0, 0, 1920, 1080),
    work_area=(0, 0, 1920, 1040),
    ui_scale=1.0,
    saved_rect=None,
    frame_overhead=(16, 39),
)
assert w == 380 + 16 and h == 640 + 39, (x, y, w, h)
assert x == 20 and y == 105, (x, y)

# Restores a valid saved rect clamped inside the work area.
rx, ry, rw, rh = face._compute_picker_window_rect(
    owner_rect=(0, 0, 1920, 1080),
    work_area=(0, 0, 1280, 720),
    ui_scale=1.0,
    saved_rect=(1100, 500, 420, 560),
    frame_overhead=(16, 39),
)
assert rw == 420 and rh == 560 and rx + rw <= 1280 and ry + rh <= 720, (rx, ry, rw, rh)

# Falls back to default if saved rect is too small.
fx, fy, fw, fh = face._compute_picker_window_rect(
    owner_rect=(0, 0, 1920, 1080),
    work_area=(0, 0, 1920, 1040),
    ui_scale=1.0,
    saved_rect=(10, 10, 80, 80),
    frame_overhead=(16, 39),
)
assert fw == 380 + 16 and fh == 640 + 39

# Soft stay-in-front pin toggle and scrollbar + narrow layout checks.
assert face._picker_stay_in_front is True
with patch.object(face, '_apply_picker_stay_in_front') as apply_pin:
    assert face._apply_picker_hit(bpy.context, {'kind': 'pin'}) is True
    assert face._picker_stay_in_front is False
    assert face._apply_picker_hit(bpy.context, {'kind': 'pin'}) is True
    assert face._picker_stay_in_front is True
    assert apply_pin.call_count == 2

with patch.object(face.gpu, 'state', state), patch.object(face, '_draw_rect', rectangle), \
     patch.object(face, '_draw_label', lambda text, *args: labels.append(text)), \
     patch.object(face, '_ui_shader', lambda: Shader()), \
     patch.object(face, 'batch_for_shader', lambda *args, **kwargs: Batch()):
    picker.active_mode = 'BONE'
    face._draw_picker_canvas(bpy.context, SimpleNamespace(width=260, height=520), picker)
    hits_by_kind = {hit['kind']: hit for hit in face._picker_hits}
    assert {'pin', 'tab_vis', 'tab_bone', 'keyframes', 'select_affected_bones', 'organize_by',
            'columns_minus', 'columns_plus', 'scrollbar'} <= set(hits_by_kind), set(hits_by_kind)
    # Narrow window wraps Select Affected Bones onto its own row below Keyframes.
    assert hits_by_kind['select_affected_bones']['y'] < hits_by_kind['keyframes']['y']
    assert hits_by_kind['scrollbar']['max_scroll'] > 0
    for kind in ('pin', 'tab_vis', 'tab_bone', 'organize_by', 'columns_minus', 'columns_plus'):
        hit = hits_by_kind[kind]
        assert hit['x'] >= 0 and hit['x'] + hit['w'] <= 261, (kind, hit)

# Texture cache invalidates cleanly on clear.
face._texture_cache[('dummy', 64, 64)] = object()
face._clear_texture_cache()
assert not face._texture_cache

# Inline sort dropdown opens/selects/closes cleanly without stealing OS focus.
assert face._sort_menu_open is False
assert face._apply_picker_hit(bpy.context, {'kind': 'organize_by'}) is True
assert face._sort_menu_open is True
with patch.object(face.gpu, 'state', state), patch.object(face, '_draw_rect', rectangle), \
     patch.object(face, '_draw_label', lambda text, *args: labels.append(text)), \
     patch.object(face, '_ui_shader', lambda: Shader()), \
     patch.object(face, 'batch_for_shader', lambda *args, **kwargs: Batch()):
    face._draw_picker_canvas(bpy.context, SimpleNamespace(width=360, height=600), picker)
    sort_opts = {h['id'] for h in face._picker_hits if h['kind'] == 'organize_option'}
    assert sort_opts == {'MOVE', 'ALPHABETICAL', 'SIDE'}, sort_opts
assert face._apply_picker_hit(bpy.context, {'kind': 'organize_option', 'id': 'SIDE'}) is True
assert picker.organize_by == 'SIDE'
assert face._sort_menu_open is False
picker.organize_by = 'MOVE'
print('Reworked window geometry, pin toggle, scrollbar, inline sort menu, and narrow layout tests passed')
