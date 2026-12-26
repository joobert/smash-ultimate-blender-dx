"""Blender's floor grid, drawn inside the Smash render so the character covers it.

Blender clears a render engine's depth and rebuilds it from its own meshes, so nothing the
engine writes can hide the grid. Fast Playback hides those meshes, and the grid then showed
through the character. While they are hidden, Blender's grid is switched off and this copy
is drawn first, under the character.

Port of the Blender 5.2 overlay grid (overlay_grid.hh, overlay_grid_vert.glsl,
overlay_grid_frag.glsl; GPL-2.0-or-later, Blender Authors).
"""
import math

import bpy
import numpy as np

_LEVELS = 8           # OVERLAY_GRID_STEPS_LEN
_DRAWN_LEVELS = 3     # OVERLAY_GRID_STEPS_DRAW
_EXPAND_PX = 1.6      # Quad half width; line coverage reaches 0 at 1.1 px.

# Unit sizes from small to large, and the index of the unit a free view starts at.
_UNITS = {
    'METRIC': ((1e-6, 1e-3, 1e-2, 1e-1, 1.0, 10.0, 100.0, 1000.0), 4),
    'IMPERIAL': ((0.0000254, 0.0254, 0.3048, 0.9144, 20.1168, 201.168, 1609.344), 2),
}
_OVERLAY_PROPS = ("show_floor", "show_ortho_grid", "show_axis_x", "show_axis_y", "show_axis_z")

_shader = None
_batch = None
_batch_key = None

_VERTEX = """
void main() {
    world_pos = pos;
    grid_coord = coord;
    line_color = color;
    line_dist = edge.x;
    line_along = edge.y;
    gl_Position = clip;
}
"""
_FRAGMENT = """
void main() {
    float alpha = line_color.a;
    if (view.w > 0.0) {
        alpha *= 1.0 - min(1.0, length(grid_coord));
        vec3 to_eye = view.xyz - world_pos;
        float dist = length(to_eye);
        if (world_pos.z == 0.0) {
            alpha *= 1.0 - pow(1.0 - abs(to_eye.z / dist), 3.0);
        }
        alpha *= 1.0 - smoothstep(0.0, 0.5 * view.w, dist - 0.5 * view.w);
    }
    else {
        if (options.x < 0.5) {
            float fade = 1.0 - min(1.0, dot(grid_coord, grid_coord));
            alpha *= fade * fade;
        }
        if (options.y > 0.5) {
            alpha *= 1.0 - pow(1.0 - abs(view.z), 3.0);
        }
    }
    // Very faint lines are dashed.
    if (alpha < 0.1 && 10.0 * alpha < fract(line_along / 4.0)) {
        discard;
    }
    if (view.w > 0.0) {
        // Blender blends the grid four times at falling strength.
        alpha = 1.0 - (1.0 - alpha) * (1.0 - 0.5 * alpha) * (1.0 - 0.25 * alpha) * (1.0 - 0.125 * alpha);
    }
    float coverage;
    if (options.z > 0.5) {
        coverage = 1.0 - smoothstep(-0.0924, 1.0924, abs(line_dist) - options.w);
    }
    else {
        // Half open, so a line between two pixels fills only one.
        float reach = 0.5 + options.w;
        coverage = line_dist > 0.001 - reach && line_dist <= reach + 0.001 ? 1.0 : 0.0;
    }
    fragColor = vec4(line_color.rgb, alpha * coverage);
}
"""


def _shader_get():
    global _shader
    if _shader is None:
        import gpu
        interface = gpu.types.GPUStageInterfaceInfo("sub_smash_grid_interface")
        interface.smooth("VEC3", "world_pos")
        interface.smooth("VEC2", "grid_coord")
        interface.flat("VEC4", "line_color")
        interface.no_perspective("FLOAT", "line_dist")
        interface.no_perspective("FLOAT", "line_along")
        info = gpu.types.GPUShaderCreateInfo()
        info.push_constant("VEC4", "view")      # Perspective: eye, far clip. Ortho: forward, 0.
        info.push_constant("VEC4", "options")   # Aligned view, floor plane, smooth lines, extra width.
        info.vertex_in(0, "VEC4", "clip")
        info.vertex_in(1, "VEC3", "pos")
        info.vertex_in(2, "VEC2", "coord")
        info.vertex_in(3, "VEC4", "color")
        info.vertex_in(4, "VEC2", "edge")
        info.vertex_out(interface)
        info.fragment_out(0, "VEC4", "fragColor")
        info.vertex_source(_VERTEX)
        info.fragment_source(_FRAGMENT)
        _shader = gpu.shader.create_from_info(info)
    return _shader


def overlay_state(space):
    """Which grid parts Blender shows in this 3D View, or None for none."""
    overlay = getattr(space, "overlay", None)
    if overlay is None:
        return None
    state = {name: bool(getattr(overlay, name, False)) for name in _OVERLAY_PROPS}
    return state if any(state.values()) else None


def set_overlay_state(space, state, only_hidden=False):
    overlay = getattr(space, "overlay", None)
    if overlay is None or not state:
        return
    for name, value in state.items():
        try:
            if bool(getattr(overlay, name)) != value and not (only_hidden and not value):
                setattr(overlay, name, value)
        except Exception:
            pass


def hide_overlay(space):
    set_overlay_state(space, dict.fromkeys(_OVERLAY_PROPS, False))


def _grid_steps(scene, overlay, free_view):
    """view3d_grid_steps_ex(), then the 10x fill the grid applies to unused levels."""
    units = _UNITS.get(scene.unit_settings.system)
    scale = float(overlay.grid_scale)
    if units is not None:
        sizes, base = units
        scale /= max(float(scene.unit_settings.scale_length), 1e-9)
        steps = [size * scale for size in (sizes[base:] if free_view else sizes)]
    else:
        subdivisions = max(int(overlay.grid_subdivisions), 1)
        if not free_view:
            scale /= subdivisions ** 3
        steps = [scale * subdivisions ** i for i in range(_LEVELS)]
    steps = steps[:_LEVELS]
    for i in range(1, len(steps)):
        if steps[i] == 0.0 or steps[i] == steps[i - 1]:
            steps[i] = steps[i - 1] * 10.0
    while len(steps) < _LEVELS:
        steps.append(steps[-1] * 10.0)
    return steps


def _to_linear(rgb):
    rgb = np.clip(np.asarray(rgb, dtype=np.float64), 0.0, 1.0)
    return np.where(rgb <= 0.04045, rgb / 12.92, ((rgb + 0.055) / 1.055) ** 2.4)


def _colors(preferences):
    """Grid, emphasized grid, and X/Y/Z axis colors as linear RGBA."""
    theme = preferences.themes[0]
    view = theme.view_3d
    to_bytes = lambda color: [int(round(c * 255.0)) for c in color]
    shade = lambda color, offset: [min(max(c + offset, 0), 255) for c in color[:3]] + [color[3]]
    grid = to_bytes(view.grid)
    major = to_bytes(getattr(view, "grid_major", view.grid))
    normal = shade(grid, 10)
    try:
        background = sum(view.space.gradients.high_gradient[:3])
    except Exception:
        background = 0.0
    lighter = sum(normal[:3]) / 255.0 + 0.12 > background
    brightness = getattr(view, "grid_axis_brightness", None)
    if brightness is not None:
        mix, offset = 0.85, int((brightness * 2.0 - 1.0) * 255.0)
    else:
        mix, offset = (0.85, -20) if bpy.app.version >= (5, 1, 0) else (0.5, -10)
    colors = [normal, shade(major, 20 if lighter else -10)]
    for name in ("axis_x", "axis_y", "axis_z"):
        axis = to_bytes(getattr(theme.user_interface, name)) + [255]
        colors.append(shade([math.floor((1.0 - mix) * a + mix * b)
                             for a, b in zip(grid, axis)], offset))
    colors = np.array(colors, dtype=np.float64) / 255.0
    colors[:, :3] = _to_linear(colors[:, :3])
    return colors


def _grid_lines(steps, level, offset, clip, count, plane, axes, aligned, pixel_size, colors):
    """Line end points, fade coordinates, and colors for the visible grid levels."""
    half = max(count >> 1, 1)
    index = (np.arange(count) - half) / half
    fraction = level - math.floor(level)
    out = []
    for local in range(_DRAWN_LEVELS - 1, -1, -1):
        current = min(max(int(level) + local - (0 if aligned else 1), 0), _LEVELS - 1)
        step = steps[current]
        emphasis = min(max(local - fraction, 0.0), 1.0)
        alpha = min(max(local + 1.0 - fraction, 0.0), 1.0)
        if pixel_size is not None:
            t = (pixel_size - step * 0.25) / (step * 0.25 ** 3 - step * 0.25)
            t = min(max(t, 0.0), 1.0)
            alpha *= t * t * (3.0 - 2.0 * t)
        if step == 0.0 or alpha == 0.0:
            continue
        color = colors[0] * (1.0 - emphasis) + colors[1] * emphasis
        for axis in (0, 1):  # Axis 0 lines step along the first plane axis.
            other = 1 - axis
            center = [offset[0], offset[1]]
            center[axis] = math.floor(center[axis] / step + 0.5) * step
            coord = np.empty((count, 2, 2))
            coord[:, :, axis] = index[:, None]
            coord[:, 0, other], coord[:, 1, other] = -1.0, 1.0
            flat = np.array(center) + step * half * coord
            low, high = np.array(center) - clip, np.array(center) + clip
            keep = ~((flat < low).all(axis=2) | (flat > high).all(axis=2)).any(axis=1)
            flat = np.clip(flat, low, high)
            value = np.abs(flat[:, 0, axis])
            if local < _DRAWN_LEVELS - 1 and current < _LEVELS - 1:
                ratio = value / steps[current + 1]
                keep &= np.abs(np.floor(ratio) - ratio) >= 1e-4
            if axes[plane[other]]:
                keep &= value > 2e-7  # The colored axis line is drawn there instead.
            points = np.zeros((count, 2, 3))
            points[:, :, plane[0]], points[:, :, plane[1]] = flat[:, :, 0], flat[:, :, 1]
            rgba = np.append(color[:3], color[3] * alpha)
            out.append((points[keep], coord[keep], np.broadcast_to(rgba, (int(keep.sum()), 4))))
    return out


def _axis_lines(steps, level, eye, clip, count, axes, aligned, pixel_size, colors):
    local = _DRAWN_LEVELS - 1
    step = steps[min(max(int(level) + local - (0 if aligned else 1), 0), _LEVELS - 1)]
    alpha = 1.0
    if pixel_size is not None:
        t = min(max((pixel_size - step * 0.25) / (step * 0.25 ** 3 - step * 0.25), 0.0), 1.0)
        alpha = t * t * (3.0 - 2.0 * t)
    reach = min(step * max(count >> 1, 1), clip)
    out = []
    for axis in range(3):
        if not axes[axis]:
            continue
        points = np.zeros((1, 2, 3))
        points[0, :, axis] = eye[axis] - reach, eye[axis] + reach
        coord = np.array([[[-1.0, 0.0], [1.0, 0.0]]])
        rgba = colors[2 + axis].copy()
        rgba[3] *= alpha
        out.append((points, coord, rgba[None]))
    return out


def _view_lines(scene, space, rv3d, width, height, state, colors):
    """All grid lines of the view plus the shader's view constants."""
    window = np.array(rv3d.window_matrix, dtype=np.float64)
    view_inverse = np.array(rv3d.view_matrix.inverted_safe(), dtype=np.float64)
    eye, forward = view_inverse[:3, 3], view_inverse[:3, 2]
    perspective = bool(rv3d.is_perspective)
    axis_view = bool(rv3d.is_orthographic_side_view)
    aligned = axis_view and not perspective
    normal = int(np.argmax(np.abs(forward))) if axis_view else 2
    view_plane = {0: (1, 2), 1: (0, 2), 2: (0, 1)}[normal]
    plane = view_plane if aligned else (0, 1)
    axes = [state["show_axis_x"], state["show_axis_y"], state["show_axis_z"]]
    if aligned:
        axes[normal] = False
    show_grid = state["show_ortho_grid"] if aligned else state["show_floor"]
    steps = _grid_steps(scene, space.overlay, not axis_view)

    if perspective:
        below = abs(eye[2])
        tilt = abs(forward[2])
        # Blend between the point looked at and the point below the eye.
        ahead = below / tilt if tilt > 1e-9 else below * 1e9
        distance = ahead * tilt + below * (1.0 - tilt)
    elif aligned:
        distance = max(120.0 / (width * window[0, 0]), steps[0])
    else:
        distance = float(rv3d.view_distance)

    if axis_view:
        offset = eye[list(view_plane)]
    elif perspective:
        offset = (eye - distance * forward)[:2]
    elif abs(forward[2]) > 1e-6:
        offset = (eye - forward * (eye[2] / forward[2]))[:2]
    else:
        offset = eye[:2]

    level = 0.0
    for i in range(_LEVELS):
        following = steps[i + 1] if i < _LEVELS - 1 else steps[i] * 10.0
        if following >= distance or i == _LEVELS - 1:
            level = i + (distance - steps[i]) / (following - steps[i])
            break

    camera = getattr(space, "camera", None)
    if rv3d.view_perspective == 'CAMERA' and camera is not None and camera.type == 'CAMERA':
        clip = float(camera.data.clip_end)
    elif perspective:
        clip = float(space.clip_end)
    else:
        clip = max(4.0 / window[0, 0], 4.0 / window[1, 1])

    if perspective:
        count, pixel_size = 151, None
    else:
        pixel_size = 2.0 / (width * window[0, 0])
        count = 301
        if aligned and show_grid:
            smallest = steps[min(max(int(level), 0), _LEVELS - 1)]
            reach = max(1.0 / window[0, 0], 1.0 / window[1, 1])
            count = min(2 * math.ceil(reach / smallest) + 1, 8192)

    lines = _axis_lines(steps, level, eye, clip, count, axes, aligned, pixel_size, colors)
    if show_grid:
        lines += _grid_lines(steps, level, offset, clip, count, plane, axes, aligned, pixel_size, colors)
    if perspective:
        far = window[2, 3] / (window[2, 2] + 1.0) if abs(window[2, 2] + 1.0) > 1e-12 else 1e30
        constants = (*eye, far)
    else:
        constants = (*forward, 0.0)
    return lines, constants, (float(aligned), float(plane == (0, 1)))


def _quads(lines, view_projection, width, height):
    """Turn world-space lines into screen-space quads wide enough for smooth edges."""
    points = np.concatenate([line[0] for line in lines])
    coords = np.concatenate([line[1] for line in lines])
    colors = np.concatenate([line[2] for line in lines])
    clip = np.concatenate([points, np.ones((*points.shape[:2], 1))], axis=2) @ view_projection.T
    # Cut lines where they pass the eye, or the division below flips them.
    near = clip[:, :, 2] + clip[:, :, 3]
    keep = (near > 1e-6).any(axis=1)
    points, coords, colors, clip, near = points[keep], coords[keep], colors[keep], clip[keep], near[keep]
    if not len(points):
        return None
    for end in (0, 1):
        behind = near[:, end] <= 1e-6
        if behind.any():
            a, b = near[behind, end], near[behind, 1 - end]
            t = ((1e-6 - a) / (b - a))[:, None]
            for data in (points, coords, clip):
                data[behind, end] += (data[behind, 1 - end] - data[behind, end]) * t
    screen = clip[:, :, :2] / clip[:, :, 3:] * (width * 0.5, height * 0.5)
    direction = screen[:, 1] - screen[:, 0]
    length = np.hypot(direction[:, 0], direction[:, 1])
    keep = length > 1e-6
    points, coords, colors, clip = points[keep], coords[keep], colors[keep], clip[keep]
    direction, length = direction[keep], length[keep]
    if not len(points):
        return None
    side = np.stack([-direction[:, 1], direction[:, 0]], axis=1) / length[:, None]
    count = len(points)
    out_clip = np.repeat(clip, 2, axis=1)  # Vertices: start-, start+, end-, end+.
    sign = np.array([-1.0, 1.0, -1.0, 1.0])
    shift = side[:, None, :] * sign[None, :, None] * _EXPAND_PX * (2.0 / width, 2.0 / height)
    out_clip[:, :, :2] += shift * out_clip[:, :, 3:]
    out_clip[:, :, 2] = 0.0  # No depth test is used; keep the quad away from the clip planes.
    edge = np.empty((count, 4, 2))
    edge[:, :, 0] = sign * _EXPAND_PX
    edge[:, :2, 1], edge[:, 2:, 1] = 0.0, length[:, None]
    flat = lambda data, size: np.ascontiguousarray(data, dtype=np.float32).reshape(-1, size)
    indices = (np.arange(count)[:, None, None] * 4
               + np.array([[0, 1, 2], [2, 1, 3]])[None]).reshape(-1, 3).astype(np.int32)
    return {
        "clip": flat(out_clip, 4),
        "pos": flat(np.repeat(points, 2, axis=1), 3),
        "coord": flat(np.repeat(coords, 2, axis=1), 2),
        "color": flat(np.repeat(colors[:, None], 4, axis=1), 4),
        "edge": flat(edge, 2),
    }, indices


def seen_from_below(rv3d):
    """True when the floor is between the eye and the character."""
    view_inverse = rv3d.view_matrix.inverted_safe()
    if rv3d.is_perspective:
        return view_inverse[2][3] < 0.0
    return not rv3d.is_orthographic_side_view and view_inverse[2][2] < 0.0


def draw(scene, space, rv3d, width, height, state):
    """Draw the grid parts in `state` into the bound framebuffer."""
    global _batch, _batch_key
    import gpu
    from gpu_extras.batch import batch_for_shader
    preferences = bpy.context.preferences
    system = preferences.system
    colors = _colors(preferences)
    overlay = space.overlay
    units = scene.unit_settings
    camera = getattr(space, "camera", None)
    key = (
        tuple(tuple(row) for row in rv3d.view_matrix), tuple(tuple(row) for row in rv3d.window_matrix),
        rv3d.view_perspective, bool(rv3d.is_orthographic_side_view), float(rv3d.view_distance),
        width, height, tuple(state.items()), colors.tobytes(),
        overlay.grid_scale, overlay.grid_subdivisions, units.system, units.scale_length,
        space.clip_end, camera.data.clip_end if getattr(camera, "type", "") == 'CAMERA' else 0.0,
    )
    shader = _shader_get()
    if key != _batch_key:
        _batch, _batch_key = None, key
        lines, constants, options = _view_lines(scene, space, rv3d, width, height, state, colors)
        if lines:
            matrix = np.array(rv3d.window_matrix, dtype=np.float64) @ np.array(rv3d.view_matrix, dtype=np.float64)
            quads = _quads(lines, matrix, width, height)
            if quads is not None:
                _batch = (batch_for_shader(shader, "TRIS", quads[0], indices=quads[1]), constants, options)
    if _batch is None:
        return
    batch, constants, options = _batch
    previous_blend = gpu.state.blend_get()
    gpu.state.depth_test_set("NONE")
    gpu.state.blend_set("ALPHA")
    try:
        shader.bind()
        shader.uniform_float("view", constants)
        shader.uniform_float("options", (
            # Blender leaves the straight lines of front/side/top views unsmoothed.
            *options, float(bool(getattr(system, "use_overlay_smooth_wire", True)) and not options[0]),
            max(float(getattr(system, "pixel_size", 1.0)) * 0.5 - 0.5, 0.0),
        ))
        batch.draw(shader)
    finally:
        gpu.state.blend_set(previous_blend)
