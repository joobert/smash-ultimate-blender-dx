"""Independent IK limbs that match FK 1:1 without correction bones.

Each limb has a hidden solver chain with one IK constraint, a hidden pose chain
that adds FK location keys back onto the solved rotations, and one output
constraint per FK bone. Matching keys the solver with the FK rotations and puts
the controls where FK puts them, so the solve starts already solved.

The hidden bones are never keyed themselves: their channels are driven from
hidden (``_IK ...``) properties on the hand/foot control (and on
``FootRollIK`` / ``ToeIK`` for reverse-foot and articulated-toe helpers), and
the pole angle from one on the pole. Deleting or retiming a control's keys
therefore takes the matching solver keys with it.
"""
import math
import json
import uuid
import re
import bpy
import numpy as np
from mathutils import Matrix, Vector

from ...anim.tools import pose_math

PREFIX = 'BL_SUB_IK_'
PULL_PREFIX = 'BL_SUB_IK_PULL_'
CORRECTION_PREFIX = 'BL_SUB_IK_MATCH_'  # legacy rigs only; removed on update
POSE_PREFIX = 'BL_SUB_IK_POSE_'
OFFSET_PREFIX = 'BL_SUB_IK_OFS_'
POSE_ROTATION = 'SUB IK Pose Rotation'
POSE_SCALE = 'SUB IK Pose Scale'
POLE_ROTATION = 'SUB IK Pole Rotation'
POLE_SCALE = 'SUB IK Pole Scale'
FITTED_KEY = 'sub_ik_pole_fitted'
_MIN_UP = 0.35
OUTPUT = 'SUB IK Blend'
VERSION = 'sub_independent_ik'
PLAIN_CONTROL = 'sub_ik_plain'
MATCH_KEY = 'sub_ik_channel_matches'
END_ROTATION = 'SUB IK End Rotation'
END_SCALE = 'SUB IK End Scale'
END_LOCATION = 'SUB IK Stretch'
TOE_OUTPUT = 'SUB IK Toe'
PULL_TARGET = 'SUB IK Pull Target'
PULL_END = 'SUB IK Pull End'
ARM_PULL_PROPERTY = 'sub_ik_arm_pull'
LEG_PULL_PROPERTY = 'sub_ik_leg_pull'
PULL_PROPERTIES = {'ARMS': ARM_PULL_PROPERTY, 'LEGS': LEG_PULL_PROPERTY}
PULL_BASE = 'SUB IK Pull Base'
PULL_AIM = 'SUB IK Arm Pull Aim'
FOLLOW_PROPERTY = 'sub_ik_stretch_follow_'
STORE_KEY = 'sub_ik_store'
POLE_STORE_KEY = 'sub_ik_pole_store'
POLE_ANGLE_PROP = '_IK Pole Angle'
STORE_PROP_PREFIX = '_IK '
# Part of each action's match record; actions matched before stored channels need a new match.
LAYOUT = ':5'
_STORE_PREFIXES = ((POSE_PREFIX, 'Pose'), (OFFSET_PREFIX, 'Offset'), (PREFIX, 'Solve'))
_CHANNEL_LABELS = {'location': 'Location', 'rotation_quaternion': 'Rotation',
                   'rotation_axis_angle': 'Rotation', 'rotation_euler': 'Rotation', 'scale': 'Scale'}


def _toe_roots_under(foot_bone):
    """Shallowest toe-named descendants of the foot.

    Rigs that split the toe into Toe1L / Toe2L have no bone called exactly
    ToeL, so the hierarchy is the only thing that identifies their toes.
    """
    if foot_bone is None:
        return []
    roots, pending = [], list(foot_bone.children)
    while pending:
        bone = pending.pop(0)
        if 'toe' in bone.name.lower():
            roots.append(bone)
            continue
        pending.extend(bone.children)
    return roots


def connected_toe_bones(obj, names):
    """Parented toe hierarchy; Smash joints need not use Blender Connected."""
    foot = names[-1]
    if not foot.startswith('Foot'):
        return ()
    wanted = ('Toe' + foot[4:]).lower()
    root = next((bone for bone in obj.data.bones if bone.name.lower() == wanted), None)
    roots = [root] if root is not None else _toe_roots_under(obj.data.bones.get(foot))
    if not roots:
        return ()
    result = [bone.name for bone in roots]
    pending = [child for bone in roots for child in bone.children]
    while pending:
        bone = pending.pop(0)
        if 'toe' in bone.name.lower() and bone.name not in result:
            result.append(bone.name)
        pending.extend(bone.children)
    return tuple(result)


def toe_pivot_name(obj, names):
    """Ground the deepest toe descendant, with a stable name tie-break for branches."""
    toe_names = connected_toe_bones(obj, names)
    if not toe_names:
        return None
    # Depth is measured from the foot, so sibling toe roots stay comparable.
    foot = obj.data.bones.get(names[-1])

    def depth(name):
        bone, count = obj.data.bones[name], 0
        while bone.parent is not None and bone.parent != foot:
            bone, count = bone.parent, count + 1
        return count

    return min(toe_names, key=lambda name: (-depth(name), name.lower(), name))


def foot_controls(names, obj=None):
    """Reverse-foot controls for a leg chain, or ``None`` for an arm."""
    foot = names[-1]
    if not foot.startswith('Foot'):
        return None
    suffix = foot[4:]
    toe_name = 'Toe' + suffix
    if obj is not None:
        toe_name = toe_pivot_name(obj, names) or toe_name
    return 'FootRollIK' + suffix, 'ToeIK' + suffix, PREFIX + 'FootTarget' + suffix, toe_name


def toe_articulation(obj, names):
    """Independent proximal toe bend for a multi-joint toe chain."""
    toes = connected_toe_bones(obj, names)
    if not toes or toes[0] == toe_pivot_name(obj, names):
        return None
    suffix = names[-1][4:]
    return 'ToeBendIK' + suffix, PREFIX + 'ToeBasis' + suffix, toes[0]


def endpoint_target(obj, names, fallback):
    controls = foot_controls(names, obj)
    return controls[2] if controls and controls[2] in obj.pose.bones else fallback


def end_constraints(end):
    return [c for c in end.constraints
            if c.name in {END_ROTATION, END_SCALE, END_LOCATION}]


def wire_end_controls(obj):
    """Repair old endpoint transforms without rebuilding or rematching the rig."""
    from ..create_animation_rig import _ensure_constraint_influence_driver
    for _kind, names, target, _ in chains(obj):
        endpoint = endpoint_target(obj, names, target)
        end = obj.pose.bones.get(PREFIX + names[-1])
        if end is None:
            continue
        for con in list(end.constraints):
            if con.type == 'COPY_TRANSFORMS' and con.target == obj and con.subtarget == target:
                con.driver_remove('influence')
                end.constraints.remove(con)
        # Stretch moves the pull bones instead, measured from where the solver reached.
        old = end.constraints.get(END_LOCATION)
        if old is not None:
            old.driver_remove('influence')
            end.constraints.remove(old)
        for name, type_ in ((END_ROTATION, 'COPY_ROTATION'),
                            (END_SCALE, 'COPY_SCALE')):
            con = end.constraints.get(name)
            if con is None:
                con = end.constraints.new(type_)
                con.name = name
                con.target_space = con.owner_space = 'WORLD'
            con.target = obj
            con.subtarget = endpoint


def limb_path(obj, names):
    """Actual parent path, including twist/offset bones between named joints."""
    path = []
    bone = obj.data.bones.get(names[-1])
    while bone is not None:
        path.append(bone.name)
        if bone.name == names[0]:
            path.reverse()
            return tuple(path) if names[1] in path else ()
        bone = bone.parent
    return ()


def chain_path(obj, root, end, middle=None):
    """Return the parent path from root to end, optionally through middle."""
    path = []
    bone = obj.data.bones.get(end)
    while bone is not None:
        path.append(bone.name)
        if bone.name == root:
            path.reverse()
            if len(path) >= 3 and (middle is None or middle in path[1:-1]):
                return tuple(path)
            return ()
        bone = bone.parent
    return ()


def custom_jobs(obj):
    try:
        records = json.loads(obj.get('sub_custom_ik_chains', '[]'))
    except (ValueError, TypeError):
        return
    for record in records:
        try:
            names = chain_path(obj, record['root'], record['end'], record['middle'])
            job = record['kind'], names, record['target'], record['pole']
        except (KeyError, TypeError):
            continue
        if names:
            yield job


def bend_name(obj, names):
    try:
        records = json.loads(obj.get('sub_custom_ik_chains', '[]'))
    except (ValueError, TypeError):
        records = []
    for record in records:
        if record.get('root') == names[0] and record.get('end') == names[-1]:
            return record.get('middle', names[len(names) // 2])
    match = re.fullmatch(r'(Leg|Shoulder)([LR]\d*(?:\.\d{3})*)', names[0])
    if match:
        candidate = ('Knee' if match[1] == 'Leg' else 'Arm') + match[2]
        if candidate in names:
            return candidate
    return names[len(names) // 2]


def arm_pull_value(obj, pole, kind='ARMS'):
    pole_bone = obj.pose.bones.get(pole)
    prop = PULL_PROPERTIES.get(kind, ARM_PULL_PROPERTY)
    return float(getattr(pole_bone.bone, prop, 0.0)) if pole_bone else 0.0


def solve_bone(obj, names):
    return obj.pose.bones[PREFIX + limb_path(obj, names)[-1]]


def _pole_geometry(obj, names, kind):
    part = {'LEGS': 'Leg', 'ARMS': 'Shoulder'}.get(kind)
    if part is None or not re.fullmatch(part + r'([LR])(.*)', names[0]):
        return None
    own = obj.data.bones.get(names[0])
    if own is None:
        return None
    return (Vector((0.0, -1.0 if kind == 'LEGS' else 1.0, 0.0)),
            own.parent.matrix_local.inverted_safe() if own.parent else Matrix.Identity(4))


def _pole_position(obj, names, kind, root, mid, end, bend, parent_world=None, geometry=None):
    distance = max((mid - root).length + (end - mid).length, 0.5)
    geometry = geometry if geometry is not None else _pole_geometry(obj, names, kind)
    if geometry is not None:
        forward, parent_inverse = geometry
        space = parent_world @ parent_inverse if parent_world is not None else Matrix.Identity(4)
        # Knees point forward (-Y), elbows backward (+Y), independent of rest bend.
        forward = space.to_3x3() @ forward
        if forward.length > 1e-8:
            return mid + forward.normalized() * distance
    return mid + bend * distance


def _rest_pole_head(obj, names, kind, bones):
    """Where matching will put the pole on the rest pose, so creation and match agree."""
    path = limb_path(obj, names)
    root = bones[path[0]].head
    joint = bones[bend_name(obj, names)].head
    effector = bones[path[-2]].tail
    length = max(sum((bones[b].head - bones[a].head).length for a, b in zip(path, path[1:])), 1e-6)
    axis = effector - root
    if axis.length < 1e-8:
        return _pole_position(obj, names, kind, root, joint, bones[path[-1]].head, axis.orthogonal())
    axis.normalize()
    bend = joint - root - axis * (joint - root).dot(axis)
    if bend.length < length * _STRAIGHT:
        geometry = _pole_geometry(obj, names, kind)
        side = geometry[0] if geometry is not None else bend
        bend = side - axis * side.dot(axis)
        if bend.length < 1e-8:
            bend = axis.orthogonal()
    along = axis * axis.dot(joint - root)
    return root + along + bend.normalized() * max(_chain_rest_length(obj, path), 0.5)


def create_controls(context, obj, limbs='BOTH', custom_only=False, custom_targets=None,
                    _defer_match=False):
    """One idempotent creation path for IK Tools and the Animation Rig."""
    from .. import create_animation_rig as rig
    from ...anim.layers import anim_layers_compat
    rig._activate_armature(context, obj)
    jobs = []
    for b in (() if custom_only else obj.data.bones):
        bone_match = re.fullmatch(r'(Leg|Shoulder)([LR]\d*(?:\.\d{3})*)', b.name)
        if not bone_match:
            continue
        part, suffix = bone_match.groups()
        kind = 'LEGS' if part == 'Leg' else 'ARMS'
        if limbs not in (kind, 'BOTH'):
            continue
        names = tuple(p + suffix for p in (('Leg', 'Knee', 'Foot') if kind == 'LEGS' else ('Shoulder', 'Arm', 'Hand')))
        if all(n in obj.data.bones for n in names) and limb_path(obj, names):
            jobs.append((kind, names, ('FootIK' if kind == 'LEGS' else 'HandIK') + suffix,
                         ('KneeIK' if kind == 'LEGS' else 'ArmIK') + suffix))
    jobs.extend(job for job in custom_jobs(obj) if limbs in (job[0], 'BOTH')
                and (custom_targets is None or job[2] in custom_targets))
    # Existing controls may have user-authored dependencies or animation. Only
    # freshly generated controls are eligible for the independent fast path.
    fresh_controls = all(
        name not in obj.data.bones
        for _, names, target, pole in jobs
        for name in (*(PREFIX + n for n in names), target, pole)
    )
    with rig.defer_pose_tool_updates(), rig._disable_autokey(context), anim_layers_compat.anim_layers_paused():
        bpy.ops.object.mode_set(mode='EDIT')
        bones = obj.data.edit_bones
        for kind, names, target, pole in jobs:
            root, mid, end = [bones[n] for n in (names[0], bend_name(obj, names), names[-1])]
            if target not in bones:
                control = bones.new(target)
                # A new bone has zero length, so assigning a matrix loses its direction.
                control.head = end.head.copy()
                control.tail = end.head + end.vector.normalized() * max(end.length * (4.0 if kind == 'ARMS' else 3.0), .1)
                control.roll = end.roll
                control.parent = None
                control.use_deform = False
            if pole not in bones:
                control = bones.new(pole)
                control.head = _rest_pole_head(obj, names, kind, bones)
                control.tail = control.head + Vector((0, max(mid.length*.25, .1), 0))
                control.parent = None
                control.use_deform = False
        bpy.ops.object.mode_set(mode='POSE')
        collection = obj.data.collections.get('IK Bones') or obj.data.collections.new('IK Bones')
        for _, _, target, pole in jobs:
            for n in (target, pole):
                collection.assign(obj.data.bones[n])
                obj.data.bones[n].color.palette = 'THEME01'
                # Plain IK Tools controls. The Animation Rig paths clear this
                # when they apply their widgets (finalize_ik_controls).
                obj.data.bones[n][PLAIN_CONTROL] = True
        if jobs:
            # Seed the new controls from the current FK pose before enabling IK.
            if _defer_match:
                ensure(obj, context, limbs)
            else:
                match(context, obj, limbs, entire=False, key=True, _batch=fresh_controls, _targets={job[2] for job in jobs})
            rig._key_use_ik(obj, context.scene.frame_current, limbs=limbs, enabled=True)
            rig._set_ik_enabled(context, obj, True, limbs=limbs)
            context.view_layer.update()
    # Animation-rig widgets are applied only by Create Animation Rig / Add IK
    # (finalize_ik_controls). IK Tools always makes plain octahedral controls,
    # even on an armature that has (or once had) an Animation Rig.
    if jobs and fresh_controls:
        from .ik_rig_upgrade import REVISION_KEY, CURRENT_REVISION
        obj.data[REVISION_KEY] = CURRENT_REVISION
    if jobs:
        from ...anim.retargeting import promote_smash_ik_preset
        promote_smash_ik_preset(obj)
    return len(jobs)


def _signature(obj, kind, layout=LAYOUT):
    return [obj.data.bones[PREFIX + names[0]].get('sub_ik_generation', '') + layout
            for _, names, _, _ in chains(obj, kind) if PREFIX + names[0] in obj.data.bones]


def mark_matched(obj, action, limbs):
    if action is None:
        return
    records = json.loads(action.get(MATCH_KEY, '{}'))
    for kind in ('ARMS', 'LEGS'):
        if limbs in (kind, 'BOTH'):
            signature = _signature(obj, kind)
            if signature:
                records[kind] = signature
    action[MATCH_KEY] = json.dumps(records)


def unmatched(obj, action):
    """A different action or recreated solver needs its own match."""
    try:
        records = json.loads(action.get(MATCH_KEY, '{}')) if action else {}
    except (ValueError, TypeError):
        records = {}
    return {kind for kind in ('ARMS', 'LEGS') if list(chains(obj, kind))
            and (not _signature(obj, kind) or records.get(kind) != _signature(obj, kind))}


def chains(obj, limbs='BOTH'):
    from .fk_to_ik import iter_leg_fk_chains, iter_arm_fk_chains
    if limbs in {'LEGS', 'BOTH'}:
        for c in iter_leg_fk_chains(obj):
            names = (c['leg'].name, c['knee'].name, c['foot'].name)
            if limb_path(obj, names):
                yield 'LEGS', names, c['foot_ik'].name, c['knee_ik'].name
    if limbs in {'ARMS', 'BOTH'}:
        for c in iter_arm_fk_chains(obj):
            if all(c[k] is not None for k in ('shoulder', 'arm', 'hand', 'hand_ik', 'arm_ik')):
                names = (c['shoulder'].name, c['arm'].name, c['hand'].name)
                if limb_path(obj, names):
                    yield 'ARMS', names, c['hand_ik'].name, c['arm_ik'].name
    for job in custom_jobs(obj):
        if limbs in (job[0], 'BOTH') and all(name in obj.pose.bones for name in job[2:]):
            yield job


def outputs(obj, limbs='BOTH'):
    for kind, names, target, pole in chains(obj, limbs):
        for name in limb_path(obj, names):
            pb = obj.pose.bones[name]
            con = pb.constraints.get(OUTPUT)
            if con is not None:
                yield pb, con, kind


def toe_outputs(obj, limbs='BOTH'):
    for kind, names, _target, _pole in chains(obj, limbs):
        controls = foot_controls(names, obj) if kind == 'LEGS' else None
        for name in connected_toe_bones(obj, names) if controls else ():
            toe = obj.pose.bones[name]
            con = toe.constraints.get(TOE_OUTPUT)
            if con:
                yield toe, con, kind


def _chain_rest_length(obj, path):
    total = 0.0
    for first, second in zip(path, path[1:]):
        total += (obj.data.bones[second].head_local - obj.data.bones[first].head_local).length
    return total


def pole_rotation_names(pole):
    return PREFIX + 'PoleOrbit_' + pole, PREFIX + 'PoleAim_' + pole


def _solver_layout_current(obj, names):
    path = limb_path(obj, names)
    return all(obj.data.bones[PREFIX + name].inherit_scale == 'NONE' for name in path[1:])


def ensure(obj, context, limbs='BOTH'):
    from .. import create_animation_rig as rig
    jobs = list(chains(obj, limbs))
    if not jobs:
        return
    # Older rigs solved on the bone above the end; those chains are rebuilt too.
    fresh = [j for j in jobs if any(PREFIX + n not in obj.data.bones for n in limb_path(obj, j[1]))
             or solve_bone(obj, j[1]).constraints.get('SUB IK Solve') is None
             or not _solver_layout_current(obj, j[1])]
    reverse_feet = [j for j in jobs
                    if j[0] == 'LEGS' and foot_controls(j[1], obj)
                    and foot_controls(j[1], obj)[3] in obj.data.bones]
    missing_reverse = [j for j in reverse_feet
                       if any(n not in obj.data.bones for n in foot_controls(j[1], obj)[:3])
                       or (toe_articulation(obj, j[1]) and any(n not in obj.data.bones for n in toe_articulation(obj, j[1])[:2]))
                       or any(pb.constraints.get(TOE_OUTPUT) and pb.name != foot_controls(j[1], obj)[3]
                              and not (toe_articulation(obj, j[1]) and pb.name == toe_articulation(obj, j[1])[2])
                              for pb in (obj.pose.bones[n] for n in connected_toe_bones(obj, j[1])))]
    misplaced_reverse = [j for j in reverse_feet if j not in missing_reverse
                         and not obj.data.bones[foot_controls(j[1], obj)[0]].get('sub_foot_pivot_space')]
    stale_articulation = [j for j in reverse_feet if toe_articulation(obj, j[1])
                          and (not obj.pose.bones[toe_articulation(obj, j[1])[2]].constraints.get(TOE_OUTPUT)
                               or obj.pose.bones[toe_articulation(obj, j[1])[2]].constraints[TOE_OUTPUT].subtarget != toe_articulation(obj, j[1])[1])]
    if fresh or missing_reverse or misplaced_reverse or stale_articulation:
        # Heal the old rest-hold workaround once, before installing independent chains.
        rig._clear_fk_rest_hold(obj)
        rig.unmute_all_ik_fk_fcurves(obj)
        bpy.ops.object.mode_set(mode='EDIT')
        bones = obj.data.edit_bones
        for kind, names, target, pole in fresh:
            path = limb_path(obj, names)
            for name in path:
                src = bones[name]
                dst = bones.get(PREFIX + name) or bones.new(PREFIX + name)
                # Same rest as FK, so keyed FK rotations solve to the same pose.
                dst.length = src.length
                dst.matrix = src.matrix.copy()
                dst.use_deform = False
                dst['sub_ik_generation'] = uuid.uuid4().hex
                # Matching stretches each segment on its own; inheriting would compound it.
                dst.inherit_scale = 'NONE' if src.parent and src.parent.name in path else src.inherit_scale
                dst.use_local_location = src.use_local_location
                dst.use_inherit_rotation = src.use_inherit_rotation
                parent = src.parent
                dst.parent = bones.get(PREFIX + parent.name) if parent and parent.name in path else parent
                dst.use_connect = src.use_connect
            # Controls must not inherit any FK limb rotation.
            for name in (target, pole):
                control = bones[name]
                matrix = control.matrix.copy()
                control.parent = None
                control.use_connect = False
                control.matrix = matrix
        for _kind, names, target, _pole in missing_reverse:
            roll_name, toe_name, output_name, original_toe = foot_controls(names, obj)
            foot = bones[target]
            toe = bones[original_toe]
            roll = bones.get(roll_name) or bones.new(roll_name)
            roll_length = max(foot.length * .45, .1)
            # Matching gives FootIK the FK foot's pose matrix, even when their
            # rest axes differ. Express the hinge in that same foot space.
            foot_space = foot.matrix @ bones[names[-1]].matrix.inverted_safe()
            roll.head = foot_space @ toe.head
            roll['sub_foot_pivot_space'] = 1
            roll.tail = roll.head + foot.vector.normalized() * roll_length
            roll.roll = foot.roll
            toe_control = bones.get(toe_name) or bones.new(toe_name)
            toe_control.head, toe_control.tail, toe_control.roll = toe.head, toe.tail, toe.roll
            toe_control.length = toe.length * 2.0
            output = bones.get(output_name) or bones.new(output_name)
            output.head, output.tail, output.roll = foot.head, foot.tail, foot.roll
            output.length = max(foot.length * .35, .1)
            for bone, parent in ((roll, foot), (toe_control, foot), (output, roll)):
                bone.parent = parent
                bone.use_connect = False
                bone.use_deform = False
            articulation = toe_articulation(obj, names)
            if articulation:
                bend_name_, basis_name, root_toe = articulation
                bend = bones.get(bend_name_) or bones.new(bend_name_)
                bend.head = foot_space @ bones[root_toe].head
                bend.tail = bend.head + foot.vector.normalized() * roll_length
                bend.roll = foot.roll
                bend.parent, bend.use_connect, bend.use_deform = roll, False, False
                basis = bones.get(basis_name) or bones.new(basis_name)
                basis.matrix = foot_space @ bones[root_toe].matrix
                basis.length = bones[root_toe].length
                basis.parent, basis.use_connect, basis.use_deform = roll, False, False
                output.parent = bend
        for _kind, names, target, _pole in misplaced_reverse:
            roll_name, _toe_name, output_name, original_toe = foot_controls(names, obj)
            roll = bones[roll_name]
            output_matrix = bones[output_name].matrix.copy()
            delta = (bones[target].matrix @ bones[names[-1]].matrix.inverted_safe()
                     @ bones[original_toe].head) - roll.head
            # Keep axes and keyed channels; repair only the hinge's rest offset.
            roll.translate(delta)
            bones[output_name].matrix = output_matrix
            roll['sub_foot_pivot_space'] = 1
        bpy.ops.object.mode_set(mode='POSE')
        collection = obj.data.collections.get('IK Internal') or obj.data.collections.new('IK Internal')
        collection.is_visible = False
        for kind, names, target, pole in fresh:
            path = limb_path(obj, names)
            for name in path:
                source = obj.pose.bones[name]
                solver = obj.pose.bones[PREFIX + name]
                for old in list(solver.constraints):
                    if old.name == 'SUB IK Solve':
                        solver.constraints.remove(old)
                old_output = source.constraints.get(OUTPUT)
                if old_output is not None:
                    old_output.driver_remove('influence')
                    source.constraints.remove(old_output)
                solver.rotation_mode = 'QUATERNION'
                solver.matrix_basis = source.matrix_basis.copy()
                collection.assign(solver.bone)
                # Remove only the old constraints owned by this limb's controls.
                for con in list(source.constraints):
                    if con.type in {'IK', 'COPY_ROTATION'} and con.target == obj and con.subtarget in (target, pole):
                        con.driver_remove('influence')
                        source.constraints.remove(con)
                for axis in 'xyz':
                    setattr(solver, 'lock_ik_' + axis, False)
                    setattr(solver, 'use_ik_limit_' + axis, False)
                solver.ik_stretch = 0.0
                con = source.constraints.new('COPY_TRANSFORMS')
                con.name = OUTPUT
                con.target = obj
                con.subtarget = solver.name
                con.target_space = con.owner_space = 'POSE'
            mid = solve_bone(obj, names)
            con = mid.constraints.new('IK')
            con.name = 'SUB IK Solve'
            con.target = con.pole_target = obj
            con.subtarget = target
            con.pole_subtarget = pole
            # The owner is the end bone and is not part of the chain without use_tail.
            con.chain_count = len(path) - 1
            con.use_tail = False
            con.use_stretch = False
            con.iterations = 500
        controls_collection = obj.data.collections.get('IK Bones') or obj.data.collections.new('IK Bones')
        for _kind, names, _target, _pole in reverse_feet:
            roll_name, toe_name, output_name, original_toe = foot_controls(names, obj)
            if output_name not in obj.pose.bones:
                continue
            collection.assign(obj.data.bones[output_name])
            collection.is_visible = False
            for name in (roll_name, toe_name):
                controls_collection.assign(obj.data.bones[name])
                obj.data.bones[name].color.palette = 'THEME09' if name == roll_name else 'THEME01'
                pb = obj.pose.bones[name]
                pb.rotation_mode = 'XYZ'
                pb.lock_location = (True, True, True)
                pb.lock_scale = (True, True, True)
            articulation = toe_articulation(obj, names)
            for name in connected_toe_bones(obj, names):
                pb = obj.pose.bones[name]
                old = pb.constraints.get(TOE_OUTPUT)
                if old and name != original_toe and not (articulation and name == articulation[2]):
                    old.driver_remove('influence')
                    pb.constraints.remove(old)
            toe = obj.pose.bones.get(original_toe)
            if toe:
                con = toe.constraints.get(TOE_OUTPUT) or toe.constraints.new('COPY_ROTATION')
                con.name, con.target, con.subtarget = TOE_OUTPUT, obj, toe_name
                con.owner_space = con.target_space = 'WORLD'
                from ..create_animation_rig import _ensure_constraint_influence_driver
                _ensure_constraint_influence_driver(obj, toe, con, 'sub_use_ik_legs')
            if articulation:
                bend_name_, basis_name, root_toe = articulation
                bend = obj.pose.bones[bend_name_]
                bend.rotation_mode = 'XYZ'
                bend.lock_location = bend.lock_scale = (True, True, True)
                controls_collection.assign(bend.bone)
                bend.bone.color.palette = 'THEME09'
                collection.assign(obj.data.bones[basis_name])
                root = obj.pose.bones[root_toe]
                con = root.constraints.get(TOE_OUTPUT) or root.constraints.new('COPY_ROTATION')
                con.name, con.target, con.subtarget = TOE_OUTPUT, obj, basis_name
                con.owner_space = con.target_space = 'WORLD'
                _ensure_constraint_influence_driver(obj, root, con, 'sub_use_ik_legs')
            mid = solve_bone(obj, names)
            solve = mid.constraints.get('SUB IK Solve')
            if solve and solve.target == obj:
                solve.subtarget = output_name
    paths = {name for _, names, _, _ in jobs for name in limb_path(obj, names)}
    missing_pull = [name for name in paths if PULL_PREFIX + name not in obj.data.bones]
    if missing_pull:
        bpy.ops.object.mode_set(mode='EDIT')
        bones = obj.data.edit_bones
        # Connected heads cannot translate. Parenting and rest transforms stay
        # intact, but the generated positional output must be allowed to move.
        for name in paths:
            bones[name].use_connect = False
        for name in missing_pull:
            src = bones[name]
            dst = bones.new(PULL_PREFIX + name)
            dst.length = src.length
            dst.matrix = src.matrix.copy()
            dst.use_deform = False
        bpy.ops.object.mode_set(mode='POSE')
        collection = obj.data.collections.get('IK Internal') or obj.data.collections.new('IK Internal')
        collection.is_visible = False
        for name in missing_pull:
            collection.assign(obj.data.bones[PULL_PREFIX + name])
    missing_pose = [name for name in paths if POSE_PREFIX + name not in obj.data.bones]
    if missing_pose:
        bpy.ops.object.mode_set(mode='EDIT')
        bones = obj.data.edit_bones
        for name in missing_pose:
            bones.new(POSE_PREFIX + name)
        for name in missing_pose:
            src = bones[name]
            dst = bones[POSE_PREFIX + name]
            dst.length = src.length
            dst.matrix = src.matrix.copy()
            dst.use_deform = False
            dst.inherit_scale = src.inherit_scale
            dst.use_local_location = src.use_local_location
            dst.use_inherit_rotation = src.use_inherit_rotation
            parent = src.parent
            # FK's own hierarchy, so FK location keys move it exactly like the FK bone.
            dst.parent = (bones.get(POSE_PREFIX + parent.name)
                          if parent and parent.name in paths else parent)
            dst.use_connect = False
        bpy.ops.object.mode_set(mode='POSE')
        collection = obj.data.collections.get('IK Internal') or obj.data.collections.new('IK Internal')
        collection.is_visible = False
        for name in missing_pose:
            pb = obj.pose.bones[POSE_PREFIX + name]
            pb.rotation_mode = obj.pose.bones[name].rotation_mode
            collection.assign(pb.bone)
    missing_offset = [name for name in paths if OFFSET_PREFIX + name not in obj.data.bones]
    if missing_offset:
        bpy.ops.object.mode_set(mode='EDIT')
        bones = obj.data.edit_bones
        for name in missing_offset:
            src = bones[name]
            dst = bones.new(OFFSET_PREFIX + name)
            dst.length = src.length
            dst.matrix = src.matrix.copy()
            dst.use_deform = False
            # Same rest as its solver bone: its keyed rotation is the difference back to FK.
            dst.parent = bones[PREFIX + name]
            dst.use_connect = False
            dst.inherit_scale = 'NONE'
        bpy.ops.object.mode_set(mode='POSE')
        collection = obj.data.collections.get('IK Internal') or obj.data.collections.new('IK Internal')
        collection.is_visible = False
        for name in missing_offset:
            pb = obj.pose.bones[OFFSET_PREFIX + name]
            pb.rotation_mode = 'QUATERNION'
            collection.assign(pb.bone)
    obj.data[VERSION] = 4
    install_store(obj, jobs)
    wire(obj)
    from . import ik_floor_contact
    ik_floor_contact.restore_pending(context, obj)
    context.view_layer.update()


def _store_kind(name):
    for prefix, kind in _STORE_PREFIXES:
        if name.startswith(prefix):
            return kind, name[len(prefix):]
    return None, name


def _prop_name(kind, name, channel):
    prop = f'{STORE_PROP_PREFIX}{kind} {name} {channel}'
    if len(prop.encode()) <= 63:
        return prop
    # ID property names are limited to 63 bytes.
    return f'{STORE_PROP_PREFIX}{kind} {uuid.uuid5(uuid.NAMESPACE_OID, name).hex[:12]} {channel}'


def _prop_path(owner, prop):
    return f'{owner.path_from_id()}["{bpy.utils.escape_identifier(prop)}"]'


def _rotation_attr(mode):
    if mode == 'QUATERNION':
        return 'rotation_quaternion', 4
    if mode == 'AXIS_ANGLE':
        return 'rotation_axis_angle', 4
    return 'rotation_euler', 3


def stored_channels(pose_bone):
    """(channel, size, property name) for a hidden bone whose keys live on a control."""
    kind, name = _store_kind(pose_bone.name)
    rotation = _rotation_attr(pose_bone.rotation_mode)
    # Offsets only ever rotate; their location and scale stay at rest.
    channels = [rotation] if kind == 'Offset' else [('location', 3), rotation, ('scale', 3)]
    return [(attr, size, _prop_name(kind, name, _CHANNEL_LABELS[attr])) for attr, size in channels]


def store_owner(obj, pose_bone):
    name = pose_bone.bone.get(STORE_KEY)
    return obj.pose.bones.get(name) if isinstance(name, str) else None


def _channel_values(attr, mode, location, rotation, scale):
    if attr == 'location':
        return tuple(location)
    if attr == 'scale':
        return tuple(scale)
    if attr == 'rotation_quaternion':
        return tuple(rotation)
    if attr == 'rotation_axis_angle':
        axis, angle = rotation.to_axis_angle()
        return (angle, *axis)
    return tuple(rotation.to_euler(mode))


def _drive(obj, owner_path, prop, holder, attr, size):
    """Drive ``holder.attr`` from the stored property, without Python expressions."""
    drivers = obj.animation_data.drivers
    for index in range(size):
        source = f'{owner_path}["{bpy.utils.escape_identifier(prop)}"]' + (f'[{index}]' if size > 1 else '')
        found = drivers.find(holder.path_from_id(attr), index=index)
        if (found is not None and found.driver.type == 'AVERAGE' and len(found.driver.variables) == 1
                and found.driver.variables[0].targets[0].data_path == source
                and not found.keyframe_points and not found.modifiers):
            continue
        curve = holder.driver_add(attr, index) if size > 1 else holder.driver_add(attr)
        # New drivers map through a 0-1 curve that rounds tiny values to zero; pass values straight through.
        curve.keyframe_points.clear()
        for modifier in list(curve.modifiers):
            curve.modifiers.remove(modifier)
        driver = curve.driver
        driver.type = 'AVERAGE'
        for variable in list(driver.variables):
            driver.variables.remove(variable)
        variable = driver.variables.new()
        variable.name, variable.type = 'stored', 'SINGLE_PROP'
        variable.targets[0].id_type = 'OBJECT'
        variable.targets[0].id = obj
        variable.targets[0].data_path = source


def _ensure_prop(owner, prop, values):
    current = owner.get(prop)
    if current is None or not hasattr(current, '__len__') or len(current) != len(values):
        owner[prop] = [float(value) for value in values]


def _foot_store_pairs(obj, kind, names):
    """(hidden_pose_bone, owner_pose_bone) pairs for reverse-foot and toe helpers."""
    if kind != 'LEGS':
        return ()
    controls = foot_controls(names, obj)
    if not controls:
        return ()
    roll_name, toe_name, output_name, _original_toe = controls
    pairs = []
    output_pb = obj.pose.bones.get(output_name)
    roll_pb = obj.pose.bones.get(roll_name)
    if output_pb is not None and roll_pb is not None:
        pairs.append((output_pb, roll_pb))
    articulation = toe_articulation(obj, names)
    if articulation:
        _bend_name, basis_name, _root_toe = articulation
        basis_pb = obj.pose.bones.get(basis_name)
        toe_pb = obj.pose.bones.get(toe_name)
        if basis_pb is not None and toe_pb is not None:
            pairs.append((basis_pb, toe_pb))
    return tuple(pairs)


def has_unstored_foot_bones(obj):
    """True when reverse-foot or toe helper bones are not yet driven from their controls."""
    return any(pb.bone.get(STORE_KEY) != owner.name
               for kind, names, _target, _pole in chains(obj, 'LEGS')
               for pb, owner in _foot_store_pairs(obj, kind, names))


def install_store(obj, jobs):
    """Drive each hidden limb bone from properties on its control; move old keys there.

    Moving renames the existing F-curves, so every key, handle and
    interpolation is kept and the limb looks exactly the same afterwards.
    """
    from .. import create_animation_rig as rig
    from ...anim.fcurve_compat import get_all_action_fcurves
    if obj.animation_data is None:
        obj.animation_data_create()
    moves = {}
    for kind, names, target, pole in jobs:
        owner = obj.pose.bones.get(target)
        if owner is None:
            continue
        owner_path = owner.path_from_id()
        for name in limb_path(obj, names):
            for prefix, _label in _STORE_PREFIXES:
                pb = obj.pose.bones.get(prefix + name)
                if pb is None:
                    continue
                for attr, size, prop in stored_channels(pb):
                    # Read before driving: afterwards the bone shows the property.
                    _ensure_prop(owner, prop, list(getattr(pb, attr))[:size])
                    moves[pb.path_from_id(attr)] = _prop_path(owner, prop)
                    _drive(obj, owner_path, prop, pb, attr, size)
                if prefix == OFFSET_PREFIX:
                    for attr in ('location', 'scale'):
                        moves[pb.path_from_id(attr)] = None
                    pb.location, pb.scale = (0.0, 0.0, 0.0), (1.0, 1.0, 1.0)
                pb.bone[STORE_KEY] = target
        for pb, foot_owner in _foot_store_pairs(obj, kind, names):
            foot_owner_path = foot_owner.path_from_id()
            for attr, size, prop in stored_channels(pb):
                _ensure_prop(foot_owner, prop, list(getattr(pb, attr))[:size])
                moves[pb.path_from_id(attr)] = _prop_path(foot_owner, prop)
                _drive(obj, foot_owner_path, prop, pb, attr, size)
            pb.bone[STORE_KEY] = foot_owner.name
        end = obj.pose.bones.get(PREFIX + limb_path(obj, names)[-1])
        solve = end.constraints.get('SUB IK Solve') if end else None
        pole_pb = obj.pose.bones.get(pole)
        if solve is None or pole_pb is None:
            continue
        if not isinstance(pole_pb.get(POLE_ANGLE_PROP), float):
            pole_pb[POLE_ANGLE_PROP] = float(solve.pole_angle)
        moves[solve.path_from_id('pole_angle')] = _prop_path(pole_pb, POLE_ANGLE_PROP)
        _drive(obj, pole_pb.path_from_id(), POLE_ANGLE_PROP, solve, 'pole_angle', 1)
        end.bone[POLE_STORE_KEY] = pole
    for action in rig._iter_armature_actions(obj):
        moved = False
        existing = list(get_all_action_fcurves(action, id_type='OBJECT'))
        taken = {(curve.data_path, curve.array_index) for curve in existing}
        for curve in existing:
            if curve.data_path in moves:
                _move_curve(action, curve, moves[curve.data_path], taken)
                moved = True
        if moved:
            _relabel_match(obj, action)


_KEY_FIELDS = (('co', 2, float), ('handle_left', 2, float), ('handle_right', 2, float),
               ('interpolation', 1, int), ('easing', 1, int), ('handle_left_type', 1, int),
               ('handle_right_type', 1, int), ('type', 1, int), ('back', 1, float),
               ('amplitude', 1, float), ('period', 1, float))


def _curve_bag(action, curve):
    """Where new curves next to ``curve`` go: its channelbag, or a legacy action."""
    for layer in getattr(action, 'layers', ()):
        for strip in layer.strips:
            for bag in getattr(strip, 'channelbags', ()):
                if any(item == curve for item in bag.fcurves):
                    return bag
    return action


def _move_curve(action, curve, path, taken):
    """Copy ``curve`` to ``path`` with every key and handle, then delete it.

    A new curve keeps Blender's curve lookup current; renaming in place does not.
    """
    from ...anim.fcurve_compat import remove_fcurve
    index = curve.array_index
    if path is None or (path, index) in taken:
        remove_fcurve(action, curve, id_type='OBJECT')
        return
    bag = _curve_bag(action, curve)
    owner = bpy.utils.unescape_identifier(path.split('"]', 1)[0].split('["', 1)[1])
    old_group = curve.group.name if curve.group is not None else None
    if bag is action:
        moved = action.fcurves.new(path, index=index, action_group=owner)
    else:
        try:
            moved = bag.fcurves.new(path, index=index, group_name=owner)
        except TypeError:
            moved = bag.fcurves.new(path, index=index)
            if owner:
                group = bag.groups.get(owner) or bag.groups.new(owner)
                moved.group = group
    points = curve.keyframe_points
    moved.keyframe_points.add(len(points))
    for field, width, kind in _KEY_FIELDS:
        values = [kind(0)] * (len(points) * width)
        points.foreach_get(field, values)
        moved.keyframe_points.foreach_set(field, values)
    moved.extrapolation, moved.mute, moved.hide = curve.extrapolation, curve.mute, True
    moved.update()
    taken.add((path, index))
    remove_fcurve(action, curve, id_type='OBJECT')
    groups = getattr(bag, 'groups', None)
    emptied = groups.get(old_group) if groups is not None and old_group else None
    if emptied is not None and not list(emptied.channels):
        groups.remove(emptied)


def _relabel_match(obj, action):
    """A match made before the move is still exact, so keep it marked as matched."""
    try:
        records = json.loads(action.get(MATCH_KEY, '{}'))
    except (ValueError, TypeError):
        return
    for kind in ('ARMS', 'LEGS'):
        if records.get(kind) and records.get(kind) == _signature(obj, kind, ':4'):
            records[kind] = _signature(obj, kind)
    action[MATCH_KEY] = json.dumps(records)


def _set_pole_angle(obj, solve_owner, solve, angle):
    pole = obj.pose.bones.get(solve_owner.bone.get(POLE_STORE_KEY) or '')
    if pole is not None:
        pole[POLE_ANGLE_PROP] = float(angle)
        obj.update_tag(refresh={'OBJECT'})
    else:
        solve.pole_angle = angle


def _remove_constraint(pose_bone, name):
    con = pose_bone.constraints.get(name) if pose_bone else None
    if con is not None:
        try:
            con.driver_remove('influence')
        except (TypeError, RuntimeError):
            pass
        pose_bone.constraints.remove(con)


_PULL_OWNED = (PULL_BASE, PULL_TARGET, PULL_END, 'SUB IK Progressive Scale')


_PULL_PREFIXES = ('SUB IK Arm Pull', 'SUB IK Leg Pull')


def _pull_prefix(kind):
    return 'SUB IK Leg Pull' if kind == 'LEGS' else 'SUB IK Arm Pull'


def _drop_legacy_pull(pull):
    for con in list(pull.constraints):
        if con.name not in _PULL_OWNED and not con.name.startswith(_PULL_PREFIXES):
            _remove_constraint(pull, con.name)


def _clear_pull(pull):
    for con in list(pull.constraints):
        try:
            con.driver_remove('influence')
        except (TypeError, RuntimeError):
            pass
        pull.constraints.remove(con)


def _wire_stretch(obj, kind, names, target, path, pull, index, bend_fraction, distances):
    weight = distances[index] / distances[-1] if distances[-1] > 1e-8 else index / (len(path) - 1)
    for label, subtarget, sign in (
            (PULL_TARGET, endpoint_target(obj, names, target), 1.0),
            (PULL_END, PREFIX + path[-1], -1.0)):
        # A zero weight contributes nothing at any influence.
        if abs(weight) < 1e-8:
            _remove_constraint(pull, label)
            continue
        con = pull.constraints.get(label) or pull.constraints.new('TRANSFORM')
        con.name = label
        con.target, con.subtarget = obj, subtarget
        con.target_space = con.owner_space = 'POSE'
        con.map_from = con.map_to = 'LOCATION'
        con.mix_mode = 'ADD'
        con.use_motion_extrapolate = True
        endpoint = index == len(path) - 1
        weight_term = None if endpoint else follow_weight(weight, bend_fraction)
        for axis in 'xyz':
            setattr(con, 'from_min_' + axis, 0.0)
            setattr(con, 'from_max_' + axis, 1.0)
            setattr(con, 'to_min_' + axis, 0.0)
            setattr(con, 'to_max_' + axis, sign * (1.0 if weight_term else weight))
        _stretch_chain_driver(obj, con, kind, endpoint, weight_term)
        con.mute = False


def _wire_progressive_scale(obj, kind, names, target, path, pull, index, distances):
    con = pull.constraints.get('SUB IK Progressive Scale') or pull.constraints.new('COPY_SCALE')
    con.name = 'SUB IK Progressive Scale'
    con.target, con.subtarget = obj, endpoint_target(obj, names, target)
    con.target_space = con.owner_space = 'POSE'
    weight = distances[index] / distances[-1] if distances[-1] > 1e-8 else index / (len(path) - 1)
    driver = con.driver_add('influence').driver
    driver.type = 'SCRIPTED'
    for var in list(driver.variables):
        driver.variables.remove(var)
    var = driver.variables.new()
    var.name, var.type = 'amount', 'SINGLE_PROP'
    var.targets[0].id_type = 'ARMATURE'
    var.targets[0].id = obj.data
    var.targets[0].data_path = 'sub_ik_progressive_scale_' + kind.lower()
    driver.expression = f'amount * {weight!r}'


def wire(obj):
    """Connect each limb: FK bone <- pose chain <- solver, plus only the features in use.

    Without Stretch or Progressive Scale a limb bone has exactly one IK
    constraint. Turning a feature on routes that limb through its hidden pull
    bones, which carry the feature constraints.
    """
    from ..create_animation_rig import _ensure_constraint_influence_driver, _limb_switch_prop
    wire_end_controls(obj)
    for kind, names, target, pole in chains(obj):
        path = limb_path(obj, names)
        used = features(obj, kind, pole)
        via_pull = used['stretch'] or used['scale'] or used['pull']
        for name in path:
            solver = obj.pose.bones.get(PREFIX + name)
            if solver:
                solver.driver_remove('ik_stretch')
                solver.ik_stretch = 0.0
        solve = solve_bone(obj, names).constraints.get('SUB IK Solve')
        if solve:
            solve.use_stretch = False
        distances = [0.0]
        for first, second in zip(path, path[1:]):
            distances.append(distances[-1] + (
                obj.data.bones[second].head_local - obj.data.bones[first].head_local).length)
        bend = bend_name(obj, names)
        bend_fraction = (distances[path.index(bend)] / distances[-1]
                         if bend in path and distances[-1] > 1e-8 else None)
        for index, name in enumerate(path):
            source = obj.pose.bones[name]
            posed = obj.pose.bones.get(POSE_PREFIX + name)
            pull = obj.pose.bones.get(PULL_PREFIX + name)
            blend = source.constraints.get(OUTPUT)
            if posed is None or blend is None:
                continue
            rotation = posed.constraints.get(POSE_ROTATION) or posed.constraints.new('COPY_ROTATION')
            rotation.name = POSE_ROTATION
            offset = OFFSET_PREFIX + name
            rotation.target = obj
            rotation.subtarget = offset if offset in obj.pose.bones else PREFIX + name
            rotation.target_space = rotation.owner_space = 'POSE'
            rotation.mix_mode = 'REPLACE'
            if index == len(path) - 1:
                # The solver end takes the hand/foot control's scale; pass it on to the real bone.
                scale = posed.constraints.get(POSE_SCALE) or posed.constraints.new('COPY_SCALE')
                scale.name = POSE_SCALE
                scale.target, scale.subtarget = obj, PREFIX + name
                scale.target_space = scale.owner_space = 'POSE'
            else:
                _remove_constraint(posed, POSE_SCALE)
            if kind == 'ARMS' and name == bend and pole in obj.pose.bones:
                pole_rot = posed.constraints.get(POLE_ROTATION) or posed.constraints.new('COPY_ROTATION')
                pole_rot.name = POLE_ROTATION
                pole_rot.target, pole_rot.subtarget = obj, pole
                pole_rot.target_space, pole_rot.owner_space = 'LOCAL', 'POSE'
                pole_rot.mix_mode = 'BEFORE'
                pole_rot.influence = 1.0
                rot_idx = list(posed.constraints).index(rotation)
                pole_rot_idx = list(posed.constraints).index(pole_rot)
                if pole_rot_idx < rot_idx:
                    posed.constraints.move(pole_rot_idx, rot_idx)
                pole_scale = posed.constraints.get(POLE_SCALE) or posed.constraints.new('COPY_SCALE')
                pole_scale.name = POLE_SCALE
                pole_scale.target, pole_scale.subtarget = obj, pole
                pole_scale.target_space = pole_scale.owner_space = 'LOCAL'
                pole_scale.use_offset = True
                pole_scale.influence = 1.0
            else:
                _remove_constraint(posed, POLE_ROTATION)
                _remove_constraint(posed, POLE_SCALE)
            if pull is not None and via_pull:
                _drop_legacy_pull(pull)
                base = pull.constraints.get(PULL_BASE) or pull.constraints.new('COPY_TRANSFORMS')
                base.name = PULL_BASE
                base.target, base.subtarget = obj, posed.name
                base.target_space = base.owner_space = 'POSE'
                base.influence = 1.0
                pull.constraints.move(list(pull.constraints).index(base), 0)
                if used['stretch']:
                    _wire_stretch(obj, kind, names, target, path, pull, index, bend_fraction, distances)
                else:
                    _remove_constraint(pull, PULL_TARGET)
                    _remove_constraint(pull, PULL_END)
                if used['scale'] and index < len(path) - 1:
                    _wire_progressive_scale(obj, kind, names, target, path, pull, index, distances)
                else:
                    _remove_constraint(pull, 'SUB IK Progressive Scale')
                blend.subtarget = pull.name
            else:
                if pull is not None:
                    _clear_pull(pull)
                blend.subtarget = posed.name
            _ensure_constraint_influence_driver(obj, source, blend, _limb_switch_prop(kind))
            blend.mute = False
        pole_pb = obj.pose.bones[pole]
        pole_pb.lock_rotation = (False, False, False)
        if kind == 'ARMS':
            pole_pb.lock_location = (False, False, False)
            pole_pb.lock_scale = (False, False, False)
        if solve:
            solve.pole_subtarget = pole
    wire_arm_pulls(obj)
    from . import ik_floor_contact, ik_pin
    ik_floor_contact.rewire(obj)
    ik_pin.refresh_sources(obj)


def _animated(id_data, path):
    """True when ``path`` on ``id_data`` has keys or a driver in its active action."""
    from ...anim.fcurve_compat import get_all_action_fcurves
    anim = getattr(id_data, 'animation_data', None)
    if anim is None:
        return False
    if anim.drivers.find(path) is not None:
        return True
    id_type = 'ARMATURE' if isinstance(id_data, bpy.types.Armature) else 'OBJECT'
    return anim.action is not None and any(
        curve.data_path == path for curve in get_all_action_fcurves(anim.action, id_type=id_type))


def _feature(obj, prop):
    return bool(getattr(obj.data, prop, 0.0)) or _animated(obj.data, prop)


def features(obj, kind, pole):
    """Which optional limb features need constraints; everything else stays unbuilt."""
    k = kind.lower()
    stretch = _feature(obj, 'sub_ik_stretch_' + k)
    chain = stretch and _feature(obj, 'sub_ik_stretch_chain_' + k)
    scale = _feature(obj, 'sub_ik_progressive_scale_' + k)
    pull = False
    prop = PULL_PROPERTIES.get(kind)
    if prop and (kind == 'ARMS' or chain) and pole in obj.data.bones:
        bone = obj.data.bones[pole]
        pull = (float(getattr(bone, prop, 0.0)) > 0.0
                or _animated(obj.data, bone.path_from_id() + '.' + prop))
    return {'stretch': stretch, 'chain': chain, 'scale': scale, 'pull': pull}


def _basis(pose_bone, world, parent_world):
    """``matrix_basis`` placing ``pose_bone`` at ``world`` under a known parent pose."""
    bone = pose_bone.bone
    parent = bone.parent
    if parent is None:
        return bone.convert_local_to_pose(world, bone.matrix_local, invert=True)
    return bone.convert_local_to_pose(world, bone.matrix_local, parent_matrix=parent_world,
                                      parent_matrix_local=parent.matrix_local, invert=True)


def _world(pose_bone, basis, parent_world):
    bone = pose_bone.bone
    parent = bone.parent
    if parent is None:
        return bone.convert_local_to_pose(basis, bone.matrix_local)
    return bone.convert_local_to_pose(basis, bone.matrix_local, parent_matrix=parent_world,
                                      parent_matrix_local=parent.matrix_local)


def _rest_relation(obj, ancestor, name):
    """World of ``name`` per unit ancestor world, with every basis between them at rest."""
    bones = obj.data.bones
    return bones[ancestor].matrix_local.inverted_safe() @ bones[name].matrix_local


def _plans(obj, jobs):
    plans = []
    for kind, names, target, pole in jobs:
        path = limb_path(obj, names)
        root_parent = obj.data.bones[path[0]].parent
        foot = foot_controls(names, obj) if kind == 'LEGS' else None
        if foot and not all(name in obj.pose.bones for name in foot):
            foot = None
        plans.append({
            'kind': kind, 'names': names, 'target': target, 'pole': pole, 'path': path,
            'parent': root_parent.name if root_parent else None,
            'goal': endpoint_target(obj, names, target),
            'foot': foot,
            'articulation': toe_articulation(obj, names) if foot else None,
            'bend': bend_name(obj, names),
            # Without use_tail the IK pulls the tail of the bone above the end, not the end's head.
            'reach': obj.data.bones[path[-2]].length,
            'length': max(_chain_rest_length(obj, path), 1e-6),
            'forward': _pole_geometry(obj, names, kind),
        })
    return plans


def _plan_sample_names(plans):
    names = []
    for plan in plans:
        names.extend(plan['path'])
        if plan['parent']:
            names.append(plan['parent'])
        if plan['foot']:
            names.append(plan['foot'][3])
        if plan['articulation']:
            names.append(plan['articulation'][2])
    return list(dict.fromkeys(names))


def _aimed(head, rotation, offset, toward):
    """Bone at ``head`` turned the least amount, and scaled uniformly, so the point
    ``offset`` (bone space, unscaled) lands on ``toward``. Twist about it is kept."""
    current = rotation.to_matrix() @ offset
    wanted = toward - head
    if current.length < 1e-8 or wanted.length < 1e-8:
        return Matrix.LocRotScale(head, rotation, None)
    turn = current.rotation_difference(wanted)
    scale = wanted.length / current.length
    return Matrix.LocRotScale(head, turn @ rotation, Vector((scale, scale, scale)))


def _solver_chain(obj, plan, fk):
    """FK bases for the pose chain, solver bases, and where the solver bones end up.

    Blender's IK ignores pose location inside the chain. When FK slides the
    elbow/knee or hand/foot with location keys, each solver bone is turned and
    scaled so its child starts exactly where the FK child does; without slides
    it is the FK pose itself. The solver then passes through the visible
    joints, so the controls sit on the visible hand/foot. The offset bones key
    the rotation back to FK, and the pose chain re-adds the FK location keys,
    which keeps the visible limb 1:1.
    """
    path, parent = plan['path'], plan['parent']
    bones = obj.data.bones
    bases, worlds = {}, {}
    above = fk.get(parent) if parent else None
    head = fk[path[0]].translation
    for index, name in enumerate(path):
        fk_basis = _basis(obj.pose.bones[name], fk[name], fk[path[index - 1]] if index else above)
        bases[name] = [fk_basis, None]
        rotation = fk[name].to_quaternion()
        if index < len(path) - 1:
            child = path[index + 1]
            offset = (bones[name].matrix_local.inverted_safe() @ bones[child].head_local)
            worlds[name] = _aimed(head, rotation, offset, fk[child].translation)
            head = worlds[name] @ offset
        else:
            worlds[name] = Matrix.LocRotScale(head, rotation, fk[name].to_scale())
    nudged = _nudge_straight(plan, worlds, _forward_world(plan, fk))
    for index, name in enumerate(path):
        solver = obj.pose.bones[PREFIX + name]
        basis = _basis(solver, worlds[name], worlds[path[index - 1]] if index else above)
        if index:
            basis.translation = (0.0, 0.0, 0.0)
        bases[name][1] = basis
        # Offset bones share the solver rest, so this rotation turns the solver back into FK.
        offset = worlds[name].to_quaternion().inverted() @ fk[name].to_quaternion()
        bases[name].append(Matrix.LocRotScale(None, offset, None))
    return {name: tuple(value) for name, value in bases.items()}, worlds, nudged


# Below this bend (fraction of limb length) a limb counts as straight; the solver
# seed is then bent this far toward the rig's knee-forward / elbow-back side.
_STRAIGHT = 0.01
_NUDGE = 0.001


def _nudge_straight(plan, worlds, forward):
    """Give a near-straight solver seed a tiny bend toward the pole side, in place.

    Only the hidden solver keys change. FK bones and their keys are never
    touched; the IK result on these frames differs from FK by about the nudge.
    """
    if forward is None or plan['bend'] not in plan['path'][1:-1]:
        return False
    axis, offset = _bend_offset(worlds, plan)
    if axis is None or offset.length >= plan['length'] * _STRAIGHT:
        return False
    side = forward - axis * forward.dot(axis)
    if side.length < 1e-8:
        return False
    side.normalize()
    # Keep any bend already on the pole side; only drop sideways noise or a wrong-side bend.
    bent = side * max(offset.dot(side), plan['length'] * _NUDGE)
    if (bent - offset).length < plan['length'] * 1e-6:
        return False
    path = plan['path']
    split = path.index(plan['bend'])
    root = worlds[path[0]].translation.copy()
    joint = worlds[plan['bend']].translation.copy()
    effector = _effector(worlds, plan)
    wanted = root + axis * axis.dot(joint - root) + bent
    first = (joint - root).rotation_difference(wanted - root).to_matrix().to_4x4()
    swing = Matrix.Translation(root) @ first @ Matrix.Translation(-root)
    moved_joint = swing @ joint
    moved_effector = swing @ effector
    second = (moved_effector - moved_joint).rotation_difference(effector - moved_joint).to_matrix().to_4x4()
    fold = Matrix.Translation(moved_joint) @ second @ Matrix.Translation(-moved_joint)
    for index, name in enumerate(path[:-1]):
        worlds[name] = (swing if index < split else fold @ swing) @ worlds[name]
    return True


def _effector(worlds, plan):
    return worlds[plan['path'][-2]] @ Vector((0.0, plan['reach'], 0.0))


def _bend_offset(worlds, plan):
    path = plan['path']
    root, tip = worlds[path[0]].translation, _effector(worlds, plan)
    axis = tip - root
    if axis.length < 1e-8:
        return None, None
    axis.normalize()
    offset = worlds[plan['bend']].translation - root
    offset -= axis * offset.dot(axis)
    return axis, offset


def _up_axis(worlds, plan, angle, axis):
    # Blender's pole reference: the root's X axis turned by pole_angle around its Y.
    rotation = worlds[plan['path'][0]].to_3x3()
    up = rotation.col[0] * math.cos(angle) + rotation.col[2] * math.sin(angle)
    return up - axis * up.dot(axis)


def _exact_angle(worlds, plan, axis, direction):
    """Pole angle whose reference axis points along ``direction`` (perpendicular to ``axis``)."""
    rotation = worlds[plan['path'][0]].to_3x3()
    x_axis, z_axis = rotation.col[0], rotation.col[2]
    normal = axis.cross(direction)
    angle = math.atan2(-x_axis.dot(normal), z_axis.dot(normal))
    if (x_axis * math.cos(angle) + z_axis * math.sin(angle)).dot(direction) < 0.0:
        angle += math.pi
    return angle


def _bend_angle(worlds, plan):
    axis, offset = _bend_offset(worlds, plan)
    if offset is None or offset.length < 1e-6:
        return None
    return _exact_angle(worlds, plan, axis, offset.normalized())


def fit_pole_angle(chains, plan, preferred=None):
    """One pole angle per limb and action.

    Start where the knee or elbow points on average, then tilt only as far as
    needed so the pole reference never lines up with the root-to-tip axis,
    where a small pole move would spin the limb.
    """
    total = Vector((0.0, 0.0))
    for worlds in chains:
        angle = _bend_angle(worlds, plan)
        if angle is not None:
            total += Vector((math.cos(angle), math.sin(angle)))
    front = math.atan2(total.y, total.x) if total.length > 1e-8 else 0.0

    def worst(angle):
        lengths = []
        for worlds in chains:
            axis, _offset = _bend_offset(worlds, plan)
            if axis is not None:
                lengths.append(_up_axis(worlds, plan, angle, axis).length)
        return min(lengths, default=1.0)

    if preferred is not None and worst(preferred) >= _MIN_UP:
        return preferred
    best = (worst(front), front)
    for degrees in range(5, 95, 5):
        if best[0] >= _MIN_UP:
            break
        for sign in (1, -1):
            angle = front + sign * math.radians(degrees)
            best = max(best, (worst(angle), angle))
    return math.atan2(math.sin(best[1]), math.cos(best[1]))


def _forward_world(plan, fk):
    if plan['forward'] is None:
        return None
    forward, parent_inverse = plan['forward']
    parent = fk.get(plan['parent']) if plan['parent'] else None
    space = parent @ parent_inverse if parent is not None else Matrix.Identity(4)
    return space.to_3x3() @ forward


def _pole_world(obj, plan, worlds, angle, at_bend):
    path = plan['path']
    axis, offset = _bend_offset(worlds, plan)
    if axis is None:
        return None
    orientation = obj.data.bones[plan['pole']].matrix_local.to_3x3().to_4x4()
    if at_bend:
        # Arm Pull pulls toward the pole, so it must sit on the elbow to add nothing.
        return Matrix.Translation(worlds[plan['bend']].translation) @ orientation
    up = _up_axis(worlds, plan, angle, axis)
    if up.length < 1e-6:
        up = offset if offset is not None and offset.length > 1e-6 else axis.orthogonal()
    root = worlds[path[0]].translation
    along = axis * axis.dot(worlds[plan['bend']].translation - root)
    distance = max(plan['length'], 0.5)
    return Matrix.Translation(root + along + up.normalized() * distance) @ orientation


def _write_match(obj, plans, samples, writer):
    """Stash solver, pose chain and control keys that reproduce the sampled FK pose."""
    frames = sorted(samples)
    pose_bones = obj.pose.bones
    nudged_frames = set()
    for plan in plans:
        path = plan['path']
        solved = {}
        for frame in frames:
            bases, worlds, nudged = _solver_chain(obj, plan, samples[frame])
            solved[frame] = (bases, worlds)
            if nudged:
                nudged_frames.add(frame)
        owner = solve_bone(obj, plan['names'])
        solve = owner.constraints['SUB IK Solve']
        at_bend = features(obj, plan['kind'], plan['pole'])['pull']
        # A one-frame match keeps the limb's angle when it works, so neighbours stay put.
        preferred = solve.pole_angle if len(frames) == 1 and owner.get(FITTED_KEY) else None
        angle = 0.0 if at_bend else fit_pole_angle([solved[f][1] for f in frames], plan, preferred)
        target = pose_bones[plan['target']]
        target.rotation_mode = 'QUATERNION'
        # Reverse feet aim the solver at FootTarget, a child of FootIK.
        goal_to_target = _rest_relation(obj, plan['goal'], plan['target'])
        pole = pose_bones[plan['pole']]
        pole_path = solve.path_from_id('pole_angle')
        pole_group = PREFIX + path[-1]
        bone_triples = [
            (name, pose_bones[PREFIX + name], pose_bones[POSE_PREFIX + name],
             pose_bones.get(OFFSET_PREFIX + name))
            for name in path
        ]
        foot = plan['foot']
        foot_ctx = None
        if foot:
            roll, toe, output, fk_toe = foot
            toe_pb = pose_bones[toe]
            toe_rel = _rest_relation(obj, plan['target'], toe_pb.parent.name)
            art_ctx = None
            articulation = plan['articulation']
            if articulation:
                bend, basis_name, root_toe = articulation
                basis_pb = pose_bones[basis_name]
                art_ctx = (
                    pose_bones[bend], basis_pb, root_toe,
                    _rest_relation(obj, plan['target'], basis_pb.parent.name),
                )
            foot_ctx = (pose_bones[roll], pose_bones[output], toe_pb, fk_toe, toe_rel, art_ctx)
        identity = Matrix.Identity(4)
        for frame in frames:
            fk = samples[frame]
            bases, worlds = solved[frame]
            for name, solver_pb, pose_pb, offset_pb in bone_triples:
                fk_basis, solver_basis, offset_basis = bases[name]
                writer.stash_matrix_basis(solver_pb, frame, solver_basis)
                writer.stash_matrix_basis(pose_pb, frame, fk_basis)
                if offset_pb is not None:
                    writer.stash_matrix_basis(offset_pb, frame, offset_basis)
            goal = fk[path[-1]].copy()
            goal.translation = _effector(worlds, plan)
            placement = goal @ goal_to_target
            writer.stash_matrix_basis(target, frame, _basis(target, placement, None))
            if at_bend:
                bent = _bend_angle(worlds, plan)
                angle = bent if bent is not None else angle
            writer.stash_channel(pole_path, 0, frame, angle, pole_group)
            pole_world = _pole_world(obj, plan, worlds, angle, at_bend)
            if pole_world is not None:
                writer.stash_matrix_basis(pole, frame, _basis(pole, pole_world, None))
            if foot_ctx is None:
                continue
            roll_pb, output_pb, toe_pb, fk_toe, toe_rel, art_ctx = foot_ctx
            # The goal hangs off the roll at rest; a stray pose there would move the solve.
            writer.stash_matrix_basis(roll_pb, frame, identity)
            writer.stash_matrix_basis(output_pb, frame, identity)
            writer.stash_matrix_basis(toe_pb, frame, _basis(toe_pb, fk[fk_toe], placement @ toe_rel))
            if art_ctx is not None:
                bend_pb, basis_pb, root_toe, basis_rel = art_ctx
                writer.stash_matrix_basis(bend_pb, frame, identity)
                writer.stash_matrix_basis(basis_pb, frame, _basis(basis_pb, fk[root_toe], placement @ basis_rel))
        _set_pole_angle(obj, owner, solve, angle)
        owner[FITTED_KEY] = True
    return nudged_frames


def _uniform_positive_matrix(matrix, tol=1e-4):
    """True when the upper-left 3x3 is a uniform positive-scale rotation (no shear)."""
    m3 = matrix.to_3x3()
    c0, c1, c2 = m3.col[0], m3.col[1], m3.col[2]
    l0, l1, l2 = c0.length, c1.length, c2.length
    if l0 < 1e-5 or abs(l0 - l1) > tol * l0 or abs(l0 - l2) > tol * l0:
        return False
    s2 = l0 * l0
    if abs(c0.dot(c1)) > tol * s2 or abs(c0.dot(c2)) > tol * s2 or abs(c1.dot(c2)) > tol * s2:
        return False
    return m3.determinant() > 0.0


_KNOWN_SOLVER_CONSTRAINTS = frozenset({'SUB IK Solve', 'SUB IK End Rotation', 'SUB IK End Scale'})
_OBJECT_SCALE_PATHS = frozenset({'scale', 'delta_scale'})


def _can_skip_refine(obj, plans, samples):
    """True only when Blender's IK solve is guaranteed to land on the analytic seed.

    Declines on non-uniform object/parent/limb scale, non-FULL inherit_scale,
    Arm/Leg Pull, Progressive Scale, custom 3+ bone chains, IK limits/locks/
    stiffness, active NLA/Animation Layers, or custom solver constraints.
    """
    if obj.pose.ik_solver != 'LEGACY' or obj.pose.use_auto_ik:
        return False
    if not (_uniform_positive_matrix(obj.matrix_basis) and _uniform_positive_matrix(obj.matrix_world)):
        return False
    anim = obj.animation_data
    if anim is not None:
        if anim.use_nla and any(not t.mute for t in anim.nla_tracks):
            return False
        if anim.action is not None:
            from ...anim.fcurve_compat import get_all_action_fcurves
            if any(not fc.mute and fc.data_path in _OBJECT_SCALE_PATHS
                   for fc in get_all_action_fcurves(anim.action, id_type='OBJECT')):
                return False
        if any(fc.data_path in _OBJECT_SCALE_PATHS for fc in anim.drivers):
            return False
    pose_bones = obj.pose.bones
    check_names = set()
    for plan in plans:
        path = plan['path']
        if len(path) != 3:
            return False
        used = features(obj, plan['kind'], plan['pole'])
        if used['pull'] or used['scale']:
            return False
        solve = solve_bone(obj, plan['names']).constraints.get('SUB IK Solve')
        if solve is None or solve.mute or solve.influence != 1.0 or solve.use_stretch:
            return False
        if plan['parent']:
            check_names.add(plan['parent'])
        for index, name in enumerate(path):
            check_names.add(name)
            solver = pose_bones[PREFIX + name]
            expected_inherit = ('FULL',) if index == 0 else ('NONE', 'FULL')
            if solver.bone.inherit_scale not in expected_inherit or not solver.bone.use_inherit_rotation:
                return False
            if (solver.lock_ik_x or solver.lock_ik_y or solver.lock_ik_z
                    or solver.use_ik_limit_x or solver.use_ik_limit_y or solver.use_ik_limit_z
                    or solver.ik_stiffness_x != 0.0 or solver.ik_stiffness_y != 0.0
                    or solver.ik_stiffness_z != 0.0):
                return False
            for con in solver.constraints:
                if con.name not in _KNOWN_SOLVER_CONSTRAINTS:
                    if not con.mute:
                        return False
                elif index == len(path) - 1 and (con.mute or con.influence != 1.0):
                    return False
        if plan['foot']:
            for cname in plan['foot'][:3]:
                cb = pose_bones.get(cname)
                if cb is None or cb.bone.inherit_scale != 'FULL':
                    return False
                if any(not con.mute for con in cb.constraints):
                    return False
    for fk in samples.values():
        for name in check_names:
            if not _uniform_positive_matrix(fk[name]):
                return False
    return True


def _refine_match_samples(context, obj, plans, samples, nudged_frames, interpolation='LINEAR'):
    """Select which frames actually need evaluated offset refinement, then refine."""
    from ...anim import fcurve_bulk
    if _can_skip_refine(obj, plans, samples):
        if not nudged_frames:
            return
        subset = {f: samples[f] for f in nudged_frames if f in samples}
        if not subset:
            return
    else:
        subset = samples
    refined = _StoredSink(obj, fcurve_bulk.PoseKeyWriter(obj, interpolation=interpolation))
    _refine_offsets(context, obj, plans, subset, writer=refined)
    refined.flush()


def _refine_offsets(context, obj, plans, samples, writer=None):
    """Re-key offset bones from the evaluated solve.

    Blender's IK can land a hair away from its seed (up to about 0.05 degrees
    on aimed or stretched segments); reading where it actually landed keeps
    the visible limb 1:1.
    """
    scene = context.scene
    sink = writer or _StoredSink(obj)
    for frame in sorted(samples):
        if writer is not None:
            scene.frame_set(frame)
        context.view_layer.update()
        for plan in plans:
            fk = samples[frame]
            for name in plan['path']:
                offset = obj.pose.bones.get(OFFSET_PREFIX + name)
                if offset is None:
                    continue
                solved = obj.pose.bones[PREFIX + name].matrix.to_quaternion()
                basis = Matrix.LocRotScale(None, solved.inverted() @ fk[name].to_quaternion(), None)
                sink.stash_matrix_basis(offset, frame, basis)


def _owned_match_bones(plans):
    owned = set()
    for plan in plans:
        owned.update(prefix + name for name in plan['path'] for prefix in (PREFIX, POSE_PREFIX, OFFSET_PREFIX))
        owned.update((plan['target'], plan['pole']))
        if plan['foot']:
            owned.update(plan['foot'][:3])
        if plan['articulation']:
            owned.update(plan['articulation'][:2])
    return owned


def _linear_match_curves(obj, plans, relinearize=True):
    from ...anim import fcurve_bulk
    from ...anim.fcurve_compat import get_all_action_fcurves
    action = obj.animation_data.action if obj.animation_data else None
    if action is None:
        return
    paths = tuple(obj.pose.bones[name].path_from_id() + '.'
                  for name in sorted(_owned_match_bones(plans)) if name in obj.pose.bones)
    stored = _stored_paths(obj, plans)
    angles = {solve_bone(obj, plan['names']).constraints['SUB IK Solve'].path_from_id('pole_angle')
              for plan in plans}
    for curve in get_all_action_fcurves(action, id_type='OBJECT'):
        if curve.data_path.startswith(stored):
            if relinearize:
                fcurve_bulk.set_interpolation(curve, 'LINEAR')
            # Kept out of the Graph Editor so they do not crowd the control's own curves.
            curve.hide = True
        elif relinearize and (curve.data_path.startswith(paths) or curve.data_path in angles):
            fcurve_bulk.set_interpolation(curve, 'LINEAR')


def _plan_store_owners(plan):
    owners = [plan['target'], plan['pole']]
    if plan['foot']:
        owners.extend(plan['foot'][:2])
    if plan['articulation']:
        owners.append(plan['articulation'][0])
    return owners


def _stored_paths(obj, plans):
    return tuple(obj.pose.bones[name].path_from_id() + '["' + STORE_PROP_PREFIX
                 for plan in plans for name in _plan_store_owners(plan) if name in obj.pose.bones)


class _StoredSink:
    """Sends hidden-bone channels to their control's properties.

    With a key writer they are keyed there; without one (an unkeyed match)
    the property values are set, which the drivers pass on to the bones.
    """

    def __init__(self, obj, writer=None):
        self.obj, self.writer = obj, writer
        self.poles = {}
        self._meta = {}
        for pb in obj.pose.bones:
            pole = obj.pose.bones.get(pb.bone.get(POLE_STORE_KEY) or '')
            solve = pb.constraints.get('SUB IK Solve')
            if pole is not None and solve is not None:
                self.poles[solve.path_from_id('pole_angle')] = (
                    pole, _prop_path(pole, POLE_ANGLE_PROP), pole.name)

    def _bone_meta(self, pose_bone):
        name = pose_bone.name
        meta = self._meta.get(name)
        if meta is not None:
            return meta
        owner = store_owner(self.obj, pose_bone)
        if owner is None:
            meta = (None, None, ())
        else:
            ch = tuple(
                (attr, prop, _prop_path(owner, prop), attr == 'rotation_quaternion')
                for attr, _size, prop in stored_channels(pose_bone)
            )
            meta = (owner, owner.name, ch)
        self._meta[name] = meta
        return meta

    def stash_matrix_basis(self, pose_bone, frame, basis):
        owner, owner_name, channels = self._bone_meta(pose_bone)
        if owner is None:
            if self.writer is None:
                pose_bone.matrix_basis = basis
            else:
                self.writer.stash_matrix_basis(pose_bone, frame, basis)
            return
        location, rotation, scale = basis.decompose()
        rot_mode = pose_bone.rotation_mode
        for attr, prop, path, is_quat in channels:
            values = _channel_values(attr, rot_mode, location, rotation, scale)
            if self.writer is None:
                owner[prop] = values
                # Setting an ID property sends no update, so the drivers would not re-read it.
                self.obj.update_tag(refresh={'OBJECT'})
            else:
                self.writer.stash_vector(path, frame, values, owner_name, quaternion=is_quat)

    def stash_channel(self, data_path, index, frame, value, group=''):
        pole_entry = self.poles.get(data_path)
        if self.writer is None:
            if pole_entry is not None:
                pole_entry[0][POLE_ANGLE_PROP] = float(value)
                self.obj.update_tag(refresh={'OBJECT'})
            return
        if pole_entry is not None:
            data_path, group = pole_entry[1], pole_entry[2]
        self.writer.stash_channel(data_path, index, frame, value, group)

    def flush(self):
        return self.writer.flush() if self.writer is not None else 0


def _num(value):
    return repr(round(value, 6))


def follow_position(bend_fraction):
    """Where the bend sits along the stretch, as a driver term of ``follow``.

    0.5 keeps the rest-length proportion; 0 holds the bend at the root, 1 at the end.
    """
    return (f'(min(2*follow,1)*{_num(bend_fraction)}'
            f'+max(2*follow-1,0)*{_num(1.0 - bend_fraction)})')


def follow_weight(weight, bend_fraction):
    """Stretch share of one chain bone, remapped so the bend lands at ``follow_position``."""
    if bend_fraction is None or not 1e-6 < bend_fraction < 1.0 - 1e-6 or weight < 1e-8:
        return None
    position = follow_position(bend_fraction)
    if weight <= bend_fraction + 1e-9:
        return f'{_num(weight / bend_fraction)}*{position}'
    return f'(1-{_num((1.0 - weight) / (1.0 - bend_fraction))}*(1-{position}))'


def _stretch_chain_driver(obj, constraint, kind, endpoint, weight_term=None):
    driver = constraint.driver_add('influence').driver
    driver.type = 'SCRIPTED'
    for variable in list(driver.variables):
        driver.variables.remove(variable)
    props = [('stretch', 'sub_ik_stretch_' + kind.lower())]
    chain_prop = 'sub_ik_stretch_chain_' + kind.lower()
    if hasattr(obj.data, chain_prop):
        props.append(('chain', chain_prop))
    follow_prop = FOLLOW_PROPERTY + kind.lower()
    if weight_term and len(props) == 2 and hasattr(obj.data, follow_prop):
        props.append(('follow', follow_prop))
    for variable_name, prop in props:
        variable = driver.variables.new()
        variable.name, variable.type = variable_name, 'SINGLE_PROP'
        variable.targets[0].id_type = 'ARMATURE'
        variable.targets[0].id = obj.data
        variable.targets[0].data_path = prop
    if endpoint:
        driver.expression = 'stretch'
    elif len(props) == 3:
        driver.expression = 'stretch * chain * ' + weight_term
    else:
        driver.expression = 'stretch * chain' if len(props) == 2 else '0'


def _arm_pull_driver(obj, constraint, pole, position=None, kind='ARMS', require_stretch=True):
    driver = constraint.driver_add('influence').driver
    driver.type = 'SCRIPTED'
    for variable in list(driver.variables):
        driver.variables.remove(variable)
    k = kind.lower()
    inputs = [('pull', obj.data.bones[pole].path_from_id() + '.' + PULL_PROPERTIES[kind])]
    if require_stretch:
        inputs.extend((
            ('stretch', 'sub_ik_stretch_' + k),
            ('chain', 'sub_ik_stretch_chain_' + k),
        ))
    if position is not None:
        inputs.append(('follow', FOLLOW_PROPERTY + k))
    for variable_name, data_path in inputs:
        variable = driver.variables.new()
        variable.name, variable.type = variable_name, 'SINGLE_PROP'
        variable.targets[0].id_type = 'ARMATURE'
        variable.targets[0].id = obj.data
        variable.targets[0].data_path = data_path
    base = 'pull * stretch * chain' if require_stretch else 'pull'
    driver.expression = base + (' * ' + position if position else '')


def _wire_pull_aims(obj, path, bend_index, pole, kind='ARMS'):
    """Keep each pulled bone before the bend pointing at the next one, so its tail follows."""
    aim_name = _pull_prefix(kind) + ' Aim'
    for index, name in enumerate(path[:-1]):
        pull = obj.pose.bones.get(PULL_PREFIX + name)
        if pull is None:
            continue
        con = pull.constraints.get(aim_name)
        if index >= bend_index or PULL_PREFIX + path[index + 1] not in obj.pose.bones:
            if con is not None:
                con.driver_remove('influence')
                pull.constraints.remove(con)
            continue
        con = con or pull.constraints.new('DAMPED_TRACK')
        con.name = aim_name
        con.target, con.subtarget = obj, PULL_PREFIX + path[index + 1]
        con.head_tail = 0.0
        con.track_axis = 'TRACK_Y'
        pull.constraints.move(list(pull.constraints).index(con), len(pull.constraints) - 1)
        # Scales with the pull, so a zero pull leaves the matched pose untouched.
        _arm_pull_driver(obj, con, pole, kind=kind, require_stretch=(kind != 'ARMS'))
        con.mute = False


def wire_arm_pulls(obj):
    """Distribute each arm/leg pole's independently controlled positional pull."""
    for kind, names, target, pole in chains(obj, 'BOTH'):
        path = limb_path(obj, names)
        middle = bend_name(obj, names)
        if middle not in path or pole not in obj.pose.bones:
            continue
        if not features(obj, kind, pole)['pull']:
            for name in path:
                pull = obj.pose.bones.get(PULL_PREFIX + name)
                for con in list(pull.constraints) if pull else ():
                    if con.name.startswith(_PULL_PREFIXES):
                        _remove_constraint(pull, con.name)
            continue
        bend_index = path.index(middle)
        distances = [0.0]
        for first, second in zip(path, path[1:]):
            distances.append(distances[-1] + (
                obj.data.bones[second].head_local - obj.data.bones[first].head_local).length)
        total, bend_distance = distances[-1], distances[bend_index]
        bend_fraction = bend_distance / total if total > 1e-8 else bend_index / (len(path) - 1)
        k = kind.lower()
        position = (follow_position(bend_fraction)
                    if hasattr(obj.data, FOLLOW_PROPERTY + k) and 1e-6 < bend_fraction < 1 - 1e-6
                    else None)
        _wire_pull_aims(obj, path, bend_index, pole, kind=kind)
        pull_label = _pull_prefix(kind) + ' '
        for index, name in enumerate(path):
            pull = obj.pose.bones.get(PULL_PREFIX + name)
            if pull is None:
                continue
            if index <= bend_index:
                u = distances[index] / bend_distance if bend_distance > 1e-8 else index / max(bend_index, 1)
            else:
                span = total - bend_distance
                u = (total - distances[index]) / span if span > 1e-8 else 0.0
            weight = u * u * (3.0 - 2.0 * u)
            # The stretch moved the bend by its follow share of (Hand - End); undo exactly that.
            share = 1.0 if position else bend_fraction
            terms = (
                ('Pole', pole, weight, None, kind != 'ARMS'),
                ('Bend', PREFIX + middle, -weight, None, kind != 'ARMS'),
                ('Hand', endpoint_target(obj, names, target), -weight * share, position, True),
                ('End', PREFIX + path[-1], weight * share, position, True),
            )
            for suffix, subtarget, factor, scale, require_stretch in terms:
                label = pull_label + suffix
                if abs(factor) < 1e-8:
                    old = pull.constraints.get(label)
                    if old:
                        old.driver_remove('influence')
                        pull.constraints.remove(old)
                    continue
                con = pull.constraints.get(label) or pull.constraints.new('TRANSFORM')
                con.name = label
                con.target, con.subtarget = obj, subtarget
                con.target_space = con.owner_space = 'POSE'
                con.map_from = con.map_to = 'LOCATION'
                con.mix_mode = 'ADD'
                con.use_motion_extrapolate = True
                for axis in 'xyz':
                    setattr(con, 'from_min_' + axis, 0.0)
                    setattr(con, 'from_max_' + axis, 1.0)
                    setattr(con, 'to_min_' + axis, 0.0)
                    setattr(con, 'to_max_' + axis, factor)
                _arm_pull_driver(obj, con, pole, scale, kind=kind, require_stretch=require_stretch)
                con.mute = False


def upgrade_pull_controls(context, obj):
    """Add positional outputs to saved rigs without rematching their keys."""
    jobs = list(chains(obj))
    if not any(prefix + name not in obj.data.bones
               for _, names, _, _ in jobs for name in limb_path(obj, names)
               for prefix in (PULL_PREFIX, POSE_PREFIX, OFFSET_PREFIX)):
        wire(obj)
        return
    from .. import create_animation_rig as rig
    active = context.view_layer.objects.active
    selected = list(context.selected_objects)
    mode = active.mode if active else 'OBJECT'
    try:
        if active and mode != 'OBJECT':
            bpy.ops.object.mode_set(mode='OBJECT')
        rig._activate_armature(context, obj)
        ensure(obj, context)
    finally:
        if context.object and context.object.mode != 'OBJECT':
            bpy.ops.object.mode_set(mode='OBJECT')
        for item in context.selected_objects:
            item.select_set(False)
        for item in selected:
            item.select_set(True)
        context.view_layer.objects.active = active
        if active and mode != 'OBJECT':
            bpy.ops.object.mode_set(mode=mode)


def clean_animation(obj, limbs='BOTH', tolerance=1e-4):
    """Reduce baked transform curves, validating against the original at quarter frames.

    Keep endpoints, leave modifiers/discrete curves alone, and never touch switch
    curves or other limbs. Curves whose curvature needs Bezier handles are kept.
    """
    from ...anim.fcurve_compat import get_all_action_fcurves
    from ...anim.layers.anim_layers_compat import viewport_driving_action
    from bisect import bisect_right
    action, _ = viewport_driving_action(obj)
    if action is None:
        return 0
    names = set()
    store_owners = []
    for kind, group, target, pole in chains(obj, limbs):
        names.update(limb_path(obj, group))
        names.update(prefix + n for n in limb_path(obj, group) for prefix in (PREFIX, POSE_PREFIX, OFFSET_PREFIX))
        names.update((target, pole))
        store_owners.extend((target, pole))
        controls = foot_controls(group, obj) if kind == 'LEGS' else None
        if controls:
            names.update(controls[:3])
            store_owners.extend(controls[:2])
            articulation = toe_articulation(obj, group)
            if articulation:
                names.update(articulation[:2])
                store_owners.append(articulation[0])
    paths = {obj.pose.bones[n].path_from_id() for n in names if n in obj.pose.bones}
    allowed = {path + '.' + channel for path in paths for channel in
               ('location', 'rotation_euler', 'rotation_quaternion', 'rotation_axis_angle', 'scale')}
    allowed.update(solve_bone(obj, group).constraints['SUB IK Solve'].path_from_id() + '.pole_angle'
                   for _, group, _, _ in chains(obj, limbs))
    stored = tuple(obj.pose.bones[name].path_from_id() + '["' + STORE_PROP_PREFIX
                   for name in dict.fromkeys(store_owners) if name in obj.pose.bones)
    removed = 0
    for fc in get_all_action_fcurves(action, id_type='OBJECT'):
        points = fc.keyframe_points
        if ((fc.data_path not in allowed and not fc.data_path.startswith(stored))
                or len(points) < 3 or fc.modifiers or fc.mute or fc.lock):
            continue
        if any(p.interpolation not in {'LINEAR', 'BEZIER'} for p in points):
            continue
        coords = [(float(p.co.x), float(p.co.y)) for p in points]
        if any(b[0] <= a[0] for a, b in zip(coords, coords[1:])):
            continue
        keep = {0, len(coords)-1}
        pending = [(0, len(coords)-1)]
        while pending:
            first, last = pending.pop()
            if last-first < 2:
                continue
            x0, y0 = coords[first]
            x1, y1 = coords[last]
            error, index = max((abs(coords[i][1] - (y0 + (y1-y0)*(coords[i][0]-x0)/(x1-x0))), i)
                               for i in range(first+1, last))
            if error > tolerance:
                keep.add(index)
                pending.extend(((first, index), (index, last)))
        if len(keep) == len(coords):
            continue
        reduced = [coords[i] for i in sorted(keep)]
        xs = [c[0] for c in reduced]
        # Include original key times as well as <= quarter-frame intervals.
        # Validate before mutating so rejected reductions leave keys/handles exact.
        valid = True
        for left, right in zip(coords, coords[1:]):
            count = max(4, math.ceil((right[0]-left[0])*4))
            for j in range(count+1):
                x = left[0] + (right[0]-left[0])*j/count
                i = min(max(bisect_right(xs, x)-1, 0), len(reduced)-2)
                x0, y0 = reduced[i]
                x1, y1 = reduced[i+1]
                y = y0 + (y1-y0)*(x-x0)/(x1-x0)
                if abs(fc.evaluate(x)-y) > tolerance:
                    valid = False
                    break
            if not valid:
                break
        if not valid:
            continue
        for i in reversed(range(len(coords))):
            if i not in keep:
                points.remove(points[i], fast=True)
                removed += 1
        for p in points:
            p.interpolation = 'LINEAR'
        fc.update()
    return removed


    # The regular audit still checks EVERY constraint/driver and rejects
    # cross-island readers, external targets and any upstream feedback.


def match(context, obj, limbs='BOTH', entire=True, key=True, clean=False, _batch=False,
          _fast=True, _targets=None, interpolation=None):
    """Match IK to FK 1:1: FK rotations on the solver, controls where FK puts them."""
    from .. import create_animation_rig as rig
    from ...anim.layers import anim_layers_compat
    from . import ik_match_fast
    from ...anim import fcurve_bulk
    mode = interpolation or ('LINEAR' if entire else 'BEZIER')
    ensure(obj, context, limbs)
    jobs = [job for job in chains(obj, limbs) if _targets is None or job[2] in _targets]
    if not jobs:
        raise RuntimeError('No complete IK chains for the requested limbs')
    plans = _plans(obj, jobs)
    scene = context.scene
    original = scene.frame_current
    frames = range(scene.frame_start, scene.frame_end + 1) if entire else [original]
    states = [(con, con.mute) for _, con, _ in outputs(obj, limbs)]
    states.extend((con, con.mute) for _, con, _ in toe_outputs(obj, limbs))
    paused = rig._IK_FK_MUTE_SYNC_PAUSED
    rig.pause_ik_fk_mute_sync(True)
    names = _plan_sample_names(plans)
    samples = {}
    try:
        with rig.defer_pose_tool_updates(), rig._disable_autokey(context), \
                anim_layers_compat.layer_edit_session(obj, context), \
                ik_match_fast.suspend_viewport_handlers():
            for con, _ in states:
                con.mute = True
            samples = None
            if _fast and len(frames) > 1 and obj.animation_data and obj.animation_data.action:
                from ...anim.fcurve_compat import get_all_action_fcurves
                curves = get_all_action_fcurves(obj.animation_data.action, id_type='OBJECT')
                samples = ik_match_fast.sample_fk(obj, frames, names, curves)
            if samples is None:
                samples = {}
                for frame in frames:
                    scene.frame_set(frame)
                    context.view_layer.update()
                    samples[frame] = {name: obj.pose.bones[name].matrix.copy() for name in names}
            if key:
                writer = _StoredSink(obj, fcurve_bulk.PoseKeyWriter(obj, interpolation=mode))
                nudged_frames = _write_match(obj, plans, samples, writer)
                writer.flush()
                _refine_match_samples(context, obj, plans, samples, nudged_frames, interpolation=mode)
                _linear_match_curves(obj, plans, relinearize=(entire and mode == 'LINEAR'))
            else:
                _write_match(obj, plans, {original: samples[original]}, _StoredSink(obj))
                _refine_offsets(context, obj, plans, {original: samples[original]})
            if entire and key and clean:
                clean_animation(obj, limbs)
            if entire and key:
                from ..anim_rig_extras import mark_ik_matched
                mark_ik_matched(obj, limbs)
    finally:
        for con, mute in states:
            con.mute = mute
        rig.pause_ik_fk_mute_sync(paused)
        scene.frame_set(original)
        context.view_layer.update()
    return len(samples) * len(jobs)


def _arithmetic_bake_ok(obj, names):
    """Constraint activity is checked separately over the full sample range."""
    return all(pose_math.supports(obj.pose.bones[name]) for name in names)


MIN_KEY_GAP = 0.011


def _coalesce_times(times):
    """Avoid keys closer than Blender's 0.01-frame deduplication threshold."""
    out = []
    for t in sorted(times):
        if not out or t - out[-1] > MIN_KEY_GAP:
            out.append(t)
    return out


def _strip_scene_times(strip, k_time, start, end):
    """Map an action-space keyframe time onto every repeat in scene time."""
    act_start = strip.action_frame_start
    act_end = strip.action_frame_end
    length = act_end - act_start
    scale = strip.scale
    if length <= 0 or scale <= 0:
        return
    if not (act_start - 1e-6 <= k_time <= act_end + 1e-6):
        return
    offset = (act_end - k_time) if strip.use_reverse else (k_time - act_start)
    repeats = max(1, math.ceil(strip.repeat))
    for r in range(repeats):
        scene_t = strip.frame_start + (r * length + offset) * scale
        if scene_t > strip.frame_end + 1e-6:
            break
        if strip.frame_start - 1e-6 <= scene_t and start <= scene_t <= end:
            yield scene_t


def _stepped_limbs(obj, names, *, strips=(), fk_active=None, start=None, end=None):
    """Find held segments and jump times for baked FK curves."""
    from ...anim.fcurve_compat import get_fcurves_for_assigned_slot, slot_curves

    limb_specs = []
    wanted_paths = set()
    for kind, chain, target, pole in chains(obj):
        limb = set(limb_path(obj, chain)).intersection(names)
        toes = set(connected_toe_bones(obj, chain)).intersection(names) if kind == 'LEGS' else set()
        baked = limb | toes
        if not baked:
            continue
        # Only include the FK bones' own curves when FK actually contributed;
        # stale CONSTANT FK keys underneath 100% IK must not stair-step smooth IK.
        active_fk = baked if fk_active is None else (baked & fk_active)
        sources = active_fk | {target, pole} | set(pole_rotation_names(pole))
        sources.update(prefix + n for n in limb for prefix in (
            PREFIX, PULL_PREFIX, POSE_PREFIX, OFFSET_PREFIX, CORRECTION_PREFIX))
        if kind == 'LEGS':
            controls = foot_controls(chain, obj)
            if controls:
                sources.update(controls[:3])
                articulation = toe_articulation(obj, chain)
                if articulation:
                    sources.update(articulation[:2])
        source_paths = []
        for name in sources:
            pb = obj.pose.bones.get(name)
            if pb:
                bp = pb.path_from_id()
                source_paths.append(bp)
                wanted_paths.add(bp)
        limb_specs.append((baked, source_paths))

    if not wanted_paths:
        return {}

    modes = {}
    jumps = {}

    def record(fcurves, strip=None):
        for fc in fcurves:
            if fc.mute or (fc.group and fc.group.mute) or not fc.data_path.startswith('pose.bones['):
                continue
            bone_path = fc.data_path.partition('].')[0] + ']'
            if bone_path not in wanted_paths:
                continue
            if fc.sampled_points or any(not m.mute for m in fc.modifiers):
                modes.setdefault(bone_path, set()).add('CONTINUOUS')
            points = fc.keyframe_points
            for left, right in zip(points, points[1:]):
                if left.co.y == right.co.y and left.interpolation in {'CONSTANT', 'LINEAR'}:
                    continue
                modes.setdefault(bone_path, set()).add(left.interpolation)
                if left.interpolation == 'CONSTANT':
                    if strip is None:
                        jumps.setdefault(bone_path, set()).add(right.co.x)
                    else:
                        lo = strip.frame_start if start is None else start
                        hi = strip.frame_end if end is None else end
                        for t in _strip_scene_times(strip, right.co.x, lo, hi):
                            jumps.setdefault(bone_path, set()).add(t)

    record(get_fcurves_for_assigned_slot(obj))
    for strip in strips:
        record(slot_curves(strip.action, strip.action_slot), strip=strip)

    held = {}
    for baked, source_paths in limb_specs:
        kinds = set()
        endpoints = set()
        for bp in source_paths:
            kinds.update(modes.get(bp, ()))
            endpoints.update(jumps.get(bp, ()))
        if endpoints:
            for name in baked:
                held[name] = True if kinds == {'CONSTANT'} else endpoints
    return held


def _bake_reference_names(obj, names):
    """Bones to sample: the baked ones, plus unbaked parents used as references."""
    extra = pose_math.reference_names([obj.pose.bones[name] for name in names])
    return list(dict.fromkeys(names + extra))


def _bake_attachments(obj, names, strips=()):
    """Follow keyed skeleton branches only. Never create tracks for unkeyed props."""
    from ...anim.fcurve_compat import get_fcurves_for_assigned_slot
    from ..rig_export import export_bone_names
    paths = {fc.data_path for fc in get_fcurves_for_assigned_slot(obj)
             if fc.keyframe_points or fc.sampled_points}
    from ...anim.fcurve_compat import slot_curves
    for strip in strips:
        paths.update(fc.data_path for fc in slot_curves(strip.action, strip.action_slot))
    skeleton = set(export_bone_names(obj))
    pending = [obj.pose.bones[n] for n in names if n != 'Trans']
    attachments = {}
    while pending:
        parent = pending.pop()
        for pb in parent.children:
            if pb.name in names or pb.name not in skeleton or not pose_math.supports(pb):
                continue
            # Unkeyed links carry the parent's residual to keyed descendants.
            attachments[pb.name] = any(pb.path_from_id(prop) in paths for prop in (
                'location', 'scale', 'rotation_quaternion', 'rotation_euler', 'rotation_axis_angle'))
            pending.append(pb)
    return attachments


def _inv_4x4_batch(mats: np.ndarray) -> np.ndarray:
    """Vectorized 4x4 inverse with mathutils inverted_safe fallback on singular rows."""
    dets = np.linalg.det(mats[:, :3, :3])
    singular = np.abs(dets) < 1e-12
    out = np.empty_like(mats)
    ok = ~singular
    if np.any(ok):
        out[ok] = np.linalg.inv(mats[ok])
    if np.any(singular):
        for idx in np.flatnonzero(singular):
            out[idx] = np.asarray(Matrix(mats[idx]).inverted_safe(), dtype=np.float64)
    return out


def _stash_fk_samples(obj, names, attachments, samples, writer, local_at_collapse, residuals=None):
    """Solve parent first, carrying the matrix the keyed transform can reproduce."""
    frames = list(samples.keys())
    n_frames = len(frames)
    if not n_frames:
        return

    world_cache = {}

    def world_arr(bone_name):
        arr = world_cache.get(bone_name)
        if arr is None:
            arr = np.array([samples[f][bone_name] for f in frames], dtype=np.float64)
            world_cache[bone_name] = arr
        return arr

    # Carry forward any residuals produced by the evaluated fallback path.
    actual_world = {}
    if residuals:
        for bone_name, res_map in residuals.items():
            if not res_map:
                continue
            arr = world_arr(bone_name).copy()
            for i, f in enumerate(frames):
                if f in res_map:
                    arr[i] = np.asarray(res_map[f], dtype=np.float64) @ arr[i]
            actual_world[bone_name] = arr

    for name in names + list(attachments):
        pb = obj.pose.bones[name]
        parent = pb.parent.name if pb.parent else None
        parent_actual = actual_world.get(parent)
        is_attachment = name in attachments
        if is_attachment:
            if parent_actual is None:
                continue
            if not attachments[name]:
                actual_world[name] = parent_actual @ _inv_4x4_batch(world_arr(parent)) @ world_arr(name)
                continue

        offset = np.asarray(pose_math.offset_matrix(pb.bone), dtype=np.float64)
        target = world_arr(name)
        raw_base = (world_arr(parent) @ offset) if parent else np.broadcast_to(offset, (n_frames, 4, 4))
        base = (parent_actual @ offset) if parent_actual is not None else raw_base

        collapse_local = {}
        collapsed_rotations = {}
        if local_at_collapse:
            for i, f in enumerate(frames):
                entry = local_at_collapse.get((f, name))
                if entry is not None:
                    if entry[0] is not None:
                        collapse_local[i] = entry[0]
                    if entry[1] is not None:
                        collapsed_rotations[i] = entry[1]

        basis = _inv_4x4_batch(base) @ target
        for i, mat in collapse_local.items():
            basis[i] = np.asarray(mat, dtype=np.float64)

        shear_mask = pose_math.has_shear_batch(basis)
        if collapse_local:
            for i in collapse_local:
                shear_mask[i] = False

        trans = np.empty((n_frames, 3), dtype=np.float64)
        quats = np.empty((n_frames, 4), dtype=np.float64)
        scales = np.empty((n_frames, 3), dtype=np.float64)

        no_shear = ~shear_mask
        if np.any(no_shear):
            t_ns, q_ns, s_ns = pose_math.decompose_batch(basis[no_shear])
            trans[no_shear] = t_ns
            quats[no_shear] = q_ns
            scales[no_shear] = s_ns

        if np.any(shear_mask):
            fitted_s, t_s, q_s, s_s = pose_math.fit_sheared_bases_batch(
                base[shear_mask], target[shear_mask], basis[shear_mask])
            trans[shear_mask] = t_s
            quats[shear_mask] = q_s
            scales[shear_mask] = s_s
            actual = target.copy()
            actual[shear_mask] = base[shear_mask] @ fitted_s
            actual_world[name] = actual

        changed = None
        if is_attachment:
            changed = set()
            valid = np.ones(n_frames, dtype=bool)
            for i in collapse_local:
                valid[i] = False
            if np.any(valid):
                orig_basis = _inv_4x4_batch(raw_base[valid]) @ target[valid]
                o_loc, o_quat, o_scale = pose_math.decompose_batch(orig_basis)
                loc_diff = np.max(np.abs(trans[valid] - o_loc), axis=0)
                scl_diff = np.max(np.abs(scales[valid] - o_scale), axis=0)
                for idx in range(3):
                    if loc_diff[idx] > 1e-5:
                        changed.add(('location', idx))
                    if scl_diff[idx] > 1e-5:
                        changed.add(('scale', idx))
                q_v = quats[valid]
                dots = np.sum(q_v * o_quat, axis=1, keepdims=True)
                q_aligned = np.where(dots < 0.0, -q_v, q_v)
                if np.max(np.linalg.norm(q_aligned - o_quat, axis=1)) > 1e-6:
                    changed.add('rotation')
            if not changed:
                continue

        writer.stash_trs_batch(
            pb, frames, trans, quats, scales,
            components=changed,
            collapsed_rotations=collapsed_rotations or None,
        )


def sample_times(obj, start, end, *, strips=(), step=4):
    """Include authored subframes and base sample times over [start, end]."""
    from ...anim.fcurve_compat import get_fcurves_for_assigned_slot, slot_curves
    times = {i / step for i in range(int(start) * step, int(end) * step + 1)}
    for owner in (obj, obj.data):
        for fc in get_fcurves_for_assigned_slot(owner):
            times.update(k.co.x for k in fc.keyframe_points if start <= k.co.x <= end)
    for strip in strips:
        for fc in slot_curves(strip.action, strip.action_slot):
            for k in fc.keyframe_points:
                times.update(_strip_scene_times(strip, k.co.x, start, end))
    return _coalesce_times(times)


def set_sample_frame(scene, frame):
    whole = math.floor(frame)
    scene.frame_set(whole, subframe=frame - whole)


def bake(context, obj, names, start, end, clear_constraints=True, *, strips=(), preserve_subframes=False):
    """Sample first, then write local FK keys derived from the sampled matrices.

    The sample pass has to evaluate the constrained IK pose once per frame.
    The write pass does not: every bone's target world matrix is already known,
    so the basis is arithmetic (see pose_math) and the keys go out in one bulk
    pass per channel instead of a keyframe_insert per bone per frame. Rigs that
    fail _arithmetic_bake_ok fall back to the original evaluate-per-bone loop.
    """
    from .. import create_animation_rig as rig
    from ...anim.layers import anim_layers_compat
    from . import ik_floor_contact
    from ...anim.fcurve_bulk import PoseKeyWriter
    names = [n for n in names if n in obj.pose.bones
             and not n.startswith((PREFIX, PULL_PREFIX, POSE_PREFIX, OFFSET_PREFIX))]
    root = obj.pose.bones.get('Trans')
    body = root.constraints.get(ik_floor_contact.BODY_CONSTRAINT) if root else None
    if body and any(kind == 'LEGS' and any(n in names for n in group)
                    for kind, group, _, _ in chains(obj)):
        if 'Trans' not in names:
            names.append('Trans')
    else:
        body = None
    names.sort(key=lambda n: len(obj.pose.bones[n].parent_recursive))
    original = (context.scene.frame_current, context.scene.frame_subframe)
    paused = rig._IK_FK_MUTE_SYNC_PAUSED
    rig.pause_ik_fk_mute_sync(True)
    constraints = [(pb, con, con.mute) for pb, con, _ in outputs(obj) if pb.name in names]
    constraints.extend((pb, con, con.mute) for pb, con, _ in toe_outputs(obj) if pb.name in names)
    if body:
        constraints.append((root, body, body.mute))
    samples = {}
    sampled = _bake_reference_names(obj, names)
    try:
        from contextlib import nullcontext
        layered = anim_layers_compat.anim_layers_enabled(obj)
        session = nullcontext() if strips else anim_layers_compat.layer_edit_session(
            obj, context, frame_range=(start, end), strict=True, preserve_subframes=preserve_subframes)
        with rig._disable_autokey(context), session:
            attachments = _bake_attachments(obj, names, strips)
            sampled.extend(attachments)
            outputs_to_mute = {con for _, con, _ in constraints}
            remaining = [con for n in names for con in obj.pose.bones[n].constraints
                         if con not in outputs_to_mute]
            arithmetic = _arithmetic_bake_ok(obj, names)
            local_at_collapse = {}
            fk_active = set()
            has_keyed_attachments = any(attachments.values())
            base_step = (4 if layered else (2 if strips else 1)) if preserve_subframes else 1
            times = sample_times(obj, start, end, strips=strips, step=base_step)

            # Pre-resolve bone references and constraints once outside the per-frame loop.
            pose_bones = {n: obj.pose.bones[n] for n in sampled}
            name_bones = [(n, pose_bones[n], [c for c in pose_bones[n].constraints if c in outputs_to_mute],
                           pose_bones[n].parent.name if pose_bones[n].parent else None)
                          for n in names]
            att_bones = [(n, pose_bones[n], pose_bones[n].parent.name if pose_bones[n].parent else None)
                         for n in attachments]
            constrained_att = [(n, pose_bones[n]) for n in attachments if pose_bones[n].constraints]
            active_parents = list(dict.fromkeys(
                p for _, _, _, p in name_bones if p is not None
            ) | dict.fromkeys(
                p for _, _, p in att_bones if p is not None
            ))

            # Subdivide intervals where limbs rotate or translate quickly
            # while the live rig is available, before muting any constraints.
            def capture(frame):
                nonlocal arithmetic
                set_sample_frame(context.scene, frame)
                frame_mats = {n: pb.matrix.copy() for n, pb in pose_bones.items()}
                samples[frame] = frame_mats
                collapsed_parents = None
                for p in active_parents:
                    if abs(frame_mats[p].to_3x3().determinant()) < 1e-12:
                        if collapsed_parents is None:
                            collapsed_parents = set()
                        collapsed_parents.add(p)

                for n, pb, ik_cons, p_name in name_bones:
                    if not ik_cons or any(con.mute or con.influence < 1.0 - 1e-6 for con in ik_cons):
                        fk_active.add(n)
                    # Only read pb.matrix_basis / pb.scale / pb.rotation_* when no
                    # active constraint is overriding the bone's local FK channels.
                    if all(con.mute or con.influence == 0 for con in pb.constraints):
                        local = pb.matrix_basis.copy() if (collapsed_parents and p_name in collapsed_parents) else None
                        rotation = None
                        if min(abs(v) for v in pb.scale) < 1e-8:
                            if pb.rotation_mode == 'QUATERNION':
                                rotation = pb.rotation_quaternion.copy()
                            elif pb.rotation_mode == 'AXIS_ANGLE':
                                from mathutils import Quaternion
                                angle, *axis = pb.rotation_axis_angle
                                rotation = Quaternion(axis, angle)
                            else:
                                rotation = pb.rotation_euler.to_quaternion()
                        if local is not None or rotation is not None:
                            local_at_collapse[frame, n] = local, rotation

                for n, pb, p_name in att_bones:
                    if n not in attachments:
                        continue
                    local = pb.matrix_basis.copy() if (collapsed_parents and p_name in collapsed_parents) else None
                    rotation = None
                    if min(abs(v) for v in pb.scale) < 1e-8:
                        if pb.rotation_mode == 'QUATERNION':
                            rotation = pb.rotation_quaternion.copy()
                        elif pb.rotation_mode == 'AXIS_ANGLE':
                            from mathutils import Quaternion
                            angle, *axis = pb.rotation_axis_angle
                            rotation = Quaternion(axis, angle)
                        else:
                            rotation = pb.rotation_euler.to_quaternion()
                    if local is not None or rotation is not None:
                        local_at_collapse[frame, n] = local, rotation

                if arithmetic and any(not con.mute and con.influence != 0 for con in remaining):
                    arithmetic = False
                # A constraint at zero influence is inert. Check the whole
                # clip because influence and mute can themselves be animated.
                if constrained_att:
                    dropped = False
                    for n, pb in list(constrained_att):
                        if n in attachments and any(not con.mute and con.influence != 0 for con in pb.constraints):
                            del attachments[n]
                            dropped = True
                    if dropped:
                        for n in list(attachments):
                            p_name = pose_bones[n].parent.name
                            if p_name not in names and p_name not in attachments:
                                del attachments[n]

            for frame in times:
                capture(frame)
            if preserve_subframes and not layered:
                # Check if any limb bone actually experiences shear under parent scaling;
                # only then will keyed attachments need compensation keys.
                has_limb_shear = False
                if has_keyed_attachments:
                    for n, pb, _, p_name in name_bones:
                        off = pose_math.offset_matrix(pb.bone)
                        for f in times:
                            base_m = samples[f][p_name] @ off if p_name else off
                            if pose_math.has_shear(base_m.inverted_safe() @ samples[f][n]):
                                has_limb_shear = True
                                break
                        if has_limb_shear:
                            break
                if has_keyed_attachments and has_limb_shear:
                    # Sheared attachments can carry steep authored Bezier curves that
                    # get re-keyed during residual compensation; sample at eighth frames.
                    extra = [t for t in _coalesce_times(
                        set(times).union(i / 8 for i in range(int(start) * 8, int(end) * 8 + 1)))
                        if t not in samples]
                    for frame in extra:
                        capture(frame)
                    times = sorted(samples)
                lim_coarse = math.cos(math.radians(4.0) / 2)
                lim_fine = math.cos(math.radians(12.0) / 2)
                trans_sq = 0.05 * 0.05
                quats_by_frame = {f: {n: samples[f][n].to_quaternion() for n in names} for f in times}
                pairs = list(zip(times, times[1:]))
                while pairs:
                    left, right = pairs.pop()
                    span = right - left
                    if span <= 2 * MIN_KEY_GAP:
                        continue
                    ql, qr = quats_by_frame[left], quats_by_frame[right]
                    if span > 0.25 + 1e-6:
                        need = any(
                            abs(ql[n].dot(qr[n])) < lim_coarse
                            or (samples[left][n].translation - samples[right][n].translation).length_squared > trans_sq
                            for n in names
                        )
                    else:
                        need = any(abs(ql[n].dot(qr[n])) < lim_fine for n in names)
                    if need:
                        middle = (left + right) / 2
                        capture(middle)
                        quats_by_frame[middle] = {n: samples[middle][n].to_quaternion() for n in names}
                        pairs.extend(((left, middle), (middle, right)))
                samples = dict(sorted(samples.items()))
            for _, con, _ in constraints:
                con.mute = True
            writer = PoseKeyWriter(obj, continuous_euler=True)
            preserve = set(attachments)
            if arithmetic:
                _stash_fk_samples(obj, names, attachments, samples, writer, local_at_collapse)
            else:
                preserve.update(n for n in names if n in fk_active)
                residuals = {}
                for frame, matrices in samples.items():
                    set_sample_frame(context.scene, frame)
                    for n in names:
                        pb = obj.pose.bones[n]
                        pb.matrix = matrices[n]
                        context.view_layer.update()
                        writer.stash_pose_bone(pb, frame)
                        if any(abs(x-y) > 1e-5 for a, b in zip(pb.matrix, matrices[n])
                               for x, y in zip(a, b)):
                            residuals.setdefault(n, {})[frame] = pb.matrix @ matrices[n].inverted_safe()
                _stash_fk_samples(obj, [], attachments, samples, writer, local_at_collapse, residuals)
            held = _stepped_limbs(obj, names, strips=strips, fk_active=fk_active, start=start, end=end)
            for n in attachments:
                if obj.pose.bones[n].parent.name in held:
                    held[n] = held[obj.pose.bones[n].parent.name]
            writer.flush(strict=True, preserve_groups=preserve, stepped_groups=held)
        # Layer write-back happens on context exit. Keep the rig recoverable
        # until that succeeds too. Bulk callers restore the muted outputs.
        if clear_constraints:
            for pb, con, _ in constraints:
                con.driver_remove('influence')
                pb.constraints.remove(con)
            if body:
                ik_floor_contact.remove_body(obj)
    except Exception:
        for _, con, was_muted in constraints:
            con.mute = was_muted
        raise
    finally:
        rig.pause_ik_fk_mute_sync(paused)
        context.scene.frame_set(original[0], subframe=original[1])
        context.view_layer.update()
    return len(samples) * len(names)


def ik_bone_names(obj, limbs='BOTH', targets=None):
    """Every independent-IK control and helper bone name for the selected limbs."""
    jobs = [job for job in chains(obj, limbs) if targets is None or job[2] in targets]
    names = {prefix + name
             for _, group, _, _ in jobs
             for name in limb_path(obj, group)
             for prefix in (PREFIX, PULL_PREFIX, POSE_PREFIX, OFFSET_PREFIX, CORRECTION_PREFIX)}
    names.update(n for _, _, target, pole in jobs for n in (target, pole))
    names.update(n for _, _, _, pole in jobs for n in pole_rotation_names(pole))
    for kind, group, _, _ in jobs:
        controls = foot_controls(group, obj) if kind == 'LEGS' else None
        if controls:
            names.update(controls[:3])
            articulation = toe_articulation(obj, group)
            if articulation:
                names.update(articulation[:2])
    return names


def remove(context, obj, limbs='BOTH', targets=None):
    from .. import create_animation_rig as rig
    from ...anim.fcurve_compat import slot_curves, remove_fcurve
    jobs = [job for job in chains(obj, limbs) if targets is None or job[2] in targets]
    affected = {n for _,group,_,_ in jobs for n in limb_path(obj,group)}
    from ...core.blender_compat import set_pose_bone_hidden
    rig._migrate_ik_pose_visibility(obj)
    for kind, group, _, _ in jobs:
        toes = connected_toe_bones(obj, group) if kind == 'LEGS' else ()
        for name in (*limb_path(obj, group), *toes):
            set_pose_bone_hidden(obj.pose.bones.get(name), bool(obj.data.bones[name].get('sub_component_hidden')))
    from . import ik_floor_contact
    ik_floor_contact.remove(context, obj, controls={job[2] for job in jobs})
    names = ik_bone_names(obj, limbs=limbs, targets=targets)
    for kind, group, _, _ in jobs:
        controls = foot_controls(group, obj) if kind == 'LEGS' else None
        if controls:
            for name in connected_toe_bones(obj, group):
                toe = obj.pose.bones[name]
                con = toe.constraints.get(TOE_OUTPUT)
                if con:
                    con.driver_remove('influence')
                    toe.constraints.remove(con)
    for pb, con, _ in list(outputs(obj, limbs)):
        if pb.name not in affected:
            continue
        con.driver_remove('influence')
        pb.constraints.remove(con)
    for name in names:
        pull = obj.pose.bones.get(name) if name.startswith(PULL_PREFIX) else None
        if pull:
            for constraint in list(pull.constraints):
                constraint.driver_remove('influence')
                pull.constraints.remove(constraint)
        solver = obj.pose.bones.get(name) if name.startswith(PREFIX) else None
        if solver:
            for constraint in solver.constraints:
                constraint.driver_remove('influence')
    from . import ik_pin
    ik_pin.remove_bones(obj, names)
    paths = tuple(obj.pose.bones[n].path_from_id() + suffix for n in names if n in obj.pose.bones
                  for suffix in ('.', '['))
    if obj.animation_data and paths:
        for curve in list(obj.animation_data.drivers):
            if curve.data_path.startswith(paths):
                obj.animation_data.drivers.remove(curve)
    from ...anim.layers import anim_layers_compat
    action, slot = anim_layers_compat.viewport_driving_action(obj)
    if action:
        for fc in slot_curves(action, slot):
            if paths and fc.data_path.startswith(paths):
                remove_fcurve(action, fc, id_type='OBJECT')
    if targets is None:
        rig._remove_ik_fk_switch_keys(obj, limbs)
    bpy.ops.object.mode_set(mode='EDIT')
    for n in names:
        if n in obj.data.edit_bones:
            obj.data.edit_bones.remove(obj.data.edit_bones[n])
    bpy.ops.object.mode_set(mode='POSE')
    rig._IK_FK_APPLYING = True
    try:
        for kind in ('ARMS', 'LEGS'):
            if limbs in (kind, 'BOTH') and (targets is None or not list(chains(obj,kind))):
                if targets is not None:
                    rig._remove_ik_fk_switch_keys(obj,kind)
                setattr(obj.data, rig._limb_switch_prop(kind), 0.0)
    finally:
        rig._IK_FK_APPLYING = False
    try:
        records = json.loads(obj.get('sub_custom_ik_chains', '[]'))
    except (ValueError, TypeError):
        records = []
    obj['sub_custom_ik_chains'] = json.dumps(
        [record for record in records if (record.get('target') not in targets if targets is not None
                                        else limbs not in (record.get('kind'), 'BOTH'))])
    return list(names)
