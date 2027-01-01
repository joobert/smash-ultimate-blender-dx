"""Whether an animation still matches the .nuanmb it was imported from or last exported to.

Blender does not track edits to an action, so importing and exporting store a digest of
everything that decides what an export would write. Anything unexpected counts as a change,
which only costs the user an export question.
"""
import hashlib
import os

import bpy
import numpy as np

from ..anim.fcurve_compat import action_frame_range_safe, get_all_action_fcurves

SAVED_KEY = 'sub_link_saved'
ITEM_KEY = 'sub_link_item'

# Only hand-placed handles are the user's; Blender recalculates the others from the keys.
_HAND_PLACED = ('FREE', 'ALIGNED')


def remember_item(context, kind):
    """Make ``kind`` what the Open in Studio button is about."""
    context.scene[ITEM_KEY] = kind


def _properties(struct):
    result = []
    for prop in struct.bl_rna.properties:
        if prop.is_readonly or prop.type in {'POINTER', 'COLLECTION'} or prop.identifier.startswith('show_'):
            continue
        value = getattr(struct, prop.identifier)
        result.append((prop.identifier, tuple(value) if getattr(prop, 'is_array', False) else value))
    return result


def _hash_curve(digest, curve, hand_placed, seen):
    """``seen`` caches what a clip's many identical interpolation and handle lists mean."""
    digest.update(repr((curve.data_path, curve.array_index, curve.mute, curve.extrapolation)).encode())
    points = curve.keyframe_points
    count = len(points)
    keys = np.empty(count * 2, np.float32)
    points.foreach_get('co', keys)
    digest.update(keys)
    kinds = np.empty(count, np.int32)
    points.foreach_get('interpolation', kinds)
    data = kinds.tobytes()
    digest.update(data)
    if data not in seen:
        seen[data] = bool(count) and int(kinds.max()) > 2  # beyond Constant, Linear and Bezier
    if seen[data]:
        digest.update(repr([(p.easing, p.back, p.amplitude, p.period) for p in points]).encode())
    for side in ('handle_left', 'handle_right'):
        points.foreach_get(side + '_type', kinds)
        data = b'handles' + kinds.tobytes()
        if data not in seen:
            placed = np.isin(kinds, hand_placed)
            seen[data] = placed if placed.any() else None
        placed = seen[data]
        if placed is not None:
            points.foreach_get(side, keys)
            digest.update(placed.tobytes() + keys.reshape(-1, 2)[placed].tobytes())
    if len(curve.sampled_points):
        samples = np.empty(len(curve.sampled_points) * 2, np.float32)
        curve.sampled_points.foreach_get('co', samples)
        digest.update(samples.tobytes())
    for modifier in curve.modifiers:
        digest.update(repr((modifier.type, _properties(modifier))).encode())


def _stack(id_data):
    """The strips Blender plays on top of the assigned action."""
    from ..anim.layers.anim_layers_compat import needs_stack_eval
    if not needs_stack_eval(id_data):
        return []
    anim = id_data.animation_data
    if anim is None:
        return []
    return [(track.mute, track.is_solo, strip.action.name if strip.action else '', _properties(strip))
            for track in anim.nla_tracks for strip in track.strips]


def _contributing(id_data):
    from ..anim.layers.anim_layers_compat import needs_stack_eval, stack_actions
    if needs_stack_eval(id_data):
        return stack_actions(id_data, contributing_only=True)
    anim = getattr(id_data, 'animation_data', None)
    return [anim.action] if anim is not None and anim.action is not None else []


def _rig(obj):
    """What moves the bones besides their keys."""
    from ..rig.rig_export import _hlpb_constraint_keys, _is_non_bake_constraint
    helpers = _hlpb_constraint_keys(obj)
    constraints = [(bone.name, constraint.type, constraint.name) for bone in obj.pose.bones
                   for constraint in bone.constraints
                   if not _is_non_bake_constraint(bone.name, constraint, helpers)]
    drivers = [(curve.data_path, curve.array_index, curve.driver.type, curve.driver.expression)
               for curve in (obj.animation_data.drivers if obj.animation_data else ())]
    tracks = [(track.name, [(prop.name, prop.sub_type) for prop in track.properties])
              for track in obj.data.sub_anim_properties.mat_tracks]
    visibility = [entry.name for entry in obj.data.sub_anim_properties.vis_track_entries]
    return constraints, drivers, tracks, visibility


def _digest(obj):
    handle_types = bpy.types.Keyframe.bl_rna.properties['handle_left_type'].enum_items
    hand_placed = [handle_types[name].value for name in _HAND_PLACED]
    digest = hashlib.sha1()
    seen = {}
    for id_data in (obj, obj.data):
        digest.update(repr(_stack(id_data)).encode())
        for action in _contributing(id_data):
            digest.update(b'action')
            for curve in get_all_action_fcurves(action):
                _hash_curve(digest, curve, hand_placed, seen)
    if obj.type == 'ARMATURE':
        digest.update(repr(_rig(obj)).encode())
    return digest.hexdigest()


def _base_action(obj):
    from ..anim.layers.anim_layers_compat import base_action
    return base_action(obj)


def mark_saved(context, obj, path):
    """Record that ``path`` holds the animation now on ``obj``."""
    action = _base_action(obj)
    if action is None:
        return
    try:
        action[SAVED_KEY] = {'path': os.path.abspath(path), 'name': action.name, 'digest': _digest(obj),
                             'range': [context.scene.frame_start, context.scene.frame_end]}
    except Exception as error:
        # Never let this fail an import or export; the button just asks.
        action.pop(SAVED_KEY, None)
        print(f'Ultimate Studio link: could not record {path}: {error}')


def mark_imported(context, obj, path):
    """Record an import, unless other layers or an earlier clip's materials play along with it."""
    action = _base_action(obj)
    if action is None:
        return
    remember_item(context, 'ANIM')
    source = os.path.normcase(action.get('sub_anim_source_path', '') or os.path.abspath(path))
    data = _contributing(obj.data) if obj.type == 'ARMATURE' else []
    if _contributing(obj) != [action] or any(
            os.path.normcase(other.get('sub_anim_source_path', '')) != source for other in data):
        action.pop(SAVED_KEY, None)
        return
    mark_saved(context, obj, action.get('sub_anim_source_path', '') or path)


def _record(action):
    saved = action.get(SAVED_KEY) if action is not None else None
    # Duplicating or renaming an action makes it a clip of its own.
    return saved if saved is not None and saved.get('name') == action.name else None


def saved_name(obj):
    """The name of the file this animation came from or was exported to, or ''."""
    saved = _record(_base_action(obj))
    return os.path.basename(saved['path']) if saved is not None else ''


def _range_changed(context, action, saved):
    current = (context.scene.frame_start, context.scene.frame_end)
    if current == tuple(saved['range']) or current == action_frame_range_safe(action):
        return False
    # The range another clip left behind is not an edit to this one.
    return not any(tuple(other['range']) == current for other in map(_record, bpy.data.actions)
                   if other is not None)


def _motion_list_changed(context, action, path):
    from ..anim import motion_list
    from ..anim.motion_list_ui import prepare, resolve_paths
    settings = getattr(context.scene, 'sub_motion_list', None)
    if settings is None or not settings.enabled:
        return False
    try:
        return prepare(settings, path, action)[1] != motion_list.load_all(resolve_paths(settings, path))[0]
    except (OSError, ValueError, KeyError):
        return True


def unchanged_file(context, obj):
    """The .nuanmb that already holds this animation, or '' when it has to be exported."""
    action = _base_action(obj)
    saved = _record(action)
    if saved is None or not os.path.isfile(saved['path']):
        return ''
    if (_range_changed(context, action, saved) or saved['digest'] != _digest(obj)
            or _motion_list_changed(context, action, saved['path'])):
        return ''
    return saved['path']
