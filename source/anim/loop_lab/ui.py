"""Loop & Transition Lab: scene settings, operators and sidebar panel."""
import bpy
from bpy.app.handlers import persistent
from bpy.props import BoolProperty, EnumProperty, FloatProperty, IntProperty, PointerProperty, StringProperty

from ...core.blender_compat import set_pose_bone_select
from . import acmd, heatmap, preview
from .analysis import Thresholds, analyze, is_loop_name
from .fixes import match_tangents, match_visibility, reconcile_endpoints
from .sampling import (
    action_fingerprint, action_frames, current_actions, paired_sap_action, root_motion_bones, sample_action,
)
from .timeline import PRESET_LABELS, pick_preset

MAX_LISTED_BONES = 10
# (armature name, action name) -> (fingerprint, LoopReport)
_reports = {}
# action name -> fingerprint; cleared whenever Blender reports an action edit,
# so panel redraws during playback don't walk every key.
_fingerprints = {}

VERDICTS = {
    'GOOD': ('Good loop', 'CHECKMARK'),
    'MINOR': ('Minor seam', 'INFO'),
    'VISIBLE': ('Visible seam', 'ERROR'),
    'TOO_SHORT': ('Too short to loop', 'ERROR'),
}


def _armature(context):
    obj = context.active_object
    return obj if obj is not None and obj.type == 'ARMATURE' else None


def _action(context):
    arma = _armature(context)
    return current_actions(arma)[0] if arma is not None else None


def _previewing(context):
    return context.scene.sub_loop_lab.preview.active


def current_report(context):
    arma, action = _armature(context), _action(context)
    if action is None:
        return None
    entry = _reports.get((arma.name, action.name))
    return entry[1] if entry else None


def is_stale(context):
    arma, action = _armature(context), _action(context)
    entry = _reports.get((arma.name, action.name)) if action is not None else None
    return entry is not None and entry[0] != _cached_fingerprint(action)


def _cached_fingerprint(action):
    if action.name not in _fingerprints:
        _fingerprints[action.name] = action_fingerprint(action)
    return _fingerprints[action.name]


@persistent
def invalidate_fingerprints(_scene, depsgraph):
    if depsgraph.id_type_updated('ACTION'):
        _fingerprints.clear()


@persistent
def on_load_post(_=None):
    """Module state doesn't survive a file load; resync it with the saved toggle."""
    _reports.clear()
    _fingerprints.clear()
    heatmap.clear()
    heatmap.disable()
    scene = getattr(bpy.context, 'scene', None)
    settings = getattr(scene, 'sub_loop_lab', None)
    if settings is not None and settings.show_heatmap:
        heatmap.enable()


def _push_heatmap(context):
    arma, report = _armature(context), current_report(context)
    if arma is not None and report is not None:
        heatmap.set_scores(arma.name, {result.name: result.score for result in report.bones})
    else:
        heatmap.clear()


def run_analysis(context):
    arma, action = _armature(context), _action(context)
    settings = context.scene.sub_loop_lab
    samples = sample_action(context.scene, arma, action, paired_sap_action(arma, action))
    report = analyze(samples, settings.thresholds(), root_motion_bones(action))
    fingerprint = action_fingerprint(action)
    _fingerprints[action.name] = fingerprint
    _reports[(arma.name, action.name)] = (fingerprint, report)
    _push_heatmap(context)
    return report


def _toggle_heatmap(self, context):
    if self.show_heatmap:
        heatmap.enable()
        _push_heatmap(context)
    else:
        heatmap.disable()


def _bone_action_poll(_self, action):
    return preview.PREVIEW_NAME not in action.name and not action.name.endswith(' SAP Data')


class SUB_PG_loop_lab(bpy.types.PropertyGroup):
    rot_deg: FloatProperty(name='Rotation', default=5.0, min=0.1, soft_max=45.0,
        description='Rotation difference across the seam, in degrees, that counts as a visible seam')
    loc_ratio: FloatProperty(name='Offset', default=0.05, min=0.001, soft_max=1.0,
        description='Offset across the seam, as a fraction of bone length, that counts as a visible seam')
    scale: FloatProperty(name='Scale', default=0.05, min=0.001, soft_max=1.0,
        description='Scale difference across the seam that counts as a visible seam')
    vel_deg: FloatProperty(name='Spin Change', default=3.0, min=0.1, soft_max=45.0,
        description='Change in rotation speed across the seam, in degrees per frame, that counts as visible')
    vel_loc_ratio: FloatProperty(name='Speed Change', default=0.03, min=0.001, soft_max=1.0,
        description='Change in movement speed across the seam, as a fraction of bone length per frame, that counts as visible')
    minor: FloatProperty(name='Minor Seam', default=0.25, min=0.01, max=1.0,
        description='Seam score (0-1) at which a seam counts as minor')
    mat_ratio: FloatProperty(name='Material Jump', default=0.1, min=0.001, max=1.0,
        description='Material value change across the seam, as a fraction of its range, that counts as a jump')
    analyze_as_loop: BoolProperty(name='Analyze as Loop',
        description="Analyze this action even though its name doesn't look like a loop")
    show_heatmap: BoolProperty(name='Heatmap', update=_toggle_heatmap,
        description='Color bones in the viewport by how badly they break the loop')
    window_percent: IntProperty(name='Fade Window', default=20, min=1, max=50, subtype='PERCENTAGE',
        description='Share of the animation, at its end, that the correction fades across')
    reconcile_threshold: FloatProperty(name='Fix Bones Above', default=0.25, min=0.0, max=1.0,
        description='Only bones whose seam score is at least this are reconciled')
    match_visibility: BoolProperty(name='Match Visibility at Seam', default=True,
        description="Set the last frame's visibility to the first frame's")
    action_a: PointerProperty(type=bpy.types.Action, name='A', poll=_bone_action_poll,
        description='Motion that plays first')
    action_b: PointerProperty(type=bpy.types.Action, name='B', poll=_bone_action_poll,
        description='Motion that plays second')
    transition_point: EnumProperty(name='Switch At', default='END', items=[
        ('END', 'Last Frame', "Switch to B after A's last frame"),
        ('CANCEL', 'Cancel Frame', "Switch at A's Cancel Frame marker"),
        ('DASH_TO_RUN', 'Dash → Run', "Switch where game_dash enables Dash -> Run (the Dash To Run marker)"),
    ], description='Frame of A where the switch to B happens')
    acmd_source: StringProperty(name='ACMD Source', subtype='DIR_PATH',
        description="Folder with the moveset's Rust scripts. Leave empty to find it from the "
                    "animation folder; without an override the base fighter's dumped scripts are used")
    blend_override: IntProperty(name='Blend Frames', default=0, min=0, max=255,
        description="Crossfade length; 0 uses B's motion-list blend frames")
    hard_cut: BoolProperty(name='Hard Cut', description='Switch straight to B with no crossfade')
    cycles: IntProperty(name='Cycles', default=3, min=2, max=10, description='How many times to repeat the loop')
    preview: PointerProperty(type=preview.SUB_PG_loop_lab_preview)

    def thresholds(self):
        return Thresholds(self.rot_deg, self.loc_ratio, self.scale, self.vel_deg,
                          self.vel_loc_ratio, self.minor, self.mat_ratio)


class _EditsAction:
    @classmethod
    def poll(cls, context):
        return _action(context) is not None and not _previewing(context)


class SUB_OT_loop_lab_analyze(_EditsAction, bpy.types.Operator):
    bl_idname = 'sub.loop_lab_analyze'
    bl_label = 'Analyze'
    bl_description = 'Measure how well the active action loops'

    def execute(self, context):
        action = _action(context)
        if not context.scene.sub_loop_lab.analyze_as_loop and not is_loop_name(action.name):
            self.report({'WARNING'}, f"'{action.name}' doesn't look like a loop; enable Analyze as Loop")
            return {'CANCELLED'}
        report = run_analysis(context)
        self.report({'INFO'}, VERDICTS[report.verdict][0])
        return {'FINISHED'}


class SUB_OT_loop_lab_select_bone(bpy.types.Operator):
    bl_idname = 'sub.loop_lab_select_bone'
    bl_label = 'Select Bone'
    bl_description = 'Select this bone'
    bl_options = {'REGISTER', 'UNDO'}

    bone: StringProperty()

    @classmethod
    def poll(cls, context):
        return _armature(context) is not None

    def execute(self, context):
        arma = _armature(context)
        if self.bone not in arma.data.bones:
            return {'CANCELLED'}
        for pose_bone in arma.pose.bones:
            set_pose_bone_select(pose_bone, pose_bone.name == self.bone)
        arma.data.bones.active = arma.data.bones[self.bone]
        return {'FINISHED'}


def _report_for_fix(context):
    report = current_report(context)
    if report is None or is_stale(context):
        report = run_analysis(context)
    return report


class SUB_OT_loop_lab_reconcile(_EditsAction, bpy.types.Operator):
    bl_idname = 'sub.loop_lab_reconcile'
    bl_label = 'Reconcile Endpoints'
    bl_description = 'Make the last frame match the first, fading the correction over the end of the action'
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        settings = context.scene.sub_loop_lab
        arma, action = _armature(context), _action(context)
        report = _report_for_fix(context)
        frames = action_frames(action)
        names = [result.name for result in report.bones if result.score >= settings.reconcile_threshold]
        changed, skipped = reconcile_endpoints(action, names, frames[0], frames[-1], settings.window_percent / 100.0,
                                               skip_location=root_motion_bones(action))
        flipped = 0
        if settings.match_visibility:
            sap = paired_sap_action(arma, action) or current_actions(arma)[1]
            flipped = match_visibility(sap, frames[0], frames[-1])
        run_analysis(context)
        message = f'Reconciled {len(changed)} bones'
        if flipped:
            message += f', {flipped} visibility tracks'
        if skipped:
            message += f'; skipped unkeyed: {", ".join(skipped)}'
        self.report({'INFO'}, message)
        return {'FINISHED'}


class SUB_OT_loop_lab_match_tangents(_EditsAction, bpy.types.Operator):
    bl_idname = 'sub.loop_lab_match_tangents'
    bl_label = 'Match Tangents'
    bl_description = 'Give each curve the same slope leaving the first key and entering the last'
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        action = _action(context)
        frames = action_frames(action)
        count = match_tangents(action, frames[0], frames[-1])
        run_analysis(context)
        self.report({'INFO'}, f'Matched tangents on {count} curves')
        return {'FINISHED'}


class SUB_OT_loop_lab_preview_cycles(bpy.types.Operator):
    bl_idname = 'sub.loop_lab_preview_cycles'
    bl_label = 'Preview Cycles'
    bl_description = 'Play the loop several times in a row; exit the preview to restore your animation'

    @classmethod
    def poll(cls, context):
        arma = _armature(context)
        return arma is not None and preview.source_action(context.scene, arma) is not None

    def execute(self, context):
        scene, arma = context.scene, _armature(context)
        action = preview.source_action(scene, arma)
        preview.bake_cycles(scene, arma, action, scene.sub_loop_lab.cycles)
        return {'FINISHED'}


SWITCH_MARKERS = {
    'END': None,
    'CANCEL': preview.CANCEL_FRAME_MARKER,
    'DASH_TO_RUN': preview.DASH_TO_RUN_MARKER,
}


def _motion_folder(context, arma):
    """The folder this armature's animations were imported from (fighter/<name>/motion/...)."""
    import json
    try:
        folders = list(json.loads(arma.get('sub_anim_import_folders', '[]')))
    except (TypeError, ValueError):
        folders = []
    ssp = getattr(context.scene, 'sub_scene_properties', None)
    folders.append(getattr(ssp, 'animation_import_folder_path', '') or '')
    return next((folder for folder in folders if acmd.fighter_from_path(folder)), folders[0])


def read_dash_to_run(context, arma, action):
    """Place the Dash To Run marker from ACMD; returns (blender frame, source). Raises LookupError."""
    frame, source = acmd.resolve_dash_to_run(
        _motion_folder(context, arma), bpy.path.abspath(context.scene.sub_loop_lab.acmd_source))
    blender_frame = int(round(action.frame_range[0])) + acmd.frame_index(frame)
    marker = (action.pose_markers.get(preview.DASH_TO_RUN_MARKER)
              or action.pose_markers.new(preview.DASH_TO_RUN_MARKER))
    marker.frame = blender_frame
    return blender_frame, source


def _dash_action(context):
    return context.scene.sub_loop_lab.action_a or _action(context)


class SUB_OT_loop_lab_read_dash_to_run(bpy.types.Operator):
    bl_idname = 'sub.loop_lab_read_dash_to_run'
    bl_label = 'Read from ACMD'
    bl_description = ("Find where game_dash enables Dash -> Run, in the moveset's scripts or else the "
                      "base fighter's dumped scripts, and place the Dash To Run marker on A")
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return _armature(context) is not None and _dash_action(context) is not None

    def execute(self, context):
        action = _dash_action(context)
        try:
            frame, source = read_dash_to_run(context, _armature(context), action)
        except LookupError as error:
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}
        self.report({'INFO'}, f'Dash To Run on {action.name} at frame {frame} (from {source})')
        return {'FINISHED'}


class SUB_OT_loop_lab_set_dash_to_run_marker(bpy.types.Operator):
    bl_idname = 'sub.loop_lab_set_dash_to_run_marker'
    bl_label = 'Set Dash To Run Marker'
    bl_description = 'Place the Dash To Run marker on the active action at the current frame'
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return _action(context) is not None

    def execute(self, context):
        action = _action(context)
        marker = (action.pose_markers.get(preview.DASH_TO_RUN_MARKER)
                  or action.pose_markers.new(preview.DASH_TO_RUN_MARKER))
        marker.frame = context.scene.frame_current
        return {'FINISHED'}


class SUB_OT_loop_lab_preview_transition(bpy.types.Operator):
    bl_idname = 'sub.loop_lab_preview_transition'
    bl_label = 'Preview Transition'
    bl_description = 'Play A then B the way the game blends them; exit the preview to restore your animation'

    @classmethod
    def poll(cls, context):
        return _armature(context) is not None

    def execute(self, context):
        settings, arma = context.scene.sub_loop_lab, _armature(context)
        a, b = settings.action_a, settings.action_b
        if a is None or b is None or a == b:
            self.report({'ERROR'}, 'Choose two different actions for A and B')
            return {'CANCELLED'}
        switch_marker = SWITCH_MARKERS[settings.transition_point]
        if switch_marker == preview.DASH_TO_RUN_MARKER and a.pose_markers.get(switch_marker) is None:
            try:
                frame, source = read_dash_to_run(context, arma, a)
            except LookupError as error:
                self.report({'ERROR'}, f'No Dash To Run marker on {a.name}, and reading ACMD failed: {error}')
                return {'CANCELLED'}
            self.report({'INFO'}, f'Dash To Run at frame {frame} (from {source})')
        blend = preview.bake_transition(context.scene, arma, a, b, switch_marker,
                                        settings.blend_override, settings.hard_cut)
        self.report({'INFO'}, f'Blending over {blend} frames' if blend else 'Hard cut')
        return {'FINISHED'}


class SUB_OT_loop_lab_exit_preview(bpy.types.Operator):
    bl_idname = 'sub.loop_lab_exit_preview'
    bl_label = 'Exit Preview'
    bl_description = 'Restore your animation and frame range'

    @classmethod
    def poll(cls, context):
        return _previewing(context)

    def execute(self, context):
        preview.exit_preview(context.scene)
        return {'FINISHED'}


class SUB_OT_loop_lab_preset(bpy.types.Operator):
    bl_idname = 'sub.loop_lab_preset'
    bl_label = 'Transition Preset'
    bl_description = 'Fill A and B with matching actions from this file'

    preset: EnumProperty(items=[(key, label, '') for key, label in PRESET_LABELS.items()])

    def execute(self, context):
        settings = context.scene.sub_loop_lab
        a_name, b_name = pick_preset([action.name for action in bpy.data.actions], self.preset)
        if a_name is None or b_name is None:
            self.report({'WARNING'}, f'No matching actions for {PRESET_LABELS[self.preset]}')
            return {'CANCELLED'}
        settings.action_a = bpy.data.actions[a_name]
        settings.action_b = bpy.data.actions[b_name]
        # Dash -> Run is decided by game_dash, not the cancel frame or the dash's end.
        if self.preset == 'DASH_RUN':
            settings.transition_point = 'DASH_TO_RUN'
        elif settings.transition_point == 'DASH_TO_RUN':
            settings.transition_point = 'END'
        return {'FINISHED'}


class SUB_PT_loop_lab(bpy.types.Panel):
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'Ultimate'
    bl_label = 'Loop & Transition Lab'
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        return getattr(getattr(context, 'scene', None), 'sub_loop_lab', None) is not None

    def draw_header_preset(self, context):
        from ...core.ui_help import draw_panel_help
        draw_panel_help(self.layout, self)

    def draw(self, context):
        layout = self.layout
        settings = context.scene.sub_loop_lab
        if settings.preview.active:
            box = layout.box()
            box.alert = True
            box.label(text='Previewing, edits here are discarded', icon='ERROR')
            box.operator(SUB_OT_loop_lab_exit_preview.bl_idname, icon='LOOP_BACK')
        if _action(context) is None:
            layout.label(text='Select an armature with an action', icon='INFO')
            return
        self._draw_loop_check(context, layout.box(), settings)
        self._draw_transition(layout.box(), settings)
        self._draw_fixes(context, layout.box(), settings)

    def _draw_loop_check(self, context, box, settings):
        box.label(text='Loop Check', icon='FILE_REFRESH')
        column = box.column()
        column.enabled = not settings.preview.active
        action = _action(context)
        if not is_loop_name(action.name):
            column.label(text="Name doesn't look like a loop", icon='INFO')
            column.prop(settings, 'analyze_as_loop')
        report = current_report(context)
        row = column.row(align=True)
        row.operator(SUB_OT_loop_lab_analyze.bl_idname, text='Re-analyze' if report else 'Analyze')
        row.prop(settings, 'show_heatmap', toggle=True, icon='COLOR')
        if report is None:
            return
        text, icon = VERDICTS[report.verdict]
        column.label(text=text, icon=icon)
        if is_stale(context):
            column.label(text='Keys changed since analysis', icon='TIME')
        for result in [r for r in report.bones if r.score > 0.0][:MAX_LISTED_BONES]:
            row = column.row(align=True)
            row.operator(SUB_OT_loop_lab_select_bone.bl_idname, text=result.name, emboss=False).bone = result.name
            row.label(text=f'{result.rot_deg:.1f}°  {result.loc:.3f}  spin Δ{result.vel_deg:.1f}°')
        for name in report.vis_jumps:
            column.label(text=f'Visibility flips at seam: {name}', icon='HIDE_OFF')
        for (path, index), delta in report.mat_jumps:
            column.label(text=f'Material jump: {path}[{index}] Δ{delta:.3f}', icon='MATERIAL')

    def _draw_transition(self, box, settings):
        box.label(text='Transition Preview', icon='PLAY')
        grid = box.grid_flow(columns=2, align=True)
        for key, label in PRESET_LABELS.items():
            grid.operator(SUB_OT_loop_lab_preset.bl_idname, text=label).preset = key
        box.prop(settings, 'action_a')
        box.prop(settings, 'action_b')
        box.prop(settings, 'transition_point')
        if settings.transition_point == 'DASH_TO_RUN':
            action = settings.action_a
            marker = action.pose_markers.get(preview.DASH_TO_RUN_MARKER) if action else None
            row = box.row(align=True)
            row.label(text=f'Frame {marker.frame}' if marker else 'No marker yet', icon='MARKER_HLT')
            row.operator(SUB_OT_loop_lab_read_dash_to_run.bl_idname, icon='FILE_SCRIPT')
            row.operator(SUB_OT_loop_lab_set_dash_to_run_marker.bl_idname, text='', icon='MARKER')
            box.prop(settings, 'acmd_source')
        box.prop(settings, 'hard_cut')
        sub = box.row()
        sub.enabled = not settings.hard_cut
        sub.prop(settings, 'blend_override')
        box.operator(SUB_OT_loop_lab_preview_transition.bl_idname, icon='PLAY')
        row = box.row(align=True)
        row.prop(settings, 'cycles')
        row.operator(SUB_OT_loop_lab_preview_cycles.bl_idname, icon='FILE_REFRESH')

    def _draw_fixes(self, context, box, settings):
        box.label(text='Fixes', icon='MODIFIER')
        column = box.column()
        column.enabled = not settings.preview.active
        column.prop(settings, 'window_percent')
        column.prop(settings, 'reconcile_threshold')
        column.prop(settings, 'match_visibility')
        column.operator(SUB_OT_loop_lab_reconcile.bl_idname, icon='CON_FOLLOWPATH')
        column.operator(SUB_OT_loop_lab_match_tangents.bl_idname, icon='IPO_BEZIER')


class SUB_PT_loop_lab_thresholds(bpy.types.Panel):
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'Ultimate'
    bl_label = 'Thresholds'
    bl_parent_id = 'SUB_PT_loop_lab'
    bl_options = {'DEFAULT_CLOSED'}

    def draw_header_preset(self, context):
        from ...core.ui_help import draw_panel_help
        draw_panel_help(self.layout, self)

    def draw(self, context):
        settings = context.scene.sub_loop_lab
        column = self.layout.column()
        for name in ('rot_deg', 'loc_ratio', 'scale', 'vel_deg', 'vel_loc_ratio', 'minor', 'mat_ratio'):
            column.prop(settings, name)


classes = (
    preview.SUB_PG_loop_lab_preview,
    SUB_PG_loop_lab,
    SUB_OT_loop_lab_analyze,
    SUB_OT_loop_lab_select_bone,
    SUB_OT_loop_lab_reconcile,
    SUB_OT_loop_lab_match_tangents,
    SUB_OT_loop_lab_preview_cycles,
    SUB_OT_loop_lab_preview_transition,
    SUB_OT_loop_lab_exit_preview,
    SUB_OT_loop_lab_preset,
    SUB_OT_loop_lab_read_dash_to_run,
    SUB_OT_loop_lab_set_dash_to_run_marker,
    SUB_PT_loop_lab,
    SUB_PT_loop_lab_thresholds,
)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.sub_loop_lab = PointerProperty(type=SUB_PG_loop_lab)
    for handlers, handler in _handlers():
        if handler not in handlers:
            handlers.append(handler)


def _handlers():
    return (
        (bpy.app.handlers.load_post, preview.exit_stale_previews),
        (bpy.app.handlers.load_post, on_load_post),
        (bpy.app.handlers.depsgraph_update_post, invalidate_fingerprints),
    )


def unregister():
    heatmap.disable()
    _reports.clear()
    _fingerprints.clear()
    for handlers, handler in _handlers():
        if handler in handlers:
            handlers.remove(handler)
    del bpy.types.Scene.sub_loop_lab
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
