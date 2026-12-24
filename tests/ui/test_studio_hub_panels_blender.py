"""Studio Hub panels draw in every mode, and every prop/operator they reference exists."""
from pathlib import Path
import importlib
import sys

fixture = Path(__file__).resolve().parents[1] / 'core' / 'test_addon_registration_blender.py'
exec(compile(fixture.read_text().split('addon_utils.disable(MODULE')[0], str(fixture), 'exec'))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'helpers'))
import anim_layers_fixture as F


def check(log, where):
    for name, args, kwargs in log:
        if name in {'prop', 'prop_search'} and len(args) >= 2:
            assert hasattr(args[0], args[1]), (where, args[1])
        elif name == 'operator' and args:
            category, _, op_name = args[0].partition('.')
            assert hasattr(getattr(bpy.ops, category), op_name), (where, args[0])


rig = F.build_limb_armature()[0]
bpy.context.view_layer.objects.active = rig
ssp = bpy.context.scene.sub_scene_properties
hub = importlib.import_module(MODULE + '.source.ui.studio_hub')

for mode in ('RIG', 'IK'):
    ssp.rig_panel_mode = mode
    log = F.draw_panel('SUB_PT_rig_tools')
    check(log, ('rig', mode))
ik_ops = {c[1][0] for c in log if c[0] == 'operator' and c[1]}
assert {'sub.create_ik_bones', 'sub.create_arm_ik', 'sub.create_foot_ik',
        'sub.apply_ik_animation', 'sub.toggle_ik_influence'} <= ik_ops, ik_ops
sections = {c[1][0] for c in log if c[0] == 'panel'}
assert {'sub_rig_custom_ik', 'sub_rig_pin', 'sub_rig_bulk_ik'} <= sections, sections

for mode in ('IDLE', 'USER'):
    ssp.pose_panel_mode = mode
    log = F.draw_panel('SUB_PT_animation_tools')
    check(log, ('poses', mode))
ops = [c[1][0] for c in log if c[0] == 'operator' and c[1]]
assert ops.count('sub.mirror_action') == 1, 'Mirror Animation should appear once'

ssp.material_reimport_arma = rig
for mode in ('REIMPORT', 'COPY', 'RENAME'):
    ssp.materials_panel_mode = mode
    log = F.draw_panel('SUB_PT_reimport_materials')
    check(log, ('materials', mode))
    assert any(c[0] == 'operator' and c[1] and 'smash_materials' in c[1][0] for c in log), mode
    has_target = any(c[0] == 'prop' and len(c[1]) >= 2 and c[1][1] == 'material_reimport_arma' for c in log)
    assert has_target == (mode != 'RENAME'), mode

# Viewport Shading footer / BSDF operators honor the picked Target armature even without selection.
csm = importlib.import_module(MODULE + '.source.model.material.convert_smash_material')
from types import SimpleNamespace
assert csm.find_target_armature(SimpleNamespace(scene=bpy.context.scene, object=None, selected_objects=[])) is rig
ssp.material_reimport_arma = None
assert csm.find_target_armature(SimpleNamespace(scene=bpy.context.scene, object=None, selected_objects=[])) is None

for step in ('SETUP', 'BONES', 'AIM', 'BAKE'):
    ssp.eye_look_step = step
    log = F.draw_panel('SUB_PT_eye_look')
    check(log, ('eye look', step))
    assert sum(1 for c in log if c[0] == 'prop_enum' and c[1][1] == 'eye_look_step') >= 4, step

# Model Tools follows the active object's type until a tab is picked by hand,
# and clears a stale override once the user selects another object and comes back.
misc = importlib.import_module(MODULE + '.source.ui.misc_panel')
ssp.model_tools_tab_object = ''
assert misc.model_tools_tab(bpy.context) == 'ARMATURE'
for tab in ('MESH', 'ARMATURE'):
    assert bpy.ops.sub.model_tools_tab(tab=tab) == {'FINISHED'}
    assert misc.model_tools_tab(bpy.context) == tab
    log = F.draw_panel('SUB_PT_model_tools')
    check(log, ('model tools', tab))
    has_exo = any(c[0] == 'panel' and c[1][0] == 'sub_model_exo_skel' for c in log)
    assert has_exo == (tab == 'ARMATURE'), tab
mesh_data = bpy.data.meshes.new('HubTestMesh')
mesh_obj = bpy.data.objects.new('HubTestMesh', mesh_data)
bpy.context.scene.collection.objects.link(mesh_obj)
assert bpy.ops.sub.model_tools_tab(tab='MESH') == {'FINISHED'}
assert misc.model_tools_tab(bpy.context) == 'MESH'
bpy.context.view_layer.objects.active = mesh_obj
assert misc.model_tools_tab(bpy.context) == 'MESH'
bpy.context.view_layer.objects.active = rig
assert misc.model_tools_tab(bpy.context) == 'ARMATURE'
bpy.data.objects.remove(mesh_obj, do_unlink=True)
bpy.data.meshes.remove(mesh_data)
ssp.model_tools_tab_object = ''

# Animation I/O's import-only subpanel hides in Export and Raw modes.
overlays = bpy.types.Panel.bl_rna_get_subclass_py('SUB_PT_data_overlays')
for io_mode in ('EXPORT', 'RAW'):
    ssp.anim_io_mode = io_mode
    assert not overlays.poll(bpy.context), io_mode
ssp.anim_io_mode = 'IMPORT'

# Studio Hub stays at bl_order == 0 (within RNA hard_min == 0) ahead of every ordered panel.
order_mod = importlib.import_module(MODULE + '.source.core.panel_order')
order_mod.apply_order(order_mod.default_order())
assert hub.SUB_PT_studio_hub.bl_order == 0
for pid, cls, _label in order_mod.discover_panels():
    assert cls.bl_order >= 10, (pid, cls.bl_order)

# Help links for the new panels point at documented anchors.
ui_help = importlib.import_module(MODULE + '.source.core.ui_help')
for cls, expected_doc in ((misc.SUB_PT_eye_look, 'README.md#misc'),
                          (hub.SUB_PT_studio_hub, 'README.md#studio-hub')):
    stub_panel = type(cls.__name__, (), {'__module__': cls.__module__})()
    assert ui_help.panel_doc_path(stub_panel) == expected_doc, (cls.__name__, ui_help.panel_doc_path(stub_panel))

# Every hub tab owns at least one registered panel.
for tab in ('MODEL', 'ANIM', 'RIG', 'PREP', 'STAGE'):
    owned = [pid for pid, owner in hub.PANEL_TAB_MAP.items() if owner == tab]
    assert any(bpy.types.Panel.bl_rna_get_subclass_py(pid) for pid in owned), tab
# Narrow sidebars show icon-only tabs; wide ones show the full names.
for scale in (1.0, 2.0):
    prefs = SimpleNamespace(system=SimpleNamespace(ui_scale=scale))
    for width, compact in ((int(250 * scale), True), (int(400 * scale), False)):
        ctx = SimpleNamespace(scene=bpy.context.scene, preferences=prefs,
                              region=SimpleNamespace(width=width))
        assert hub.hub_tabs_compact(ctx) == compact, (scale, width)
        log = F.draw_panel(hub.HUB_PANEL_ID, ctx)
        tabs = [c for c in log if c[0] == 'prop' and c[1][1] == 'ui_hub_tab']
        assert len(tabs) == 1 and tabs[0][2].get('expand'), log
        assert tabs[0][2].get('icon_only') == compact, (scale, width)
        grids = [c for c in log if c[0] == 'grid_flow']
        if compact:
            assert len(grids) == 1 and grids[0][2].get('columns') == 5 and grids[0][2].get('even_columns'), log
        else:
            assert not grids, log
        assert not any(c[0] == 'label' for c in log), log
assert not hub.hub_tabs_compact(SimpleNamespace(region=None))

# Every visible Studio Hub panel stays visible on its own tab across all 3D View modes
# and hides on other tabs (no panel disappears when switching to Edit / Weight Paint / Sculpt).
all_modes = ('OBJECT', 'POSE', 'EDIT_ARMATURE', 'EDIT_MESH', 'PAINT_WEIGHT', 'PAINT_VERTEX', 'SCULPT', 'PAINT_TEXTURE')
for tab in ('MODEL', 'ANIM', 'RIG', 'PREP', 'STAGE'):
    ssp.ui_hub_tab = tab
    for pid, owner in hub.PANEL_TAB_MAP.items():
        if pid == 'SUB_PT_face_picker':
            continue
        cls = bpy.types.Panel.bl_rna_get_subclass_py(pid)
        assert cls is not None, pid
        for mode in all_modes:
            ctx = SimpleNamespace(scene=bpy.context.scene, view_layer=bpy.context.view_layer, mode=mode)
            assert bool(cls.poll(ctx)) == (owner == tab), (pid, tab, mode)

# Poll wrapper passes the panel class itself (not RNAMeta) and survives load_post cleanly.
seen_cls = []
anim_cls = bpy.types.Panel.bl_rna_get_subclass_py('SUB_PT_import_anim')
orig_entry = hub._wrapped_polls.get('SUB_PT_import_anim')
hub._uninstall_poll_wrappers()
orig_anim_poll = anim_cls.__dict__.get('poll')
def _probe_poll(cls, context):
    seen_cls.append(cls)
    return True
anim_cls.poll = classmethod(_probe_poll)
try:
    hub._install_poll_wrappers()
    ssp.ui_hub_tab = 'ANIM'
    assert anim_cls.poll(bpy.context)
    assert seen_cls == [anim_cls], seen_cls
finally:
    hub._uninstall_poll_wrappers()
    anim_cls.poll = orig_anim_poll
    hub._install_poll_wrappers()

hub._studio_hub_load_post(None)
ssp.ui_hub_tab = 'ANIM'
assert anim_cls.poll(bpy.context)
coll_cls = bpy.types.Panel.bl_rna_get_subclass_py('SUB_PT_collection_presets')
assert 'poll' in coll_cls.__dict__

# Animation I/O draws cleanly in non-Object/Pose modes and with an excluded active object.
for io_mode in ('IMPORT', 'EXPORT', 'RAW'):
    ssp.anim_io_mode = io_mode
    edit_ctx = SimpleNamespace(
        scene=bpy.context.scene, view_layer=bpy.context.view_layer,
        mode='EDIT_ARMATURE', object=rig, active_object=rig,
    )
    log = F.draw_panel('SUB_PT_import_anim', edit_ctx)
    assert any(c[0] == 'prop' and len(c[1]) >= 2 and c[1][1] == 'anim_io_mode' for c in log), io_mode
    assert any(c[0] == 'label' and 'Object or Pose Mode' in c[2].get('text', '') for c in log), io_mode
ssp.anim_io_mode = 'IMPORT'

# Model I/O must not write to scene properties inside draw().
import tempfile
with tempfile.TemporaryDirectory() as tmpdir:
    ssp.model_import_folder_path = ''
    ssp.last_model_folder = tmpdir
    ssp.model_io_mode = 'IMPORT'
    F.draw_panel('SUB_PT_import_model')
    assert ssp.model_import_folder_path == ''
    ssp.last_model_folder = ''

ssp.ui_hub_tab = 'MODEL'
print('STUDIO HUB PANELS PASSED')
