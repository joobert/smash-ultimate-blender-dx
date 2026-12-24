"""Pose-bone basis math without a depsgraph round-trip.

Setting ``pose_bone.matrix`` makes Blender convert an armature-space matrix
into the bone's ``matrix_basis``, but the conversion reads the *evaluated*
parent, so a chain has to be written parent-first with a
``view_layer.update()`` between every bone. Bake and match loops already know
every bone's target armature-space matrix up front, so the round-trips buy
nothing -- they just re-derive an arithmetic result.

``basis_from_world`` does that arithmetic directly. It models only the default
inheritance case, which is what ``BKE_armature_mat_pose_to_bone`` reduces to
when a bone inherits rotation, inherits scale in FULL mode, and uses local
location:

    pose = parent_pose @ offs_bone @ basis          (parented)
    pose = matrix_local @ basis                     (root)

where ``offs_bone`` is the bone's rest transform relative to its parent,
including the parent-length offset along Y.

Any other flag combination makes Blender compose separate rotation/scale and
location matrices, optionally orthogonalizing or rescaling them. Rather than
reimplement those branches on trust, ``basis_from_world`` returns ``None`` for
them so callers fall back to the ``pose_bone.matrix`` setter. See
``tests/test_pose_math_blender.py`` for the equivalence check against real
rig bones.
"""
import numpy as np
from mathutils import Matrix, Vector


def has_shear(basis: Matrix) -> bool:
    """Only orthogonal columns can be stored as rotation and per-axis scale."""
    x, y, z = basis.to_3x3().normalized().col
    return max(abs(x.dot(y)), abs(x.dot(z)), abs(y.dot(z))) > 1e-5


def _polar_rotation(matrix):
    # Rotational factor of a positive-determinant transform, independent of
    # stretch. Normalizing each column alone leaves a sheared frame.
    u, _, vt = np.linalg.svd(np.asarray(matrix, dtype=np.float64))
    rot = u @ vt
    if np.linalg.det(rot) < 0:
        u[:, -1] *= -1.0
        rot = u @ vt
    return Matrix(rot)


def _inv_transpose_3x3_batch(m: np.ndarray):
    """Closed-form inverse-transpose for (N, 3, 3) matrices without LAPACK overhead."""
    m00, m01, m02 = m[:, 0, 0], m[:, 0, 1], m[:, 0, 2]
    m10, m11, m12 = m[:, 1, 0], m[:, 1, 1], m[:, 1, 2]
    m20, m21, m22 = m[:, 2, 0], m[:, 2, 1], m[:, 2, 2]
    c00 = m11 * m22 - m12 * m21
    c01 = m12 * m20 - m10 * m22
    c02 = m10 * m21 - m11 * m20
    det = m00 * c00 + m01 * c01 + m02 * c02
    valid = np.abs(det) > 1e-12
    safe_det = np.where(valid, det, 1.0)
    inv_t = np.empty_like(m)
    inv_t[:, 0, 0] = c00 / safe_det
    inv_t[:, 0, 1] = c01 / safe_det
    inv_t[:, 0, 2] = c02 / safe_det
    inv_t[:, 1, 0] = (m02 * m21 - m01 * m22) / safe_det
    inv_t[:, 1, 1] = (m00 * m22 - m02 * m20) / safe_det
    inv_t[:, 1, 2] = (m01 * m20 - m00 * m21) / safe_det
    inv_t[:, 2, 0] = (m01 * m12 - m02 * m11) / safe_det
    inv_t[:, 2, 1] = (m02 * m10 - m00 * m12) / safe_det
    inv_t[:, 2, 2] = (m00 * m11 - m01 * m10) / safe_det
    return inv_t, valid


def _polar_batch(mats: np.ndarray, iters: int = 4) -> np.ndarray:
    """Vectorized SO(3) polar factor for a batch of positive-det (N, 3, 3) matrices."""
    R = mats.copy()
    for _ in range(iters):
        inv_t, valid = _inv_transpose_3x3_batch(R)
        if not np.all(valid):
            break
        n_r = np.linalg.norm(R, axis=(1, 2))
        n_inv = np.linalg.norm(inv_t, axis=(1, 2))
        if not np.all((n_r > 1e-12) & (n_inv > 1e-12)):
            break
        g = np.sqrt(n_inv / n_r)[:, None, None]
        R = 0.5 * (R * g + inv_t / g)
    # Fallback to exact SVD for any ill-conditioned or singular items.
    eye = np.eye(3, dtype=np.float64)
    err = np.max(np.abs(np.swapaxes(R, -1, -2) @ R - eye), axis=(1, 2))
    bad = (~np.isfinite(err)) | (err > 1e-6)
    if np.any(bad):
        u, _, vt = np.linalg.svd(mats[bad])
        rot = u @ vt
        neg = np.linalg.det(rot) < 0
        if np.any(neg):
            u[neg, :, -1] *= -1.0
            rot[neg] = u[neg] @ vt[neg]
        R[bad] = rot
    return R


def rotmats_to_quats(R: np.ndarray) -> np.ndarray:
    """Convert (N, 3, 3) proper rotation matrices to (N, 4) (w, x, y, z) quaternions."""
    n = R.shape[0]
    q = np.empty((n, 4), dtype=np.float64)
    r00, r01, r02 = R[:, 0, 0], R[:, 0, 1], R[:, 0, 2]
    r10, r11, r12 = R[:, 1, 0], R[:, 1, 1], R[:, 1, 2]
    r20, r21, r22 = R[:, 2, 0], R[:, 2, 1], R[:, 2, 2]
    tr = r00 + r11 + r22

    m0 = tr > 0.0
    m1 = (~m0) & (r00 >= r11) & (r00 >= r22)
    m2 = (~m0) & (~m1) & (r11 >= r22)
    m3 = (~m0) & (~m1) & (~m2)

    if np.any(m0):
        s = np.sqrt(np.maximum(tr[m0] + 1.0, 1e-30)) * 2.0
        q[m0, 0] = 0.25 * s
        q[m0, 1] = (r21[m0] - r12[m0]) / s
        q[m0, 2] = (r02[m0] - r20[m0]) / s
        q[m0, 3] = (r10[m0] - r01[m0]) / s
    if np.any(m1):
        s = np.sqrt(np.maximum(1.0 + r00[m1] - r11[m1] - r22[m1], 1e-30)) * 2.0
        q[m1, 0] = (r21[m1] - r12[m1]) / s
        q[m1, 1] = 0.25 * s
        q[m1, 2] = (r01[m1] + r10[m1]) / s
        q[m1, 3] = (r02[m1] + r20[m1]) / s
    if np.any(m2):
        s = np.sqrt(np.maximum(1.0 + r11[m2] - r00[m2] - r22[m2], 1e-30)) * 2.0
        q[m2, 0] = (r02[m2] - r20[m2]) / s
        q[m2, 1] = (r01[m2] + r10[m2]) / s
        q[m2, 2] = 0.25 * s
        q[m2, 3] = (r12[m2] + r21[m2]) / s
    if np.any(m3):
        s = np.sqrt(np.maximum(1.0 + r22[m3] - r00[m3] - r11[m3], 1e-30)) * 2.0
        q[m3, 0] = (r10[m3] - r01[m3]) / s
        q[m3, 1] = (r02[m3] + r20[m3]) / s
        q[m3, 2] = (r12[m3] + r21[m3]) / s
        q[m3, 3] = 0.25 * s
    norms = np.linalg.norm(q, axis=1, keepdims=True)
    return np.where(norms > 1e-12, q / np.maximum(norms, 1e-12), np.array([1.0, 0.0, 0.0, 0.0]))


def has_shear_batch(mats: np.ndarray) -> np.ndarray:
    """Vectorized shear test on (N, 3, 3) or (N, 4, 4) basis matrices."""
    m = mats[:, :3, :3]
    norms = np.linalg.norm(m, axis=1, keepdims=True)
    cols = np.where(norms > 1e-12, m / np.maximum(norms, 1e-12), 0.0)
    xy = np.abs(np.sum(cols[:, :, 0] * cols[:, :, 1], axis=1))
    xz = np.abs(np.sum(cols[:, :, 0] * cols[:, :, 2], axis=1))
    yz = np.abs(np.sum(cols[:, :, 1] * cols[:, :, 2], axis=1))
    return np.maximum(np.maximum(xy, xz), yz) > 1e-5


def fit_sheared_bases_batch(bases: np.ndarray, targets: np.ndarray, locals_4x4: np.ndarray):
    """Vectorized equivalent of fit_sheared_basis for (N, 4, 4) arrays.

    Returns (fitted_4x4, translations, quats_wxyz, scales).
    """
    n = bases.shape[0]
    parent = bases[:, :3, :3].copy()
    goal = targets[:, :3, :3].copy()
    trans = locals_4x4[:, :3, 3].copy()
    p_det = np.linalg.det(parent)
    g_det = np.linalg.det(goal)
    singular = (np.abs(p_det) < 1e-12) | (np.abs(g_det) < 1e-12)

    fitted = np.broadcast_to(np.eye(4, dtype=np.float64), (n, 4, 4)).copy()
    quats = np.zeros((n, 4), dtype=np.float64)
    quats[:, 0] = 1.0
    scales = np.ones((n, 3), dtype=np.float64)

    ok = ~singular
    if np.any(ok):
        P = parent[ok]
        G = goal[ok]
        pd = p_det[ok]
        gd = g_det[ok]

        neg_p = pd < 0
        if np.any(neg_p):
            P[neg_p, 0, :] *= -1.0
            G[neg_p, 0, :] *= -1.0
            gd[neg_p] *= -1.0
        neg_b = gd < 0
        if np.any(neg_b):
            G[neg_b, :, 0] *= -1.0

        orientation = _polar_batch(G, iters=4)
        rotation = np.swapaxes(_polar_batch(P, iters=4), -1, -2) @ orientation
        lengths = np.linalg.norm(G, axis=1)
        best_rotation = rotation.copy()
        best_scale = np.ones((P.shape[0], 3), dtype=np.float64)
        best_score = np.full(P.shape[0], -np.inf, dtype=np.float64)
        for step in range(4):
            axes = P @ rotation
            axis_scales = np.linalg.norm(axes, axis=1)
            step_bad = np.min(np.abs(axis_scales), axis=1) < 1e-12
            safe_axis = np.where(axis_scales > 1e-12, axis_scales, 1.0)
            scale = lengths / safe_axis
            actual = _polar_batch(axes * scale[:, None, :], iters=3)
            # Maximize tr(actual^T @ orientation) = 1 + 2 cos(theta) so extreme
            # anisotropic parent scales never diverge past the initial estimate.
            score = np.sum(actual * orientation, axis=(1, 2))
            improved = (~step_bad) & (score > best_score)
            if np.any(improved):
                best_score[improved] = score[improved]
                best_rotation[improved] = rotation[improved]
                best_scale[improved] = scale[improved]
            if step == 3:
                break
            rotation = rotation @ np.swapaxes(actual, -1, -2) @ orientation
        rotation = best_rotation
        scale = best_scale
        bad_scale = ~np.isfinite(best_score)
        if np.any(neg_b):
            scale[neg_b, 0] *= -1.0

        ok_idx = np.flatnonzero(ok)
        if np.any(bad_scale):
            singular[ok_idx[bad_scale]] = True
            keep = ~bad_scale
            ok_idx = ok_idx[keep]
            rotation = rotation[keep]
            scale = scale[keep]

        if len(ok_idx):
            fitted[ok_idx, :3, :3] = rotation * scale[:, None, :]
            fitted[ok_idx, :3, 3] = trans[ok_idx]
            quats[ok_idx] = rotmats_to_quats(rotation)
            scales[ok_idx] = scale

    if np.any(singular):
        for idx in np.flatnonzero(singular):
            loc, rot, scl = Matrix(locals_4x4[idx]).decompose()
            fitted[idx] = np.asarray(Matrix.LocRotScale(loc, rot, scl), dtype=np.float64)
            trans[idx] = (loc.x, loc.y, loc.z)
            quats[idx] = (rot.w, rot.x, rot.y, rot.z)
            scales[idx] = (scl.x, scl.y, scl.z)

    return fitted, trans, quats, scales


def decompose_batch(mats: np.ndarray):
    """Vectorized decompose for shear-free (N, 4, 4) matrices -> (trans, quats, scales)."""
    n = mats.shape[0]
    trans = mats[:, :3, 3].copy()
    m = mats[:, :3, :3]
    scales = np.linalg.norm(m, axis=1)
    det = np.linalg.det(m)
    neg = det < 0
    if np.any(neg):
        scales[neg, 0] *= -1.0
    degenerate = np.min(np.abs(scales), axis=1) < 1e-8
    quats = np.zeros((n, 4), dtype=np.float64)
    quats[:, 0] = 1.0
    ok = ~degenerate
    if np.any(ok):
        R = m[ok] / scales[ok, None, :]
        quats[ok] = rotmats_to_quats(R)
    if np.any(degenerate):
        for idx in np.flatnonzero(degenerate):
            loc, rot, scl = Matrix(mats[idx]).decompose()
            trans[idx] = (loc.x, loc.y, loc.z)
            quats[idx] = (rot.w, rot.x, rot.y, rot.z)
            scales[idx] = (scl.x, scl.y, scl.z)
    return trans, quats, scales


def fit_sheared_basis(base: Matrix, target: Matrix, basis: Matrix) -> Matrix:
    """Fit a keyable local transform under the actual parent and rest offset.

    Local TRS cannot encode arbitrary shear. Match the head exactly and fit
    the armature-space rotation and axis lengths. The caller must propagate
    base @ result to children, since the full matrix can still differ.
    """
    parent = base.to_3x3()
    goal = target.to_3x3()
    p_det = parent.determinant()
    g_det = goal.determinant()
    if abs(p_det) < 1e-12 or abs(g_det) < 1e-12:
        return Matrix.LocRotScale(*basis.decompose())

    # Factor reflections cleanly so the iterative solver always works in SO(3).
    if p_det < 0:
        flip = Matrix.Diagonal((-1.0, 1.0, 1.0))
        parent = flip @ parent
        goal = flip @ goal
        g_det = -g_det
    neg_basis = g_det < 0
    if neg_basis:
        goal = goal @ Matrix.Diagonal((-1.0, 1.0, 1.0))

    orientation = _polar_rotation(goal)
    rotation = _polar_rotation(parent).transposed() @ orientation
    lengths = goal.to_scale()
    best_rotation = rotation
    best_scale = None
    best_score = float('-inf')
    # Fitting the scale can turn the polar frame slightly. Correct that
    # residual in local space, keeping the closest iterate for extreme scales.
    for step in range(4):
        axes = parent @ rotation
        axis_scales = axes.to_scale()
        if min(abs(v) for v in axis_scales) < 1e-12:
            if best_scale is None:
                return Matrix.LocRotScale(*basis.decompose())
            break
        scale = Vector([a / b for a, b in zip(lengths, axis_scales)])
        actual = _polar_rotation(axes @ Matrix.Diagonal(scale))
        score = sum(actual[r][c] * orientation[r][c] for r in range(3) for c in range(3))
        if score > best_score:
            best_score = score
            best_rotation = rotation
            best_scale = scale
        if step == 3:
            break
        rotation = rotation @ actual.transposed() @ orientation
    rotation = best_rotation
    scale = best_scale.copy()
    if neg_basis:
        scale.x = -scale.x
    return Matrix.LocRotScale(basis.translation, rotation.to_quaternion(), scale)


def supports(pose_bone) -> bool:
    """True when this bone's inheritance flags match the modeled default case."""
    bone = pose_bone.bone
    return (bone.use_inherit_rotation
            and bone.inherit_scale == 'FULL'
            and bone.use_local_location)


def offset_matrix(bone) -> Matrix:
    """Rest transform of ``bone`` relative to its parent, parent length included.

    Blender builds this from ``bone_mat`` plus ``head`` plus the parent's
    length; the same value falls out of the rest matrices, both of which the
    Python API exposes directly.
    """
    parent = bone.parent
    if parent is None:
        return bone.matrix_local.copy()
    return parent.matrix_local.inverted_safe() @ bone.matrix_local


def parent_to_world(pose_bone, parent_world: Matrix | None) -> Matrix | None:
    """Armature-space matrix that ``matrix_basis`` is applied on top of.

    ``parent_world`` is the parent's armature-space pose matrix. Pass ``None``
    for a root bone, or for a bone whose parent's pose is unknown.
    """
    if not supports(pose_bone):
        return None
    bone = pose_bone.bone
    if bone.parent is None:
        return bone.matrix_local.copy()
    if parent_world is None:
        return None
    return parent_world @ offset_matrix(bone)


def basis_from_world(pose_bone, target_world: Matrix,
                     parent_world: Matrix | None = None) -> Matrix | None:
    """``matrix_basis`` that puts ``pose_bone`` at ``target_world``.

    Equivalent to ``pose_bone.matrix = target_world`` followed by a depsgraph
    update, for bones this module models. Returns ``None`` when the bone's
    inheritance flags fall outside that set, or when a parented bone's parent
    pose was not supplied -- callers must then use the setter and evaluate.

    ``target_world`` and ``parent_world`` are armature-space (the space
    ``pose_bone.matrix`` reads and writes), not scene-world.
    """
    base = parent_to_world(pose_bone, parent_world)
    if base is None:
        return None
    return base.inverted_safe() @ target_world


def world_from_basis(pose_bone, basis: Matrix,
                     parent_world: Matrix | None = None) -> Matrix | None:
    """Forward direction, for verifying ``basis_from_world`` round-trips."""
    base = parent_to_world(pose_bone, parent_world)
    if base is None:
        return None
    return base @ basis


def can_replay(pose_bones) -> bool:
    """True when these bones can be re-placed at sampled matrices arithmetically.

    Two conditions. Their inheritance flags must be ones this module models.
    And nothing may still constrain them: replaying a sample assumes each bone
    ends up exactly where it was sampled, which is what lets a child use its
    parent's sampled matrix as a reference instead of evaluating for it. A
    live constraint would move the bone after its basis was applied and break
    that chain. Call after muting or removing whatever drove the sampled pose.
    """
    return all(supports(pose_bone)
               and not any(not con.mute for con in pose_bone.constraints)
               for pose_bone in pose_bones)


def reference_names(pose_bones) -> list:
    """Parents outside the set, whose sampled matrices anchor it.

    These are not re-placed, so their sampled matrices stay valid and serve as
    the fixed frames the outermost bones hang from. Sample them too.
    """
    inside = {pose_bone.name for pose_bone in pose_bones}
    return list(dict.fromkeys(
        pose_bone.parent.name for pose_bone in pose_bones
        if pose_bone.parent is not None and pose_bone.parent.name not in inside))


def apply_world(pose_bone, target_world: Matrix,
                parent_world: Matrix | None = None) -> bool:
    """Place ``pose_bone`` arithmetically. False when the caller must evaluate.

    On False the bone is left untouched, so the caller can fall back to
    ``pose_bone.matrix = target_world`` and a ``view_layer.update()`` without
    having to undo anything.
    """
    basis = basis_from_world(pose_bone, target_world, parent_world)
    if basis is None:
        return False
    pose_bone.matrix_basis = basis
    return True
