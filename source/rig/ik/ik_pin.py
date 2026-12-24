"""Pin in Place: hold a limb exactly where it was on a chosen frame.

Pin Here on frame 13 snapshots the limb; End Pin Here on 20 holds it through 20
and releases on 21, optionally blending back into the animation. It works
backward too: Pin Here on 20 then End Pin Here on 13 holds frame 20's spot for
13-20, optionally blending in from the animation before 13.

For an IK control (``FootIKR``) the pin holds the *deform* limb, not just the
control. Matched IK rigs key a per-frame residual (``BL_SUB_IK_MATCH_*``) so
the IK output reproduces the imported animation, and on real rigs that
residual is large, so a held control still lets the foot wander. Inverting
the rig per frame is unreliable (Blender's IK warm-starts, so the mapping is
path dependent). Instead the pins share one hidden duplicate skeleton, the
"IK Pin Ghost" armatures: copies of the armature data, so pinning never
enters Edit Mode or touches the real bones.

Imported animations often translate the knee and foot (the limb stretches
from frame to frame), so the solve works on the limb's *segments*, not its
bones: on the solve ghost the upper bone spans hip to unpinned knee and the
lower bone unpinned knee to unpinned foot, each stretched to that frame's
length, and an IK swings them until the foot is on the snapshot. The deform
upper and lower bones then take only that swing on top of their own unpinned
pose (``pre`` ghost = segment before the solve, ``out`` ghost = unpinned bone
carried by the solved segment), and the end bone (the foot) copies its
snapshot exactly. Where the animation squashes the lower segment, the
knee/elbow takes less of its swing (``bend`` ghost, weighted by a driver on
the segment's length) so it cannot spin between frames. Every local translation stays the animation's own, so
pinned and unpinned frames differ by the swing alone and the exported
channels interpolate cleanly at subframes (slowdown, Witch Time) across a
pin's start and end. It is all constraints with keyed influence, so it
evaluates live: editing the body or scrubbing keeps the foot planted.

The control itself is held at its own snapshot too, so the visible control,
the toe control and anything parented to it stay put. Bones that are not IK
controls are simply held at their snapshot. Snapshots live on hidden empties
parented to the armature object, so pins ignore Trans and the hips but move
with the character if the whole armature object is moved.
"""
import json

import bpy
from bpy.props import EnumProperty, IntProperty, StringProperty
from bpy.types import Operator
from mathutils import Matrix, Vector

CONSTRAINT = 'SUB Pin'            # on the pinned bone (control)
OUT = 'SUB Pin Out'               # on the deform limb bones
IK_NAME = 'SUB Pin IK'
FOLLOW = 'SUB Pin Follow'          # ghost bone copies the unpinned limb bone
AIM = 'SUB Pin Aim'                # ... then points along its segment
STRETCH = 'SUB Pin Stretch'        # ... stretched to the segment's length (solve ghost)
OFFSET = 'SUB Pin Offset'          # out ghost: unpinned bone relative to the segment
CARRY = 'SUB Pin Carry'            # out ghost: ... carried by the solved segment
BEND = 'SUB Pin Bend'              # out ghost knee/elbow: how much of the shin swing to take
GHOST_CONSTRAINTS = {FOLLOW, AIM, STRETCH, OFFSET, CARRY, BEND, IK_NAME}
# The knee/elbow takes the full shin/forearm swing at BEND_FULL of the bone's
# rest length and up, none (it rides rigidly with the thigh) at BEND_NONE and
# below. A squashed segment would need a huge, unstable swing for a tiny
# correction (the knee spins between frames); the foot covers that small
# remainder by sliding instead, which blends linearly at subframes.
BEND_NONE, BEND_FULL = 0.3, 0.9
GHOST = 'IK Pin Ghost'
GHOST_ROLES = {'ghost': '', 'ghost_pre': ' Pre', 'ghost_out': ' Out', 'ghost_bend': ' Bend'}
COLLECTION = 'IK Pins'
OWNER = 'sub_pin_owner'
BONE = 'sub_pin_bone'
ROLE = 'sub_pin_role'
META = 'sub_pin'
TOLERANCE = 1e-3                  # armature units; a reach warning above this
_HOLDER_PATHS = ('location', 'rotation_quaternion', 'scale')


# --------------------------------------------------------------------------- data

def _action(id_data):
    ad = id_data.animation_data
    return ad.action if ad else None


def _fcurves(id_data):
    from ...anim.fcurve_compat import get_all_action_fcurves
    action = _action(id_data)
    return get_all_action_fcurves(action, id_type='OBJECT') if action else []


def _remove_fcurve(id_data, fc):
    from ...anim.fcurve_compat import remove_fcurve
    remove_fcurve(_action(id_data), fc, id_type='OBJECT')


def constraint(pb):
    con = pb.constraints.get(CONSTRAINT)
    return con if con is not None and con.type == 'COPY_TRANSFORMS' else None


def _holder(arm, name, role):
    return next((obj for obj in bpy.data.objects
                 if obj.get(OWNER) == arm and obj.get(BONE) == name
                 and obj.get(ROLE, 'control') == role), None)


def ghost(arm, role='ghost'):
    """A hidden duplicate skeleton of the pin solve (``ghost`` solves,
    ``ghost_pre`` and ``ghost_out`` carry the result), or ``None``."""
    return next((obj for obj in bpy.data.objects
                 if obj.get(OWNER) == arm and obj.get(ROLE) == role), None)


def is_pin_object(obj):
    """Pin helpers (ghost armature, snapshot empties) are never real rigs."""
    return obj is not None and OWNER in obj


def holder(arm, pb):
    """The control snapshot holder; it also stores the pin's metadata."""
    con = constraint(pb)
    if con is not None and con.target is not None and con.target.get(OWNER) == arm:
        return con.target
    return _holder(arm, pb.name, 'control')


def chain(arm, pb):
    """Deform ``(upper, lower, end)`` driven by IK control ``pb``, or ``None``."""
    try:
        from . import ik_channels
        for _, names, control, _ in ik_channels.chains(arm):
            if control == pb.name and all(n in arm.pose.bones for n in names):
                return tuple(names)
    except Exception:
        pass
    return None


def _meta(arm, pb):
    obj = holder(arm, pb)
    if obj is None or META not in obj:
        return None
    try:
        meta = json.loads(obj[META])
    except (TypeError, ValueError):
        return None
    return meta if meta.get('version') == 2 else None


def _store(obj, meta):
    meta['segments'].sort(key=lambda s: s['start'])
    obj[META] = json.dumps(meta)


def _release(seg):
    return None if seg['end'] is None else seg['end'] + 1 + seg['blend']


def _lead(seg):
    """Frames the pin eases in over before ``start`` (a backward End Pin Here)."""
    return seg.get('blend_in', 0)


def _entry_limit(seg):
    """The latest frame an earlier pin may release on before ``seg`` begins."""
    lead = _lead(seg)
    return seg['start'] if not lead else seg['start'] - 1 - lead


def _flat(matrix):
    return [v for row in matrix for v in row]


def _matrix(values):
    return Matrix([values[i:i + 4] for i in range(0, 16, 4)])


def segments(arm, pb):
    """Pins as ``(start, end, release)``: ``end`` is the last fully pinned frame
    (``None`` when open-ended) and ``release`` the first fully released one."""
    meta = _meta(arm, pb)
    if not meta or constraint(pb) is None:
        return []
    return [(s['start'], s['end'], _release(s)) for s in meta['segments']]


def segment_at(arm, pb, frame, include_blend=False):
    meta = _meta(arm, pb)
    leads = {s['start']: _lead(s) for s in meta['segments']} if meta else {}
    for start, end, release in segments(arm, pb):
        last = release - 1 if include_blend and release is not None else end
        first = start - leads.get(start, 0) if include_blend else start
        if first <= frame and (last is None or frame <= last):
            return start, end, release
    return None


def pinned_bones(arm):
    return [pb for pb in arm.pose.bones if constraint(pb) is not None]


def describe(arm, pb):
    parts = []
    meta = _meta(arm, pb)
    leads = {s['start']: _lead(s) for s in meta['segments']} if meta else {}
    for start, end, release in segments(arm, pb):
        lead = f'(+{leads[start]}) ' if leads.get(start) else ''
        if end is None:
            parts.append(f'{lead}{start}→')
            continue
        text = f'{start}–{end}' if end != start else f'{start}'
        if release - 1 > end:
            text += f' (+{release - 1 - end})'
        parts.append(lead + text)
    return ', '.join(parts) or 'no pins'


# ----------------------------------------------------------------------- building

def _collection(context):
    collection = bpy.data.collections.get(COLLECTION)
    if collection is None:
        collection = bpy.data.collections.new(COLLECTION)
    if collection.name not in context.scene.collection.children:
        context.scene.collection.children.link(collection)
    return collection


def _attach(obj, arm):
    if obj.parent != arm:
        obj.parent = arm
    obj.parent_type = 'OBJECT'
    obj.matrix_parent_inverse.identity()


def _new_ghost(context, arm, role='ghost'):
    obj = ghost(arm, role)
    if obj is None:
        name = GHOST + GHOST_ROLES[role]
        data = arm.data.copy()
        data.name = name
        if data.animation_data is not None:
            data.animation_data_clear()
        obj = bpy.data.objects.new(name, data)
        _collection(context).objects.link(obj)
        obj[OWNER] = arm
        obj[ROLE] = role
        obj.display_type = 'WIRE'
        obj.hide_render = True
        obj.hide_select = True
        obj.hide_set(True)
    # The ghost is never a rig: drop the copied rig flags so rig upkeep (for
    # example the IK repair on file load) leaves it alone, and strip anything
    # such upkeep added to ghosts made before this.
    for key in list(obj.data.keys()):
        del obj.data[key]
    _attach(obj, arm)
    obj.matrix_basis.identity()
    if not obj.pose or not obj.pose.bones:
        context.view_layer.update()   # builds the ghost's pose
    for pb in obj.pose.bones:
        for con in [c for c in pb.constraints if c.name not in GHOST_CONSTRAINTS]:
            pb.constraints.remove(con)
    ad = obj.animation_data
    for fc in list(ad.drivers) if ad else []:
        if not fc.data_path.endswith(f'constraints["{BEND}"].influence'):
            ad.drivers.remove(fc)
    return obj


def _new_holder(context, arm, name, role):
    obj = _holder(arm, name, role)
    if obj is None:
        collection = _collection(context)
        label = ' • Pin ' + name + ('' if role == 'control' else ' ' + role.title())
        obj = bpy.data.objects.new(arm.name + label, None)
        collection.objects.link(obj)
        obj[OWNER] = arm
        obj[BONE] = name
        obj[ROLE] = role
        obj.empty_display_type = 'PLAIN_AXES'
        obj.empty_display_size = 0.0
        obj.hide_render = True
        obj.hide_select = True
        obj.hide_set(True)
    obj.rotation_mode = 'QUATERNION'
    _attach(obj, arm)
    return obj


def _last(pb, con):
    index = list(pb.constraints).index(con)
    if index != len(pb.constraints) - 1:
        pb.constraints.move(index, len(pb.constraints) - 1)


def _copy(pb, name, target, subtarget=''):
    con = pb.constraints.get(name)
    if con is None:
        con = pb.constraints.new('COPY_TRANSFORMS')
        con.name = name
        con.influence = 0.0
    con.target, con.subtarget = target, subtarget
    con.mix_mode = 'REPLACE'
    con.owner_space = con.target_space = 'WORLD'
    _last(pb, con)
    return con


def _source(arm, name):
    """The unpinned bone a deform limb bone copies (active IK output bone)."""
    from . import ik_channels
    pb = arm.pose.bones.get(name)
    if pb is not None:
        blend = pb.constraints.get(ik_channels.OUTPUT)
        if blend is not None and blend.target == arm and blend.subtarget in arm.pose.bones:
            return blend.subtarget
    for source in (ik_channels.POSE_PREFIX + name, ik_channels.PULL_PREFIX + name, ik_channels.PREFIX + name):
        if source in arm.pose.bones:
            return source
    return None


def refresh_sources(arm):
    """Keep active pin ghosts pointed at the current IK output bone (pose vs pull)
    and keep each deform bone's pin constraint after SUB IK Blend."""
    pinned = pinned_bones(arm)
    if not pinned:
        return
    solve = ghost(arm, 'ghost')
    pre = ghost(arm, 'ghost_pre')
    out = ghost(arm, 'ghost_out')
    bend = ghost(arm, 'ghost_bend')
    for pb in pinned:
        meta = _meta(arm, pb)
        names = tuple(meta['chain']) if meta and meta.get('chain') else None
        if not names or not all(n in arm.pose.bones for n in names):
            continue
        upper, lower, end_ = names
        sources = {n: _source(arm, n) for n in names}
        if not all(sources.values()):
            continue
        for ghost_obj in (solve, pre):
            if ghost_obj is None:
                continue
            for bone_name, toward in ((upper, lower), (lower, end_)):
                gp = ghost_obj.pose.bones.get(bone_name)
                if gp is None:
                    continue
                follow = gp.constraints.get(FOLLOW)
                if follow is not None:
                    follow.subtarget = sources[bone_name]
                for cname in (AIM, STRETCH):
                    con = gp.constraints.get(cname)
                    if con is not None:
                        con.subtarget = sources[toward]
        for ghost_obj, targets in ((out, (upper, lower)), (bend, (lower,))):
            if ghost_obj is None:
                continue
            for bone_name in targets:
                gp = ghost_obj.pose.bones.get(bone_name)
                offset = gp.constraints.get(OFFSET) if gp is not None else None
                if offset is not None:
                    offset.subtarget = sources[bone_name]
        if out is not None and out.animation_data is not None:
            knee = out.pose.bones.get(lower)
            mix = knee.constraints.get(BEND) if knee is not None else None
            if mix is not None:
                path = mix.path_from_id('influence')
                fc = out.animation_data.drivers.find(path)
                if fc is not None and fc.driver.variables:
                    var = fc.driver.variables[0]
                    if len(var.targets) >= 2:
                        var.targets[0].bone_target = sources[lower]
                        var.targets[1].bone_target = sources[end_]
        for name in names:
            deform = arm.pose.bones.get(name)
            con = deform.constraints.get(OUT) if deform is not None else None
            if con is not None:
                _last(deform, con)


def snapshot_pins(arm):
    """Capture active pin metadata per control bone so an IK rig upgrade can rebuild them."""
    saved = []
    for pb in pinned_bones(arm):
        meta = _meta(arm, pb)
        if meta and meta.get('segments'):
            saved.append((pb.name, json.loads(json.dumps(meta))))
    return saved


def restore_pins(context, arm, saved):
    """Rebuild previously snapshotted pins on ``arm``."""
    for bone_name, meta in saved:
        pb = arm.pose.bones.get(bone_name)
        if pb is None:
            continue
        names = tuple(meta['chain']) if meta.get('chain') else None
        if names and not all(n in arm.pose.bones and _source(arm, n) for n in names):
            meta['chain'] = None
        obj = _new_holder(context, arm, pb.name, 'control')
        _copy(pb, CONSTRAINT, obj)
        _store(obj, meta)
        rebuild(context, arm, pb)


def _ghost_con(pb, name, kind):
    con = pb.constraints.get(name)
    if con is not None and con.type != kind:
        pb.constraints.remove(con)
        con = None
    if con is None:
        con = pb.constraints.new(kind)
        con.name = name
    _last(pb, con)
    return con


def _segment(pb, arm, name, toward, stretch):
    """Ghost bone along an unpinned limb segment: it copies the unpinned bone
    ``name`` and then points at the head of the unpinned bone ``toward``."""
    follow = _ghost_con(pb, FOLLOW, 'COPY_TRANSFORMS')
    follow.target, follow.subtarget = arm, _source(arm, name)
    follow.owner_space = follow.target_space = 'WORLD'
    follow.mix_mode = 'REPLACE'
    aim = _ghost_con(pb, AIM, 'DAMPED_TRACK')
    aim.target, aim.subtarget = arm, _source(arm, toward)
    aim.head_tail, aim.track_axis = 0.0, 'TRACK_Y'
    if stretch:
        con = _ghost_con(pb, STRETCH, 'STRETCH_TO')
        con.target, con.subtarget, con.head_tail = arm, _source(arm, toward), 0.0
        con.rest_length, con.bulge, con.volume = pb.bone.length, 1.0, 'NO_VOLUME'
    elif pb.constraints.get(STRETCH) is not None:
        pb.constraints.remove(pb.constraints[STRETCH])


def _carry(pb, arm, name, pre, solved, segment=None):
    """Ghost bone: the unpinned bone ``name`` moved by the solve's swing of the
    segment ``segment`` (default its own), ``solved @ pre.inverted() @ unpinned``."""
    segment = segment or pb.name
    offset = _ghost_con(pb, OFFSET, 'COPY_TRANSFORMS')
    offset.target, offset.subtarget = arm, _source(arm, name)
    offset.mix_mode = 'REPLACE'
    offset.target_space, offset.owner_space = 'CUSTOM', 'WORLD'
    offset.space_object, offset.space_subtarget = pre, segment
    carry = _ghost_con(pb, CARRY, 'CHILD_OF')
    carry.target, carry.subtarget = solved, segment
    carry.use_scale_x = carry.use_scale_y = carry.use_scale_z = False
    carry.set_inverse_pending = False
    carry.inverse_matrix = Matrix.Identity(4)


def _ensure_chain(context, arm, names, target):
    """Wire the ghosts and the deform limb to the end snapshot ``target``."""
    upper, lower, end_ = names
    solve = _new_ghost(context, arm, 'ghost')
    pre = _new_ghost(context, arm, 'ghost_pre')
    out = _new_ghost(context, arm, 'ghost_out')
    # Earlier layouts: an IK on the end bone aimed at a 'tip' empty.
    for con in list(solve.pose.bones[end_].constraints):
        if con.name in GHOST_CONSTRAINTS:
            solve.pose.bones[end_].constraints.remove(con)
    tip = _holder(arm, target.get(BONE), 'tip')
    if tip is not None:
        bpy.data.objects.remove(tip, do_unlink=True)
    for ghost_obj, stretch in ((solve, True), (pre, False)):
        gp = ghost_obj.pose.bones
        _segment(gp[upper], arm, upper, lower, stretch)
        _segment(gp[lower], arm, lower, end_, stretch)
    gp = solve.pose.bones
    for name in (upper, lower):
        gp[name].lock_ik_y = True   # swing only; twist would roll the deform limb
    # The lower segment may also stretch a little, as imported animations do
    # anyway: it keeps the foot on the snapshot when the limb cannot quite
    # reach it, and keeps the solve out of the folded-leg singularity.
    gp[upper].ik_stretch, gp[lower].ik_stretch = 0.0, 0.3
    ik = _ghost_con(gp[lower], IK_NAME, 'IK')
    ik.target, ik.subtarget = target, ''
    ik.chain_count, ik.use_tail, ik.use_stretch = 2, True, True
    ik.use_rotation = False
    ik.pole_target = None   # no pole: the swing stays as small as possible
    _carry(out.pose.bones[upper], arm, upper, pre, solve)
    # The knee rides with the thigh, then takes the shin swing (computed on
    # the bend ghost) weighted by how squashed the animated shin is.
    bend = _new_ghost(context, arm, 'ghost_bend')
    _carry(bend.pose.bones[lower], arm, lower, pre, solve)
    knee = out.pose.bones[lower]
    _carry(knee, arm, lower, pre, solve, segment=upper)
    mix = _ghost_con(knee, BEND, 'COPY_TRANSFORMS')
    mix.target, mix.subtarget = bend, lower
    mix.mix_mode, mix.owner_space, mix.target_space = 'REPLACE', 'WORLD', 'WORLD'
    mix.driver_remove('influence')
    driver = mix.driver_add('influence').driver
    driver.type = 'SCRIPTED'
    var = driver.variables.new()
    var.name, var.type = 'd', 'LOC_DIFF'
    var.targets[0].id, var.targets[0].bone_target = arm, _source(arm, lower)
    var.targets[1].id, var.targets[1].bone_target = arm, _source(arm, end_)
    rest = arm.data.bones[lower].length
    # A simple expression: Blender evaluates it without running Python scripts.
    driver.expression = 'min(max((d - %.6f) / %.6f, 0), 1)' % (
        BEND_NONE * rest, (BEND_FULL - BEND_NONE) * rest)
    pbs = arm.pose.bones
    _copy(pbs[upper], OUT, out, upper)
    _copy(pbs[lower], OUT, out, lower)
    _copy(pbs[end_], OUT, target)
    return ik


def _constraints(arm, pb, names):
    """Every pin constraint whose influence follows the pin timing."""
    out = [(pb, constraint(pb))]
    if names:
        out += [(arm.pose.bones[n], arm.pose.bones[n].constraints.get(OUT)) for n in names
                if n in arm.pose.bones]
    return [(owner, con) for owner, con in out if con is not None]


def _write_influence(arm, pb, names, segs):
    targets = _constraints(arm, pb, names)
    paths = {con.path_from_id('influence') for _, con in targets}
    for fc in list(_fcurves(arm)):
        if fc.data_path in paths:
            _remove_fcurve(arm, fc)

    def key(frame, value, interpolation='CONSTANT'):
        for owner, con in targets:
            con.influence = value
            con.keyframe_insert('influence', frame=frame, group=owner.name)
        for fc in _fcurves(arm):
            if fc.data_path in paths:
                for k in fc.keyframe_points:
                    if round(k.co.x) == frame:
                        k.interpolation = interpolation

    last = None
    for i, seg in enumerate(segs):
        start, end, blend = seg['start'], seg['end'], seg['blend']
        following = segs[i + 1]['start'] if i + 1 < len(segs) else None
        lead = _lead(seg)
        if lead:
            # Ease in: 0 on the last fully released frame, 1 on the start.
            key(start - 1 - lead, 0.0, 'LINEAR')
        elif last is None or last < start - 1:
            key(start - 1, 0.0)
        key(start, 1.0)
        last = start
        if end is None:
            continue
        release = end + 1 + blend
        if blend:
            key(end, 1.0, 'LINEAR')
        if release != following:
            key(release, 0.0)
        last = release


def _write_holder(obj, segs, field):
    obj.animation_data_clear()
    for seg in segs:
        obj.matrix_basis = _matrix(seg[field])
        # From the first eased-in frame, so a blend-in already aims at it.
        for path in _HOLDER_PATHS:
            obj.keyframe_insert(path, frame=seg['start'] - _lead(seg), group='Pin')
    for fc in _fcurves(obj):
        for k in fc.keyframe_points:
            k.interpolation = 'CONSTANT'


def _evaluate(context, arm, names):
    context.view_layer.update()
    bones = arm.evaluated_get(context.evaluated_depsgraph_get()).pose.bones
    return [bones[n].matrix.copy() for n in names]


def _capture(context, arm, pb, names, frame):
    """Unpinned armature-space matrices of the bone and its limb end."""
    muted = [(con, con.mute) for _, con in _constraints(arm, pb, names)]
    for con, _ in muted:
        con.mute = True
    try:
        context.scene.frame_set(frame)
        wanted = (pb.name, names[-1]) if names else (pb.name,)
        result = _evaluate(context, arm, wanted)
        return result[0], result[-1]
    finally:
        for con, was in muted:
            con.mute = was
        context.view_layer.update()


def rebuild(context, arm, pb):
    obj = holder(arm, pb)
    meta = _meta(arm, pb)
    if obj is None or not meta or not meta['segments']:
        remove(arm, pb, context)
        return
    names = tuple(meta['chain']) if meta.get('chain') else None
    segs = meta['segments']
    _copy(pb, CONSTRAINT, obj)
    _write_holder(obj, segs, 'control')
    if names:
        end_holder = _new_holder(context, arm, pb.name, 'end')
        _ensure_chain(context, arm, names, end_holder)
        _write_holder(end_holder, segs, 'end_matrix')
    _write_influence(arm, pb, names, segs)
    arm.update_tag()
    context.view_layer.update()


def reach_errors(context, arm, pb):
    """Fully pinned frames where the limb cannot reach its snapshot:
    {frame: gap between the solved foot/hand and its snapshot}."""
    meta = _meta(arm, pb)
    obj = ghost(arm)
    if not meta or not meta.get('chain') or obj is None:
        return {}
    lower = meta['chain'][1]
    length = obj.data.bones[lower].length
    scene = context.scene
    original = scene.frame_current
    misses = {}
    try:
        for seg in meta['segments']:
            if seg['end'] is None:
                continue
            snapshot = _matrix(seg['end_matrix'])
            for frame in range(seg['start'], seg['end'] + 1):
                scene.frame_set(frame)
                tail = _evaluate(context, obj, (lower,))[0] @ Vector((0.0, length, 0.0))
                distance = (tail - snapshot.translation).length
                if distance > TOLERANCE:
                    misses[frame] = distance
    finally:
        scene.frame_set(original)
    return misses


def resume_source(arm, pb, frame, source=0):
    """The earlier pin Resume Pin copies on ``frame``: the one covering (or
    starting on) frame ``source``, or with ``source`` 0 the latest one that
    starts before ``frame``. ``None`` when there is none."""
    meta = _meta(arm, pb)
    if not meta or constraint(pb) is None:
        return None
    segs = meta['segments']
    if source:
        return next((s for s in segs if s['start'] <= source
                     and (s['end'] is None or source <= _release(s) - 1)), None)
    return next((s for s in reversed(segs) if s['start'] < frame), None)


def pin(context, arm, pb, frame, source=None):
    """Pin ``pb`` from ``frame`` on. With ``source`` (a pin's frame, 0 = the
    latest earlier pin) it holds exactly that earlier pin's spot instead of
    snapshotting this frame (Resume Pin)."""
    frame = int(frame)
    copied = None
    if source is not None:
        copied = resume_source(arm, pb, frame, int(source))
        if copied is None:
            where = f'on frame {source}' if source else f'before frame {frame}'
            raise ValueError(f'{pb.name} has no pin {where} to resume')
        copied = dict(copied)
    obj = _new_holder(context, arm, pb.name, 'control')
    _copy(pb, CONSTRAINT, obj)
    meta = _meta(arm, pb)
    if meta is None:
        names = chain(arm, pb)
        if names and not all(_source(arm, n) for n in names):
            names = None   # not a limb this add-on solves; hold the bone itself
        meta = {'version': 2, 'chain': list(names) if names else None, 'segments': []}
    names = tuple(meta['chain']) if meta.get('chain') else None
    segs = meta['segments']
    if copied is not None:
        new = {'start': frame, 'end': None, 'blend': 0, 'blend_in': 0,
               'control': list(copied['control']), 'end_matrix': list(copied['end_matrix'])}
    else:
        control, end_matrix = _capture(context, arm, pb, names, frame)
        new = {'start': frame, 'end': None, 'blend': 0, 'blend_in': 0,
               'control': _flat(control), 'end_matrix': _flat(end_matrix)}
    for seg in list(segs):
        release = _release(seg)
        if seg['start'] == frame:
            new['end'], new['blend'] = seg['end'], seg['blend']
            new['blend_in'] = _lead(seg)
            segs.remove(seg)
        elif seg['start'] < frame and (seg['end'] is None or frame <= seg['end']):
            # Re-pin inside a pin: the earlier one ends just before this frame.
            new['end'], new['blend'] = seg['end'], seg['blend']
            seg['end'], seg['blend'] = frame - 1, 0
        elif seg['start'] < frame and release is not None and frame < release:
            # Inside an earlier pin's blend-out: cut the blend short here.
            seg['blend'] = frame - 1 - seg['end']
    following = min((s for s in segs if s['start'] > frame),
                    key=lambda s: s['start'], default=None)
    if new['end'] is None and following is not None:
        # Runs straight into the next pin, which so has no room to ease in.
        new['end'] = following['start'] - 1
        following['blend_in'] = 0
    segs.append(new)
    _store(obj, meta)
    rebuild(context, arm, pb)


def _end_target(segs, frame):
    """The pin End Pin Here on ``frame`` acts on, and whether it reaches
    backward (the pin starts after ``frame``). A pin running on ``frame`` ends
    there; otherwise an open pin waiting later on (Pin Here on its contact
    frame, then End Pin Here earlier) reaches back; otherwise the nearest
    earlier pin is extended, or failing that the next one reaches back."""
    before = next((s for s in reversed(segs) if s['start'] <= frame), None)
    after = next((s for s in segs if s['start'] > frame), None)
    if before is not None and (before['end'] is None or frame <= before['end']):
        return before, False
    if after is not None and after['end'] is None:
        return after, True
    if before is not None:
        return before, False
    return after, after is not None


def end(context, arm, pb, frame, blend=0):
    """End a pin on ``frame``. For a pin that starts later, ``frame`` becomes
    its first held frame (it keeps its snapshot) and ``blend`` eases in before
    it; otherwise ``frame`` is its last held frame and ``blend`` eases out."""
    frame, blend = int(frame), max(0, int(blend))
    meta = _meta(arm, pb)
    segs = meta['segments'] if meta else []
    seg, backward = _end_target(segs, frame)
    if seg is None:
        raise ValueError(f'{pb.name} has no pin to end on frame {frame}')
    if backward:
        previous = next((s for s in reversed(segs) if s['start'] <= frame), None)
        release = _release(previous) if previous is not None else None
        if release is not None and release > _entry_limit({'start': frame, 'blend_in': blend}):
            raise ValueError(f'{pb.name}: the previous pin releases on frame {release}; '
                             'shorten the blend')
        if seg['end'] is None:
            seg['end'] = seg['start']   # held up to the frame it was pinned on
        seg['start'], seg['blend_in'] = frame, blend
    else:
        following = next((s for s in segs if s['start'] > frame), None)
        if following is not None and frame + 1 + blend > _entry_limit(following):
            raise ValueError(f'{pb.name}: the next pin starts on frame {following["start"]}; '
                             'shorten the release blend')
        seg['end'], seg['blend'] = frame, blend
    _store(holder(arm, pb), meta)
    rebuild(context, arm, pb)


def clear(context, arm, pb, frame):
    found = segment_at(arm, pb, int(frame), include_blend=True)
    if found is None:
        raise ValueError(f'{pb.name} is not pinned on frame {frame}')
    meta = _meta(arm, pb)
    meta['segments'] = [s for s in meta['segments'] if s['start'] != found[0]]
    if not meta['segments']:
        remove(arm, pb, context)
        return
    _store(holder(arm, pb), meta)
    rebuild(context, arm, pb)


def _remove_chain(arm, names):
    for name in names:
        bone = arm.pose.bones.get(name)
        con = bone.constraints.get(OUT) if bone else None
        if con is not None:
            bone.constraints.remove(con)
    for role in GHOST_ROLES:
        obj = ghost(arm, role)
        if obj is None:
            continue
        for name in names:
            bone = obj.pose.bones.get(name)
            for con in list(bone.constraints) if bone else []:
                if con.name in GHOST_CONSTRAINTS:
                    if con.name == BEND:
                        con.driver_remove('influence')
                    bone.constraints.remove(con)
        if not any(b.constraints for b in obj.pose.bones):
            data = obj.data
            bpy.data.objects.remove(obj, do_unlink=True)
            if data.users == 0:
                bpy.data.armatures.remove(data)


def remove(arm, pb, context=None):
    name = pb.name
    meta = _meta(arm, pb)
    names = tuple(meta['chain']) if meta and meta.get('chain') else chain(arm, pb)
    paths = {con.path_from_id('influence') for _, con in _constraints(arm, pb, names)}
    for fc in list(_fcurves(arm)):
        if fc.data_path in paths:
            _remove_fcurve(arm, fc)
    con = constraint(pb)
    if con is not None:
        pb.constraints.remove(con)
    if names:
        _remove_chain(arm, names)
    for obj in [o for o in bpy.data.objects if o.get(OWNER) == arm and o.get(BONE) == name]:
        bpy.data.objects.remove(obj, do_unlink=True)
    arm.update_tag()


def remove_bones(arm, names):
    """Clean up pins on bones that are about to be deleted (IK removal)."""
    for name in names:
        pb = arm.pose.bones.get(name)
        if pb is not None and (constraint(pb) is not None or holder(arm, pb) is not None):
            remove(arm, pb)


# ---------------------------------------------------------------------------- UI

def _endable(arm, pb, frame):
    """With nothing selected End Pin Here ends earlier pins and open later ones."""
    meta = _meta(arm, pb)
    seg, backward = _end_target(meta['segments'], frame) if meta else (None, False)
    return seg is not None and (not backward or seg['end'] is None)


class SUB_OP_ik_pin(Operator):
    bl_idname = 'sub.ik_pin'
    bl_label = 'Pin in Place'
    bl_description = ('Hold a limb exactly where it is on a chosen frame, '
                      'for foot planting and contact holds')
    bl_options = {'REGISTER', 'UNDO'}
    action: EnumProperty(items=[
        ('PIN', 'Pin Here', 'Snapshot the limb on this frame and hold it there from here on'),
        ('RESUME', 'Resume Pin', "Pin from this frame on, holding exactly an earlier pin's "
         'spot (the latest one, or the one on From Pin Frame) instead of this frame'),
        ('END', 'End Pin Here', 'Keep holding through this frame, release on the next. '
         'Before a pin started later, hold that pin from this frame instead'),
        ('CLEAR', 'Clear Pin', 'Delete the pin covering this frame'),
        ('REMOVE', 'Remove All Pins', 'Delete every pin on the bone'),
    ], options={'SKIP_SAVE'})
    # SKIP_SAVE: Blender otherwise reuses the last call's values, so a trash
    # button press on FootIKR would make the next Pin Here act on FootIKR
    # instead of the selection.
    bone: StringProperty(description='Bone to act on; empty uses the selected pose bones',
                         options={'SKIP_SAVE'})
    source: IntProperty(name='From Pin Frame', default=0, min=0, options={'SKIP_SAVE'},
                        description='Resume Pin: copy the pin running on this frame; '
                                    '0 copies the latest pin before the current frame')

    def _bones(self, context, arm):
        if self.bone:
            pb = arm.pose.bones.get(self.bone)
            return [pb] if pb else []
        selected = [pb for pb in (getattr(context, 'selected_pose_bones', None) or [])
                    if pb.id_data == arm]
        if self.action == 'REMOVE' and not selected:
            return pinned_bones(arm)
        if self.action in {'END', 'CLEAR'}:
            if selected:
                return [pb for pb in selected if constraint(pb) is not None]
            # Nothing selected: act on every pin running on this frame.
            frame = context.scene.frame_current
            if self.action == 'CLEAR':
                return [pb for pb in pinned_bones(arm)
                        if segment_at(arm, pb, frame, include_blend=True)]
            return [pb for pb in pinned_bones(arm) if _endable(arm, pb, frame)]
        return selected

    def execute(self, context):
        from ..create_animation_rig import find_target_armature
        arm = find_target_armature(context)
        if arm is None or arm.type != 'ARMATURE':
            self.report({'ERROR'}, 'Select an armature')
            return {'CANCELLED'}
        bones = self._bones(context, arm)
        names = [pb.name for pb in bones]
        if not bones:
            self.report({'ERROR'}, 'Select the pinned or to-be-pinned bone(s) in Pose Mode, such as FootIKL')
            return {'CANCELLED'}
        frame = context.scene.frame_current
        blend = context.scene.sub_pin_release_blend
        notes = []
        try:
            for name in names:
                pb = arm.pose.bones[name]
                if self.action == 'PIN':
                    pin(context, arm, pb, frame)
                elif self.action == 'RESUME':
                    pin(context, arm, pb, frame, self.source)
                elif self.action == 'END':
                    end(context, arm, pb, frame, blend)
                    misses = reach_errors(context, arm, arm.pose.bones[name])
                    if misses:
                        notes.append(f'{name}: {len(misses)} frame(s) out of reach '
                                     f'(up to {max(misses.values()):.3f})')
                elif self.action == 'CLEAR':
                    clear(context, arm, pb, frame)
                elif self.action == 'REMOVE':
                    remove(arm, pb, context)
        except ValueError as error:
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}
        context.view_layer.update()
        if notes:
            self.report({'WARNING'}, '; '.join(notes) + '. The limb cannot stretch that far; '
                        'shorten the pin or let the body come closer')
        return {'FINISHED'}


def draw(layout, context, arm, *, flat=False):
    """Pin in Place controls. ``flat`` skips the box and title, for callers that
    supply their own collapsible section header."""
    if arm is None or arm.type != 'ARMATURE':
        return
    if flat:
        box = layout.column()
    else:
        box = layout.box()
        box.label(text='Pin in Place', icon='PINNED')
    frame = context.scene.frame_current
    selected = [pb for pb in (getattr(context, 'selected_pose_bones', None) or [])
                if pb.id_data == arm]
    pinned = pinned_bones(arm)
    held = any(segment_at(arm, pb, frame) for pb in selected if constraint(pb))
    # With nothing selected, End and Clear act on the pins running on this frame.
    running = any(segment_at(arm, pb, frame, include_blend=True) for pb in pinned)
    row = box.row(align=True)
    sub = row.row(align=True)
    sub.enabled = bool(selected)
    sub.operator('sub.ik_pin', text='Re-pin Here' if held else 'Pin Here', icon='PINNED').action = 'PIN'
    # Resume: hold an earlier pin's exact spot again (a foot returning to the
    # same contact). Adjust Last Operation picks a specific earlier pin.
    sub = row.row(align=True)
    sub.enabled = any(resume_source(arm, pb, frame) for pb in selected)
    sub.operator('sub.ik_pin', text='Resume Pin', icon='LOOP_BACK').action = 'RESUME'
    sub = row.row(align=True)
    sub.enabled = bool(selected) or bool(pinned)
    sub.operator('sub.ik_pin', text='End Pin Here', icon='UNPINNED').action = 'END'
    row = box.row(align=True)
    row.prop(context.scene, 'sub_pin_release_blend')
    sub = row.row(align=True)
    sub.enabled = held or (not selected and running)
    sub.operator('sub.ik_pin', text='', icon='X').action = 'CLEAR'
    if not selected:
        box.label(text='Select IK controls in Pose Mode.', icon='INFO')
    for pb in pinned:
        row = box.row(align=True)
        active = segment_at(arm, pb, frame) is not None
        row.label(text=f'{pb.name}: {describe(arm, pb)}', icon='DECORATE_LOCKED' if active else 'BLANK1')
        op = row.operator('sub.ik_pin', text='', icon='TRASH')
        op.action, op.bone = 'REMOVE', pb.name


def register():
    bpy.utils.register_class(SUB_OP_ik_pin)
    bpy.types.Scene.sub_pin_release_blend = IntProperty(
        name='Release Blend', default=0, min=0, max=120,
        description='Frames to ease between the pin and the animation at End Pin Here: after it '
                    'for a pin started earlier, before it for a pin started later; 0 switches instantly')


def unregister():
    if hasattr(bpy.types.Scene, 'sub_pin_release_blend'):
        del bpy.types.Scene.sub_pin_release_blend
    bpy.utils.unregister_class(SUB_OP_ik_pin)
