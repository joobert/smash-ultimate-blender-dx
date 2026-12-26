# BPY Imports
from typing import NamedTuple

import bpy
from bpy.types import (
    Panel, UIList, Menu, UILayout)
# Standard Library Imports
# 3rd Party Imports
# Local Project Imports
from .sub_swing_data import *
from .operators import *
from . import live_physics
from ..core.blender_property_extensions import SubSceneProperties

class SUB_PT_swing_io(Panel):
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'Ultimate'
    bl_label = 'Swing'
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        return True

    def draw(self, context):
        ssp: SubSceneProperties = context.scene.sub_scene_properties
        layout = self.layout
        layout.use_property_split = False

        if not context.object:
            row = layout.row(align=True)
            row.label(text='Please select an armature in the 3D viewport')
            return
        if context.object.type != 'ARMATURE' or \
           context.object.name not in context.view_layer.objects.selected:
            row = layout.row(align=True)
            row.label(text='Please select an armature in the 3D viewport')
            return

        # Import/Export swing.prc are at the top of Ultimate Swing Data.
        layout.operator('sub.swing_transfer_collisions', icon='COPYDOWN')
        layout.operator('sub.add_null_swing_bones', icon='BONE_DATA')
        live_physics.draw(layout, context)

    def draw_header_preset(self, context):
        from ..core.ui_help import draw_panel_help
        draw_panel_help(self.layout, self)

class SUB_PT_active_bone_swing_info(Panel):
    bl_label = 'Ultimate Swing Data'
    bl_space_type = 'PROPERTIES'
    bl_region_type = 'WINDOW'
    bl_context = 'bone'
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        obj = getattr(context, 'object', None)
        return bool(obj and obj.type == 'ARMATURE' and context.active_bone is not None)

    def draw(self, context):
        arma_data = context.object.data
        active_bone = arma_data.bones.get(context.active_bone.name)
        layout = self.layout
        col = layout.column()
        if active_bone is None:
            col.label(text='Exit Edit Mode to inspect newly added bones', icon='INFO')
            return
        sub_swing_data: SUB_PG_sub_swing_data = arma_data.sub_swing_data
        sub_swing_blender_bone_data: SUB_PG_blender_bone_data = active_bone.sub_swing_blender_bone_data
        if not active_bone.name.startswith('S_'):
            col.label(text='This bone does not start with "S_",')
            col.label(text='so it cannot be part of a swing bone chain')
            return
        if active_bone.name.endswith('_null'):
            col.label(text='This is a "null" swing bone,')
            col.label(text='so it contains no swing info,')
            col.label(text='but it is needed for the swing chain to properly function.')
            return
        chain_index = sub_swing_blender_bone_data.swing_bone_chain_index
        bone_index = sub_swing_blender_bone_data.swing_bone_index
        chains = sub_swing_data.swing_bone_chains
        swing_bone_chain = None
        swing_bone = None
        if (0 <= chain_index < len(chains)
                and 0 <= bone_index < len(chains[chain_index].swing_bones)
                and chains[chain_index].swing_bones[bone_index].name == active_bone.name):
            swing_bone_chain = chains[chain_index]
            swing_bone = swing_bone_chain.swing_bones[bone_index]
        else:
            for chain in chains:
                for candidate in chain.swing_bones:
                    if candidate.name == active_bone.name:
                        swing_bone_chain = chain
                        swing_bone = candidate
                        break
                if swing_bone is not None:
                    break
        if swing_bone is None:
            col.label(text='This swing bone is not part of a swing bone chain')
            return
        col.label(text=f'Swing Bone Chain Name: {swing_bone_chain.name}')
        col.label(text='Swing Bone Collisions')
        col.template_list(
            'SUB_UL_swing_bone_collisions',
            '',
            swing_bone,
            'collisions',
            swing_bone,
            'active_collision_index',
            rows=5,
            maxrows=5,
        )
        col.label(text='Swing Bone Props:')
        col.prop(swing_bone, 'air_resistance')
        col.prop(swing_bone, 'water_resistance')
        col.prop(swing_bone, 'angle_z')
        col.prop(swing_bone, 'angle_y')
        col.prop(swing_bone, 'collision_size')
        col.prop(swing_bone, 'friction_rate')
        col.prop(swing_bone, 'goal_strength')
        col.prop(swing_bone, 'inertial_mass')
        col.prop(swing_bone, 'local_gravity')
        col.prop(swing_bone, 'fall_speed_scale')
        col.prop(swing_bone, 'ground_hit')
        col.prop(swing_bone, 'wind_affect')


class SUB_PT_active_mesh_swing_info(Panel):
    bl_label = 'Ultimate Swing Data'
    bl_space_type = 'PROPERTIES'
    bl_region_type = 'WINDOW'
    bl_context = "data"
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        obj = getattr(context, 'active_object', None) or getattr(context, 'object', None)
        return obj is not None and obj.type == 'MESH'

    def draw(self, context):
        layout = self.layout
        mesh_obj: bpy.types.Object = getattr(context, 'active_object', None) or context.object
        mesh_data: bpy.types.Mesh = mesh_obj.data
        sub_swing_data_linked_mesh: SUB_PG_sub_swing_data_linked_mesh = mesh_data.sub_swing_data_linked_mesh

        if not sub_swing_data_linked_mesh.is_swing_mesh:
            layout.row().label(text="This is not a swing collision mesh.")
            return
        parent = mesh_obj.parent
        if parent is None or parent.type != 'ARMATURE' or parent.data is None:
            layout.row().label(text="Swing mesh is not parented to an armature.", icon='ERROR')
            return
        arma_data = parent.data
        sub_swing_data: SUB_PG_sub_swing_data = arma_data.sub_swing_data

        if sub_swing_data_linked_mesh.is_swing_bone_shape:
            ci = sub_swing_data_linked_mesh.swing_chain_index
            bi = sub_swing_data_linked_mesh.swing_bone_index
            if not (0 <= ci < len(sub_swing_data.swing_bone_chains)):
                layout.label(text="Linked swing chain no longer exists.", icon='ERROR')
                return
            swing_bone_chain = sub_swing_data.swing_bone_chains[ci]
            if not (0 <= bi < len(swing_bone_chain.swing_bones)):
                layout.label(text="Linked swing bone no longer exists.", icon='ERROR')
                return
            swing_bone = swing_bone_chain.swing_bones[bi]
            col = layout.column()
            col.label(text=f'Swing Bone Chain Name: {swing_bone_chain.name}')
            col.label(text=f'Swing Bone Name: {swing_bone.name}')
            col.label(text='Swing Bone Collisions')
            col.template_list(
                'SUB_UL_swing_bone_collisions',
                '',
                swing_bone,
                'collisions',
                swing_bone,
                'active_collision_index',
                rows=5,
                maxrows=5,
            )
            col.label(text='Swing Bone Props:')
            col.prop(swing_bone, 'air_resistance')
            col.prop(swing_bone, 'water_resistance')
            col.prop(swing_bone, 'angle_z')
            col.prop(swing_bone, 'angle_y')
            col.prop(swing_bone, 'collision_size')
            col.prop(swing_bone, 'friction_rate')
            col.prop(swing_bone, 'goal_strength')
            col.prop(swing_bone, 'inertial_mass')
            col.prop(swing_bone, 'local_gravity')
            col.prop(swing_bone, 'fall_speed_scale')
            col.prop(swing_bone, 'ground_hit')
            col.prop(swing_bone, 'wind_affect')
            return

        kind = sub_swing_data_linked_mesh.collision_collection_type
        shape_info = SHAPE_TYPES.get(kind)
        if shape_info is None:
            layout.label(text="Unrecognized swing collision mesh.", icon='ERROR')
            return
        collection = getattr(sub_swing_data, shape_info.collection)
        idx = sub_swing_data_linked_mesh.collision_collection_index
        if not (0 <= idx < len(collection)):
            layout.label(text="Linked collision shape no longer exists.", icon='ERROR')
            return
        item = collection[idx]
        col = layout.column()
        col.use_property_split = True
        col.use_property_decorate = False
        for prop, text, is_bone in SHAPE_FIELDS[kind]:
            if is_bone:
                col.prop_search(item, prop, arma_data, 'bones', text=text, icon='BONE_DATA')
            else:
                col.prop(item, prop, text=text)
            if kind == 'PLANE' and prop == 'bone_name':
                row = col.row(align=True, heading='Normal')
                for axis in ('nx', 'ny', 'nz'):
                    row.prop(item, axis, text=axis[1].upper())

        

class SwingPropertyPanel: # Mix-in for the swing info property panel classes
    bl_space_type = 'PROPERTIES'
    bl_region_type = 'WINDOW'
    bl_context = "data"
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        if not context.object:
            return False
        return context.object.type == 'ARMATURE'

class SUB_PT_swing_data_master(Panel, SwingPropertyPanel):
    bl_label = "Ultimate Swing Data"

    def draw(self, context):
        row = self.layout.row(align=True)
        row.operator('sub.swing_import', icon='IMPORT', text='Import swing.prc')
        row.operator('sub.swing_export', icon='EXPORT', text='Export swing.prc')


BONE_SCALAR_PROPS = (
    ('inertial_mass', 'Mass'), ('goal_strength', 'Goal Str.'),
    ('local_gravity', 'Gravity'), ('fall_speed_scale', 'Fall Speed'),
    ('air_resistance', 'Air Res.'), ('water_resistance', 'Water Res.'),
    ('friction_rate', 'Friction'), ('wind_affect', 'Wind'),
)
BONE_RANGE_PROPS = (
    ('angle_y', 'X Limit'), ('angle_z', 'Z Limit'), ('collision_size', 'Size Head / Tail'),
)
CHAIN_PROPS = ('is_skirt', 'rotate_order', 'curve_rotate_x', 'has_unk_8')


class SUB_PT_swing_bone_chains(Panel, SwingPropertyPanel):
    bl_label = "Swing Bone Chains"
    bl_parent_id = "SUB_PT_swing_data_master"

    def draw(self, context):
        layout = self.layout
        sub_swing_data: SUB_PG_sub_swing_data = context.object.data.sub_swing_data
        chains = sub_swing_data.swing_bone_chains
        ci = sub_swing_data.active_swing_bone_chain_index
        active_chain = chains[ci] if 0 <= ci < len(chains) else None
        active_bone = None
        if active_chain is not None:
            bi = active_chain.active_swing_bone_index
            if 0 <= bi < len(active_chain.swing_bones):
                active_bone = active_chain.swing_bones[bi]

        split = layout.split(factor=.5)
        c = split.column()
        c.label(text='Chains')
        c.template_list(
            "SUB_UL_swing_bone_chains", "",
            sub_swing_data, "swing_bone_chains",
            sub_swing_data, "active_swing_bone_chain_index",
            rows=4, maxrows=8,
        )
        # Grid cells stretch icon-only buttons to equal widths; a row keeps them icon-sized.
        r = c.grid_flow(columns=3, even_columns=True, align=True)
        r.operator(SUB_OP_swing_bone_chain_add.bl_idname, text='', icon='ADD')
        r.operator(SUB_OP_swing_bone_chain_remove.bl_idname, text='', icon='REMOVE')
        r.operator('sub.swing_bone_chain_auto_detect', text='', icon='FILE_REFRESH')

        c = split.column()
        c.label(text='Bones')
        if active_chain is None:
            c.enabled = False
            c.box().label(text='No chain selected')
        else:
            c.template_list(
                'SUB_UL_swing_bones', '',
                active_chain, 'swing_bones',
                active_chain, 'active_swing_bone_index',
                rows=4, maxrows=8,
            )
            r = c.row(align=True)
            r.operator(SUB_OP_swing_bone_chain_length_edit.bl_idname, text='Edit Start/End')
            r.operator('sub.swing_select_active_bone', text='', icon='RESTRICT_SELECT_OFF')
            r.prop(sub_swing_data, 'follow_active_bone', text='',
                   icon='LINKED' if sub_swing_data.follow_active_bone else 'UNLINKED')

        if active_chain is None:
            box = layout.box()
            box.label(text='No swing chains yet.', icon='INFO')
            box.label(text='Auto-Detect builds them from the S_ bones.')
            return

        layout.separator()
        layout.row().prop(sub_swing_data, 'active_tab', expand=True)
        tab = sub_swing_data.active_tab
        if tab == 'CHAIN':
            self.draw_chain_tab(layout, active_chain)
        elif tab == 'PRESETS':
            self.draw_presets_tab(layout, context)
        elif active_bone is None:
            layout.box().label(text='This chain has no bones. Use Edit Start/End.', icon='INFO')
        elif tab == 'COLLISIONS':
            self.draw_collisions_tab(layout, active_bone, active_chain)
        else:
            self.draw_bone_tab(layout, active_bone)

    @staticmethod
    def draw_bone_tab(layout: UILayout, bone):
        grid = layout.grid_flow(row_major=True, columns=2, even_columns=True, align=False)
        for name, text in BONE_SCALAR_PROPS:
            cell = grid.split(factor=.5)
            label = cell.row()
            label.alignment = 'RIGHT'
            label.label(text=text)
            cell.prop(bone, name, text='')
        col = layout.column()
        for name, text in BONE_RANGE_PROPS:
            row = col.split(factor=.4)
            label = row.row()
            label.alignment = 'RIGHT'
            label.label(text=text)
            pair = row.row(align=True)
            pair.prop(bone, name, index=0, text='')
            pair.prop(bone, name, index=1, text='')
        row = col.split(factor=.4)
        row.label(text='')
        row.prop(bone, 'ground_hit')
        layout.separator()
        r = layout.row(align=True)
        r.operator('sub.swing_bone_copy_values', text='Copy')
        r.operator('sub.swing_bone_paste_values', text='Paste')
        # wm.call_menu draws a regular button, matching Copy/Paste, instead of a dark dropdown.
        r.operator('wm.call_menu', text='Apply to', icon='DOWNARROW_HLT').name = 'SUB_MT_swing_bone_apply_values'

    @staticmethod
    def draw_chain_tab(layout: UILayout, chain):
        col = layout.column()
        col.use_property_split = True
        col.use_property_decorate = False
        for name in CHAIN_PROPS:
            col.prop(chain, name)
        if chain.has_unk_8:
            col.prop(chain, 'unk_8')

    @staticmethod
    def draw_collisions_tab(layout: UILayout, bone, chain):
        row = layout.row()
        row.template_list(
            'SUB_UL_swing_bone_collisions', '',
            bone, 'collisions',
            bone, 'active_collision_index',
            rows=4, maxrows=8,
        )
        side = row.column(align=True)
        side.menu('SUB_MT_swing_bone_collision_add', text='', icon='ADD')
        side.operator(SUB_OP_swing_bone_collision_remove.bl_idname, text='', icon='REMOVE')
        r = layout.row(align=True)
        r.operator('sub.swing_bone_copy_collisions', text='Copy Collisions')
        paste = r.column(align=True)
        paste.operator('sub.swing_bone_paste_collisions', text='Paste Collisions')
        paste.prop(chain, 'paste_collisions_to_chain', text='Whole Chain')

    @staticmethod
    def draw_presets_tab(layout: UILayout, context):
        scene = context.scene
        for label, prop, add, remove, apply in (
            ('Bone Preset', 'sub_swing_preset', 'sub.swing_preset_add', 'sub.swing_preset_remove', 'sub.swing_preset_apply'),
            ('Chain Preset', 'sub_swing_chain_preset', 'sub.swing_chain_preset_add', 'sub.swing_chain_preset_remove', 'sub.swing_chain_preset_apply'),
        ):
            col = layout.column()
            col.label(text=label)
            r = col.row(align=True)
            r.prop(scene, prop, text='')
            r.operator(add, text='', icon='ADD')
            r.operator(remove, text='', icon='REMOVE')
            selected = getattr(scene, prop)
            sub = col.row()
            sub.enabled = bool(selected) and selected != '--'
            sub.operator(apply, text=f'Apply {label}')


class SUB_MT_swing_bone_apply_values(Menu):
    bl_label = "Apply Bone Values To"

    def draw(self, context):
        layout = self.layout
        layout.operator('sub.swing_bone_copy_values_to_all', icon='OUTLINER_OB_ARMATURE', text='Every Bone in This Chain')
        layout.operator('sub.swing_bone_copy_values_to_all_chains', icon='ARMATURE_DATA', text='Every Bone in Every Chain')


MAX_BONE_COLLISION_ICONS = 4


def draw_collision_icons(layout: UILayout, collision_kinds: list[str]):
    if not collision_kinds:
        return
    icons = layout.row(align=True)
    icons.alignment = 'RIGHT'
    for kind in collision_kinds[:MAX_BONE_COLLISION_ICONS]:
        icons.label(text='', icon=SHAPE_TYPES[kind].icon)
    hidden = len(collision_kinds) - MAX_BONE_COLLISION_ICONS
    if hidden > 0:
        icons.label(text=f'+{hidden}')


def chain_collision_kinds(chain) -> list[str]:
    used = {c.collision_type for bone in chain.swing_bones for c in bone.collisions}
    return [kind for kind in SHAPE_TYPES if kind in used]


class SUB_UL_swing_bone_chains(UIList):
    def draw_item(self, _context, layout, _data, item, icon, active_data, _active_propname, index):
        obj = active_data
        entry = item
        if self.layout_type in {'DEFAULT', 'COMPACT'}:
            row = layout.row()
            row.prop(entry, "name", text="", emboss=False, icon='GROUP_BONE')
            draw_collision_icons(row, chain_collision_kinds(entry))
        elif self.layout_type == 'GRID':
            layout.alignment = 'CENTER'
            layout.label(text="", icon_value=icon)

class SUB_UL_swing_bones(UIList):
    def draw_item(self, context, layout: UILayout, _data, item, icon, active_data, _active_propname, index):
        obj = active_data
        entry = item
        if self.layout_type in {'DEFAULT', 'COMPACT'}:
            row = layout.row()
            #row.prop(entry, "name", text="", emboss=False)
            row.label(text=f'{entry.name}', icon='BONE_DATA')
            draw_collision_icons(row, [c.collision_type for c in entry.collisions])
        elif self.layout_type == 'GRID':
            layout.alignment = 'CENTER'
            layout.label(text="", icon_value=icon)

class SUB_UL_swing_bone_collisions(UIList):
    def draw_item(self, context, layout: bpy.types.UILayout, _data, item, icon, active_data, _active_propname, index):
        entry: SUB_PG_swing_bone_collision = item

        arma = entry.id_data
        ssd: SUB_PG_sub_swing_data = arma.sub_swing_data

        if self.layout_type in {'DEFAULT', 'COMPACT'}:
            row = layout.row()
            shape_info = SHAPE_TYPES.get(entry.collision_type)
            collection = getattr(ssd, shape_info.collection) if shape_info is not None else None
            if collection is not None and 0 <= entry.collision_index < len(collection):
                collision = collection[entry.collision_index]
                row.label(text=f'{collision.name}', icon=shape_info.icon)
            else:
                row.label(text='<Missing collision>', icon='ERROR')
        elif self.layout_type == 'GRID':
            layout.alignment = 'CENTER'
            layout.label(text="", icon_value=icon)



class SUB_MT_swing_bone_collision_add(Menu):
    bl_label = "Add from existing collision"

    def draw(self, context):
        layout = self.layout
        row = layout.row()
        row = layout.operator(SUB_OP_swing_bone_collision_add_sphere.bl_idname, text='Sphere', icon='SPHERE')
        row = layout.row()
        row = layout.operator(SUB_OP_swing_bone_collision_add_oval.bl_idname, text='Oval', icon='MESH_CYLINDER')
        row = layout.row()
        row = layout.operator(SUB_OP_swing_bone_collision_add_ellipsoid.bl_idname, text='Ellipsoid', icon='META_ELLIPSOID')
        row = layout.row()
        row = layout.operator(SUB_OP_swing_bone_collision_add_capsule.bl_idname, text='Capsule', icon='META_CAPSULE')
        row = layout.row()
        row = layout.operator(SUB_OP_swing_bone_collision_add_plane.bl_idname, text='Plane', icon='MESH_PLANE')


class ShapeType(NamedTuple):
    collection: str
    index_prop: str
    icon: str
    label: str
    add_op: str
    remove_op: str
    list_type: str


SHAPE_TYPES = {
    'SPHERE': ShapeType('spheres', 'active_sphere_index', 'SPHERE', 'Sphere',
                        'sub.swing_data_sphere_add', 'sub.swing_data_sphere_remove', 'SUB_UL_swing_data_spheres'),
    'OVAL': ShapeType('ovals', 'active_oval_index', 'MESH_CYLINDER', 'Oval',
                      'sub.swing_data_oval_add', 'sub.swing_data_oval_remove', 'SUB_UL_swing_data_ovals'),
    'ELLIPSOID': ShapeType('ellipsoids', 'active_ellipsoid_index', 'META_ELLIPSOID', 'Ellipsoid',
                           'sub.swing_data_ellipsoid_add', 'sub.swing_data_ellipsoid_remove', 'SUB_UL_swing_data_ellipsoids'),
    'CAPSULE': ShapeType('capsules', 'active_capsule_index', 'META_CAPSULE', 'Capsule',
                         'sub.swing_data_capsule_add', 'sub.swing_data_capsule_remove', 'SUB_UL_swing_data_capsules'),
    'PLANE': ShapeType('planes', 'active_plane_index', 'MESH_PLANE', 'Plane',
                       'sub.swing_data_plane_add', 'sub.swing_data_plane_remove', 'SUB_UL_swing_data_planes'),
    'CONNECTION': ShapeType('connections', 'active_connection_index', 'MOD_LENGTH', 'Connection',
                            'sub.swing_data_connection_add', 'sub.swing_data_connection_remove', 'SUB_UL_swing_data_connections'),
}

# (property, label, is_bone)
SHAPE_FIELDS = {
    'SPHERE': (('name', 'Name', False), ('bone', 'Bone', True), ('offset', 'Offset', False), ('radius', 'Radius', False)),
    'OVAL': (('name', 'Name', False), ('start_bone_name', 'Start Bone', True), ('end_bone_name', 'End Bone', True),
             ('radius', 'Radius', False), ('start_offset', 'Start Offset', False), ('end_offset', 'End Offset', False)),
    'ELLIPSOID': (('name', 'Name', False), ('bone_name', 'Bone', True), ('offset', 'Offset', False),
                  ('rotation', 'Rotation', False), ('scale', 'Scale', False)),
    'CAPSULE': (('name', 'Name', False), ('start_bone_name', 'Start Bone', True), ('end_bone_name', 'End Bone', True),
                ('start_offset', 'Start Offset', False), ('end_offset', 'End Offset', False),
                ('start_radius', 'Start Radius', False), ('end_radius', 'End Radius', False)),
    'PLANE': (('name', 'Name', False), ('bone_name', 'Bone', True), ('distance', 'Distance', False)),
    'CONNECTION': (('start_bone_name', 'Start Bone', True), ('end_bone_name', 'End Bone', True),
                   ('radius', 'Radius', False), ('length', 'Length', False)),
}


def shape_label(kind: str, item) -> tuple[str, str]:
    if kind == 'CONNECTION':
        return f'{item.start_bone_name} → {item.end_bone_name}', ''
    if kind in {'OVAL', 'CAPSULE'}:
        return item.name, f'{item.start_bone_name} → {item.end_bone_name}'
    return item.name, item.bone if kind == 'SPHERE' else item.bone_name


def shape_users(ssd, kind: str, index: int) -> int:
    return sum(
        any(c.collision_type == kind and c.collision_index == index for c in bone.collisions)
        for chain in ssd.swing_bone_chains for bone in chain.swing_bones)


def draw_shape_item(layout: UILayout, kind: str, item):
    name, bone = shape_label(kind, item)
    split = layout.split(factor=.5)
    if kind == 'CONNECTION':
        split.label(text=name, icon=SHAPE_TYPES[kind].icon)
    else:
        split.prop(item, 'name', text='', emboss=False, icon=SHAPE_TYPES[kind].icon)
    right = split.row()
    right.alignment = 'RIGHT'
    right.label(text=bone)


class SUB_PT_swing_collision_shapes(Panel, SwingPropertyPanel):
    bl_label = "Collision Shapes"
    bl_parent_id = "SUB_PT_swing_data_master"

    def draw(self, context):
        layout = self.layout
        ssd: SUB_PG_sub_swing_data = context.object.data.sub_swing_data
        counts = {kind: len(getattr(ssd, shape.collection)) for kind, shape in SHAPE_TYPES.items()}

        row = layout.row(align=True)
        row.prop_enum(ssd, 'shape_filter', 'ALL', text=f'All {sum(counts.values())}')
        for kind, shape in SHAPE_TYPES.items():
            row.prop_enum(ssd, 'shape_filter', kind, text=str(counts[kind]), icon=shape.icon)

        showing_all = ssd.shape_filter == 'ALL'
        kind = ssd.active_shape_type if showing_all else ssd.shape_filter
        shape = SHAPE_TYPES[kind]

        row = layout.row()
        if showing_all:
            self.draw_all_rows(row.column(), ssd)
        else:
            row.template_list(shape.list_type, '', ssd, shape.collection, ssd, shape.index_prop, rows=4, maxrows=10)
        side = row.column(align=True)
        if showing_all:
            side.menu('SUB_MT_swing_shape_add', text='', icon='ADD')
        else:
            side.operator('sub.swing_shape_add_start', text='', icon='ADD').shape_type = kind
        side.operator(shape.remove_op, text='', icon='REMOVE')

        if ssd.shape_draft.adding != 'NONE':
            self.draw_add_form(layout, context, ssd)
            return

        items = getattr(ssd, shape.collection)
        index = getattr(ssd, shape.index_prop)
        if not 0 <= index < len(items):
            return
        layout.separator()
        self.draw_shape_fields(layout, context, kind, items[index])
        if kind != 'CONNECTION':
            users = shape_users(ssd, kind, index)
            layout.label(text=f'Used by {users} swing bone{"" if users == 1 else "s"}', icon='LINKED')
            self.draw_attach_buttons(layout, ssd, kind, index)

    @staticmethod
    def draw_add_form(layout: UILayout, context, ssd):
        draft = ssd.shape_draft
        kind = draft.adding
        shape = SHAPE_TYPES[kind]
        box = layout.box()
        box.label(text=f'New {shape.label}', icon=shape.icon)
        col = box.column()
        col.use_property_split = True
        col.use_property_decorate = False
        fields = [draft_field for draft_field, _op_field in DRAFT_OP_FIELDS[kind]]
        for field in fields:
            if field in {'ny', 'nz'}:
                continue
            if field == 'nx':
                row = col.row(align=True, heading='Normal')
                for axis in ('nx', 'ny', 'nz'):
                    row.prop(draft, axis)
            elif field.endswith('bone_name'):
                # Connections only join swing bones, like the old dialog.
                owner, collection = (ssd, 'armature_swing_bones') if kind == 'CONNECTION' else (context.object.data, 'bones')
                row = col.row(align=True)
                row.prop_search(draft, field, owner, collection, icon='BONE_DATA')
                row.operator('sub.swing_draft_pick_active_bone', text='', icon='EYEDROPPER').field = field
            else:
                col.prop(draft, field)
        if kind == 'CONNECTION':
            col.prop(draft, 'recursive')

        ci = ssd.active_swing_bone_chain_index
        if kind != 'CONNECTION' and 0 <= ci < len(ssd.swing_bone_chains):
            chain = ssd.swing_bone_chains[ci]
            bi = chain.active_swing_bone_index
            if 0 <= bi < len(chain.swing_bones):
                bone = chain.swing_bones[bi]
                attach = col.column(heading='Collide With')
                attach.prop(draft, 'attach_to_bone', text=bone.name)
                attach.prop(draft, 'attach_to_chain', text=f'Whole Chain {chain.name}')

        row = box.row()
        add = row.row()
        bones = context.object.data.bones
        bone_fields = [field for field in fields if field.endswith('bone_name')]
        bones_valid = all(getattr(draft, field) in bones for field in bone_fields)
        if kind == 'CONNECTION' and bones_valid:
            bones_valid = draft.start_bone_name != draft.end_bone_name
        add.enabled = bones_valid
        add.operator('sub.swing_shape_add_confirm', text=f'Add {shape.label}', icon='CHECKMARK')
        row.operator('sub.swing_shape_add_cancel', text='Cancel', icon='X')

    @staticmethod
    def draw_attach_buttons(layout: UILayout, ssd, kind: str, index: int):
        ci = ssd.active_swing_bone_chain_index
        if not (0 <= ci < len(ssd.swing_bone_chains)):
            return
        chain = ssd.swing_bone_chains[ci]
        bi = chain.active_swing_bone_index
        if not (0 <= bi < len(chain.swing_bones)):
            return
        bone = chain.swing_bones[bi]

        def collides(swing_bone) -> bool:
            return any(c.collision_type == kind and c.collision_index == index for c in swing_bone.collisions)

        buttons = []
        if not collides(bone):
            buttons.append((f'Collide with {bone.name}', False))
        if not all(collides(b) for b in chain.swing_bones):
            buttons.append((f'Collide with chain {chain.name}', True))
        if not buttons:
            return
        col = layout.column(align=True)
        for text, whole_chain in buttons:
            op = col.operator('sub.swing_shape_attach', text=text, icon='ADD')
            op.shape_type = kind
            op.index = index
            op.whole_chain = whole_chain

    @staticmethod
    def draw_all_rows(layout: UILayout, ssd):
        col = layout.box().column(align=True)
        empty = True
        for kind, shape in SHAPE_TYPES.items():
            active_index = getattr(ssd, shape.index_prop)
            for index, item in enumerate(getattr(ssd, shape.collection)):
                empty = False
                name, bone = shape_label(kind, item)
                selected = kind == ssd.active_shape_type and index == active_index
                split = col.split(factor=.5, align=True)
                # A LEFT-aligned row is the only way to left-align a button's text.
                left = split.row()
                left.alignment = 'LEFT'
                op = left.operator('sub.swing_shape_select', text=name, icon=shape.icon,
                                   emboss=selected, depress=selected)
                op.shape_type = kind
                op.index = index
                right = split.row()
                right.alignment = 'RIGHT'
                right.label(text=bone)
        if empty:
            col.label(text='No collision shapes yet. Add one with +.')

    @staticmethod
    def draw_shape_fields(layout: UILayout, context, kind: str, item):
        col = layout.column()
        col.use_property_split = True
        col.use_property_decorate = False
        for prop, text, is_bone in SHAPE_FIELDS[kind]:
            if is_bone:
                col.prop_search(item, prop, context.object.data, 'bones', text=text, icon='BONE_DATA')
            else:
                col.prop(item, prop, text=text)
            if kind == 'PLANE' and prop == 'bone_name':
                row = col.row(align=True, heading='Normal')
                for axis in ('nx', 'ny', 'nz'):
                    row.prop(item, axis, text=axis[1].upper())


class SUB_MT_swing_shape_add(Menu):
    bl_label = "Add Collision Shape"

    def draw(self, context):
        for kind, shape in SHAPE_TYPES.items():
            self.layout.operator('sub.swing_shape_add_start', text=shape.label, icon=shape.icon).shape_type = kind


class SUB_UL_swing_data_spheres(UIList):
    def draw_item(self, _context, layout, _data, item, icon, active_data, _active_propname, index):
        draw_shape_item(layout, 'SPHERE', item)


class SUB_UL_swing_data_ovals(UIList):
    def draw_item(self, _context, layout, _data, item, icon, active_data, _active_propname, index):
        draw_shape_item(layout, 'OVAL', item)


class SUB_UL_swing_data_ellipsoids(UIList):
    def draw_item(self, _context, layout, _data, item, icon, active_data, _active_propname, index):
        draw_shape_item(layout, 'ELLIPSOID', item)


class SUB_UL_swing_data_capsules(UIList):
    def draw_item(self, _context, layout, _data, item, icon, active_data, _active_propname, index):
        draw_shape_item(layout, 'CAPSULE', item)


class SUB_UL_swing_data_planes(UIList):
    def draw_item(self, _context, layout, _data, item, icon, active_data, _active_propname, index):
        draw_shape_item(layout, 'PLANE', item)


class SUB_UL_swing_data_connections(UIList):
    def draw_item(self, _context, layout, _data, item, icon, active_data, _active_propname, index):
        draw_shape_item(layout, 'CONNECTION', item)


def draw_auto_swing_report(layout: UILayout, arm_data):
    from .auto_swing import last_report, verdict
    report = last_report(arm_data)
    if report is None:
        return
    col = layout.column(align=True)
    animations = report['animations']
    if animations:
        col.label(text=f'Last run: tested with {animations} animation(s)')
    else:
        col.label(text='No animation to test with, so only the standing pose was checked', icon='ERROR')
    for group in report['groups']:
        alone = group['kept'] or group['skipped']
        box = col.box().column(align=True)
        count = len(group['chains'])
        box.label(text=f'{group["label"]} ({count} chain{"" if count == 1 else "s"})',
                  icon='CHECKMARK' if not alone else 'INFO')
        box.label(text=verdict(group))
        if group['like']:
            fighter, bone = group['like']
            box.label(text=f'Values started from {fighter} ({bone})')
        for trouble in group['worst'][:3]:
            row = box.row(align=True)
            op = row.operator('sub.swing_auto_swing_show', text=trouble['animation'], icon='PLAY')
            op.animation, op.frame = trouble['animation'], trouble['frame']
            row.label(text=f'{trouble["bone"]} in {trouble["part"]}')


class SUB_PT_swing_auto_swing(Panel, SwingPropertyPanel):
    bl_label = "Auto Swing"
    bl_parent_id = "SUB_PT_swing_data_master"

    def draw(self, context):
        from .swing_types import SWING_TYPES
        layout = self.layout
        ssd: SUB_PG_sub_swing_data = context.object.data.sub_swing_data
        if not len(ssd.swing_bone_chains):
            layout.box().label(text='Add swing chains first.', icon='INFO')
            return
        row = layout.row()
        row.template_list('SUB_UL_swing_groups', '', ssd, 'swing_groups', ssd, 'active_swing_group_index',
                          rows=3, maxrows=6)
        col = row.column(align=True)
        col.operator('sub.swing_group_add', text='', icon='ADD')
        col.operator('sub.swing_group_remove', text='', icon='REMOVE')
        col.separator()
        col.operator('sub.swing_group_detect', text='', icon='VIEWZOOM')

        index = ssd.active_swing_group_index
        group = ssd.swing_groups[index] if 0 <= index < len(ssd.swing_groups) else None
        if group is None:
            box = layout.box()
            box.label(text='Group chains by what they are (skirt, hair...).', icon='INFO')
            box.operator('sub.swing_group_detect', icon='VIEWZOOM')
        else:
            box = layout.box()
            box.prop(group, 'swing_type')
            box.label(text=SWING_TYPES[group.swing_type].description)
            row = box.row()
            row.template_list('SUB_UL_swing_group_chains', '', group, 'chains', group, 'active_chain_index',
                              rows=3, maxrows=8)
            col = row.column(align=True)
            col.operator('sub.swing_group_chain_add', text='', icon='ADD').source = 'ACTIVE'
            col.operator('sub.swing_group_chain_remove', text='', icon='REMOVE')
            col.separator()
            col.operator('sub.swing_group_chain_add', text='', icon='RESTRICT_SELECT_OFF').source = 'SELECTED'
            settings = box.row()
            physics = settings.row()
            physics.enabled = group.swing_type != 'CUSTOM'
            physics.prop(group, 'use_vanilla_physics')
            settings.prop(group, 'connect_chains')
        row = layout.row(align=True)
        row.scale_y = 1.4
        row.operator('sub.swing_auto_swing', text='Auto Swing', icon='AUTO').scope = 'ALL'
        sub = row.row(align=True)
        sub.enabled = group is not None
        sub.operator('sub.swing_auto_swing', text='Selected Group').scope = 'ACTIVE'
        draw_auto_swing_report(layout, context.object.data)


class SUB_UL_swing_groups(UIList):
    def draw_item(self, _context, layout, _data, item, icon, active_data, _active_propname, index):
        from .swing_types import SWING_TYPES
        kind = SWING_TYPES.get(item.swing_type)
        row = layout.row(align=True)
        row.prop(item, 'enabled', text='')
        row.prop(item, 'name', text='', emboss=False, icon=kind.icon if kind else 'GROUP')
        row.label(text=str(len(item.chains)))


class SUB_UL_swing_group_chains(UIList):
    def draw_item(self, _context, layout, data, item, icon, active_data, _active_propname, index):
        ssd = data.id_data.sub_swing_data
        found = ssd.swing_bone_chains.find(item.name) != -1
        layout.label(text=item.name, icon='LINKED' if found else 'ERROR')
