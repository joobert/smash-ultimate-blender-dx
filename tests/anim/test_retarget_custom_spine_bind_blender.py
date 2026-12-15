"""Regression tests for Lower Spine UI slot, custom bones sharing categorized targets, and _RET creation guards."""
from pathlib import Path

fixture = Path(__file__).resolve().parents[1] / 'core' / 'test_addon_registration_blender.py'
exec(compile(fixture.read_text(encoding='utf-8').split('floor = importlib.import_module')[0], str(fixture), 'exec'))

mapping_ui = importlib.import_module(MODULE + '.source.anim.retargeting.mapping_ui')
preset_handler = importlib.import_module(MODULE + '.dependencies.expy_kit.preset_handler')
Path(preset_handler.get_retarget_dir()).mkdir(parents=True, exist_ok=True)

scene = bpy.context.scene


def make_rig(name, bones):
    data = bpy.data.armatures.new(name)
    ob = bpy.data.objects.new(name, data)
    scene.collection.objects.link(ob)
    bpy.context.view_layer.objects.active = ob
    bpy.ops.object.mode_set(mode='EDIT')
    parent = None
    for i, bone_name in enumerate(bones):
        bone = data.edit_bones.new(bone_name)
        bone.head, bone.tail = (0, 0, i), (0, 0, i + 1)
        bone.parent = parent
        parent = bone
    bpy.ops.object.mode_set(mode='OBJECT')
    return ob


# 1. Core shows Lower Spine only when populated.
driver = make_rig('DriverSmash', ['Trans', 'Hip', 'Waist', 'Bust', 'Neck', 'Head'])
receiver = make_rig('Receiver3Spine', ['root', 'hips', 'spine_1', 'spine_2', 'spine_3', 'neck', 'head'])

core_props = []


class Recorder:
    def __getattr__(self, name):
        def call(*args, **kwargs):
            if name == 'prop_search' and len(args) >= 2:
                core_props.append((args[1], kwargs.get('text')))
            return Recorder()
        return call

    def __setattr__(self, key, value):
        pass


mapping_ui.draw_core(Recorder(), receiver)
assert core_props == list(mapping_ui.CORE_SLOTS), core_props
core_props.clear()
receiver.data.expykit_retarget.spine.spine = 'spine_1'
mapping_ui.draw_core(Recorder(), receiver)
assert ('spine', 'Lower Spine') in core_props
assert mapping_ui.section_count(receiver.data, 'core') == (1, 6)
assert receiver.data.expykit_retarget.spine.spine == 'spine_1'
receiver.data.expykit_retarget.spine.spine = ''
assert mapping_ui.section_count(driver.data, 'core') == (0, 5)

# 2. A custom bone on the receiver (`spine_1`) can target a bone already mapped in Core (`Waist`),
#    creating `spine_1_RET` alongside `spine_2_RET` without overriding categorized source bones.
dm = driver.data.expykit_retarget
dm.root = 'Trans'
dm.spine.hips, dm.spine.spine1, dm.spine.spine2, dm.spine.neck, dm.spine.head = 'Hip', 'Waist', 'Bust', 'Neck', 'Head'
dm.custom.add_bone('spine_1', 'Waist')

rm = receiver.data.expykit_retarget
rm.root = 'root'
rm.spine.hips, rm.spine.spine1, rm.spine.spine2, rm.spine.neck, rm.spine.head = 'hips', 'spine_2', 'spine_3', 'neck', 'head'
rm.custom.add_bone('spine_1', 'spine_1')

scene.expykit_bind_to = driver
scene.sub_retarget_apply_to = receiver
assert bpy.ops.object.ultimate_bind_armatures('EXEC_DEFAULT') == {'FINISHED'}

ret_names = {b.name for b in driver.data.bones if b.name.endswith('_RET')}
assert {'spine_1_RET', 'spine_2_RET', 'spine_3_RET'} <= ret_names, ret_names
assert driver.data.bones['spine_1_RET'].parent.name == 'Waist'
assert driver.data.bones['spine_2_RET'].parent.name == 'Waist'
assert any(
    c.type == 'COPY_ROTATION' and c.target == driver and c.subtarget == 'spine_1_RET'
    for c in receiver.pose.bones['spine_1'].constraints
)

# 3. Under `skip` policy, if a bound bone's `_RET` helper was deleted from the driver, re-binding recreates it.
bpy.ops.object.mode_set(mode='OBJECT')
for ob in bpy.context.selected_objects:
    ob.select_set(False)
driver.select_set(True)
bpy.context.view_layer.objects.active = driver
bpy.ops.object.mode_set(mode='EDIT')
driver.data.edit_bones.remove(driver.data.edit_bones['spine_1_RET'])
bpy.ops.object.mode_set(mode='OBJECT')
assert 'spine_1_RET' not in driver.data.bones

scene.expykit_constraint_policy = 'skip'
assert bpy.ops.object.ultimate_bind_armatures('EXEC_DEFAULT') == {'FINISHED'}
assert 'spine_1_RET' in driver.data.bones
assert driver.data.bones['spine_1_RET'].parent.name == 'Waist'

# 4. If a mapped target bone does not exist on the driver, no orphan `_RET` bone is created.
dm.custom.add_bone('missing_target', 'DoesNotExist')
rm.custom.add_bone('missing_target', 'hips')  # already categorized source -> skipped anyway
receiver_extra = make_rig('ReceiverOrphan', ['hips', 'extra_bone'])
receiver_extra.data.expykit_retarget.spine.hips = 'hips'
receiver_extra.data.expykit_retarget.custom.add_bone('missing_target', 'extra_bone')
scene.sub_retarget_apply_to = receiver_extra
assert bpy.ops.object.ultimate_bind_armatures('EXEC_DEFAULT') == {'FINISHED'}
assert 'extra_bone_RET' not in driver.data.bones
assert not list(receiver_extra.pose.bones['extra_bone'].constraints), (
    list(receiver_extra.pose.bones['extra_bone'].constraints)
)

print('RETARGET_CUSTOM_SPINE_BIND_OK')
