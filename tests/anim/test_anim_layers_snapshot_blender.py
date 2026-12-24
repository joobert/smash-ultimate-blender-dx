"""Adapter behavior without Animation Layers: detection is inert, snapshot restores NLA state."""
from pathlib import Path
import importlib
import sys

fixture = Path(__file__).resolve().parents[1] / 'core' / 'test_addon_registration_blender.py'
exec(compile(fixture.read_text().split('addon_utils.disable(MODULE')[0], str(fixture), 'exec'))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'helpers'))
import anim_layers_fixture as F

compat = importlib.import_module(MODULE + '.source.anim.layers.anim_layers_compat')

# Absent: every feature reports absent and nothing raises.
assert compat.detect() is None
assert not compat.available()
assert compat.panel_id() is None
with compat.paused():
    assert compat.is_paused()
assert not compat.is_paused()
with compat.maybe_paused():
    pass

arma, base, sap = F.build_armature()
anim = arma.animation_data
offset = bpy.data.actions.new('offset')
anim.action = None
for name, act, blend in (('base', base, 'REPLACE'), ('offset', offset, 'ADD')):
    track = anim.nla_tracks.new()
    track.name = name
    strip = track.strips.new(name, 1, act)
    strip.blend_type = blend
anim.use_nla = True
anim.nla_tracks.active = anim.nla_tracks['offset']
anim.nla_tracks['offset'].strips[0].select = True
anim.use_tweak_mode = True
assert anim.action == offset
scene = bpy.context.scene
scene.frame_set(4, subframe=0.5)


def state():
    tracks = [(t.name, t.mute, t.is_solo, [(s.action, s.blend_type, s.influence, s.mute) for s in t.strips])
              for t in anim.nla_tracks]
    return (anim.use_tweak_mode, anim.action, anim.use_nla, tracks, anim.nla_tracks.active.name,
            scene.frame_current, scene.frame_subframe, arma.data.animation_data.action)


before = state()
other = bpy.data.actions.new('other')
for failing in (False, True):
    try:
        with compat.snapshot(arma):
            anim.use_tweak_mode = False
            anim.action = other
            anim.use_nla = False
            anim.nla_tracks['base'].mute = True
            anim.nla_tracks['offset'].is_solo = True
            strip = anim.nla_tracks['offset'].strips[0]
            strip.blend_type = 'COMBINE'
            strip.influence = 0.25
            strip.action = other
            arma.data.animation_data.action = None
            scene.frame_set(9)
            if failing:
                raise RuntimeError('boom')
    except RuntimeError:
        assert failing
    assert state() == before, (failing, state(), before)

# An object that had no animation data gets none back.
empty = bpy.data.objects.new('empty', None)
scene.collection.objects.link(empty)
with compat.snapshot(empty):
    empty.animation_data_create()
assert empty.animation_data is None
# 5.4 with Animation Layers absent the panels draw without a layers section.
for other in bpy.context.view_layer.objects:
    other.select_set(other == arma)
bpy.context.view_layer.objects.active = arma
for panel, io_mode in (('SUB_PT_import_anim', 'IMPORT'), ('SUB_PT_import_anim', 'EXPORT'), ('SUB_PT_animation_tools', None)):
    if io_mode is not None:
        scene.sub_scene_properties.anim_io_mode = io_mode
    log = F.draw_panel(panel)
    assert not any(c[0] == 'popover' for c in log), (panel, io_mode)
    assert not any(c[0] == 'operator' and c[1] and c[1][0] == 'wm.call_panel' for c in log), (panel, io_mode)
print('anim layers snapshot: OK')
