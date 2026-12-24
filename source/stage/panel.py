import os

import bpy
from bpy.types import Panel

from .battlefield_ref import COLLECTION_NAME as BF_COLLECTION_NAME
from .light_nuanmb import find_stage_light_objects, light_set_collections
from .render_folder import file_status
from .shpcanim import find_shpc_mesh, find_shpc_root


def _section(layout, ssp, prop, title):
    box = layout.box()
    header = box.row()
    expanded = getattr(ssp, prop)
    header.prop(ssp, prop, icon="TRIA_DOWN" if expanded else "TRIA_RIGHT", icon_only=True, emboss=False)
    header.label(text=title)
    return box, expanded


class SUB_PT_stage_tools(Panel):
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Ultimate"
    bl_label = "Stage Tools"
    bl_options = {"DEFAULT_CLOSED"}
    bl_order = 90

    @classmethod
    def poll(cls, context):
        return getattr(getattr(context, "scene", None), "sub_scene_properties", None) is not None

    def draw(self, context):
        self.layout.use_property_decorate = False
        layout = self.layout
        layout.use_property_split = False
        ssp = getattr(context.scene, "sub_scene_properties", None)
        if ssp is None:
            return

        self._draw_folder(context, layout, ssp)
        self._draw_lights(context, layout, ssp)
        self._draw_reflection(context, layout, ssp)
        self._draw_shpc(context, layout, ssp)
        self._draw_params(context, layout, ssp)
        self._draw_battlefield(layout, ssp)

    def _draw_folder(self, context, layout, ssp):
        box, expanded = _section(layout, ssp, "stage_folder_expanded", "Stage Render Folder")
        if not expanded:
            return
        row = box.row(align=True)
        row.operator("sub.import_stage_render_folder", text="Import Folder", icon="IMPORT")
        row.operator("sub.export_stage_render_folder", text="Export Folder", icon="EXPORT")
        if not ssp.stage_render_folder:
            box.label(text="Pick a stage's .../normal/render folder.")
            return
        box.label(text=ssp.stage_render_folder, icon="FILE_FOLDER", translate=False)
        col = box.column(align=True)
        for label, icon in file_status(context):
            col.label(text=label, icon=icon, translate=False)
        box.label(text="Export copies unchanged files as-is.")

    def _draw_lights(self, context, layout, ssp):
        box, expanded = _section(layout, ssp, "stage_light_expanded", "Light Sets (.nuanmb)")
        if not expanded:
            return
        if light_set_collections():
            row = box.row()
            row.template_list("SUB_UL_stage_light_sets", "", bpy.data, "collections", ssp, "stage_light_set_index", rows=3)
            col = row.column(align=True)
            col.operator("sub.stage_light_set_add", text="", icon="ADD")
            col.operator("sub.stage_light_set_remove", text="", icon="REMOVE")
        row = box.row(align=True)
        row.operator("sub.import_stage_light", icon="IMPORT")
        row.operator("sub.export_stage_light", icon="EXPORT")
        lights = find_stage_light_objects(context)
        if not lights:
            box.label(text="Import a light.nuanmb or a render folder.")
            return
        box.label(text=f"{len(lights)} lighting nodes in the active set")
        box.prop(ssp, "stage_light_preview", text="Viewport Preview")
        box.prop(ssp, "stage_light_apply_ambient")
        box.prop(ssp, "stage_light_drive_smash_viewport")
        if ssp.stage_light_drive_smash_viewport:
            box.label(text="Rotate / tint lights to update Smash Viewport.")
        active = context.view_layer.objects.active
        if active is not None and active.get("sub_stage_light_node"):
            box.label(text=f"Selected: {active.get('sub_stage_light_node')}")
            if active.type == "LIGHT":
                col = box.column(align=True)
                col.prop(active.data, "energy", text="Intensity (CustomFloat0)")
                col.prop(active.data, "color", text="Color (CustomVector0)")
            if active.get("sub_stage_light_kind") == "SceneAttributes":
                col = box.column(align=True)
                for key in sorted(active.keys()):
                    if str(key).startswith("Custom"):
                        col.prop(active, f'["{key}"]', text=str(key))
        box.label(text="SSBH uses one light per mesh, not every LightStg.")
        box.label(text="Rotate SUN lights to change direction.")
        box.label(text="LightStg0 rotation also drives fighter shadows.")

    def _draw_reflection(self, context, layout, ssp):
        box, expanded = _section(layout, ssp, "stage_reflection_expanded", "Reflection & Color Grading")
        if not expanded:
            return
        row = box.row(align=True)
        name = os.path.basename(ssp.stage_cubemap_path) if ssp.stage_cubemap_path else "No cube map"
        row.label(text=name, icon="WORLD", translate=False)
        row.operator("sub.stage_cubemap_load", text="", icon="FILE_REFRESH")
        if ssp.stage_cubemap_path:
            row.operator("sub.stage_cubemap_clear", text="", icon="X")
            box.prop(ssp, "stage_cubemap_use_world")
        row = box.row(align=True)
        name = os.path.basename(ssp.stage_lut_path) if ssp.stage_lut_path else "No color grading LUT"
        row.label(text=name, icon="COLOR", translate=False)
        row.operator("sub.stage_lut_load", text="", icon="FILEBROWSER")
        if ssp.stage_lut_path:
            row.operator("sub.stage_lut_clear", text="", icon="X")
        box.label(text="Smash Viewport shows both; the LUT is never exported.")

    def _draw_shpc(self, context, layout, ssp):
        box, expanded = _section(layout, ssp, "stage_shpc_expanded", "Ambient SH (.shpcanim)")
        if not expanded:
            return
        row = box.row(align=True)
        row.operator("sub.import_shpcanim", icon="IMPORT")
        row.operator("sub.export_shpcanim", icon="EXPORT")
        root = find_shpc_root(context)
        if root is None:
            box.label(text="Import a .shpcanim to edit ambient lighting.")
            return
        box.label(text=f"Active: {root.name}")
        if hasattr(root, "sub_shpc"):
            col = box.column(align=True)
            col.prop(root.sub_shpc, "intensity")
            col.prop(root.sub_shpc, "tint")
            col.prop(root.sub_shpc, "use_vertex_colors")
            col.prop(root.sub_shpc, "sync_scene_frame")
        row = box.row(align=True)
        row.operator("sub.refresh_shpc_preview")
        row.operator("sub.bake_shpc_multipliers")
        if find_shpc_mesh(root) is not None:
            box.label(text="Vertex-paint Col to edit local ambient.")
            box.label(text="Enable Export Painted Ambient before export.")
        box.label(text="Intensity and tint affect the whole grid.")

    def _draw_params(self, context, layout, ssp):
        box, expanded = _section(layout, ssp, "stage_params_expanded", "Render Params (render_param.prc)")
        if not expanded:
            return
        scene = context.scene
        row = box.row(align=True)
        row.operator("sub.stage_render_params_load", icon="IMPORT")
        row.operator("sub.stage_render_params_revert", text="", icon="LOOP_BACK")
        if not scene.sub_stage_render_params_source:
            box.label(text="Load a render_param.prc to edit fog, bloom, shadows...")
            return
        box.template_list("SUB_UL_render_params", "", scene, "sub_stage_render_params",
                          scene, "sub_stage_render_params_index", rows=8)
        box.label(text="Edited values are marked; they have no preview effect.")

    def _draw_battlefield(self, layout, ssp):
        box, expanded = _section(layout, ssp, "stage_bf_ref_expanded", "Battlefield Reference")
        if not expanded:
            return
        box.operator("sub.import_battlefield_reference", icon="IMPORT")
        existing = [c for c in bpy.data.collections if c.name.startswith(BF_COLLECTION_NAME)]
        if existing:
            box.label(text=f"{len(existing)} reference stage(s) in the scene")
        box.label(text="Enter the scale your fighter is set to in code.")
        box.label(text="The stage is scaled by the inverse of it.")
        box.label(text="Reference geometry only, do not export it.")

    def draw_header_preset(self, context):
        from ..core.ui_help import draw_panel_help
        draw_panel_help(self.layout, self)
