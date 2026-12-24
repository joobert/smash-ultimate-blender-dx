"""Shared panel documentation links; keep destinations in step with README."""
DOCS_ROOT = 'https://github.com/joobert/smash-ultimate-blender-dx/blob/main/'

# Retired panel types can survive an add-on reload or third-party tab reordering.
# Their controls now live inside the parents' draw functions.
RETIRED_PANEL_IDS = (
    'ULTIMATE_PT_retarget_custom', 'ULTIMATE_PT_retarget_spine',
    'ULTIMATE_PT_retarget_arms', 'ULTIMATE_PT_retarget_arms_IK',
    'ULTIMATE_PT_retarget_legs', 'ULTIMATE_PT_retarget_legs_IK',
    'ULTIMATE_PT_retarget_fingers', 'ULTIMATE_PT_retarget_face',
    'ULTIMATE_PT_retarget_root', 'ULTIMATE_PT_expy_retarget',
    'ULTIMATE_PT_BindPanel', 'ULTIMATE_PT_BindSettings',
    'SUB_PT_ultimate_exo_skel',
    'ULTIMATE_PT_ActionsBinding', 'ULTIMATE_PT_ActionsConversion',
    'ULTIMATE_PT_ActionsAnimation',
    'SUB_PT_export_model',
    'SUB_PT_export_anim',
    'SUB_PT_raw_animations',
    'SUB_PT_attribute_renamer',
    'SUB_PT_panel_presets',
)


def merged_panel_id(identifier):
    if identifier == 'SUB_PT_ultimate_exo_skel':
        return 'SUB_PT_model_tools'
    if identifier == 'SUB_PT_export_model':
        return 'SUB_PT_import_model'
    if identifier in {'SUB_PT_export_anim', 'SUB_PT_raw_animations'}:
        return 'SUB_PT_import_anim'
    if identifier == 'SUB_PT_attribute_renamer':
        return 'SUB_PT_reimport_materials'
    if identifier == 'SUB_PT_panel_presets':
        return 'SUB_PT_studio_hub'
    if identifier in RETIRED_PANEL_IDS:
        return 'SUB_PT_retargeting_main'
    return identifier


def unregister_retired_panels():
    import bpy
    for identifier in RETIRED_PANEL_IDS:
        cls = bpy.types.Panel.bl_rna_get_subclass_py(identifier)
        if cls is not None:
            bpy.utils.unregister_class(cls)


def panel_doc_path(panel):
    module = type(panel).__module__
    name = type(panel).__name__
    if 'reimport_materials' in module:
        return 'docs/material-reimporter.md'
    if 'motion_list' in module:
        return 'docs/motion-list.md'
    if 'loop_lab' in module:
        return 'docs/loop-transition-lab.md'
    if 'custom_components' in module or 'component_' in module:
        return 'docs/custom-components.md'
    if '.retargeting' in module:
        anchor = 'retargeting'
    elif '.doctor' in module:
        anchor = 'export-doctor'
    elif '.anim.bulk' in module:
        anchor = 'bulk-animation-files'
    elif '.swing' in module:
        anchor = 'swing-physics'
    elif '.updater' in module:
        anchor = 'auto-updater'
    elif 'studio_hub' in module:
        anchor = 'studio-hub'
    elif 'collection_preset' in module:
        anchor = 'armature-collection-presets'
    elif 'face_picker' in module or 'finger_sliders' in module:
        anchor = 'easy-facial-animation'
    elif 'smash_toolbar' in module:
        anchor = 'smash-toolbar'
    elif '.stage.' in module or 'stage_tools' in module:
        anchor = 'stage-tools'
    elif '.material.texture' in module:
        anchor = 'texture-resizing'
    elif '.material' in module:
        anchor = 'materials'
    elif 'helper_bone_data' in module:
        anchor = 'helper-bones-bl_'
    elif ('.exo' in module or '.model.tools' in module or 'model_tools' in name
          or 'vis_mesh_bake' in module):
        anchor = 'model-tools'
    elif '.model' in module:
        anchor = 'model-folders-and-export-settings'
    elif '.anim.anim_data' in module:
        anchor = 'animation-data-and-blender-5'
    elif '.anim.tools' in module or '.anim.layers' in module:
        anchor = 'animation-tools'
    elif '.anim' in module:
        anchor = 'animation-importer-and-exporter'
    elif 'floor_contact' in module:
        return 'docs/ik-floor-contact.md'
    elif 'ik_' in module:
        return 'docs/ik-fk-workflow.md'
    elif 'smash_viewport' in module:
        anchor = 'misc'
    elif 'misc_utilities' in name or 'eye_look' in name:
        anchor = 'misc'
    else:
        anchor = 'animation-tools'
    return 'README.md#' + anchor


def help_buttons_enabled():
    # Loaded standalone by the tests, where the add-on package is unavailable.
    try:
        from .addon_preferences import show_panel_help_buttons
    except ImportError:
        return True
    return show_panel_help_buttons()


def draw_panel_help(layout, panel):
    # Also guard inherited callbacks and panels moved to another editor/tab.
    if (getattr(panel, 'bl_space_type', None) != 'VIEW_3D'
            or getattr(panel, 'bl_region_type', None) != 'UI'
            or getattr(panel, 'bl_category', None) != 'Ultimate'):
        return
    if not help_buttons_enabled():
        return
    row = layout.row(align=True)
    row.alignment = 'RIGHT'
    row.scale_x = 1.0
    row.operator('wm.url_open', text='?', emboss=False).url = DOCS_ROOT + panel_doc_path(panel)
