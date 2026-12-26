# BPY Imports
import bpy
from bpy.types import (
    PropertyGroup)
from bpy.props import (
    IntProperty, StringProperty, EnumProperty, BoolProperty, FloatProperty, CollectionProperty, PointerProperty, FloatVectorProperty)
# Core Library imports
import re
from math import(
    radians,)
# 3rd Party Imports
# Local Project Imports
from ..model.tools import create_meshes
from .swing_types import SWING_TYPES, type_items

def _deduplicate_name(name: str, other_names: set[str]) -> str:
    if name not in other_names:
        return name
    match = re.match(r"^(.*)\.(\d{3})$", name)
    if match is None:
        base_name, number = name, 1
    else:
        base_name, number = match.group(1), int(match.group(2)) + 1
    for candidate_num in range(number, 1000):
        candidate = f'{base_name}.{candidate_num:03d}'
        if candidate not in other_names:
            return candidate
    raise ValueError("Over 1000 duplicate names, this can't be right...")


def get_unique_name_for_entry_in_collection_property(entry, collection) -> str:
    other_names: set[str] = {e.name for e in collection if e.as_pointer() != entry.as_pointer()}
    return _deduplicate_name(entry.name, other_names)


def is_entry_name_unique_in_collection_property(entry, collection) -> bool:
    other_names: set[str] = {e.name for e in collection if e.as_pointer() != entry.as_pointer()}
    return entry.name not in other_names


def swing_bone_chain_name_update(self, context):
    id_data = getattr(self, 'id_data', None)
    if id_data is None or not hasattr(id_data, 'sub_swing_data'):
        return
    sub_swing_data: SUB_PG_sub_swing_data = id_data.sub_swing_data

    if not is_entry_name_unique_in_collection_property(self, sub_swing_data.swing_bone_chains):
        self.name = get_unique_name_for_entry_in_collection_property(self, sub_swing_data.swing_bone_chains)
        return

    from ..core.param_labels import add_hash_label
    add_hash_label(self.name)


class SUB_PG_armature_swing_bone(PropertyGroup):
    name: StringProperty('Armature Swing Bone Name')
class SUB_PG_armature_swing_bone_children(PropertyGroup):
    name: StringProperty('Armature Swing Bone Child Name')

def collision_object_name_update(self, context):
    id_data = getattr(self, 'id_data', None)
    if id_data is None or not hasattr(id_data, 'sub_swing_data'):
        return
    ssd: SUB_PG_sub_swing_data = id_data.sub_swing_data

    # Need to make sure the name isn't used by other collision objects.
    collision_collections = (
        ssd.spheres,
        ssd.ovals,
        ssd.ellipsoids,
        ssd.capsules,
        ssd.planes,
    )
    other_names = {
        col.name for col_collection in collision_collections
        for col in col_collection if col.as_pointer() != self.as_pointer()
    }
    if self.name in other_names:
        self.name = _deduplicate_name(self.name, other_names)
        return

    from ..core.param_labels import add_hash_label
    add_hash_label(self.name)
         
collision_types = (
    ('SPHERE', 'Sphere', 'Sphere'),
    ('OVAL', 'Oval', 'Oval'),
    ('ELLIPSOID', 'Ellipsoid', 'Ellipsoid'),
    ('CAPSULE', 'Capsule', 'Capsule'),
    ('PLANE', 'Plane', 'Plane'),
)

class SUB_PG_swing_bone_collision(PropertyGroup):
    # target_collision_name: StringProperty(name='The cracked hash of the collision name if possible, otherwise the raw hash')
    # New idea, instead of storing the collision name, store the collision sub-type and index
    collision_type: EnumProperty(
        name='Collision Type',
        items=collision_types,
        default='SPHERE',
    )
    collision_index: IntProperty(
        name='Collision Index',
        default=0,
    )

def swing_bone_update(self, context):
    if self.blender_object is None:
        return
    if self.name == "":
        return
    try:
        arma: bpy.types.Armature = self.id_data
        bone = arma.bones[self.name]
        child_bone = bone.children[0]
        mesh_obj: bpy.types.Object = self.blender_object
    except:
        return
    else:
        create_meshes.make_capsule_mesh(
            mesh_obj,
            self.collision_size[0],
            self.collision_size[1],
            (0,0,0),
            (0,0,0),
            bone,
            child_bone,
            True
        )

class SUB_PG_swing_bone(PropertyGroup):
    air_resistance: FloatProperty(name='Air Resistance', default=1.0,
        description='How stiff the bone is in the air. Higher values keep it steadier while the character moves or falls')
    water_resistance: FloatProperty(name='Water Resistance', default=1.0,
        description='Like Air Resistance, but in water')
    #min_angle_z: FloatProperty(name='Min Angle Z')
    #max_angle_z: FloatProperty(name='Max Angle Z')
    angle_z: FloatVectorProperty(name='Angle Z Min/Max', size=2, unit='ROTATION', default=(radians(-180),radians(180)),
        description='Minimum and maximum swing on the Z axis. Rotate the bone in Pose Mode and set these where the mesh '
                    'starts clipping, e.g. a cape that clips past 45° gets a maximum of 45°')
    #min_angle_y: FloatProperty(name='Min Angle Y')
    #max_angle_y: FloatProperty(name='Max Angle Y')
    angle_y: FloatVectorProperty(name='Angle X Min/Max', size=2, unit='ROTATION', default=(radians(-180),radians(180)),
        description='Minimum and maximum swing on the X axis. Rotate the bone in Pose Mode and set these where the mesh '
                    'starts clipping') # Smash and blender have different primary bone axis (X & Y)
    #collision_size_tip: FloatProperty(name='Collision Size Tip')
    #collision_size_root: FloatProperty(name='Collision Size Root')
    collision_size: FloatVectorProperty(name='Collision Size Head/Tail', size=2, unit='LENGTH', min=0.0, default=(1.0, 1.0), update=swing_bone_update,
        description='Radius of the bone at its head and tail when it hits collision shapes; roughly match the mesh. '
                    'If it touches its own collision shapes in the rest pose, the bone may twitch')
    friction_rate: FloatProperty(name='Friction Rate', default=1.0,
        description='How slippery the bone is when it collides. Usually 1')
    goal_strength: FloatProperty(name='Goal Strength', default=1.0,
        description='How hard the bone pulls back to its default pose. High for stiff parts like antennas, low for capes')
    inertial_mass: FloatProperty(name='Mass', default=1.0,
        description='Weight of the bone. Higher values give heavier movement')
    local_gravity: FloatProperty(name='Local Gravity', default=1.0,
        description='How floaty the bone is. 1 is normal, lower is floatier, above 1 falls faster')
    fall_speed_scale: FloatProperty(name='Fall Speed Scale', default=1.0,
        description='Fall speed multiplier. Usually 1')
    ground_hit: BoolProperty(name='Ground Hit', default=True,
        description='Let the bone collide with the floor')
    wind_affect: FloatProperty(name='Wind Affect', default=1.0,
        description='Wind multiplier on stages with wind. 0 ignores wind, 1 is normal, above 1 is stronger')
    collisions: CollectionProperty(type=SUB_PG_swing_bone_collision)
    # Properties Below are for UI Only
    name: StringProperty(name='Swing Bone Name') # The swing.prc doesn't track individual bone names
    # Ok so it turns out bones cant be used for pointer props when made thru python
    #bone: PointerProperty(type=bpy.types.Bone) # Testing using pointer prop instead
    # Keep track of the mesh object
    blender_object: PointerProperty(
        type=bpy.types.Object,
        name='Swing Bone Object',
    )
    active_collision_index: IntProperty(name='Active Collision Index', default=0, options={'HIDDEN'},) 

class SUB_PG_swing_bone_chain(PropertyGroup):
    name: StringProperty(name='SwingBoneChain Name Hash40', update=swing_bone_chain_name_update)
    start_bone_name: StringProperty(name='Start Bone Name Hash40')
    end_bone_name: StringProperty(name='End Bone Name Hash40')
    is_skirt: BoolProperty(name='Is Skirt')
    rotate_order: IntProperty(name='Rotate Order', min=0, soft_max=1)
    curve_rotate_x: BoolProperty(name='Curve Rotate Y') # Smash and blender have different primary bone axis (X & Y)
    has_unk_8: BoolProperty(name='Has Unk 8', default=False)
    unk_8: IntProperty(name='0x0f7316a113', default=0)
    swing_bones: CollectionProperty(type=SUB_PG_swing_bone)
    # Properties below are for UI Only
    paste_collisions_to_chain: BoolProperty(name='Whole Chain', default=False,
        description='Replace collisions on every bone in this chain when pasting')
    active_swing_bone_index: IntProperty(name='Active Bone Index', default=0, options={'HIDDEN'},)
    # Ok so it turns out bones cant be used for pointer props when made thru python
    # Testing Pointer Properties Instead
    #start_bone: PointerProperty(type=bpy.types.Bone)
    #end_bone: PointerProperty(type=bpy.types.Bone)

def swing_sphere_update(self, context):
    if self.blender_object is None or not self.bone:
        return
    arma = self.id_data
    bone = arma.bones.get(self.bone) if hasattr(arma, 'bones') else None
    if bone is None:
        return
    create_meshes.make_sphere_2(self.blender_object, self.radius, self.offset, bone)

def swing_oval_update(self, context):
    if self.blender_object is None or not self.start_bone_name or not self.end_bone_name:
        return
    arma_data = self.id_data
    if not hasattr(arma_data, 'bones'):
        return
    start_bone = arma_data.bones.get(self.start_bone_name)
    end_bone = arma_data.bones.get(self.end_bone_name)
    if start_bone is None or end_bone is None:
        return
    create_meshes.make_capsule_mesh(
        self.blender_object,
        start_radius=self.radius,
        end_radius=self.radius,
        start_offset=self.start_offset,
        end_offset=self.end_offset,
        start_bone=start_bone,
        end_bone=end_bone,
    )

def swing_ellipsoid_update(self, context):
    if self.blender_object is None or not self.bone_name:
        return
    arma = self.id_data
    bone = arma.bones.get(self.bone_name) if hasattr(arma, 'bones') else None
    if bone is None:
        return
    create_meshes.make_ellipsoid_mesh(self.blender_object, self.offset, self.rotation, self.scale, bone)

class SUB_PG_swing_sphere(PropertyGroup):
    name: StringProperty(name='Sphere Name Hash40', update=collision_object_name_update)
    #bone_name: StringProperty(name='Bone Name Hash40')
    bone: StringProperty(
        name='Bone',
        description='The bone this sphere is attached to',
        update=swing_sphere_update,
    )
    offset: FloatVectorProperty(name='Offset', subtype='XYZ', size=3, update=swing_sphere_update)
    radius: FloatProperty(name='Radius', min=0.0, update=swing_sphere_update)
    # Store the blender object for optimization
    blender_object: PointerProperty(
        type=bpy.types.Object,
        name='Sphere Object',
    )

class SUB_PG_swing_oval(PropertyGroup):
    name: StringProperty(name='Oval Name Hash40', update=collision_object_name_update)
    start_bone_name: StringProperty(name='Start Bone Name Hash40', update=swing_oval_update)
    end_bone_name: StringProperty(name='End Bone Name Hash40', update=swing_oval_update)
    radius: FloatProperty(name='Radius', min=0.0, update=swing_oval_update)
    start_offset: FloatVectorProperty(name='Start Offset', subtype='XYZ', size=3, update=swing_oval_update)
    end_offset: FloatVectorProperty(name='End Offset', subtype='XYZ', size=3, update=swing_oval_update)
    # Store the blender object for optimization 
    blender_object: PointerProperty(
        type=bpy.types.Object,
        name='Oval Object',
    )

class SUB_PG_swing_ellipsoid(PropertyGroup):
    name: StringProperty(name='Ellipsoid Name Hash40', update=collision_object_name_update)
    bone_name: StringProperty(name='BoneName Hash40', update=swing_ellipsoid_update)
    offset: FloatVectorProperty(name='Offset', subtype='XYZ', size=3, update=swing_ellipsoid_update)
    rotation: FloatVectorProperty(name='Rotation', subtype='XYZ', size=3, update=swing_ellipsoid_update)
    scale: FloatVectorProperty(name='Scale', subtype='XYZ', size=3, update=swing_ellipsoid_update)
    # Store the blender object for optimization
    blender_object: PointerProperty(
        type=bpy.types.Object,
        name='Ellipse Object',
    )

def swing_capsule_update(self, context):
    if self.blender_object is None or not self.start_bone_name or not self.end_bone_name:
        return
    arma = self.id_data
    if not hasattr(arma, 'bones'):
        return
    start_bone = arma.bones.get(self.start_bone_name)
    end_bone = arma.bones.get(self.end_bone_name)
    if start_bone is None or end_bone is None:
        return
    create_meshes.make_capsule_mesh(self.blender_object, self.start_radius, self.end_radius, self.start_offset, self.end_offset, start_bone, end_bone)

class SUB_PG_swing_capsule(PropertyGroup):
    name: StringProperty(name='Capsule Name Hash40', update=collision_object_name_update)
    start_bone_name: StringProperty(name='Start Bone Name Hash40', update=swing_capsule_update)
    end_bone_name: StringProperty(name='End Bone Name Hash40', update=swing_capsule_update)
    start_offset: FloatVectorProperty(name='Start Offset', subtype='XYZ', size=3, update=swing_capsule_update)
    end_offset: FloatVectorProperty(name='End Offset', subtype='XYZ', size=3, update=swing_capsule_update)
    start_radius: FloatProperty(name='Start Radius', min=0.0, update=swing_capsule_update)
    end_radius: FloatProperty(name='End Radius', min=0.0, update=swing_capsule_update)
    # Store the blender object for optimization
    blender_object: PointerProperty(
        type=bpy.types.Object,
        name='Capsule Object',
    )


def swing_plane_update(self, context):
    if self.blender_object is None or not self.bone_name:
        return
    arma = self.id_data
    bone = arma.bones.get(self.bone_name) if hasattr(arma, 'bones') else None
    if bone is None:
        return
    create_meshes.make_plane_mesh(self.blender_object, bone, self.nx, self.ny, self.nz, self.distance)

class SUB_PG_swing_plane(PropertyGroup):
    name: StringProperty(name='Plane Name Hash40', update=collision_object_name_update)
    bone_name: StringProperty(name='Bone Name Hash40', update=swing_plane_update)
    nx: FloatProperty(name='nx', update=swing_plane_update)
    ny: FloatProperty(name='ny', update=swing_plane_update)
    nz: FloatProperty(name='nz', update=swing_plane_update)
    distance: FloatProperty(name='d', update=swing_plane_update)
    # Store the blender object for optimization
    blender_object: PointerProperty(
        type=bpy.types.Object,
        name='Plane Object',
    )

def swing_connection_update(self, context):
    if self.blender_object is None or not self.start_bone_name or not self.end_bone_name:
        return
    arma = self.id_data
    if not hasattr(arma, 'bones'):
        return
    start_bone = arma.bones.get(self.start_bone_name)
    end_bone = arma.bones.get(self.end_bone_name)
    if start_bone is None or end_bone is None:
        return
    create_meshes.make_connection_mesh(self.blender_object, self.radius, start_bone, end_bone)

class SUB_PG_swing_connection(PropertyGroup):
    start_bone_name: StringProperty(name='Start Bone Name Hash40', update=swing_connection_update)
    end_bone_name: StringProperty(name='End Bone Name Hash40', update=swing_connection_update)
    radius: FloatProperty(name='Radius', min=0.0, update=swing_connection_update)
    length: FloatProperty(name='Length', min=0.0)
    # Store the blender object for optimization
    blender_object: PointerProperty(
        type=bpy.types.Object,
        name='Connection Object',
    )

# Armature.sub_swing_data
SHAPE_TYPE_ITEMS = (
    ('SPHERE', 'Spheres', 'Sphere shapes', 'SPHERE', 1),
    ('OVAL', 'Ovals', 'Oval shapes', 'MESH_CYLINDER', 2),
    ('ELLIPSOID', 'Ellipsoids', 'Ellipsoid shapes', 'META_ELLIPSOID', 3),
    ('CAPSULE', 'Capsules', 'Capsule shapes', 'META_CAPSULE', 4),
    ('PLANE', 'Planes', 'Plane shapes', 'MESH_PLANE', 5),
    ('CONNECTION', 'Connections', 'Connections between swing bones', 'MOD_LENGTH', 6),
)


def _shape_filter_update(self, _context):
    if self.shape_filter != 'ALL':
        self.active_shape_type = self.shape_filter


def _follow_active_bone_update(self, _context):
    # Forget the last bone seen so the lists jump to the active bone right away.
    self.followed_bone_name = ''


def connection_rest_length(arm_data, start_name, end_name):
    """Distance between two swing bones' tips at rest; connections shorter than this pull the chains together."""
    def tip(bone):
        return bone.children[0].head_local if bone.children else bone.tail_local
    start, end = arm_data.bones.get(start_name), arm_data.bones.get(end_name)
    if start is None or end is None:
        return None
    return (tip(start) - tip(end)).length


def _draft_connection_bone_update(self, context):
    if self.adding != 'CONNECTION' or context.object is None or context.object.type != 'ARMATURE':
        return
    length = connection_rest_length(context.object.data, self.start_bone_name, self.end_bone_name)
    if length:
        self.length = round(length, 3)


class SUB_PG_swing_shape_draft(PropertyGroup):
    adding: EnumProperty(
        name='Adding Shape',
        items=(('NONE', 'None', 'Not adding a shape', 'NONE', 0),) + SHAPE_TYPE_ITEMS,
        default='NONE',
    )
    name: StringProperty(name='Name')
    bone_name: StringProperty(name='Bone')
    start_bone_name: StringProperty(name='Start Bone', update=_draft_connection_bone_update)
    end_bone_name: StringProperty(name='End Bone', update=_draft_connection_bone_update)
    offset: FloatVectorProperty(name='Offset', size=3, subtype='XYZ_LENGTH')
    start_offset: FloatVectorProperty(name='Start Offset', size=3, subtype='XYZ')
    end_offset: FloatVectorProperty(name='End Offset', size=3, subtype='XYZ')
    rotation: FloatVectorProperty(name='Rotation', size=3, subtype='XYZ')
    scale: FloatVectorProperty(name='Scale', size=3, subtype='XYZ', default=(1.0, 1.0, 1.0))
    radius: FloatProperty(name='Radius', subtype='DISTANCE', min=0.0, default=1.0)
    start_radius: FloatProperty(name='Start Radius', min=0.0, default=1.0)
    end_radius: FloatProperty(name='End Radius', min=0.0, default=1.0)
    nx: FloatProperty(name='X', default=1.0)
    ny: FloatProperty(name='Y', default=1.0)
    nz: FloatProperty(name='Z', default=1.0)
    distance: FloatProperty(name='Distance', default=1.0)
    length: FloatProperty(name='Length', min=0.0, default=1.0,
        description='Furthest the two bone tips may spread apart; filled with their rest distance when both bones are set')
    attach_to_bone: BoolProperty(name='Collide With Active Swing Bone', default=True)
    attach_to_chain: BoolProperty(name='Collide With Whole Chain', default=False)
    recursive: BoolProperty(name='Recursive Creation', default=False,
        description='When both bones are in swing chains, also connect the following bones of each chain pairwise')


class SUB_PG_swing_group_chain(PropertyGroup):
    # name: the swing bone chain's name
    pass


def _swing_group_type_update(self, context):
    self.use_vanilla_physics = self.connect_chains = self.swing_type != 'CUSTOM'


class SUB_PG_swing_group(PropertyGroup):
    swing_type: EnumProperty(
        name='Type', items=type_items(), default='CUSTOM', update=_swing_group_type_update,
        description='What these chains are; Auto Swing starts from vanilla chains of this type')
    chains: CollectionProperty(type=SUB_PG_swing_group_chain)
    active_chain_index: IntProperty(name='Active Chain', default=0, options={'HIDDEN'})
    use_vanilla_physics: BoolProperty(
        name='Set Physics', default=False,
        description='Set mass, goal strength, gravity, resistance and limits, starting from vanilla chains of this type '
                    'or from the values the chains have. Turn off to keep your own and only fix collisions')
    connect_chains: BoolProperty(
        name='Set Connections', default=False,
        description='Connect chains of this group that share cloth, like vanilla skirts and capes. '
                    'Turn off to keep the connections you have')
    enabled: BoolProperty(name='Include', default=True, description='Include this group when running Auto Swing')


class SUB_PG_sub_swing_data(PropertyGroup):
    source_path: StringProperty(name='Swing PRC Source', subtype='FILE_PATH', options={'HIDDEN'})
    swing_bone_chains: CollectionProperty(type=SUB_PG_swing_bone_chain)
    spheres: CollectionProperty(type=SUB_PG_swing_sphere)
    ovals: CollectionProperty(type=SUB_PG_swing_oval)
    ellipsoids: CollectionProperty(type=SUB_PG_swing_ellipsoid)
    capsules: CollectionProperty(type=SUB_PG_swing_capsule)
    planes: CollectionProperty(type=SUB_PG_swing_plane)
    connections: CollectionProperty(type=SUB_PG_swing_connection)
    # Below are needed properties for UI
    active_swing_bone_chain_index: IntProperty(name='Active Swing Bone Chain Index', default=0, options={'HIDDEN'},)
    active_sphere_index: IntProperty(name='Active Sphere', default=0, options={'HIDDEN'},)
    active_oval_index: IntProperty(name='Active Oval', default=0, options={'HIDDEN'},)
    active_ellipsoid_index: IntProperty(name='Active Ellipsoid', default=0, options={'HIDDEN'},)
    active_capsule_index: IntProperty(name='Active Capsule', default=0, options={'HIDDEN'},)
    active_plane_index: IntProperty(name='Active Plane', default=0, options={'HIDDEN'},)
    active_connection_index: IntProperty(name='Active Connection', default=0, options={'HIDDEN'},)
    shape_filter: EnumProperty(
        name='Shape Filter',
        items=(('ALL', 'All', 'Every collision shape', 'NONE', 0),) + SHAPE_TYPE_ITEMS,
        default='ALL',
        update=_shape_filter_update,
        options={'HIDDEN'},
    )
    active_shape_type: EnumProperty(
        name='Selected Shape Type',
        items=SHAPE_TYPE_ITEMS,
        default='SPHERE',
        options={'HIDDEN'},
    )
    shape_draft: PointerProperty(type=SUB_PG_swing_shape_draft)
    follow_active_bone: BoolProperty(
        name='Follow Viewport Selection',
        description='Select the swing bone you click in the viewport in these lists',
        default=False,
        update=_follow_active_bone_update,
    )
    followed_bone_name: StringProperty(options={'HIDDEN'})
    active_tab: EnumProperty(
        name='Swing Panel Tab',
        items=(
            ('BONE', 'Bone', 'Physics settings of the selected swing bone'),
            ('CHAIN', 'Chain', 'Settings shared by the whole chain'),
            ('COLLISIONS', 'Collisions', 'Shapes the selected bone collides with'),
            ('PRESETS', 'Presets', 'Save and apply bone or chain presets'),
        ),
        default='BONE',
        options={'HIDDEN'},
    )
    # Hack since prop_search doesn't allow filtering. Still doesn't work for the UI, but for operators it will
    armature_swing_bones: CollectionProperty(type=SUB_PG_armature_swing_bone)
    armature_swing_bone_children: CollectionProperty(type=SUB_PG_armature_swing_bone_children)
    swing_groups: CollectionProperty(type=SUB_PG_swing_group)
    active_swing_group_index: IntProperty(name='Active Swing Group', default=0, options={'HIDDEN'})

# Bone.sub_swing_blender_bone_data
# This is so the user can click on a swing bone in the scene and get info from it.
class SUB_PG_blender_bone_data(PropertyGroup):
    swing_bone_chain_index: IntProperty(
        name='Index of swing bone chain this bone belongs to',
        default= -1,
        options={'HIDDEN'},
    )
    swing_bone_index: IntProperty(
        name='Index of the swing bone data of this bone',
        default= -1,
        options={'HIDDEN'},
    )

# Mesh.sub_swing_blender_bone_data
# This is so the user can click on a swing mesh in the scene and get info from it.
collision_collection_types = (
    ('NONE', 'None', 'None'),
    ('SPHERE', 'Sphere', 'Sphere'),
    ('OVAL', 'Oval', 'Oval'),
    ('ELLIPSOID', 'Ellipsoid', 'Ellipsoid'),
    ('CAPSULE', 'Capsule', 'Capsule'),
    ('PLANE', 'Plane', 'Plane'),
    ('CONNECTION', 'Connection', 'Connection')
)
class SUB_PG_sub_swing_data_linked_mesh(PropertyGroup):
    is_swing_mesh: BoolProperty(
        name='Is this a smush_blender created swing mesh',
        default=False,
        options={'HIDDEN'}
    )
    collision_collection_type: EnumProperty(
        name='Collision Type',
        items=collision_collection_types,
        default='NONE',
    )
    collision_collection_index: IntProperty(
        name='collision_collection_index',
        default=0,
    )
    is_swing_bone_shape: BoolProperty(
        name='Is this representing a swing bone',
        default=False,
        options={'HIDDEN'}
    )
    swing_chain_index: IntProperty(
        name='collision_collection_index',
        default=0,
    )
    swing_bone_index: IntProperty(
        name='collision_collection_index',
        default=0,
    )

class SUB_PG_sub_swing_master_collection_props(PropertyGroup):
    linked_object: PointerProperty(
        name="The linked Armature",
        type=bpy.types.Object,
    )
    swing_chains_collection: PointerProperty(
        type=bpy.types.Collection,
    )
    collision_shapes_collection: PointerProperty(
        type=bpy.types.Collection,
    )
    spheres_collection: PointerProperty(
        type=bpy.types.Collection,
    )
    ovals_collection: PointerProperty(
        type=bpy.types.Collection,
    )
    ellipsoids_collection: PointerProperty(
        type=bpy.types.Collection,
    )
    capsules_collection: PointerProperty(
        type=bpy.types.Collection,
    )
    planes_collection: PointerProperty(
        type=bpy.types.Collection,
    )
    connections_collection: PointerProperty(
        type=bpy.types.Collection,
    )
    

_BONE_VALUE_PROPS = (
    "air_resistance",
    "water_resistance",
    "angle_z",
    "angle_y",
    "collision_size",
    "friction_rate",
    "goal_strength",
    "inertial_mass",
    "local_gravity",
    "fall_speed_scale",
    "ground_hit",
    "wind_affect",
)
_BONE_ARRAY_PROPS = frozenset(("angle_z", "angle_y", "collision_size"))
_COLLISION_ATTR_BY_TYPE = {
    'SPHERE': 'spheres',
    'OVAL': 'ovals',
    'ELLIPSOID': 'ellipsoids',
    'CAPSULE': 'capsules',
    'PLANE': 'planes',
}


def _active_chain_and_bone(context):
    obj = getattr(context, 'object', None)
    if obj is None or obj.type != 'ARMATURE' or obj.data is None:
        return None, None, None
    ssd = obj.data.sub_swing_data
    ci = ssd.active_swing_bone_chain_index
    if not (0 <= ci < len(ssd.swing_bone_chains)):
        return ssd, None, None
    chain = ssd.swing_bone_chains[ci]
    bi = chain.active_swing_bone_index
    if not (0 <= bi < len(chain.swing_bones)):
        return ssd, chain, None
    return ssd, chain, chain.swing_bones[bi]


def _copy_bone_values(source_bone, target_bone):
    for prop in _BONE_VALUE_PROPS:
        val = getattr(source_bone, prop)
        setattr(target_bone, prop, tuple(val) if prop in _BONE_ARRAY_PROPS else val)


class SUB_OT_swing_bone_copy_values(bpy.types.Operator):
    bl_idname = "sub.swing_bone_copy_values"
    bl_label = "Copy Values"
    bl_description = "Copy values from the active swing bone"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        _, _, active_bone = _active_chain_and_bone(context)
        return active_bone is not None

    def execute(self, context):
        _, _, active_bone = _active_chain_and_bone(context)
        if active_bone is None:
            return {'CANCELLED'}
        context.scene["swing_bone_clipboard"] = {
            prop: list(getattr(active_bone, prop)) if prop in _BONE_ARRAY_PROPS else getattr(active_bone, prop)
            for prop in _BONE_VALUE_PROPS
        }
        self.report({'INFO'}, "Copied swing bone values")
        return {'FINISHED'}

class SUB_OT_swing_bone_paste_values(bpy.types.Operator):
    bl_idname = "sub.swing_bone_paste_values"
    bl_label = "Paste Values"
    bl_description = "Paste copied values to the active swing bone"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        if not context.scene or "swing_bone_clipboard" not in context.scene:
            return False
        _, _, active_bone = _active_chain_and_bone(context)
        return active_bone is not None

    def execute(self, context):
        _, _, active_bone = _active_chain_and_bone(context)
        if active_bone is None:
            return {'CANCELLED'}
        clipboard = context.scene["swing_bone_clipboard"]
        for prop in _BONE_VALUE_PROPS:
            if prop not in clipboard:
                continue
            value = clipboard[prop]
            setattr(active_bone, prop, tuple(value) if prop in _BONE_ARRAY_PROPS else value)
        self.report({'INFO'}, "Pasted swing bone values")
        return {'FINISHED'}

class SUB_OT_swing_bone_copy_collisions(bpy.types.Operator):
    bl_idname = "sub.swing_bone_copy_collisions"
    bl_label = "Copy Collisions"
    bl_description = "Copy collisions from the active swing bone"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        _, _, active_bone = _active_chain_and_bone(context)
        return active_bone is not None

    def execute(self, context):
        ssd, _, active_bone = _active_chain_and_bone(context)
        if active_bone is None:
            return {'CANCELLED'}
        collision_data = []
        for collision in active_bone.collisions:
            attr = _COLLISION_ATTR_BY_TYPE.get(collision.collision_type)
            shapes = getattr(ssd, attr) if attr else ()
            shape_name = shapes[collision.collision_index].name if 0 <= collision.collision_index < len(shapes) else ''
            collision_data.append({
                "collision_type": collision.collision_type,
                "collision_index": collision.collision_index,
                "collision_name": shape_name,
            })
        context.scene["swing_bone_collision_clipboard"] = collision_data
        self.report({'INFO'}, "Copied swing bone collisions")
        return {'FINISHED'}

class SUB_OT_swing_bone_paste_collisions(bpy.types.Operator):
    bl_idname = "sub.swing_bone_paste_collisions"
    bl_label = "Paste Collisions"
    bl_description = "Paste copied collisions to the active swing bone"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        if not context.scene or "swing_bone_collision_clipboard" not in context.scene:
            return False
        _, _, active_bone = _active_chain_and_bone(context)
        return active_bone is not None

    def execute(self, context):
        ssd, active_chain, active_bone = _active_chain_and_bone(context)
        if active_bone is None:
            return {'CANCELLED'}
        collision_data = context.scene["swing_bone_collision_clipboard"]
        resolved = []
        skipped = 0
        seen = set()
        for collision_info in collision_data:
            ctype = collision_info.get("collision_type")
            attr = _COLLISION_ATTR_BY_TYPE.get(ctype)
            if not attr:
                skipped += 1
                continue
            shapes = getattr(ssd, attr)
            cindex = int(collision_info.get("collision_index", -1))
            cname = collision_info.get("collision_name", "")
            # Prefer matching by name if pasting across armatures or after removals.
            if cname:
                found = shapes.find(cname)
                if found != -1:
                    cindex = found
                elif not (0 <= cindex < len(shapes) and shapes[cindex].name == cname):
                    skipped += 1
                    continue
            elif not (0 <= cindex < len(shapes)):
                skipped += 1
                continue
            key = (ctype, cindex)
            if key not in seen:
                seen.add(key)
                resolved.append(key)

        targets = active_chain.swing_bones if active_chain.paste_collisions_to_chain else (active_bone,)
        for bone in targets:
            bone.collisions.clear()
            for ctype, cindex in resolved:
                new_collision = bone.collisions.add()
                new_collision.collision_type = ctype
                new_collision.collision_index = cindex
            bone.active_collision_index = 0

        if skipped:
            self.report({'WARNING'}, f"Pasted {len(resolved)} collision(s); skipped {skipped} missing on this armature")
        else:
            self.report({'INFO'}, f"Pasted {len(resolved)} swing bone collision(s)")
        return {'FINISHED'}

class SUB_OT_swing_bone_copy_values_to_all(bpy.types.Operator):
    bl_idname = "sub.swing_bone_copy_values_to_all"
    bl_label = "Copy Values to All Bones"
    bl_description = "Copy values from the active swing bone to all other swing bones in the active chain"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        _, active_chain, active_bone = _active_chain_and_bone(context)
        return active_bone is not None and len(active_chain.swing_bones) > 1

    def execute(self, context):
        _, active_chain, active_bone = _active_chain_and_bone(context)
        if active_bone is None:
            return {'CANCELLED'}
        updated_count = 0
        for i, target_bone in enumerate(active_chain.swing_bones):
            if i == active_chain.active_swing_bone_index:
                continue
            _copy_bone_values(active_bone, target_bone)
            updated_count += 1
        self.report({'INFO'}, f"Copied values to {updated_count} swing bones")
        return {'FINISHED'}

class SUB_OT_swing_bone_copy_values_to_all_chains(bpy.types.Operator):
    bl_idname = "sub.swing_bone_copy_values_to_all_chains"
    bl_label = "Copy Values to All Swing Bone Chains"
    bl_description = "Copy values from the active swing bone to all swing bones in all chains"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        _, _, active_bone = _active_chain_and_bone(context)
        return active_bone is not None

    def execute(self, context):
        ssd, active_chain, active_bone = _active_chain_and_bone(context)
        if active_bone is None:
            return {'CANCELLED'}
        updated_count = 0
        for chain in ssd.swing_bone_chains:
            for target_bone in chain.swing_bones:
                if chain == active_chain and target_bone == active_bone:
                    continue
                _copy_bone_values(active_bone, target_bone)
                updated_count += 1
        self.report({'INFO'}, f"Copied values to {updated_count} swing bones across all chains")
        return {'FINISHED'}


