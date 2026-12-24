"""Companion NLA layers on ``obj.data``, mirrored from Animation Layers.

Animation Layers (AL) only layers object animation (and shape keys). Smash
material/visibility tracks live on ``armature.data`` and camera lens values on
``camera.data``, so for every AL layer this module keeps a matching NLA track
on the data block:

- ``SUB[<uid>] <layer name>`` holds that layer's data action and mirrors the
  object layer's mute, solo, lock, blend type, influence and timing.
- ``SUB[<uid>] <layer name> [vis]`` (armatures, non-base layers only) holds the
  layer's visibility keys. Blender blends bools numerically in the NLA (Add
  never changes them, partial Replace lets False win), so this track is always
  Replace and its influence is the layer's influence snapped to 0 or 1 at 0.5.

``uid`` is stored on the AL layer item (``sub_layer_uid``), so matching
survives renames and reorders. Tracks without the ``SUB[...]`` tag are never
touched. Keys land in the active layer's data action because the data block is
put into tweak mode on that layer's track; visibility keys made on a non-base
layer are moved into its ``[vis]`` action on the next sync.

AL is never modified: everything here reads its registered properties.
"""

from __future__ import annotations

import re
import uuid
from contextlib import contextmanager

import bpy

from . import anim_layers_compat as compat
from ..fcurve_compat import get_all_action_fcurves, new_fcurve, remove_fcurve
from ...core.blender_compat import assign_action, ensure_action_slot, id_type_for_id_data, playable_action_slot, slot_has_channels

TAG = re.compile(r'^SUB\[([0-9a-f]+)\](?: |$)')
VIS_SUFFIX = ' [vis]'
VIS_PREFIX = 'sub_anim_properties.vis_track_entries'
UID_KEY = 'sub_layer_uid'

_busy = False
_signatures = {}


# --------------------------------------------------------------------------
# Naming and lookup
# --------------------------------------------------------------------------

def track_uid(track):
    match = TAG.match(track.name)
    return match.group(1) if match else None


def is_vis_track(track):
    return track.name.endswith(VIS_SUFFIX)


def track_name(uid, layer_name, vis=False):
    return f'SUB[{uid}] {layer_name}' + (VIS_SUFFIX if vis else '')


def data_block(obj):
    if obj is None or obj.type not in {'ARMATURE', 'CAMERA'}:
        return None
    return obj.data


def tagged_tracks(data):
    anim = getattr(data, 'animation_data', None)
    if anim is None:
        return []
    return [t for t in anim.nla_tracks if track_uid(t)]


def managed(obj):
    """True when obj's data carries companion layers."""
    data = data_block(obj)
    return data is not None and bool(tagged_tracks(data))


def layer_uid(item):
    uid = item.get(UID_KEY)
    if not uid:
        uid = uuid.uuid4().hex[:8]
        item[UID_KEY] = uid
    return uid


def _layer_name_of(track):
    name = TAG.sub('', track.name, count=1)
    return name[:-len(VIS_SUFFIX)] if name.endswith(VIS_SUFFIX) else name


def resolve_uids(obj, data):
    """uid for each AL layer, re-attached to existing companion tracks.

    AL rebuilds its layer items when it moves a layer, dropping the stored
    uid. Companions are then matched by stored uid, then by layer name (AL
    keeps layer names unique, equal to the NLA track names), then by order;
    only layers left over get fresh uids.
    """
    items = list(obj.Anim_Layers)
    companions = [(track_uid(t), _layer_name_of(t)) for t in tagged_tracks(data) if not is_vis_track(t)]
    known = {uid for uid, _ in companions}
    resolved = [None] * len(items)
    used = set()
    for i, item in enumerate(items):
        uid = item.get(UID_KEY)
        if uid in known and uid not in used:
            resolved[i] = uid
            used.add(uid)
    for i, item in enumerate(items):
        if resolved[i] is None:
            match = next((uid for uid, name in companions if name == item.name and uid not in used), None)
            if match is not None:
                resolved[i] = match
                used.add(match)
    spare = [uid for uid, _ in companions if uid not in used]
    for i in range(len(items)):
        if resolved[i] is None and spare:
            resolved[i] = spare.pop(0)
            used.add(resolved[i])
    for i, item in enumerate(items):
        if resolved[i] is None:
            item.pop(UID_KEY, None)
            resolved[i] = layer_uid(item)
        elif item.get(UID_KEY) != resolved[i]:
            item[UID_KEY] = resolved[i]
    return resolved


def expected_sap_name(obj):
    base = compat.base_action(obj)
    return f'{obj.name} {base.name} SAP Data' if base is not None else None


def _has_data_animation(data):
    anim = data.animation_data
    return anim is not None and (anim.action is not None or len(anim.nla_tracks) > 0)


def _is_vis_fcurve(fc):
    return fc.data_path.startswith(VIS_PREFIX)


@contextmanager
def _guard():
    global _busy
    _busy = True
    try:
        yield
    finally:
        _busy = False


# --------------------------------------------------------------------------
# Sync
# --------------------------------------------------------------------------

def sync(obj, force=False, place=None):
    """Bring obj.data's companion layers in line with obj's AL layers.

    Returns True when anything was changed. Safe to call often: an unchanged
    layer state is detected from a signature and skipped. ``place`` maps AL
    layer indices to data actions to put in those layers' companion tracks.
    """
    # Integration off: leave companion tracks exactly as they are.
    if _busy or not compat.integration_setting() or compat.in_plain_scope(obj):
        return False
    data = data_block(obj)
    if data is None:
        return False
    if not compat.anim_layers_enabled(obj):
        if managed(obj):
            with _guard():
                _disable(data)
            _signatures.pop(obj.name, None)
            return True
        return False
    if not place and not managed(obj) and not _has_data_animation(data):
        return False
    signature = _signature(obj, data)
    if not force and not place and _signatures.get(obj.name) == signature:
        return False
    with _guard(), compat.paused():
        _sync(obj, data, place or {})
    _signatures[obj.name] = _signature(obj, data)
    return True


def sync_all(scene=None):
    changed = False
    for obj in list(bpy.data.objects):
        if data_block(obj) is None:
            continue
        if compat.anim_layers_enabled(obj) or managed(obj):
            changed |= sync(obj)
    return changed


def _influence_keys(strip):
    if not strip.use_animated_influence:
        return None
    fc = strip.fcurves.find('influence')
    if fc is None:
        return ()
    return tuple((round(k.co[0], 4), round(k.co[1], 4), k.interpolation) for k in fc.keyframe_points)


def _signature(obj, data):
    anim = obj.animation_data
    layers = []
    for index, item in enumerate(obj.Anim_Layers):
        track = anim.nla_tracks[index] if index < len(anim.nla_tracks) else None
        strip = track.strips[0] if track is not None and len(track.strips) else None
        layers.append((
            item.get(UID_KEY), item.name,
            track.mute if track else None, track.lock if track else None,
            track.is_solo if track else None,
            None if strip is None else (
                strip.blend_type, round(strip.influence, 5), _influence_keys(strip),
                strip.action_frame_start, strip.action_frame_end, strip.frame_start,
                strip.scale, strip.repeat, strip.extrapolation, strip.mute),
        ))
    data_anim = data.animation_data
    data_state = None
    if data_anim is not None:
        vis_counts = []
        for track in data_anim.nla_tracks:
            if track_uid(track) and not is_vis_track(track) and len(track.strips):
                action = track.strips[0].action
                vis_counts.append(sum(1 for fc in get_all_action_fcurves(action, id_type_for_id_data(data))
                                      if _is_vis_fcurve(fc)) if action else 0)
        active = data_anim.nla_tracks.active
        data_state = (tuple(t.name for t in data_anim.nla_tracks), data_anim.use_tweak_mode,
                      data_anim.use_nla, data_anim.action, active.name if active else None,
                      tuple(vis_counts))
    return (tuple(layers), compat.active_index(obj), anim.use_tweak_mode, data_state)


def _new_action(obj, data, name):
    action = bpy.data.actions.new(name)
    ensure_action_slot(action, data)
    return action


def _retain_keyed_action(action, id_type):
    if action is not None and (
        get_all_action_fcurves(action, id_type)
        or any(slot_has_channels(action, slot) for slot in getattr(action, 'slots', ()))
    ):
        action.use_fake_user = True


def _sync(obj, data, place):
    from .. import data_overlay
    anim = data.animation_data or data.animation_data_create()
    id_type = id_type_for_id_data(data)
    items = list(obj.Anim_Layers)
    uids = resolve_uids(obj, data)
    active = compat.active_index(obj)
    if anim.use_tweak_mode:
        anim.use_tweak_mode = False

    main_actions, vis_actions, preferred_slots = {}, {}, {}
    for track in tagged_tracks(data):
        if track.strips:
            uid, vis = track_uid(track), is_vis_track(track)
            strip = track.strips[0]
            (vis_actions if vis else main_actions)[uid] = strip.action
            preferred_slots[uid, vis] = getattr(strip, 'action_slot', None)

    native_base = data_overlay.base_track(anim)
    switching_from_native = native_base is not None and not native_base.mute
    if not main_actions or switching_from_native or not anim.use_nla:
        # Capture the active data action on first sync, or after editing with
        # Animation Layers turned off. Keep its explicitly assigned slot.
        first = anim.action
        preferred = getattr(anim, 'action_slot', None)
        if first is None and switching_from_native and native_base.strips:
            strip = native_base.strips[0]
            first, preferred = strip.action, getattr(strip, 'action_slot', None)
        if first is not None:
            target = 0
            if not main_actions and native_base is None and active > 0 and first.name != expected_sap_name(obj):
                target = active
            uid = uids[target]
            main_actions[uid] = first
            preferred_slots[uid, False] = preferred
    if anim.action is not None:
        # The only real user may be this assignment until the strip is ready.
        if not any(strip.action == anim.action for track in tagged_tracks(data) for strip in track.strips):
            _retain_keyed_action(anim.action, id_type)
        anim.action = None
    if native_base is not None:
        native_base.mute = True
    for index, action in place.items():
        if 0 <= index < len(uids) and action is not None:
            uid = uids[index]
            main_actions[uid] = action

    for index, (item, uid) in enumerate(zip(items, uids)):
        if main_actions.get(uid) is None:
            if index == 0 and obj.type == 'ARMATURE' and expected_sap_name(obj):
                name = expected_sap_name(obj)
                main_actions[uid] = bpy.data.actions.get(name) or _new_action(obj, data, name)
            else:
                main_actions[uid] = _new_action(obj, data, f'{obj.name} {item.name} Data')

    # Visibility keys made on non-base layers move to the snapped [vis] track.
    if obj.type == 'ARMATURE':
        for index, uid in enumerate(uids):
            if index == 0:
                continue
            source = main_actions[uid]
            curves = [fc for fc in get_all_action_fcurves(source, id_type) if _is_vis_fcurve(fc)]
            if not curves:
                continue
            target = vis_actions.get(uid)
            if target is None:
                target = vis_actions[uid] = _new_action(obj, data, f'{obj.name} {items[index].name} Vis')
            for fc in curves:
                _move_fcurve(source, target, fc, id_type)

    wanted = []
    for index, uid in enumerate(uids):
        wanted.append((uid, False))
        if index > 0 and vis_actions.get(uid) is not None:
            wanted.append((uid, True))
    current = [(track_uid(t), is_vis_track(t)) for t in tagged_tracks(data)]
    if current != wanted:
        for track in tagged_tracks(data):
            for strip in track.strips:
                _retain_keyed_action(strip.action, id_type)
            anim.nla_tracks.remove(track)
        previous = native_base
        for uid, vis in wanted:
            index = uids.index(uid)
            action = vis_actions[uid] if vis else main_actions[uid]
            track = anim.nla_tracks.new(prev=previous) if previous is not None else anim.nla_tracks.new()
            previous = track
            track.name = track_name(uid, items[index].name, vis)
            start = int(action.frame_range[0])
            strip = track.strips.new(track.name, start, action)
            slot = playable_action_slot(action, data, preferred=preferred_slots.get((uid, vis)))
            if slot is not None and hasattr(strip, 'action_slot'):
                strip.action_slot = slot

    by_key = {(track_uid(t), is_vis_track(t)): t for t in tagged_tracks(data)}
    for (uid, vis), track in by_key.items():
        action = vis_actions.get(uid) if vis else main_actions.get(uid)
        if action is not None and track.strips:
            strip = track.strips[0]
            if strip.action != action:
                _retain_keyed_action(strip.action, id_type)
                strip.action = action
            preferred = preferred_slots.get((uid, vis))
            if preferred is not None and getattr(strip, 'action_slot', None) == preferred:
                continue
            slot = playable_action_slot(action, data, preferred=preferred)
            if slot is not None and hasattr(strip, 'action_slot'):
                strip.action_slot = slot
    obj_tracks = obj.animation_data.nla_tracks
    for index, uid in enumerate(uids):
        source_track = obj_tracks[index] if index < len(obj_tracks) else None
        for vis in (False, True):
            track = by_key.get((uid, vis))
            if track is None:
                continue
            _mirror(track, source_track, track_name(uid, items[index].name, vis), vis)

    anim.use_nla = True
    anim.action = None
    _route_tweak(obj, data, uids, active)


def _move_fcurve(source, target, fc, id_type):
    group = fc.group.name if fc.group else ''
    copy = new_fcurve(target, fc.data_path, fc.array_index, group, id_type=id_type)
    copy.keyframe_points.add(len(fc.keyframe_points))
    for new, old in zip(copy.keyframe_points, fc.keyframe_points):
        new.co = old.co
        new.interpolation = old.interpolation
        new.handle_left_type, new.handle_right_type = old.handle_left_type, old.handle_right_type
        new.handle_left, new.handle_right = old.handle_left, old.handle_right
    copy.update()
    remove_fcurve(source, fc, id_type=id_type)


def _mirror(track, source_track, name, vis):
    if track.name != name:
        track.name = name
    if source_track is None or not len(source_track.strips) or not len(track.strips):
        return
    source = source_track.strips[0]
    strip = track.strips[0]
    if strip.name != name:
        strip.name = name
    track.mute = source_track.mute
    # AL keeps its own tracks locked and signals a locked layer by leaving tweak
    # mode; _route_tweak follows that, so companion tracks stay unlocked.
    if track.lock:
        track.lock = False
    if track.is_solo != source_track.is_solo:
        track.is_solo = source_track.is_solo
    strip.mute = source.mute
    strip.extrapolation = source.extrapolation
    strip.blend_type = 'REPLACE' if vis else source.blend_type
    # Same timing as the object layer: action frame N plays at the same scene frame.
    strip.action_frame_start = source.action_frame_start
    strip.action_frame_end = source.action_frame_end
    strip.scale = source.scale
    strip.repeat = source.repeat
    if strip.frame_start != source.frame_start:
        strip.frame_start_ui = source.frame_start
    strip.blend_in = source.blend_in
    strip.blend_out = source.blend_out
    _mirror_influence(strip, source, vis)


def _mirror_influence(strip, source, vis):
    # The static value is what an empty influence curve falls back to.
    static = (1.0 if source.influence >= 0.5 else 0.0) if vis else source.influence
    if abs(strip.influence - static) > 1e-6:
        strip.influence = static
    if not source.use_animated_influence:
        if strip.use_animated_influence:
            strip.use_animated_influence = False
        return
    if not strip.use_animated_influence:
        strip.use_animated_influence = True
    src = source.fcurves.find('influence')
    dst = strip.fcurves.find('influence')
    if dst is None:
        return
    if src is None or not len(src.keyframe_points):
        value = source.influence
        if vis:
            keys = [(source.frame_start, 1.0 if value >= 0.5 else 0.0, 'CONSTANT')]
        else:
            keys = [(source.frame_start, value, 'LINEAR')]
    elif vis:
        keys = _snapped_keys(src, source)
    else:
        keys = [(k.co[0], k.co[1], k.interpolation) for k in src.keyframe_points]
    current = [(k.co[0], k.co[1], k.interpolation) for k in dst.keyframe_points]
    if _same_keys(current, keys):
        return
    while len(dst.keyframe_points):
        dst.keyframe_points.remove(dst.keyframe_points[0], fast=True)
    dst.keyframe_points.add(len(keys))
    for point, (frame, value, interpolation) in zip(dst.keyframe_points, keys):
        point.co = (frame, value)
        point.interpolation = interpolation
    dst.update()


def _snapped_keys(fcurve, strip):
    """Influence sampled per integer frame and snapped to 0/1, as CONSTANT steps."""
    import math
    start = math.floor(strip.frame_start)
    end = math.ceil(strip.frame_end)
    keys = []
    last = None
    for frame in range(start, end + 1):
        value = 1.0 if fcurve.evaluate(frame) >= 0.5 else 0.0
        if value != last:
            keys.append((float(frame), value, 'CONSTANT'))
            last = value
    return keys or [(float(start), 1.0, 'CONSTANT')]


def _same_keys(a, b):
    return len(a) == len(b) and all(
        abs(x[0] - y[0]) < 1e-4 and abs(x[1] - y[1]) < 1e-4 and x[2] == y[2] for x, y in zip(a, b))


def _route_tweak(obj, data, uids, active):
    """Put the data block in tweak mode on the active layer's track, like AL
    does for the object, so data keys land in that layer's action."""
    anim = data.animation_data
    obj_anim = obj.animation_data
    want = bool(obj_anim.use_tweak_mode) and 0 <= active < len(uids)
    target = None
    if want:
        for track in tagged_tracks(data):
            if track_uid(track) == uids[active] and not is_vis_track(track):
                target = track
                break
    if target is None:
        if anim.use_tweak_mode:
            anim.use_tweak_mode = False
        return
    if anim.use_tweak_mode and anim.nla_tracks.active == target:
        return
    if anim.use_tweak_mode:
        anim.use_tweak_mode = False
    for track in anim.nla_tracks:
        track.select = track == target
        for strip in track.strips:
            strip.select = track == target
    anim.nla_tracks.active = target
    compat.enter_tweak(anim)


def _disable(data):
    """AL was turned off: keep the layers, stop evaluating them (as AL does)."""
    anim = data.animation_data
    if anim is None:
        return
    companions = tagged_tracks(data)
    if anim.use_tweak_mode:
        if anim.nla_tracks.active not in companions:
            return
        anim.use_tweak_mode = False
    base = next((track for track in companions if not is_vis_track(track)), None)
    from .. import data_overlay
    native_base = data_overlay.base_track(anim)
    if native_base is not None:
        if any(not track.mute or track.is_solo for track in companions):
            if base is not None and base.strips:
                strip = base.strips[0]
                data_overlay.set_base_action(anim, strip.action, slot=getattr(strip, 'action_slot', None))
            for track in companions:
                track.is_solo = False
                track.mute = True
        return
    if anim.use_nla:
        anim.use_nla = False
    if base is not None and len(base.strips) and anim.action is None:
        strip = base.strips[0]
        assign_action(anim, strip.action)
        slot = getattr(strip, 'action_slot', None)
        if slot is not None:
            anim.action_slot = slot


def set_layer_data_action(obj, index, action):
    """Put ``action`` in the data companion of AL layer ``index``."""
    return sync(obj, force=True, place={index: action})


def set_base_muted(obj, muted):
    """Mute the base data layer (e.g. a batch-exported clip with no SAP action)."""
    data = data_block(obj)
    base = next((t for t in tagged_tracks(data) if not is_vis_track(t)), None) if data else None
    if base is not None:
        base.mute = muted


@contextmanager
def layered_import(context, obj, target='BASE'):
    """Import into an AL layer instead of turning AL off.

    The importer runs in plain single-action mode (AL paused, NLA off) and
    assigns/keys its actions as usual; afterwards the object and data are
    restored and the new actions go into the base layer (``'BASE'``) or a new
    Replace layer on top (``'NEW'``).
    """
    if not compat.anim_layers_enabled(obj):
        yield
        return
    data = data_block(obj)
    captured = {}
    with compat.snapshot(obj, context):
        for id_data in (obj, data):
            anim = getattr(id_data, 'animation_data', None) if id_data is not None else None
            if anim is None:
                continue
            if anim.use_tweak_mode:
                anim.use_tweak_mode = False
            anim.action = None
            anim.use_nla = False
        with compat.plain_scope(obj):
            yield
        captured['obj'] = obj.animation_data.action if obj.animation_data else None
        anim = getattr(data, 'animation_data', None) if data is not None else None
        captured['data'] = anim.action if anim is not None else None
    action = captured.get('obj')
    if action is None:
        return
    if target == 'NEW':
        index = compat.add_layer(obj, action.name, context)
        strip = compat.set_layer_action(obj, index, action, rename=False)
        strip.blend_type = 'REPLACE'
    else:
        index = 0
        compat.set_layer_action(obj, 0, action)
    if captured.get('data') is not None:
        set_layer_data_action(obj, index, captured['data'])


def remove_layers(obj):
    """Delete the companion tracks; the base layer's data action becomes the
    data block's action again. Untagged tracks are left alone."""
    data = data_block(obj)
    if data is None or not managed(obj):
        return False
    anim = data.animation_data
    with _guard():
        if anim.use_tweak_mode:
            anim.use_tweak_mode = False
        base = next((t for t in tagged_tracks(data) if not is_vis_track(t)), None)
        base_action = base.strips[0].action if base is not None and len(base.strips) else None
        for track in tagged_tracks(data):
            anim.nla_tracks.remove(track)
        from ..data_overlay import set_base_action
        set_base_action(anim, base_action)
        if not len(anim.nla_tracks):
            anim.use_nla = True
    _signatures.pop(obj.name, None)
    return True


def status(obj):
    """Short UI text describing the data layers, or None."""
    data = data_block(obj)
    if data is None or not compat.anim_layers_enabled(obj):
        return None
    tracks = tagged_tracks(data)
    if not tracks:
        return 'Data layers: none yet'
    layers = sum(1 for t in tracks if not is_vis_track(t))
    if out_of_sync_reasons(obj):
        return 'Data layers: out of sync'
    kind = 'material/visibility' if obj.type == 'ARMATURE' else 'lens'
    return f'Data layers: {layers} ({kind})'


def status_hint(obj):
    data = data_block(obj)
    if data is None or not compat.anim_layers_enabled(obj):
        return None
    if not tagged_tracks(data):
        return 'Created when material, visibility or lens keys exist'
    return 'Visibility on upper layers overrides' if obj.type == 'ARMATURE' else None


def _draw_data_layers(layout, obj):
    """Data-layer status with sync/remove, shown inside the expanded layers box."""
    text = status(obj)
    if not text:
        return
    col = layout.box().column(align=True)
    row = col.row(align=True)
    row.alert = bool(out_of_sync_reasons(obj))
    row.label(text=text, icon='MATERIAL' if obj.type == 'ARMATURE' else 'CAMERA_DATA')
    row.operator(SUB_OP_sync_data_layers.bl_idname, text='', icon='FILE_REFRESH')
    if managed(obj):
        row.operator(SUB_OP_remove_data_layers.bl_idname, text='', icon='X')
    hint = status_hint(obj)
    if hint:
        col.label(text=hint, icon='INFO')


def draw_layers_section(layout, context, obj, *, import_target=False, batch=False,
                        show_tools=False, expanded_prop='anim_layers_panel_expanded',
                        show_summary=False, flat=False):
    """Smash-panel inline collapsible Animation Layers section, plus data-layer
    status/sync and Import Into / batch controls where they apply. ``flat``
    draws the open contents only, under a header the caller supplies."""
    box = compat.draw_layers_entry(
        layout,
        obj,
        context,
        expanded_prop=expanded_prop,
        show_tools=show_tools,
        show_summary=show_summary,
        flat=flat,
    )
    if box is None or obj is None or data_block(obj) is None:
        return
    if not compat.anim_layers_enabled(obj):
        return
    ssp = getattr(context.scene, 'sub_scene_properties', None)
    expanded = flat or (bool(getattr(ssp, expanded_prop, True)) if ssp is not None else True)
    if expanded:
        _draw_data_layers(box, obj)
    elif out_of_sync_reasons(obj):
        row = box.row(align=True)
        row.alert = True
        row.label(text='Data layers out of sync', icon='ERROR')
        row.operator(SUB_OP_sync_data_layers.bl_idname, text='Sync', icon='FILE_REFRESH')
    if ssp is None:
        return
    if import_target:
        split = box.split(factor=0.3, align=True)
        split.label(text='Import Into')
        split.row(align=True).prop(ssp, 'anim_import_layer_target', expand=True)
    if batch:
        box.prop(ssp, 'anim_batch_apply_layers')


def out_of_sync_reasons(obj):
    """Why obj's data layers no longer mirror its AL layers ([] when they do)."""
    data = data_block(obj)
    if data is None or not compat.anim_layers_enabled(obj) or not managed(obj):
        return []
    mains = [t for t in tagged_tracks(data) if not is_vis_track(t)]
    items = list(obj.Anim_Layers)
    reasons = []
    if len(mains) != len(items):
        reasons.append(f'{len(items)} layers but {len(mains)} data layers')
        return reasons
    if [track_uid(t) for t in mains] != [item.get(UID_KEY) for item in items]:
        reasons.append('layers were added, removed or reordered')
    obj_tracks = obj.animation_data.nla_tracks
    for index, (track, item) in enumerate(zip(mains, items)):
        if _layer_name_of(track) != item.name:
            reasons.append(f'layer {index} was renamed to "{item.name}"')
        if index < len(obj_tracks):
            source = obj_tracks[index]
            if track.mute != source.mute:
                reasons.append(f'layer "{item.name}" mute differs')
            if len(track.strips) and len(source.strips) and                     track.strips[0].blend_type != source.strips[0].blend_type:
                reasons.append(f'layer "{item.name}" blend type differs')
    return reasons


def in_sync(obj):
    data = data_block(obj)
    if data is None or not compat.anim_layers_enabled(obj) or not managed(obj):
        return True
    return _signatures.get(obj.name) == _signature(obj, data)


# --------------------------------------------------------------------------
# Handlers and operator
# --------------------------------------------------------------------------

@bpy.app.handlers.persistent
def _depsgraph_post(scene, depsgraph=None):
    if _busy or compat.is_paused() or not compat.integration_enabled():
        return
    from ...swing.live_physics import is_updating
    if is_updating():
        return
    try:
        sync_all(scene)
    except (ReferenceError, RuntimeError, AttributeError) as error:
        print(f'[Smash Ultimate] data layer sync skipped: {error}')


@bpy.app.handlers.persistent
def _save_pre(*_args):
    if compat.integration_enabled():
        try:
            sync_all()
        except (ReferenceError, RuntimeError, AttributeError) as error:
            print(f'[Smash Ultimate] data layer sync before save skipped: {error}')


class SUB_OP_sync_data_layers(bpy.types.Operator):
    bl_idname = 'sub.sync_data_layers'
    bl_label = 'Sync Data Layers'
    bl_description = ('Mirror Animation Layers onto the material/visibility (or camera lens) '
                      'layers of the active object')
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return compat.anim_layers_enabled(context.object) and data_block(context.object) is not None

    def execute(self, context):
        sync(context.object, force=True)
        return {'FINISHED'}


class SUB_OP_remove_data_layers(bpy.types.Operator):
    bl_idname = 'sub.remove_data_layers'
    bl_label = 'Remove Data Layers'
    bl_description = ('Delete the material/visibility (or camera lens) layers of the active object. '
                      'The base layer\'s data animation is kept')
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return managed(context.object)

    def execute(self, context):
        remove_layers(context.object)
        return {'FINISHED'}


CLASSES = (SUB_OP_sync_data_layers, SUB_OP_remove_data_layers)


def register():
    for cls in CLASSES:
        bpy.utils.register_class(cls)
    if _depsgraph_post not in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.append(_depsgraph_post)
    if _save_pre not in bpy.app.handlers.save_pre:
        bpy.app.handlers.save_pre.append(_save_pre)


def unregister():
    for handlers, fn in ((bpy.app.handlers.depsgraph_update_post, _depsgraph_post),
                         (bpy.app.handlers.save_pre, _save_pre)):
        if fn in handlers:
            handlers.remove(fn)
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
