"""Sample the evaluated animation rig without changing or dismantling its controls."""

from contextlib import contextmanager
import re
import bpy
from mathutils import Matrix
from ..anim.layers import anim_layers_compat
from ..anim.fcurve_bulk import PoseKeyWriter
from ..anim.tools import pose_math
from ..anim.fcurve_compat import get_all_action_fcurves, remove_fcurve
from ..core.blender_compat import assign_action

_TRANSFORM_PROPS = frozenset((
    'location',
    'scale',
    'rotation_euler',
    'rotation_quaternion',
    'rotation_axis_angle',
))
_BONE_PATH_RE = re.compile(r'^pose\.bones\["((?:[^"\\]|\\.)+)"\](\..*|\[.*\])$')
_REST_BASIS_TOL = 1e-4


def _fcurve_has_keys(fc) -> bool:
    return bool(len(fc.keyframe_points) or len(fc.sampled_points) or len(fc.modifiers))


def _unescape_bone_name(raw: str) -> str:
    return raw.replace('\\"', '"').replace('\\\\', '\\')


def _keyed_pose_bones(obj, actions) -> tuple[set[str], set[str]]:
    """Return ``(keyed_transform_bones, all_keyed_control_bones)`` across ``actions``."""
    from .ik import ik_channels

    stored_prop_owners = {}
    for pb in obj.pose.bones:
        owner = ik_channels.store_owner(obj, pb)
        if owner is not None:
            for _attr, _size, prop in ik_channels.stored_channels(pb):
                stored_prop_owners[
                    owner.path_from_id() + '["' + bpy.utils.escape_identifier(prop) + '"]'
                ] = owner.name
        if ik_channels.POLE_ANGLE_PROP in pb:
            stored_prop_owners[
                pb.path_from_id() + '["' + ik_channels.POLE_ANGLE_PROP + '"]'
            ] = pb.name

    keyed_transforms = set()
    all_keyed = set()
    for act in actions:
        if act is None:
            continue
        for fc in get_all_action_fcurves(act, id_type='OBJECT'):
            if not _fcurve_has_keys(fc):
                continue
            path = fc.data_path or ''
            owner_name = stored_prop_owners.get(path)
            if owner_name is not None:
                all_keyed.add(owner_name)
                continue
            match = _BONE_PATH_RE.match(path)
            if match is None:
                continue
            bone_name = _unescape_bone_name(match.group(1))
            suffix = match.group(2)
            if suffix.startswith('.') and suffix[1:] in _TRANSFORM_PROPS:
                keyed_transforms.add(bone_name)
                all_keyed.add(bone_name)
    return keyed_transforms, all_keyed


def _bone_driver_deps(obj) -> dict[str, set[str]]:
    """Map driven pose bone name -> set of source pose bone names on ``obj``."""
    deps: dict[str, set[str]] = {}
    anim = getattr(obj, 'animation_data', None)
    if anim is None:
        return deps
    for fc in getattr(anim, 'drivers', ()):
        match = _BONE_PATH_RE.match(fc.data_path or '')
        if match is None:
            continue
        dst_bone = _unescape_bone_name(match.group(1))
        entry = deps.setdefault(dst_bone, set())
        drv = getattr(fc, 'driver', None)
        if drv is None:
            continue
        for var in getattr(drv, 'variables', ()):
            for tgt in getattr(var, 'targets', ()):
                if getattr(tgt, 'id', None) != obj:
                    continue
                src_bone = getattr(tgt, 'bone_target', '') or ''
                if src_bone:
                    entry.add(src_bone)
                else:
                    tm = _BONE_PATH_RE.match(getattr(tgt, 'data_path', '') or '')
                    if tm is not None:
                        entry.add(_unescape_bone_name(tm.group(1)))
    return deps


def _hlpb_constraint_keys(obj) -> set[tuple[str, str]]:
    """(bone_name, constraint_name) pairs created from Smash .nuhlpb data.

    Those constraints preview in-game runtime helper bones and must not force
    a rig bake or inject unkeyed H_* tracks into exported .nuanmb files.
    """
    shbd = getattr(obj.data, 'sub_helper_bone_data', None)
    if shbd is None:
        return set()
    keys: set[tuple[str, str]] = set()
    for aim in getattr(shbd, 'aim_constraints', ()):
        if aim.target_bone_name1 and aim.name:
            keys.add((aim.target_bone_name1, aim.name))
    for orient in getattr(shbd, 'orient_constraints', ()):
        if orient.target_bone_name and orient.name:
            for axis in ('X', 'Y', 'Z'):
                keys.add((orient.target_bone_name, f'{orient.name}.{axis}'))
    return keys


def _is_non_bake_constraint(pb_name: str, con, hlpb_keys: set[tuple[str, str]]) -> bool:
    from ..anim.throw_preview import is_preview_constraint

    return (
        getattr(con, 'mute', False)
        or is_preview_constraint(con)
        or (pb_name, con.name) in hlpb_keys
    )


def _constrained_or_driven_bones(obj, driver_deps: dict[str, set[str]]) -> set[str]:
    """Export-candidate bones that have active constraints, IK chains, or drivers."""
    hlpb_keys = _hlpb_constraint_keys(obj)
    affected = set(driver_deps.keys())
    for pb in obj.pose.bones:
        for con in pb.constraints:
            if _is_non_bake_constraint(pb.name, con, hlpb_keys):
                continue
            affected.add(pb.name)
            if con.type in {'IK', 'SPLINE_IK'}:
                chain = int(getattr(con, 'chain_count', 0) or 0)
                cur = pb.parent
                steps = 0
                while cur is not None and (chain == 0 or steps < chain):
                    affected.add(cur.name)
                    cur = cur.parent
                    steps += 1
    return affected


def _propagate_driven_bones(
    obj, seed_bones: set[str], driver_deps: dict[str, set[str]]
) -> set[str]:
    """Expand ``seed_bones`` through active bone constraints and drivers on ``obj``."""
    active = set(seed_bones)
    if not active:
        return active
    hlpb_keys = _hlpb_constraint_keys(obj)

    changed = True
    while changed:
        changed = False
        for pb in obj.pose.bones:
            name = pb.name
            if name in active:
                continue
            triggered = bool(driver_deps.get(name) and (driver_deps[name] & active))
            if not triggered:
                for con in pb.constraints:
                    if _is_non_bake_constraint(name, con, hlpb_keys):
                        continue
                    if getattr(con, 'target', None) == obj:
                        sub = getattr(con, 'subtarget', '') or ''
                        if sub and sub in active:
                            triggered = True
                            break
                    if getattr(con, 'pole_target', None) == obj:
                        psub = getattr(con, 'pole_subtarget', '') or ''
                        if psub and psub in active:
                            triggered = True
                            break
                    for ct in getattr(con, 'targets', ()):
                        if getattr(ct, 'target', None) == obj:
                            sub = getattr(ct, 'subtarget', '') or ''
                            if sub and sub in active:
                                triggered = True
                                break
                    if triggered:
                        break
            if triggered:
                active.add(name)
                changed = True
                for con in pb.constraints:
                    if _is_non_bake_constraint(name, con, hlpb_keys):
                        continue
                    if con.type in {'IK', 'SPLINE_IK'}:
                        chain = int(getattr(con, 'chain_count', 0) or 0)
                        cur = pb.parent
                        steps = 0
                        while cur is not None and (chain == 0 or steps < chain):
                            active.add(cur.name)
                            cur = cur.parent
                            steps += 1
    return active


def _stored_channel_rest(attr: str):
    if attr == 'location':
        return [0.0, 0.0, 0.0]
    if attr == 'scale':
        return [1.0, 1.0, 1.0]
    if attr == 'rotation_quaternion':
        return [1.0, 0.0, 0.0, 0.0]
    if attr == 'rotation_axis_angle':
        return [0.0, 0.0, 1.0, 0.0]
    return [0.0, 0.0, 0.0]


def _snapshot_and_reset_stored_ik_props(obj) -> list[tuple[str, str, object]]:
    """Save stored ``_IK ...`` transform custom properties and reset them to rest."""
    from .ik import ik_channels

    saved: list[tuple[str, str, object]] = []
    seen: set[tuple[str, str]] = set()
    for pb in obj.pose.bones:
        owner = ik_channels.store_owner(obj, pb)
        if owner is None:
            continue
        for attr, _size, prop in ik_channels.stored_channels(pb):
            key = (owner.name, prop)
            if key in seen or prop not in owner:
                continue
            seen.add(key)
            val = owner[prop]
            saved.append((owner.name, prop, list(val) if hasattr(val, '__len__') and not isinstance(val, str) else val))
            owner[prop] = _stored_channel_rest(attr)
    return saved


def _basis_is_rest(basis, tol=_REST_BASIS_TOL) -> bool:
    for r in range(4):
        for c in range(4):
            if abs(basis[r][c] - (1.0 if r == c else 0.0)) > tol:
                return False
    return True


def export_bone_names(obj):
    from .ik.apply_ik_animation import get_ik_bone_names
    from .ik.ik_channels import chains, foot_controls, toe_articulation

    controls = set(get_ik_bone_names(obj.data))
    for kind, names, target, pole in chains(obj):
        controls.update((target, pole))
        foot = foot_controls(names, obj) if kind == 'LEGS' else None
        if foot:
            controls.update(foot[:2])
            articulation = toe_articulation(obj, names)
            if articulation:
                controls.add(articulation[0])
    # Include non-deforming skeleton ancestors, but not rig mechanism/control leaves.
    skeleton = {
        b.name for b in obj.data.bones if b.use_deform and not b.name.startswith('BL_')
    }
    for name in tuple(skeleton):
        skeleton.update(b.name for b in obj.data.bones[name].parent_recursive)
    skeleton.update(name for name in ('Trans', 'Hip', 'Rot') if name in obj.data.bones)
    return [
        b.name
        for b in obj.data.bones
        if b.name in skeleton
        and not b.name.startswith('BL_')
        and b.name not in controls
        and not b.get('sub_component_control')
    ]


def needs_bake(obj):
    from .create_animation_rig import armature_has_animation_rig, armature_has_ik

    hlpb_keys = _hlpb_constraint_keys(obj)
    return (
        anim_layers_compat.needs_stack_eval(obj)
        or anim_layers_compat.needs_stack_eval(obj.data)
        or armature_has_animation_rig(obj)
        or armature_has_ik(obj)
        or any(
            not _is_non_bake_constraint(pb.name, con, hlpb_keys)
            for pb in obj.pose.bones
            for con in pb.constraints
        )
        or bool(obj.animation_data and obj.animation_data.drivers)
    )


def _sap_channels(data):
    """{(data_path, index): group} for every Smash material/visibility channel
    any layer of the armature data animates."""
    channels = {}
    for action in anim_layers_compat.stack_actions(data, contributing_only=True):
        for fc in get_all_action_fcurves(action, id_type='ARMATURE'):
            if fc.data_path.startswith('sub_anim_properties.'):
                group = fc.group.name if fc.group else ''
                channels.setdefault((fc.data_path, fc.array_index), group)
    return channels


def _resolve_channel(data, path, index):
    try:
        value = data.path_resolve(path)
    except ValueError:
        return None
    if hasattr(value, '__len__') and not isinstance(value, str):
        return float(value[index]) if index < len(value) else None
    return float(value)


@contextmanager
def temporary_rig_bake(
    context, obj, start, end, include_transform=True, include_material=True,
    include_sap=None,
):
    """Sample the evaluated rig (and, when layered, the whole NLA stack) into
    temporary actions for the F-curve exporter; restore everything afterwards.

    ``include_sap`` samples every animated material/visibility channel. It
    defaults to ``include_material`` and only matters when the armature data
    is layered; otherwise the exporter reads the SAP action directly.
    """
    yield from rig_export_steps(context, obj, start, end, include_transform, include_material,
                                include_sap, iter((None,)), sampling_steps=False)


def rig_export_steps(context, obj, start, end, include_transform, include_material, include_sap,
                     write_steps, sampling_steps=False, sampled_transforms=None):
    """Keep temporary actions alive through writing and unwind them on close."""
    if not needs_bake(obj):
        yield from write_steps
        return
    if end < start:
        raise ValueError('End frame must be greater than or equal to start frame')
    from .facial import eye_rig
    from . import create_animation_rig as rig

    if include_sap is None:
        include_sap = include_material
    stack = anim_layers_compat.needs_stack_eval(obj)
    data_stack = include_sap and anim_layers_compat.needs_stack_eval(obj.data)
    if not (include_transform or include_material or data_stack):
        yield from write_steps
        return
    temporary = []
    bases = {pb.name: pb.matrix_basis.copy() for pb in obj.pose.bones}
    saved_ik_props: list[tuple[str, str, object]] = []
    auto = context.scene.tool_settings.use_keyframe_insert_auto
    try:
        context.scene.tool_settings.use_keyframe_insert_auto = False
        with rig.defer_pose_tool_updates(), anim_layers_compat.snapshot(obj, context), \
                anim_layers_compat.stack_live((obj, obj.data)):
            anim = obj.animation_data or obj.animation_data_create()
            # Named after, and carrying the settings of, the motion being exported.
            source = anim_layers_compat.base_action(obj) if stack else anim.action
            action = (
                source.copy() if source else bpy.data.actions.new('Rig Export Bake')
            )
            temporary.append(action)
            writer = PoseKeyWriter(obj)
            material_writer = PoseKeyWriter(obj.data)
            names = export_bone_names(obj) if include_transform else []
            name_set = set(names)
            source_actions = (
                anim_layers_compat.stack_actions(obj, contributing_only=False)
                if stack
                else ([source] if source is not None else [])
            )
            keyed_transforms, all_keyed = (
                _keyed_pose_bones(obj, source_actions)
                if include_transform
                else (set(), set())
            )
            driver_deps = _bone_driver_deps(obj) if include_transform else {}
            driven_from_keyed = (
                _propagate_driven_bones(obj, all_keyed, driver_deps)
                if include_transform
                else set()
            )
            always_export = (keyed_transforms | driven_from_keyed) & name_set
            dynamic_candidates = (
                (_constrained_or_driven_bones(obj, driver_deps) & name_set)
                - always_export
            )
            sample_names = [
                n for n in names if n in always_export or n in dynamic_candidates
            ]
            from .ik import ik_channels
            ik_outputs = {pb.name for pb, _, _ in ik_channels.outputs(obj)}
            ik_outputs.update(pb.name for pb, _, _ in ik_channels.toe_outputs(obj))
            bridges = set()
            if ik_outputs:
                # Carry fitted parent transforms through unanimated spacers
                # without adding transform tracks for those bones.
                sampled = set(sample_names)
                for n in sample_names:
                    parent = obj.pose.bones[n].parent
                    while parent and parent.name in name_set and parent.name not in sampled:
                        bridges.add(parent.name)
                        parent = parent.parent
                sample_names.extend(bridges)
                sample_names.sort(key=lambda n: len(obj.pose.bones[n].parent_recursive))
            # Rest inverses are constant for the entire action.
            sample_plan = []
            for name in sample_names:
                pb = obj.pose.bones[name]
                parent = pb.parent.name if pb.parent and pb.parent.name in name_set else None
                rest = pb.bone.matrix_local
                if parent:
                    rest = pb.parent.bone.matrix_local.inverted_safe() @ rest
                sample_plan.append((name, parent, rest, rest.inverted_safe()))
            candidate_samples = {n: [] for n in dynamic_candidates}
            if sampled_transforms is not None:
                sampled_transforms.update((n, []) for n in always_export)
            candidate_moved = set()

            transform_paths = {
                obj.pose.bones[n].path_from_id() + '.' + prop
                for n in names
                for prop in _TRANSFORM_PROPS
            }
            # Fresh sampled curves must not retain Noise/Cycles modifiers,
            # stale unkeyed bones, or a second rotation representation.
            for fc in list(get_all_action_fcurves(action, id_type='OBJECT')):
                if fc.data_path in transform_paths:
                    remove_fcurve(action, fc, id_type='OBJECT')
            has_eye = eye_rig.has_eye_look_controls(obj) if include_material else False
            tracks = []
            if has_eye and hasattr(obj.data, 'sub_anim_properties'):
                for ti, track in enumerate(obj.data.sub_anim_properties.mat_tracks):
                    if track.name not in eye_rig.EYE_TRACKS:
                        continue
                    for pi, prop in enumerate(track.properties):
                        if prop.name == eye_rig.CV31:
                            tracks.append((ti, pi, track.name))
            # Unkeyed bones (including rig controls and stored _IK channels) must
            # evaluate from rest pose (matching plain F-curve export), not whatever
            # a prior action or viewport pose left behind. Restored in finally.
            # Eye option sliders are settings, not animation: an unkeyed Invert X/Y
            # toggle must keep its value or the exported look flips.
            settings = {eye_rig.EYE_OPT_INVERT_X, eye_rig.EYE_OPT_INVERT_Y,
                        eye_rig.EYE_OPT_PUPIL, eye_rig.EYE_OPT_MEASURE}
            ident = Matrix.Identity(4)
            for pb in obj.pose.bones:
                if pb.name not in settings:
                    pb.matrix_basis = ident
            saved_ik_props = _snapshot_and_reset_stored_ik_props(obj)
            sap_channels = _sap_channels(obj.data) if data_stack else {}
            sap_samples = {key: [] for key in sap_channels}
            # Sample everything together before writing any keys. Fingers, custom
            # components, arbitrary driver rigs, IK and every unmuted NLA layer
            # see the same live graph.
            for frame in range(int(start), int(end) + 1):
                if sampling_steps:
                    yield 0.5 * (frame - start) / (end - start + 1)
                context.scene.frame_set(frame)
                context.view_layer.update()
                evaluated = obj.evaluated_get(context.evaluated_depsgraph_get())
                bones = evaluated.pose.bones
                parent_inverses = {}
                fitted = {}
                for name, parent, rest, rest_inv in sample_plan:
                    relative = bones[name].matrix
                    if name in bridges:
                        if parent in fitted:
                            fitted[name] = fitted[parent] @ bones[parent].matrix.inverted_safe() @ relative
                        continue
                    if parent:
                        parent_world = fitted[parent] if parent in fitted else bones[parent].matrix
                        if parent not in parent_inverses:
                            parent_inverses[parent] = parent_world.inverted_safe()
                        relative = parent_inverses[parent] @ relative
                    basis = rest_inv @ relative
                    # Match Bake & Remove IK, including keyed props on the limb.
                    if (name in ik_outputs or parent in fitted) and pose_math.has_shear(basis):
                        base = parent_world @ rest if parent else rest
                        basis = pose_math.fit_sheared_basis(base, bones[name].matrix, basis)
                        fitted[name] = base @ basis
                    if name in always_export and sampled_transforms is not None:
                        sampled_transforms[name].append(basis.decompose())
                    elif name in always_export:
                        writer.stash_matrix_basis(
                            obj.pose.bones[name], frame, basis, rotation_mode='QUATERNION'
                        )
                    else:
                        candidate_samples[name].append((frame, basis))
                        if name not in candidate_moved and not _basis_is_rest(basis):
                            candidate_moved.add(name)
                for (path, index), samples in sap_samples.items():
                    value = _resolve_channel(obj.data, path, index)
                    if value is not None:
                        samples.append((frame, value))
                if tracks:
                    eyes = eye_rig.compute_eyes_cv31(
                        obj, context.scene.sub_scene_properties
                    )
                    for ti, pi, name in tracks:
                        u, vertical, pupil = eyes[name]
                        path = f'sub_anim_properties.mat_tracks[{ti}].properties[{pi}].custom_vector'
                        material_writer.stash_channel(path, 2, frame, u, name)
                        material_writer.stash_channel(path, 3, frame, vertical, name)
                        if pupil is not None:
                            for axis in (0, 1):
                                material_writer.stash_channel(
                                    path, axis, frame, pupil, name
                                )
            # Only write unkeyed constrained/driven bones that actually moved away from rest.
            for name in candidate_moved:
                if sampling_steps:
                    yield
                if sampled_transforms is not None:
                    sampled_transforms[name] = [basis.decompose() for _, basis in candidate_samples[name]]
                    continue
                pose_bone = obj.pose.bones[name]
                for frame, basis in candidate_samples[name]:
                    writer.stash_matrix_basis(
                        pose_bone, frame, basis, rotation_mode='QUATERNION'
                    )
            # The eye rig's computed values win over sampled ones.
            eye_keys = set(material_writer._channels)
            for key, samples in sap_samples.items():
                if key in eye_keys:
                    continue
                for frame, value in samples:
                    material_writer.stash_channel(key[0], key[1], frame, value, sap_channels[key])
            if sampled_transforms is None:
                writer.flush(action)
            if stack:
                anim.use_nla = False
            assign_action(anim, action)
            if material_writer:
                obj.data.animation_data_create()
                data_anim = obj.data.animation_data
                if data_stack:
                    source = anim_layers_compat.base_action(obj.data)
                    sap = bpy.data.actions.new(
                        source.name + ' Layer Bake' if source else 'Rig Export Material Bake'
                    )
                else:
                    source = data_anim.action
                    sap = (
                        source.copy()
                        if source
                        else bpy.data.actions.new('Rig Export Material Bake')
                    )
                temporary.append(sap)
                for fc in list(get_all_action_fcurves(sap, id_type='ARMATURE')):
                    if (fc.data_path, fc.array_index) in material_writer._channels:
                        remove_fcurve(sap, fc, id_type='ARMATURE')
                material_writer.flush(sap)
                if data_stack:
                    data_anim.use_nla = False
                assign_action(data_anim, sap)
            yield from write_steps
    finally:
        for action in temporary:
            bpy.data.actions.remove(action)
        for name, basis in bases.items():
            obj.pose.bones[name].matrix_basis = basis
        for owner_name, prop, val in saved_ik_props:
            owner = obj.pose.bones.get(owner_name)
            if owner is not None:
                owner[prop] = val
        context.scene.tool_settings.use_keyframe_insert_auto = auto
