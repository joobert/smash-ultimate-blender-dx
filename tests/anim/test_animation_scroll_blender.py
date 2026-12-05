"""Animation Scroll improvements:
1. Fast internal switching (no Undo push, no Object->Pose mode switch, early-exit matching).
2. Scroll wheel only triggers when hovering exclusively over the Action selector box
   in the Action Editor header (never in Dope Sheet, Timeline, Action Editor body,
   Slot selector, or other header controls).
3. While Start Animation Scroll is active, selecting an action from the dropdown list
   automatically adjusts the scene's last frame to the action's frame range.

Run:
blender --background --factory-startup --python-exit-code 1 --python tests/anim/test_animation_scroll_blender.py
"""
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
import importlib
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'helpers'))
import anim_layers_fixture as F

fixture = Path(__file__).resolve().parents[1] / 'core' / 'test_addon_registration_blender.py'
exec(compile(fixture.read_text().split('addon_utils.disable(MODULE')[0], str(fixture), 'exec'))

scroll = importlib.import_module(MODULE + '.source.anim.tools.animation_scroll')
curves = importlib.import_module(MODULE + '.source.anim.fcurve_compat')


# --- 1. Fast internal operators (no Undo push) -----------------------------
for op_cls in (
    scroll.SUB_OP_animation_scroll_modal,
    scroll.SUB_OP_toggle_animation_scroll_modal,
    scroll.SUB_OT_next_armature_action,
    scroll.SUB_OT_previous_armature_action,
    scroll.SUB_OT_animation_sequence,
    scroll.SUB_OT_toggle_animation_sequence,
):
    assert op_cls.bl_options == {'INTERNAL'}, (op_cls.__name__, op_cls.bl_options)


# --- 2. Fast pose reset in OBJECT mode without mode switch -----------------
def make_rig(name, bone_names):
    arm_data = bpy.data.armatures.new(name)
    arm = bpy.data.objects.new(name, arm_data)
    bpy.context.collection.objects.link(arm)
    bpy.context.view_layer.objects.active = arm
    bpy.ops.object.mode_set(mode='EDIT')
    for idx, bname in enumerate(bone_names):
        eb = arm_data.edit_bones.new(bname)
        eb.head = (0.0, 0.0, idx * 0.1)
        eb.tail = (0.0, 0.0, idx * 0.1 + 0.1)
    bpy.ops.object.mode_set(mode='OBJECT')
    return arm


def make_action(name, bone_names, start_frame, end_frame, x_val=1.0):
    act = bpy.data.actions.new(name)
    for bname in bone_names:
        fc = curves.new_fcurve(act, f'pose.bones["{bname}"].location', index=0, id_type='OBJECT')
        fc.keyframe_points.insert(start_frame, x_val)
        fc.keyframe_points.insert(end_frame, x_val)
    return act


arm = make_rig('TestScrollRig', ['Root', 'ArmL', 'Extra_RET'])
act_short = make_action('anim_01_short', ['Root'], 0, 30, 0.5)
act_long = make_action('anim_02_long', ['ArmL'], 0, 75, 1.5)
act_mid = make_action('anim_03_mid', ['Root', 'ArmL'], 1, 45, 2.0)

arm.pose.bones['ArmL'].location = (3.0, 4.0, 5.0)
arm.pose.bones['Extra_RET'].location = (7.0, 8.0, 9.0)
assert bpy.context.mode == 'OBJECT'

scroll.apply_armature_action(bpy.context, arm, act_short, jump_to_start=True, autoplay=False)
assert bpy.context.mode == 'OBJECT', f"Expected OBJECT mode to stay unchanged, got {bpy.context.mode}"
assert tuple(arm.pose.bones['ArmL'].location) == (0.0, 0.0, 0.0), "Unanimated bone should reset to rest"
assert tuple(arm.pose.bones['Extra_RET'].location) == (7.0, 8.0, 9.0), "_RET bone must be preserved"
assert (bpy.context.scene.frame_start, bpy.context.scene.frame_end) == (0, 30)


# --- 3. Exact Action-selector box hover detection --------------------------
assert scroll._is_action_selector_property((act_short, 'name', -1))
assert scroll._is_action_selector_property((act_short, 'use_fake_user', -1))
assert scroll._is_action_selector_property((arm, 'animation_data.action', -1))
assert scroll._is_action_selector_property((arm.animation_data, 'action', -1))
assert scroll._is_action_selector_property((bpy.context.screen, 'areas[0].spaces[0].action', -1))

# Must reject Slot selector, mode dropdown, proportional action, and unrelated props
assert not scroll._is_action_selector_property((arm, 'animation_data.action_slot', -1))
assert not scroll._is_action_selector_property((arm.animation_data, 'action_slot', -1))
assert not scroll._is_action_selector_property((act_short, 'slots[0].name_display', -1))
assert not scroll._is_action_selector_property((bpy.context.screen, 'areas[0].spaces[0].ui_mode', -1))
assert not scroll._is_action_selector_property((bpy.context.tool_settings, 'use_proportional_action', -1))
assert not scroll._is_action_selector_property(None)


def make_fake_area(area_type, active_mode, other_modes=(), regions=()):
    active_space = SimpleNamespace(mode=active_mode)
    all_spaces = [active_space] + [SimpleNamespace(mode=m) for m in other_modes]

    class SpaceList(list):
        active = active_space

    area = SimpleNamespace(
        type=area_type,
        x=0,
        y=0,
        width=1000,
        height=300,
        spaces=SpaceList(all_spaces),
        regions=list(regions),
        tag_redraw=lambda: None,
    )
    return area


header_region = SimpleNamespace(type='HEADER', x=0, y=270, width=1000, height=30, as_pointer=lambda: 111)
window_region = SimpleNamespace(type='WINDOW', x=0, y=0, width=1000, height=270, as_pointer=lambda: 222)
action_area = make_fake_area('DOPESHEET_EDITOR', 'ACTION', regions=[header_region, window_region])
dopesheet_area = make_fake_area('DOPESHEET_EDITOR', 'DOPESHEET', other_modes=('ACTION',), regions=[header_region, window_region])
timeline_area = make_fake_area('DOPESHEET_EDITOR', 'TIMELINE', other_modes=('ACTION',), regions=[header_region, window_region])

# Active mode & region filtering
assert scroll._find_action_header_region(SimpleNamespace(screen=SimpleNamespace(areas=[action_area])), 250, 285) == (action_area, header_region)
assert scroll._find_action_header_region(SimpleNamespace(screen=SimpleNamespace(areas=[action_area])), 250, 100) == (None, None)
assert scroll._find_action_header_region(SimpleNamespace(screen=SimpleNamespace(areas=[dopesheet_area])), 250, 285) == (None, None)
assert scroll._find_action_header_region(SimpleNamespace(screen=SimpleNamespace(areas=[timeline_area])), 250, 285) == (None, None)


class FakeContext:
    def __init__(self, areas, prop_value=None, btn_op=None, region_popup=None):
        self.window = SimpleNamespace(screen=SimpleNamespace(areas=areas))
        self.property = prop_value
        self.button_operator = btn_op
        self.region_popup = region_popup

    @contextmanager
    def temp_override(self, **_kwargs):
        yield


def fake_event(x, y, *, ctrl=False, shift=False, alt=False, oskey=False):
    return SimpleNamespace(mouse_x=x, mouse_y=y, ctrl=ctrl, shift=shift, alt=alt, oskey=oskey)


modal_stub = SimpleNamespace(_last_action_box_hit=None)
hovered = scroll.SUB_OP_animation_scroll_modal._hovered_action_selector_area

# Hovering Action box in Action Editor header -> matches
ctx_action = FakeContext([action_area], prop_value=(act_short, 'name', -1))
assert hovered(modal_stub, ctx_action, fake_event(250, 285)) is action_area

# Consecutive scroll at same position when redraw clears context.property -> still matches
ctx_redraw = FakeContext([action_area], prop_value=None)
assert hovered(modal_stub, ctx_redraw, fake_event(250, 285)) is action_area

# Moving mouse clears cached hit -> empty header space must NOT match
modal_stub._last_action_box_hit = None
assert hovered(modal_stub, ctx_redraw, fake_event(250, 285)) is None

# Hovering Slot selector next to Action box -> must NOT match
ctx_slot = FakeContext([action_area], prop_value=(arm, 'animation_data.action_slot', -1))
assert hovered(modal_stub, ctx_slot, fake_event(400, 285)) is None

# Hovering Action box with modifier key (Ctrl/Shift) -> must NOT hijack
assert hovered(modal_stub, ctx_action, fake_event(250, 285, ctrl=True)) is None
assert hovered(modal_stub, ctx_action, fake_event(250, 285, shift=True)) is None

# Open popup menu -> must NOT hijack
ctx_popup = FakeContext([action_area], prop_value=(act_short, 'name', -1), region_popup=SimpleNamespace())
assert hovered(modal_stub, ctx_popup, fake_event(250, 285)) is None

# Hovering Action Editor body (below header) -> must NOT match
assert hovered(modal_stub, ctx_action, fake_event(250, 100)) is None

# Hovering unlink/new buttons inside Action box -> matches via button_operator
op_unlink = SimpleNamespace(bl_rna=SimpleNamespace(identifier='ACTION_OT_unlink'))
ctx_unlink = FakeContext([action_area], prop_value=None, btn_op=op_unlink)
assert hovered(modal_stub, ctx_unlink, fake_event(290, 285)) is action_area

# Hovering slot unlink button -> must NOT match
op_slot_unlink = SimpleNamespace(bl_rna=SimpleNamespace(identifier='ANIM_OT_slot_unassign_from_id'))
ctx_slot_unlink = FakeContext([action_area], prop_value=None, btn_op=op_slot_unlink)
assert hovered(modal_stub, ctx_slot_unlink, fake_event(450, 285)) is None


# --- 4. Dropdown selection adjusts last frame when Animation Scroll is ON --
bpy.context.view_layer.objects.active = arm
scene = bpy.context.scene
scene.frame_start = 0
scene.frame_end = 30
arm.animation_data.action = act_short
scroll._last_action_armature = arm
scroll._last_action = act_short

# While OFF: changing action must NOT touch frame_end
scroll.SUB_OP_animation_scroll_modal._running = False
scroll._remove_action_change_handler()
arm.animation_data.action = act_long
bpy.context.view_layer.update()
assert scene.frame_end == 30, f"Expected frame_end unchanged while OFF, got {scene.frame_end}"

# Turn ON: changing action from list must adjust frame_end to new action's last frame
scroll._last_action_armature = arm
scroll._last_action = act_long
scroll.SUB_OP_animation_scroll_modal._running = True
scroll._install_action_change_handler()

arm.animation_data.action = act_mid
bpy.context.view_layer.update()
assert scene.frame_end == 45, f"Expected frame_end=45 after picking act_mid, got {scene.frame_end}"
assert scene.frame_start == 0, f"Expected frame_start preserved at 0, got {scene.frame_start}"

arm.animation_data.action = act_long
bpy.context.view_layer.update()
assert scene.frame_end == 75, f"Expected frame_end=75 after picking act_long, got {scene.frame_end}"

# If frame_start > new end, clamp frame_start so range stays valid
scene.frame_start = 50
arm.animation_data.action = act_short
bpy.context.view_layer.update()
assert (scene.frame_start, scene.frame_end) == (0, 30), (scene.frame_start, scene.frame_end)

# Switching active object to another armature should NOT overwrite scene.frame_end
arm2 = make_rig('OtherRig', ['Root'])
arm2.animation_data_create()
arm2.animation_data.action = act_long
bpy.context.view_layer.objects.active = arm2
bpy.context.view_layer.update()
assert scene.frame_end == 30, f"Switching armatures should not change frame_end, got {scene.frame_end}"

# Clean up running state
scroll.SUB_OP_animation_scroll_modal._running = False
scroll._remove_action_change_handler()


# --- 5. Speed benchmark with 120 baked actions -----------------------------
many_bones = [f'Bone_{i:02d}' for i in range(40)]
bench_arm = make_rig('BenchRig', many_bones)
for i in range(120):
    act = bpy.data.actions.new(f'BenchAnim_{i:03d}')
    for bname in many_bones:
        fc = curves.new_fcurve(act, f'pose.bones["{bname}"].location', index=0, id_type='OBJECT')
        fc.keyframe_points.add(30)
        coords = [v for f in range(30) for v in (float(f), float(i) * 0.01)]
        fc.keyframe_points.foreach_set('co', coords)

bpy.context.view_layer.objects.active = bench_arm
t0 = time.perf_counter()
actions = scroll.get_armature_actions(bench_arm)
t1 = time.perf_counter()
assert len(actions) == 120, len(actions)
scroll.apply_armature_action(bpy.context, bench_arm, actions[0], autoplay=False)
t2 = time.perf_counter()
for _ in range(10):
    scroll.cycle_armature_action(bpy.context, 1)
t3 = time.perf_counter()

match_ms = (t1 - t0) * 1000.0
cycle_avg_ms = ((t3 - t2) / 10.0) * 1000.0
print(f"Benchmark (120 actions x 40 bones x 30 keys): get_armature_actions={match_ms:.2f}ms, avg cycle={cycle_avg_ms:.2f}ms")
assert match_ms < 500.0, f"get_armature_actions too slow: {match_ms:.2f}ms"

print("PASS test_animation_scroll_blender")
