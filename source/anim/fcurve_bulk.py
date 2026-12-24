"""Write many keyframes per channel in one pass.

``pose_bone.keyframe_insert()`` resolves an RNA path, finds or creates the
F-curve, inserts one point, and re-sorts the keyframe array -- per channel, per
bone, per frame. A 300-frame bake of a dozen bones is tens of thousands of
those calls, and the sorting makes it worse than linear.

Blender's bulk path (``keyframe_points.add()`` plus ``foreach_set()``) writes a
whole channel in one call. ``source/anim/import_anim.py`` already relies on it
for imported bone transforms; this module generalizes that into something the
bake and match loops can use, including merging against keys the channel
already holds.

Typical use::

    writer = PoseKeyWriter(armature_object)
    for frame in frames:
        ...
        writer.stash_pose_bone(pose_bone, frame)
    writer.flush()

Quaternion sign continuity is handled at flush time across the whole stashed
run, which is more reliable than the running ``previous`` dict the per-frame
inserts used -- it cannot be thrown off by bones stashed out of order.
"""
import bpy
import numpy as np
from bisect import bisect_left, bisect_right

from .fcurve_compat import ensure_fcurve_for_datablock, find_fcurve, writable_bake_curves

# Blender's fcurve.update() deduplicates keyframes closer than BEZT_BINARYSEARCH_THRESH (0.01).
FRAME_EPSILON = 0.0105


def _enum_value(rna_type, property_name, identifier):
    """Int backing an enum identifier, for foreach_set on enum properties."""
    prop = rna_type.bl_rna.properties[property_name]
    return prop.enum_items[identifier].value


def _interpolation_value(identifier):
    return _enum_value(bpy.types.Keyframe, 'interpolation', identifier)


def _rotation_channel(rotation_mode):
    """(property name, channel count) for a bone's rotation mode."""
    if rotation_mode == 'QUATERNION':
        return 'rotation_quaternion', 4
    if rotation_mode == 'AXIS_ANGLE':
        return 'rotation_axis_angle', 4
    return 'rotation_euler', 3


def align_quaternions(values):
    """Negate quaternions that flip hemisphere, so interpolation takes the short arc.

    Mirrors what the per-frame ``_key`` helper did with its ``previous`` dict,
    but over the finished sequence.
    """
    aligned = []
    previous = None
    for quaternion in values:
        current = list(quaternion)
        if previous is not None:
            dot = sum(a * b for a, b in zip(previous, current))
            if dot < 0.0:
                current = [-component for component in current]
        aligned.append(current)
        previous = current
    return aligned


class PoseKeyWriter:
    """Accumulate keyframes, then write each channel in a single pass.

    ``id_data`` is the datablock the keys belong to -- the armature object for
    pose bones. The action is resolved at flush time, so this cooperates with
    the bake-time action binding the callers set up.
    """

    def __init__(self, id_data, interpolation='LINEAR', *, continuous_euler=False):
        self.id_data = id_data
        self.interpolation = interpolation
        # (data_path, index) -> {'group': str, 'frames': [], 'values': []}
        self._channels = {}
        # data_path -> (channels, frames, rows): whole vectors held back from
        # _channels until they are needed. A match stashes tens of thousands of
        # components; appending one row per vector instead of one value per
        # component is most of what stashing costs.
        self._vectors = {}
        self._quaternion_paths = set()
        # pose-bone name -> path_from_id(), which is an RNA call per stash.
        self._bone_paths = {}
        self._continuous_euler = continuous_euler
        self._previous_euler = {}

    # -- stashing -------------------------------------------------------------

    def stash_channel(self, data_path, index, frame, value, group=''):
        if data_path in self._vectors:
            # Keep this key after the vector rows already stashed for it.
            self._expand(data_path)
        key = (data_path, index)
        channel = self._channels.get(key)
        if channel is None:
            channel = self._channels[key] = {'group': group, 'frames': [], 'values': []}
        channel['frames'].append(float(frame))
        channel['values'].append(float(value))

    def stash_vector(self, data_path, frame, values, group='', quaternion=False):
        values = tuple(values)
        if quaternion:
            self._quaternion_paths.add(data_path)
        vector = self._vectors.get(data_path)
        if vector is None:
            if any((data_path, index) in self._channels for index in range(len(values))):
                # Already stashed per component; stay in that representation.
                for index, value in enumerate(values):
                    self.stash_channel(data_path, index, frame, value, group)
                return
            # Register the channels now so flush order is first-stash order,
            # exactly as when every component was stashed individually.
            channels = []
            for index in range(len(values)):
                channel = self._channels[(data_path, index)] = {
                    'group': group, 'frames': [], 'values': []}
                channels.append(channel)
            vector = self._vectors[data_path] = (channels, [], [])
        elif len(values) != len(vector[0]):
            self._expand(data_path)
            for index, value in enumerate(values):
                self.stash_channel(data_path, index, frame, value, group)
            return
        vector[1].append(float(frame))
        vector[2].append(values)

    def _expand(self, data_path):
        """Move one path's held-back vector rows into its channels."""
        channels, frames, rows = self._vectors.pop(data_path)
        for index, channel in enumerate(channels):
            channel['frames'].extend(frames)
            channel['values'].extend(float(row[index]) for row in rows)

    def _expand_all(self):
        for data_path in list(self._vectors):
            self._expand(data_path)

    def mark_quaternion(self, data_path):
        """Hemisphere-align this 4-channel path on flush, like stash_pose_bone does."""
        self._quaternion_paths.add(data_path)

    def stash_pose_bone(self, pose_bone, frame):
        """Stash the bone's current basis transform: location, rotation, scale.

        Matches the channel set the per-frame ``_key_pose_bone`` wrote, so
        callers can swap one for the other without changing what lands in the
        action.
        """
        group = pose_bone.name
        base = self._bone_paths.get(group)
        if base is None:
            base = self._bone_paths[group] = pose_bone.path_from_id()
        self.stash_vector(f'{base}.location', frame, pose_bone.location, group)
        self.stash_vector(f'{base}.scale', frame, pose_bone.scale, group)

        mode = pose_bone.rotation_mode
        if mode == 'QUATERNION':
            rotation_path = f'{base}.rotation_quaternion'
            self.stash_vector(rotation_path, frame, pose_bone.rotation_quaternion, group)
            self._quaternion_paths.add(rotation_path)
        elif mode == 'AXIS_ANGLE':
            rotation_path = f'{base}.rotation_axis_angle'
            angle, ax, ay, az = pose_bone.rotation_axis_angle
            if self._continuous_euler:
                from mathutils import Quaternion
                rot = Quaternion((ax, ay, az), angle)
                if rot.w < 0.0:
                    rot = -rot
                axis, angle = rot.to_axis_angle()
                values = (angle, axis[0], axis[1], axis[2])
            else:
                values = (angle, ax, ay, az)
            self.stash_vector(rotation_path, frame, values, group)
        else:
            rotation_path = f'{base}.rotation_euler'
            euler = pose_bone.rotation_euler.copy()
            if self._continuous_euler:
                previous = self._previous_euler.get(base)
                if previous and frame > previous[0]:
                    if min(abs(v) for v in pose_bone.scale) < 1e-8:
                        euler = previous[1].copy()
                    else:
                        euler.make_compatible(previous[1])
                self._previous_euler[base] = (frame, euler)
            self.stash_vector(rotation_path, frame, euler, group)

    def stash_matrix_basis(self, pose_bone, frame, basis, rotation_mode=None, *, components=None, collapsed_rotation=None):
        """Stash a basis matrix without assigning it to the bone first."""
        if basis is None:
            raise ValueError(
                f'{pose_bone.name}: no basis to stash -- the caller should have '
                'fallen back to setting pose_bone.matrix and evaluating')
        mode = rotation_mode or pose_bone.rotation_mode
        translation, rotation, scale = basis.decompose()
        if collapsed_rotation is not None:
            rotation = collapsed_rotation
        base = self._bone_paths.get(pose_bone.name)
        if base is None:
            base = self._bone_paths[pose_bone.name] = pose_bone.path_from_id()
        group = pose_bone.name
        for prop, values in (('location', translation), ('scale', scale)):
            if components is None:
                self.stash_vector(f'{base}.{prop}', frame, values, group)
            else:
                for index, value in enumerate(values):
                    if (prop, index) in components:
                        self.stash_channel(f'{base}.{prop}', index, frame, value, group)
        if components is not None and 'rotation' not in components:
            return

        if mode == 'QUATERNION':
            path = f'{base}.rotation_quaternion'
            self.stash_vector(path, frame, rotation, group)
            self._quaternion_paths.add(path)
        elif mode == 'AXIS_ANGLE':
            if rotation.w < 0.0:
                rotation = -rotation
            axis, angle = rotation.to_axis_angle()
            self.stash_vector(f'{base}.rotation_axis_angle', frame,
                              (angle, axis[0], axis[1], axis[2]), group)
        else:
            previous = self._previous_euler.get(base)
            if collapsed_rotation is None and min(abs(v) for v in scale) < 1e-8 and previous and frame > previous[0]:
                # Zero scale erases orientation from basis.decompose(); keep continuity.
                euler = previous[1].copy()
            else:
                euler = (rotation.to_euler(mode, previous[1]) if previous and frame > previous[0]
                         else rotation.to_euler(mode))
            if self._continuous_euler:
                self._previous_euler[base] = (frame, euler)
            self.stash_vector(f'{base}.rotation_euler', frame, euler, group)

    def stash_trs_batch(self, pose_bone, frames, trans, quats, scales,
                        rotation_mode=None, *, components=None, collapsed_rotations=None):
        """Stash pre-decomposed (N, 3) trans, (N, 4) wxyz quats, (N, 3) scales for one bone."""
        n = len(frames)
        if not n:
            return
        group = pose_bone.name
        base = self._bone_paths.get(group)
        if base is None:
            base = self._bone_paths[group] = pose_bone.path_from_id()
        frame_list = [float(f) for f in frames]

        def extend_channel(path, idx, values):
            if path in self._vectors:
                self._expand(path)
            key = (path, idx)
            channel = self._channels.get(key)
            if channel is None:
                channel = {'group': group, 'frames': [], 'values': []}
                self._channels[key] = channel
            channel['frames'].extend(frame_list)
            channel['values'].extend(values)

        for prop, arr in (('location', trans), ('scale', scales)):
            path = f'{base}.{prop}'
            for idx in range(3):
                if components is None or (prop, idx) in components:
                    extend_channel(path, idx, arr[:, idx].tolist())

        if components is not None and 'rotation' not in components:
            return

        if collapsed_rotations:
            quats = quats.copy()
            for i, rot in collapsed_rotations.items():
                quats[i] = (rot.w, rot.x, rot.y, rot.z)

        mode = rotation_mode or pose_bone.rotation_mode
        if mode == 'QUATERNION':
            path = f'{base}.rotation_quaternion'
            for idx in range(4):
                extend_channel(path, idx, quats[:, idx].tolist())
            self._quaternion_paths.add(path)
        elif mode == 'AXIS_ANGLE':
            path = f'{base}.rotation_axis_angle'
            q_aa = np.where(quats[:, :1] < 0.0, -quats, quats)
            w = np.clip(q_aa[:, 0], -1.0, 1.0)
            angles = 2.0 * np.arccos(w)
            sin_half = np.sqrt(np.maximum(1.0 - w * w, 0.0))
            axes = np.where(sin_half[:, None] > 1e-8, q_aa[:, 1:] / np.maximum(sin_half[:, None], 1e-8),
                            np.array([0.0, 1.0, 0.0]))
            extend_channel(path, 0, angles.tolist())
            for idx in range(3):
                extend_channel(path, idx + 1, axes[:, idx].tolist())
        else:
            from mathutils import Quaternion
            path = f'{base}.rotation_euler'
            prev = self._previous_euler.get(base)
            ex, ey, ez = [], [], []
            zero_scale = np.min(np.abs(scales), axis=1) < 1e-8
            for i, frame in enumerate(frame_list):
                if (collapsed_rotations is None or i not in collapsed_rotations) and zero_scale[i] and prev and frame > prev[0]:
                    euler = prev[1].copy()
                else:
                    q = Quaternion(quats[i])
                    euler = q.to_euler(mode, prev[1]) if prev and frame > prev[0] else q.to_euler(mode)
                if self._continuous_euler:
                    prev = (frame, euler)
                ex.append(float(euler.x))
                ey.append(float(euler.y))
                ez.append(float(euler.z))
            if prev is not None and self._continuous_euler:
                self._previous_euler[base] = prev
            extend_channel(path, 0, ex)
            extend_channel(path, 1, ey)
            extend_channel(path, 2, ez)

    def __bool__(self):
        return bool(self._channels)

    # -- flushing -------------------------------------------------------------

    def _align_quaternion_channels(self):
        """Apply hemisphere alignment across each quaternion channel group."""
        for path in self._quaternion_paths:
            components = [self._channels.get((path, index)) for index in range(4)]
            if any(channel is None for channel in components):
                continue
            length = len(components[0]['values'])
            if any(len(channel['values']) != length for channel in components):
                continue
            aligned = align_quaternions(
                [[channel['values'][i] for channel in components] for i in range(length)])
            for index, channel in enumerate(components):
                channel['values'] = [row[index] for row in aligned]

    def _ensure_action(self):
        """The action to key into, created if the ID has none.

        keyframe_insert() creates one implicitly, so callers that used to key
        per frame relied on it -- baking onto a rig with no action yet has to
        keep working.
        """
        from ..core.blender_compat import assign_action

        if self.id_data.animation_data is None:
            self.id_data.animation_data_create()
        anim = self.id_data.animation_data
        if anim.action is None:
            assign_action(anim, bpy.data.actions.new(name=f'{self.id_data.name}Action'))
        return anim.action

    def _resolve_fcurve(self, action, data_path, index, group, existing=None):
        fcurve = (find_fcurve(action, data_path, index=index) if existing is None
                  else existing.get((data_path, index)))
        if fcurve is not None:
            return fcurve
        return ensure_fcurve_for_datablock(
            action, self.id_data, data_path, index=index, action_group=group)

    def flush(self, action=None, *, strict=False, preserve_groups=(), stepped_groups=None):
        """Write every stashed channel. Strict bakes require a writable assigned slot."""
        if not self._channels:
            return 0

        if action is None:
            action = self._ensure_action()

        self._expand_all()
        self._align_quaternion_channels()
        existing = None
        if strict:
            if self.id_data.animation_data.action != action:
                raise RuntimeError("Bake action is not active")
            existing = writable_bake_curves(self.id_data, {path for path, _ in self._channels})
            for driver in self.id_data.animation_data.drivers:
                if not driver.mute and (driver.data_path, driver.array_index) in self._channels:
                    raise RuntimeError(f"Cannot bake driven channel {driver.data_path}[{driver.array_index}]")
            for key, channel in self._channels.items():
                if key in existing:
                    self._subtract_modifiers(existing[key], channel)
        interpolation = _interpolation_value(self.interpolation)
        written = 0

        for (data_path, index), channel in self._channels.items():
            fcurve = self._resolve_fcurve(action, data_path, index, channel['group'], existing)
            if fcurve is None:
                if strict:
                    raise RuntimeError(f"Cannot create bake channel {data_path}[{index}]")
                continue
            jumps = stepped_groups.get(channel['group']) if stepped_groups else None
            if fcurve.keyframe_points and channel['group'] in preserve_groups:
                self._update_keys(fcurve, channel['frames'], channel['values'], jumps=jumps)
                written += len(channel['frames'])
                continue
            merged = self._merge(fcurve, channel['frames'], channel['values'], interpolation)
            if jumps:
                # The last segment leading into a held key must not ramp.
                low = min(channel['frames']) - FRAME_EPSILON
                high = max(channel['frames']) + FRAME_EPSILON
                constant = _interpolation_value('CONSTANT')
                jump_list = None if jumps is True else sorted(jumps)
                for i, (t, value, _) in enumerate(merged):
                    if not (low <= t <= high):
                        continue
                    if jumps is True:
                        merged[i] = (t, value, constant)
                    elif i + 1 < len(merged):
                        nxt = merged[i + 1][0]
                        pos = bisect_left(jump_list, nxt - FRAME_EPSILON)
                        if pos < len(jump_list) and abs(jump_list[pos] - nxt) <= FRAME_EPSILON:
                            merged[i] = (t, value, constant)
            self._write(fcurve, merged)
            if strict and len(fcurve.keyframe_points) != len(merged):
                raise RuntimeError(f"Incomplete bake on {data_path}[{index}]")
            written += len(channel['frames'])

        self._previous_euler.clear()
        self._channels.clear()
        self._quaternion_paths.clear()
        return written

    @staticmethod
    def _subtract_modifiers(fc, channel):
        """Samples include additive offsets. Leave the modifiers live exactly once."""
        mods = [m for m in fc.modifiers if not m.mute]
        if not mods:
            return
        for mod in mods:
            if getattr(mod, 'use_additive', False) or (
                    mod.type == 'NOISE' and mod.blend_type in {'ADD', 'SUBTRACT'}):
                continue
            raise RuntimeError(f"Cannot safely bake {mod.type} modifier on {fc.data_path}")
        frames = channel['frames']
        evaluated = [fc.evaluate(f) for f in frames]
        try:
            for mod in mods:
                mod.mute = True
            channel['values'] = [v - (total - fc.evaluate(f))
                                 for f, v, total in zip(frames, channel['values'], evaluated)]
        finally:
            for mod in mods:
                mod.mute = False

    @staticmethod
    def _dedupe_samples(frames, values):
        """Drop stashed samples closer than Blender's 0.01-frame merge threshold."""
        pairs = sorted(zip(frames, values), key=lambda pair: pair[0])
        out = []
        for frame, value in pairs:
            if out and abs(frame - out[-1][0]) <= FRAME_EPSILON:
                out[-1] = (frame, value)
            else:
                out.append((frame, value))
        return out

    @staticmethod
    def _update_keys(fc, frames, values, *, jumps=None):
        """Retain authored keys and inherit the surrounding segment's interpolation."""
        points = fc.keyframe_points
        n_old = len(points)
        stashed = PoseKeyWriter._dedupe_samples(frames, values)
        if not stashed:
            return

        co = np.empty(n_old * 2, dtype=np.float64)
        hl = np.empty(n_old * 2, dtype=np.float64)
        hr = np.empty(n_old * 2, dtype=np.float64)
        interps = np.empty(n_old, dtype=np.int32)
        hl_types = np.empty(n_old, dtype=np.int32)
        hr_types = np.empty(n_old, dtype=np.int32)
        points.foreach_get('co', co)
        points.foreach_get('handle_left', hl)
        points.foreach_get('handle_right', hr)
        points.foreach_get('interpolation', interps)
        points.foreach_get('handle_left_type', hl_types)
        points.foreach_get('handle_right_type', hr_types)

        times = co[0::2].tolist()
        bezier_val = _interpolation_value('BEZIER')
        linear_val = _interpolation_value('LINEAR')
        auto_handle = _enum_value(bpy.types.Keyframe, 'handle_left_type', 'AUTO_CLAMPED')

        def nearest_index(t):
            pos = bisect_left(times, t)
            for cand in (pos - 1, pos):
                if 0 <= cand < n_old and abs(times[cand] - t) <= FRAME_EPSILON:
                    return cand
            return None

        updates = []
        missing = []
        for f, v in stashed:
            idx = nearest_index(f)
            if idx is not None:
                updates.append((idx, f, v))
            else:
                missing.append((f, v))

        high = stashed[-1][0] - FRAME_EPSILON
        for idx, _f, v in updates:
            dy = v - co[idx * 2 + 1]
            co[idx * 2 + 1] = v
            hl[idx * 2 + 1] += dy
            hr[idx * 2 + 1] += dy
            # A segment's interpolation belongs to its left key. Once dense
            # subframe keys are inserted inside a BEZIER segment, switch the
            # baked interior segments to LINEAR so multi-frame handles cannot overshoot.
            if missing and interps[idx] == bezier_val and co[idx * 2] < high:
                interps[idx] = linear_val

        n_new = len(missing)
        if n_new:
            points.add(n_new)
            new_co = np.empty(n_new * 2, dtype=np.float64)
            new_interps = np.empty(n_new, dtype=np.int32)
            for i, (f, v) in enumerate(missing):
                new_co[i * 2] = f
                new_co[i * 2 + 1] = v
                mode = int(interps[max(0, bisect_right(times, f) - 1)])
                new_interps[i] = linear_val if mode == bezier_val else mode
            co = np.concatenate((co, new_co))
            hl = np.concatenate((hl, new_co))
            hr = np.concatenate((hr, new_co))
            interps = np.concatenate((interps, new_interps))
            new_ht = np.full(n_new, auto_handle, dtype=np.int32)
            hl_types = np.concatenate((hl_types, new_ht))
            hr_types = np.concatenate((hr_types, new_ht))

            # Pre-sort by frame before foreach_set so fc.update() avoids a full C++ resort.
            order = np.argsort(co[0::2], kind='mergesort')
            co = co.reshape(-1, 2)[order].ravel()
            hl = hl.reshape(-1, 2)[order].ravel()
            hr = hr.reshape(-1, 2)[order].ravel()
            interps = interps[order]
            hl_types = hl_types[order]
            hr_types = hr_types[order]

        if jumps:
            low = stashed[0][0] - FRAME_EPSILON
            jump_high = stashed[-1][0] + FRAME_EPSILON
            constant = _interpolation_value('CONSTANT')
            jump_list = None if jumps is True else sorted(jumps)
            all_times = co[0::2]
            for i in range(len(interps)):
                t = all_times[i]
                if not (low <= t <= jump_high):
                    continue
                if jumps is True:
                    interps[i] = constant
                elif i + 1 < len(interps):
                    nxt = all_times[i + 1]
                    pos = bisect_left(jump_list, nxt - FRAME_EPSILON)
                    if pos < len(jump_list) and abs(jump_list[pos] - nxt) <= FRAME_EPSILON:
                        interps[i] = constant

        points.foreach_set('co', co)
        points.foreach_set('interpolation', interps)
        if np.any(interps == bezier_val):
            points.foreach_set('handle_left_type', hl_types)
            points.foreach_set('handle_right_type', hr_types)
            points.foreach_set('handle_left', hl)
            points.foreach_set('handle_right', hr)
        fc.update()
        if len(points) != n_old + n_new:
            raise RuntimeError(f"Incomplete bake on {fc.data_path}[{fc.array_index}]")

    @staticmethod
    def _merge(fcurve, frames, values, interpolation):
        """Existing keys outside the stashed frames, plus the stashed ones.

        Stashed frames win, which is what per-frame ``keyframe_insert`` did.

        Keys that survive keep their own interpolation. The channel is
        rewritten wholesale, so without carrying that through, keying a single
        frame would relinearise every other segment on the curve -- something
        ``keyframe_insert`` never did.
        """
        stashed = PoseKeyWriter._dedupe_samples(frames, values)
        stashed_times = [f for f, _ in stashed]
        count = len(fcurve.keyframe_points)
        kept = []
        if count and stashed_times:
            coordinates = [0.0] * (count * 2)
            modes = [0] * count
            fcurve.keyframe_points.foreach_get('co', coordinates)
            fcurve.keyframe_points.foreach_get('interpolation', modes)
            low = stashed_times[0] - FRAME_EPSILON
            high = stashed_times[-1] + FRAME_EPSILON
            for index in range(count):
                frame = coordinates[index * 2]
                if low <= frame <= high:
                    pos = bisect_left(stashed_times, frame)
                    if ((pos < len(stashed_times) and abs(stashed_times[pos] - frame) <= FRAME_EPSILON)
                            or (pos > 0 and abs(stashed_times[pos - 1] - frame) <= FRAME_EPSILON)):
                        continue
                kept.append((frame, coordinates[index * 2 + 1], modes[index]))

        merged = kept + [(frame, value, interpolation) for frame, value in stashed]
        merged.sort(key=lambda point: point[0])
        return merged

    @staticmethod
    def _write(fcurve, points):
        fcurve.keyframe_points.clear()
        if not points:
            fcurve.update()
            return

        count = len(points)
        flat = np.empty(count * 2, dtype=np.float32)
        modes = np.empty(count, dtype=np.int32)
        for i, (frame, value, interpolation) in enumerate(points):
            flat[i * 2] = frame
            flat[i * 2 + 1] = value
            modes[i] = interpolation

        kp = fcurve.keyframe_points
        kp.add(count=count)
        kp.foreach_set('co', flat)
        kp.foreach_set('interpolation', modes)
        fcurve.update()


def set_interpolation(fcurve, identifier='LINEAR'):
    """Retype every key on a curve in one call."""
    count = len(fcurve.keyframe_points)
    if not count:
        return
    fcurve.keyframe_points.foreach_set(
        'interpolation', np.full(count, _interpolation_value(identifier), dtype=np.int32))
    fcurve.update()
