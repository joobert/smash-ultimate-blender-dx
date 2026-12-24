"""Studio Hub — 5-tab workflow switcher pinned at the top of the Ultimate sidebar."""

from __future__ import annotations

import bpy
from bpy.app.handlers import persistent
from bpy.types import Panel

from ..core.panel_order import (
    HUB_PANEL_ID,
    apply_order,
    default_order,
    discover_panels,
    reset as reset_panel_order,
)


# Below this sidebar width (in pixels at 100% Resolution Scale) the tab names
# no longer fit, so the tabs show icons only (their tooltips still name them).
COMPACT_WIDTH = 300


def hub_tabs_compact(context) -> bool:
    """True when the sidebar is too narrow to show every tab's name."""
    region = getattr(context, 'region', None)
    width = getattr(region, 'width', 0)
    if not width:
        return False
    prefs = getattr(context, 'preferences', None)
    scale = getattr(getattr(prefs, 'system', None), 'ui_scale', 1.0) or 1.0
    return width / scale < COMPACT_WIDTH


# Which Studio Hub tab owns each top-level Ultimate sidebar panel.
# Panels not listed here (e.g. Update Available!, future panels) remain visible
# on every tab so nothing is ever silently hidden.
PANEL_TAB_MAP = {
    # Model tab
    "SUB_PT_import_model": "MODEL",
    "SUB_PT_reimport_materials": "MODEL",
    "SUB_PT_model_tools": "MODEL",
    "SUB_PT_collection_presets": "MODEL",
    # Anim tab
    "SUB_PT_import_anim": "ANIM",
    "SUB_PT_animation_tools": "ANIM",
    "SUB_PT_loop_lab": "ANIM",
    "SUB_PT_retargeting_main": "ANIM",
    # Rig tab
    "SUB_PT_rig_tools": "RIG",
    "SUB_PT_face_picker": "RIG",
    "SUB_PT_eye_look": "RIG",
    "SUB_PT_swing_io": "RIG",
    # Prep tab
    "SUB_PT_smash_export_doctor": "PREP",
    "SUB_PT_bulk_animation": "PREP",
    "SUB_PT_misc_utilities": "PREP",
    # Stage tab
    "SUB_PT_stage_tools": "STAGE",
}

_wrapped_polls: dict[str, tuple[type, object]] = {}


def active_hub_tab(context) -> str:
    scene = getattr(context, "scene", None)
    ssp = getattr(scene, "sub_scene_properties", None) if scene is not None else None
    tab = getattr(ssp, "ui_hub_tab", "MODEL") if ssp is not None else "MODEL"
    return str(tab or "MODEL")


def panel_in_active_tab(context, panel_id: str) -> bool:
    """True if ``panel_id`` belongs to the currently selected Studio Hub tab."""
    owner_tab = PANEL_TAB_MAP.get(panel_id)
    if owner_tab is None:
        return True
    return active_hub_tab(context) == owner_tab


def _tag_redraw(context=None):
    wm = getattr(context, "window_manager", None) or getattr(bpy.context, "window_manager", None)
    if wm is None:
        return
    for window in wm.windows:
        screen = getattr(window, "screen", None)
        if screen is None:
            continue
        for area in screen.areas:
            if area.type == "VIEW_3D":
                area.tag_redraw()


def on_hub_tab_update(self, context):
    """Redraw 3D Viewports whenever the user switches Studio Hub tabs."""
    _tag_redraw(context)


def _install_poll_wrappers():
    """Wrap top-level Ultimate panel polls so only the active Hub tab's panels draw."""
    global _wrapped_polls
    _uninstall_poll_wrappers()

    for panel_id, cls, _label in discover_panels():
        if cls is None or not issubclass(cls, Panel):
            continue
        original = cls.__dict__.get("poll")
        if getattr(getattr(original, "__func__", None), "_studio_hub_wrapped", False):
            continue
        if original is None:
            inherited = getattr(cls, "poll", None)
            if inherited is not None and getattr(inherited, "__func__", None) is not None:
                if getattr(inherited, "__func__", None) is getattr(Panel.poll, "__func__", None):
                    original = None
                else:
                    original = inherited

        def _make_poll(pid, orig):
            def _poll(panel_cls, context):
                if not panel_in_active_tab(context, pid):
                    return False
                if orig is None:
                    return True
                try:
                    return orig.__get__(None, panel_cls)(context)
                except TypeError:
                    return orig(context)

            _poll._studio_hub_wrapped = True
            return classmethod(_poll)

        cls.poll = _make_poll(panel_id, original)
        _wrapped_polls[panel_id] = (cls, original)


def _uninstall_poll_wrappers():
    global _wrapped_polls
    for panel_id, stored in list(_wrapped_polls.items()):
        cls, original = stored
        if cls is None:
            continue
        try:
            if original is None:
                if "poll" in cls.__dict__:
                    try:
                        delattr(cls, "poll")
                    except Exception:
                        cls.poll = classmethod(lambda panel_cls, context: True)
            else:
                cls.poll = original
        except Exception:
            pass
    _wrapped_polls.clear()


def _apply_hub_order(*, defer=False):
    try:
        apply_order(default_order(), defer=defer)
    except Exception as exc:
        print(f"Smash_ultimate_blender: Could not apply panel order: {exc}")


@persistent
def _studio_hub_load_post(_dummy):
    try:
        _install_poll_wrappers()
        _apply_hub_order(defer=False)
        _tag_redraw()
    except Exception:
        pass


class SUB_PT_studio_hub(Panel):
    bl_idname = HUB_PANEL_ID
    bl_label = "Ultimate Studio Hub"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Ultimate"
    bl_order = 0
    bl_options = {"HIDE_HEADER"}

    @classmethod
    def poll(cls, context):
        scene = getattr(context, "scene", None)
        return getattr(scene, "sub_scene_properties", None) is not None

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = False
        layout.use_property_decorate = False
        ssp = context.scene.sub_scene_properties

        compact = hub_tabs_compact(context)
        row = layout.row(align=True)
        row.scale_y = 1.2
        if compact:
            # Icon-only enum buttons are fixed-width in a plain row and bunch up on the left;
            # an even-column grid distributes them evenly across the bar with centered icons.
            tab_count = len(ssp.bl_rna.properties["ui_hub_tab"].enum_items)
            tabs = row.grid_flow(
                row_major=True,
                columns=tab_count,
                even_columns=True,
                align=True,
            )
            tabs.prop(ssp, "ui_hub_tab", expand=True, icon_only=True)
        else:
            row.prop(ssp, "ui_hub_tab", expand=True, icon_only=False)
        # The header is hidden, so the help button sits at the end of the tabs.
        from ..core.ui_help import draw_panel_help
        help_row = row.row(align=True)
        help_row.alignment = "RIGHT"
        draw_panel_help(help_row, self)

    def draw_header_preset(self, context):
        from ..core.ui_help import draw_panel_help
        draw_panel_help(self.layout, self)


def register():
    if bpy.types.Panel.bl_rna_get_subclass_py(HUB_PANEL_ID) is None:
        bpy.utils.register_class(SUB_PT_studio_hub)
    _install_poll_wrappers()
    _apply_hub_order(defer=True)
    if _studio_hub_load_post not in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.append(_studio_hub_load_post)


def unregister():
    if _studio_hub_load_post in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(_studio_hub_load_post)
    reset_panel_order()
    _uninstall_poll_wrappers()
    try:
        bpy.utils.unregister_class(SUB_PT_studio_hub)
    except RuntimeError:
        pass
