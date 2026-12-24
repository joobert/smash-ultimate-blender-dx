"""Workbench color previews, separate from the exported textures and shader graph.

Workbench ignores shader nodes: rasterize the second UV set into map1 once,
then resample the layers only when their transforms or color multipliers change.
"""
from collections import OrderedDict
import ctypes as ct
from functools import lru_cache
import logging
import tempfile
from pathlib import Path
from time import monotonic
import bpy
import numpy as np
from bpy.app.handlers import persistent

NODE = 'SUB_SolidPreview'
PREVIOUS = 'sub_solid_previous_node'
PREVIOUS_UV = 'sub_solid_previous_uv'
_cache = {}
_motion_until = {}
_STUDIO_LIGHT = 'Smash Studio.sl'
_original_color_picker = None
_light_directory = None
_eye_frames = OrderedDict()
_MOTION_LIMIT = 128
_revisions = {}
_mesh_revisions = {}
_uv_signatures = {}
_inputs = {}
_prepared = {}
_dirty = set()
_deferred_mesh_edits = set()
_deferred_material_edits = set()
_deferred_reindex = False
_index = None
_structure_dirty = True
_engaged = False
_needs_restore = True
_message_owner = object()
_busy = False
_log = logging.getLogger(__name__)


def _vector(material, name, default):
    prop = material.sub_matl_data.vectors.get(name)
    value = tuple(prop.value) if prop else default
    # SAP animation drives the value nodes independently of static MATL data.
    nodes = material.node_tree.nodes
    return tuple(float(nodes[name + '_' + axis].outputs[0].default_value)
                 if nodes.get(name + '_' + axis) else float(value[i])
                 for i, axis in enumerate('XYZW'))


def _texture(material, name):
    prop = material.sub_matl_data.textures.get(name)
    node = material.node_tree.nodes.get(prop.node_name if prop else name)
    image = prop.image if prop else getattr(node, 'image', None)
    sampler = material.sub_matl_data.samplers.get(name.replace('Texture', 'Sampler'))
    wrapping = (sampler.wrap_s, sampler.wrap_t) if sampler else getattr(node, 'extension', 'REPEAT')
    return image, wrapping


def _pixels(image):
    width, height = image.size
    buf = np.empty(width * height * 4, dtype=np.float32)
    image.pixels.foreach_get(buf)
    return buf.reshape(height, width, 4)


_codes = np.arange(256, dtype=np.float32) / 255
_SRGB_TO_LINEAR = np.where(_codes <= .04045, _codes / 12.92, ((_codes + .055) / 1.055) ** 2.4)


def _linear_pixels(image):
    pixels = _pixels(image)
    # Blender exposes byte-buffer codes through foreach_get. Float buffers
    # are already scene-linear. Alpha and packed data channels stay raw.
    if not image.is_float and image.colorspace_settings.name == 'sRGB':
        rgb = pixels[..., :3]
        rgb[:] = _SRGB_TO_LINEAR[np.rint(rgb * 255).astype(np.uint8)]
    return pixels


_motion_pixel_cache = OrderedDict()


def _motion_pixels(image, state):
    # Key on immutable metadata (excluding wrap mode), never live StructRNA objects.
    key = (*state[:4], state[5])
    pixels = _motion_pixel_cache.get(key)
    if pixels is not None:
        _motion_pixel_cache.move_to_end(key)
        return pixels
    pixels = _linear_pixels(image)
    _motion_pixel_cache[key] = pixels
    if len(_motion_pixel_cache) > 4:
        _motion_pixel_cache.popitem(last=False)
    return pixels


def _source_pixels(image, motion_state):
    # Keep at most four 1024² RGBA float buffers (64 MiB) across all materials.
    if motion_state is not None and image.size[0] * image.size[1] <= 1024**2:
        return _motion_pixels(image, motion_state)
    return _linear_pixels(image)


@lru_cache(maxsize=1)
def _overlay_kernel():
    from ...rig.components.component_native import library
    kernel = getattr(library(), 'sub_solid_overlay_v1', None)
    if kernel is not None:
        kernel.restype = None
        kernel.argtypes = [ct.c_void_p, ct.c_size_t, ct.c_size_t, ct.c_void_p,
                           ct.c_void_p, ct.c_uint32, ct.c_uint32, ct.c_void_p, ct.c_size_t]
    return kernel


def _native_overlay(result, image, state, extension, uv, transform):
    kernel = _overlay_kernel()
    if kernel is None or extension == 'CLIP' or min(image.size) < 1:
        return False
    pixels = _source_pixels(image, state)
    if (uv.shape != (*result.shape[:2], 2) or transform.shape != (4,)
            or result.shape[2:] != (4,) or pixels.shape[2:] != (4,)
            or any(a.dtype != np.float32 or not a.flags.c_contiguous or not a.flags.aligned
                   for a in (result, pixels, uv, transform))):
        return False
    modes = extension if isinstance(extension, tuple) else (extension, extension)
    mx, my = (1 if m in {'REPEAT', 'Repeat'} else 2 if m == 'MirroredRepeat' else 0 for m in modes)
    kernel(pixels.ctypes.data, pixels.shape[1], pixels.shape[0], uv.ctypes.data,
           transform.ctypes.data, mx, my, result.ctypes.data, result.size // 4)
    return True


def _sample(image, uv, extension, *, motion_state=None, raw=False):
    if image is None or min(image.size) < 1:
        return np.zeros((*uv.shape[:-1], 4), dtype=np.float32)
    pixels = _pixels(image) if raw else _source_pixels(image, motion_state)
    h, w = pixels.shape[:2]
    uv = np.asarray(uv, dtype=np.float32)
    modes = extension if isinstance(extension, tuple) else (extension, extension)
    coords = np.array(uv, copy=True)
    for axis, mode in enumerate(modes):
        if mode in {'REPEAT', 'Repeat'}:
            coords[...,axis] %= 1.0
        elif mode == 'MirroredRepeat':
            coords[...,axis] = 1.0 - np.abs(coords[...,axis] % 2.0 - 1.0)
        else:
            coords[...,axis] = np.clip(coords[...,axis], 0.0, 1.0)
    xy = coords * np.asarray((w,h), dtype=np.float32) - np.float32(.5)
    lower_float = np.floor(xy)
    lower = lower_float.astype(np.int32)
    fraction = xy - lower_float
    x, y = lower[...,0], lower[...,1]
    if modes[0] in {'REPEAT', 'Repeat'}:
        x0, x1 = x % w, (x+1) % w
    else:
        x0, x1 = np.clip(x,0,w-1), np.clip(x+1,0,w-1)
    if modes[1] in {'REPEAT', 'Repeat'}:
        y0, y1 = y % h, (y+1) % h
    else:
        y0, y1 = np.clip(y,0,h-1), np.clip(y+1,0,h-1)
    fx, fy = fraction[...,0:1], fraction[...,1:2]
    inverse_x = 1-fx
    # Blend in place to avoid a chain of full-resolution temporary RGBA arrays.
    result = pixels[y0,x0]
    result *= inverse_x
    scratch = pixels[y0,x1]
    scratch *= fx
    result += scratch
    result *= 1-fy
    row = pixels[y1,x0]
    row *= inverse_x
    scratch = pixels[y1,x1]
    scratch *= fx
    row += scratch
    row *= fy
    result += row
    if extension == 'CLIP':
        result *= np.all((uv >= 0) & (uv <= 1), axis=-1)[..., None]
    return result



def _image_grid(size):
    h, w = size
    y, x = np.indices((h, w), dtype=np.float32)
    return np.stack(((x+.5)/w, (y+.5)/h), axis=-1)

def _uv_grid(meshes, material, size):
    """Map preview pixels in map1 to the mesh's independent uvSet coordinates."""
    h, w = size
    grid = _image_grid(size)
    second = grid.copy()
    for obj in meshes:
        mesh = obj.data
        base, overlay = mesh.uv_layers.get('map1'), mesh.uv_layers.get('uvSet')
        if base is None or overlay is None:
            continue
        mesh.calc_loop_triangles()
        for triangle in mesh.loop_triangles:
            if mesh.materials[triangle.material_index] != material:
                continue
            a = np.array([base.data[i].uv[:] for i in triangle.loops])
            b = np.array([overlay.data[i].uv[:] for i in triangle.loops])
            lo = np.maximum(np.floor(a.min(axis=0)*(w,h)-1).astype(int), 0)
            hi = np.minimum(np.ceil(a.max(axis=0)*(w,h)+1).astype(int), (w,h))
            if np.any(hi <= lo):
                continue
            matrix = np.stack((a[1]-a[0], a[2]-a[0]), axis=1)
            if abs(np.linalg.det(matrix)) < 1e-12:
                continue
            region = grid[lo[1]:hi[1], lo[0]:hi[0]]
            weights = (region-a[0]) @ np.linalg.inv(matrix).T
            inside = (weights[..., 0] >= -1e-5) & (weights[..., 1] >= -1e-5) & (weights.sum(axis=-1) <= 1.00001)
            mapped = b[0] + weights[..., 0:1]*(b[1]-b[0]) + weights[..., 1:2]*(b[2]-b[0])
            second[lo[1]:hi[1], lo[0]:hi[0]][inside] = mapped[inside]
    return grid, second



def _uv_signature(mesh):
    parts = []
    for name in ('map1', 'uvSet'):
        layer = mesh.uv_layers.get(name)
        if layer is not None:
            buf = np.empty(len(mesh.loops)*2, dtype=np.float32)
            layer.data.foreach_get('uv', buf)
            parts.append(hash(buf.tobytes()))
    indices = np.empty(len(mesh.polygons), dtype=np.int32)
    mesh.polygons.foreach_get('material_index', indices)
    return (*parts, hash(indices.tobytes()))


def _mesh_uv_signature(mesh, check):
    token = mesh.as_pointer()
    revision = _mesh_revisions.get(token, 0)
    cached = _uv_signatures.get(token)
    if check or cached is None or cached[0] != revision:
        cached = (revision, _uv_signature(mesh))
        _uv_signatures[token] = cached
    return cached[1]

def _eye_transform(material, arma, scene, poses=None):
    from ...rig.facial import eye_rig
    if arma is not None:
        ssp = getattr(scene, 'sub_scene_properties', None)
        if (eye_rig.is_eye_material(material) and eye_rig.has_eye_look_controls(arma)
                and ssp and ssp.eye_look_live_preview):
            if poses is None:
                poses = {}
            if arma not in poses:
                poses[arma] = eye_rig.compute_eyes_cv31(arma, ssp)
            eyes = poses[arma]
            side = 'EyeL' if material.name.startswith('EyeL') else 'EyeR'
            u, v, scale = eyes[side]
            s = 1.0 if scale is None else float(scale)
            return (s, s, u, v)
        value = eye_rig._cv31_for_eye_mesh(arma, material)
        if value is not None:
            return tuple(value)
    return _vector(material, 'CustomVector31', (1,1,0,0))


def _publish(material, pixels):
    nodes = material.node_tree.nodes
    node = nodes.get(NODE)
    if node is None:
        node = nodes.new('ShaderNodeTexImage')
        node.name, node.label = NODE, 'Solid View Preview (not exported)'
        node.location = (-2200, -2300)
    h, w = pixels.shape[:2]
    image = node.image
    if image is None:
        image = bpy.data.images.new('SUB_SolidPreview::' + material.name, w, h,
                                    alpha=True, float_buffer=True)
        node.image = image
    elif tuple(image.size) != (w, h):
        image.scale(w, h)
    if image.colorspace_settings.name != 'Linear Rec.709':
        image.colorspace_settings.name = 'Linear Rec.709'
    if image.alpha_mode != 'STRAIGHT':
        image.alpha_mode = 'STRAIGHT'
    image.pixels.foreach_set(np.ascontiguousarray(pixels, dtype=np.float32).reshape(-1))
    image.update()
    if node.extension != 'EXTEND':
        node.extension = 'EXTEND'
    return node


def update_material(material, meshes, arma=None, scene=None, *, check_uv=True,
                    playing=False, live=False, values=None, poses=None):
    if not material.use_nodes or not material.node_tree:
        return False
    data = material.sub_matl_data
    if not data.shader_label:
        return False
    scene = scene or bpy.context.scene
    texture_names = ('Texture0', 'Texture1', 'Texture5', 'Texture14')
    textures = [_texture(material, n) for n in texture_names]
    if not any(image and min(image.size) > 0 for image, _ in textures):
        return False
    eye = any(n.param_id_name == 'CustomVector31' for n in data.vectors) and any(
        textures[i][0] is not None for i in (1,3))
    if values is None:
        values = _read_inputs(material, arma, scene, eye, poses)
    diffuse, emission, final, transform, first_transform, skin = values
    if skin is not None and skin[3] is None:
        prm = _texture(material, 'Texture6')
        if prm[0] and min(prm[0].size) > 0:
            textures.append(prm)
        else:
            skin = None
    pointer = material.as_pointer()
    inputs = (eye, values)
    moving = (playing or live) and pointer in _inputs and _inputs[pointer] != inputs
    _inputs[pointer] = inputs
    if moving:
        # Playback ends on the first idle tick. Allow brief gaps between live
        # pose edits so dragging doesn't continually resize the preview.
        _motion_until[pointer] = 0 if playing else monotonic() + .18
    elif not playing and (not live or monotonic() >= _motion_until.get(pointer, 0)):
        _motion_until.pop(pointer, None)
    # A single untinted layer is already a valid Workbench image. Avoid
    # allocating a full-size duplicate for materials that need no shader math.
    if skin is None and not eye and not any(textures[i][0] for i in (1,3)) and first_transform == (1,1,0,0):
        index = 0 if textures[0][0] is not None and textures[2][0] is None else 2
        if ((index == 0 and textures[2][0] is None and diffuse[:3] == (1,1,1))
                or (index == 2 and textures[0][0] is None and emission[:3] == (1,1,1))):
            prop = data.textures.get(texture_names[index])
            node = material.node_tree.nodes.get(prop.node_name if prop else texture_names[index])
            if node and textures[index][0] is not None and final[:3] == (1,1,1):
                _motion_until.pop(pointer, None)
                return _activate(material, node, meshes)
    # Only the uvSet-to-map1 raster depends on which expression mesh is visible.
    # Skin masks, tints and first-layer transforms use image coordinates alone.
    layered = any(textures[i][0] for i in (1,3))
    geometry = tuple((o.data.as_pointer(), len(o.data.loops), len(o.data.polygons),
                      _mesh_uv_signature(o.data, check_uv)) for o in meshes) if layered else ()
    image_state = tuple((im.as_pointer(), tuple(im.size), im.is_dirty, im.colorspace_settings.name, ext,
                         _revisions.get(im.as_pointer(), 0)) if im else None for im, ext in textures)
    limit = 512 if eye else 2048
    if pointer in _motion_until:
        # Plain color animation can reuse sampled pixels and afford more detail.
        limit = 512 if not layered and first_transform == (1,1,0,0) else _MOTION_LIMIT
    key = (geometry, image_state, values, limit)
    cached = _cache.get(pointer)
    nodes = material.node_tree.nodes
    node = nodes.get(NODE)
    if cached is None or cached['key'] != key or node is None or node.image is None:
        # Looping playback often revisits the exact same poses. Reuse only
        # identical eye inputs, including UV geometry and source revisions.
        frame_key = (pointer, key) if playing and eye and limit == _MOTION_LIMIT else None
        if frame_key in _eye_frames and cached is not None:
            _eye_frames.move_to_end(frame_key)
            node = _publish(material, _eye_frames[frame_key])
            cached['key'] = key
            return _activate(material, node, meshes)
        # Eyes need independent UV sets; ordinary tinted textures keep their resolution.
        width = max(im.size[0] for im, _ in textures if im)
        height = max(im.size[1] for im, _ in textures if im)
        def preview_size(cap):
            factor = min(1.0, cap/max(width, height))
            return max(8, int(height*factor)), max(8, int(width*factor))

        h, w = preview_size(limit)
        geometry_key = (geometry, h, w)
        # Only layered materials need a persistent UV correspondence map.
        # Ordinary tints multiply pixels directly and retain no UV arrays.
        uv = second = uv1 = uv2 = None
        motion_uv = None
        if layered:
            if cached is not None and cached['geometry'] == geometry_key and cached['uv'] is not None:
                uv, second = cached['uv']
                motion_uv = cached.get('motion_uv')
            elif cached and cached.get('motion_uv') and cached['motion_uv'][0] == geometry_key:
                uv, second = cached['motion_uv'][1]
                # Swap the two grids so stopping playback can reuse the full one.
                motion_uv = (cached['geometry'], cached['uv'])
            else:
                uv, second = _uv_grid(meshes, material, (h,w))
            # Rasterizing a second UV set walks every triangle in Python.
            # Prepare the smaller map while building the stationary preview.
            if eye and max(h, w) > _MOTION_LIMIT and motion_uv is None:
                _overlay_kernel()
                size = preview_size(_MOTION_LIMIT)
                motion_uv = ((geometry, *size), _uv_grid(meshes, material, size))
            second_values = np.asarray(transform, dtype=np.float32)
        elif first_transform != (1,1,0,0):
            uv1 = (_image_grid((h,w)) - np.asarray(first_transform[2:],dtype=np.float32))*np.asarray(first_transform[:2],dtype=np.float32)
        base_key = (geometry_key, image_state[0], image_state[2], first_transform)
        def sample(index, coords):
            image, wrapping = textures[index]
            state = image_state[index] if pointer in _motion_until else None
            if eye and image and max(image.size) <= 256:
                # Reuse small decoded eye textures from the stationary preview
                # instead of decoding sRGB again on the first moving frame.
                state = image_state[index]
            # At exactly half size each map1 texel samples the center of four
            # source pixels. Avoid constructing the general bilinear indices.
            if (image and state and tuple(image.size) == (2*w, 2*h)
                    and (index == 4 or (index in (0, 2) and first_transform == (1,1,0,0)))):
                src = _pixels(image) if index == 4 else _source_pixels(image, state)
                return ((src[::2, ::2] + src[::2, 1::2]) +
                        (src[1::2, ::2] + src[1::2, 1::2])) * .25
            return _sample(image, coords, wrapping, motion_state=state, raw=index == 4)

        bases = None
        cache_bases = layered or pointer in _motion_until
        if cache_bases:
            if cached is not None and cached.get('base_key') == base_key:
                bases = cached['bases']
            else:
                if layered:
                    first_values = np.asarray(first_transform, dtype=np.float32)
                    uv1 = (uv - first_values[2:])*first_values[:2]
                elif uv1 is None:
                    uv1 = _image_grid((h,w))
                bases = (sample(0, uv1), sample(2, uv1))
        def layer(base, overlay_index):
            nonlocal uv2
            # The stationary layer does not need resampling when only the eye
            # offset changes. Copy before tinting; cached source colors stay raw.
            result = base.copy()
            image, wrapping = textures[overlay_index]
            if image is not None:
                if pointer in _motion_until and _native_overlay(
                        result, image, image_state[overlay_index], wrapping, second, second_values):
                    return result
                if uv2 is None:
                    uv2 = (second - second_values[2:])*second_values[:2]
                b = sample(overlay_index, uv2)
                alpha = b[...,3:4]
                # Eye previews are opaque. Blend contiguous RGBA rows, then
                # reset alpha below. Other materials retain their base alpha.
                result *= 1-alpha
                result += b*alpha
                if not eye:
                    result[...,3] = base[...,3]
            return result
        direct = not layered and first_transform == (1,1,0,0)
        def first_layer(texture):
            nonlocal uv1
            image = texture[0]
            if image is None:
                return np.zeros((h,w,4), dtype=np.float32)
            if direct and tuple(image.size) == (w,h):
                return _linear_pixels(image)
            if uv1 is None:
                uv1 = _image_grid((h,w))
            return _sample(image, uv1, texture[1])
        def tinted(index, multiplier):
            if eye and not any(multiplier[:3]):
                return np.zeros((h,w,4), dtype=np.float32)
            result = layer(bases[index//2], index+1) if cache_bases else first_layer(textures[index])
            if multiplier[:3] != (1,1,1):
                result *= np.asarray((*multiplier[:3], 1), dtype=np.float32)
            return result

        color = tinted(0, diffuse)
        skin_key = skin_terms = None
        if skin is not None:
            # Neither the map1 PRM mask nor the skin tint moves with the pupil.
            # Cache the two terms of the blend at playback resolution only.
            tint, strength, smooth, mask = skin
            if eye and pointer in _motion_until:
                skin_key = (skin, image_state[4] if mask is None else None, h, w)
            if skin_key and cached and cached.get('skin_key') == skin_key:
                skin_terms = cached['skin_terms']
            else:
                if mask is None:
                    image = textures[4][0]
                    if tuple(image.size) == (w, h):
                        mask = _pixels(image)[..., 0:1]
                    else:
                        mask = sample(4, uv if layered else _image_grid((h, w)))[..., 0:1]
                weight = strength * mask
                # Workbench shades this image again. Preserve the diffuse
                # texture and add masked fill instead of replacing it with
                # the scattering color, which can be nearly pure red.
                wrapped = min(1.0, max(0.0, .5 + .25 * smooth))
                fill = 1.0 + .75 * weight
                gain = 4.0 * wrapped * weight * weight
                if skin_key:
                    # Opaque eyes can use contiguous RGBA math. Alpha is reset below.
                    fill_array = np.asarray(fill, dtype=np.float32)
                    skin_terms = (np.broadcast_to(fill_array, color.shape).copy(),
                                  np.asarray((*tint, 0), dtype=np.float32) * gain)
                else:
                    rgb = color[..., :3]
                    rgb *= fill
                    rgb += np.asarray(tint, dtype=np.float32) * gain
            if skin_terms is not None:
                color *= skin_terms[0]
                color += skin_terms[1]
        if textures[2][0] is not None or textures[3][0] is not None:
            emissive = tinted(2, emission)
            color[...,:3] += emissive[...,:3]
            if not eye and textures[0][0] is None:
                color[...,3] = emissive[...,3]
        if final[:3] != (1,1,1):
            color *= np.asarray((*final[:3], 1), dtype=np.float32)
        if eye:
            color[...,3] = 1.0
        if frame_key is not None:
            _eye_frames[frame_key] = color
            if len(_eye_frames) > 128:  # 32 MiB at 128² float RGBA.
                _eye_frames.popitem(last=False)
        node = _publish(material, color)
        _cache[pointer] = {'key': key, 'geometry': geometry_key, 'uv': (uv,second) if layered else None,
                           'motion_uv': motion_uv,
                           'skin_key': skin_key, 'skin_terms': skin_terms,
                           'base_key': base_key if cache_bases else None, 'bases': bases}
    if not eye:
        # A tinted copy still uses the original map1 coordinates, including
        # negative/tiled islands. Clamping the preview stretches its edge over
        # mirrored boots and other meshes that deliberately leave the 0-1 tile.
        wrapping = textures[0 if textures[0][0] is not None else 2][1]
        modes = wrapping if isinstance(wrapping, tuple) else (wrapping, wrapping)
        extension = ('REPEAT' if all(m in {'Repeat', 'REPEAT'} for m in modes)
                     else 'MIRROR' if all(m in {'MirroredRepeat', 'MIRROR'} for m in modes)
                     else 'EXTEND')
        if node.extension != extension:
            node.extension = extension
    return _activate(material, node, meshes)


def _read_inputs(material, arma, scene, eye, poses):
    diffuse = _vector(material, 'CustomVector13', (1,1,1,1))
    emission = _vector(material, 'CustomVector3', (1,1,1,1))
    final = _vector(material, 'CustomVector8', (1,1,1,1))
    transform = _eye_transform(material, arma, scene, poses) if eye else _vector(material, 'CustomVector31', (1,1,0,0))
    first_transform = _vector(material, 'CustomVector6', (1,1,0,0))
    skin = None
    vectors = material.sub_matl_data.vectors
    if scene.sub_smash_solid and vectors.get('CustomVector30') and vectors.get('CustomVector11'):
        strength, smooth = _vector(material, 'CustomVector30', (0,0,0,0))[:2]
        if strength:
            tint = _vector(material, 'CustomVector11', (0,0,0,0))[:3]
            mask = (_vector(material, 'CustomVector47', (0,0,0,0))[0]
                    if vectors.get('CustomVector47') else None)
            skin = (tint, strength, smooth, mask)
    return diffuse, emission, final, transform, first_transform, skin


def _uv_key(meshes):
    return frozenset(_mesh_uv_signature(obj.data, False) for obj in meshes)


def _activate(material, node, meshes):
    nodes = material.node_tree.nodes
    if PREVIOUS not in material:
        material[PREVIOUS] = nodes.active.name if nodes.active else ''
    if nodes.active != node:
        node.select = True
        nodes.active = node
    _prepared[material.as_pointer()] = (node.name, _uv_key(meshes))
    for obj in meshes:
        mesh = obj.data
        base = mesh.uv_layers.get('map1')
        if base is not None and mesh.uv_layers.active != base:
            if PREVIOUS_UV not in mesh:
                mesh[PREVIOUS_UV] = mesh.uv_layers.active.name if mesh.uv_layers.active else ''
            mesh.uv_layers.active = base
        # Replace legacy eye warps: only the second layer is transformed in the image.
        mod = obj.modifiers.get('SUB_EyeSolidWarp')
        if mod is not None and mod.show_viewport:
            mod.show_viewport = False
    return True


def update_eye(obj, arma):
    if not obj.visible_get():
        return True
    material = obj.material_slots[0].material if obj.material_slots else None
    return bool(material and update_material(material, [obj], arma))


def _restore_uv(mesh):
    if PREVIOUS_UV in mesh:
        previous = mesh.uv_layers.get(mesh[PREVIOUS_UV])
        if previous:
            mesh.uv_layers.active = previous
        del mesh[PREVIOUS_UV]


def _restore_material(mat):
    if mat and PREVIOUS in mat:
        if mat.node_tree:
            mat.node_tree.nodes.active = mat.node_tree.nodes.get(mat[PREVIOUS])
        del mat[PREVIOUS]


def restore(scene):
    for obj in scene.objects:
        if obj.type == 'MESH':
            _restore_uv(obj.data)
            for slot in obj.material_slots:
                _restore_material(slot.material)


def _entry(material, meshes):
    nodes = material.node_tree.nodes
    prefixes = tuple(node.path_from_id() + '.outputs['
                     for name in ('CustomVector3','CustomVector6','CustomVector8','CustomVector13','CustomVector31',
                                  'CustomVector11','CustomVector30','CustomVector47')
                     for axis in 'XYZW' if (node := nodes.get(name + '_' + axis)))
    tree = material.node_tree
    readers = [(material, None), (tree, None)]
    live = False
    animation = tree.animation_data
    for curve in animation.drivers if animation else ():
        if not curve.data_path.startswith(prefixes):
            continue
        driver = curve.driver
        if not driver.variables or 'frame' in driver.expression:
            live = True
        for variable in driver.variables:
            if variable.type != 'SINGLE_PROP':
                live = True
            for target in variable.targets:
                if target.id is not None:
                    readers.append((target.id, target.data_path if variable.type == 'SINGLE_PROP' else None))
    arma = next((mod.object for obj in meshes for mod in obj.modifiers
                 if mod.type == 'ARMATURE' and mod.object), None)
    eye = material.sub_matl_data.vectors.get('CustomVector31') is not None and any(
        _texture(material, name)[0] is not None for name in ('Texture1','Texture14'))
    if eye and arma:
        from ...rig.facial import eye_rig
        indices = eye_rig._cv31_indices_for_mat(arma, material)
        if indices is not None:
            track, prop = indices
            base = f'sub_anim_properties.mat_tracks[{track}].properties[{prop}].custom_vector'
            readers.extend((arma.data, base + '[' + str(axis) + ']') for axis in range(4))
    return {'material': material, 'meshes': meshes, 'arma': arma, 'eye': eye,
            'readers': readers, 'live': live, 'dynamic': False}


def _animation_key(entries, scene):
    ids = {data.as_pointer(): data for entry in entries.values() for data, _ in entry['readers']}
    ids.update((entry['arma'].data.as_pointer(), entry['arma'].data)
               for entry in entries.values() if entry['eye'] and entry['arma'])
    key = []
    for token, data in ids.items():
        animation = getattr(data, 'animation_data', None)
        action = animation.action if animation else None
        slot = getattr(animation, 'action_slot', None)
        key.append((token, action.as_pointer() if action else 0, getattr(slot, 'handle', 0),
                    len(animation.nla_tracks) if animation else 0,
                    len(animation.drivers) if animation else 0))
    from ...rig.facial import eye_rig
    key.append(bool(getattr(getattr(scene, 'sub_scene_properties', None), 'eye_look_live_preview', False)))
    key.extend((entry['arma'].as_pointer(), eye_rig.has_eye_look_controls(entry['arma']),
                eye_rig._cv31_indices_for_mat(entry['arma'], entry['material']))
               for entry in entries.values() if entry['eye'] and entry['arma'])
    return tuple(key)


def _classify(entries, scene):
    from ...rig.facial import eye_rig
    from ...anim.fcurve_compat import get_fcurves_for_assigned_slot
    paths = {}
    def animated(data, path):
        animation = getattr(data, 'animation_data', None)
        if animation is None:
            return False
        if animation.use_nla and any(not track.mute for track in animation.nla_tracks):
            return True
        if path is None:
            return animation.action is not None
        token = data.as_pointer()
        if token not in paths:
            paths[token] = {value for fc in get_fcurves_for_assigned_slot(data) if not fc.mute
                            for value in (fc.data_path, fc.data_path + '[' + str(fc.array_index) + ']')}
        return path in paths[token] or bool(animation.drivers)
    live = bool(getattr(getattr(scene, 'sub_scene_properties', None), 'eye_look_live_preview', False))
    for entry in entries.values():
        arma = entry['arma']
        is_eye = eye_rig.is_eye_material(entry['material'])
        entry['poll'] = entry['live'] or bool(entry['eye'] and is_eye and live and arma
                                               and eye_rig.has_eye_look_controls(arma))
        entry['dynamic'] = entry['poll'] or any(animated(data, path) for data, path in entry['readers'])
        entry['enabled'] = (scene.sub_smash_solid or is_eye
                            or (entry['eye'] and entry['dynamic']))


def _release_inactive_previews(catalog):
    # Keep inactive candidates indexed so assigning a new action can wake them.
    # The UV layer belongs to the mesh and may still serve another material.
    retired = set()
    for token, entry in catalog.items():
        if not entry['enabled'] and PREVIOUS in entry['material']:
            _restore_material(entry['material'])
            _prepared.pop(token, None)
            _motion_until.pop(token, None)
            retired.update(obj.data for obj in entry['meshes'])
    if retired:
        retired.difference_update(obj.data for entry in catalog.values() if entry['enabled']
                                  for obj in entry['meshes'])
        for mesh in retired:
            _restore_uv(mesh)


def _visible_entries(scene):
    global _index, _structure_dirty
    from ...rig.facial.eye_rig import is_eye_material
    view = bpy.context.view_layer if bpy.context.scene == scene else scene.view_layers[0]
    key = (scene.as_pointer(), view.as_pointer(), len(scene.objects), scene.sub_smash_solid)
    if _structure_dirty or _index is None or _index['key'] != key:
        previous = _index or {}
        catalog = previous.get('catalog', {})
        if previous and previous['key'][-1] != scene.sub_smash_solid:
            _dirty.update(catalog)
        objects = [obj for obj in scene.objects if obj.type == 'MESH']
        groups = {}
        for obj in objects:
            for slot in obj.material_slots:
                mat = slot.material
                if mat and mat.use_nodes and mat.node_tree and mat.sub_matl_data.shader_label:
                    if not scene.sub_smash_solid and not is_eye_material(mat):
                        # Custom eye names need an animated second UV layer.
                        if mat.sub_matl_data.vectors.get('CustomVector31') is None:
                            continue
                    group = groups.setdefault(mat, [])
                    if obj not in group:
                        group.append(obj)
        updated = {}
        for mat, meshes in groups.items():
            token = mat.as_pointer()
            entry = catalog.get(token)
            arma = next((mod.object for obj in meshes for mod in obj.modifiers
                         if mod.type == 'ARMATURE' and mod.object), None)
            if entry is None or entry['meshes'] != meshes or entry['arma'] != arma:
                entry = _entry(mat, meshes)
                _dirty.add(token)
            updated[token] = entry
        if not scene.sub_smash_solid:
            objects = list(dict.fromkeys(obj for group in groups.values() for obj in group))
        _index = {'key': key, 'objects': objects, 'catalog': updated,
                  'visible': None, 'entries': {},
                  'visible_meshes': previous.get('visible_meshes', {}),
                  'activated': set(), 'animation': previous.get('animation')}
        _structure_dirty = False
    objects = [obj for obj in _index['objects'] if obj.mode != 'EDIT' and obj.visible_get(view_layer=view)]
    visible = tuple(obj.as_pointer() for obj in objects)
    _index['activated'] = set()
    if visible != _index['visible']:
        visible_ids = set(visible)
        meshes = {token: [obj for obj in entry['meshes'] if obj.as_pointer() in visible_ids]
                  for token, entry in _index['catalog'].items()}
        meshes = {token: group for token, group in meshes.items() if group}
        _index['activated'] = {token for token, group in meshes.items()
                               if group != _index['visible_meshes'].get(token)}
        for token in _index['activated']:
            arma = next((mod.object for obj in meshes[token] for mod in obj.modifiers
                         if mod.type == 'ARMATURE' and mod.object), None)
            if arma != _index['catalog'][token]['arma']:
                _dirty.add(token)
        _index['visible_meshes'] = meshes
        _index['entries'] = {token: _index['catalog'][token] for token in meshes}
        _index['visible'] = visible
    return _index['entries']


def sync(scene, *, frame_changed=False):
    global _busy, _engaged, _needs_restore, _structure_dirty, _deferred_reindex
    if _busy or bpy.app.is_job_running('RENDER'):
        return
    from ...rig.facial import eye_rig
    if not eye_rig._solid_texture_viewport_open():
        if _engaged or _needs_restore:
            restore(scene)
            _engaged = _needs_restore = False
        return
    _busy = True
    try:
        # Texture still runs the eye compositor. Release any non-eye previews
        # left by Smash, including those saved in an older blend file.
        if not scene.sub_smash_solid and (_needs_restore or (_index and _index['key'][-1])):
            restore(scene)
            _clear_preview_cache()
        _needs_restore = False
        playing = _playing()
        if (_deferred_reindex or _deferred_material_edits) and not playing:
            _structure_dirty |= _deferred_reindex
            for token in _deferred_mesh_edits:
                _mesh_revisions[token] = _mesh_revisions.get(token, 0) + 1
            if _index and _deferred_mesh_edits:
                for token, entry in _index['catalog'].items():
                    try:
                        if any(obj.data and obj.data.as_pointer() in _deferred_mesh_edits for obj in entry['meshes']):
                            _dirty.add(token)
                    except ReferenceError:
                        _structure_dirty = True
            _dirty.update(_deferred_material_edits)
            _deferred_mesh_edits.clear()
            _deferred_material_edits.clear()
            _deferred_reindex = False
        entries = _visible_entries(scene)
        catalog = _index['catalog']
        if not _engaged:
            _dirty.update(catalog)
        changed = _dirty.intersection(catalog)
        _dirty.difference_update(changed)
        animation = _animation_key(catalog, scene)
        animation_changed = animation != _index['animation']
        if changed or animation_changed:
            if animation_changed:
                # New SAP tracks or control bones can introduce inputs that did
                # not exist when this material was first indexed.
                changed.update(catalog)
            for token in changed:
                entry = catalog[token]
                source_meshes = _index['visible_meshes'].get(token, entry['meshes'])
                catalog[token] = _entry(entry['material'], source_meshes)
                catalog[token]['meshes'] = entry['meshes']
            animation = _animation_key(catalog, scene)
            _classify(catalog, scene)
            if not scene.sub_smash_solid:
                _release_inactive_previews(catalog)
            _index['animation'] = animation
            # New action bindings can replace previously animated channels.
            if animation_changed:
                changed.update(entries)
        entries.update((token, catalog[token]) for token in entries)
        # Warm hidden expressions as well, so their first visibility key can reuse the preview.
        activated = _index['activated']
        now = monotonic()
        refine = {token for token in entries
                  if not playing and token in _motion_until and now >= _motion_until[token]}
        pending = (changed | activated | refine
                   | {token for token, entry in entries.items()
                      if entry['dynamic'] and (frame_changed or entry['poll'])})
        poses = {}
        for token in sorted(pending):
            entry = catalog[token]
            if not entry['enabled']:
                continue
            material, arma = entry['material'], entry['arma']
            meshes = _index['visible_meshes'].get(token, entry['meshes'])
            values = None
            if token not in changed and token in _inputs:
                eye, previous = _inputs[token]
                values = _read_inputs(material, arma, scene, eye, poses)
            if values is not None and token not in refine and values == previous:
                if token not in activated:
                    continue
                prepared = _prepared.get(token)
                # VIS switches reuse the warmed image; layered images bake each visible mesh's
                # uvSet, so they are only reusable when those UVs match.
                if prepared and prepared[1] == _uv_key(meshes):
                    node = material.node_tree.nodes.get(prepared[0])
                    if node is not None and node.image is not None:
                        _activate(material, node, meshes)
                        continue
            update_material(material, meshes, arma, scene, check_uv=False,
                            playing=playing, live=entry['poll'] and token in entries,
                            values=values, poses=poses)
        _engaged = True
    finally:
        _busy = False


@persistent
def _frame(scene, _depsgraph=None):
    sync(scene, frame_changed=True)


@persistent
def _load(_dummy):
    _clear_preview_cache()
    _subscribe_edits()


def _clear_preview_cache():
    global _index, _structure_dirty, _engaged, _needs_restore, _deferred_reindex
    _cache.clear()
    _motion_until.clear()
    _eye_frames.clear()
    _motion_pixel_cache.clear()
    _revisions.clear()
    _mesh_revisions.clear()
    _uv_signatures.clear()
    _inputs.clear()
    _prepared.clear()
    _dirty.clear()
    _deferred_mesh_edits.clear()
    _deferred_material_edits.clear()
    _deferred_reindex = False
    _index = None
    _structure_dirty = True
    _engaged = False
    _needs_restore = True


@persistent
def _changed(_scene, depsgraph):
    global _structure_dirty, _deferred_reindex
    if _busy or (_index is None and not _engaged):
        return
    from ...swing.live_physics import is_updating
    if is_updating():
        return
    entries = _index['catalog'] if _index else {}
    trees = {}
    for token, entry in entries.items():
        try:
            mat = entry['material']
            node_tree = mat.node_tree if mat is not None else None
            if node_tree is not None:
                trees[node_tree.as_pointer()] = token
        except ReferenceError:
            _structure_dirty = True
    playing = _playing()
    for update in depsgraph.updates:
        data = update.id.original
        token = data.as_pointer()
        if isinstance(data, bpy.types.Image) and not data.name.startswith(('SUB_SolidPreview::', 'SUB_EyeSolid::')):
            _revisions[token] = _revisions.get(token, 0) + 1
            _dirty.update(entries)
        elif isinstance(data, bpy.types.Material):
            if token not in entries and data.sub_matl_data.vectors.get('CustomVector31'):
                _structure_dirty = True
            (_deferred_material_edits if playing else _dirty).add(token)
        elif isinstance(data, bpy.types.NodeTree) and token in trees:
            (_deferred_material_edits if playing else _dirty).add(trees[token])
        elif isinstance(data, bpy.types.Mesh):
            # Evaluating a visibility driver during playback can tag unchanged geometry.
            if playing and not data.is_editmode:
                _deferred_mesh_edits.add(token)
                _deferred_reindex = True
                continue
            _structure_dirty = True
            _mesh_revisions[token] = _mesh_revisions.get(token, 0) + 1
            for key, entry in entries.items():
                try:
                    if any(obj.data == data for obj in entry['meshes']):
                        _dirty.add(key)
                except ReferenceError:
                    pass
        elif isinstance(data, bpy.types.Object) and update.is_updated_shading:
            if playing and data.mode != 'EDIT':
                _deferred_reindex = True
            else:
                _structure_dirty = True
        elif isinstance(data, bpy.types.Action) and _index:
            _index['animation'] = None


def _edited():
    # RNA notifications cover user edits, not animation evaluation. They are
    # coalesced until the next timer tick rather than rescanning on every frame.
    if _index:
        _dirty.update(_index['catalog'])


def _subscribe_edits():
    from . import sub_matl_data
    bpy.msgbus.clear_by_owner(_message_owner)
    for cls, prop in ((sub_matl_data.SUB_PG_matl_vector, 'value'),
                      (sub_matl_data.SUB_PG_matl_texture, 'image'),
                      (sub_matl_data.SUB_PG_matl_sampler, 'wrap_s'),
                      (sub_matl_data.SUB_PG_matl_sampler, 'wrap_t')):
        bpy.msgbus.subscribe_rna(key=(cls, prop), owner=_message_owner, args=(), notify=_edited,
                                options={'PERSISTENT'})


def _playing():
    wm = getattr(bpy.context, 'window_manager', None)
    return bool(wm and any(window.screen and window.screen.is_animation_playing for window in wm.windows))


def _offer_studio_light():
    # Blender deletes user-defined light files when removed in Preferences.
    # Only hand it a disposable copy, never the installed add-on asset.
    global _light_directory
    directory = None
    try:
        lights = bpy.context.preferences.studio_lights
        path = Path(__file__).with_name(_STUDIO_LIGHT)
        if lights.get(_STUDIO_LIGHT) or not path.is_file():
            return
        directory = tempfile.TemporaryDirectory(prefix='sub-light-')
        copy = Path(directory.name) / path.name
        copy.write_bytes(path.read_bytes())
        lights.load(str(copy), 'STUDIO')
        _light_directory = directory
    except Exception:
        if directory is not None:
            try:
                directory.cleanup()
            except OSError:
                pass
        _log.exception('Could not offer Smash Studio light')


def _remove_studio_light():
    global _light_directory
    directory, _light_directory = _light_directory, None
    if directory is None:
        return
    try:
        lights = bpy.context.preferences.studio_lights
        light = lights.get(_STUDIO_LIGHT)
        if light and Path(light.path).resolve() == (Path(directory.name) / _STUDIO_LIGHT).resolve():
            lights.remove(light)
    except Exception:
        _log.exception('Could not remove Smash Studio light')
    finally:
        try:
            directory.cleanup()
        except OSError:
            _log.exception('Could not clean up temporary Smash Studio light directory')


def _timer():
    scene = getattr(bpy.context, 'scene', None)
    # During playback the frame handler already syncs every frame.
    if scene and not _playing():
        try:
            sync(scene)
        except (ReferenceError, RuntimeError):
            _load(None)
            _log.exception('Solid material preview update failed')
        if _engaged and _index and any(token in _motion_until and entry['poll'] and entry['eye']
                                      for token, entry in _index['entries'].items()):
            return 1/60
        if not _engaged:
            _motion_pixel_cache.clear()
    return .1


class SUB_OT_solid_color(bpy.types.Operator):
    bl_idname = 'sub.solid_color'
    bl_label = 'Solid View Color'
    bl_options = {'INTERNAL'}

    smash: bpy.props.BoolProperty(options={'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        return getattr(context.space_data, 'type', None) == 'VIEW_3D' and context.scene is not None

    @classmethod
    def description(cls, context, properties):
        if properties.smash:
            return "Preview Smash material colors, skin shading and animated eyes in this scene's textured views"
        return "Use Blender's regular textures with animated eyes and live Eye Look"

    def execute(self, context):
        from ...rig.facial import eye_rig
        scene = context.scene
        # Workbench reads shared material nodes and mesh UVs. All textured
        # views of this scene must agree on which set of images is active.
        scene.sub_smash_solid = self.smash
        context.space_data.shading.color_type = 'TEXTURE'
        sync(scene)
        eye_rig.sync_solid_eye_preview(scene)
        for window in context.window_manager.windows:
            if window.scene == scene:
                for area in window.screen.areas:
                    if area.type == 'VIEW_3D':
                        area.tag_redraw()
        return {'FINISHED'}


def _draw_color_picker(self, context):
    # Blender's color_type enum is fixed. Keep the native buttons for all
    # other modes and split TEXTURE into two mutually exclusive choices.
    if getattr(context.space_data, 'type', None) != 'VIEW_3D':
        if _original_color_picker is not None:
            return _original_color_picker(self, context)
        return None
    shading = context.space_data.shading
    textured = shading.color_type == 'TEXTURE'
    smash = bool(getattr(context.scene, 'sub_smash_solid', False))
    col = self.layout.column(align=True)
    items = shading.bl_rna.properties['color_type'].enum_items
    for i, item in enumerate(items):
        if i % 3 == 0:
            row = col.row(align=True)
        if item.identifier == 'TEXTURE':
            row.operator('sub.solid_color', text=item.name, depress=textured and not smash).smash = False
        else:
            row.prop_enum(shading, 'color_type', item.identifier)
    col.operator('sub.solid_color', text='Smash', depress=textured and smash).smash = True
    if shading.color_type == 'SINGLE':
        self.layout.row().prop(shading, 'single_color', text='')


def register():
    if SUB_OT_solid_color.is_registered:
        return
    try:
        _register()
    except Exception:
        unregister()
        raise


def _register():
    global _original_color_picker
    _offer_studio_light()
    bpy.utils.register_class(SUB_OT_solid_color)
    bpy.types.Scene.sub_smash_solid = bpy.props.BoolProperty(name='Smash', default=False, options=set())
    panel = getattr(bpy.types, 'VIEW3D_PT_shading_color', None)
    if hasattr(panel, '_draw_color_type') and panel._draw_color_type is not _draw_color_picker:
        _original_color_picker = panel._draw_color_type
        panel._draw_color_type = _draw_color_picker
    if _frame not in bpy.app.handlers.frame_change_post:
        bpy.app.handlers.frame_change_post.append(_frame)
    if _changed not in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.append(_changed)
    if _load not in bpy.app.handlers.redo_post:
        bpy.app.handlers.redo_post.append(_load)
    if _load not in bpy.app.handlers.undo_post:
        bpy.app.handlers.undo_post.append(_load)
    if _load not in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.append(_load)
    _subscribe_edits()
    if not bpy.app.timers.is_registered(_timer):
        bpy.app.timers.register(_timer, first_interval=.2, persistent=True)


def unregister():
    global _needs_restore, _original_color_picker
    panel = getattr(bpy.types, 'VIEW3D_PT_shading_color', None)
    if getattr(panel, '_draw_color_type', None) is _draw_color_picker:
        panel._draw_color_type = _original_color_picker
    _original_color_picker = None
    if hasattr(bpy.types.Scene, 'sub_smash_solid'):
        del bpy.types.Scene.sub_smash_solid
    if SUB_OT_solid_color.is_registered:
        bpy.utils.unregister_class(SUB_OT_solid_color)
    _remove_studio_light()
    if bpy.app.timers.is_registered(_timer):
        bpy.app.timers.unregister(_timer)
    bpy.msgbus.clear_by_owner(_message_owner)
    for handlers, handler in ((bpy.app.handlers.frame_change_post, _frame),
                              (bpy.app.handlers.load_post, _load),
                              (bpy.app.handlers.undo_post, _load),
                              (bpy.app.handlers.redo_post, _load),
                              (bpy.app.handlers.depsgraph_update_post, _changed)):
        if handler in handlers:
            handlers.remove(handler)
    for scene in getattr(bpy.data, 'scenes', ()):
        restore(scene)
    _clear_preview_cache()
    _needs_restore = False
