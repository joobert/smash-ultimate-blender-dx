"""Every Smash Export Doctor check, and the fixes that go with them.

The checks mirror what the model and animation exporters actually do. Where an
exporter raises, the result is an ``ERROR`` marked ``blocking``; where an
exporter silently produces something wrong, the result is an ``ERROR`` that
does not block; where it produces something merely surprising, a ``WARNING``
or ``INFO``.
"""

import math
import os
import re

import bpy
import numpy as np

from mathutils import Matrix

from .core import (
    ERROR,
    INFO,
    SCOPE_ANIM,
    SCOPE_MODEL,
    TARGET_ACTION,
    TARGET_BONE,
    TARGET_MATERIAL,
    TARGET_OBJECT,
    TARGET_PATH,
    WARNING,
    DoctorResult,
    check,
    fixer,
    run_checks,
    run_fix,
)


# Attributes the mesh exporter always generates itself, so a mesh never has to
# carry them.
GENERATED_ATTRIBUTES = {'Position0', 'Normal0', 'Tangent0', 'Binormal0'}

SMASH_UV_NAMES = ('map1', 'bake1', 'uvSet', 'uvSet1', 'uvSet2')
SMASH_COLOR_NAMES = (
    'colorSet1', 'colorSet2', 'colorSet2_1', 'colorSet2_2', 'colorSet2_3',
    'colorSet3', 'colorSet4', 'colorSet5', 'colorSet6', 'colorSet7',
)

# Neutral values, taken from the master shader's own defaults for the color
# sets it can neutralize. Anything not listed here has no known neutral, so the
# doctor reports it but will not invent one.
NEUTRAL_COLOR_SETS = {
    'colorSet1': (0.5, 0.5, 0.5, 0.5),
    'colorSet5': (0.0, 0.0, 0.0, 1.0 / 3.0),
}

# Modifiers that change topology or drop attributes badly enough that the
# exported mesh rarely matches what the user sees.
DESTRUCTIVE_MODIFIERS = {
    'BOOLEAN', 'BUILD', 'DECIMATE', 'EXPLODE', 'MASK', 'MULTIRES', 'NODES',
    'REMESH', 'SKIN', 'SUBSURF', 'WIREFRAME',
}

# The node names the camera exporter writes into every .nuanmb.
CAMERA_NODE_NAME = 'gya_camera'
CAMERA_SHAPE_NODE_NAME = 'gya_cameraShape'

BL_CONTROL_PREFIX = 'BL_'

# The color spaces the texture exporter has a format variant for; anything else
# exports as the linear (Unorm) variant, the same as Non-Color.
EXPORT_COLORSPACES = ('sRGB', 'Non-Color')
# The base color map. Data slots come from the importer's NON_COLOR_TEXTURE_SLOTS.
COLOR_TEXTURE_SLOTS = frozenset({'Texture0'})


@check(
    'armature.ik_bones', 'IK bones remain',
    scopes=(SCOPE_MODEL, SCOPE_ANIM),
)
def check_ik_bones(scene):
    armature = scene.armature
    if armature is None:
        return
    from ..rig.rig_export import needs_bake
    if scene.scopes == (SCOPE_ANIM,) and needs_bake(armature):
        return
    from ..rig.create_animation_rig import _ik_limb_kind
    names = {
        bone.name for bone in armature.data.bones
        if bone.name.startswith('BL_SUB_IK_') or _ik_limb_kind(bone.name) is not None
    }
    for bone in armature.pose.bones:
        for constraint in bone.constraints:
            if constraint.type != 'IK':
                continue
            names.add(bone.name)
            for target, subtarget in (
                (constraint.target, constraint.subtarget),
                (constraint.pole_target, constraint.pole_subtarget),
            ):
                if target == armature and subtarget in armature.data.bones:
                    names.add(subtarget)
    if names:
        listed = ', '.join(sorted(names)[:12])
        if len(names) > 12:
            listed += ', ...'
        yield DoctorResult(
            check_id='armature.ik_bones', severity=WARNING,
            message=f'"{armature.name}" still has IK bones.',
            detail=f'Bake the animation and remove IK controls before export. '
                   f'IK constraints are not stored in the exported files. Bones: {listed}',
            target_type=TARGET_OBJECT, target_name=armature.name,
        )

_DUP_SUFFIX = re.compile(r'\.\d\d\d$')
_POSE_BONE_PATH = re.compile(r'^pose\.bones\[["\']([^"\']+)["\']')

TRANSFORM_EPSILON = 1e-5


def _trim(name: str) -> str:
    return _DUP_SUFFIX.split(name)[0]


def _is_finite(values) -> bool:
    for value in values:
        if not math.isfinite(value):
            return False
    return True


def _matrix_is_finite(matrix) -> bool:
    return _is_finite([component for row in matrix for component in row])


def _mesh_uv_names(mesh_object) -> set:
    """UV maps the exporter would look at, skipping its own scratch layers."""
    return {
        layer.name for layer in mesh_object.data.uv_layers
        if not layer.name.startswith('.') and not layer.name.startswith('_sub_eye')
    }


def _mesh_color_names(mesh_object) -> set:
    return {
        attribute.name for attribute in mesh_object.data.color_attributes
        if attribute.name != '_smush_blender_custom_normals'
    }


def _required_attributes(shader_label: str):
    from ..model.material.create_blender_materials_from_matl import get_vertex_attributes

    return set(get_vertex_attributes(shader_label))


def _deform_group_indices(mesh_object, armature):
    """Vertex group indices the exporter counts as bone influences."""
    if armature is None:
        return set()
    bones = armature.data.bones
    return {group.index for group in mesh_object.vertex_groups if group.name in bones}


def _object_local_matrix(obj):
    """The transform the model exporter throws away.

    Mesh vertices are read in object space and written straight into the
    .numshb, so anything in the mesh's matrix relative to its armature simply
    does not reach the game.
    """
    if obj.parent is not None:
        return obj.matrix_local.copy()
    return obj.matrix_world.copy()


def _decompose_problems(matrix):
    """Return (has_transform, negative_scale, has_shear) for a local matrix."""
    translation, rotation, scale = matrix.decompose()

    has_transform = (
        translation.length > TRANSFORM_EPSILON
        or abs(rotation.angle) > TRANSFORM_EPSILON
        or any(abs(axis - 1.0) > TRANSFORM_EPSILON for axis in scale)
    )
    negative_scale = matrix.to_3x3().determinant() < 0.0

    # decompose() cannot represent shear, so a sheared matrix is exactly the
    # one that does not rebuild from its own loc/rot/scale.
    rebuilt = (
        Matrix.Translation(translation)
        @ rotation.to_matrix().to_4x4()
        @ Matrix.Diagonal(scale).to_4x4()
    )
    has_shear = any(
        abs(matrix[row][column] - rebuilt[row][column]) > 1e-4
        for row in range(4)
        for column in range(4)
    )
    return has_transform, negative_scale, has_shear


def _action_key_frames(action):
    from ..anim.fcurve_compat import get_all_action_fcurves

    frames = []
    for fcurve in get_all_action_fcurves(action):
        points = fcurve.keyframe_points
        if points:
            # F-curve keys are time ordered. Only their bounds affect the check.
            frames.extend((points[0].co.x, points[-1].co.x))
    return frames


def _no_armature_result(check_id):
    return DoctorResult(
        check_id=check_id,
        severity=INFO,
        message='No export armature selected.',
        detail='Pick one in the Model Exporter, or select an armature in the viewport.',
    )


# ---------------------------------------------------------------------------
# Model checks
# ---------------------------------------------------------------------------


@check(
    'missing_materials',
    'Missing material assignments',
    'Every exported mesh needs a material with a Smash shader label.',
    scopes=(SCOPE_MODEL,),
)
def check_missing_materials(scene):
    results = []
    if scene.armature is None:
        return [_no_armature_result('missing_materials')]

    for mesh in scene.meshes:
        if len(mesh.material_slots) == 0:
            results.append(DoctorResult(
                check_id='missing_materials',
                severity=WARNING,
                message=f'"{mesh.name}" has no material slots.',
                detail='The model still exports; the mesh simply carries no material data. '
                       'Assign a material to control what it looks like in game.',
                target_type=TARGET_OBJECT,
                target_name=mesh.name,
            ))
            continue

        for index, slot in enumerate(mesh.material_slots):
            material = slot.material
            if material is None:
                results.append(DoctorResult(
                    check_id='missing_materials',
                    severity=WARNING,
                    message=f'"{mesh.name}" slot {index + 1} is empty.',
                    detail='Create or assign a material for this slot. The export still runs.',
                    target_type=TARGET_OBJECT,
                    target_name=mesh.name,
                    blocking=False,
                ))
                continue

            sub_matl_data = getattr(material, 'sub_matl_data', None)
            shader_label = getattr(sub_matl_data, 'shader_label', '') if sub_matl_data else ''
            if not shader_label:
                results.append(DoctorResult(
                    check_id='missing_materials',
                    severity=ERROR,
                    message=f'"{material.name}" has no Smash shader label.',
                    detail=f'Used by "{mesh.name}". The export still runs, but the material is '
                           'written unconverted. Convert it to a Smash material, or set a '
                           'shader label so a .numatb entry can be written.',
                    target_type=TARGET_MATERIAL,
                    target_name=mesh.name,
                    sub_target=material.name,
                    blocking=False,
                    fix_id='convert_blender_material',
                    fix_label='Convert to a Smash material',
                    fix_is_safe=True,
                    payload={'object': mesh.name, 'material': material.name},
                ))
    return results


def material_conversion_candidates(context):
    """Materials in the model export set that have no Smash shader label.

    Returns the DoctorResults the conversion fix runs on, so an exporter can
    offer to convert them before writing any file. Materials are never blocking
    on their own; this is purely an opt-in convenience.
    """
    results = run_checks(context, (SCOPE_MODEL,), only_check_ids={'missing_materials'})
    return [
        result for result in results
        if result.fix_id == 'convert_blender_material' and result.fixable
    ]


def convert_materials(context, results):
    """Run the conversion fix on each candidate. Returns how many converted."""
    converted = 0
    for result in results:
        ok, _message = run_fix(context, result)
        if ok:
            converted += 1
    return converted


@check(
    'shader_attributes',
    'Mesh attributes required by the shader',
    'The chosen Smash shader reads UV maps and color sets that must exist on the mesh.',
    scopes=(SCOPE_MODEL,),
)
def check_shader_attributes(scene):
    results = []
    if scene.armature is None:
        return results

    # Attribute *names* are a property of the mesh, not of any one material, so
    # check them once per mesh. A mesh with three slots must not report the same
    # bad UV name three times.
    for mesh in scene.meshes:
        uv_names = _mesh_uv_names(mesh)
        color_names = _mesh_color_names(mesh)

        if not uv_names:
            results.append(DoctorResult(
                check_id='shader_attributes',
                severity=ERROR,
                message=f'"{mesh.name}" has no UV maps.',
                detail='Tangent generation fails without UVs, so the model export stops here. '
                       'Add a "map1" UV map and unwrap the mesh.',
                target_type=TARGET_OBJECT,
                target_name=mesh.name,
                blocking=True,
                fix_id='add_uv_map',
                fix_label='Add "map1" UV map',
                fix_is_safe=True,
                payload={'object': mesh.name, 'attribute': 'map1'},
            ))

        for name in sorted(uv_names - set(SMASH_UV_NAMES)):
            results.append(DoctorResult(
                check_id='shader_attributes',
                severity=ERROR,
                message=f'"{mesh.name}" has the invalid UV map name "{name}".',
                detail='The exporter stops on UV names it does not recognise. Valid names are '
                       + ', '.join(SMASH_UV_NAMES) + '. Use the Attribute Renamer.',
                target_type=TARGET_OBJECT,
                target_name=mesh.name,
                blocking=True,
            ))

        for name in sorted(color_names - set(SMASH_COLOR_NAMES)):
            results.append(DoctorResult(
                check_id='shader_attributes',
                severity=ERROR,
                message=f'"{mesh.name}" has the invalid color attribute name "{name}".',
                detail='The exporter stops on color names it does not recognise. Valid names are '
                       + ', '.join(SMASH_COLOR_NAMES) + '. Use the Attribute Renamer.',
                target_type=TARGET_OBJECT,
                target_name=mesh.name,
                blocking=True,
            ))

    # What the shader needs on top of that is per material.
    reported = set()
    for mesh, _slot_index, material in scene.materials:
        if material is None:
            continue
        sub_matl_data = getattr(material, 'sub_matl_data', None)
        shader_label = getattr(sub_matl_data, 'shader_label', '') if sub_matl_data else ''
        if not shader_label:
            # Already reported by check_missing_materials.
            continue

        try:
            required = _required_attributes(shader_label)
        except Exception as error:
            results.append(DoctorResult(
                check_id='shader_attributes',
                severity=WARNING,
                message=f'Could not read the shader database for "{material.name}".',
                detail=f'{type(error).__name__}: {error}',
                target_type=TARGET_MATERIAL,
                target_name=mesh.name,
                sub_target=material.name,
            ))
            continue

        uv_names = _mesh_uv_names(mesh)
        color_names = _mesh_color_names(mesh)

        for attribute in sorted(required - GENERATED_ATTRIBUTES):
            if (mesh.name, attribute) in reported:
                continue
            reported.add((mesh.name, attribute))
            if attribute in SMASH_UV_NAMES:
                if attribute in uv_names:
                    continue
                results.append(DoctorResult(
                    check_id='shader_attributes',
                    severity=ERROR,
                    message=f'"{mesh.name}" is missing the UV map "{attribute}".',
                    detail=f'Shader {shader_label} on "{material.name}" reads it. '
                           'Without it the mesh samples the wrong coordinates in game.',
                    target_type=TARGET_OBJECT,
                    target_name=mesh.name,
                    fix_id='add_uv_map',
                    fix_label=f'Add "{attribute}" UV map',
                    fix_is_safe=True,
                    payload={'object': mesh.name, 'attribute': attribute},
                ))
            elif attribute.startswith('colorSet'):
                # colorSet2 ships split across colorSet2_1..3 on some meshes.
                if any(name == attribute or name.startswith(attribute + '_') for name in color_names):
                    continue
                fixable = attribute in NEUTRAL_COLOR_SETS
                detail = f'Shader {shader_label} on "{material.name}" reads it.'
                if not fixable:
                    detail += ' There is no documented neutral value for this set, so add it by hand.'
                results.append(DoctorResult(
                    check_id='shader_attributes',
                    severity=WARNING,
                    message=f'"{mesh.name}" is missing the color set "{attribute}".',
                    detail=detail,
                    target_type=TARGET_OBJECT,
                    target_name=mesh.name,
                    fix_id='add_color_set' if fixable else '',
                    fix_label=f'Add neutral "{attribute}"' if fixable else '',
                    fix_is_safe=fixable,
                    payload={'object': mesh.name, 'attribute': attribute},
                ))
    return results


@check(
    'vertex_weight_count',
    'More than four vertex weights',
    'Smash supports at most four bone influences per vertex.',
    scopes=(SCOPE_MODEL,),
)
def check_vertex_weight_count(scene):
    results = []
    if scene.armature is None:
        return results

    for mesh in scene.meshes:
        deform_indices = _deform_group_indices(mesh, scene.armature)
        if not deform_indices:
            continue
        over_count = 0
        worst = 0
        for vertex in mesh.data.vertices:
            influences = sum(1 for group in vertex.groups if group.group in deform_indices)
            if influences > 4:
                over_count += 1
                worst = max(worst, influences)
        if over_count:
            results.append(DoctorResult(
                check_id='vertex_weight_count',
                severity=ERROR,
                message=f'"{mesh.name}" has {over_count} vertices over the 4-weight limit.',
                detail=f'The worst vertex has {worst} bone influences. The model exporter stops '
                       'on the first one it finds. Limiting weights can change how the mesh '
                       'deforms, so check the result.',
                target_type=TARGET_OBJECT,
                target_name=mesh.name,
                blocking=True,
                fix_id='limit_weights',
                fix_label='Limit to 4 weights',
                fix_is_safe=True,
                payload={'object': mesh.name, 'armature': scene.armature.name},
            ))
    return results


@check(
    'weight_normalization',
    'Non-normalized weights',
    'Weights that do not sum to one, and vertices with no weight at all.',
    scopes=(SCOPE_MODEL,),
)
def check_weight_normalization(scene):
    results = []
    if scene.armature is None:
        return results

    for mesh in scene.meshes:
        deform_indices = _deform_group_indices(mesh, scene.armature)
        if not deform_indices:
            continue

        unweighted = 0
        unnormalized = 0
        for vertex in mesh.data.vertices:
            weights = [
                group.weight for group in vertex.groups
                if group.group in deform_indices
            ]
            total = sum(weights)
            if not weights or total <= 0.0:
                unweighted += 1
            elif abs(total - 1.0) > 1e-4:
                unnormalized += 1

        if unweighted:
            results.append(DoctorResult(
                check_id='weight_normalization',
                severity=WARNING,
                message=f'"{mesh.name}" has {unweighted} unweighted vertices.',
                detail='Vertices with no bone influence collapse toward the model origin in '
                       'game. Weight them, or parent the whole mesh to a single bone.',
                target_type=TARGET_OBJECT,
                target_name=mesh.name,
            ))

        if unnormalized:
            results.append(DoctorResult(
                check_id='weight_normalization',
                severity=INFO,
                message=f'"{mesh.name}" has {unnormalized} vertices whose weights do not sum to 1.',
                detail='The exporter normalizes these on the way out, so the exported file is '
                       'correct. Normalizing now makes Blender match what ships.',
                target_type=TARGET_OBJECT,
                target_name=mesh.name,
                fix_id='normalize_weights',
                fix_label='Normalize weights',
                fix_is_safe=True,
                payload={'object': mesh.name, 'armature': scene.armature.name},
            ))
    return results


@check(
    'modifiers',
    'Unsupported modifiers',
    'Modifier setups that do not survive the trip into a .numshb.',
    scopes=(SCOPE_MODEL,),
)
def check_modifiers(scene):
    results = []
    if scene.armature is None:
        return results

    for mesh in scene.meshes:
        armature_modifiers = [
            modifier for modifier in mesh.modifiers if modifier.type == 'ARMATURE'
        ]

        if len(armature_modifiers) > 1:
            results.append(DoctorResult(
                check_id='modifiers',
                severity=ERROR,
                message=f'"{mesh.name}" has {len(armature_modifiers)} Armature modifiers.',
                detail='Stacked Armature modifiers deform the mesh twice when modifiers are '
                       'applied on export. Keep only the one pointing at the export armature.',
                target_type=TARGET_OBJECT,
                target_name=mesh.name,
                fix_id='remove_extra_armature_modifiers',
                fix_label='Keep one Armature modifier',
                fix_is_safe=True,
                payload={'object': mesh.name, 'armature': scene.armature.name},
            ))

        for modifier in armature_modifiers:
            if modifier.object is not scene.armature:
                target = modifier.object.name if modifier.object else 'nothing'
                results.append(DoctorResult(
                    check_id='modifiers',
                    severity=ERROR,
                    message=f'"{mesh.name}" is deformed by {target}, not the export armature.',
                    detail=f'The Armature modifier "{modifier.name}" does not point at '
                           f'"{scene.armature.name}", so applying modifiers bakes the wrong pose.',
                    target_type=TARGET_OBJECT,
                    target_name=mesh.name,
                    fix_id='retarget_armature_modifier',
                    fix_label='Point at the export armature',
                    fix_is_safe=True,
                    payload={
                        'object': mesh.name,
                        'modifier': modifier.name,
                        'armature': scene.armature.name,
                    },
                ))

        if not armature_modifiers and _deform_group_indices(mesh, scene.armature):
            results.append(DoctorResult(
                check_id='modifiers',
                severity=WARNING,
                message=f'"{mesh.name}" is weighted but has no Armature modifier.',
                detail='The .numshb still exports its weights, but the mesh will not follow the '
                       'armature in Blender, so posing it lies to you.',
                target_type=TARGET_OBJECT,
                target_name=mesh.name,
                fix_id='add_armature_modifier',
                fix_label='Add Armature modifier',
                fix_is_safe=True,
                payload={'object': mesh.name, 'armature': scene.armature.name},
            ))

        for modifier in mesh.modifiers:
            if modifier.type == 'ARMATURE':
                continue
            if not modifier.show_viewport:
                results.append(DoctorResult(
                    check_id='modifiers',
                    severity=WARNING,
                    message=f'"{mesh.name}" modifier "{modifier.name}" is disabled in the viewport.',
                    detail='Export evaluates the viewport depsgraph, so a modifier hidden there '
                           'is silently dropped even with "Apply Modifiers" on.',
                    target_type=TARGET_OBJECT,
                    target_name=mesh.name,
                ))
            elif modifier.type in DESTRUCTIVE_MODIFIERS:
                results.append(DoctorResult(
                    check_id='modifiers',
                    severity=WARNING,
                    message=f'"{mesh.name}" uses the {modifier.type} modifier "{modifier.name}".',
                    detail='This modifier changes topology, so vertex weights, UV maps and color '
                           'sets may not survive into the exported mesh. Apply it and check the '
                           'result before exporting.',
                    target_type=TARGET_OBJECT,
                    target_name=mesh.name,
                ))
            else:
                results.append(DoctorResult(
                    check_id='modifiers',
                    severity=INFO,
                    message=f'"{mesh.name}" modifier "{modifier.name}" will be baked in.',
                    detail=f'{modifier.type} is applied when "Apply Modifiers" is on and ignored '
                           'otherwise, so the exported mesh differs from the source mesh.',
                    target_type=TARGET_OBJECT,
                    target_name=mesh.name,
                ))
    return results


@check(
    'object_transforms',
    'Negative scale, shear, or unapplied transforms',
    'The model exporter reads object-space vertices, so object transforms are lost.',
    scopes=(SCOPE_MODEL,),
)
def check_object_transforms(scene):
    results = []
    if scene.armature is None:
        return results

    candidates = [(scene.armature, True)] + [(mesh, False) for mesh in scene.meshes]

    for obj, is_armature in candidates:
        matrix = _object_local_matrix(obj)
        if not _matrix_is_finite(matrix):
            # Reported by check_nan_transforms; decompose() would be garbage.
            continue

        has_transform, negative_scale, has_shear = _decompose_problems(matrix)
        if not has_transform and not negative_scale and not has_shear:
            continue

        can_apply = (
            obj.type == 'MESH'
            and obj.data.users == 1
            and obj.data.shape_keys is None
            and obj.library is None
        )

        if negative_scale:
            results.append(DoctorResult(
                check_id='object_transforms',
                severity=ERROR,
                message=f'"{obj.name}" has negative scale.',
                detail='Mirrored objects export with inside-out normals and flipped tangents. '
                       'Apply the scale so the mesh data itself is mirrored.',
                target_type=TARGET_OBJECT,
                target_name=obj.name,
                fix_id='apply_transform' if can_apply else '',
                fix_label='Apply transform' if can_apply else '',
                fix_is_safe=can_apply,
                payload={'object': obj.name},
            ))
        if has_shear:
            results.append(DoctorResult(
                check_id='object_transforms',
                severity=ERROR,
                message=f'"{obj.name}" has a sheared transform.',
                detail='Shear cannot be expressed as loc/rot/scale, so nothing downstream can '
                       'reproduce it. Apply the transform.',
                target_type=TARGET_OBJECT,
                target_name=obj.name,
                fix_id='apply_transform' if can_apply else '',
                fix_label='Apply transform' if can_apply else '',
                fix_is_safe=can_apply,
                payload={'object': obj.name},
            ))
        if has_transform and not negative_scale and not has_shear:
            if is_armature:
                detail = ('Bone transforms are exported in armature space, so this object-level '
                          'transform never reaches the .nusktb.')
            else:
                detail = ('Vertices are exported in object space, so this transform is thrown '
                          'away and the mesh lands somewhere else in game.')
            results.append(DoctorResult(
                check_id='object_transforms',
                severity=ERROR,
                message=f'"{obj.name}" has an unapplied transform.',
                detail=detail,
                target_type=TARGET_OBJECT,
                target_name=obj.name,
                fix_id='apply_transform' if can_apply else '',
                fix_label='Apply transform' if can_apply else '',
                fix_is_safe=can_apply,
                payload={'object': obj.name},
            ))
    return results


@check(
    'duplicate_names',
    'Duplicate mesh and material names',
    'Blender .001 suffixes are trimmed on export, which can collide.',
    scopes=(SCOPE_MODEL,),
)
def check_duplicate_names(scene):
    results = []
    if scene.armature is None:
        return results

    # Meshes sharing a trimmed name are grouped into one Smash mesh on purpose,
    # so that is worth saying out loud but is not a problem.
    mesh_groups = {}
    for mesh in scene.meshes:
        mesh_groups.setdefault(_trim(mesh.name), []).append(mesh.name)
    for group_name, names in sorted(mesh_groups.items()):
        if len(names) > 1:
            results.append(DoctorResult(
                check_id='duplicate_names',
                severity=INFO,
                message=f'{len(names)} meshes export as the single group "{group_name}".',
                detail='Smash groups meshes by name, so this is how multi-material meshes are '
                       'meant to look. Members: ' + ', '.join(sorted(names)),
                target_type=TARGET_OBJECT,
                target_name=sorted(names)[0],
            ))

    material_groups = {}
    for _mesh, _index, material in scene.materials:
        if material is None:
            continue
        material_groups.setdefault(_trim(material.name), set()).add(material.name)
    for trimmed, names in sorted(material_groups.items()):
        if len(names) > 1:
            results.append(DoctorResult(
                check_id='duplicate_names',
                severity=WARNING,
                message=f'{len(names)} materials collide on the trimmed name "{trimmed}".',
                detail='Because the names are not unique after trimming, the exporter gives up '
                       'on trimming and ships the .001 suffixes in the .numatb. Rename them: '
                       + ', '.join(sorted(names)),
                target_type=TARGET_MATERIAL,
                target_name='',
                sub_target=sorted(names)[0],
            ))

    texture_names = {}
    for _mesh, _index, material in scene.materials:
        if material is None:
            continue
        sub_matl_data = getattr(material, 'sub_matl_data', None)
        for texture in getattr(sub_matl_data, 'textures', []) or []:
            image = getattr(texture, 'image', None)
            if image is not None:
                texture_names.setdefault(_trim(image.name), set()).add(image.name)
    for trimmed, names in sorted(texture_names.items()):
        if len(names) > 1:
            results.append(DoctorResult(
                check_id='duplicate_names',
                severity=WARNING,
                message=f'{len(names)} textures collide on the trimmed name "{trimmed}".',
                detail='The exporter ships the untrimmed names instead, which will not match the '
                       'nutexb files the game expects. Rename them: ' + ', '.join(sorted(names)),
            ))
    return results


@check(
    'skeleton_bones',
    'Missing or extra skeleton bones',
    'Compare standard bones with the base character; custom armatures may intentionally differ.',
    scopes=(SCOPE_MODEL,),
)
def check_skeleton_bones(scene):
    from ..model.export_model import get_standard_bone_changes

    results = []
    if scene.armature is None:
        return results

    ssp = scene.ssp
    vanilla_nusktb = getattr(ssp, 'vanilla_nusktb', '') if ssp is not None else ''
    if not vanilla_nusktb:
        return [DoctorResult(
            check_id='skeleton_bones',
            severity=INFO,
            message='No vanilla .nusktb selected, so the skeleton was not compared.',
            detail='Character mods should pick one in the Model Exporter so missing and added '
                   'standard bones can be caught before export.',
        )]

    if not os.path.isfile(vanilla_nusktb):
        return [DoctorResult(
            check_id='skeleton_bones',
            severity=ERROR,
            message='The selected vanilla .nusktb is not on disk.',
            detail=vanilla_nusktb,
            target_type=TARGET_PATH,
            target_name=vanilla_nusktb,
            blocking=True,
        )]

    new_bones, missing_bones = get_standard_bone_changes(scene.armature, vanilla_nusktb)

    for bone in sorted(missing_bones):
        results.append(DoctorResult(
            check_id='skeleton_bones',
            severity=WARNING,
            message=f'Standard bone "{bone}" is missing from the armature.',
            detail='Custom armatures may intentionally omit bones from the base character. '
                   'Export is allowed; check any animations or in-game behavior that reference this bone.',
            target_type=TARGET_OBJECT,
            target_name=scene.armature.name,
            blocking=False,
        ))

    if new_bones:
        update_prc = getattr(ssp, 'vanilla_update_prc', '') if ssp is not None else ''
        detail = 'New standard bones need a regenerated update.prc in the motion folder, for '
        detail += 'example fighter/demon/motion/body/c00/update.prc.'
        if not update_prc:
            detail += ' No vanilla update.prc is selected yet.'
        results.append(DoctorResult(
            check_id='skeleton_bones',
            severity=WARNING,
            message=f'{len(new_bones)} standard bones are not in the vanilla skeleton.',
            detail=detail + ' Bones: ' + ', '.join(sorted(new_bones)),
            target_type=TARGET_OBJECT,
            target_name=scene.armature.name,
        ))
    return results


# ---------------------------------------------------------------------------
# Shared checks
# ---------------------------------------------------------------------------


@check(
    'nan_transforms',
    'NaN or infinite transforms',
    'Non-finite numbers anywhere in the export set.',
    scopes=(SCOPE_MODEL, SCOPE_ANIM),
)
def check_nan_transforms(scene):
    results = []

    objects = list(scene.meshes)
    if scene.armature is not None:
        objects.append(scene.armature)
    if scene.camera is not None:
        objects.append(scene.camera)

    for obj in objects:
        if not _matrix_is_finite(obj.matrix_world):
            results.append(DoctorResult(
                check_id='nan_transforms',
                severity=ERROR,
                message=f'"{obj.name}" has a non-finite object transform.',
                detail='NaN or infinity in a matrix propagates into every value derived from it. '
                       'Reset the transform before exporting.',
                target_type=TARGET_OBJECT,
                target_name=obj.name,
                blocking=True,
            ))

    for mesh in scene.meshes:
        bad = 0
        for vertex in mesh.data.vertices:
            if not _is_finite(vertex.co):
                bad += 1
        if bad:
            results.append(DoctorResult(
                check_id='nan_transforms',
                severity=ERROR,
                message=f'"{mesh.name}" has {bad} vertices at non-finite positions.',
                detail='These write NaN into the .numshb, which crashes or corrupts the model in '
                       'game. Delete or move them.',
                target_type=TARGET_OBJECT,
                target_name=mesh.name,
                blocking=True,
            ))

    if scene.armature is not None:
        for bone in scene.armature.data.bones:
            if not _matrix_is_finite(bone.matrix_local):
                results.append(DoctorResult(
                    check_id='nan_transforms',
                    severity=ERROR,
                    message=f'Bone "{bone.name}" has a non-finite rest transform.',
                    detail='The .nusktb cannot represent this. Fix the bone in Edit Mode.',
                    target_type=TARGET_BONE,
                    target_name=scene.armature.name,
                    sub_target=bone.name,
                    blocking=True,
                ))
        for pose_bone in scene.armature.pose.bones:
            if not _matrix_is_finite(pose_bone.matrix_basis):
                results.append(DoctorResult(
                    check_id='nan_transforms',
                    severity=ERROR,
                    message=f'Bone "{pose_bone.name}" has a non-finite pose transform.',
                    detail='Usually a zero-length constraint target or a divide by zero in a '
                           'driver. Clear the pose transform and re-key it.',
                    target_type=TARGET_BONE,
                    target_name=scene.armature.name,
                    sub_target=pose_bone.name,
                    blocking=True,
                ))

    from ..anim.fcurve_compat import get_all_action_fcurves

    for owner, action in scene.actions:
        yield action.name
        bad_curves = []
        for fcurve in get_all_action_fcurves(action):
            points = fcurve.keyframe_points
            if not points:
                continue
            coords = np.empty(len(points) * 2, dtype=np.float32)
            points.foreach_get('co', coords)
            if not np.isfinite(coords).all():
                bad_curves.append(f'{fcurve.data_path}[{fcurve.array_index}]')
        if bad_curves:
            results.append(DoctorResult(
                check_id='nan_transforms',
                severity=ERROR,
                message=f'"{action.name}" has non-finite keyframes.',
                detail=f'{len(bad_curves)} curves affected, first: {bad_curves[0]}.',
                target_type=TARGET_ACTION,
                target_name=owner.name,
                sub_target=action.name,
                blocking=True,
            ))
    yield from results


@check(
    'bone_scale_compensation',
    'Bone scale compensation hazards',
    'Blender inheritance settings that Smash has no way to represent.',
    scopes=(SCOPE_MODEL, SCOPE_ANIM),
)
def check_bone_scale_compensation(scene):
    results = []
    if scene.armature is None:
        return results

    from ..rig.rig_export import export_bone_names
    export_names = (set(export_bone_names(scene.armature))
                    if scene.scopes == (SCOPE_ANIM,) else None)
    for bone in scene.armature.data.bones:
        # Rig mechanisms are evaluated by the bake, not written as animation tracks.
        if export_names is not None and bone.name not in export_names:
            continue
        inherit_scale = getattr(bone, 'inherit_scale', 'FULL')
        if inherit_scale != 'FULL':
            results.append(DoctorResult(
                check_id='bone_scale_compensation',
                severity=WARNING,
                message=f'Bone "{bone.name}" uses inherit scale "{inherit_scale}".',
                detail='Smash has one per-track compensate-scale flag, not per-bone inheritance '
                       'modes, so this bone poses differently in game than in Blender. Set it '
                       'back to Full and use the exporter Compensate Scale flag instead.',
                target_type=TARGET_BONE,
                target_name=scene.armature.name,
                sub_target=bone.name,
                fix_id='reset_inherit_scale',
                fix_label='Set inherit scale to Full',
                fix_is_safe=True,
                payload={'armature': scene.armature.name, 'bone': bone.name},
            ))
        if not getattr(bone, 'use_inherit_rotation', True):
            results.append(DoctorResult(
                check_id='bone_scale_compensation',
                severity=WARNING,
                message=f'Bone "{bone.name}" does not inherit rotation.',
                detail='Smash skeletons always inherit rotation, so the exported pose will not '
                       'match what Blender shows.',
                target_type=TARGET_BONE,
                target_name=scene.armature.name,
                sub_target=bone.name,
                fix_id='reset_inherit_rotation',
                fix_label='Re-enable inherit rotation',
                fix_is_safe=True,
                payload={'armature': scene.armature.name, 'bone': bone.name},
            ))

    # A scaled parent under an animated child is the case compensate scale exists
    # for, so say so once rather than per bone.
    scaled_parents = set()
    for pose_bone in scene.armature.pose.bones:
        if not pose_bone.children:
            continue
        if any(abs(axis - 1.0) > 1e-4 for axis in pose_bone.scale):
            scaled_parents.add(pose_bone.name)
    if scaled_parents:
        results.append(DoctorResult(
            check_id='bone_scale_compensation',
            severity=INFO,
            message=f'{len(scaled_parents)} posed bones scale their children.',
            detail='If the children should keep their size, turn on Compensate Scale in the '
                   'Animation Exporter. Bones: ' + ', '.join(sorted(scaled_parents)),
            target_type=TARGET_OBJECT,
            target_name=scene.armature.name,
        ))
    return results


@check(
    'export_paths',
    'Export paths that do not exist',
    'Remembered files and folders that have since moved or been deleted.',
    scopes=(SCOPE_MODEL, SCOPE_ANIM),
)
def check_export_paths(scene):
    results = []
    ssp = scene.ssp
    if ssp is None:
        return results

    # Remembered browser folders are informational, not export hazards.
    # The optional raw animation folder is inferred even when it never existed,
    # so it does not belong in missing-path diagnostics.
    # (property, kind, label, blocking)
    watched = (
        ('vanilla_nusktb', 'FILE', 'Vanilla .nusktb', True),
        ('vanilla_update_prc', 'FILE', 'Vanilla update.prc', True),
        ('vanilla_flip_prc', 'FILE', 'Base flip.prc', True),
        ('model_import_folder_path', 'DIR', 'Model import folder', False),
        ('last_model_folder', 'DIR', 'Last model folder', False),
        ('animation_import_folder_path', 'DIR', 'Animation import folder', False),
        ('last_anim_import_dir', 'DIR', 'Last animation import folder', False),
        ('last_anim_export_dir', 'DIR', 'Last animation export folder', False),
        ('last_swing_directory', 'DIR', 'Last swing folder', False),
        ('last_stage_light_dir', 'DIR', 'Last stage lighting folder', False),
        ('last_stage_shpc_dir', 'DIR', 'Last ambient SH folder', False),
    )

    for prop_name, kind, label, blocking in watched:
        # Skeleton/PRC inputs belong only to model export, even when its
        # armature picker still contains a remembered object.
        if blocking and SCOPE_MODEL not in scene.scopes:
            continue
        raw = getattr(ssp, prop_name, '')
        if not raw:
            continue
        path = bpy.path.abspath(raw)
        exists = os.path.isfile(path) if kind == 'FILE' else os.path.isdir(path)
        if exists:
            continue
        path_label = f'{label} file' if kind == 'FILE' else label
        results.append(DoctorResult(
            check_id='export_paths',
            severity=ERROR if blocking else INFO,
            message=f'{path_label} does not exist.',
            detail=path,
            target_type=TARGET_PATH,
            target_name=path,
            blocking=blocking,
            fix_id='clear_path',
            fix_label=f'Clear "{label}"',
            fix_is_safe=not blocking,
            payload={'property': prop_name},
        ))
    return results


# ---------------------------------------------------------------------------
# Animation checks
# ---------------------------------------------------------------------------


@check(
    'unbaked_bl_controls',
    'Animated BL_* controls that are not baked',
    'Rig control bones are skipped on export, so their animation has to be baked first.',
    scopes=(SCOPE_ANIM,),
)
def check_unbaked_bl_controls(scene):
    from ..anim.fcurve_compat import get_all_action_fcurves
    from ..rig.create_animation_rig import _ik_limb_kind

    results = []
    if scene.armature is None:
        return

    pose_bone_names = {bone.name for bone in scene.armature.pose.bones}

    for owner, action in scene.actions:
        yield action.name
        if owner.type != 'ARMATURE':
            continue
        animated_controls = set()
        animated_exported = set()
        for fcurve in get_all_action_fcurves(action):
            match = _POSE_BONE_PATH.match(fcurve.data_path or '')
            if match is None:
                continue
            bone_name = match.group(1)
            if bone_name not in pose_bone_names:
                continue
            # IK is diagnosed separately by armature.ik_bones. Solver tracks
            # are neither animation-rig controls nor exported FK animation.
            if bone_name.startswith('BL_SUB_IK_') or _ik_limb_kind(bone_name) is not None:
                continue
            if bone_name.startswith(BL_CONTROL_PREFIX):
                animated_controls.add(bone_name)
            else:
                animated_exported.add(bone_name)

        if not animated_controls:
            continue

        listed = ', '.join(sorted(animated_controls)[:6])
        if len(animated_controls) > 6:
            listed += f', and {len(animated_controls) - 6} more'

        if not animated_exported:
            results.append(DoctorResult(
                check_id='unbaked_bl_controls',
                severity=ERROR,
                message=f'"{action.name}" only animates rig controls.',
                detail='Every keyed bone starts with BL_, and the exporter skips those, so this '
                       f'animation exports as a static pose. Bake the rig first. Controls: {listed}',
                target_type=TARGET_ACTION,
                target_name=owner.name,
                sub_target=action.name,
                fix_id='bake_animation_rig',
                fix_label='Bake and remove rig...',
                fix_is_safe=False,
                payload={'armature': owner.name, 'action': action.name},
            ))
        else:
            results.append(DoctorResult(
                check_id='unbaked_bl_controls',
                severity=WARNING,
                message=f'"{action.name}" animates {len(animated_controls)} rig controls.',
                detail='BL_ bones are skipped on export, so anything they drive that has not been '
                       f'baked onto Smash bones is lost. Controls: {listed}',
                target_type=TARGET_ACTION,
                target_name=owner.name,
                sub_target=action.name,
                fix_id='bake_animation_rig',
                fix_label='Bake and remove rig...',
                fix_is_safe=False,
                payload={'armature': owner.name, 'action': action.name},
            ))
    yield from results


@check(
    'center_bone_keys',
    'Animations that move LegC or ClavicleC',
    'Moving these bones breaks how the game mirrors a fighter through flip.prc.',
    scopes=(SCOPE_ANIM,),
)
def check_center_bone_keys(scene):
    from ..anim.tools.clear_center_bones import displaced_center_bones

    results = []
    for owner, action in scene.actions:
        yield action.name
        if owner.type != 'ARMATURE':
            continue
        names = displaced_center_bones(owner, action)
        if not names:
            continue
        results.append(DoctorResult(
            check_id='center_bone_keys',
            severity=WARNING,
            message=f'"{action.name}" has keyframes that move {" and ".join(names)}.',
            detail='These bones should stay at rest: moving them breaks how flip.prc mirrors the '
                   'fighter. The fix removes their keys and re-keys their child bones so the pose '
                   'stays the same. Export again afterwards.',
            target_type=TARGET_ACTION,
            target_name=owner.name,
            sub_target=action.name,
            fix_id='clear_center_bones',
            fix_label='Remove Keyframes from "C" Bones',
            # Re-keys the children on every frame, so it is never run unattended.
            fix_is_safe=False,
            payload={'armature': owner.name, 'action': action.name},
        ))
    yield from results


@check(
    'action_slots',
    'Invalid action slots',
    'Layered actions must carry a slot matching the ID they animate.',
    scopes=(SCOPE_ANIM,),
)
def check_action_slots(scene):
    from ..core.blender_compat import id_type_for_id_data, slot_display_name, slot_id_type, uses_legacy_action_fcurves
    from ..anim.fcurve_compat import get_all_action_fcurves

    results = []

    for owner, action in scene.actions:
        yield action.name
        if uses_legacy_action_fcurves(action):
            continue

        expected_type = id_type_for_id_data(owner)
        slots = list(getattr(action, 'slots', []) or [])

        if not slots:
            results.append(DoctorResult(
                check_id='action_slots',
                severity=ERROR,
                message=f'"{action.name}" has no action slot.',
                detail='A layered action with no slot animates nothing, so it exports as a static '
                       'pose. Re-assigning the action rebuilds the slot.',
                target_type=TARGET_ACTION,
                target_name=owner.name,
                sub_target=action.name,
                blocking=True,
                fix_id='repair_action_slot',
                fix_label='Rebuild action slot',
                fix_is_safe=True,
                payload={'owner': owner.name, 'action': action.name},
            ))
            continue

        if not any(slot_id_type(slot) == expected_type for slot in slots):
            found = ', '.join(sorted({str(slot_id_type(slot)) for slot in slots}))
            results.append(DoctorResult(
                check_id='action_slots',
                severity=ERROR,
                message=f'"{action.name}" has no {expected_type} slot.',
                detail=f'It carries {found} slots, but "{owner.name}" needs {expected_type}. '
                       'Blender will not bind the action, so nothing exports.',
                target_type=TARGET_ACTION,
                target_name=owner.name,
                sub_target=action.name,
                blocking=True,
                fix_id='repair_action_slot',
                fix_label='Rebuild action slot',
                fix_is_safe=True,
                payload={'owner': owner.name, 'action': action.name},
            ))
            continue

        anim = getattr(owner, 'animation_data', None)
        if anim is not None and anim.action == action:
            assigned = getattr(anim, 'action_slot', None)
            if assigned is None and get_all_action_fcurves(action):
                results.append(DoctorResult(
                    check_id='action_slots',
                    severity=ERROR,
                    message=f'"{owner.name}" has "{action.name}" assigned with no slot bound.',
                    detail='The curves exist but nothing evaluates them, so the export samples '
                           'the rest pose.',
                    target_type=TARGET_ACTION,
                    target_name=owner.name,
                    sub_target=action.name,
                    blocking=True,
                    fix_id='repair_action_slot',
                    fix_label='Bind the action slot',
                    fix_is_safe=True,
                    payload={'owner': owner.name, 'action': action.name},
                ))
            elif assigned is not None and slot_display_name(assigned) != owner.name:
                results.append(DoctorResult(
                    check_id='action_slots',
                    severity=WARNING,
                    message=f'"{action.name}" is bound to the slot "{slot_display_name(assigned)}".',
                    detail=f'The add-on names slots after the ID they drive, so "{owner.name}" is '
                           'expected here. Switching actions may bind the wrong curves.',
                    target_type=TARGET_ACTION,
                    target_name=owner.name,
                    sub_target=action.name,
                    fix_id='repair_action_slot',
                    fix_label='Rebind to this object',
                    fix_is_safe=True,
                    payload={'owner': owner.name, 'action': action.name},
                ))
    yield from results


@check(
    'camera_framing',
    'Camera framing settings',
    'Smash Ultimate cameras are 16:9 perspective cameras without lens shift.',
    scopes=(SCOPE_ANIM,),
)
def check_camera_framing(scene):
    camera = scene.camera
    if camera is None:
        return []
    results = []
    cam_data = camera.data
    editable = cam_data.is_editable

    if cam_data.type != 'PERSP':
        results.append(DoctorResult(
            check_id='camera_framing',
            severity=WARNING,
            blocking=False,
            message=f'Camera "{camera.name}" uses {cam_data.type.title()} projection, not Perspective.',
            detail='Smash Ultimate camera animations only support perspective FieldOfView tracks. '
                   'Non-perspective cameras will not match in-game framing.'
                   + ('' if editable else ' Make the camera data local before changing its projection.'),
            target_type=TARGET_OBJECT,
            target_name=camera.name,
            fix_id='set_camera_perspective' if editable else '',
            fix_label='Set to Perspective' if editable else '',
            fix_is_safe=False,
            payload={'object': camera.name},
        ))

    render = scene.scene.render
    if render.resolution_y > 0 and render.pixel_aspect_y > 0:
        aspect = (render.resolution_x * render.pixel_aspect_x) / (render.resolution_y * render.pixel_aspect_y)
        if abs(aspect - (16.0 / 9.0)) > 0.01:
            results.append(DoctorResult(
                check_id='camera_framing',
                severity=WARNING,
                blocking=False,
                message=f'Scene render aspect ratio is {render.resolution_x}x{render.resolution_y} '
                        f'({aspect:.2f}:1), not 16:9.',
                detail='Smash Ultimate renders in 16:9. A different render aspect ratio changes horizontal '
                       'framing in Blender and affects the exported vertical FOV when sensor fit is Auto '
                       'or Horizontal.',
                target_type=TARGET_OBJECT,
                target_name=camera.name,
                fix_id='set_scene_aspect_16_9',
                fix_label='Set render resolution to 1920x1080 (16:9)',
                fix_is_safe=False,
                payload={'object': camera.name},
            ))

    if abs(cam_data.shift_x) > 1e-5 or abs(cam_data.shift_y) > 1e-5:
        results.append(DoctorResult(
            check_id='camera_framing',
            severity=WARNING,
            blocking=False,
            message=f'Camera "{camera.name}" has a non-zero lens shift '
                    f'({cam_data.shift_x:g}, {cam_data.shift_y:g}).',
            detail='Smash Ultimate .nuanmb camera animations do not store lens shift, so shifted framing '
                   'will not match in game.'
                   + ('' if editable else ' Make the camera data local before resetting shift.'),
            target_type=TARGET_OBJECT,
            target_name=camera.name,
            fix_id='reset_camera_shift' if editable else '',
            fix_label='Reset lens shift to 0' if editable else '',
            fix_is_safe=False,
            payload={'object': camera.name},
        ))

    return results


@check(
    'camera_node_names',
    'Camera node names',
    'Camera anims are written with fixed node names that the scene should match.',
    scopes=(SCOPE_ANIM,),
)
def check_camera_node_names(scene):
    results = []
    camera = scene.camera
    if camera is None:
        return results

    if _trim(camera.name) != CAMERA_NODE_NAME:
        results.append(DoctorResult(
            check_id='camera_node_names',
            severity=WARNING,
            message=f'Camera "{camera.name}" is not named "{CAMERA_NODE_NAME}".',
            detail='The exporter always writes the Transform node as "gya_camera", so a camera '
                   'named anything else will not round-trip and is easy to mix up with a stage '
                   'camera that needs a different node.',
            target_type=TARGET_OBJECT,
            target_name=camera.name,
            fix_id='rename_camera_object',
            fix_label=f'Rename to "{CAMERA_NODE_NAME}"',
            fix_is_safe=True,
            payload={'object': camera.name},
        ))

    if _trim(camera.data.name) != CAMERA_SHAPE_NODE_NAME:
        results.append(DoctorResult(
            check_id='camera_node_names',
            severity=WARNING,
            message=f'Camera data "{camera.data.name}" is not named "{CAMERA_SHAPE_NODE_NAME}".',
            detail='FieldOfView, NearClip and FarClip are written under the "gya_cameraShape" '
                   'node. Matching the data name keeps Blender and the .nuanmb readable together.',
            target_type=TARGET_OBJECT,
            target_name=camera.name,
            fix_id='rename_camera_data',
            fix_label=f'Rename to "{CAMERA_SHAPE_NODE_NAME}"',
            fix_is_safe=True,
            payload={'object': camera.name},
        ))
    return results


@check(
    'action_frame_range',
    'Action frame ranges that omit keys',
    'Export samples the scene frame range, so keys outside it never ship.',
    scopes=(SCOPE_ANIM,),
)
def check_action_frame_range(scene):
    results = []
    frame_start = scene.scene.frame_start
    frame_end = scene.scene.frame_end

    for owner, action in scene.actions:
        yield action.name
        frames = _action_key_frames(action)
        if not frames:
            results.append(DoctorResult(
                check_id='action_frame_range',
                severity=WARNING,
                message=f'"{action.name}" has no keyframes.',
                detail='Exporting it produces a single static pose.',
                target_type=TARGET_ACTION,
                target_name=owner.name,
                sub_target=action.name,
            ))
            continue

        first = min(frames)
        last = max(frames)
        if first < frame_start or last > frame_end:
            results.append(DoctorResult(
                check_id='action_frame_range',
                severity=WARNING,
                message=f'"{action.name}" has keys outside the scene range.',
                detail=f'Keys run {first:g} to {last:g} but the scene range is '
                       f'{frame_start} to {frame_end}, so the export samples only part of it.',
                target_type=TARGET_ACTION,
                target_name=owner.name,
                sub_target=action.name,
                fix_id='fit_scene_frame_range',
                fix_label='Fit scene range to this action',
                fix_is_safe=True,
                payload={
                    'action': action.name,
                    'first': int(math.floor(first)),
                    'last': int(math.ceil(last)),
                },
            ))
    yield from results


def _image_has_no_data(image) -> bool:
    """True for images the texture exporter skips or fails to save: not packed, and no file behind them."""
    if image.packed_file is not None or image.source != 'FILE':
        return False
    return not image.filepath or not os.path.isfile(bpy.path.abspath(image.filepath, library=image.library))


def _expected_colorspace(slot_names) -> str | None:
    """sRGB for color maps, Non-Color for data maps, None when unknown or used both ways."""
    from ..model.material.create_blender_materials_from_matl import NON_COLOR_TEXTURE_SLOTS

    data = bool(slot_names & NON_COLOR_TEXTURE_SLOTS)
    color = bool(slot_names & COLOR_TEXTURE_SLOTS)
    if data and not color:
        return 'Non-Color'
    if color and not data:
        return 'sRGB'
    return None


@check(
    'textures',
    'Textures',
    'Images the model export writes as .nutexb files.',
    scopes=(SCOPE_MODEL,),
)
def check_textures(scene):
    from ..model.material.texture.export_nutexb import texture_slots
    from ..model.material.texture.nutexb_image import (LAYERS_KEY, encode_format, source_path,
                                                       unchanged_source_nutexb)

    materials = {material for _mesh, _index, material in scene.materials if material is not None}
    if not materials:
        return []
    mesh_for_material = {}
    for mesh, _index, material in scene.materials:
        if material is not None:
            mesh_for_material.setdefault(material.name, mesh.name)

    slots, _defaults = texture_slots(materials)
    results = []
    copied = encoded = 0
    for image in sorted(slots, key=lambda image: image.name):
        material = slots[image][0][0]
        target = dict(target_type=TARGET_MATERIAL, target_name=mesh_for_material.get(material.name, ''),
                      sub_target=material.name)
        # A copied .nutexb keeps its own size and format, so none of this applies to it.
        if unchanged_source_nutexb(image) is not None:
            copied += 1
            continue

        if _image_has_no_data(image):
            results.append(DoctorResult(
                check_id='textures',
                severity=ERROR,
                message=f'"{image.name}" has no pixel data.',
                detail='It is not packed and has no file on disk, so the export skips it and '
                       f'"{material.name}" points at a texture that is never written. '
                       'Reload or replace the image.',
                **target,
            ))
            continue
        encoded += 1

        if image.get(LAYERS_KEY, 1) != 1:
            source = source_path(image)
            results.append(DoctorResult(
                check_id='textures',
                severity=ERROR,
                message=f'"{image.name}" is an edited cubemap, which would export as a flat texture.',
                detail='Blender only sees a cubemap as a strip of its six faces, so re-encoding '
                       'writes a single 2D image the game cannot use as a cubemap. Reloading the '
                       'original .nutexb discards the edits and copies it through again.',
                fix_id='reload_source_nutexb' if source is not None and source.is_file() else '',
                fix_label='Reload original .nutexb',
                payload={'image': image.name},
                **target,
            ))
            continue

        width, height = image.size
        format_name, _mipmaps = encode_format(image)
        # Block-compressed (BC) formats work on 4x4 blocks; uncompressed ones take any size.
        if format_name.startswith('BC') and (width % 4 or height % 4):
            new_width, new_height = -(-width // 4) * 4, -(-height // 4) * 4
            results.append(DoctorResult(
                check_id='textures',
                severity=WARNING,
                message=f'"{image.name}" is {width}x{height}, which is not a multiple of 4.',
                detail=f'It exports as {format_name}, which compresses 4x4 blocks, so the edge blocks '
                       'are padded. Vanilla textures are block-aligned; resizing keeps it that way '
                       'but resamples the image.',
                fix_id='resize_texture',
                fix_label=f'Resize to {new_width}x{new_height}',
                payload={'image': image.name, 'width': new_width, 'height': new_height},
                **target,
            ))

        expected = _expected_colorspace({name for _material, name in slots[image]})
        current = image.colorspace_settings.name
        if current not in EXPORT_COLORSPACES:
            wanted = expected or 'Non-Color'
            results.append(DoctorResult(
                check_id='textures',
                severity=WARNING,
                message=f'"{image.name}" uses the color space "{current}", which exports as linear (Unorm).',
                detail='Only sRGB and Non-Color have their own formats. Setting the color space '
                       'says which one you mean.',
                fix_id='set_texture_colorspace',
                fix_label=f'Set to {wanted}',
                # Non-Color is what the export writes anyway, so only the display changes.
                fix_is_safe=wanted == 'Non-Color',
                payload={'image': image.name, 'colorspace': wanted},
                **target,
            ))
        elif expected is not None and current != expected:
            if expected == 'Non-Color':
                message = f'"{image.name}" is a normal or PRM map set to sRGB.'
                detail = ('These maps hold data, not color. As sRGB they are encoded in an sRGB format, '
                          'which shifts every value in game.')
            else:
                message = f'"{image.name}" is a color map set to Non-Color.'
                detail = 'It would be encoded in a linear (Unorm) format and look washed out in game.'
            results.append(DoctorResult(
                check_id='textures',
                severity=WARNING,
                message=message,
                detail=detail,
                fix_id='set_texture_colorspace',
                fix_label=f'Set to {expected}',
                # Data maps are always Non-Color; a color map might be deliberate.
                fix_is_safe=expected == 'Non-Color',
                payload={'image': image.name, 'colorspace': expected},
                **target,
            ))

    if copied or encoded:
        results.append(DoctorResult(
            check_id='textures',
            severity=INFO,
            message=f'Textures: {copied} copied through unchanged, {encoded} re-encoded.',
            detail='Images opened or imported from a .nutexb are copied as-is while untouched, '
                   'keeping their compression and mipmaps. The rest are compressed again, '
                   'in their original format when known, which is slower and loses a little quality each time.',
        ))
    return results


# ---------------------------------------------------------------------------
# Fixes
# ---------------------------------------------------------------------------


def _object_from(result, key='object'):
    name = result.payload.get(key, result.target_name)
    obj = bpy.data.objects.get(name)
    if obj is None:
        raise LookupError(f'"{name}" is no longer in the file.')
    return obj


class _FixReporter:
    """Stand in for the Operator the material tools report through."""

    def __init__(self):
        self.messages = []

    def report(self, _level, message):
        self.messages.append(message)


def _layered_owners(scene):
    """(object, id_data) pairs whose exported animation comes from an NLA stack."""
    from ..anim.layers import anim_layers_compat as layers
    owners = []
    for obj in (scene.armature, scene.camera):
        if obj is None:
            continue
        for id_data in (obj, getattr(obj, 'data', None)):
            if id_data is not None and layers.needs_stack_eval(id_data):
                owners.append((obj, id_data))
    return owners


def _contributing_tracks(id_data):
    anim = id_data.animation_data
    tracks = [t for t in anim.nla_tracks if len(t.strips)]
    solo = any(t.is_solo for t in tracks)
    return [t for t in tracks if (t.is_solo if solo else not t.mute) and not t.strips[0].mute]


@check(
    'anim_layers_combined',
    'Layered animations are combined on export',
    'Every unmuted NLA / Animation Layers layer is baked into the exported file.',
    scopes=(SCOPE_ANIM,),
)
def check_anim_layers_combined(scene):
    results = []
    for obj, id_data in _layered_owners(scene):
        names = [t.name for t in _contributing_tracks(id_data)]
        what = 'material/visibility' if id_data is not obj and obj.type == 'ARMATURE' else (
            'lens' if id_data is not obj else 'animation')
        results.append(DoctorResult(
            check_id='anim_layers_combined',
            severity=INFO,
            message=f'"{obj.name}" {what} layers will be combined: {", ".join(names) or "none"}.',
            detail='Export evaluates the whole stack, so muted layers are left out and the rest are baked together.',
            target_type=TARGET_OBJECT,
            target_name=obj.name,
        ))
    return results


@check(
    'anim_layer_range',
    'Layers that do not cover the export range',
    'A layer shorter than the exported frames stops (or freezes) partway through.',
    scopes=(SCOPE_ANIM,),
)
def check_anim_layer_range(scene):
    results = []
    first, last = scene.scene.frame_start, scene.scene.frame_end
    for obj, id_data in _layered_owners(scene):
        for track in _contributing_tracks(id_data):
            strip = track.strips[0]
            holds_before = strip.extrapolation == 'HOLD'
            holds_after = strip.extrapolation in {'HOLD', 'HOLD_FORWARD'}
            problems = []
            if strip.frame_end < last:
                end = round(strip.frame_end, 2)
                problems.append(f'ends at frame {end:g}' + (' and holds its last pose after that'
                                                            if holds_after else f' and stops contributing after frame {end:g}'))
            if strip.frame_start > first:
                start = round(strip.frame_start, 2)
                problems.append(f'starts at frame {start:g}' + (' and holds its first pose before that'
                                                               if holds_before else f' and does not contribute before frame {start:g}'))
            if problems:
                results.append(DoctorResult(
                    check_id='anim_layer_range',
                    severity=WARNING,
                    message=f'Layer "{track.name}" on "{obj.name}" {"; ".join(problems)} '
                            f'(export range {first}-{last}).',
                    detail='Extend the layer or its frame range if it should cover the whole export.',
                    target_type=TARGET_OBJECT,
                    target_name=obj.name,
                ))
    return results


@check(
    'anim_data_layers_sync',
    'Data layers out of sync with Animation Layers',
    "Material/visibility (or camera lens) layers must mirror the object's Animation Layers.",
    scopes=(SCOPE_ANIM,),
)
def check_anim_data_layers_sync(scene):
    from ..anim.layers import data_layers
    results = []
    for obj in (scene.armature, scene.camera):
        if obj is None:
            continue
        reasons = data_layers.out_of_sync_reasons(obj)
        if reasons:
            results.append(DoctorResult(
                check_id='anim_data_layers_sync',
                severity=WARNING,
                message=f'"{obj.name}" data layers are out of sync: {"; ".join(reasons)}.',
                detail='Syncing mirrors the Animation Layers list onto the data layers again.',
                target_type=TARGET_OBJECT,
                target_name=obj.name,
                fix_id='sync_data_layers',
                fix_label='Sync Data Layers',
                fix_is_safe=True,
            ))
    return results


@fixer('convert_blender_material')
def fix_convert_blender_material(context, result):
    """Give a plain Blender material the Smash shader the exporter needs.

    This is the diffuse-only conversion, not the PRM-baking one: a preflight
    fix must not start a Cycles bake behind the user's back.
    """
    from ..model.material.convert_blender_material_original import (
        convert_blender_material_original,
        rename_mesh_attributes_of_meshes_using_material,
    )

    name = result.payload.get('material', result.sub_target)
    material = bpy.data.materials.get(name)
    if material is None:
        return False, f'"{name}" is no longer in the file.'
    sub_matl_data = getattr(material, 'sub_matl_data', None)
    if getattr(sub_matl_data, 'shader_label', ''):
        return True, f'"{material.name}" already has a Smash shader label.'

    reporter = _FixReporter()
    # The exporter rejects Blender's own attribute names, so rename first.
    rename_mesh_attributes_of_meshes_using_material(reporter, material)
    convert_blender_material_original(reporter, material)

    sub_matl_data = getattr(material, 'sub_matl_data', None)
    label = getattr(sub_matl_data, 'shader_label', '')
    if not label:
        detail = reporter.messages[0] if reporter.messages else 'no shader label was assigned.'
        return False, f'Could not convert "{material.name}": {detail}'
    suffix = f' ({reporter.messages[0]})' if reporter.messages else ''
    return True, f'Converted "{material.name}" to the Smash shader {label}.{suffix}'


@fixer('add_uv_map')
def fix_add_uv_map(context, result):
    mesh_object = _object_from(result)
    name = result.payload['attribute']
    if name in mesh_object.data.uv_layers:
        return True, f'"{name}" already exists on "{mesh_object.name}".'
    mesh_object.data.uv_layers.new(name=name, do_init=True)
    return True, f'Added the UV map "{name}" to "{mesh_object.name}".'


@fixer('add_color_set')
def fix_add_color_set(context, result):
    mesh_object = _object_from(result)
    name = result.payload['attribute']
    neutral = NEUTRAL_COLOR_SETS.get(name)
    if neutral is None:
        return False, f'No neutral value is documented for "{name}".'
    mesh = mesh_object.data
    if name in mesh.color_attributes:
        return True, f'"{name}" already exists on "{mesh_object.name}".'
    attribute = mesh.color_attributes.new(name=name, type='FLOAT_COLOR', domain='CORNER')
    for datum in attribute.data:
        datum.color = neutral
    return True, f'Added a neutral "{name}" to "{mesh_object.name}".'


def _deform_indices_for_fix(result, mesh_object):
    """Resolve the export armature the same way the check did.

    The mesh may not have an Armature modifier yet (that is its own fix), so
    the payload's armature name comes first and find_armature() is a fallback.
    """
    armature = bpy.data.objects.get(result.payload.get('armature', ''))
    if armature is None:
        armature = mesh_object.find_armature()
    if armature is None and mesh_object.parent is not None and mesh_object.parent.type == 'ARMATURE':
        armature = mesh_object.parent
    bones = armature.data.bones if armature is not None else {}
    return {group.index for group in mesh_object.vertex_groups if group.name in bones}


@fixer('limit_weights')
def fix_limit_weights(context, result):
    """Keep the four heaviest deform influences per vertex and renormalize."""
    mesh_object = _object_from(result)
    deform_indices = _deform_indices_for_fix(result, mesh_object)
    if not deform_indices:
        return False, f'"{mesh_object.name}" has no vertex groups matching armature bones.'

    trimmed = 0
    to_remove = {}
    for vertex in mesh_object.data.vertices:
        influences = [group for group in vertex.groups if group.group in deform_indices]
        if len(influences) <= 4:
            continue
        influences.sort(key=lambda group: group.weight, reverse=True)
        keep = influences[:4]
        total = sum(group.weight for group in keep)
        if total > 0.0:
            for group in keep:
                group.weight = group.weight / total
        for group in influences[4:]:
            to_remove.setdefault(group.group, []).append(vertex.index)
        trimmed += 1

    for group_index, vertex_indices in to_remove.items():
        mesh_object.vertex_groups[group_index].remove(vertex_indices)

    return True, f'Limited {trimmed} vertices on "{mesh_object.name}" to 4 weights.'


@fixer('normalize_weights')
def fix_normalize_weights(context, result):
    mesh_object = _object_from(result)
    deform_indices = _deform_indices_for_fix(result, mesh_object)
    if not deform_indices:
        return False, f'"{mesh_object.name}" has no vertex groups matching armature bones.'

    normalized = 0
    for vertex in mesh_object.data.vertices:
        influences = [group for group in vertex.groups if group.group in deform_indices]
        total = sum(group.weight for group in influences)
        if not influences or total <= 0.0 or abs(total - 1.0) <= 1e-4:
            continue
        for group in influences:
            group.weight = group.weight / total
        normalized += 1
    return True, f'Normalized {normalized} vertices on "{mesh_object.name}".'


@fixer('apply_transform')
def fix_apply_transform(context, result):
    mesh_object = _object_from(result)
    if mesh_object.data.users != 1:
        return False, f'"{mesh_object.name}" shares its mesh data, so applying would move others.'
    if mesh_object.data.shape_keys is not None:
        return False, f'"{mesh_object.name}" has shape keys, which Blender cannot transform-apply.'

    previous_active = context.view_layer.objects.active
    previous_selection = [obj for obj in context.view_layer.objects if obj.select_get()]
    previous_mode = context.mode

    try:
        if previous_mode != 'OBJECT':
            bpy.ops.object.mode_set(mode='OBJECT')
        for obj in context.view_layer.objects:
            obj.select_set(False)
        mesh_object.select_set(True)
        context.view_layer.objects.active = mesh_object
        bpy.ops.object.transform_apply(location=True, rotation=True, scale=True)
    finally:
        for obj in context.view_layer.objects:
            obj.select_set(False)
        for obj in previous_selection:
            try:
                obj.select_set(True)
            except RuntimeError:
                pass
        if previous_active is not None:
            context.view_layer.objects.active = previous_active

    return True, f'Applied the transform on "{mesh_object.name}".'


@fixer('remove_extra_armature_modifiers')
def fix_remove_extra_armature_modifiers(context, result):
    mesh_object = _object_from(result)
    armature = bpy.data.objects.get(result.payload.get('armature', ''))
    modifiers = [modifier for modifier in mesh_object.modifiers if modifier.type == 'ARMATURE']
    if len(modifiers) <= 1:
        return True, f'"{mesh_object.name}" already has at most one Armature modifier.'

    keep = next((m for m in modifiers if m.object is armature), modifiers[0])
    removed = 0
    for modifier in modifiers:
        if modifier is keep:
            continue
        mesh_object.modifiers.remove(modifier)
        removed += 1
    return True, f'Removed {removed} extra Armature modifiers from "{mesh_object.name}".'


@fixer('retarget_armature_modifier')
def fix_retarget_armature_modifier(context, result):
    mesh_object = _object_from(result)
    armature = bpy.data.objects.get(result.payload.get('armature', ''))
    if armature is None:
        return False, 'The export armature is no longer in the file.'
    modifier = mesh_object.modifiers.get(result.payload.get('modifier', ''))
    if modifier is None:
        return False, 'That modifier no longer exists.'
    modifier.object = armature
    return True, f'"{modifier.name}" on "{mesh_object.name}" now uses "{armature.name}".'


@fixer('add_armature_modifier')
def fix_add_armature_modifier(context, result):
    mesh_object = _object_from(result)
    armature = bpy.data.objects.get(result.payload.get('armature', ''))
    if armature is None:
        return False, 'The export armature is no longer in the file.'
    if any(modifier.type == 'ARMATURE' for modifier in mesh_object.modifiers):
        return True, f'"{mesh_object.name}" already has an Armature modifier.'
    modifier = mesh_object.modifiers.new(name='Armature', type='ARMATURE')
    modifier.object = armature
    return True, f'Added an Armature modifier to "{mesh_object.name}".'


def _bone_from(result):
    armature = bpy.data.objects.get(result.payload.get('armature', result.target_name))
    if armature is None:
        raise LookupError('That armature is no longer in the file.')
    bone = armature.data.bones.get(result.payload.get('bone', result.sub_target))
    if bone is None:
        raise LookupError('That bone is no longer in the armature.')
    return armature, bone


@fixer('reset_inherit_scale')
def fix_reset_inherit_scale(context, result):
    _armature, bone = _bone_from(result)
    bone.inherit_scale = 'FULL'
    return True, f'"{bone.name}" now inherits scale fully.'


@fixer('reset_inherit_rotation')
def fix_reset_inherit_rotation(context, result):
    _armature, bone = _bone_from(result)
    bone.use_inherit_rotation = True
    return True, f'"{bone.name}" now inherits rotation.'


@fixer('repair_action_slot')
def fix_repair_action_slot(context, result):
    from ..core.blender_compat import assign_action, ensure_action_slot

    owner = bpy.data.objects.get(result.payload.get('owner', result.target_name))
    action = bpy.data.actions.get(result.payload.get('action', result.sub_target))
    if owner is None or action is None:
        return False, 'That object or action is no longer in the file.'

    ensure_action_slot(action, owner)
    if owner.animation_data is None:
        owner.animation_data_create()
    previous = owner.animation_data.action
    assign_action(owner.animation_data, action)
    if previous is not None and previous is not action:
        assign_action(owner.animation_data, previous)
    return True, f'Rebuilt the action slot for "{action.name}".'


@fixer('sync_data_layers')
def fix_sync_data_layers(context, result):
    from ..anim.layers import data_layers
    obj = bpy.data.objects.get(result.target_name)
    if obj is None:
        return False, 'That object is no longer in the file.'
    data_layers.sync(obj, force=True)
    reasons = data_layers.out_of_sync_reasons(obj)
    if reasons:
        return False, f'Still out of sync: {"; ".join(reasons)}'
    return True, f'Synced the data layers of "{obj.name}".'


@fixer('set_camera_perspective')
def fix_camera_perspective(context, result):
    camera = _object_from(result)
    if camera.type != 'CAMERA':
        return False, 'That object is no longer a camera.'
    if not camera.data.is_editable:
        return False, 'Make the camera data local before changing its projection.'
    camera.data.type = 'PERSP'
    return True, f'Set camera "{camera.name}" projection to Perspective.'


@fixer('set_scene_aspect_16_9')
def fix_scene_aspect_16_9(context, result):
    render = context.scene.render
    render.resolution_x = 1920
    render.resolution_y = 1080
    render.pixel_aspect_x = 1.0
    render.pixel_aspect_y = 1.0
    return True, 'Set scene render resolution to 1920x1080 (16:9).'


@fixer('reset_camera_shift')
def fix_reset_camera_shift(context, result):
    camera = _object_from(result)
    if camera.type != 'CAMERA':
        return False, 'That object is no longer a camera.'
    if not camera.data.is_editable:
        return False, 'Make the camera data local before resetting shift.'
    camera.data.shift_x = 0.0
    camera.data.shift_y = 0.0
    return True, f'Reset lens shift on camera "{camera.name}" to (0, 0).'


@fixer('rename_camera_object')
def fix_rename_camera_object(context, result):
    camera = _object_from(result)
    camera.name = CAMERA_NODE_NAME
    return True, f'Renamed the camera to "{camera.name}".'


@fixer('rename_camera_data')
def fix_rename_camera_data(context, result):
    camera = _object_from(result)
    camera.data.name = CAMERA_SHAPE_NODE_NAME
    return True, f'Renamed the camera data to "{camera.data.name}".'


@fixer('fit_scene_frame_range')
def fix_fit_scene_frame_range(context, result):
    first = int(result.payload['first'])
    last = int(result.payload['last'])
    context.scene.frame_start = min(first, last)
    context.scene.frame_end = max(first, last)
    return True, f'Scene range set to {context.scene.frame_start}-{context.scene.frame_end}.'


def _image_from(result):
    name = result.payload['image']
    image = bpy.data.images.get(name)
    if image is None:
        raise LookupError(f'"{name}" is no longer in the file.')
    return image


@fixer('resize_texture')
def fix_resize_texture(context, result):
    image = _image_from(result)
    width, height = result.payload['width'], result.payload['height']
    image.scale(width, height)
    return True, f'Resized "{image.name}" to {width}x{height}.'


@fixer('reload_source_nutexb')
def fix_reload_source_nutexb(context, result):
    from ..model.material.texture.nutexb_image import load_nutexb_image, source_path

    image = _image_from(result)
    source = source_path(image)
    if source is None or not source.is_file():
        return False, f'The original .nutexb for "{image.name}" is gone.'
    load_nutexb_image(source, image)
    return True, f'Reloaded "{image.name}" from {source.name}.'


@fixer('set_texture_colorspace')
def fix_set_texture_colorspace(context, result):
    image = _image_from(result)
    image.colorspace_settings.name = result.payload['colorspace']
    return True, f'Set "{image.name}" to {image.colorspace_settings.name}.'


@fixer('clear_path')
def fix_clear_path(context, result):
    ssp = getattr(context.scene, 'sub_scene_properties', None)
    prop_name = result.payload.get('property', '')
    if ssp is None or not hasattr(ssp, prop_name):
        return False, 'That setting no longer exists.'
    setattr(ssp, prop_name, '')
    return True, f'Cleared the remembered path for "{prop_name}".'


@fixer('clear_center_bones')
def fix_clear_center_bones(context, result):
    from ..anim.tools.clear_center_bones import clear_center_bones, describe_result

    armature = _object_from(result, 'armature')
    action = bpy.data.actions.get(result.payload['action'])
    if action is None:
        return False, 'That animation is no longer in the file.'
    try:
        cleared, shifted = clear_center_bones(context, armature, action)
    except (RuntimeError, ValueError) as exc:
        return False, str(exc)
    if not cleared:
        return True, f'"{action.name}" is already clean.'
    return True, f'{action.name}: {describe_result(cleared, shifted)}'


@fixer('bake_animation_rig')
def fix_bake_animation_rig(context, result):
    """Hand off to the existing bake operator, which asks what to bake."""
    armature = bpy.data.objects.get(result.payload.get('armature', result.target_name))
    if armature is None:
        return False, 'That armature is no longer in the file.'
    context.view_layer.objects.active = armature
    if not bpy.ops.sub.bake_and_remove_rig.poll():
        return False, 'The animation rig operator is not available for this armature.'
    bpy.ops.sub.bake_and_remove_rig('INVOKE_DEFAULT')
    return True, 'Opened Bake and Remove Rig. Re-run the doctor once it finishes.'
