"""Scenes for the Animation Layers tests, built with analytic values.

Every keyed value is a simple function of the frame, so tests can state the
expected combined result directly instead of re-sampling Blender for it.
"""
import os
import sys
from pathlib import Path

import bpy

BASELINE_DIR = Path(__file__).resolve().parents[1] / 'fixtures' / 'anim_layers_baseline'
SAP_VIS_PATH = 'sub_anim_properties.vis_track_entries[0].value'
SAP_MAT_PATH = 'sub_anim_properties.mat_tracks[0].properties[0].custom_vector'
FRAMES = range(1, 11)


def _assign(id_data, action):
    if id_data.animation_data is None:
        id_data.animation_data_create()
    id_data.animation_data.action = action


def build_armature(name='LayerRig', action_name='a00wait1', with_sap=True):
    """Root/Arm/Tail armature. Root x = frame/10, Arm z-rot = frame deg, Tail y-scale = 1 + frame/100."""
    if bpy.context.object is not None and bpy.context.object.mode != 'OBJECT':
        bpy.ops.object.mode_set(mode='OBJECT')
    bpy.ops.object.armature_add(enter_editmode=True)
    arma = bpy.context.object
    arma.name = name
    edit = arma.data.edit_bones
    root = edit[0]
    root.name, root.head, root.tail = 'Root', (0, 0, 0), (0, 0, 1)
    arm = edit.new('Arm')
    arm.head, arm.tail, arm.parent = (0, 0, 1), (0, 1, 1), root
    tail = edit.new('Tail')
    tail.head, tail.tail, tail.parent = (0, 0, 0), (0, -1, 0), root
    bpy.ops.object.mode_set(mode='OBJECT')
    action = bpy.data.actions.new(action_name)
    _assign(arma, action)
    key_bones(arma, lambda f: f / 10, lambda f: f, lambda f: 1 + f / 100)
    sap = None
    if with_sap:
        sap = build_sap(arma, action_name)
    return arma, action, sap


def key_bones(arma, root_x, arm_deg, tail_scale, frames=FRAMES):
    import math
    from mathutils import Quaternion
    bones = arma.pose.bones
    for frame in frames:
        if root_x is not None:
            bones['Root'].location = (root_x(frame), 0, 0)
            bones['Root'].keyframe_insert('location', frame=frame)
        if arm_deg is not None:
            bones['Arm'].rotation_quaternion = Quaternion((0, 0, 1), math.radians(arm_deg(frame)))
            bones['Arm'].keyframe_insert('rotation_quaternion', frame=frame)
        if tail_scale is not None:
            bones['Tail'].scale = (1, tail_scale(frame), 1)
            bones['Tail'].keyframe_insert('scale', frame=frame)


def build_sap(arma, action_name):
    """One vis entry (visible until frame 8) and one CustomVector (x = frame/10)."""
    sap_props = arma.data.sub_anim_properties
    entry = sap_props.vis_track_entries.add()
    entry.name = 'EyeL'
    track = sap_props.mat_tracks.add()
    track.name = 'EyeL'
    prop = track.properties.add()
    prop.name = 'CustomVector31'
    prop.sub_type = 'VECTOR'
    sap = bpy.data.actions.new(f'{arma.name} {action_name} SAP Data')
    _assign(arma.data, sap)
    key_sap(arma, lambda f: f < 8, lambda f: f / 10)
    return sap


def key_sap(arma, visible, vector_x, frames=FRAMES):
    sap_props = arma.data.sub_anim_properties
    for frame in frames:
        if visible is not None:
            sap_props.vis_track_entries[0].value = visible(frame)
            arma.data.keyframe_insert(SAP_VIS_PATH, frame=frame, group='Visibility')
        if vector_x is not None:
            sap_props.mat_tracks[0].properties[0].custom_vector = (vector_x(frame), 0.5, 0.25, 1.0)
            arma.data.keyframe_insert(SAP_MAT_PATH, frame=frame, group='EyeL')


def build_camera(name='LayerCam'):
    """Camera x = frame/10, lens = 30 + frame."""
    if bpy.context.object is not None and bpy.context.object.mode != 'OBJECT':
        bpy.ops.object.mode_set(mode='OBJECT')
    bpy.ops.object.camera_add()
    cam = bpy.context.object
    cam.name = name
    _assign(cam, bpy.data.actions.new('c00camera'))
    _assign(cam.data, bpy.data.actions.new('c00camera lens'))
    for frame in FRAMES:
        cam.location.x = frame / 10
        cam.keyframe_insert('location', frame=frame)
        cam.data.lens = 30 + frame
        cam.data.keyframe_insert('lens', frame=frame)
    return cam


def reporter():
    from types import SimpleNamespace
    messages = []
    def report(type=None, message='', **_):
        messages.append((type, message))
    return SimpleNamespace(report=report, messages=messages)


def read_anim(path):
    """Read an exported .nuanmb back with ssbh_data_py (bundled with the add-on)."""
    import importlib
    deps = importlib.import_module('sub_registration_test.dependencies')
    return deps.ssbh_data_py.anim_data.read_anim(str(path))


def node_values(anim, group_type_name, node_name, track_name=None):
    for group in anim.groups:
        if group.group_type.name != group_type_name:
            continue
        for node in group.nodes:
            if node.name != node_name:
                continue
            for track in node.tracks:
                if track_name is None or track.name == track_name:
                    return track.values
    raise KeyError((group_type_name, node_name, track_name))


def anim_layers_path():
    """Local Animation Layers folder for AL-dependent tests, or None to skip."""
    value = os.environ.get('SUB_ANIM_LAYERS_PATH')
    if not value:
        return None
    path = Path(value)
    return path if (path / '__init__.py').is_file() else None


def set_integration(enabled, module='sub_registration_test'):
    """Turn the Smash add-on's Animation Layers integration on or off (it is off by default)."""
    import importlib
    compat = importlib.import_module(module + '.source.anim.layers.anim_layers_compat')
    compat.set_integration_setting(enabled)
    return compat


def register_anim_layers(integration=True):
    """Enable a local Animation Layers copy in the isolated profile, or exit with SKIP.

    With ``integration`` the Smash add-on's integration is turned on too."""
    path = anim_layers_path()
    if path is None:
        print('SKIP: set SUB_ANIM_LAYERS_PATH to an Animation Layers folder to run this test')
        sys.exit(0)
    import addon_utils
    if str(path.parent) not in sys.path:
        sys.path.insert(0, str(path.parent))
    errors = []
    module = addon_utils.enable(path.name, default_set=True,
                                handle_error=lambda error: errors.append(repr(error)))
    assert module is not None and not errors, errors
    if integration and 'sub_registration_test' in sys.modules:
        set_integration(True)
    return module


def enable_layers(obj, count=1):
    """Turn Animation Layers on for obj and add count extra layers above the base."""
    for other in bpy.context.view_layer.objects:
        other.select_set(other == obj)
    bpy.context.view_layer.objects.active = obj
    obj.als.turn_on = True
    for _ in range(count):
        with bpy.context.temp_override(object=obj, active_object=obj):
            bpy.ops.anim.add_anim_layer()
    return obj.Anim_Layers


class StubLayout:
    """Records UI calls so panels can be drawn headless."""

    def __init__(self, log=None):
        self.log = [] if log is None else log

    def __getattr__(self, name):
        def call(*args, **kwargs):
            self.log.append((name, args, kwargs))
            return StubLayout(self.log)
        return call

    def panel(self, *args, **kwargs):
        # layout.panel() returns (header, body); draw every section as open.
        self.log.append(('panel', args, kwargs))
        return StubLayout(self.log), StubLayout(self.log)

    def panel_prop(self, *args, **kwargs):
        self.log.append(('panel_prop', args, kwargs))
        return StubLayout(self.log), StubLayout(self.log)

    def __setattr__(self, name, value):
        if name == 'log':
            object.__setattr__(self, name, value)


def draw_panel(idname, context=None):
    """Draw a registered panel into a StubLayout; returns the call log."""
    cls = bpy.types.Panel.bl_rna_get_subclass_py(idname)
    assert cls is not None, idname
    members = {k: v for k, v in vars(cls).items() if not k.startswith('__')}
    panel = type(cls.__name__, (), members)()
    layout = StubLayout()
    panel.layout = layout
    cls.draw(panel, context or bpy.context)
    return layout.log


def build_limb_armature(name='IKRig', action_name='a00wait1'):
    """Trans + one arm (ShoulderL/ArmL/HandL) + one leg (LegL/KneeL/FootL), bent
    so IK has a pole. The arm swings: ArmL z-rot = 2*frame degrees."""
    import math
    from mathutils import Quaternion
    if bpy.context.object is not None and bpy.context.object.mode != 'OBJECT':
        bpy.ops.object.mode_set(mode='OBJECT')
    bpy.ops.object.armature_add(enter_editmode=True)
    arma = bpy.context.object
    arma.name = name
    edit = arma.data.edit_bones
    edit[0].name = 'Trans'

    def bone(bone_name, head, tail, parent, connect=False):
        b = edit.new(bone_name)
        b.head, b.tail, b.parent = head, tail, edit[parent]
        b.use_connect = connect

    bone('ShoulderL', (0.2, 0, 1.5), (0.5, 0.05, 1.5), 'Trans')
    bone('ArmL', (0.5, 0.05, 1.5), (0.8, 0, 1.5), 'ShoulderL', True)
    bone('HandL', (0.8, 0, 1.5), (0.9, 0, 1.5), 'ArmL', True)
    bone('LegL', (0.1, 0, 1), (0.1, -0.05, 0.5), 'Trans')
    bone('KneeL', (0.1, -0.05, 0.5), (0.1, 0, 0.05), 'LegL', True)
    bone('FootL', (0.1, 0, 0.05), (0.1, -0.15, 0), 'KneeL', True)
    bpy.ops.object.mode_set(mode='POSE')
    action = bpy.data.actions.new(action_name)
    _assign(arma, action)
    for frame in FRAMES:
        arma.pose.bones['ArmL'].rotation_quaternion = Quaternion((0, 0, 1), math.radians(2 * frame))
        arma.pose.bones['ArmL'].keyframe_insert('rotation_quaternion', frame=frame)
    bpy.ops.object.mode_set(mode='OBJECT')
    return arma, action
