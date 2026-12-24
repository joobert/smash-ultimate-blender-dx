"""Shared registry of top-level Ultimate panels, plus the sidebar ordering engine.

Panel visibility (the Studio Hub tabs) and panel order share this registry:
one list of controllable panels, one set of labels, one default order.
``source/ui/studio_hub.py`` owns the tab UI and filtering; this module owns
discovery and the ``bl_order`` writes.
"""

import bpy


# Always visible and pinned to the top, so it is never orderable and never
# hideable.
HUB_PANEL_ID = "SUB_PT_studio_hub"


# The add-on's default top-level order, with display labels for Ultimate panels.
# Panels registered outside this table are appended in bl_order then
# alphabetical order, so new features show up without a code change here.
PANEL_META = (
    # Model tab
    ("SUB_PT_import_model", "Model I/O"),
    ("SUB_PT_reimport_materials", "Materials & Renamer"),
    ("SUB_PT_model_tools", "Model Tools"),
    ("SUB_PT_collection_presets", "Armature Collection Presets"),
    # Anim tab
    ("SUB_PT_import_anim", "Animation I/O"),
    ("SUB_PT_animation_tools", "Poses, Mirror & Utilities"),
    ("SUB_PT_loop_lab", "Loop & Transition Lab"),
    ("SUB_PT_retargeting_main", "Retargeting"),
    # Rig tab
    ("SUB_PT_rig_tools", "Animation Rig & IK"),
    ("SUB_PT_face_picker", "Easy Facial Animation"),
    ("SUB_PT_eye_look", "Eye Look"),
    ("SUB_PT_swing_io", "Swing"),
    # Prep tab
    ("SUB_PT_smash_export_doctor", "Export Doctor"),
    ("SUB_PT_bulk_animation", "Bulk Animation Files"),
    ("SUB_PT_misc_utilities", "Smash Viewport & Utilities"),
    # Stage tab
    ("SUB_PT_stage_tools", "Stage Tools"),
    # Always-visible notifications
    ("SUB_PT_update_plugin", "Update Available!"),
)

_DEFAULT_INDEX = {panel_id: index for index, (panel_id, _label) in enumerate(PANEL_META)}
_DEFAULT_LABELS = dict(PANEL_META)


def _panel_class_id(cls):
    """The id Blender registered the panel under, which bl_parent_id matches."""
    rna = getattr(cls, "bl_rna", None)
    identifier = getattr(rna, "identifier", None) if rna is not None else None
    if identifier:
        return str(identifier)
    return str(cls.__dict__.get("bl_idname") or getattr(cls, "__name__", "") or "")


def _iter_ultimate_panel_classes():
    """Every Ultimate sidebar panel class, parents and children alike.

    The Ultimate category is the add-on's own, so membership in it is the
    filter. Children are included so the ordering pass can re-register a parent
    without orphaning its subpanels, whichever module they were defined in.
    """
    seen = set()
    for attr in dir(bpy.types):
        cls = getattr(bpy.types, attr, None)
        if not isinstance(cls, type):
            continue
        try:
            if not issubclass(cls, bpy.types.Panel):
                continue
        except TypeError:
            continue
        # Simple Tabs retains this attribute when it renames a category.
        category = getattr(cls, "original_category", None) or getattr(cls, "bl_category", None)
        if category != "Ultimate":
            continue
        if getattr(cls, "bl_space_type", None) != "VIEW_3D":
            continue
        if getattr(cls, "bl_region_type", None) != "UI":
            continue
        panel_id = _panel_class_id(cls) or attr
        if bpy.types.Panel.bl_rna_get_subclass_py(panel_id) is not cls:
            continue
        # bpy.types can expose one class under more than one attribute name.
        if not panel_id or panel_id in seen:
            continue
        seen.add(panel_id)
        yield panel_id, cls


def _sort_key(panel_id, cls, label):
    index = _DEFAULT_INDEX.get(panel_id)
    if index is not None:
        return (0, index, "")
    return (1, int(getattr(cls, "bl_order", 0) or 0), label.casefold())


def discover_panels():
    """Controllable top-level Ultimate panels as ``(panel_id, cls, label)``.

    Returned in the add-on's default order. Studio Hub is excluded: it is
    pinned to the top and always stays visible to switch tabs.
    """
    found = {}
    for panel_id, cls in _iter_ultimate_panel_classes():
        if panel_id == HUB_PANEL_ID:
            continue
        if getattr(cls, "bl_parent_id", None):
            continue
        label = _DEFAULT_LABELS.get(panel_id) or getattr(cls, "bl_label", None) or panel_id
        found[panel_id] = (cls, label)
    return [
        (panel_id, cls, label)
        for panel_id, (cls, label) in sorted(
            found.items(), key=lambda item: _sort_key(item[0], item[1][0], item[1][1])
        )
    ]


def default_order():
    """Panel ids in the add-on's default order."""
    return [panel_id for panel_id, _cls, _label in discover_panels()]


def _registration_sequence(root_ids):
    """Root panels followed by their descendants, parents always first."""
    all_panels = dict(_iter_ultimate_panel_classes())
    children = {}
    for panel_id, cls in all_panels.items():
        parent = getattr(cls, "bl_parent_id", None) or ""
        if parent:
            children.setdefault(str(parent), []).append(panel_id)

    sequence = []
    seen = set()

    def walk(panel_id):
        if panel_id in seen or panel_id not in all_panels:
            return
        seen.add(panel_id)
        sequence.append(all_panels[panel_id])
        for child in children.get(panel_id, ()):
            walk(child)

    for root_id in root_ids:
        walk(root_id)
    return sequence


def _reregister(root_ids):
    """Re-register panels so a changed bl_order takes effect immediately.

    Blender reads bl_order when a panel type is registered, so assigning it to a
    live class is not enough on its own. Children are unregistered first and
    re-registered last; re-registering a parent alone orphans its subpanels into
    loose top-level panels.
    """
    sequence = _registration_sequence(root_ids)
    unregistered = set()
    for cls in reversed(sequence):
        try:
            bpy.utils.unregister_class(cls)
            unregistered.add(cls)
        except Exception as error:
            print(f"Smash_ultimate_blender: Could not unregister panel {cls.__name__}: {error}")
    registered = set()
    for cls in sequence:
        if cls not in unregistered:
            continue
        try:
            bpy.utils.register_class(cls)
            registered.add(cls)
        except Exception as error:
            print(f"Smash_ultimate_blender: Could not register panel {cls.__name__}: {error}")
    return registered


def tag_redraw():
    for screen in getattr(bpy.data, "screens", ()):
        for area in screen.areas:
            if area.type == "VIEW_3D":
                area.tag_redraw()


_pending_reregister = None
_applied_orders = {}


def _reregister_timer():
    global _pending_reregister
    pending, _pending_reregister = _pending_reregister, None
    if pending:
        try:
            apply_order(pending)
        except Exception as e:
            print(f"Smash_ultimate_blender: Could not apply panel order: {e}")
    return None


def _schedule_reregister(order):
    """Re-register on the next timer tick.

    Order changes arrive from operators and property callbacks, which can run
    close enough to a redraw that swapping panel types out from under Blender is
    risky. Deferring keeps that off the UI's critical path.
    """
    global _pending_reregister
    _pending_reregister = list(order)
    if not bpy.app.timers.is_registered(_reregister_timer):
        bpy.app.timers.register(_reregister_timer, first_interval=0.0)


def apply_order(ordered_ids, *, defer=False):
    """Lay out the Ultimate tab in ``ordered_ids`` order.

    Unknown ids are ignored and registered panels missing from the list are
    appended in default order, so a stale saved list never hides a panel.
    """
    panels = {panel_id: cls for panel_id, cls, _label in discover_panels()}

    final = []
    for panel_id in ordered_ids:
        if panel_id in panels and panel_id not in final:
            final.append(panel_id)
    for panel_id in panels:
        if panel_id not in final:
            final.append(panel_id)

    if defer:
        _schedule_reregister(final)
        return final

    # A synchronous application supersedes any earlier queued layout.
    cancel_pending()
    changed = []
    for index, panel_id in enumerate(final):
        cls = panels[panel_id]
        # Blender sorts bl_order across the entire region, not just this tab,
        # and Panel.bl_order has RNA hard_min == 0. Reserve 0 for Studio Hub
        # so it stays pinned above every controllable panel in valid RNA range.
        order = (index + 1) * 10
        if _applied_orders.get(cls) != order or cls.bl_order != order:
            cls.bl_order = order
            changed.append(panel_id)

    if changed:
        registered = _reregister(changed)
        for panel_id in changed:
            cls = panels[panel_id]
            if cls in registered:
                _applied_orders[cls] = cls.bl_order
    tag_redraw()
    return final


def cancel_pending():
    global _pending_reregister
    _pending_reregister = None
    if bpy.app.timers.is_registered(_reregister_timer):
        try:
            bpy.app.timers.unregister(_reregister_timer)
        except Exception:
            pass


def reset():
    """Release cached class references when the add-on is disabled/reloaded."""
    cancel_pending()
    _applied_orders.clear()
