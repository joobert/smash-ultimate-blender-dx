"""Undo action edits on failed, interrupted or cancelled IK bakes."""
import bpy
from ...anim.fcurve_compat import slot_curves, remove_fcurve, uses_legacy_action_fcurves


def validate_switch_slot(data):
    """Switch cleanup must have an unambiguous destination before rig teardown."""
    anim = data.animation_data
    if anim and anim.action and anim.action_slot is None and len(anim.action.slots) > 1:
        raise RuntimeError(f"Select an action slot for {anim.action.name} before baking")

_KEY_FIELDS = (
    'co', 'interpolation', 'type', 'easing', 'amplitude', 'back', 'period',
    'handle_left_type', 'handle_right_type', 'handle_left', 'handle_right',
    'select_control_point', 'select_left_handle', 'select_right_handle',
)


def _same_keys(points, saved):
    return len(points) == len(saved) and all(
        getattr(a, field) == getattr(b, field)
        for a, b in zip(points, saved) for field in _KEY_FIELDS
    )


class BakeTransaction:
    """Keep the original action IDs and slot bindings, including NLA users."""

    def __init__(self):
        self.backups = {}
        self.committed = False
        self.unassigned = None
        self.binding = None

    def __enter__(self):
        return self

    def watch(self, action, slot, *, owner=None):
        if owner is not None:
            validate_switch_slot(owner.data)
            anim = owner.animation_data
            if anim and self.binding is None:
                self.binding = (
                    anim, anim.action, anim.action_slot, anim.use_nla,
                    anim.action_blend_type, anim.action_influence, anim.action_extrapolation,
                )
        if action is None:
            if owner is not None and self.unassigned is None:
                self.unassigned = (owner, owner.animation_data is None, set(bpy.data.actions))
            return
        legacy = uses_legacy_action_fcurves(action)
        if not legacy and slot is None and len(action.slots) > 1:
            raise RuntimeError(f"Select an action slot for {action.name} before baking")
        key = (action, slot.identifier if slot else None)
        if key not in self.backups:
            before_slots = None if legacy else {s.identifier for s in action.slots}
            self.backups[key] = (action.copy(), before_slots)

    def commit(self):
        self.committed = True

    def __exit__(self, exc_type, exc, traceback):
        try:
            if exc_type or not self.committed:
                if self.unassigned:
                    owner, created_anim, existing = self.unassigned
                    anim = owner.animation_data
                    if anim and not anim.use_tweak_mode and anim.action and anim.action not in existing:
                        created = anim.action
                        anim.action = None
                        if not created.users:
                            bpy.data.actions.remove(created)
                    if created_anim:
                        owner.animation_data_clear()
                for (action, identifier), (backup, before_slots) in self.backups.items():
                    _restore(action, backup, identifier, before_slots)
                if self.binding:
                    anim, action, slot, use_nla, blend_type, influence, extrapolation = self.binding
                    if not anim.use_tweak_mode:
                        if anim.action != action:
                            anim.action = action
                        if action and anim.action_slot != slot:
                            anim.action_slot = slot
                    anim.use_nla = use_nla
                    anim.action_blend_type = blend_type
                    anim.action_influence = influence
                    anim.action_extrapolation = extrapolation
        finally:
            for backup, _ in self.backups.values():
                bpy.data.actions.remove(backup)


def _copy_keys(dest_fc, src_fc):
    points = dest_fc.keyframe_points
    points.clear()
    if src_fc.keyframe_points:
        points.add(len(src_fc.keyframe_points))
        for dest, src in zip(points, src_fc.keyframe_points):
            for attr in _KEY_FIELDS:
                setattr(dest, attr, getattr(src, attr))
        dest_fc.update()


def _restore(action, backup, identifier, before_slots=None):
    # Key writes may create channels. Control channels are only removed in
    # the final cleanup pass, after all clips have succeeded.
    legacy = uses_legacy_action_fcurves(action)
    if not legacy and identifier is None and before_slots is not None:
        # Remove any slots created during the failed bake before inspecting curves.
        for created in [s for s in action.slots if s.identifier not in before_slots]:
            for fc in slot_curves(action, created):
                remove_fcurve(action, fc)
            action.slots.remove(created)
        if not before_slots:
            action.update_tag()
            return
        if len(before_slots) == 1:
            identifier = next(iter(before_slots))
    slot = None if legacy else (action.slots.get(identifier) if identifier else None)
    old_slot = None if legacy else (backup.slots.get(identifier) if identifier else None)
    before = {(fc.data_path, fc.array_index): fc for fc in slot_curves(backup, old_slot)}
    for fc in slot_curves(action, slot):
        old = before.pop((fc.data_path, fc.array_index), None)
        if old is None:
            remove_fcurve(action, fc)
            continue
        # Keep existing curve references, groups, drivers and modifiers intact.
        if _same_keys(fc.keyframe_points, old.keyframe_points):
            continue
        _copy_keys(fc, old)
    if before:
        if legacy:
            for old in before.values():
                fc = action.fcurves.new(old.data_path, index=old.array_index,
                                        action_group=old.group.name if old.group else '')
                _copy_keys(fc, old)
        else:
            layer = action.layers[0] if action.layers else action.layers.new('Layer')
            strip = layer.strips[0] if layer.strips else layer.strips.new(type='KEYFRAME')
            target_slot = slot or (action.slots[0] if action.slots else action.slots.new('OBJECT', 'Slot'))
            bag = strip.channelbag(target_slot, ensure=True)
            for old in before.values():
                fc = bag.fcurves.new_from_fcurve(old)
                if old.group:
                    fc.group = bag.groups.get(old.group.name) or bag.groups.new(old.group.name)
    action.update_tag()
