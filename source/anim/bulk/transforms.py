"""Local bone transforms as stored in .nuanmb files, without Blender.

4x4 matrices are tuples of rows that multiply column vectors.
"""

from __future__ import annotations

import math

from ....dependencies import ssbh_data_py

CHANNELS = ('translation', 'rotation', 'scale')
# Swing and helper bones are driven by the game, so they never gain new tracks.
GAME_DRIVEN_PREFIXES = ('S_', 'H_')
IDENTITY = tuple(tuple(float(i == j) for j in range(4)) for i in range(4))
_ONE = (1.0, 1.0, 1.0)


def multiply(a, b):
    return tuple(tuple(sum(a[i][k] * b[k][j] for k in range(4)) for j in range(4)) for i in range(4))


def _invert(m):
    """Invert an affine matrix."""
    (a, b, c, x), (d, e, f, y), (g, h, i, z) = m[:3]
    det = a * (e * i - f * h) - b * (d * i - f * g) + c * (d * h - e * g)
    if abs(det) < 1e-12:
        raise ValueError('A selected bone is scaled to zero, so its children cannot be kept in place.')
    rows = (
        ((e * i - f * h) / det, (c * h - b * i) / det, (b * f - c * e) / det),
        ((f * g - d * i) / det, (a * i - c * g) / det, (c * d - a * f) / det),
        ((d * h - e * g) / det, (b * g - a * h) / det, (a * e - b * d) / det),
    )
    return tuple(r + (-(r[0] * x + r[1] * y + r[2] * z),) for r in rows) + ((0.0, 0.0, 0.0, 1.0),)


def difference(a, b):
    return max(abs(x - y) for row, other in zip(a, b) for x, y in zip(row, other))


def compose(translation, rotation, scale, parent_scale=_ONE):
    """Translation * inverse parent scale * rotation (x, y, z, w) * scale."""
    x, y, z, w = rotation
    length = math.sqrt(x * x + y * y + z * z + w * w) or 1.0
    x, y, z, w = x / length, y / length, z / length, w / length
    basis = (
        (1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)),
        (2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)),
        (2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)),
    )
    return tuple(
        tuple(basis[i][j] * scale[j] / parent_scale[i] for j in range(3)) + (translation[i],)
        for i in range(3)
    ) + ((0.0, 0.0, 0.0, 1.0),)


def decompose(m, parent_scale=_ONE):
    """Inverse of compose: (translation, rotation, scale)."""
    m3 = [[m[i][j] * parent_scale[i] for j in range(3)] for i in range(3)]
    scale = [math.sqrt(sum(m3[i][j] ** 2 for i in range(3))) for j in range(3)]
    det = (m3[0][0] * (m3[1][1] * m3[2][2] - m3[1][2] * m3[2][1])
           - m3[0][1] * (m3[1][0] * m3[2][2] - m3[1][2] * m3[2][0])
           + m3[0][2] * (m3[1][0] * m3[2][1] - m3[1][1] * m3[2][0]))
    if det < 0:
        scale = [-value for value in scale]
    r = [[m3[i][j] / scale[j] if abs(scale[j]) > 1e-12 else float(i == j) for j in range(3)] for i in range(3)]
    # Start from the largest component so the division stays accurate.
    trace = r[0][0] + r[1][1] + r[2][2]
    if trace > 0:
        t = math.sqrt(trace + 1) * 2
        q = [(r[2][1] - r[1][2]) / t, (r[0][2] - r[2][0]) / t, (r[1][0] - r[0][1]) / t, t / 4]
    else:
        i = max(range(3), key=lambda n: r[n][n])
        j, k = (i + 1) % 3, (i + 2) % 3
        t = math.sqrt(max(1 + r[i][i] - r[j][j] - r[k][k], 1e-12)) * 2
        q = [0.0, 0.0, 0.0, (r[k][j] - r[j][k]) / t]
        q[i], q[j], q[k] = t / 4, (r[j][i] + r[i][j]) / t, (r[k][i] + r[i][k]) / t
    length = math.sqrt(sum(value * value for value in q)) or 1.0
    return [m[i][3] for i in range(3)], [value / length for value in q], scale


def at(values, frame):
    """Tracks hold one value per frame, or a single value for the whole animation."""
    return values[frame] if frame < len(values) else values[-1]


def collapse(values):
    """Reduce values that never change to one."""
    first = values[0]
    if all(v.scale == first.scale and v.rotation == first.rotation
           and v.translation == first.translation for v in values):
        return values[:1]
    return values


class Skeleton:
    """Bone parents and rest transforms from a model.nusktb."""

    def __init__(self, data):
        bones = data.bones
        self.parents = {
            bone.name: None if bone.parent_index is None else bones[bone.parent_index].name for bone in bones}
        # The file stores the transpose of the matrices used here.
        self.rests = {
            bone.name: tuple(tuple(float(bone.transform[j][i]) for j in range(4)) for i in range(4))
            for bone in bones}
        self.rest_parts = {name: decompose(matrix) for name, matrix in self.rests.items()}
        # Parents first; the file does not promise that order.
        self.ordered = sorted(self.parents, key=self._depth)

    def _depth(self, name):
        seen = set()
        while self.parents[name] is not None and name not in seen:
            seen.add(name)
            name = self.parents[name]
        return len(seen)

    def __contains__(self, name):
        return name in self.rests

    def rest_transform(self, name):
        translation, rotation, scale = self.rest_parts[name]
        return ssbh_data_py.anim_data.Transform(list(scale), list(rotation), list(translation))


def read_skeleton(path):
    return Skeleton(ssbh_data_py.skel_data.read_skel(str(path)))


def merge_channels(base, other, channels):
    """``base`` per frame, with ``channels`` taken from ``other``."""
    transform = ssbh_data_py.anim_data.Transform
    return collapse([
        transform(*(
            getattr(at(other if channel in channels else base, frame), channel)
            for channel in ('scale', 'rotation', 'translation')))
        for frame in range(max(len(base), len(other)))
    ])


def preserve_children(skeleton, tracks, removed, reset):
    """Tracks that keep bones in place once other bones change.

    ``tracks`` maps bone names to their Transform tracks. Bones in ``removed``
    lose their track; ``reset`` maps bones to the new values of theirs. Returns
    ({bone: (values, compensate_scale)}, [bones that could not be matched exactly]).
    """
    rests, rest_parts = skeleton.rests, skeleton.rest_parts
    result, inexact = {}, []

    def compensates(track):
        return track is not None and track.compensate_scale and not track.transform_flags.override_compensate_scale

    def scale_of(values, track, frame):
        """Scale a child compensates for: only an animated parent has one."""
        if track is not None and track.transform_flags.override_scale:
            return _ONE
        return [value if abs(value) > 1e-8 else 1.0 for value in at(values, frame).scale]

    def old_scale(name, frame):
        track = tracks.get(name)
        return _ONE if track is None else scale_of(track.values, track, frame)

    def new_scale(name, frame):
        if name in removed:
            return _ONE
        if name in reset:
            return scale_of(reset[name], tracks[name], frame)
        if name in result:
            return scale_of(result[name][0], None, frame)
        return old_scale(name, frame)

    def local(name, track, values, frame, parent_scale):
        value, flags = at(values, frame), track.transform_flags
        translation, rotation, scale = rest_parts[name]
        return compose(
            translation if flags.override_translation else value.translation,
            rotation if flags.override_rotation else value.rotation,
            scale if flags.override_scale else value.scale,
            parent_scale,
        )

    # How far each bone's space moved: inverse(new world) * old world, per frame.
    # Bones that stay in place have no entry.
    moved = {}
    for name in skeleton.ordered:
        parent = skeleton.parents[name]
        track = tracks.get(name)
        scaled = parent is not None and compensates(track)
        edited = track is not None and (name in removed or name in reset)
        follows = edited or name in removed or (track is None and name.startswith(GAME_DRIVEN_PREFIXES))
        parent_moved = moved.get(parent)
        # A rewritten or removed parent can have a new scale for this bone to compensate.
        rescaled = scaled and (parent in result or parent in reset or parent in removed)
        if parent_moved is None and not rescaled and not edited:
            continue

        count = max(
            len(track.values) if track is not None else 1,
            len(parent_moved) if parent_moved is not None else 1,
            len(tracks[parent].values) if scaled and parent in tracks else 1,
            len(result[parent][0]) if scaled and parent in result else 1,
        )
        # The bone's old transform, expressed in its parent's new space.
        targets, unchanged = [], True
        for frame in range(count):
            old = rests[name] if track is None else local(
                name, track, track.values, frame, old_scale(parent, frame) if scaled else _ONE)
            targets.append((old, old if parent_moved is None else multiply(at(parent_moved, frame), old)))
        if follows:
            spaces = []
            for frame, (_, target) in enumerate(targets):
                if track is None or name in removed:
                    new = rests[name]
                else:
                    new = local(name, track, reset[name], frame, new_scale(parent, frame) if scaled else _ONE)
                spaces.append(multiply(_invert(new), target))
            if any(difference(space, IDENTITY) > 1e-5 for space in spaces):
                moved[name] = spaces
            continue

        values, error, previous = [], 0.0, None
        for frame, (old, target) in enumerate(targets):
            parent_scale = new_scale(parent, frame) if scaled else _ONE
            translation, rotation, scale = decompose(target, parent_scale)
            if previous is None and track is not None:
                previous = at(track.values, frame).rotation
            # q and -q are the same rotation; stay on one side between frames.
            if previous is not None and sum(a * b for a, b in zip(rotation, previous)) < 0:
                rotation = [-value for value in rotation]
            previous = rotation
            error = max(error, difference(compose(translation, rotation, scale, parent_scale), target))
            unchanged = unchanged and difference(old, target) <= 1e-5
            values.append(ssbh_data_py.anim_data.Transform(scale, rotation, translation))
        if unchanged and not rescaled:
            continue
        result[name] = (collapse(values), scaled)
        if error > 1e-3:
            inexact.append(name)
    return result, inexact
