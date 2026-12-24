"""Adapter for the stock Animation Layers add-on (AL).

This is the only module that knows AL's internals. AL is a paid third-party
add-on: it is never bundled or modified here, and every feature below turns
itself off when the piece of AL it needs is missing.

What AL gives us (stock v2.2.10):
- ``Object.als`` (settings), ``Object.Anim_Layers`` (layer items), one NLA
  track per layer (layer i == ``nla_tracks[i]``, one strip each), the active
  layer edited in NLA tweak mode.
- ``subscriptions.subscriptions_remove()`` / ``subscriptions_add(scene)``,
  which take its depsgraph/frame handlers and msgbus subscriptions off and on.
  Rebuilding armatures while those run crashes Blender.
- ``ANIMLAYERS_PT_VIEW_3D_List``, its layer-list panel.

AL turns itself off whenever ``use_nla`` is false, and its ``load_action``
update ignores layers other than the active one, so the helpers below change
NLA data directly while AL is paused and write AL's own properties as ID
properties, which skips its update callbacks.
"""

from __future__ import annotations

import sys
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field

import bpy

TESTED_VERSIONS = ((2, 2, 10),)
LIST_PANEL = 'ANIMLAYERS_PT_VIEW_3D_List'


# --------------------------------------------------------------------------
# Detection
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class AnimLayersInfo:
    package: str
    version: tuple | None
    subscriptions: object | None
    features: frozenset = field(default_factory=frozenset)

    @property
    def tested(self):
        return self.version in TESTED_VERSIONS

    def has(self, feature):
        return feature in self.features


_cache = {'key': None, 'info': None}
_warned = set()


def _settings_class():
    prop = bpy.types.Object.bl_rna.properties.get('als')
    if prop is None or 'Anim_Layers' not in bpy.types.Object.bl_rna.properties:
        return None
    return bpy.types.PropertyGroup.bl_rna_get_subclass_py(prop.fixed_type.identifier)


def detect():
    """AnimLayersInfo for the enabled AL add-on, or None when it is not enabled.

    The package is read from AL's registered settings class, so it is found
    whether AL is a legacy add-on or an extension, under any folder name.
    """
    cls = _settings_class()
    if cls is None:
        _cache['key'] = _cache['info'] = None
        return None
    if _cache['key'] is cls:
        return _cache['info']
    module = sys.modules.get(cls.__module__)
    package = (getattr(module, '__package__', None) or cls.__module__) if module else cls.__module__
    root = sys.modules.get(package)
    version = None
    bl_info = getattr(root, 'bl_info', None)
    if isinstance(bl_info, dict) and bl_info.get('version'):
        version = tuple(bl_info['version'])
    subscriptions = sys.modules.get(package + '.subscriptions')
    features = {'layers'}
    if subscriptions is not None and callable(getattr(subscriptions, 'subscriptions_remove', None)) \
            and callable(getattr(subscriptions, 'subscriptions_add', None)):
        features.add('pause')
    elif _foreign_handlers(package):
        features.add('pause_fallback')
    if bpy.types.Panel.bl_rna_get_subclass_py(LIST_PANEL) is not None:
        features.add('panel')
    if hasattr(bpy.types, 'ANIM_OT_add_anim_layer') or _operator_exists('anim.add_anim_layer'):
        features.add('add_layer')
    info = AnimLayersInfo(package, version, subscriptions, frozenset(features))
    _cache['key'], _cache['info'] = cls, info
    if not info.tested and package not in _warned:
        _warned.add(package)
        print(f'[Smash Ultimate] {untested_message(info)}')
    return info


def _operator_exists(idname):
    group, name = idname.split('.')
    try:
        getattr(getattr(bpy.ops, group), name).get_rna_type()
        return True
    except (AttributeError, KeyError):
        return False


def untested_message(info=None):
    info = info or detect()
    if info is None or info.tested:
        return ''
    found = '.'.join(map(str, info.version)) if info.version else 'unknown'
    tested = ', '.join('.'.join(map(str, v)) for v in TESTED_VERSIONS)
    return (f'Animation Layers {found} has not been tested with the Smash add-on '
            f'(tested: {tested}). Features whose parts are missing stay off.')


def available():
    return detect() is not None


# --------------------------------------------------------------------------
# Opt-in setting
# --------------------------------------------------------------------------
# The integration is off until the user turns it on (Preferences, or the
# one-time prompt). Off hides the layer features: layered objects are treated
# as plain ones. The safety parts stay on whenever AL is enabled: pausing AL
# around rebuilds (``paused``/``snapshot``) and exporting the evaluated NLA
# stack (``needs_stack_eval``).
#
# The value lives in the add-on's JSON state file, not in add-on preferences,
# so it survives unsaved preferences; the preference property reads and
# writes it through ``integration_setting``/``set_integration_setting``.

STATE_KEY = 'anim_layers_integration'
PROMPTED_KEY = 'anim_layers_prompted'
_setting = {'value': None}


def integration_setting():
    """The user's choice (default False), read from the state file once."""
    if _setting['value'] is None:
        from ...core.user_state import load_state
        _setting['value'] = bool(load_state().get(STATE_KEY, False))
    return _setting['value']


def set_integration_setting(value):
    from ...core.user_state import update_state
    _setting['value'] = bool(value)
    update_state(**{STATE_KEY: bool(value)})


def integration_enabled():
    """True when the user turned the integration on and AL is enabled."""
    return integration_setting() and available()


def should_prompt():
    """Offer the integration once: AL is enabled and the user was never asked."""
    from ...core.user_state import load_state
    state = load_state()
    if state.get(PROMPTED_KEY) or STATE_KEY in state:
        return False
    return available()


def record_prompt_answer(enable):
    from ...core.user_state import update_state
    _setting['value'] = bool(enable)
    update_state(**{PROMPTED_KEY: True, STATE_KEY: bool(enable)})


# --------------------------------------------------------------------------
# Layer state queries
# --------------------------------------------------------------------------

_plain_objects = set()


@contextmanager
def plain_scope(obj):
    """Treat ``obj`` as an ordinary single-action object for the with-block.

    Used while an import, a whole-action tool or a flattened edit session has
    temporarily put the object in plain mode (NLA off, one assigned action).
    Nested tools then bind that action directly instead of writing into an AL
    layer, which would clear the action the outer operation is building.
    """
    key = obj.as_pointer()
    nested = key in _plain_objects
    _plain_objects.add(key)
    try:
        yield
    finally:
        if not nested:
            _plain_objects.discard(key)


def in_plain_scope(obj):
    try:
        return obj is not None and obj.as_pointer() in _plain_objects
    except ReferenceError:
        return False


def anim_layers_enabled(obj):
    """True when Animation Layers is on for this object with at least one layer
    (and the object is not temporarily in plain mode, see ``plain_scope``).
    Always False while the integration is turned off."""
    if obj is None or not integration_setting() or in_plain_scope(obj):
        return False
    als = getattr(obj, 'als', None)
    layers = getattr(obj, 'Anim_Layers', None)
    if als is None or layers is None:
        return False
    try:
        return bool(als.turn_on) and len(layers) > 0 and getattr(als, 'data_type', 'OBJECT') == 'OBJECT'
    except (AttributeError, ReferenceError):
        return False


enabled = anim_layers_enabled


def layers(obj):
    return list(obj.Anim_Layers) if anim_layers_enabled(obj) else []


def active_index(obj):
    if not anim_layers_enabled(obj):
        return 0
    return max(0, min(int(obj.als.layer_index or 0), len(obj.Anim_Layers) - 1))


def is_non_base_anim_layer(obj):
    """True when Anim Layers is on and the active layer is not the base (index 0)."""
    return anim_layers_enabled(obj) and active_index(obj) > 0


def active_blend_type(obj):
    """Blend type of the active layer's strip, 'REPLACE' without layers."""
    if not anim_layers_enabled(obj):
        return 'REPLACE'
    strip = layer_strip(obj, active_index(obj))
    return strip.blend_type if strip is not None else 'REPLACE'


def layer_strip(obj, index):
    anim = getattr(obj, 'animation_data', None)
    if anim is None or not (0 <= index < len(anim.nla_tracks)):
        return None
    track = anim.nla_tracks[index]
    return track.strips[0] if len(track.strips) else None


def unmuted_track_count(anim_data):
    if anim_data is None or not anim_data.use_nla:
        return 0
    tracks = list(anim_data.nla_tracks)
    if any(t.is_solo for t in tracks):
        return sum(1 for t in tracks if t.is_solo and len(t.strips))
    return sum(1 for t in tracks if not t.mute and len(t.strips))


def upper_layer_actions(obj):
    """Actions playing on AL layers above the base: edits, not motions."""
    if not anim_layers_enabled(obj):
        return set()
    found = set()
    for index in range(1, len(obj.animation_data.nla_tracks)):
        strip = layer_strip(obj, index)
        if strip is not None and strip.action is not None:
            found.add(strip.action)
    return found


def needs_stack_eval(id_data):
    """True when what Blender shows for id_data is more than its assigned action.

    That is: AL is on for it, or NLA is enabled with at least one unmuted
    track. Exports then sample the evaluated stack instead of reading one
    action's F-curves.
    """
    if id_data is None:
        return False
    if isinstance(id_data, bpy.types.Object) and anim_layers_enabled(id_data):
        return True
    return unmuted_track_count(getattr(id_data, 'animation_data', None)) > 0


def base_action(id_data):
    """The action that names this animation: AL's base layer, else the assigned
    action, else the lowest unmuted strip's action."""
    anim = getattr(id_data, 'animation_data', None)
    if anim is None:
        return None
    if isinstance(id_data, bpy.types.Object) and anim_layers_enabled(id_data):
        strip = layer_strip(id_data, 0)
        if strip is not None and strip.action is not None:
            return strip.action
    if anim.action is not None and not anim.use_tweak_mode:
        return anim.action
    for track in anim.nla_tracks:
        if not track.mute and len(track.strips) and track.strips[0].action is not None:
            return track.strips[0].action
    return anim.action


def stack_actions(id_data, contributing_only=False):
    """Actions that can contribute to id_data's evaluated animation.

    With ``contributing_only``, muted tracks and strips are skipped and a
    soloed track excludes the others, matching Blender's NLA evaluation."""
    anim = getattr(id_data, 'animation_data', None)
    if anim is None:
        return []
    found = []
    if anim.action is not None:
        found.append(anim.action)
    tracks = list(anim.nla_tracks)
    solo = any(t.is_solo for t in tracks)
    for track in tracks:
        if contributing_only:
            if not anim.use_nla or (solo and not track.is_solo) or (not solo and track.mute):
                continue
        for strip in track.strips:
            if contributing_only and strip.mute:
                continue
            if strip.action is not None and strip.action not in found:
                found.append(strip.action)
    return found


@contextmanager
def stack_live(id_datas):
    """Leave NLA tweak mode so every unmuted layer evaluates (including those above
    the one being edited). Callers wrap this in ``snapshot``, which restores it."""
    for id_data in id_datas:
        anim = getattr(id_data, 'animation_data', None)
        if anim is not None and anim.use_tweak_mode:
            anim.use_tweak_mode = False
    yield


# --------------------------------------------------------------------------
# Pausing AL (and the Smash data-layer sync)
# --------------------------------------------------------------------------

_pause_depth = 0


def is_paused():
    """True inside paused(); the Smash data-layer sync checks this."""
    return _pause_depth > 0


def _foreign_handlers(package):
    prefix = package + '.'
    found = []
    for name in ('depsgraph_update_pre', 'depsgraph_update_post', 'frame_change_pre', 'frame_change_post'):
        handlers = getattr(bpy.app.handlers, name)
        for handler in handlers:
            module = getattr(handler, '__module__', '') or ''
            if module == package or module.startswith(prefix):
                found.append((handlers, handler))
    return found


def _al_handlers_active(info):
    sub = info.subscriptions
    handler = getattr(sub, 'check_handler', None)
    return handler is not None and handler in bpy.app.handlers.depsgraph_update_pre


@contextmanager
def paused(scene=None):
    """Suspend AL's handlers and msgbus subscriptions for the with-block.

    They come back afterwards only if they were running before, so nesting
    and files without AL objects are left as they were.
    """
    global _pause_depth
    info = detect()
    resume = None
    if info is not None and info.has('pause'):
        if _al_handlers_active(info):
            info.subscriptions.subscriptions_remove()
            resume = lambda: info.subscriptions.subscriptions_add(scene or bpy.context.scene)
    elif info is not None:
        removed = _foreign_handlers(info.package)
        if removed:
            print('[Smash Ultimate] Animation Layers has no subscriptions_remove; '
                  'pausing its handlers only (msgbus subscriptions stay active).')
        for handlers, handler in removed:
            handlers.remove(handler)
        if removed:
            resume = lambda: [handlers.append(handler) for handlers, handler in removed
                              if handler not in handlers]
    _pause_depth += 1
    try:
        yield
    finally:
        _pause_depth -= 1
        if resume is not None:
            resume()


# Old names used across the add-on.
anim_layers_paused = paused


def maybe_paused():
    return paused() if available() else nullcontext()


# --------------------------------------------------------------------------
# Snapshot / restore
# --------------------------------------------------------------------------

def _anim_state(anim):
    tracks = []
    for index, track in enumerate(anim.nla_tracks):
        strips = []
        for strip in track.strips:
            strips.append({
                'name': strip.name, 'action': strip.action,
                'slot': getattr(strip, 'action_slot', None),
                'blend_type': strip.blend_type, 'influence': strip.influence,
                'use_animated_influence': strip.use_animated_influence,
                'mute': strip.mute, 'select': strip.select,
                'frame_start': strip.frame_start, 'frame_end': strip.frame_end,
                'action_frame_start': strip.action_frame_start,
                'action_frame_end': strip.action_frame_end,
                'scale': strip.scale, 'repeat': strip.repeat,
            })
        tracks.append({'name': track.name, 'mute': track.mute, 'is_solo': track.is_solo,
                       'select': track.select, 'lock': track.lock, 'strips': strips})
    active = anim.nla_tracks.active
    return {
        'tweak': anim.use_tweak_mode,
        'action': None if anim.use_tweak_mode else anim.action,
        'slot': None if anim.use_tweak_mode else getattr(anim, 'action_slot', None),
        'use_nla': anim.use_nla,
        'action_blend_type': anim.action_blend_type,
        'action_influence': anim.action_influence,
        'active_track': active.name if active is not None else None,
        'tracks': tracks,
    }


def _set_slot(owner, value, attr='action_slot'):
    if value is None or not hasattr(owner, attr):
        return
    try:
        setattr(owner, attr, value)
    except (AttributeError, TypeError, RuntimeError, ReferenceError):
        pass


def _restore_anim(id_data, state):
    from ..data_overlay import BASE
    anim = id_data.animation_data
    if state is None:
        if anim is not None:
            id_data.animation_data_clear()
        return
    if anim is None:
        anim = id_data.animation_data_create()
    if anim.use_tweak_mode:
        anim.use_tweak_mode = False
    # Match by position when the stack kept its shape (AL renames tracks after
    # their actions), otherwise by name.
    tracks = list(anim.nla_tracks)
    if len(tracks) == len(state['tracks']):
        pairs = list(zip(tracks, state['tracks']))
    else:
        by_name = {t['name']: t for t in state['tracks']}
        pairs = [(t, by_name[t.name]) for t in tracks if t.name in by_name]
    for track, saved in pairs:
        if track.name != saved['name']:
            track.name = saved['name']
        track.mute = saved['mute']
        track.lock = saved['lock']
        track.select = saved['select']
        if track.name == BASE and not saved['strips']:
            for strip in list(track.strips):
                track.strips.remove(strip)
        for strip, s in zip(track.strips, saved['strips']):
            if strip.name != s['name']:
                strip.name = s['name']
            if strip.action != s['action']:
                strip.action = s['action']
                _set_timing(strip, s)
            _set_slot(strip, s['slot'])
            strip.blend_type = s['blend_type']
            strip.use_animated_influence = s['use_animated_influence']
            if not s['use_animated_influence']:
                strip.influence = s['influence']
            strip.mute = s['mute']
            strip.select = s['select']
    for track, saved in pairs:
        if saved['is_solo'] != track.is_solo:
            track.is_solo = saved['is_solo']
    anim.use_nla = state['use_nla']
    anim.action_blend_type = state['action_blend_type']
    anim.action_influence = state['action_influence']
    active = anim.nla_tracks.get(state['active_track']) if state['active_track'] else None
    if active is not None:
        anim.nla_tracks.active = active
    if state['tweak']:
        if anim.action is not None:
            anim.action = None
        enter_tweak(anim)
    else:
        if anim.action != state['action']:
            anim.action = state['action']
        _set_slot(anim, state['slot'])


def _set_timing(strip, timing):
    """Reapply recorded strip timing (action range, scale, repeat, position)."""
    strip.action_frame_start = timing['action_frame_start']
    strip.action_frame_end = timing['action_frame_end']
    strip.scale = timing['scale']
    strip.repeat = timing['repeat']
    if strip.frame_start != timing['frame_start']:
        strip.frame_start_ui = timing['frame_start']
    # AL writes frame_end directly (independent of the action range).
    if 'frame_end' in timing and strip.frame_end != timing['frame_end']:
        strip.frame_end = timing['frame_end']


def enter_tweak(anim):
    """Enter NLA tweak mode through RNA and point the animation data's slot at
    the tweaked strip's. RNA leaves the previous action's slot assigned, which
    AL's handler then copies onto the strip (and Blender rejects)."""
    anim.use_tweak_mode = True
    if not anim.use_tweak_mode or not hasattr(anim, 'action_slot'):
        return
    track = anim.nla_tracks.active
    strip = None
    if track is not None:
        strip = next((s for s in track.strips if s.select), None) or (track.strips[0] if len(track.strips) else None)
    slot = getattr(strip, 'action_slot', None) if strip is not None else None
    if slot is not None and anim.action_slot != slot:
        try:
            anim.action_slot = slot
        except (AttributeError, TypeError, RuntimeError):
            pass


def _layer_state(obj):
    if getattr(obj, 'als', None) is None:
        return None
    items = [{k: item.get(k) for k in ('mute', 'solo', 'lock', 'action')} | {'name': item.get('name')}
             for item in obj.Anim_Layers]
    return {'turn_on': obj.als.get('turn_on'), 'layer_index': obj.als.get('layer_index'),
            'blend_type': obj.als.get('blend_type'), 'items': items}


def _restore_layer_state(obj, state):
    if state is None:
        return
    for key in ('turn_on', 'layer_index', 'blend_type'):
        if state[key] is None:
            if key in obj.als:
                del obj.als[key]
        else:
            obj.als[key] = state[key]
    for item, saved in zip(obj.Anim_Layers, state['items']):
        for key in ('mute', 'solo', 'lock', 'action', 'name'):
            if saved[key] is None:
                if key in item:
                    del item[key]
            else:
                item[key] = saved[key]


@contextmanager
def snapshot(obj, context=None, *, include_data=True, pause=True):
    """Record every animation/NLA/AL field this add-on may touch; restore it on exit.

    Restores on success, error and cancel. Covers the object and (by default)
    its data block, AL's settings and layer flags, and the scene frame.
    """
    context = context or bpy.context
    scene = context.scene
    owners = [obj]
    data = getattr(obj, 'data', None)
    if include_data and data is not None and hasattr(data, 'animation_data'):
        owners.append(data)
    anim_states = [(o, _anim_state(o.animation_data) if o.animation_data else None) for o in owners]
    layer_state = _layer_state(obj)
    frame = (scene.frame_current, scene.frame_subframe)
    guard = paused(scene) if pause else nullcontext()
    with guard:
        try:
            yield
        finally:
            for owner, state in anim_states:
                try:
                    _restore_anim(owner, state)
                except ReferenceError:
                    pass
            _restore_layer_state(obj, layer_state)
            scene.frame_set(frame[0], subframe=frame[1])


# --------------------------------------------------------------------------
# Layer operations
# --------------------------------------------------------------------------

def _sync_strip_to_action(strip, action, offset):
    """Fit the strip to action's range, keeping action frame N at scene frame
    N + offset (AL's convention: strip start == action start + layer offset)."""
    start, end = action.frame_range
    if end <= start:
        end = start + 1
    strip.action_frame_start = start
    strip.action_frame_end = end
    strip.frame_start_ui = start + offset


def set_layer_action(obj, index, action, *, id_data=None, rename=None):
    """Point layer ``index`` at ``action`` without turning AL off.

    ``id_data`` defaults to the object; pass ``obj.data`` for a companion
    data layer (same index). AL's own layer item is updated as an ID property.
    """
    owner = id_data or obj
    anim = owner.animation_data or owner.animation_data_create()
    if not (0 <= index < len(anim.nla_tracks)):
        raise IndexError(f'{owner.name} has no NLA layer {index}')
    from ...core.blender_compat import playable_action_slot
    with paused():
        tweak = anim.use_tweak_mode
        if tweak:
            anim.use_tweak_mode = False
        track = anim.nla_tracks[index]
        # AL fits layers without a custom range to the scene (frame N plays at
        # frame N); keep that timing, or AL asks to switch to a custom range.
        keep_timing = (owner is obj and anim_layers_enabled(obj) and index < len(obj.Anim_Layers)
                       and not obj.Anim_Layers[index].get('custom_frame_range', False))
        preferred_slot = None
        if len(track.strips):
            strip = track.strips[0]
            if strip.action == action:
                preferred_slot = getattr(strip, 'action_slot', None)
            timing = {k: getattr(strip, k) for k in ('action_frame_start', 'action_frame_end',
                                                     'scale', 'repeat', 'frame_start', 'frame_end')}
            offset = strip.frame_start - strip.action_frame_start
            strip.action = action
        else:
            strip = track.strips.new(action.name, int(action.frame_range[0]), action)
            timing, offset, keep_timing = None, 0.0, False
        if action is not None:
            if keep_timing:
                _set_timing(strip, timing)
            else:
                _sync_strip_to_action(strip, action, offset)
            _set_slot(strip, playable_action_slot(action, owner, preferred=preferred_slot))
        if owner is obj and anim_layers_enabled(obj) and index < len(obj.Anim_Layers):
            item = obj.Anim_Layers[index]
            item['action'] = action
            auto = obj.als.get('auto_rename', True) if rename is None else rename
            if auto and action is not None:
                item['name'] = action.name
                track.name = action.name
                strip.name = action.name
        if tweak:
            if anim.action is not None:
                anim.action = None
            enter_tweak(anim)
    return strip


def add_layer(obj, name=None, context=None):
    """Add an AL layer above the others; returns its index."""
    context = context or bpy.context
    info = detect()
    if info is None or not info.has('add_layer'):
        raise RuntimeError('Animation Layers is not available')
    if not obj.als.turn_on:
        obj.als.turn_on = True
    before = {t.as_pointer() for t in obj.animation_data.nla_tracks}
    selected = [obj]
    with context.temp_override(object=obj, active_object=obj,
                               selected_objects=selected, selected_editable_objects=selected):
        bpy.ops.anim.add_anim_layer()
    tracks = obj.animation_data.nla_tracks
    index = next((i for i, t in enumerate(tracks) if t.as_pointer() not in before), len(tracks) - 1)
    if name:
        obj.Anim_Layers[index]['name'] = name
        tracks[index].name = name
    return index


def panel_id():
    info = detect()
    return LIST_PANEL if info is not None and info.has('panel') else None


AL_PANELS = {
    'List': 'ANIMLAYERS_PT_VIEW_3D_List',
    'Settings': 'ANIMLAYERS_PT_VIEW_3D_Settings',
    'Tools': 'ANIMLAYERS_PT_VIEW_3D_Tools',
    'Ops': 'ANIMLAYERS_PT_VIEW_3D_Ops',
}


def draw_al_panel(kind, layout, context):
    """Draw one of AL's own panels into ``layout``.

    AL's panel draw functions only use ``self.layout`` (and the updater's
    notice box), so a stand-in object lets us place them in our own columns
    without registering, subclassing or changing anything of AL's.
    """
    cls = bpy.types.Panel.bl_rna_get_subclass_py(AL_PANELS[kind])
    if cls is None:
        return False
    from types import SimpleNamespace
    proxy = SimpleNamespace(layout=layout, bl_idname=cls.bl_idname, bl_label=cls.bl_label,
                            bl_space_type=getattr(cls, 'bl_space_type', 'VIEW_3D'),
                            bl_region_type=getattr(cls, 'bl_region_type', 'UI'))
    try:
        cls.draw(proxy, context)
    except Exception as error:  # a newer AL may draw differently; never break our panel
        layout.label(text=f'Animation Layers could not draw "{cls.bl_label}": {error}', icon='ERROR')
    return True


def _anim_data_for_al(obj):
    if obj is None:
        return None
    als = getattr(obj, 'als', None)
    if getattr(als, 'data_type', 'OBJECT') == 'SHAPE_KEYS':
        shape_keys = getattr(getattr(obj, 'data', None), 'shape_keys', None)
        return getattr(shape_keys, 'animation_data', None) if shape_keys is not None else None
    return getattr(obj, 'animation_data', None)


def draw_embedded_ui(layout, context, obj=None, *, show_tools=True):
    """Draw Animation Layers controls inline in a Smash Ultimate panel.

    Uses Animation Layers' registered properties, UIList and operators directly
    so it works with both stock and modified Animation Layers add-ons without
    a floating popover.
    """
    obj = obj if obj is not None else getattr(context, 'object', None)
    if obj is None:
        layout.label(text='Select an object to use Animation Layers', icon='INFO')
        return False
    als = getattr(obj, 'als', None)
    if als is None or not hasattr(obj, 'Anim_Layers'):
        layout.label(text='Animation Layers not available on this object', icon='ERROR')
        return False

    try:
        anim_data = _anim_data_for_al(obj)
        row = layout.row()
        row.prop(als, 'turn_on')
        if not als.turn_on:
            return True

        if getattr(obj, 'data', None) is not None and hasattr(obj.data, 'shape_keys'):
            split = layout.split(factor=0.4, align=True)
            split.label(text='Data Type:')
            split.prop(als, 'data_type', text='')

        row = layout.row()
        row.template_list(
            'LAYERS_UL_list', '', obj, 'Anim_Layers',
            als, 'layer_index', rows=2,
        )
        col = row.column(align=True)
        col.operator('anim.add_anim_layer', text='', icon='ADD')
        col.operator('anim.remove_anim_layer', text='', icon='REMOVE')
        col.separator()
        col.operator('anim.layer_move_up', text='', icon='TRIA_UP')
        col.operator('anim.layer_move_down', text='', icon='TRIA_DOWN')

        nla_tracks = getattr(anim_data, 'nla_tracks', None)
        layer_count = len(obj.Anim_Layers)
        if nla_tracks is None or not layer_count:
            return True
        idx = int(getattr(als, 'layer_index', 0) or 0)
        if not (0 <= idx < len(nla_tracks)) or idx >= layer_count:
            return True

        track = nla_tracks[idx]
        if not len(track.strips):
            return True
        strip = track.strips[0]
        fcurves = getattr(strip, 'fcurves', None)
        inf_curve = fcurves[0] if fcurves and len(fcurves) else None
        scene_als = getattr(getattr(context, 'scene', None), 'als', None)

        col = layout.column(align=True)
        row = col.row()
        if inf_curve is not None and len(inf_curve.keyframe_points) and not inf_curve.mute:
            row.prop(strip, 'influence', slider=True, text='Influence')
        else:
            row.prop(obj.Anim_Layers[idx], 'influence', slider=True, text='Influence')

        if inf_curve is not None and scene_als is not None:
            row.prop(scene_als, 'influence_settings', text='', icon='SETTINGS')
            if scene_als.influence_settings:
                split = layout.split(factor=0.4)
                global_local = 'Global' if scene_als.influence_global else 'Local'
                split.prop(scene_als, 'influence_global', text=global_local, toggle=True)
                inf_row = split.row()
                inf_row.alignment = 'RIGHT'
                inf_row.operator('anim.select_influence_keys', text='', icon='RESTRICT_SELECT_OFF')
                hide_icon = 'HIDE_ON' if inf_curve.hide else 'HIDE_OFF'
                inf_row.prop(als, 'influence_hide', icon=hide_icon, text='')
                mute_icon = 'MUTE_IPO_OFF' if inf_curve.mute else 'MUTE_IPO_ON'
                inf_row.prop(als, 'influence_mute', icon_only=True, icon=mute_icon)
                lock_icon = 'DECORATE_LOCKED' if inf_curve.lock else 'DECORATE_UNLOCKED'
                inf_row.prop(als, 'influence_lock', icon_only=True, icon=lock_icon)

        row = layout.row()
        row.prop(strip, 'blend_type', text='Blend')
        if obj.type == 'ARMATURE' and obj.mode == 'POSE' and _operator_exists('anim.paste_additive_pose'):
            row = layout.row(align=True)
            op = row.operator('anim.paste_additive_pose', text='Make Additive', icon='POSE_HLT')
            op.from_clipboard = False
            op = row.operator('anim.paste_additive_pose', text='Paste Additive', icon='PASTEDOWN')
            op.from_clipboard = True

        if not show_tools:
            return True

        layout.separator()
        ops_box = layout.box()
        ops_box.label(text='Bake / Layer Ops', icon='NLA')
        ops_box.operator('anim.layers_merge_down', text='Merge / Bake', icon='NLA_PUSHDOWN')
        dup = ops_box.row(align=True)
        dup.operator('anim.duplicate_anim_layer', text='Duplicate Layer', icon='SEQ_STRIP_DUPLICATE')
        icon = 'LINKED' if als.linked else 'UNLINKED'
        dup.prop(als, 'linked', icon_only=True, icon=icon)
        ops_box.operator('anim.extract_selected_bones', text='Extract Selected Bones', icon='SELECT_SUBTRACT')
        ops_box.operator('anim.extract_markers', text='Extract Marked Keyframes', icon='MARKER_HLT')

        tools = layout.box()
        tools.label(text='Layer Tools', icon='TOOL_SETTINGS')
        if not obj.Anim_Layers[idx].lock:
            tools.operator('anim.bones_in_layer', text='Select Bones in Layer', icon='BONE_DATA')
            split = tools.split(factor=0.9, align=True)
            split.prop(als, 'only_selected_bones', text='Affect Only Selected Bones')
            split.operator('fcurves.filter', icon='FILTER', text='')
            tools.operator('anim.layer_reset_keyframes', text='Reset Key Layer ', icon='KEYTYPE_MOVING_HOLD_VEC')
            tools.prop(als, 'inbetweener', text='Inbetweener', slider=True)
            row = tools.row()
            row.operator('anim.share_layer_keys', text='Share Layer Keys')
            row.prop(als, 'share_layer_keys', text='')
            row = tools.row()
            row.operator('anim.layer_cyclic_fcurves', text='Cyclic Fcurves', icon='FCURVE')
            row.operator('anim.layer_cyclic_remove', text='Remove Fcurves', icon='X')
            tools.prop(als, 'view_all_keyframes', text='View Multiple Layer Keyframes')
            if als.view_all_keyframes:
                tools.prop(als, 'edit_all_keyframes')
        return True
    except (AttributeError, IndexError, TypeError, RuntimeError):
        # Fall back to AL's own panels if a future AL version renames its RNA.
        draw_al_panel('List', layout, context)
        if show_tools and anim_layers_enabled(obj):
            draw_al_panel('Ops', layout.box(), context)
            draw_al_panel('Tools', layout.box(), context)
        return True


def layers_summary(obj):
    """Short text for a collapsed layer header: active layer, its blend, then
    the layer count."""
    if not anim_layers_enabled(obj):
        return 'Animation Layers'
    index = active_index(obj)
    strip = layer_strip(obj, index)
    blend = strip.blend_type.title() if strip is not None else '?'
    count = len(obj.Anim_Layers)
    return f'{obj.Anim_Layers[index].name} · {blend} · {count} layer{"s" if count != 1 else ""}'


def draw_layers_entry(layout, obj, context=None, *, expanded_prop='anim_layers_panel_expanded',
                      show_tools=False, show_summary=False, flat=False):
    """Smash-panel inline collapsible section for Animation Layers. ``flat``
    draws the expanded contents with no box or header, for callers that
    supply their own collapsible section."""
    info = detect()
    if info is None or not integration_setting():
        return None
    context = context or bpy.context
    ssp = getattr(getattr(context, 'scene', None), 'sub_scene_properties', None)
    if flat:
        box = layout.column()
        expanded = True
    else:
        box = layout.box()
        header = box.row()
        expanded = bool(getattr(ssp, expanded_prop, True)) if ssp is not None else True
        if ssp is not None and hasattr(ssp, expanded_prop):
            header.prop(
                ssp,
                expanded_prop,
                icon='TRIA_DOWN' if expanded else 'TRIA_RIGHT',
                icon_only=True,
                emboss=False,
            )
        title = layers_summary(obj) if (show_summary and not expanded) else 'Animation Layers'
        header.label(text=title, icon='NLA')
    if expanded:
        if untested_message(info):
            # The full text is printed to the console once; keep the panel short.
            box.label(text='Untested Animation Layers version', icon='INFO')
        draw_embedded_ui(box, context, obj, show_tools=show_tools)
        if show_tools and anim_layers_enabled(obj) and ssp is not None:
            settings_box = box.box()
            settings_header = settings_box.row()
            settings_open = bool(getattr(ssp, 'anim_layers_popup_settings', False))
            settings_header.prop(
                ssp,
                'anim_layers_popup_settings',
                icon='TRIA_DOWN' if settings_open else 'TRIA_RIGHT',
                icon_only=True,
                emboss=False,
            )
            settings_header.label(text='Layer Settings', icon='PREFERENCES')
            if settings_open:
                draw_al_panel('Settings', settings_box, context)
    return box


# --------------------------------------------------------------------------
# Editing layered animation with single-action tools
# --------------------------------------------------------------------------

def _split_path(path):
    """('pose.bones["A"]', 'location') or ('pose.bones["A"]', '["prop"]')."""
    if path.endswith('"]'):
        bracket = path.rfind('["')
        if bracket > path.rfind('.'):
            return path[:bracket], path[bracket:]
    dot = path.rfind('.')
    return (path[:dot], path[dot + 1:]) if dot >= 0 else ('', path)


def _resolve(id_data, path):
    try:
        return id_data.path_resolve(path)
    except ValueError:
        return None


def _set_path(id_data, path, values):
    """Write ``values`` ({index: value}, index -1 for scalars) to an RNA path."""
    owner_path, attr = _split_path(path)
    owner = id_data.path_resolve(owner_path) if owner_path else id_data
    if attr.startswith('["'):
        key = attr[2:-2]
        current = owner[key]
        if hasattr(current, '__len__') and not isinstance(current, str):
            array = list(current)
            for index, value in values.items():
                array[index] = value
            owner[key] = array
        else:
            owner[key] = values.get(-1, values.get(0))
        return
    current = getattr(owner, attr)
    if hasattr(current, '__len__') and not isinstance(current, str):
        array = list(current)
        for index, value in values.items():
            array[index] = type(array[index])(value) if isinstance(array[index], bool) else value
        setattr(owner, attr, array)
    else:
        value = values.get(-1, values.get(0))
        setattr(owner, attr, type(current)(value) if isinstance(current, (bool, int)) else value)


def _channel_keys(action, id_type):
    from ..fcurve_compat import get_all_action_fcurves
    keys = {}
    for fc in get_all_action_fcurves(action, id_type):
        keys[(fc.data_path, fc.array_index)] = [tuple(k.co) for k in fc.keyframe_points]
    return keys


def upper_layer_conflicts(obj, data_paths):
    """Names of unmuted layers above the active one animating any of data_paths."""
    if not anim_layers_enabled(obj):
        return []
    from ..fcurve_compat import get_all_action_fcurves
    wanted = set(data_paths)
    names = []
    tracks = obj.animation_data.nla_tracks
    for index in range(active_index(obj) + 1, len(tracks)):
        track = tracks[index]
        strip = track.strips[0] if len(track.strips) else None
        if track.mute or strip is None or strip.mute or strip.action is None:
            continue
        if any(fc.data_path in wanted for fc in get_all_action_fcurves(strip.action, 'OBJECT')):
            names.append(track.name)
    return names


@contextmanager
def _active_layer_tweak(obj):
    """Tweak mode on the active AL layer for the with-block (Blender then
    remaps inserted keys through the NLA stack), restored afterwards."""
    anim = obj.animation_data
    was = anim.use_tweak_mode
    index = active_index(obj)
    target = anim.nla_tracks[index]
    # AL ties an item's lock to tweak mode: its handler leaves tweak mode while
    # the active item is locked. Unlock it for the block, as AL's UI does.
    item = obj.Anim_Layers[index]
    lock = item.get('lock')
    item['lock'] = False
    if not was or anim.nla_tracks.active != target:
        if anim.use_tweak_mode:
            anim.use_tweak_mode = False
        for track in anim.nla_tracks:
            track.select = track == target
            for strip in track.strips:
                strip.select = track == target
        anim.nla_tracks.active = target
        if anim.action is not None:
            anim.action = None
        anim.use_nla = True
        enter_tweak(anim)
    try:
        yield
    finally:
        if not was and anim.use_tweak_mode:
            anim.use_tweak_mode = False
        if lock is None:
            item.pop('lock', None)
        elif not anim.use_tweak_mode:
            item['lock'] = lock


def write_pose_to_active_layer(context, obj, frame_values, group_for=None, *, strict=False):
    """Key absolute values into the active AL layer so the layers up to and
    including it combine to exactly those values.

    ``frame_values`` is {frame: {data_path: {index: value}}} (index -1 for
    scalars). Replace layers receive the values as they are; Add, Subtract
    and Combine layers receive offsets, solved by Blender's own NLA keyframe
    remapping (keys inserted in tweak mode on that layer). The layer's blend
    type is never changed. Returns the names of unmuted layers above the
    active one that animate the same channels (their result will differ).
    """
    if not frame_values:
        return []
    scene = context.scene
    frame = (scene.frame_current, scene.frame_subframe)
    paths = {path for values in frame_values.values() for path in values}
    with paused(scene), _active_layer_tweak(obj):
        if strict:
            from ..fcurve_compat import writable_bake_curves
            # Blender remaps layer values while keying. An offset measured on
            # the flattened action cannot safely be subtracted in layer space.
            for fc in writable_bake_curves(obj, paths).values():
                if any(not mod.mute for mod in fc.modifiers):
                    raise RuntimeError(f"Cannot bake modified layer channel {fc.data_path}")
        for number in sorted(frame_values):
            scene.frame_set(int(number // 1), subframe=number % 1)
            for path, values in frame_values[number].items():
                _set_path(obj, path, values)
            for path in frame_values[number]:
                group = group_for(path) if group_for else ''
                inserted = obj.keyframe_insert(path, frame=number, **({'group': group} if group else {}))
                if strict and not inserted:
                    raise RuntimeError(f"Cannot key {path} on frame {number}")
    scene.frame_set(frame[0], subframe=frame[1])
    conflicts = upper_layer_conflicts(obj, paths)
    if conflicts:
        print(f'[Smash Ultimate] Layers above the active one also animate these channels, '
              f'so the final pose will differ: {", ".join(conflicts)}')
    return conflicts


def _bone_group(path):
    if path.startswith('pose.bones["'):
        return path.split('"')[1]
    return ''


@contextmanager
def layer_edit_session(obj, context=None, frame_range=None, *, strict=False, preserve_subframes=False):
    """Let a single-action tool edit a layered animation.

    Without layers this binds the action that drives the viewport and turns
    NLA off for keying (the tools' usual environment). With Animation Layers
    on, the evaluated stack is flattened into a temporary action the tool
    reads and keys as usual; afterwards every channel it changed is written
    back into the active layer with ``write_pose_to_active_layer``, and the
    temporary action is removed. Other layers are never modified.
    """
    context = context or bpy.context
    if not anim_layers_enabled(obj):
        with _bind_plain(obj, context) as action:
            yield action
        return
    from ..fcurve_compat import get_all_action_fcurves, new_fcurve
    from ...core.blender_compat import assign_action, ensure_action_slot
    scene = context.scene
    start, end = frame_range or (scene.frame_start, scene.frame_end)
    start, end = int(start), int(end)
    base = base_action(obj)
    flat = bpy.data.actions.new(f'{base.name if base else obj.name} Layer Edit')
    ensure_action_slot(flat, obj)
    changes = {}
    try:
        with snapshot(obj, context, include_data=False):
            channels = {}
            with stack_live((obj,)):
                for action in stack_actions(obj, contributing_only=True):
                    for fc in get_all_action_fcurves(action, 'OBJECT'):
                        if _resolve(obj, fc.data_path) is not None:
                            group = fc.group.name if fc.group else _bone_group(fc.data_path)
                            channels.setdefault((fc.data_path, fc.array_index), group)
                samples = {key: [] for key in channels}
                times = range(start, end + 1)
                if strict:
                    step = 4 if preserve_subframes else 1
                    raw_times = {i / step for i in range(start * step, end * step + 1)}
                    for action in stack_actions(obj, contributing_only=True):
                        for fc in get_all_action_fcurves(action, 'OBJECT'):
                            raw_times.update(k.co.x for k in fc.keyframe_points if start <= k.co.x <= end)
                    times = []
                    for t in sorted(raw_times):
                        if not times or t - times[-1] > 0.011:
                            times.append(t)
                for number in times:
                    scene.frame_set(int(number // 1), subframe=number % 1)
                    for (path, index), values in samples.items():
                        value = _resolve(obj, path)
                        if hasattr(value, '__len__') and not isinstance(value, str):
                            value = value[index] if index < len(value) else None
                        if value is not None:
                            values.append((float(number), float(value)))
            for (path, index), values in samples.items():
                fc = new_fcurve(flat, path, index, channels[(path, index)], id_type='OBJECT')
                fc.keyframe_points.add(len(values))
                for point, co in zip(fc.keyframe_points, values):
                    point.co = co
                    point.interpolation = 'LINEAR'
                fc.update()
            anim = obj.animation_data
            anim.use_nla = False
            assign_action(anim, flat)
            before = _channel_keys(flat, 'OBJECT')
            with plain_scope(obj):
                yield flat
            after = _channel_keys(flat, 'OBJECT')
            curves = {(fc.data_path, fc.array_index): fc for fc in get_all_action_fcurves(flat, 'OBJECT')}
            # A changed channel is written back on every frame it is keyed: an
            # offset layer keyed only where the tool changed values would
            # extrapolate those offsets over the frames it left alone.
            changed_paths = {}
            for key, keys in after.items():
                old = dict(before.get(key, ()))
                if any(f not in old or abs(old[f] - v) > 1e-6 for f, v in keys):
                    changed_paths.setdefault(key[0], set())
            for key, keys in after.items():
                if key[0] in changed_paths:
                    changed_paths[key[0]].update(f for f, _ in keys)
            for path, frames in changed_paths.items():
                indices = [k[1] for k in curves if k[0] == path]
                for number in frames:
                    values = {index: curves[(path, index)].evaluate(number) for index in indices}
                    value = _resolve(obj, path)
                    if not (hasattr(value, '__len__') and not isinstance(value, str)):
                        values = {-1: values.get(0, next(iter(values.values())))}
                    changes.setdefault(number, {})[path] = values
        # Snapshot restored: AL is back on the active layer; write the edits.
        write_pose_to_active_layer(context, obj, changes, group_for=_bone_group, strict=strict)
    finally:
        try:
            bpy.data.actions.remove(flat)
        except ReferenceError:
            pass


@contextmanager
def _bind_plain(obj, context=None):
    """Bind the action that drives the viewport and turn NLA off for keying."""
    from ...core.blender_compat import assign_action

    anim = getattr(obj, "animation_data", None) if obj is not None else None
    if anim is None:
        yield None
        return
    target_action, target_slot = viewport_driving_action(obj)
    prev_use_nla = anim.use_nla
    if target_action is not None and anim.action != target_action:
        assign_action(anim, target_action)
        _set_slot(anim, target_slot)
    anim.use_nla = False
    try:
        yield anim.action
    finally:
        anim.use_nla = prev_use_nla


@contextmanager
def isolated_action(obj, context, action, slot):
    """Evaluate a specific pose action without changing the rig's layer stack."""
    from ...swing.live_physics import suspend
    from ...rig.facial.face_picker import snapshot_pose_channels

    with suspend(obj), snapshot(obj, context), plain_scope(obj):
        pose = [(owner, snapshot_pose_channels(owner)) for owner in (obj, *obj.pose.bones)]
        paths = {
            curve.data_path
            for layer in action.layers
            for strip in layer.strips
            if strip.type == 'KEYFRAME' and (bag := strip.channelbag(slot)) is not None
            for curve in bag.fcurves
        }
        non_transforms = {}
        for path in paths:
            if _split_path(path)[1] in {
                'location', 'rotation_euler', 'rotation_quaternion', 'rotation_axis_angle', 'rotation_mode', 'scale',
            }:
                continue
            value = _resolve(obj, path)
            if value is not None:
                non_transforms[path] = (
                    dict(enumerate(value)) if hasattr(value, '__len__') and not isinstance(value, str)
                    else {-1: value}
                )
        anim = obj.animation_data_create()
        if anim.use_tweak_mode:
            anim.use_tweak_mode = False
        anim.use_nla = False
        anim.action = action
        anim.action_slot = slot
        try:
            yield anim
        finally:
            for owner, channels in pose:
                for property_name, value in channels.items():
                    setattr(owner, property_name, value)
            for path, values in non_transforms.items():
                _set_path(obj, path, values)


@contextmanager
def plain_action_mode(obj, context=None):
    """For tools that transform whole actions (mirror, reset): AL paused, NLA
    off, no tweak mode and the active layer's action assigned for the
    with-block; everything restored after."""
    if not anim_layers_enabled(obj):
        yield
        return
    from ...core.blender_compat import assign_action
    active, slot = viewport_driving_action(obj)
    with snapshot(obj, context, include_data=False):
        anim = obj.animation_data
        if anim.use_tweak_mode:
            anim.use_tweak_mode = False
        anim.use_nla = False
        # The tool's "current action" is the active layer's.
        assign_action(anim, active)
        _set_slot(anim, slot)
        with plain_scope(obj):
            yield


# --------------------------------------------------------------------------
# Viewport action lookup
# --------------------------------------------------------------------------

def viewport_driving_action(obj):
    """Action (and slot) that actually drives the viewport pose.

    After Animation Layers Merge/Bake, ``animation_data.action`` is often None and
    only an NLA strip plays. Baking with keyframe_insert then creates an orphan
    action while the strip (what you see) never updates.
    """
    if obj is None:
        return None, None
    anim = getattr(obj, "animation_data", None)
    if anim is None:
        return None, None

    if anim_layers_enabled(obj):
        strip = layer_strip(obj, active_index(obj))
        if strip is not None and strip.action is not None:
            return strip.action, getattr(strip, "action_slot", None)

    if anim.action is not None:
        return anim.action, getattr(anim, "action_slot", None)

    for track in getattr(anim, "nla_tracks", []) or []:
        if track.mute or not track.strips:
            continue
        strip = track.strips[0]
        if strip.action is not None:
            return strip.action, getattr(strip, "action_slot", None)
    return None, None
