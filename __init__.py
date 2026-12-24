bl_info = {
    'name': 'Smash Ultimate Blender Deluxe',
    'author': 'Carlos Aguilar, ScanMountGoat (SMG), CrusherD2, joobert',
    'category': 'Object',
    'location': 'View 3D > Tool Shelf > Ultimate',
    'description': 'Super Smash Bros. Ultimate model, animation, lighting, swing physics, retargeting, and Smash Viewport suite for Blender.',
    'version': (0, 9, 3),
    'blender': (5, 0, 0),
    'warning': 'TO REMOVE: First "Disable" the plugin, then restart blender, then you can hit "Remove" to uninstall',
    'doc_url': 'https://github.com/joobert/smash-ultimate-blender-dx#readme',
    'tracker_url': 'https://github.com/joobert/smash-ultimate-blender-dx/issues',
    'special thanks': 'Carlos Aguilar (ssbucarlos/smash-ultimate-blender), ScanMountGoat (SMG) for ssbh_data_py / SSBH Editor / ssbh_wgpu, CrusherD2 (Animation Workflow & Smash Viewport), Directal (DirectalArrowYT/DirectWorkflow), Carlos Eduardo Barreto (Expy Kit), and the Rokoko plugin for exo_skel UI patterns'
}

def check_unsupported_blender_versions():
    import bpy
    if bpy.app.version < (5, 0):
        raise ImportError('This addon requires Blender 5.0 or newer (Blender 5.x is supported)')
    
# Keep the cleanup callbacks across a Blender reload of this module.
_registration_steps = globals().get('_registration_steps', [])
_registration_complete = globals().get('_registration_complete', False)
_registration_managed = globals().get('_registration_managed', False)


def _register_step(enable, disable):
    # Include the current step in rollback even if it only registers halfway.
    _registration_steps.append(disable)
    enable()


def _cleanup_registration():
    import traceback
    global _registration_complete
    _registration_complete = False
    while _registration_steps:
        disable = _registration_steps.pop()
        try:
            disable()
        except Exception:
            # A partially initialized feature must not prevent the remaining
            # features (especially preferences) from releasing their classes.
            traceback.print_exc()


def register():
    import sys
    import bpy
    global _registration_complete, _registration_managed
    if _registration_complete:
        return
    check_unsupported_blender_versions()
    # Source archives may have different folder names. Blender treats those as
    # different add-ons, but their RNA class names are shared process-wide.
    previous = bpy.types.PropertyGroup.bl_rna_get_subclass_py('SUB_PG_param_labels_path')
    if previous is not None:
        owner_name = previous.__module__.rpartition('.source.')[0]
        owner = sys.modules.get(owner_name)
        if owner_name != __name__ and owner is not None and hasattr(owner, 'unregister'):
            import addon_utils
            errors = []
            addon_utils.disable(owner_name, default_set=True, handle_error=errors.append)
            if errors or bpy.types.PropertyGroup.bl_rna_get_subclass_py('SUB_PG_param_labels_path') is not None:
                raise RuntimeError(f'Could not disable the previous Smash add-on ({owner_name}); '
                                   'restart Blender and enable only one copy')
    _registration_managed = True
    try:
        _register_impl()
    except BaseException:
        _cleanup_registration()
        raise
    _registration_complete = True


def _register_impl():
    import bpy
    print('Loading Smash Ultimate Blender Deluxe...')

    check_unsupported_blender_versions()

    from .source.core.ui_help import unregister_retired_panels
    unregister_retired_panels()

    # Preferences are needed by ParamLabels and Timeline tools.
    from .source.core import addon_preferences
    _register_step(addon_preferences.register, addon_preferences.unregister)

    from .source.core import blender_property_extensions, new_classes_to_register
    from .source.model.tools import set_linear_vertex_color
    from .source.model.material import shader_nodes
    from .source import swing

    # Register extras first to ensure the reset_animation operator is available
    from .source.core import feature_registration as extras
    _register_step(extras.register, extras.unregister)

    # Register swing module
    _register_step(swing.register, swing.unregister)

    _register_step(new_classes_to_register.register, new_classes_to_register.unregister)

    _register_step(blender_property_extensions.register, blender_property_extensions.unregister)
    
    _register_step(
        lambda: bpy.types.VIEW3D_MT_paint_vertex.append(set_linear_vertex_color.menu_func),
        lambda: bpy.types.VIEW3D_MT_paint_vertex.remove(set_linear_vertex_color.menu_func))

    from .source.core.blender_compat import register_node_categories, unregister_node_categories
    if getattr(shader_nodes.node_categories, 'HAS_NODEITEMS', True) and shader_nodes.node_categories.node_categories:
        _register_step(
            lambda: register_node_categories('CUSTOM_ULTIMATE_NODES', shader_nodes.node_categories.node_categories),
            lambda: unregister_node_categories('CUSTOM_ULTIMATE_NODES'))
    
    # Register texture conversion tools
    from .source.model.material import solid_preview, texture
    _register_step(texture.register, texture.unregister)
    _register_step(solid_preview.register, solid_preview.unregister)

    # User-level ParamLabels.csv (%APPDATA%/Smash Ultimate Labels)
    try:
        from .source.core.param_labels import ensure_param_labels, load_param_labels
        labels_file = ensure_param_labels()
        load_param_labels()
        print(f'ParamLabels.csv: {labels_file}')
    except Exception as e:
        print(f'Could not set up ParamLabels.csv: {e}')

    # Register updater components
    from .source import updater
    _register_step(updater.register, updater.unregister)

    # Show post-update notes, then check GitHub off the main thread; an
    # available update opens a popup unless the user turned it off.
    from .source.updater.prompt import schedule_startup
    schedule_startup()

    # Register anim_data module (includes handlers and timers)
    from .source.anim import anim_data
    _register_step(anim_data.register, anim_data.unregister)
    
    # Initialize SAP action auto-sync system
    from .source.anim.anim_data import init_sap_auto_sync, cleanup_sap_auto_sync
    _register_step(init_sap_auto_sync, cleanup_sap_auto_sync)

    # Register retargeting module (expy_kit integration)
    from .source.anim import retargeting
    _register_step(retargeting.register, retargeting.unregister)

    # Export Doctor owns its own Scene property, so it registers itself.
    from .source import doctor
    _register_step(doctor.register, doctor.unregister)

    from .source.anim import bulk
    _register_step(bulk.register, bulk.unregister)

    from .source.anim import motion_list_ui
    _register_step(motion_list_ui.register, motion_list_ui.unregister)

    from .source.anim.loop_lab import ui as loop_lab_ui
    _register_step(loop_lab_ui.register, loop_lab_ui.unregister)

    from .source.core import drag_drop
    _register_step(drag_drop.register, drag_drop.unregister)

    from .source.core import progress
    _register_step(progress.register, progress.unregister)

    # Blender 5.0 dropped its Collada importer; this puts .dae back on File > Import.
    from .source.model import collada_import
    _register_step(collada_import.register, collada_import.unregister)

    # Last, once every panel exists: Studio Hub pins the 5-tab switcher at the
    # top of the Ultimate sidebar, filters panels by active tab, and applies order.
    from .source.ui import studio_hub
    _register_step(studio_hub.register, studio_hub.unregister)

    print('Loaded Smash Ultimate Blender Deluxe!')

def unregister():
    if _registration_steps:
        _cleanup_registration()
        return
    if _registration_managed:
        return
    # Compatibility with instances enabled before this lifecycle was added.
    _unregister_legacy()


def _unregister_legacy():
    import bpy
    print('Unloading Smash Ultimate Blender Deluxe...')

    from .source.model.tools import set_linear_vertex_color
    from .source.core import new_classes_to_register
    from .source.model.material import texture
    from .source import swing

    # Unregister studio hub first (restores original panel polls)
    from .source.ui import studio_hub
    studio_hub.unregister()

    from .source.model import collada_import
    collada_import.unregister()

    from .source.core import drag_drop
    drag_drop.unregister()

    from .source.anim.loop_lab import ui as loop_lab_ui
    loop_lab_ui.unregister()

    from .source.anim import motion_list_ui
    motion_list_ui.unregister()

    from .source import doctor
    doctor.unregister()

    # Unregister retargeting module first (expy_kit integration)
    from .source.anim import retargeting
    retargeting.unregister()

    from .source.core.blender_compat import unregister_node_categories
    unregister_node_categories('CUSTOM_ULTIMATE_NODES')
    
    # Unregister texture conversion tools
    texture.unregister()

    # Unregister updater components
    from .source import updater
    updater.unregister()

    bpy.types.VIEW3D_MT_paint_vertex.remove(set_linear_vertex_color.menu_func)

    # Cleanup SAP action auto-sync system
    from .source.anim.anim_data import cleanup_sap_auto_sync
    cleanup_sap_auto_sync()
    
    # Unregister anim_data module (includes handlers and timers)
    from .source.anim import anim_data
    anim_data.unregister()

    # Let feature modules remove their own panels, handlers, and keymaps before
    # the legacy central class list handles everything that remains.
    from .source.core import feature_registration as extras
    extras.unregister()

    # Remove the add-on's pointer properties before the types they point at go.
    from .source.core import blender_property_extensions
    blender_property_extensions.unregister()

    new_classes_to_register.unregister()

    # Unregister swing module
    swing.unregister()

    from .source.core import addon_preferences
    addon_preferences.unregister()

    print('Unloaded Smash Ultimate Blender Deluxe!')
            
if __name__ == '__main__':
    register()
