"""Let the renderer play the clips of an imported stage during Fast Playback.

A stage has dozens of moving models. Blender works out the pose of every one of them on each
frame, only for Smash Viewport to draw them itself. While a stage model still plays the clip it
was imported with, the renderer can read that file directly, like Ultimate Studio does. The model's
collection is hidden meanwhile, so Blender leaves it alone.

An edit ends this at once: the model comes back to Blender, and is only handed over again when
nothing changed for a moment. The first frame has to give the pose that Blender shows.
"""
from __future__ import annotations

import ctypes
import time

import bpy

# On the action: digest of all its curves as the stage import made them.
CLIP_WHOLE_KEY = "sub_stage_whole_clip"
# On the collection: hidden by this module. Undo steps and autosaves can hold that state.
HIDDEN_KEY = "_smash_vp_fp_hidden"
FOLLOW_CLIP = 2
_SETTLE_SECONDS = 0.4

_playing = {}       # armature pointer -> (model index, armature, moves)
_shown = set()      # pointers of the objects that count as visible although they are hidden
_visibility = {}    # model index -> {(mesh, subindex): visible or FOLLOW_CLIP}
_hidden = []        # collections
_models = None      # the preview and its models, as they were when this started
_serial = None      # last edit serial that was seen
_quiet_since = 0.0
_rejected = None    # serial for which nothing could be handed over
_plans = {}         # armature pointer -> (serial, result of _plan)


def active():
    return bool(_playing)


def plays(arm_pointer):
    return arm_pointer in _playing


def counts_as_visible(pointer):
    return pointer in _shown


def clip_digest(action):
    """Changes with every key, curve or mute of the action."""
    import hashlib
    import numpy as np
    from ..anim.fcurve_compat import get_all_action_fcurves
    digest = hashlib.sha1()
    for curve in get_all_action_fcurves(action):
        group = curve.group
        # Fast Playback mutes the material groups itself.
        muted = curve.mute or (group is not None and group.mute and ".mat_tracks[" not in curve.data_path)
        values = np.empty(len(curve.keyframe_points) * 2, dtype=np.float32)
        curve.keyframe_points.foreach_get("co", values)
        digest.update(f"{curve.data_path}:{curve.array_index}:{len(curve.modifiers)}:{int(muted)}".encode("utf-8"))
        digest.update(values.tobytes())
    return digest.hexdigest()


# -- which models ---------------------------------------------------------------

def _plan(vp, arm):
    """(collection, meshes that follow the clip, whether it moves), or None if Blender has to pose it."""
    if not arm.get(vp.STAGE_MODEL_KEY) or arm.mode != "OBJECT" or arm.data.pose_position != "POSE":
        return None
    if arm.parent is not None or len(arm.constraints):
        return None
    actions = []
    for owner in (arm, arm.data):
        animation = owner.animation_data
        if animation is None:
            continue
        if len(animation.nla_tracks) or len(animation.drivers):
            return None
        if animation.action is not None:
            actions.append(animation.action)
    if any(not action.get(CLIP_WHOLE_KEY) or action[CLIP_WHOLE_KEY] != clip_digest(action) for action in actions):
        return None
    if any(getattr(constraint, "target", None) not in (None, arm)
           for bone in arm.pose.bones for constraint in bone.constraints):
        return None

    from ..stage.stage_import import MODEL_KEY
    collection = next((c for c in arm.users_collection if c.get(MODEL_KEY) is not None), None)
    if collection is None or len(collection.children) or collection.hide_viewport:
        return None
    from ..anim.fcurve_compat import get_all_action_fcurves
    varying = {curve.data_path for action in actions for curve in get_all_action_fcurves(action)
               if len(curve.keyframe_points) > 1}
    follows = set()
    for obj in collection.objects:
        if obj == arm:
            continue
        if obj.type != "MESH" or obj.parent != arm or len(obj.constraints) or obj.data.shape_keys is not None \
                or any(modifier.type != "ARMATURE" for modifier in obj.modifiers):
            return None
        animation = obj.animation_data
        if animation is None:
            continue
        if animation.action is not None or len(animation.nla_tracks):
            return None
        for curve in animation.drivers:
            targets = [target for variable in curve.driver.variables for target in variable.targets]
            if curve.data_path not in {"hide_viewport", "hide_render"} or not targets or any(
                    target.id != arm.data or ".vis_track_entries[" not in target.data_path for target in targets):
                return None
            if curve.data_path == "hide_viewport" and any(target.data_path in varying for target in targets):
                follows.add(obj.as_pointer())
    return collection, follows, bool(actions)


def _cached_plan(vp, arm):
    key = vp._id_key(arm)
    cached = _plans.get(key)
    if cached is None or cached[0] != vp._scene_edit_serial:
        cached = _plans[key] = (vp._scene_edit_serial, _plan(vp, arm))
    return cached[1]


def _native(vp):
    lib = vp._lib
    return lib if getattr(lib, "ssbh_preview_start_model_clip", None) is not None else None


def _candidates(vp, scene):
    """(model index, armature, bone prefix) of the models that are drawn."""
    from .smash_vp_extra import bone_prefix
    primary = vp._primary_smash_armature(scene)
    if vp._loaded_folder and primary is not None and dict(vp._last_model_vis_state or ()).get(0, 1):
        # Copies of this model share its meshes, so their visibility is mixed.
        if len([arm for arm in vp._iter_folder_smash_armatures(scene)
                if vp._id_key(arm) not in vp._extra_gpu_order]) == 1:
            yield 0, primary, ""
    models = vp._model_indices()
    for arm in vp._loaded_extra_armatures(scene):
        if vp._id_key(arm) in vp._extra_smash_arms:
            yield models[vp._id_key(arm)], arm, bone_prefix(arm.name)


# -- handing over ---------------------------------------------------------------

def update(context):
    """Called after each frame was sent to the renderer: hand models over, or take them back."""
    global _serial, _quiet_since, _rejected
    from . import smash_viewport as vp
    serial = vp._scene_edit_serial
    if serial != _serial:
        first = _serial == "handed over"
        _serial = serial
        if not first:  # Hiding the collections counts as an edit too, one frame later.
            _quiet_since = time.monotonic()
            release(context)
            return
    if active():
        if _models != _model_state(vp):
            release(context)
        return
    if not vp._fast_play_active or _native(vp) is None or _rejected == serial \
            or time.monotonic() - _quiet_since < _SETTLE_SECONDS:
        return
    if not _hand_over(vp, context):
        _rejected = serial


def _model_state(vp):
    return vp._preview, vp._loaded_folder, tuple(vp._extra_gpu_order)


def _hand_over(vp, context):
    global _models, _serial
    scene = context.scene
    visible = vp._vis_cache.get("mesh")
    if vp._last_pose_fp is None or visible is None or visible[1] is None:
        return True  # Nothing was drawn yet, so try again.
    frame = float(scene.frame_current_final)
    meshes = {}
    for model, name, sub, shown in zip(*visible[1]):
        meshes.setdefault(model, {})[(name, int(sub))] = int(shown)
    selected = {vp._id_key(obj) for obj in context.view_layer.objects.selected}
    active_object = context.view_layer.objects.active
    if active_object is not None:
        selected.add(vp._id_key(active_object))

    chosen = []
    for index, arm, prefix in _candidates(vp, scene):
        plan = _cached_plan(vp, arm)
        if plan is None or index not in meshes or arm.visible_get(view_layer=context.view_layer):
            continue
        collection, follows, moves = plan
        if any(vp._id_key(obj) in selected for obj in collection.objects):
            continue
        if moves:
            path = vp._material_anim_path(context, arm, use_selection=False)
            if not path:
                continue
            root = vp._Z_UP_TO_Y_UP @ arm.matrix_world @ vp._Y_UP_TO_Z_UP
            started = vp._lib.ssbh_preview_start_model_clip(
                vp._preview, index, path.encode("utf-8"), prefix.encode("utf-8"),
                (ctypes.c_float * 16)(*vp._mat4_col_major(root)), vp._material_anim_frame(context, frame, arm))
            if started != 1:
                continue
        chosen.append((index, arm, collection, follows, moves))
    if not chosen:
        return False

    vp._in_mod_sync = True
    try:
        for index, arm, collection, follows, moves in chosen:
            states = dict(meshes[index])
            for obj in collection.objects:
                _shown.add(vp._id_key(obj))
                if vp._id_key(obj) in follows and not obj.hide_get(view_layer=context.view_layer):
                    for name, sub in vp._smash_mesh_keys(obj):
                        states[(name, int(sub))] = FOLLOW_CLIP
            _visibility[index] = states
            _playing[vp._id_key(arm)] = (index, arm, moves)
            collection[HIDDEN_KEY] = True
            collection.hide_viewport = True
            _hidden.append(collection)
    finally:
        vp._in_mod_sync = False
    _models = _model_state(vp)
    _serial = "handed over"
    _forget_sent_state(vp)
    return True


def _forget_sent_state(vp):
    """Send poses and visibility again: which models get them from Blender has changed."""
    vp._vis_cache.clear()
    vp._last_vis_state = None
    vp._last_pose_fp = None
    vp._last_bone_upload = None
    vp._presubmit_prepared = None


def release(context=None, update_view_layer=True):
    """Give the models back to Blender."""
    global _models
    if not _playing and not _hidden:
        return False
    from . import smash_viewport as vp
    if _models is not None and _models[0] is not None and _models[0] == vp._preview:
        vp._lib.ssbh_preview_stop_model_clips(vp._preview)
    vp._in_mod_sync = True
    try:
        for collection in _hidden:
            _unhide(collection)
    finally:
        vp._in_mod_sync = False
    forget()
    _forget_sent_state(vp)
    if update_view_layer:
        view_layer = getattr(context or bpy.context, "view_layer", None)
        if view_layer is not None:
            view_layer.update()  # Their poses are from the frame when they were handed over.
    return True


def forget():
    """Drop everything that refers to Blender data, which undo and loading a file replace."""
    global _models, _rejected
    _playing.clear()
    _shown.clear()
    _visibility.clear()
    _hidden.clear()
    _plans.clear()
    _models = _rejected = None


def _unhide(collection):
    try:
        if collection.get(HIDDEN_KEY):
            del collection[HIDDEN_KEY]
            collection.hide_viewport = False
            return True
    except ReferenceError:  # Deleted.
        pass
    return False


def heal():
    """Show what an undo step, autosave or crash left hidden."""
    return any([_unhide(collection) for collection in bpy.data.collections])


# -- each frame -----------------------------------------------------------------

def pose(context, frame):
    """Move the models that were handed over to this frame."""
    from . import smash_viewport as vp
    if not _playing or _models != _model_state(vp):
        return
    moving = [(index, vp._material_anim_frame(context, frame, arm))
              for index, arm, moves in _playing.values() if moves]
    count = len(moving)
    if count:
        vp._lib.ssbh_preview_set_clip_frames(
            vp._preview, (ctypes.c_uint * count)(*(index for index, _frame in moving)),
            (ctypes.c_float * count)(*(at for _index, at in moving)), count)


def mesh_visibility(data):
    """Replace what the hidden models look like with how they were."""
    if not _visibility or not data[0]:
        return data
    models, names, subindices, visibles = data
    return models, names, subindices, [
        _visibility[model].get((name, int(sub)), shown) if model in _visibility else shown
        for model, name, sub, shown in zip(models, names, subindices, visibles)]
