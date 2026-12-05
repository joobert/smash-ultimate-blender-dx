import bpy
from bpy.types import Operator
from bpy.props import BoolProperty

from ..fcurve_compat import action_frame_range_safe, action_matches_armature, get_fcurves
from ...core.blender_compat import assign_action

# Global variable to track the last checked object
_last_checked_object = None

# Global variables to track the last action to detect dropdown changes
_last_action = None
_last_action_armature = None
_applying_action = False

_sequence_operator = None
_addon_keymaps = []


def get_armature_actions(armature):
    """Return this armature's playable actions in stable name order."""
    if armature is None or armature.type != 'ARMATURE':
        return []
    from ..layers import anim_layers_compat as layers
    # Actions playing on upper Animation Layers are edits, not motions.
    upper = layers.upper_layer_actions(armature)
    armature_bones = {bone.name for bone in armature.data.bones}
    actions = [
        action for action in bpy.data.actions
        if "SAP" not in action.name
        and "_old" not in action.name
        and action not in upper
        and action_matches_armature(action, armature, armature_bones=armature_bones)
    ]
    return sorted(actions, key=lambda action: action.name.casefold())


def current_armature_action(armature):
    from ..layers import anim_layers_compat as layers
    if layers.anim_layers_enabled(armature):
        return layers.base_action(armature)
    return armature.animation_data.action if armature.animation_data else None


def _sync_frame_end_for_action(scene, action):
    """Adjust the scene's last frame to match the selected action's frame range."""
    if scene is None or action is None:
        return None
    start, end = action_frame_range_safe(action)
    if scene.frame_start > end:
        scene.frame_start = start
    if scene.frame_end != end:
        scene.frame_end = end
    return start, end


def _tag_dopesheet_areas_redraw(context):
    wm = getattr(context, 'window_manager', None)
    if wm is None:
        return
    for window in wm.windows:
        screen = window.screen
        if screen is None:
            continue
        for area in screen.areas:
            if area.type in {'DOPESHEET_EDITOR', 'TIMELINE'}:
                area.tag_redraw()


def apply_armature_action(context, armature, action, *, jump_to_start=True, autoplay=True):
    global _last_action, _last_action_armature, _applying_action
    _applying_action = True
    try:
        from ..layers import anim_layers_compat as layers
        if layers.anim_layers_enabled(armature):
            # Swap the base layer; NLA and the other layers stay on.
            layers.set_layer_action(armature, 0, action)
            sap = bpy.data.actions.get(f"{armature.name} {action.name} SAP Data")
            if sap is not None:
                from ..layers import data_layers
                data_layers.set_layer_data_action(armature, 0, sap)
        else:
            if armature.animation_data is None:
                armature.animation_data_create()
            if armature.animation_data.use_nla:
                armature.animation_data.use_nla = False
            assign_action(armature.animation_data, action)

        _last_action = action
        _last_action_armature = armature
        reset_unanimated_bones_to_rest(armature, action, update_view_layer=not jump_to_start)
        start, end = action_frame_range_safe(action)
        scene = context.scene
        if end > scene.frame_end:
            if scene.frame_end != end:
                scene.frame_end = end
            if scene.frame_start != start:
                scene.frame_start = start
        else:
            if scene.frame_start != start:
                scene.frame_start = start
            if scene.frame_end != end:
                scene.frame_end = end
        if jump_to_start:
            scene.frame_set(start)
        screen = context.screen
        if autoplay and screen is not None and not screen.is_animation_playing:
            bpy.ops.screen.animation_play()
        return start, end
    finally:
        _applying_action = False


def cycle_armature_action(context, direction):
    armature = context.object or context.active_object
    if armature is None or armature.type != 'ARMATURE':
        return None
    actions = get_armature_actions(armature)
    if not actions:
        return None
    current = current_armature_action(armature)
    if current in actions:
        index = actions.index(current)
        next_index = (index + direction) % len(actions)
    else:
        next_index = 0 if direction > 0 else len(actions) - 1
    action = actions[next_index]
    apply_armature_action(context, armature, action)
    return action


def _reset_pose_bone_to_rest(bone):
    loc = bone.location
    if loc.x != 0.0 or loc.y != 0.0 or loc.z != 0.0:
        bone.location = (0.0, 0.0, 0.0)

    rot_mode = bone.rotation_mode
    if rot_mode == 'QUATERNION':
        rot = bone.rotation_quaternion
        if rot.w != 1.0 or rot.x != 0.0 or rot.y != 0.0 or rot.z != 0.0:
            bone.rotation_quaternion = (1.0, 0.0, 0.0, 0.0)
    elif rot_mode == 'AXIS_ANGLE':
        rot = bone.rotation_axis_angle
        if rot[0] != 0.0 or rot[1] != 0.0 or rot[2] != 1.0 or rot[3] != 0.0:
            bone.rotation_axis_angle = (0.0, 0.0, 1.0, 0.0)
    else:
        rot = bone.rotation_euler
        if rot.x != 0.0 or rot.y != 0.0 or rot.z != 0.0:
            bone.rotation_euler = (0.0, 0.0, 0.0)

    scale = bone.scale
    if scale.x != 1.0 or scale.y != 1.0 or scale.z != 1.0:
        bone.scale = (1.0, 1.0, 1.0)


def reset_unanimated_bones_to_rest(armature, action, *, update_view_layer=True):
    """
    Reset bones that are not animated in the given action to their rest positions.
    Writes directly to pose bones without switching modes (avoiding undo snapshots).
    """
    try:
        if armature is None or armature.pose is None:
            return

        fcurves = get_fcurves(action) if action else []
        if not action or not fcurves:
            for bone in armature.pose.bones:
                if bone.name.endswith("_RET"):
                    continue
                _reset_pose_bone_to_rest(bone)
            if update_view_layer:
                bpy.context.view_layer.update()
            return

        animated_bones = set()
        for fcurve in fcurves:
            dp = fcurve.data_path
            if dp.startswith('pose.bones["'):
                end_quote = dp.find('"', 12)
                if end_quote != -1:
                    animated_bones.add(dp[12:end_quote])

        for bone in armature.pose.bones:
            if bone.name not in animated_bones:
                if bone.name.endswith("_RET"):
                    continue
                _reset_pose_bone_to_rest(bone)

        if update_view_layer:
            bpy.context.view_layer.update()

    except Exception as e:
        print(f"Error in reset_unanimated_bones_to_rest: {e}")


def handle_action_change(context, *, sync_frame_range=False):
    """
    Handle action changes from the UI dropdown menu.
    """
    global _last_action, _last_action_armature

    try:
        from ..layers import anim_layers_compat as layers
        armature = getattr(context, 'active_object', None)
        if (armature and
            armature.type == 'ARMATURE' and
            armature.animation_data and
            # With Animation Layers the NLA poses every layer's bones; the
            # tweaked layer's action is not the whole motion.
            not layers.anim_layers_enabled(armature)):

            current_action = armature.animation_data.action
            if armature != _last_action_armature:
                _last_action_armature = armature
                _last_action = current_action
                return

            if current_action != _last_action:
                _last_action = current_action
                if current_action:
                    if sync_frame_range:
                        _sync_frame_end_for_action(context.scene, current_action)
                        _tag_dopesheet_areas_redraw(context)
                    reset_unanimated_bones_to_rest(armature, current_action, update_view_layer=not sync_frame_range)
                else:
                    reset_unanimated_bones_to_rest(armature, None, update_view_layer=not sync_frame_range)

    except Exception as e:
        print(f"Error in handle_action_change: {e}")


def _on_animation_scroll_depsgraph_update(scene, _depsgraph=None):
    """Adjust scene end frame when the user picks an action from the list while Animation Scroll is on."""
    if _applying_action or not SUB_OP_animation_scroll_modal._running:
        return
    context = bpy.context
    if getattr(context, 'scene', None) is None:
        return
    handle_action_change(context, sync_frame_range=True)


def _install_action_change_handler():
    handlers = bpy.app.handlers.depsgraph_update_post
    if _on_animation_scroll_depsgraph_update not in handlers:
        handlers.append(_on_animation_scroll_depsgraph_update)


def _remove_action_change_handler():
    handlers = bpy.app.handlers.depsgraph_update_post
    if _on_animation_scroll_depsgraph_update in handlers:
        handlers.remove(_on_animation_scroll_depsgraph_update)


def _is_action_selector_property(prop_info):
    """True when ``context.property`` points to the Action ID selector widget."""
    if not prop_info:
        return False
    try:
        owner, data_path, _index = prop_info
    except (TypeError, ValueError):
        return False
    if not isinstance(data_path, str):
        return False
    if isinstance(owner, bpy.types.Action):
        return data_path in {'name', 'use_fake_user'}
    return data_path == 'action' or data_path.endswith('.action')


def _is_action_selector_context(context):
    """True when the hovered UI widget is part of the Action Editor's Action selector box."""
    if _is_action_selector_property(getattr(context, 'property', None)):
        return True

    btn_ptr = getattr(context, 'button_pointer', None)
    btn_prop = getattr(context, 'button_prop', None)
    if isinstance(btn_ptr, bpy.types.Action):
        prop_id = getattr(btn_prop, 'identifier', None)
        if prop_id in {'name', 'use_fake_user'}:
            return True
    elif btn_prop is not None and getattr(btn_prop, 'identifier', None) == 'action':
        return True

    btn_op = getattr(context, 'button_operator', None)
    if btn_op is not None:
        op_id = getattr(getattr(btn_op, 'bl_rna', None), 'identifier', '')
        if op_id in {'ACTION_OT_new', 'ACTION_OT_unlink'}:
            return True

    return False


def _find_action_header_region(window, mouse_x, mouse_y):
    """Return ``(area, region)`` if ``(mouse_x, mouse_y)`` is inside an Action Editor HEADER."""
    if window is None or window.screen is None:
        return None, None
    for area in window.screen.areas:
        if not (area.x <= mouse_x < area.x + area.width and area.y <= mouse_y < area.y + area.height):
            continue
        if area.type != 'DOPESHEET_EDITOR':
            return None, None
        space = area.spaces.active
        if space is None or getattr(space, 'mode', None) != 'ACTION':
            return None, None
        for region in area.regions:
            if (
                region.type == 'HEADER'
                and region.x <= mouse_x < region.x + region.width
                and region.y <= mouse_y < region.y + region.height
            ):
                return area, region
        return None, None
    return None, None

# Timer function to check if we should auto-start/stop animation scroll
def auto_start_animation_scroll_timer():
    """
    Timer function that ensures animation scroll is always active when appropriate conditions are met.
    Automatically starts when you select an armature with multiple animations and stops when you don't.
    Also handles action changes from the UI dropdown menu.
    """
    global _last_checked_object
    
    try:
        context = bpy.context
        current_object = context.active_object
        
        # Handle action changes from UI dropdown
        handle_action_change(context)
        
        # Only check if the active object has changed
        if current_object != _last_checked_object:
            _last_checked_object = current_object
            
            # Check if we have the right conditions
            if (current_object and 
                current_object.type == 'ARMATURE' and 
                current_object.animation_data):
                
                # Get available actions (filter out SAP and _old)
                actions = [action for action in bpy.data.actions 
                          if not ("SAP" in action.name or "_old" in action.name)]
                
                # Only auto-start if we have multiple animations and modal isn't already running
                if len(actions) >= 2 and not SUB_OP_animation_scroll_modal._running:
                    # Start the modal operator
                    bpy.ops.sub.animation_scroll_modal('INVOKE_DEFAULT')
                    
            # Stop the modal if conditions are no longer met
            elif SUB_OP_animation_scroll_modal._running:
                # Set flag for modal to stop itself
                SUB_OP_animation_scroll_modal._should_auto_stop = True
                
    except Exception as e:
        # Silently handle any errors to avoid breaking Blender
        pass
    
    # Return interval for next check (1 second)
    return 1.0

# Handler to automatically start animation scroll when conditions are met
@bpy.app.handlers.persistent
def auto_start_animation_scroll_handler(scene):
    """
    Handler that ensures animation scroll is always active when appropriate.
    """
    # We'll use the timer instead of this handler for better performance
    pass

class SUB_OP_animation_scroll_modal(Operator):
    """Modal operator that enables fast animation scrolling over the Action selector box"""
    bl_idname = "sub.animation_scroll_modal"
    bl_label = "Animation Scroll Modal"
    bl_description = "Scroll through animations using the mouse wheel while hovering over the Action selector box"
    bl_options = {'INTERNAL'}

    _running = False
    _handler = None
    _should_auto_stop = False

    @classmethod
    def poll(cls, context):
        armature = getattr(context, 'active_object', None)
        return armature is not None and armature.type == 'ARMATURE'

    def modal(self, context, event):
        if SUB_OP_animation_scroll_modal._should_auto_stop:
            SUB_OP_animation_scroll_modal._should_auto_stop = False
            return self.cancel(context)

        if event.type == 'MOUSEMOVE':
            self._last_action_box_hit = None
            return {'PASS_THROUGH'}

        if event.type in {'WHEELUPMOUSE', 'WHEELDOWNMOUSE'} and event.value == 'PRESS':
            target_area = self._hovered_action_selector_area(context, event)
            if target_area is not None:
                self.cycle_animation(context, event.type == 'WHEELUPMOUSE')
                target_area.tag_redraw()
                return {'RUNNING_MODAL'}

        return {'PASS_THROUGH'}

    def _hovered_action_selector_area(self, context, event):
        """Return the Action Editor area only when hovering exclusively over its Action selector box."""
        if event.ctrl or event.shift or event.alt or event.oskey:
            return None
        if getattr(context, 'region_popup', None) is not None:
            return None

        area, region = _find_action_header_region(context.window, event.mouse_x, event.mouse_y)
        if area is None or region is None:
            return None

        hit_key = (region.as_pointer(), event.mouse_x, event.mouse_y)
        with context.temp_override(window=context.window, area=area, region=region):
            if _is_action_selector_context(context):
                self._last_action_box_hit = hit_key
                return area
            # After switching actions, redrawing the Action name widget can briefly clear
            # button hover until the next mouse move. Keep consecutive wheel ticks working
            # as long as the cursor has not moved from the confirmed Action box position.
            if (
                getattr(context, 'property', None) is None
                and getattr(context, 'button_operator', None) is None
                and getattr(self, '_last_action_box_hit', None) == hit_key
            ):
                return area
        return None

    def is_mouse_over_animation_area(self, context, event):
        """Return True only when the mouse is hovering over the Action selector box in Action Editor."""
        return self._hovered_action_selector_area(context, event) is not None

    def cycle_animation(self, context, scroll_up):
        """Cycle through available animations without pushing an Undo snapshot."""
        action = cycle_armature_action(context, -1 if scroll_up else 1)
        if action is None:
            self.report({'INFO'}, "No compatible armature actions found")
            return
        self.report(
            {'INFO'},
            f"Switched to animation: {action.name} "
            f"(frames {context.scene.frame_start}-{context.scene.frame_end})",
        )

    def execute(self, context):
        global _last_action, _last_action_armature
        armature = getattr(context, 'active_object', None)
        _last_action_armature = armature if (armature is not None and armature.type == 'ARMATURE') else None
        _last_action = current_armature_action(_last_action_armature) if _last_action_armature else None
        self._last_action_box_hit = None
        SUB_OP_animation_scroll_modal._should_auto_stop = False
        SUB_OP_animation_scroll_modal._running = True
        _install_action_change_handler()
        context.window_manager.modal_handler_add(self)
        return {'RUNNING_MODAL'}

    def cancel(self, context):
        SUB_OP_animation_scroll_modal._running = False
        SUB_OP_animation_scroll_modal._should_auto_stop = False
        self._last_action_box_hit = None
        _remove_action_change_handler()
        return {'CANCELLED'}


class SUB_OT_next_armature_action(Operator):
    bl_idname = "sub.next_armature_action"
    bl_label = "Next Armature Action"
    bl_description = "Play the next armature action (wraps after the last action)"
    bl_options = {'INTERNAL'}

    @classmethod
    def poll(cls, context):
        return context.object is not None and context.object.type == 'ARMATURE'

    def execute(self, context):
        action = cycle_armature_action(context, 1)
        if action is None:
            return {'CANCELLED'}
        self.report({'INFO'}, f"Playing {action.name}")
        return {'FINISHED'}


class SUB_OT_previous_armature_action(Operator):
    bl_idname = "sub.previous_armature_action"
    bl_label = "Previous Armature Action"
    bl_description = "Play the previous armature action (wraps before the first action)"
    bl_options = {'INTERNAL'}

    @classmethod
    def poll(cls, context):
        return context.object is not None and context.object.type == 'ARMATURE'

    def execute(self, context):
        action = cycle_armature_action(context, -1)
        if action is None:
            return {'CANCELLED'}
        self.report({'INFO'}, f"Playing {action.name}")
        return {'FINISHED'}


def _sequence_frame_change(scene, _depsgraph=None):
    operator = _sequence_operator
    if operator is not None:
        operator.on_frame_change(scene)


class SUB_OT_animation_sequence(Operator):
    bl_idname = "sub.animation_sequence"
    bl_label = "Play Animation Sequence"
    bl_description = "Play every compatible action once, starting with the selected action"
    bl_options = {'INTERNAL'}

    _running = False
    _cancel_requested = False

    @classmethod
    def poll(cls, context):
        return (
            not cls._running
            and context.object is not None
            and context.object.type == 'ARMATURE'
        )

    def execute(self, context):
        global _sequence_operator
        armature = context.object
        actions = get_armature_actions(armature)
        if not actions:
            self.report({'WARNING'}, "No compatible armature actions found")
            return {'CANCELLED'}

        current = current_armature_action(armature)
        start_index = actions.index(current) if current in actions else 0
        self._actions = actions[start_index:] + actions[:start_index]
        self._index = 0
        self._armature = armature
        self._finished = False
        self._changing = False
        SUB_OT_animation_sequence._cancel_requested = False
        SUB_OT_animation_sequence._running = True
        _sequence_operator = self

        if _sequence_frame_change not in bpy.app.handlers.frame_change_post:
            bpy.app.handlers.frame_change_post.append(_sequence_frame_change)
        apply_armature_action(context, armature, self._actions[0], jump_to_start=True, autoplay=True)
        self._timer = context.window_manager.event_timer_add(0.05, window=context.window)
        context.window_manager.modal_handler_add(self)
        self.report({'INFO'}, f"Sequence started with {self._actions[0].name}")
        return {'RUNNING_MODAL'}

    def on_frame_change(self, scene):
        if self._changing or self._finished or scene.frame_current < scene.frame_end:
            return
        self._index += 1
        if self._index >= len(self._actions):
            self._finished = True
            return
        self._changing = True
        try:
            context = bpy.context
            apply_armature_action(
                context,
                self._armature,
                self._actions[self._index],
                jump_to_start=True,
                autoplay=False,
            )
        finally:
            self._changing = False

    def modal(self, context, event):
        if event.type == 'ESC' or SUB_OT_animation_sequence._cancel_requested:
            return self._stop(context, cancelled=True)
        if event.type == 'TIMER' and self._finished:
            return self._stop(context, cancelled=False)
        if (
            event.type == 'TIMER'
            and context.screen is not None
            and not context.screen.is_animation_playing
        ):
            return self._stop(context, cancelled=True)
        return {'PASS_THROUGH'}

    def _stop(self, context, *, cancelled):
        global _sequence_operator
        if context.screen is not None and context.screen.is_animation_playing:
            bpy.ops.screen.animation_play()
        if getattr(self, '_timer', None) is not None:
            context.window_manager.event_timer_remove(self._timer)
            self._timer = None
        if _sequence_frame_change in bpy.app.handlers.frame_change_post:
            bpy.app.handlers.frame_change_post.remove(_sequence_frame_change)
        _sequence_operator = None
        SUB_OT_animation_sequence._running = False
        SUB_OT_animation_sequence._cancel_requested = False
        if not cancelled:
            self.report({'INFO'}, f"Finished {len(self._actions)} animation(s)")
            return {'FINISHED'}
        self.report({'INFO'}, "Animation sequence stopped")
        return {'CANCELLED'}

    def cancel(self, context):
        return self._stop(context, cancelled=True)


class SUB_OT_toggle_animation_sequence(Operator):
    bl_description = 'Start or stop playing loaded animations in sequence'
    bl_idname = "sub.toggle_animation_sequence"
    bl_label = "Toggle Animation Sequence"
    bl_options = {'INTERNAL'}

    def execute(self, _context):
        if SUB_OT_animation_sequence._running:
            SUB_OT_animation_sequence._cancel_requested = True
        else:
            bpy.ops.sub.animation_sequence('INVOKE_DEFAULT')
        return {'FINISHED'}


# --- HEADER BUTTON DRAW FUNCTION ---
def draw_animation_scroll_button(self, context):
    # Only show in Action Editor mode
    area = context.area
    if area and hasattr(area.spaces.active, 'mode') and area.spaces.active.mode == 'ACTION':
        is_running = SUB_OP_animation_scroll_modal._running
        icon = 'PLAY' if not is_running else 'PAUSE'
        label = 'Start Animation Scroll' if not is_running else 'Stop Animation Scroll'
        row = self.layout.row(align=True)
        row.operator('sub.toggle_animation_scroll_modal', text=label, icon=icon, depress=is_running)
        sequence_running = SUB_OT_animation_sequence._running
        row.operator(
            'sub.toggle_animation_sequence',
            text='Stop Sequence' if sequence_running else 'Start Sequence',
            icon='PAUSE' if sequence_running else 'PLAY',
            depress=sequence_running,
        )
        self.layout.operator('sub.gif_or_photo', text='GIF or Photo', icon='RENDER_ANIMATION')
        try:
            from ...rig.facial.face_picker import armature_has_face_picker_menu
            if armature_has_face_picker_menu(context):
                self.layout.operator(
                    'sub.face_picker_popup',
                    text='Easy Facial Animation',
                    icon='IMAGE_DATA',
                )
        except Exception:
            pass

# --- TOGGLE OPERATOR ---
class SUB_OP_toggle_animation_scroll_modal(Operator):
    bl_idname = 'sub.toggle_animation_scroll_modal'
    bl_label = 'Toggle Animation Scroll Modal'
    bl_description = 'Start or stop the animation scroll modal operator'
    bl_options = {'INTERNAL'}

    def execute(self, context):
        if SUB_OP_animation_scroll_modal._running:
            SUB_OP_animation_scroll_modal._should_auto_stop = True
            SUB_OP_animation_scroll_modal._running = False
            _remove_action_change_handler()
            _tag_dopesheet_areas_redraw(context)
            self.report({'INFO'}, 'Animation scroll stopped.')
        else:
            if not bpy.ops.sub.animation_scroll_modal.poll():
                self.report({'WARNING'}, 'Select an armature to start Animation Scroll.')
                return {'CANCELLED'}
            bpy.ops.sub.animation_scroll_modal('INVOKE_DEFAULT')
            _tag_dopesheet_areas_redraw(context)
            self.report({'INFO'}, 'Animation scroll started.')
        return {'FINISHED'}

def register():
    bpy.utils.register_class(SUB_OP_animation_scroll_modal)
    bpy.utils.register_class(SUB_OP_toggle_animation_scroll_modal)
    bpy.utils.register_class(SUB_OT_next_armature_action)
    bpy.utils.register_class(SUB_OT_previous_armature_action)
    bpy.utils.register_class(SUB_OT_animation_sequence)
    bpy.utils.register_class(SUB_OT_toggle_animation_sequence)
    # Add button to Action Editor/Dope Sheet header
    bpy.types.DOPESHEET_HT_header.append(draw_animation_scroll_button)

    key_config = bpy.context.window_manager.keyconfigs.addon
    if key_config is not None:
        keymap = key_config.keymaps.new(name='3D View', space_type='VIEW_3D')
        item = keymap.keymap_items.new(
            SUB_OT_next_armature_action.bl_idname,
            'DOWN_ARROW',
            'PRESS',
            ctrl=True,
            repeat=True,
        )
        _addon_keymaps.append((keymap, item))
        item = keymap.keymap_items.new(
            SUB_OT_previous_armature_action.bl_idname,
            'UP_ARROW',
            'PRESS',
            ctrl=True,
            repeat=True,
        )
        _addon_keymaps.append((keymap, item))

def unregister():
    global _sequence_operator, _last_action, _last_action_armature, _applying_action
    SUB_OT_animation_sequence._cancel_requested = True
    if _sequence_operator is not None and getattr(_sequence_operator, '_timer', None) is not None:
        try:
            bpy.context.window_manager.event_timer_remove(_sequence_operator._timer)
        except Exception:
            pass
        _sequence_operator._timer = None
    if _sequence_frame_change in bpy.app.handlers.frame_change_post:
        bpy.app.handlers.frame_change_post.remove(_sequence_frame_change)
    _remove_action_change_handler()
    _sequence_operator = None
    _last_action = None
    _last_action_armature = None
    _applying_action = False
    SUB_OT_animation_sequence._running = False
    for keymap, item in _addon_keymaps:
        keymap.keymap_items.remove(item)
    _addon_keymaps.clear()
    # Remove button from header
    bpy.types.DOPESHEET_HT_header.remove(draw_animation_scroll_button)
    bpy.utils.unregister_class(SUB_OT_toggle_animation_sequence)
    bpy.utils.unregister_class(SUB_OT_animation_sequence)
    bpy.utils.unregister_class(SUB_OT_previous_armature_action)
    bpy.utils.unregister_class(SUB_OT_next_armature_action)
    bpy.utils.unregister_class(SUB_OP_toggle_animation_scroll_modal)
    bpy.utils.unregister_class(SUB_OP_animation_scroll_modal)
    # Reset class variables
    SUB_OP_animation_scroll_modal._running = False
    SUB_OP_animation_scroll_modal._should_auto_stop = False
