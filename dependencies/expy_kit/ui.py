from email.policy import default
import re
import typing
import bpy
from .registration import unregister_class
from bpy.props import StringProperty
from bpy.props import FloatProperty
from bpy.props import PointerProperty
from bpy.props import EnumProperty
from bpy.types import Context, Operator, Menu
from bl_operators.presets import AddPresetBase

from . import operators
from . import preset_handler
from . import properties
from ...source.core.blender_compat import is_pose_bone_selected


def menu_header(layout):
    row = layout.row()
    row.separator()

    row = layout.row()
    row.label(text="Expy Kit", icon='ARMATURE_DATA')


def object_context_options(self, context):
    layout = self.layout
    menu_header(layout)

    row = layout.row()
    row.operator(operators.CreateTransformOffset.bl_idname)


class BindingsMenu(bpy.types.Menu):
    bl_label = "Binding"
    bl_idname = "OBJECT_MT_expykit_binding_menu"

    def draw(self, context):
        layout = self.layout

        row = layout.row()
        row.operator(operators.ConstrainToArmature.bl_idname)

        row = layout.row()
        row.operator(operators.ConstraintStatus.bl_idname)

        row = layout.row()
        op = row.operator(operators.SelectConstrainedControls.bl_idname)
        op.select_type = 'constr'


class ConvertMenu(bpy.types.Menu):
    bl_label = "Conversion"
    bl_idname = "OBJECT_MT_expykit_convert_menu"

    def draw(self, context):
        layout = self.layout

        row = layout.row()
        row.operator(operators.ConvertGameFriendly.bl_idname)

        row = layout.row()
        row.operator(operators.RevertDotBoneNames.bl_idname)

        row = layout.row()
        row.operator(operators.ConvertBoneNaming.bl_idname)

        row = layout.row()
        row.operator(operators.ExtractMetarig.bl_idname)

        row = layout.row()
        row.operator(operators.CreateTransformOffset.bl_idname)


class AnimMenu(bpy.types.Menu):
    bl_label = "Animation"
    bl_idname = "OBJECT_MT_expykit_anim_menu"

    def draw(self, context):
        layout = self.layout

        row = layout.row()
        row.operator(operators.ActionRangeToScene.bl_idname)

        row = layout.row()
        row.operator(operators.BakeConstrainedActions.bl_idname)

        row = layout.row()
        row.operator_context = 'INVOKE_DEFAULT'
        row.operator(operators.RenameActionsFromFbxFiles.bl_idname)

        row = layout.row()
        row.operator(operators.AddRootMotion.bl_idname)

        row = layout.row()
        op = row.operator(operators.SelectConstrainedControls.bl_idname, text="Select Animated Controls")
        op.select_type = 'anim'


def pose_context_options(self, context):
    layout = self.layout
    menu_header(layout)

    # use an operator enum property to populate a sub-menu
    layout.menu(BindingsMenu.bl_idname)
    layout.menu(ConvertMenu.bl_idname)
    layout.menu(AnimMenu.bl_idname)

    layout.separator()


def armature_context_options(self, context):
    layout = self.layout
    menu_header(layout)

    row = layout.row()
    row.operator(operators.MergeHeadTails.bl_idname)


def action_header_buttons(self, context):
    layout = self.layout
    row = layout.row(align=True)
    row.operator(operators.ActionEndToLastKeyframe.bl_idname, icon='PREVIEW_RANGE', text='To Frame Range')


class ActionRemoveRenameData(bpy.types.Operator):
    """Remove action rename data"""
    bl_description = 'Remove action rename data'
    bl_idname = "object.expykit_remove_action_rename_data"
    bl_label = "Expy remove rename data"

    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.mode == 'POSE'
    
    def execute(self, context):
        for action in bpy.data.actions:
            action.expykit_name_candidates.clear()

        return {'FINISHED'}


class ActionMakeActive(bpy.types.Operator):
    """Apply next action and adjust timeline"""
    bl_description = 'Apply next action and adjust timeline'
    bl_idname = "object.expykit_make_action_active"
    bl_label = "Expy apply action"

    @classmethod
    def poll(cls, context):
        return context.mode == 'POSE'
    
    def execute(self, context: Context):
        ob = context.object
        to_rename = [a for a in bpy.data.actions if len(a.expykit_name_candidates) > 1 and operators.validate_actions(a, ob.path_resolve)]

        if len(to_rename) == 0:
            return {'CANCELLED'}
        
        if not ob.animation_data.action:
            action = to_rename.pop()
        else:
            try:
                idx = to_rename.index(ob.animation_data.action)
            except ValueError:
                action = to_rename.pop()
            else:
                action = to_rename[idx - 1]

        bpy.context.object.animation_data.action = action
        bpy.ops.object.expykit_action_to_range()

        return {'FINISHED'}


class ActionRenameSimple(bpy.types.Operator):
    """Rename Current Action"""
    bl_description = 'Rename Current Action'
    bl_idname = "object.expykit_rename_action_simple"
    bl_label = "Expy Action Rename"
    bl_options = {'REGISTER', 'UNDO'}

    new_name: StringProperty(default="", name="Renamed to")

    @classmethod
    def poll(cls, context):
        if not context.object:
            return None
        if context.object.type != 'ARMATURE':
            return False
        if not context.object.animation_data:
            return False
        if not context.object.animation_data.action:
            return False

        return True

    def execute(self, context):
        action = context.object.animation_data.action
        if self.new_name and action:
            action.name = self.new_name

        # remove candidate from other actions
        for other_action in bpy.data.actions:
            if other_action == action:
                continue
            idx = other_action.expykit_name_candidates.find(self.new_name)
            if idx > -1:
                other_action.expykit_name_candidates.remove(idx)
            if len(other_action.expykit_name_candidates) == 1:
                other_action.name = other_action.expykit_name_candidates[0].name

        action.expykit_name_candidates.clear()
        return {'FINISHED'}


class VIEW3D_PT_expy_rename_candidates(bpy.types.Panel):
    bl_label = "Action Name Candidates"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "Expy"
    bl_idname = "VIEW3D_PT_expy_rename_candidates"

    @classmethod
    def poll(cls, context):
        if not context.mode == 'POSE':
            return False

        try:
            next(a for a in bpy.data.actions if len(a.expykit_name_candidates) > 1)
        except StopIteration:
            return False
        
        return True

    def draw(self, context):
        layout = self.layout

        to_rename = [a for a in bpy.data.actions if len(a.expykit_name_candidates) > 1 and operators.validate_actions(a, context.object.path_resolve)]

        row = layout.row()
        row.operator(ActionMakeActive.bl_idname, text=f"Next of {len(to_rename)} actions to rename")

        action = context.object.animation_data.action
        if not action:
            return
        
        row = layout.row()
        row.label(text=action.name)
        
        for candidate in action.expykit_name_candidates:
            if candidate.name in bpy.data.actions:
                # that name has been taken
                continue

            row = layout.row()
            op = row.operator(ActionRenameSimple.bl_idname, text=candidate.name)
            op.new_name = candidate.name


class VIEW3D_PT_expy_rename_advanced(bpy.types.Panel):
    bl_label = "Advanced Options"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "Expy"

    bl_options = {'DEFAULT_CLOSED'}
    bl_parent_id = VIEW3D_PT_expy_rename_candidates.bl_idname

    @classmethod
    def poll(cls, context):
        if not context.mode == 'POSE':
            return False

        to_rename = [a for a in bpy.data.actions if len(a.expykit_name_candidates) > 1]
        return len(to_rename) > 0

    def draw(self, context):
        row = self.layout.row()
        row.operator(ActionRemoveRenameData.bl_idname, text="Remove Rename Data")


class ExecutePresetArmatureRetarget(Operator):
    """Apply a Bone Retarget Preset"""
    bl_description = 'Apply a Bone Retarget Preset'
    bl_idname = "object.expy_kit_armature_preset_apply"
    bl_label = "Apply Bone Retarget Preset"

    filepath: StringProperty(
        subtype='FILE_PATH',
        options={'SKIP_SAVE'},
    )
    menu_idname: StringProperty(
        name="Menu ID Name",
        description="ID name of the menu this was called from",
        options={'SKIP_SAVE'},
    )

    def execute(self, context):
        from os.path import basename, splitext
        filepath = self.filepath

        # change the menu title to the most recently chosen option
        preset_class = VIEW3D_MT_retarget_presets
        preset_class.bl_label = bpy.path.display_name(basename(filepath), title_case=False)

        ext = splitext(filepath)[1].lower()

        if ext not in {".py", ".xml"}:
            self.report({'ERROR'}, "Unknown file type: %r" % ext)
            return {'CANCELLED'}

        if hasattr(preset_class, "reset_cb"):
            preset_class.reset_cb(context)

        if ext == ".py":
            try:
                bpy.utils.execfile(filepath)
            except Exception as ex:
                self.report({'ERROR'}, "Failed to execute the preset: " + repr(ex))

        elif ext == ".xml":
            # Blender 5.0 made the bundled rna_xml module private by renaming
            # it to _rna_xml. Same module, same API.
            try:
                import rna_xml
            except ModuleNotFoundError:
                import _rna_xml as rna_xml
            rna_xml.xml_file_run(context,
                                 filepath,
                                 preset_class.preset_xml_map)

        if hasattr(preset_class, "post_cb"):
            preset_class.post_cb(context)

        preset_handler.validate_preset(context.object.data)

        settings = context.object.data.expykit_retarget
        preset_handler.reset_preset_names(settings)

        return {'FINISHED'}


class AddPresetArmatureRetarget(AddPresetBase, Operator):
    """Add a Bone Retarget Preset"""
    bl_description = 'Add a Bone Retarget Preset'
    bl_idname = "object.expy_kit_armature_preset_add"
    bl_label = "Add Bone Retarget Preset"
    preset_menu = "VIEW3D_MT_retarget_presets"

    # variable used for all preset values
    preset_defines = [
        "skeleton = bpy.context.object.data.expykit_retarget"
    ]

    # properties to store in the preset
    preset_values = [
        "skeleton.face",

        "skeleton.spine",
        "skeleton.right_arm",
        "skeleton.left_arm",
        "skeleton.right_leg",
        "skeleton.left_leg",

        "skeleton.left_fingers",
        "skeleton.right_fingers",

        "skeleton.right_arm_ik",
        "skeleton.left_arm_ik",

        "skeleton.right_leg_ik",
        "skeleton.left_leg_ik",

        "skeleton.custom",
        "skeleton.custom.name",
        "skeleton.root",
        "skeleton.throw",

        "skeleton.deform_preset"
    ]

    # where to store the preset
    preset_subdir = preset_handler.PRESETS_SUBDIR


class ClearArmatureRetarget(Operator):
    bl_description = 'Clear the active armature bone mappings used for retargeting'
    bl_idname = "object.expy_kit_armature_clear"
    bl_label = "Clear Retarget Settings"

    @classmethod
    def poll(cls, context):
        if not context.object:
            return False
        if context.object.type != 'ARMATURE':
            return False

        return True

    def execute(self, context):
        skeleton = context.object.data.expykit_retarget
        for setting in (skeleton.right_arm, skeleton.left_arm, skeleton.spine, skeleton.right_leg,
                        skeleton.left_leg, skeleton.right_arm_ik, skeleton.left_arm_ik,
                        skeleton.right_leg_ik, skeleton.left_leg_ik,
                        skeleton.face,
                        ):
            for k in setting.keys():
                if k == 'name':
                    continue
                try:
                    setattr(setting, k, '')
                except TypeError:
                    continue

        for settings in (skeleton.right_fingers, skeleton.left_fingers):
            for setting in [getattr(settings, k) for k in settings.keys()]:
                if k == 'name':
                    continue
                try:
                    for k in setting.keys():
                        setattr(setting, k, '')
                except AttributeError:
                    continue

        skeleton.root = ''
        skeleton.throw = ''
        skeleton.deform_preset = '--'
        skeleton.active_preset = ''
        skeleton.custom.name = ''
        skeleton.custom.entries.clear()
        skeleton.custom.ui_version += 1
        skeleton.custom.sync_all_dynamic_props()

        return {'FINISHED'}


class SetToActiveBone(Operator):
    """Set adjacent UI entry to active bone"""
    bl_description = 'Set adjacent UI entry to active bone'
    bl_idname = "object.expy_kit_set_to_active_bone"
    bl_label = "Set to Active Bone"

    attr_name: StringProperty(default="", options={'SKIP_SAVE'})
    sub_attr_name: StringProperty(default="", options={'SKIP_SAVE'})
    slot_name: StringProperty(default="", options={'SKIP_SAVE'})
    attr_ptr = PointerProperty(type=properties.RetargetBase)

    @classmethod
    def poll(cls, context):
        if not context.active_pose_bone:
            return False
        if not context.object:
            return False
        if context.object.type != 'ARMATURE':
            return False
        return True

    def execute(self, context):
        if not self.attr_name:
            return {'FINISHED'}

        skeleton = context.object.data.expykit_retarget
        active_bone_name = context.active_pose_bone.name

        if not self.slot_name:
            if self.attr_name in {'root', 'throw'}:
                setattr(skeleton, self.attr_name, active_bone_name)
                self.report({'INFO'}, f"Set {self.attr_name} bone to '{active_bone_name}'")
            
            return {'FINISHED'}

        try:
            rig_grp = getattr(skeleton, self.attr_name)
        except AttributeError:
            self.report({'WARNING'}, f"Could not find attribute '{self.attr_name}'")
            return {'FINISHED'}
        else:
            if self.sub_attr_name:
                rig_grp = getattr(rig_grp, self.sub_attr_name)
                
            setattr(rig_grp, self.slot_name, active_bone_name)
            self.report({'INFO'}, f"Set {self.slot_name} to '{active_bone_name}'")

        return {'FINISHED'}


class SetToActiveBoneHelpText(bpy.types.Operator):
    """Show information about the Set to Active Bone functionality"""
    bl_description = 'Show information about the Set to Active Bone functionality'
    bl_idname = "object.expy_kit_active_bone_help"
    bl_label = "Set to Active Bone Help"
    
    def execute(self, context):
        self.report({'INFO'}, "Select a bone in pose mode, then click the eyedropper buttons next to bone fields to assign it")
        return {'FINISHED'}
    
    def invoke(self, context, event):
        return context.window_manager.invoke_popup(self, width=400)
    
    def draw(self, context):
        layout = self.layout
        box = layout.box()
        col = box.column()
        col.label(text="How to use 'Set to Active Bone':", icon='INFO')
        col.separator()
        col.label(text="1. Select an armature and go to Pose Mode")
        col.label(text="2. Select/activate the bone you want to assign")
        col.label(text="3. Click the eyedropper button next to any bone field")
        col.label(text="4. The active bone will be assigned to that field")
        col.separator()
        col.label(text="Look for the eyedropper icons throughout the interface!")


_SIDE_SWAP = {'left': 'right', 'right': 'left', 'l': 'r', 'r': 'l', '左': '右', '右': '左'}
_SIDE_TOKEN = re.compile(
    r'(?i:left|right)|[左右]|(?<![a-zA-Z])[LRlr](?=[^a-zA-Z]|[A-Z]|$)|[LR](?=\d*(?:[._ -]|$))')


def _opposite_names(name):
    # Blender handles standard .L/.R names, including duplicate number suffixes.
    yield bpy.utils.flip_name(name)
    # Also handle namespaces, Mixamo, and Smash names like FingerL11.
    for match in reversed(list(_SIDE_TOKEN.finditer(name))):
        token = match.group()
        opposite = _SIDE_SWAP[token.lower()]
        if token.isupper():
            opposite = opposite.upper()
        elif token.istitle():
            opposite = opposite.title()
        yield name[:match.start()] + opposite + name[match.end():]


def _mirrored_bone(bones, by_lower, source, tolerance):
    for name in _opposite_names(source.name):
        if name == source.name:
            continue
        partner = bones.get(name) or by_lower.get(name.lower())
        if partner and partner != source:
            return partner

    # Unnamed pairs can be slightly asymmetric. Require both endpoints to fit
    # and leave coincident candidates for the user to disambiguate.
    head, tail = source.head_local.copy(), source.tail_local.copy()
    head.x, tail.x = -head.x, -tail.x
    limit = max(tolerance, source.length * 0.05)
    best, distance = None, float('inf')
    for bone in bones:
        if bone == source or (bone.head_local.x + bone.tail_local.x) * (head.x + tail.x) <= 0:
            continue
        error = max((bone.head_local - head).length, (bone.tail_local - tail).length)
        if error > limit:
            continue
        if error < distance:
            best, distance = bone, error
        elif error == distance:
            best = None
    return best


class MirrorSettings(Operator):
    """Mirror Settings to the other side"""
    bl_description = 'Mirror Settings to the other side'
    bl_idname = "object.expy_kit_settings_mirror"
    bl_label = "Mirror Skeleton Mapping"
    bl_options = {'REGISTER', 'UNDO'}

    src_setting: StringProperty(default="", options={'SKIP_SAVE'})
    trg_setting: StringProperty(default="", options={'SKIP_SAVE'})

    tolerance: FloatProperty(default=0.001)

    @classmethod
    def poll(cls, context):
        ob = context.object
        return ob is not None and ob.type == 'ARMATURE' and hasattr(ob.data, 'expykit_retarget')

    def execute(self, context):
        data = context.object.data
        skeleton = data.expykit_retarget
        src = getattr(skeleton, self.src_setting, None)
        dst = getattr(skeleton, self.trg_setting, None)
        if src is None or dst is None:
            return {'CANCELLED'}

        by_lower = {}
        for bone in data.bones:
            key = bone.name.lower()
            by_lower[key] = bone if key not in by_lower else None

        if self.src_setting.endswith('_fingers'):
            groups = [(getattr(src, finger), getattr(dst, finger), ('a', 'b', 'c'))
                      for finger in ('thumb', 'index', 'middle', 'ring', 'pinky')]
        else:
            slots = [prop.identifier for prop in src.bl_rna.properties
                     if prop.type == 'STRING' and prop.identifier != 'name']
            groups = [(src, dst, slots)]

        copied = 0
        skipped = []
        for source, target, slots in groups:
            for slot in slots:
                name = getattr(source, slot)
                if not name:
                    continue
                bone = data.bones.get(name)
                partner = bone and _mirrored_bone(data.bones, by_lower, bone, self.tolerance)
                if partner:
                    setattr(target, slot, partner.name)
                    copied += 1
                else:
                    skipped.append(name)

        if skipped:
            self.report({'WARNING'}, f'Copied {copied}, skipped {len(skipped)} unmatched bones including {skipped[0]}')
        elif not copied:
            self.report({'WARNING'}, 'Map bones on the source side first')
        return {'FINISHED'} if copied else {'CANCELLED'}


class VIEW3D_MT_retarget_presets(Menu):
    bl_label = "Retarget Presets"
    preset_subdir = AddPresetArmatureRetarget.preset_subdir
    preset_operator = ExecutePresetArmatureRetarget.bl_idname
    draw = Menu.draw_preset


class BindFromPanelSelection(bpy.types.Operator):
    """Constrain to armature selected in panel"""
    bl_description = 'Constrain to armature selected in panel'
    bl_idname = "object.expy_kit_bind_from_panel"
    bl_label = "Bind Armatures"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.mode == 'POSE' and context.scene.expykit_bind_to and context.object != context.scene.expykit_bind_to
    
    def execute(self, context: Context):
        for ob in context.selected_objects:
            ob.select_set(ob == context.object)
        
        context.scene.expykit_bind_to.select_set(True)
        context.view_layer.objects.active = context.scene.expykit_bind_to
        bpy.ops.object.mode_set(mode='POSE')

        if context.scene.expykit_bind_to.animation_data.action:
            # TODO: this should be in the constrain operator
            bpy.ops.object.expykit_action_to_range()
        
        bpy.ops.armature.expykit_constrain_to_armature('INVOKE_DEFAULT', force_dialog=True)

        return {'FINISHED'}


class VIEW3D_PT_BindPanel(bpy.types.Panel):
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "Expy"
    bl_label = "Bind To"

    @classmethod
    def poll(cls, context):
        return context.mode == 'POSE'

    def draw(self, context):
        layout = self.layout
        layout.prop(context.scene, 'expykit_bind_to', text="")

        layout.operator(BindFromPanelSelection.bl_idname)


class RetargetBasePanel:
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "Expy"

    @classmethod
    def poll(cls, context):
        return context.mode == 'POSE'

    def sided_rows(self, ob, limbs, bone_names, suffix=""):
        split = self.layout.split()

        labels = None
        side = 'right'
        for group in limbs:
            attr_tokens = [side, group.name]
            attr_suffix = suffix.strip(' ').lower()
            if attr_suffix:
                attr_tokens.append(attr_suffix)

            attr_name = '_'.join(attr_tokens)
            
            col = split.column()
            row = col.row()
            if not labels:
                row.label(text=side.title())
                labels = split.column()
                row = labels.row()

                mirror_props = row.operator(MirrorSettings.bl_idname, text="<--")
                mirror_props.trg_setting = attr_name

                mirror_props_2 = row.operator(MirrorSettings.bl_idname, text="-->")
                mirror_props_2.src_setting = attr_name
                side = 'left'
            else:
                mirror_props.src_setting = attr_name
                mirror_props_2.trg_setting = attr_name
                row.label(text=side.title())

            for k in bone_names:
                bsplit = col.split(factor=0.80)
                bsplit.prop_search(group, k, ob.data, "bones", text="")

                props = bsplit.operator(SetToActiveBone.bl_idname, text="", icon='EYEDROPPER')
                props.attr_name = attr_name
                props.slot_name = k

        bone_labels = {'shoulder': 'Clavicle', 'arm': 'Shoulder', 'forearm': 'Arm', 'upleg': 'Leg', 'leg': 'Knee'}
        for k in bone_names:
            row = labels.row()
            label_text = bone_labels.get(k, k.title()) + suffix.title()
            row.label(text=label_text)


class VIEW3D_PT_expy_retarget(RetargetBasePanel, bpy.types.Panel):
    bl_label = "Expy Mapping"

    def draw(self, context):
        layout = self.layout

        # Add help button for active bone functionality
        row = layout.row()
        row.operator(SetToActiveBoneHelpText.bl_idname, text="How to Set Active Bone", icon='HELP')
        layout.separator()

        split = layout.split(factor=0.75)
        split.menu(VIEW3D_MT_retarget_presets.__name__, text=VIEW3D_MT_retarget_presets.bl_label)
        row = split.row(align=True)
        row.operator(AddPresetArmatureRetarget.bl_idname, text="+")
        row.operator(AddPresetArmatureRetarget.bl_idname, text="-").remove_active = True


class VIEW3D_PT_expy_retarget_face(RetargetBasePanel, bpy.types.Panel):
    bl_label = "Face"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        ob = context.object
        layout = self.layout
        
        if not ob or not ob.data or ob.type != 'ARMATURE' or not hasattr(ob.data, 'expykit_retarget'):
            return

        skeleton = ob.data.expykit_retarget

        bsplit = layout.split(factor=0.80)
        bsplit.prop_search(skeleton.face, "jaw", ob.data, "bones", text="Jaw")
        props = bsplit.operator(SetToActiveBone.bl_idname, text="", icon='EYEDROPPER')
        props.attr_name = 'face'
        props.slot_name = 'jaw'

        split = layout.split()
        col = split.column()
        col.label(text="Right")

        bsplit = col.split(factor=0.80)
        col = bsplit.column()
        col.prop_search(skeleton.face, "right_eye", ob.data, "bones", text="")
        col.prop_search(skeleton.face, "right_upLid", ob.data, "bones", text="")

        col = bsplit.column()
        eye_props = col.operator(SetToActiveBone.bl_idname, text="", icon='EYEDROPPER')
        eye_props.attr_name = 'face'
        eye_props.slot_name = 'right_eye'

        eye_props = col.operator(SetToActiveBone.bl_idname, text="", icon='EYEDROPPER')
        eye_props.attr_name = 'face'
        eye_props.slot_name = 'right_upLid'

        col = split.column()
        col.label(text="")
        col.label(text="Eye")
        col.label(text="Up Lid")

        col = split.column()
        col.label(text="Left")

        bsplit = col.split(factor=0.80)
        col = bsplit.column()
        col.prop_search(skeleton.face, "left_eye", ob.data, "bones", text="")
        col.prop_search(skeleton.face, "left_upLid", ob.data, "bones", text="")

        col = bsplit.column()
        eye_props = col.operator(SetToActiveBone.bl_idname, text="", icon='EYEDROPPER')
        eye_props.attr_name = 'face'
        eye_props.slot_name = 'left_eye'

        eye_props = col.operator(SetToActiveBone.bl_idname, text="", icon='EYEDROPPER')
        eye_props.attr_name = 'face'
        eye_props.slot_name = 'left_upLid'

        row = layout.row()
        row.prop(skeleton.face, "super_copy", text="As Rigify Super Copy")


class VIEW3D_PT_expy_retarget_fingers(RetargetBasePanel, bpy.types.Panel):
    bl_label = "Fingers"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        ob = context.object
        layout = self.layout
        
        if not ob or not ob.data or ob.type != 'ARMATURE' or not hasattr(ob.data, 'expykit_retarget'):
            return

        skeleton = ob.data.expykit_retarget
        
        sides = "right", "left"
        split = layout.split()
        finger_bones = ('a', 'b', 'c')
        fingers = ('thumb', 'index', 'middle', 'ring', 'pinky')
        m_props = []
        for side, group in zip(sides, [skeleton.right_fingers, skeleton.left_fingers]):
            col = split.column()
            m_props.append(col.operator(MirrorSettings.bl_idname, text="<--" if side == 'right' else "-->"))

            for k in fingers:
                if k == 'name':  # skip Property Group name
                    continue
                row = col.row()
                row.label(text=" ".join((side, k)).title())
                finger = getattr(group, k)
                for slot in finger_bones:
                    bsplit = col.split(factor=0.80)
                    bsplit.prop_search(finger, slot, ob.data, "bones", text="")
                    
                    f_props = bsplit.operator(SetToActiveBone.bl_idname, text="", icon='EYEDROPPER')
                    f_props.attr_name = '_'.join([side, group.name])
                    f_props.sub_attr_name = k
                    f_props.slot_name = slot

        m_props[0].trg_setting = "right_fingers"
        m_props[0].src_setting = "left_fingers"

        m_props[1].trg_setting = "left_fingers"
        m_props[1].src_setting = "right_fingers"


class VIEW3D_PT_expy_retarget_arms_IK(RetargetBasePanel, bpy.types.Panel):
    bl_label = "Arms IK"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        ob = context.object
        layout = self.layout
        
        if not ob or not ob.data or ob.type != 'ARMATURE' or not hasattr(ob.data, 'expykit_retarget'):
            return

        skeleton = ob.data.expykit_retarget
        arm_bones = ('shoulder', 'arm', 'forearm', 'hand')

        self.sided_rows(ob, (skeleton.right_arm_ik, skeleton.left_arm_ik), arm_bones, suffix=" IK")


class VIEW3D_PT_expy_retarget_arms(RetargetBasePanel, bpy.types.Panel):
    bl_label = "Arms"

    def draw(self, context):
        ob = context.object
        layout = self.layout
        
        if not ob or not ob.data or ob.type != 'ARMATURE' or not hasattr(ob.data, 'expykit_retarget'):
            return

        skeleton = ob.data.expykit_retarget

        row = layout.row()
        row.prop(ob.data, "expykit_twist_on", text="Display Twist Bones")
        
        if ob.data.expykit_twist_on:
            arm_bones = ('shoulder', 'arm', 'arm_twist', 'arm_twist_02', 'forearm', 'forearm_twist', 'forearm_twist_02', 'hand')
        else:
            arm_bones = ('shoulder', 'arm', 'forearm', 'hand')

        self.sided_rows(ob, (skeleton.right_arm, skeleton.left_arm), arm_bones)


class VIEW3D_PT_expy_retarget_spine(RetargetBasePanel, bpy.types.Panel):
    bl_label = "Core"

    def draw(self, context):
        ob = context.object
        layout = self.layout
        
        if not ob or not ob.data or ob.type != 'ARMATURE' or not hasattr(ob.data, 'expykit_retarget'):
            return

        skeleton = ob.data.expykit_retarget

        for slot in ('head', 'neck', 'spine2', 'spine1', 'spine', 'hips'):
            split = layout.split(factor=0.80)
            slot_labels = {'spine2': 'Bust', 'spine1': 'Waist', 'spine': 'Lower Spine'}
            split.prop_search(skeleton.spine, slot, ob.data, "bones", text=slot_labels.get(slot, slot.title()))
            props = split.operator(SetToActiveBone.bl_idname, text="", icon='EYEDROPPER')
            props.attr_name = 'spine'
            props.slot_name = slot


class VIEW3D_PT_expy_retarget_leg_IK(RetargetBasePanel, bpy.types.Panel):
    bl_label = "Legs IK"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        ob = context.object
        
        if not ob or not ob.data or ob.type != 'ARMATURE' or not hasattr(ob.data, 'expykit_retarget'):
            return

        skeleton = ob.data.expykit_retarget
        
        leg_bones = ('upleg', 'leg', 'foot', 'toe')
        self.sided_rows(ob, (skeleton.right_leg_ik, skeleton.left_leg_ik), leg_bones, suffix=" IK")


class VIEW3D_PT_expy_retarget_leg(RetargetBasePanel, bpy.types.Panel):
    bl_label = "Legs"

    def draw(self, context):
        ob = context.object
        
        if not ob or not ob.data or ob.type != 'ARMATURE' or not hasattr(ob.data, 'expykit_retarget'):
            return

        skeleton = ob.data.expykit_retarget

        row = self.layout.row(align=True)
        row.prop(ob.data, "expykit_twist_on", text="Display Twist Bones")

        if ob.data.expykit_twist_on:
            leg_bones = ('upleg', 'upleg_twist', 'upleg_twist_02', 'leg', 'leg_twist', 'leg_twist_02', 'foot', 'toe')
        else:
            leg_bones = ('upleg', 'leg', 'foot', 'toe')

        self.sided_rows(ob, (skeleton.right_leg, skeleton.left_leg), leg_bones)


class VIEW3D_PT_expy_retarget_root(RetargetBasePanel, bpy.types.Panel):
    bl_label = "Root"

    def draw(self, context):
        ob = context.object
        layout = self.layout
        
        if not ob or not ob.data or ob.type != 'ARMATURE' or not hasattr(ob.data, 'expykit_retarget'):
            return

        skeleton = ob.data.expykit_retarget

        split = layout.split(factor=0.80)
        split.prop_search(skeleton, 'root', ob.data, "bones", text="Root")
        s_props = split.operator(SetToActiveBone.bl_idname, text="", icon='EYEDROPPER')
        s_props.attr_name = 'root'
        s_props.sub_attr_name = ''

        split = layout.split(factor=0.80)
        split.prop_search(skeleton, 'throw', ob.data, "bones", text="Throw")
        t_props = split.operator(SetToActiveBone.bl_idname, text="", icon='EYEDROPPER')
        t_props.attr_name = 'throw'
        t_props.sub_attr_name = ''

        layout.separator()
        row = layout.row()
        row.prop(skeleton, 'deform_preset')

        row = layout.row()
        row.operator(ClearArmatureRetarget.bl_idname, text="Clear All")


def poll_armature_bind_to(self, object):
    return object != bpy.context.object and object.type == 'ARMATURE'


def _selected_custom_bones(context):
    obj = context.active_object
    if obj is None or obj.type != 'ARMATURE' or obj.mode != 'POSE':
        return []
    return sorted((bone for bone in obj.pose.bones if is_pose_bone_selected(bone)), key=lambda bone: bone.name)


class AddCustomBone(bpy.types.Operator):
    """Add a bone to the custom bone list"""
    bl_description = 'Add a bone to the custom bone list'
    bl_idname = "object.expy_kit_add_custom_bone"
    bl_label = "Add Custom Bone"
    bl_options = {'REGISTER', 'UNDO'}
    
    identifier: StringProperty(name="Identifier", default="custom_bone",
                              description="A unique identifier for this custom bone")
    
    @classmethod
    def poll(cls, context):
        return bool(_selected_custom_bones(context) or (
            context.active_object and context.active_object.type == 'ARMATURE' and context.active_pose_bone
        ))

    def execute(self, context):
        skeleton = context.active_object.data.expykit_retarget
        custom = skeleton.custom
        selected = _selected_custom_bones(context)
        bones = selected if len(selected) > 1 else [context.active_pose_bone]
        if not all(bones):
            self.report({'ERROR'}, "No active bone")
            return {'CANCELLED'}
        for bone in bones:
            identifier = self._clean_identifier(bone.name if len(selected) > 1 else self.identifier)
            if not custom.add_bone(identifier, bone.name):
                self.report({'ERROR'}, f"Failed to add custom bone '{identifier}'")
                return {'CANCELLED'}
        self.report({'INFO'}, f"Added {len(bones)} custom bone(s)")

        for window in context.window_manager.windows:
            for area in window.screen.areas:
                area.tag_redraw()
        return {'FINISHED'}

    @staticmethod
    def _clean_identifier(identifier):
        return identifier.lower().replace(" ", "_").replace("-", "_").replace(".", "_")
    
    def invoke(self, context, event):
        if len(_selected_custom_bones(context)) > 1:
            return self.execute(context)
        if context.active_pose_bone:
            self.identifier = self._clean_identifier(context.active_pose_bone.name)
        return context.window_manager.invoke_props_dialog(self)


class RemoveCustomBone(bpy.types.Operator):
    """Remove a custom bone"""
    bl_description = 'Remove a custom bone'
    bl_idname = "object.expy_kit_remove_custom_bone"
    bl_label = "Remove Custom Bone"
    bl_options = {'REGISTER', 'UNDO'}
    
    identifier: StringProperty()
    
    @classmethod
    def poll(cls, context):
        return context.active_object and context.active_object.type == 'ARMATURE'
    
    def execute(self, context):
        skeleton = context.active_object.data.expykit_retarget
        if skeleton.custom.remove_bone(self.identifier):
            self.report({'INFO'}, f"Removed custom bone '{self.identifier}'")
        else:
            self.report({'ERROR'}, f"Could not find custom bone '{self.identifier}'")

        for window in context.window_manager.windows:
            for area in window.screen.areas:
                area.tag_redraw()
        return {'FINISHED'}


class VIEW3D_PT_expy_retarget_custom(RetargetBasePanel, bpy.types.Panel):
    bl_label = "Custom Bones"
    bl_options = {'DEFAULT_CLOSED'}
    
    def draw(self, context):
        layout = self.layout
        ob = context.active_object
        skeleton = ob.data.expykit_retarget
        custom = skeleton.custom

        row = layout.row()
        label = "Add Selected Bones" if len(_selected_custom_bones(context)) > 1 else "Add Active Bone"
        row.operator("object.expy_kit_add_custom_bone", text=label)

        row = layout.row()
        row.label(text="Custom bones with the same identifier will be matched when binding")

        _ = custom.ui_version

        if custom.entries:
            box = layout.box()
            row = box.row()
            row.label(text="Custom Bones:")

            for item in custom.entries:
                row = box.row(align=True)
                split = row.split(factor=0.35, align=True)
                split.prop(item, "identifier", text="")
                split.prop_search(item, "bone", ob.data, "bones", text="")

                remove_op = row.operator("object.expy_kit_remove_custom_bone", text="", icon='X')
                remove_op.identifier = item.identifier
        else:
            for identifier, bone_name in custom.get_bones():
                row = layout.row(align=True)
                row.label(text=identifier)
                row.label(text=bone_name)
                remove_op = row.operator("object.expy_kit_remove_custom_bone", text="", icon='X')
                remove_op.identifier = identifier


def register_classes():
    bpy.types.Scene.expykit_bind_to = bpy.props.PointerProperty(type=bpy.types.Object,
                                                                name="Bind To",
                                                                poll=poll_armature_bind_to,
                                                                description="This armature will drive another one.")
                                                         
    bpy.utils.register_class(VIEW3D_MT_retarget_presets)
    bpy.utils.register_class(AddPresetArmatureRetarget)
    bpy.utils.register_class(ExecutePresetArmatureRetarget)
    bpy.utils.register_class(ClearArmatureRetarget)
    bpy.utils.register_class(SetToActiveBone)
    bpy.utils.register_class(SetToActiveBoneHelpText)
    bpy.utils.register_class(MirrorSettings)

    bpy.utils.register_class(AddCustomBone)
    bpy.utils.register_class(RemoveCustomBone)

    bpy.utils.register_class(ActionRenameSimple)
    bpy.utils.register_class(ActionMakeActive)
    bpy.utils.register_class(ActionRemoveRenameData)
    bpy.utils.register_class(VIEW3D_PT_expy_rename_candidates)
    bpy.utils.register_class(VIEW3D_PT_expy_rename_advanced)

    bpy.utils.register_class(BindingsMenu)
    bpy.utils.register_class(ConvertMenu)
    bpy.utils.register_class(AnimMenu)

    bpy.utils.register_class(VIEW3D_PT_BindPanel)
    bpy.utils.register_class(BindFromPanelSelection)

    bpy.utils.register_class(VIEW3D_PT_expy_retarget)
    bpy.utils.register_class(VIEW3D_PT_expy_retarget_face)
    bpy.utils.register_class(VIEW3D_PT_expy_retarget_custom)
    bpy.utils.register_class(VIEW3D_PT_expy_retarget_fingers)
    bpy.utils.register_class(VIEW3D_PT_expy_retarget_arms_IK)
    bpy.utils.register_class(VIEW3D_PT_expy_retarget_arms)
    bpy.utils.register_class(VIEW3D_PT_expy_retarget_spine)
    bpy.utils.register_class(VIEW3D_PT_expy_retarget_leg_IK)
    bpy.utils.register_class(VIEW3D_PT_expy_retarget_leg)
    bpy.utils.register_class(VIEW3D_PT_expy_retarget_root)

    bpy.types.VIEW3D_MT_object_context_menu.append(object_context_options)
    bpy.types.VIEW3D_MT_pose_context_menu.append(pose_context_options)
    
    # Try to register armature context menu - may not exist in all Blender versions
    try:
        bpy.types.ARMATURE_MT_context_menu.append(armature_context_options)
    except AttributeError:
        # ARMATURE_MT_context_menu doesn't exist in this Blender version
        pass
    
    # Add to Dope Sheet header (timeline controls)
    bpy.types.DOPESHEET_HT_header.append(action_header_buttons)


def unregister_classes():
    # Remove from Dope Sheet header
    bpy.types.DOPESHEET_HT_header.remove(action_header_buttons)
    
    # Try to remove armature context menu - may not exist in all Blender versions
    try:
        bpy.types.ARMATURE_MT_context_menu.remove(armature_context_options)
    except AttributeError:
        # ARMATURE_MT_context_menu doesn't exist in this Blender version
        pass
    
    bpy.types.VIEW3D_MT_pose_context_menu.remove(pose_context_options)
    bpy.types.VIEW3D_MT_object_context_menu.remove(object_context_options)

    unregister_class(VIEW3D_PT_expy_retarget_root)
    unregister_class(VIEW3D_PT_expy_retarget_leg)
    unregister_class(VIEW3D_PT_expy_retarget_leg_IK)
    unregister_class(VIEW3D_PT_expy_retarget_spine)
    unregister_class(VIEW3D_PT_expy_retarget_arms)
    unregister_class(VIEW3D_PT_expy_retarget_arms_IK)
    unregister_class(VIEW3D_PT_expy_retarget_fingers)
    unregister_class(VIEW3D_PT_expy_retarget_custom)
    unregister_class(VIEW3D_PT_expy_retarget_face)
    unregister_class(VIEW3D_PT_expy_retarget)

    unregister_class(BindFromPanelSelection)
    unregister_class(VIEW3D_PT_BindPanel)

    unregister_class(AnimMenu)
    unregister_class(ConvertMenu)
    unregister_class(BindingsMenu)

    unregister_class(VIEW3D_PT_expy_rename_advanced)
    unregister_class(VIEW3D_PT_expy_rename_candidates)
    unregister_class(ActionRemoveRenameData)
    unregister_class(ActionMakeActive)
    unregister_class(ActionRenameSimple)

    unregister_class(RemoveCustomBone)
    unregister_class(AddCustomBone)

    unregister_class(MirrorSettings)
    unregister_class(SetToActiveBone)
    unregister_class(SetToActiveBoneHelpText)
    unregister_class(ClearArmatureRetarget)
    unregister_class(ExecutePresetArmatureRetarget)
    unregister_class(AddPresetArmatureRetarget)
    unregister_class(VIEW3D_MT_retarget_presets)

    del bpy.types.Scene.expykit_bind_to

