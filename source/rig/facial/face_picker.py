import base64
import json
import math
import os
import re
import sys
import traceback
from pathlib import Path
from tempfile import TemporaryDirectory

import blf
import bpy
import gpu
from gpu_extras.batch import batch_for_shader
from gpu_extras.presets import draw_texture_2d
from bpy.props import (
    BoolProperty,
    CollectionProperty,
    EnumProperty,
    IntProperty,
    PointerProperty,
    StringProperty,
)
from bpy.types import Operator, Panel, PropertyGroup, UIList
from mathutils import Matrix, Vector

from ...anim.tools.anim_flip import apply_smash_pose_data, keyframe_pose_bones, smash_pose_data_from_armature


PICKER_FILE_NAME = "face_picker.json"
LEGACY_TOML_NAME = "face_picker.toml"
IMAGE_DIR_NAME = "face_picker"
PICKER_FILE_VERSION = 2
DEFAULT_CAMERA_SIZE = 500
PICKER_WINDOW_TITLE = "Easy Facial Animation"
DEFAULT_PICKER_WIDTH = 380
DEFAULT_PICKER_HEIGHT = 640
MIN_PICKER_WIDTH = 260
MIN_PICKER_HEIGHT = 320
HEAD_BONE_NAMES = ("HeadN", "Head", "FaceN", "NeckN")
FACE_MESH_HINTS = (
    "eye", "mouth", "face", "blink", "head", "brow",
    "tooth", "tongue", "jaw", "lip", "openblink",
)
FACIAL_TRACK_HINTS = (
    "mouth", "blink", "eye", "face", "brow", "jaw",
    "lip", "tooth", "tongue", "openblink",
)
FACIAL_BONE_HINTS = (
    "mouth", "blink", "eye", "face", "brow", "jaw",
    "lip", "tooth", "tongue", "cheek", "nose", "lid",
)
EXPRESSION_MODE_VIS = "vis"
EXPRESSION_MODE_BONE = "bone"

# Shared words in vis-track names that mean the same face part.
# VoiceAMouth and HeavyhitMouth both contain "Mouth", so applying VoiceA
# only replaces mouth tracks and leaves eyes/brows from Heavyhit on.
_TRACK_TOKEN_SPLIT = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|\d+")
_TRACK_PART_ALIASES = {
    "mouth": "mouth",
    "lip": "lip",
    "lips": "lip",
    "jaw": "jaw",
    "tooth": "tooth",
    "teeth": "tooth",
    "tongue": "tongue",
    "eye": "eye",
    "eyes": "eye",
    "blink": "blink",
    "openblink": "blink",
    "brow": "brow",
    "brows": "brow",
    "eyebrow": "brow",
    "eyebrows": "brow",
    "face": "face",
    "cheek": "cheek",
    "cheeks": "cheek",
    "nose": "nose",
    "lid": "lid",
    "lids": "lid",
}
_TRACK_PART_ALIASES_BY_LENGTH = tuple(
    sorted(_TRACK_PART_ALIASES, key=len, reverse=True)
)


def tokenize_track_name(name):
    tokens = []
    for piece in re.split(r"[^A-Za-z0-9]+", name or ""):
        if not piece:
            continue
        tokens.extend(token.lower() for token in _TRACK_TOKEN_SPLIT.findall(piece))
    return tokens


def track_part_keys(name):
    keys = set()
    for token in tokenize_track_name(name):
        canonical = _TRACK_PART_ALIASES.get(token)
        if canonical:
            keys.add(canonical)
    if keys:
        return keys
    lowered = (name or "").lower()
    matched = []
    for alias in _TRACK_PART_ALIASES_BY_LENGTH:
        if alias not in lowered:
            continue
        if any(alias in other for other in matched):
            continue
        matched.append(alias)
        keys.add(_TRACK_PART_ALIASES[alias])
    return keys


def expression_part_keys(expression):
    return visibility_part_keys(getattr(track, "name", "") for track in getattr(expression, "tracks", ()) or ())


def visibility_part_keys(track_names):
    keys = set()
    for name in track_names:
        parts = track_part_keys(name)
        if "baseform" in tokenize_track_name(name) or not parts:
            return set()
        keys |= parts
    return keys


def vis_track_names_for_parts(sap, part_keys):
    names = set()
    if sap is None or not part_keys:
        return names
    for entry in sap.vis_track_entries:
        if track_part_keys(entry.name) & part_keys:
            names.add(entry.name)
    return names



def get_armature(context):
    if _is_picker_screen(getattr(context, "screen", None)):
        pinned = bpy.data.objects.get(_picker_armature_name)
        if pinned is not None and pinned.type == "ARMATURE":
            return pinned
    obj = getattr(context, "object", None)
    if obj is not None and obj.type == "ARMATURE":
        return obj
    for selected in getattr(context, "selected_objects", []) or []:
        if selected.type == "ARMATURE":
            return selected
    if obj is not None and obj.type == "MESH":
        armature = obj.find_armature()
        if armature is not None:
            return armature
    return None


_suppress_apply = False
FACE_PICKER_SCREEN_KEY = "sub_face_picker_window"


def get_picker(arma):
    if arma is None or arma.type != "ARMATURE":
        return None
    return getattr(arma.data, "sub_face_picker", None)


def get_sap(arma):
    if arma is None:
        return None
    return getattr(arma.data, "sub_anim_properties", None)


def armature_object_from_data(arma_data):
    if arma_data is None:
        return None
    for obj in bpy.data.objects:
        if obj.type == "ARMATURE" and obj.data == arma_data:
            return obj
    return None


def peek_model_folder(context, arma):
    picker = get_picker(arma)
    if picker and picker.source_folder and os.path.isdir(picker.source_folder):
        return picker.source_folder
    ssp = getattr(context.scene, "sub_scene_properties", None)
    if ssp is not None:
        for attr in ("last_imported_model_path", "model_import_folder_path"):
            folder = getattr(ssp, attr, "")
            if folder and os.path.isdir(folder):
                return folder
    return ""


def armature_has_face_picker_menu(context):
    arma = get_armature(context)
    picker = get_picker(arma)
    if picker is None:
        return False
    if len(picker.expressions) > 0:
        return True
    folder = peek_model_folder(context, arma)
    return bool(folder) and resolve_picker_load_path(folder) is not None


def sanitize_id(name):
    cleaned = re.sub(r"[^A-Za-z0-9_\-]+", "_", (name or "").strip())
    cleaned = cleaned.strip("_")
    return cleaned or "expression"


def unique_expression_id(picker, base_id):
    candidate = base_id
    existing = {expr.expression_id for expr in picker.expressions}
    index = 1
    while candidate in existing:
        index += 1
        candidate = f"{base_id}_{index:03d}"
    return candidate


def toml_string(value):
    escaped = (
        str(value)
        .replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "")
    )
    return f'"{escaped}"'


def parse_toml_value(raw):
    text = raw.strip()
    if text.startswith("[") and text.endswith("]"):
        inner = text[1:-1].strip()
        if not inner:
            return []
        values = []
        current = []
        in_string = False
        escape = False
        for char in inner:
            if escape:
                current.append(char)
                escape = False
                continue
            if char == "\\":
                escape = True
                continue
            if char == '"':
                in_string = not in_string
                continue
            if char == "," and not in_string:
                values.append("".join(current).strip())
                current = []
                continue
            current.append(char)
        if current:
            values.append("".join(current).strip())
        return values
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        return bytes(text[1:-1], "utf-8").decode("unicode_escape")
    if text.lower() in {"true", "false"}:
        return text.lower() == "true"
    try:
        return int(text)
    except ValueError:
        try:
            return float(text)
        except ValueError:
            return text.strip('"')


def parse_simple_toml(text):
    result = {"expressions": []}
    current = None
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line == "[[expressions]]":
            current = {}
            result["expressions"].append(current)
            continue
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        parsed = parse_toml_value(value)
        if current is not None:
            current[key.strip()] = parsed
        else:
            result[key.strip()] = parsed
    return result


def read_toml_file(path):
    raw = Path(path).read_bytes()
    try:
        import tomllib
        return tomllib.loads(raw.decode("utf-8"))
    except ImportError:
        return parse_simple_toml(raw.decode("utf-8"))
    except Exception:
        return parse_simple_toml(raw.decode("utf-8"))


def write_toml_file(path, data):
    lines = [
        f"version = {int(data.get('version', 1))}",
        f"camera_size = {int(data.get('camera_size', DEFAULT_CAMERA_SIZE))}",
        "",
    ]
    for expr in data.get("expressions", []):
        lines.append("[[expressions]]")
        lines.append(f"id = {toml_string(expr.get('id', ''))}")
        lines.append(f"name = {toml_string(expr.get('name', ''))}")
        lines.append(f"image = {toml_string(expr.get('image', ''))}")
        mode = expr.get("mode", EXPRESSION_MODE_VIS) or EXPRESSION_MODE_VIS
        lines.append(f"mode = {toml_string(mode)}")
        tracks = ", ".join(toml_string(track) for track in expr.get("tracks", []))
        lines.append(f"tracks = [{tracks}]")
        if mode == EXPRESSION_MODE_BONE:
            lines.append(f"bone_pose = {toml_string(expr.get('bone_pose', '{}'))}")
        lines.append("")
    Path(path).write_text("\n".join(lines), encoding="utf-8")


def preview_icon(image):
    if image is None:
        return 0
    try:
        image.preview_ensure()
    except Exception:
        pass
    preview = getattr(image, "preview", None)
    if preview is None:
        return 0
    return preview.icon_id


def expression_image_name(arma, expression_id):
    return f"FacePicker_{arma.name}_{expression_id}"


def load_preview_image(filepath, image_name):
    path = Path(filepath)
    if not path.exists():
        return None
    existing = bpy.data.images.get(image_name)
    if existing is not None:
        bpy.data.images.remove(existing)
    _clear_texture_cache()
    image = bpy.data.images.load(str(path), check_existing=False)
    image.name = image_name
    try:
        image.pack()
    except Exception:
        pass
    try:
        image.preview_ensure()
    except Exception:
        pass
    return image


def resolve_source_folder(context, arma):
    picker = get_picker(arma)
    if picker and picker.source_folder and os.path.isdir(picker.source_folder):
        return picker.source_folder
    ssp = getattr(context.scene, "sub_scene_properties", None)
    if ssp is not None:
        for attr in ("last_imported_model_path", "model_import_folder_path"):
            folder = getattr(ssp, attr, "")
            if folder and os.path.isdir(folder):
                if picker is not None:
                    picker.source_folder = folder
                return folder
    return ""


def picker_json_path_for(folder):
    return Path(folder) / PICKER_FILE_NAME


def legacy_toml_path_for(folder):
    return Path(folder) / LEGACY_TOML_NAME


def image_dir_for(folder):
    return Path(folder) / IMAGE_DIR_NAME


def resolve_picker_load_path(folder):
    json_path = picker_json_path_for(folder)
    if json_path.exists():
        return json_path
    toml_path = legacy_toml_path_for(folder)
    if toml_path.exists():
        return toml_path
    return None


def read_picker_file(path):
    path = Path(path)
    if path.suffix.lower() == ".json":
        return json.loads(path.read_text(encoding="utf-8"))
    return read_toml_file(path)


def image_to_png_bytes(image):
    if image is None:
        return None
    packed = getattr(image, "packed_file", None)
    if packed is not None:
        try:
            return bytes(packed.data)
        except Exception:
            pass
    temp = Path(bpy.app.tempdir) / f"_sub_face_picker_{abs(hash(image.name))}.png"
    try:
        image.file_format = "PNG"
        image.save_render(str(temp))
        if temp.exists():
            return temp.read_bytes()
    except Exception:
        pass
    try:
        image.filepath_raw = str(temp)
        image.file_format = "PNG"
        image.save()
        if temp.exists():
            return temp.read_bytes()
    except Exception:
        pass
    finally:
        if temp.exists():
            try:
                temp.unlink()
            except OSError:
                pass
    return None


def load_preview_image_from_bytes(png_bytes, image_name):
    if not png_bytes:
        return None
    temp = Path(bpy.app.tempdir) / f"_sub_face_picker_load_{sanitize_id(image_name)}.png"
    temp.write_bytes(png_bytes)
    try:
        return load_preview_image(temp, image_name)
    finally:
        if temp.exists():
            try:
                temp.unlink()
            except OSError:
                pass


def load_expression_image(arma, folder, expression_id, item):
    image_name = expression_image_name(arma, expression_id)
    image_b64 = item.get("image_base64")
    if image_b64:
        try:
            png_bytes = base64.standard_b64decode(image_b64)
        except (ValueError, TypeError):
            png_bytes = None
        if png_bytes:
            return load_preview_image_from_bytes(png_bytes, image_name)
    rel_image = item.get("image") or f"{IMAGE_DIR_NAME}/{expression_id}.png"
    if folder:
        abs_image = Path(folder) / rel_image.replace("\\", "/")
        return load_preview_image(abs_image, image_name)
    return None


def bone_pose_json_from_item(item):
    bone_pose = item.get("bone_pose")
    if isinstance(bone_pose, dict):
        return json.dumps(bone_pose)
    if isinstance(bone_pose, str):
        return bone_pose or "{}"
    return "{}"


def apply_picker_data_to_armature(arma, folder, data):
    global _suppress_apply
    picker = get_picker(arma)
    if picker is None:
        return 0
    _suppress_apply = True
    try:
        clear_expressions(picker)
    finally:
        _suppress_apply = False
    picker.source_folder = folder
    picker.camera_size = int(data.get("camera_size", DEFAULT_CAMERA_SIZE) or DEFAULT_CAMERA_SIZE)
    loaded = 0
    _suppress_apply = True
    try:
        for item in data.get("expressions", []):
            expr = picker.expressions.add()
            expr.expression_id = item.get("id") or unique_expression_id(
                picker, sanitize_id(item.get("name", "expression"))
            )
            expr.name = item.get("name") or expr.expression_id
            expr.image_path = ""
            mode = item.get("mode", EXPRESSION_MODE_VIS) or EXPRESSION_MODE_VIS
            if mode not in {EXPRESSION_MODE_VIS, EXPRESSION_MODE_BONE}:
                mode = EXPRESSION_MODE_VIS
            expr.mode = mode
            if mode == EXPRESSION_MODE_BONE:
                expr.tracks.clear()
                expr.bone_pose_json = bone_pose_json_from_item(item)
            else:
                expr.bone_pose_json = "{}"
                add_tracks_to_expression(expr, item.get("tracks") or [])
            image = load_expression_image(arma, folder, expr.expression_id, item)
            if image is not None:
                expr.image = image
            loaded += 1
        picker.active_expression_index = 0
        picker.active_expression_id = ""
    finally:
        _suppress_apply = False
    refresh_track_choices(arma)
    refresh_bone_choices(arma)
    return loaded


def toml_path_for(folder):
    return legacy_toml_path_for(folder)


def iter_armature_meshes(arma):
    for child in arma.children:
        if child.type == "MESH":
            yield child
        for grandchild in child.children:
            if grandchild.type == "MESH":
                yield grandchild


def estimate_face_target(arma):
    mins = Vector((1e9, 1e9, 1e9))
    maxs = Vector((-1e9, -1e9, -1e9))
    found_mesh = False
    for mesh in iter_armature_meshes(arma):
        name = mesh.name.lower()
        if not any(hint in name for hint in FACE_MESH_HINTS):
            continue
        for corner in mesh.bound_box:
            world = mesh.matrix_world @ Vector(corner)
            mins.x = min(mins.x, world.x)
            mins.y = min(mins.y, world.y)
            mins.z = min(mins.z, world.z)
            maxs.x = max(maxs.x, world.x)
            maxs.y = max(maxs.y, world.y)
            maxs.z = max(maxs.z, world.z)
            found_mesh = True
    if found_mesh:
        center = (mins + maxs) * 0.5
        size = max((maxs - mins).length, 0.2)
        return center, size * 0.9

    pose_bones = arma.pose.bones
    for bone_name in HEAD_BONE_NAMES:
        bone = pose_bones.get(bone_name)
        if bone is None:
            continue
        return arma.matrix_world @ bone.head, 0.35
    return arma.matrix_world.translation + Vector((0.0, 0.0, 1.6)), 0.4


def find_view3d(context):
    screen = getattr(context, "screen", None)
    if screen is not None:
        for area in screen.areas:
            if area.type == "VIEW_3D":
                region = next((r for r in area.regions if r.type == "WINDOW"), None)
                if region is not None:
                    return area, region
    for window in context.window_manager.windows:
        for area in window.screen.areas:
            if area.type == "VIEW_3D":
                region = next((r for r in area.regions if r.type == "WINDOW"), None)
                if region is not None:
                    return area, region
    return None, None


def managed_track_names(picker, extra_names=None):
    names = set(extra_names or [])
    for expr in picker.expressions:
        for track in expr.tracks:
            if track.name:
                names.add(track.name)
    return names


def vis_entry_by_name(sap, name):
    folded = name.casefold()
    for entry in sap.vis_track_entries:
        if entry.name.casefold() == folded:
            return entry
    return None


def vis_entry_index(sap, name):
    folded = name.casefold()
    for index, entry in enumerate(sap.vis_track_entries):
        if entry.name.casefold() == folded:
            return index
    return -1


def set_visibility_tracks(arma, enable_names, managed_names, insert_keyframes=False):
    sap = get_sap(arma)
    if sap is None:
        return 0
    enabled_folded = {name.casefold() for name in enable_names}
    managed_folded = {name.casefold() for name in managed_names}
    changed = 0
    for index, entry in enumerate(sap.vis_track_entries):
        folded = entry.name.casefold()
        if folded not in managed_folded:
            continue
        new_value = folded in enabled_folded
        if entry.value != new_value:
            entry.value = new_value
            changed += 1
        if insert_keyframes:
            arma.data.keyframe_insert(
                data_path=f"sub_anim_properties.vis_track_entries[{index}].value",
                group="Visibility",
            )
    if insert_keyframes:
        try:
            from ...anim.fcurve_compat import style_visibility_action
            animation_data = getattr(arma.data, 'animation_data', None)
            if animation_data is not None:
                style_visibility_action(animation_data.action, create_spacer=True)
        except Exception:
            pass
    return changed


def apply_vis_expression(context, arma, expression, insert_keyframes=False):
    global _suppress_apply
    picker = get_picker(arma)
    sap = get_sap(arma)
    if picker is None or sap is None:
        return 0, []
    enable = [track.name for track in expression.tracks if track.name]
    missing = [name for name in enable if vis_entry_by_name(sap, name) is None]
    managed = visibility_scope(sap, picker, enable)
    should_key = insert_keyframes or context.scene.tool_settings.use_keyframe_insert_auto
    changed = set_visibility_tracks(arma, set(enable), managed, insert_keyframes=should_key)
    picker.active_expression_id = expression.expression_id
    new_index = next(
        (i for i, expr in enumerate(picker.expressions) if expr.expression_id == expression.expression_id),
        picker.active_expression_index,
    )
    if picker.active_expression_index != new_index:
        _suppress_apply = True
        try:
            picker.active_expression_index = new_index
        finally:
            _suppress_apply = False
    return changed, missing


def visibility_scope(sap, picker, enabled):
    part_keys = visibility_part_keys(enabled)
    if part_keys and part_keys != {"face"}:
        # Partial expressions only swap the face parts they name, e.g. Mouth.
        return vis_track_names_for_parts(sap, part_keys) | set(enabled)
    return managed_track_names(picker, enabled)


def apply_bone_expression(context, arma, expression, insert_keyframes=False):
    global _suppress_apply
    picker = get_picker(arma)
    if picker is None:
        return 0, []
    pose_data = bone_pose_data_from_expression(expression)
    if not pose_data:
        return 0, list(pose_data.keys())
    missing = [name for name in pose_data if name not in arma.pose.bones]
    applied = apply_smash_pose_data(arma, pose_data, target_bones=set(pose_data.keys()))
    should_key = insert_keyframes or context.scene.tool_settings.use_keyframe_insert_auto
    if should_key and applied:
        keyframe_pose_bones(applied, context.scene.frame_current)
    if picker.select_affected_bones and applied:
        from ...core.blender_compat import set_pose_bone_select
        affected = {bone.name for bone in applied}
        for bone in arma.pose.bones:
            set_pose_bone_select(bone, bone.name in affected)
        arma.data.bones.active = applied[0].bone
    picker.active_expression_id = expression.expression_id
    new_index = next(
        (i for i, expr in enumerate(picker.expressions) if expr.expression_id == expression.expression_id),
        picker.active_expression_index,
    )
    if picker.active_expression_index != new_index:
        _suppress_apply = True
        try:
            picker.active_expression_index = new_index
        finally:
            _suppress_apply = False
    return len(applied), missing


def apply_expression(context, arma, expression, insert_keyframes=False):
    if expression_mode(expression) == EXPRESSION_MODE_BONE:
        return apply_bone_expression(context, arma, expression, insert_keyframes)
    return apply_vis_expression(context, arma, expression, insert_keyframes)


def _on_active_expression_index_update(self, context):
    if _suppress_apply or self.updating_expression_id:
        return
    if not self.expressions:
        return
    index = self.active_expression_index
    if index < 0 or index >= len(self.expressions):
        return
    expression = self.expressions[index]
    if expression.expression_id == self.active_expression_id:
        return
    arma = armature_object_from_data(self.id_data) or get_armature(context)
    if arma is None:
        return
    apply_expression(context, arma, expression, self.insert_keyframes)


def refresh_track_choices(arma):
    picker = get_picker(arma)
    sap = get_sap(arma)
    if picker is None or sap is None:
        return 0
    selected = {item.name.casefold(): item.selected for item in picker.track_choices}
    picker.track_choices.clear()
    for entry in sap.vis_track_entries:
        item = picker.track_choices.add()
        item.name = entry.name
        item.selected = selected.get(entry.name.casefold(), False)
    picker.track_choices_index = min(picker.track_choices_index, max(len(picker.track_choices) - 1, 0))
    return len(picker.track_choices)


def ensure_track_choices(arma):
    picker = get_picker(arma)
    sap = get_sap(arma)
    if picker is None or sap is None:
        return
    current = [item.name for item in picker.track_choices]
    sap_names = [entry.name for entry in sap.vis_track_entries]
    if current != sap_names:
        refresh_track_choices(arma)


def selected_track_names(picker):
    return [item.name for item in picker.track_choices if item.selected]


def is_facial_bone_name(name):
    lowered = (name or "").lower()
    return any(hint in lowered for hint in FACIAL_BONE_HINTS)


def refresh_bone_choices(arma):
    picker = get_picker(arma)
    if picker is None or arma is None:
        return 0
    selected = {item.name: item.selected for item in picker.bone_choices}
    picker.bone_choices.clear()
    for bone_name in sorted(arma.pose.bones.keys()):
        item = picker.bone_choices.add()
        item.name = bone_name
        item.selected = selected.get(bone_name, False)
    picker.bone_choices_index = min(
        picker.bone_choices_index,
        max(len(picker.bone_choices) - 1, 0),
    )
    return len(picker.bone_choices)


def ensure_bone_choices(arma):
    picker = get_picker(arma)
    if picker is None or arma is None:
        return
    current = [item.name for item in picker.bone_choices]
    bone_names = sorted(arma.pose.bones.keys())
    if current != bone_names:
        refresh_bone_choices(arma)


def selected_bone_names(picker):
    return [item.name for item in picker.bone_choices if item.selected]


def expression_mode(expression):
    mode = getattr(expression, "mode", EXPRESSION_MODE_VIS) or EXPRESSION_MODE_VIS
    return mode if mode in {EXPRESSION_MODE_VIS, EXPRESSION_MODE_BONE} else EXPRESSION_MODE_VIS


def picker_mode_to_expression_mode(picker_mode):
    if picker_mode == "BONE":
        return EXPRESSION_MODE_BONE
    return EXPRESSION_MODE_VIS


def expressions_for_mode(picker, picker_mode):
    target_mode = picker_mode_to_expression_mode(picker_mode)
    visible = [expr for expr in picker.expressions if expression_mode(expr) == target_mode]
    return sorted(visible, key=lambda expr: expression_sort_key(expr.name, picker.organize_by))


def expression_sort_key(name: str, organize_by: str) -> tuple[str, ...]:
    side = name[-1] if name.endswith(('L', 'R')) else ''
    move = name[:-1] if side else name
    alphabetical = (name.casefold(), name)
    if organize_by == 'SIDE':
        return (side, move.casefold(), *alphabetical)
    if organize_by == 'MOVE':
        return (move.casefold(), side, *alphabetical)
    return alphabetical


def _update_expression_order(self, context):
    global _picker_scroll
    _picker_scroll = 0.0
    for window in context.window_manager.windows:
        for area in window.screen.areas:
            area.tag_redraw()



def bone_pose_data_from_expression(expression):
    raw = getattr(expression, "bone_pose_json", "") or "{}"
    try:
        data = json.loads(raw)
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def bone_count_for_expression(expression):
    if expression_mode(expression) != EXPRESSION_MODE_BONE:
        return 0
    return len(bone_pose_data_from_expression(expression))


def find_expression(picker, expression_id):
    for expr in picker.expressions:
        if expr.expression_id == expression_id:
            return expr
    return None


def expression_setup_mode(picker):
    return picker.updating_mode or picker.active_mode


def reset_expression_update(picker):
    picker.updating_expression_id = ""
    picker.updating_armature = None
    picker.updating_mode = ""
    picker.update_thumbnail = False
    picker.update_restore = ""


def restore_visibility_values(arma, values):
    sap = get_sap(arma)
    if sap is None:
        return
    for entry in sap.vis_track_entries:
        if entry.name in values:
            entry.value = values[entry.name]


def snapshot_pose_channels(bone):
    rotation_mode = bone.rotation_mode
    if rotation_mode == "QUATERNION":
        rotation_path = "rotation_quaternion"
    elif rotation_mode == "AXIS_ANGLE":
        rotation_path = "rotation_axis_angle"
    else:
        rotation_path = "rotation_euler"
    return {
        "rotation_mode": rotation_mode,
        "location": list(bone.location),
        "scale": list(bone.scale),
        rotation_path: list(getattr(bone, rotation_path)),
    }


def cancel_expression_update(picker):
    if not picker.update_restore:
        # Older picker versions stored an edit ID without a restorable draft.
        reset_expression_update(picker)
        return
    restore = json.loads(picker.update_restore)
    arma = picker.updating_armature
    if arma is not None and arma.data == picker.id_data:
        restore_visibility_values(arma, restore.get("visibility", {}))
        for name, channels in restore.get("pose", {}).items():
            bone = arma.pose.bones.get(name)
            if bone is not None:
                for attr, value in channels.items():
                    setattr(bone, attr, value)
    picker.new_expression_name = restore["name"]
    picker.active_mode = restore["mode"]
    for item in picker.track_choices:
        item.selected = item.name in restore["tracks"]
    for item in picker.bone_choices:
        item.selected = item.name in restore["bones"]
    picker.active_expression_index = restore["index"]
    picker.active_expression_id = restore["active_id"]
    reset_expression_update(picker)


@bpy.app.handlers.persistent
def _discard_loaded_expression_updates(_):
    _clear_gpu_caches()
    for armature in bpy.data.armatures:
        picker = armature.sub_face_picker
        if armature.library is None and picker.updating_expression_id:
            cancel_expression_update(picker)


def preview_expression_update(arma, picker, tracks):
    sap = get_sap(arma)
    managed = visibility_scope(sap, picker, tracks)
    restore = json.loads(picker.update_restore)
    previous = restore.setdefault("visibility", {})
    managed_folded = {name.casefold() for name in managed}
    for entry in sap.vis_track_entries:
        if entry.name.casefold() in managed_folded:
            previous.setdefault(entry.name, entry.value)
    picker.update_restore = json.dumps(restore)
    set_visibility_tracks(arma, set(tracks), managed, insert_keyframes=False)


def load_expression_assignments(arma, picker, expression):
    if expression_mode(expression) == EXPRESSION_MODE_BONE:
        ensure_bone_choices(arma)
        pose = bone_pose_data_from_expression(expression)
        for item in picker.bone_choices:
            item.selected = item.name in pose
    else:
        refresh_track_choices(arma)
        tracks = {track.name.casefold() for track in expression.tracks}
        for item in picker.track_choices:
            item.selected = item.name.casefold() in tracks


def capture_thumbnail(context, arma, filepath, size):
    picker = get_picker(arma)
    camera = picker.camera if picker is not None else None
    path = Path(filepath)
    path.parent.mkdir(parents=True, exist_ok=True)

    scene = context.scene
    render = scene.render
    old = {
        "filepath": render.filepath,
        "resolution_x": render.resolution_x,
        "resolution_y": render.resolution_y,
        "resolution_percentage": render.resolution_percentage,
        "media_type": getattr(render.image_settings, "media_type", None),
        "file_format": render.image_settings.file_format,
        "camera": scene.camera,
    }
    area, region = find_view3d(context)
    space = area.spaces.active if area is not None else None
    old_view = None
    old_overlays = None
    old_gizmos = None
    if space is not None:
        old_view = space.region_3d.view_perspective
        old_overlays = space.overlay.show_overlays
        old_gizmos = space.show_gizmo

    try:
        render.filepath = str(path)
        render.resolution_x = size
        render.resolution_y = size
        render.resolution_percentage = 100
        # Blender 5.0 added media_type, which must be set before file_format.
        if hasattr(render.image_settings, "media_type"):
            render.image_settings.media_type = 'IMAGE'
        render.image_settings.file_format = "PNG"
        if camera is not None:
            scene.camera = camera
        if space is not None:
            if camera is not None:
                space.region_3d.view_perspective = "CAMERA"
            space.overlay.show_overlays = False
            space.show_gizmo = False
        if area is not None and region is not None:
            with context.temp_override(window=context.window, area=area, region=region):
                from ...viewport import smash_viewport, viewport_capture
                if viewport_capture._should_use_smash_capture(context, area):
                    captured = smash_viewport.capture_rgba_frame(context, wait=True, camera=camera, size=size)
                    if captured is None:
                        raise RuntimeError("Smash Viewport could not capture the expression")
                    viewport_capture.save_png(str(path), *captured)
                else:
                    bpy.ops.render.opengl(write_still=True)
        else:
            bpy.ops.render.render(write_still=True)
    finally:
        render.filepath = old["filepath"]
        render.resolution_x = old["resolution_x"]
        render.resolution_y = old["resolution_y"]
        render.resolution_percentage = old["resolution_percentage"]
        if old.get("media_type") is not None:
            render.image_settings.media_type = old["media_type"]
        render.image_settings.file_format = old["file_format"]
        scene.camera = old["camera"]
        if space is not None:
            if old_view is not None:
                space.region_3d.view_perspective = old_view
            if old_overlays is not None:
                space.overlay.show_overlays = old_overlays
            if old_gizmos is not None:
                space.show_gizmo = old_gizmos

    if not path.exists():
        raise RuntimeError("Thumbnail was not written")
    return path


def capture_expression_thumbnail(context, arma, expression_id, camera_size):
    # Use a fresh file so an unsuccessful render cannot reuse an old thumbnail.
    with TemporaryDirectory(dir=bpy.app.tempdir or None) as folder:
        filepath = Path(folder) / "expression.png"
        capture_thumbnail(context, arma, filepath, camera_size or DEFAULT_CAMERA_SIZE)
        image = bpy.data.images.load(str(filepath), check_existing=False)
        try:
            if not all(image.size):
                raise RuntimeError("Could not decode the expression thumbnail")
            image.pack()
            if image.packed_file is None:
                raise RuntimeError("Could not pack the expression thumbnail")
        except Exception:
            bpy.data.images.remove(image)
            raise
    image.name = expression_image_name(arma, expression_id)
    return image


def replace_expression_thumbnail(expr, image, arma):
    previous = expr.image
    expr.image = image
    expr.image_path = ""
    if previous is not None and previous != image and previous.users == 0:
        bpy.data.images.remove(previous)
    if image is not None:
        image.name = expression_image_name(arma, expr.expression_id)
    _clear_texture_cache()


def clear_expressions(picker):
    reset_expression_update(picker)
    for expr in list(picker.expressions):
        if expr.image is not None:
            image = expr.image
            expr.image = None
            if image.users <= 1:
                bpy.data.images.remove(image)
    picker.expressions.clear()
    picker.active_expression_index = 0
    picker.active_expression_id = ""
    _clear_texture_cache()


def add_tracks_to_expression(expr, track_names):
    expr.tracks.clear()
    for name in track_names:
        if not name:
            continue
        track = expr.tracks.add()
        track.name = name


def set_expression_vis_data(expr, track_names):
    expr.mode = EXPRESSION_MODE_VIS
    expr.bone_pose_json = "{}"
    add_tracks_to_expression(expr, track_names)


def set_expression_bone_data(expr, bone_names, arma):
    expr.mode = EXPRESSION_MODE_BONE
    expr.tracks.clear()
    pose_data = smash_pose_data_from_armature(arma, bone_filter=set(bone_names))
    expr.bone_pose_json = json.dumps(pose_data)


def serialize_picker(picker):
    expressions = []
    for expr in picker.expressions:
        mode = expression_mode(expr)
        entry = {
            "id": expr.expression_id,
            "name": expr.name,
            "mode": mode,
            "tracks": [track.name for track in expr.tracks],
        }
        if mode == EXPRESSION_MODE_BONE:
            try:
                entry["bone_pose"] = json.loads(expr.bone_pose_json or "{}")
            except (TypeError, ValueError, json.JSONDecodeError):
                entry["bone_pose"] = {}
        png_bytes = image_to_png_bytes(expr.image)
        if png_bytes:
            entry["image_base64"] = base64.standard_b64encode(png_bytes).decode("ascii")
        expressions.append(entry)
    return {
        "version": PICKER_FILE_VERSION,
        "camera_size": picker.camera_size or DEFAULT_CAMERA_SIZE,
        "expressions": expressions,
    }


def load_picker_from_folder(arma, folder):
    picker = get_picker(arma)
    if picker is None:
        return 0
    path = resolve_picker_load_path(folder)
    if path is None:
        return 0
    data = read_picker_file(path)
    return apply_picker_data_to_armature(arma, folder, data)


def save_picker_to_folder(arma, folder):
    picker = get_picker(arma)
    if picker is None:
        raise RuntimeError("No face picker data on armature")
    folder_path = Path(folder)
    folder_path.mkdir(parents=True, exist_ok=True)
    data = serialize_picker(picker)
    output_path = picker_json_path_for(folder)
    output_path.write_text(
        json.dumps(data, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    picker.source_folder = str(folder_path)
    return output_path


def on_model_imported(arma, folder):
    picker = get_picker(arma)
    if picker is None:
        return
    picker.source_folder = folder
    refresh_track_choices(arma)
    refresh_bone_choices(arma)
    if resolve_picker_load_path(folder) is not None:
        try:
            load_picker_from_folder(arma, folder)
        except Exception:
            print(f"Face picker auto-load failed:\n{traceback.format_exc()}")


def store_render_size(context, picker):
    render = context.scene.render
    if not picker.backup_resolution_stored:
        picker.backup_resolution_x = render.resolution_x
        picker.backup_resolution_y = render.resolution_y
        picker.backup_resolution_stored = True


def apply_square_render(context, picker):
    store_render_size(context, picker)
    size = picker.camera_size or DEFAULT_CAMERA_SIZE
    render = context.scene.render
    render.resolution_x = size
    render.resolution_y = size
    render.resolution_percentage = 100
    render.pixel_aspect_x = 1.0
    render.pixel_aspect_y = 1.0


def restore_render_size(context, picker):
    if not picker.backup_resolution_stored:
        return
    render = context.scene.render
    render.resolution_x = picker.backup_resolution_x
    render.resolution_y = picker.backup_resolution_y
    picker.backup_resolution_stored = False


def configure_square_camera(cam_data, ortho_scale):
    cam_data.sensor_fit = "AUTO"
    cam_data.sensor_width = 36.0
    cam_data.sensor_height = 36.0
    cam_data.lens = 85.0
    cam_data.clip_start = 0.01
    cam_data.clip_end = 100.0
    cam_data.display_size = 0.2
    cam_data.show_passepartout = True
    cam_data.passepartout_alpha = 0.6
    cam_data.type = "PERSP"
    if ortho_scale:
        cam_data.ortho_scale = ortho_scale


def find_face_picker_window(context):
    for window in context.window_manager.windows:
        screen = window.screen
        if screen is not None and screen.get(FACE_PICKER_SCREEN_KEY):
            return window
    return None


def register():
    _ensure_draw_handler()
    if _discard_loaded_expression_updates not in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.append(_discard_loaded_expression_updates)


def unregister():
    _remove_draw_handler()
    _clear_gpu_caches()
    if _discard_loaded_expression_updates in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(_discard_loaded_expression_updates)


_picker_armature_name = ""
_picker_scroll = 0.0
_picker_hits = []
_picker_hover = None
_picker_hover_key = None
_draw_handler = None
_canvas_modal_running = False
_canvas_generation = 0

# Window geometry & soft stay-in-front state (never uses system-wide HWND_TOPMOST).
_picker_hwnd = 0
_picker_owner_hwnd = 0
_picker_stay_in_front = True
_saved_picker_rect = None
_scrollbar_drag = None
_sort_menu_open = False

# Cached GPU resources so resizing / scrolling / hovering allocates almost nothing per frame.
_shader_cache = {}
_unit_quad_batch = None
_unit_quad_shader = None
_unit_uv_quad_batch = None
_unit_uv_quad_shader = None
_texture_cache = {}
_TEXTURE_CACHE_LIMIT = 256
_win32_api_cache = None

_GWL_STYLE = -16
_GWL_EXSTYLE = -20
_GWLP_HWNDPARENT = -8
_WS_CAPTION = 0x00C00000
_WS_EX_NOACTIVATE = 0x08000000
_HWND_TOP = 0
_HWND_NOTOPMOST = -2
_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_NOZORDER = 0x0004
_SWP_NOACTIVATE = 0x0010
_SWP_FRAMECHANGED = 0x0020
_SW_RESTORE = 9
_MONITOR_DEFAULTTONEAREST = 2


def _clear_texture_cache():
    _texture_cache.clear()


def _clear_gpu_caches():
    global _unit_quad_batch, _unit_quad_shader, _unit_uv_quad_batch, _unit_uv_quad_shader
    _shader_cache.clear()
    _texture_cache.clear()
    _unit_quad_batch = None
    _unit_quad_shader = None
    _unit_uv_quad_batch = None
    _unit_uv_quad_shader = None


def _win32_user32():
    global _win32_api_cache
    if sys.platform != "win32" or getattr(bpy.app, "background", False):
        return None
    if _win32_api_cache is not None:
        return _win32_api_cache
    try:
        import ctypes
        import ctypes.wintypes as wt

        class _MONITORINFO(ctypes.Structure):
            _fields_ = [
                ("cbSize", wt.DWORD),
                ("rcMonitor", wt.RECT),
                ("rcWork", wt.RECT),
                ("dwFlags", wt.DWORD),
            ]

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.IsWindow.argtypes = [wt.HWND]
        user32.IsWindow.restype = wt.BOOL
        user32.IsWindowVisible.argtypes = [wt.HWND]
        user32.IsWindowVisible.restype = wt.BOOL
        user32.IsIconic.argtypes = [wt.HWND]
        user32.IsIconic.restype = wt.BOOL
        user32.GetForegroundWindow.argtypes = []
        user32.GetForegroundWindow.restype = wt.HWND
        user32.GetActiveWindow.argtypes = []
        user32.GetActiveWindow.restype = wt.HWND
        user32.SetActiveWindow.argtypes = [wt.HWND]
        user32.SetActiveWindow.restype = wt.HWND
        user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
        user32.GetWindowThreadProcessId.restype = wt.DWORD
        user32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
        user32.GetWindowRect.restype = wt.BOOL
        user32.GetClientRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
        user32.GetClientRect.restype = wt.BOOL
        user32.SetWindowPos.argtypes = [
            wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint
        ]
        user32.SetWindowPos.restype = wt.BOOL
        user32.SetWindowTextW.argtypes = [wt.HWND, wt.LPCWSTR]
        user32.SetWindowTextW.restype = wt.BOOL
        user32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
        user32.GetWindowTextW.restype = ctypes.c_int
        user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
        user32.ShowWindow.restype = wt.BOOL
        user32.BringWindowToTop.argtypes = [wt.HWND]
        user32.BringWindowToTop.restype = wt.BOOL
        user32.MonitorFromWindow.argtypes = [wt.HWND, wt.DWORD]
        user32.MonitorFromWindow.restype = wt.HMONITOR
        user32.GetMonitorInfoW.argtypes = [wt.HMONITOR, ctypes.POINTER(_MONITORINFO)]
        user32.GetMonitorInfoW.restype = wt.BOOL

        get_long_ptr = getattr(user32, "GetWindowLongPtrW", None) or user32.GetWindowLongW
        set_long_ptr = getattr(user32, "SetWindowLongPtrW", None) or user32.SetWindowLongW
        get_long_ptr.argtypes = [wt.HWND, ctypes.c_int]
        get_long_ptr.restype = ctypes.c_ssize_t
        set_long_ptr.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_ssize_t]
        set_long_ptr.restype = ctypes.c_ssize_t

        _win32_api_cache = (ctypes, wt, user32, _MONITORINFO, get_long_ptr, set_long_ptr)
        return _win32_api_cache
    except Exception:
        return None


def _win32_process_hwnds():
    api = _win32_user32()
    if api is None:
        return []
    ctypes, wt, user32, _mi, get_long_ptr, _set_ptr = api
    pid = os.getpid()
    hwnds = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def _enum(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        proc_id = wt.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(proc_id))
        if proc_id.value == pid:
            style = int(get_long_ptr(hwnd, _GWL_STYLE) or 0)
            if (style & _WS_CAPTION) == _WS_CAPTION:
                hwnds.append(int(hwnd))
        return True

    try:
        user32.EnumWindows(_enum, 0)
    except Exception:
        return []
    return hwnds


def _hwnd_is_valid(hwnd):
    api = _win32_user32()
    if api is None or not hwnd:
        return False
    _ctypes, _wt, user32, _mi, _get_ptr, _set_ptr = api
    try:
        return bool(user32.IsWindow(int(hwnd)))
    except Exception:
        return False


def _win32_window_rect(hwnd):
    api = _win32_user32()
    if api is None or not _hwnd_is_valid(hwnd):
        return None
    ctypes, wt, user32, _mi, _get_ptr, _set_ptr = api
    rect = wt.RECT()
    if not user32.GetWindowRect(int(hwnd), ctypes.byref(rect)):
        return None
    return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))


def _win32_frame_overhead(hwnd):
    api = _win32_user32()
    if api is None or not _hwnd_is_valid(hwnd):
        return (16, 39)
    ctypes, wt, user32, _mi, _get_ptr, _set_ptr = api
    win_rect = wt.RECT()
    client_rect = wt.RECT()
    if not user32.GetWindowRect(int(hwnd), ctypes.byref(win_rect)):
        return (16, 39)
    if not user32.GetClientRect(int(hwnd), ctypes.byref(client_rect)):
        return (16, 39)
    frame_w = max((win_rect.right - win_rect.left) - (client_rect.right - client_rect.left), 0)
    frame_h = max((win_rect.bottom - win_rect.top) - (client_rect.bottom - client_rect.top), 0)
    return (int(frame_w), int(frame_h))


def _win32_work_area(hwnd):
    api = _win32_user32()
    if api is None or not _hwnd_is_valid(hwnd):
        return None
    ctypes, _wt, user32, monitor_info_cls, _get_ptr, _set_ptr = api
    monitor = user32.MonitorFromWindow(int(hwnd), _MONITOR_DEFAULTTONEAREST)
    if not monitor:
        return None
    info = monitor_info_cls()
    info.cbSize = ctypes.sizeof(monitor_info_cls)
    if not user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
        return None
    rc = info.rcWork
    return (int(rc.left), int(rc.top), int(rc.right), int(rc.bottom))


def _compute_picker_window_rect(owner_rect, work_area, ui_scale=1.0, saved_rect=None, frame_overhead=(16, 39)):
    """Compute a compact, screen-clamped (x, y, width, height) for the picker window."""
    scale = max(float(ui_scale or 1.0), 0.5)
    frame_w, frame_h = frame_overhead
    min_w = int(round(MIN_PICKER_WIDTH * scale)) + frame_w
    min_h = int(round(MIN_PICKER_HEIGHT * scale)) + frame_h

    if work_area is not None:
        w_left, w_top, w_right, w_bottom = work_area
    elif owner_rect is not None:
        w_left, w_top, w_right, w_bottom = owner_rect
    else:
        w_left, w_top, w_right, w_bottom = (0, 0, 1920, 1080)

    work_w = max(w_right - w_left, min_w)
    work_h = max(w_bottom - w_top, min_h)

    if saved_rect is not None and len(saved_rect) == 4:
        sx, sy, sw, sh = (int(v) for v in saved_rect)
        if sw >= min_w and sh >= min_h:
            w = min(sw, work_w)
            h = min(sh, work_h)
            x = min(max(sx, w_left), w_right - w)
            y = min(max(sy, w_top), w_bottom - h)
            return (x, y, w, h)

    target_w = int(round(DEFAULT_PICKER_WIDTH * scale)) + frame_w
    target_h = int(round(DEFAULT_PICKER_HEIGHT * scale)) + frame_h

    if owner_rect is not None:
        o_left, o_top, o_right, o_bottom = owner_rect
        owner_w = max(o_right - o_left, min_w)
        owner_h = max(o_bottom - o_top, min_h)
        max_w = max(min_w, int(round(owner_w * 0.36)))
        max_h = max(min_h, int(round(owner_h * 0.74)))
        w = min(target_w, max_w, work_w)
        h = min(target_h, max_h, work_h)
        x = o_left + int(round(20 * scale))
        y = o_top + int(round(105 * scale))
    else:
        w = min(target_w, work_w)
        h = min(target_h, work_h)
        x = w_left + int(round(24 * scale))
        y = w_top + int(round(105 * scale))

    x = min(max(x, w_left), w_right - w)
    y = min(max(y, w_top), w_bottom - h)
    return (int(x), int(y), int(w), int(h))


def _apply_picker_window_title(hwnd):
    api = _win32_user32()
    if api is None or not _hwnd_is_valid(hwnd):
        return False
    ctypes, _wt, user32, _mi, _get_ptr, _set_ptr = api
    try:
        buf = ctypes.create_unicode_buffer(128)
        user32.GetWindowTextW(int(hwnd), buf, 128)
        if buf.value == PICKER_WINDOW_TITLE:
            return True
        return bool(user32.SetWindowTextW(int(hwnd), PICKER_WINDOW_TITLE))
    except Exception:
        return False


def _apply_picker_stay_in_front(hwnd, owner_hwnd, stay_in_front):
    """Toggle soft stay-in-front using Windows window ownership (never system-wide HWND_TOPMOST).

    When pinned above Blender, also sets WS_EX_NOACTIVATE so clicking options or
    expressions inside the picker never steals focus from Blender's main window
    (letting the user click the timeline / 3D viewport in one click without refocusing).
    """
    api = _win32_user32()
    if api is None or not _hwnd_is_valid(hwnd):
        return False
    _ctypes, _wt, user32, _mi, get_long_ptr, set_long_ptr = api
    try:
        exstyle = int(get_long_ptr(int(hwnd), _GWL_EXSTYLE) or 0)
        if stay_in_front and _hwnd_is_valid(owner_hwnd) and int(owner_hwnd) != int(hwnd):
            if int(get_long_ptr(int(hwnd), _GWLP_HWNDPARENT)) != int(owner_hwnd):
                set_long_ptr(int(hwnd), _GWLP_HWNDPARENT, int(owner_hwnd))
            if not (exstyle & _WS_EX_NOACTIVATE):
                set_long_ptr(int(hwnd), _GWL_EXSTYLE, exstyle | _WS_EX_NOACTIVATE)
            user32.SetWindowPos(
                int(hwnd), _HWND_TOP, 0, 0, 0, 0,
                _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOACTIVATE | _SWP_FRAMECHANGED,
            )
            if int(user32.GetActiveWindow() or 0) == int(hwnd):
                user32.SetActiveWindow(int(owner_hwnd))
            return True
        if not stay_in_front:
            if int(get_long_ptr(int(hwnd), _GWLP_HWNDPARENT)) != 0:
                set_long_ptr(int(hwnd), _GWLP_HWNDPARENT, 0)
            if exstyle & _WS_EX_NOACTIVATE:
                set_long_ptr(int(hwnd), _GWL_EXSTYLE, exstyle & ~_WS_EX_NOACTIVATE)
            user32.SetWindowPos(
                int(hwnd), _HWND_NOTOPMOST, 0, 0, 0, 0,
                _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOACTIVATE | _SWP_FRAMECHANGED,
            )
            return True
    except Exception:
        return False
    return False


def _remember_picker_window_rect():
    global _saved_picker_rect
    api = _win32_user32()
    if api is None or not _hwnd_is_valid(_picker_hwnd):
        return
    _ctypes, _wt, user32, _mi, _get_ptr, _set_ptr = api
    try:
        if user32.IsIconic(int(_picker_hwnd)):
            return
    except Exception:
        return
    rect = _win32_window_rect(_picker_hwnd)
    if rect is None:
        return
    left, top, right, bottom = rect
    w = right - left
    h = bottom - top
    if w >= MIN_PICKER_WIDTH and h >= MIN_PICKER_HEIGHT:
        _saved_picker_rect = (left, top, w, h)


def _configure_new_picker_win32(context, before_hwnds, invoking_hwnd):
    global _picker_hwnd, _picker_owner_hwnd
    api = _win32_user32()
    if api is None:
        return
    _ctypes, _wt, user32, _mi, get_long_ptr, _set_ptr = api
    after_hwnds = _win32_process_hwnds()
    new_hwnds = [h for h in after_hwnds if h not in before_hwnds]
    if not new_hwnds:
        return
    fg = int(user32.GetForegroundWindow() or 0)
    hwnd = fg if fg in new_hwnds else new_hwnds[0]
    if not _hwnd_is_valid(hwnd):
        return
    _picker_hwnd = hwnd

    native_owner = 0
    try:
        native_owner = int(get_long_ptr(int(hwnd), _GWLP_HWNDPARENT) or 0)
    except Exception:
        native_owner = 0
    if _hwnd_is_valid(native_owner) and native_owner != hwnd:
        _picker_owner_hwnd = native_owner
    elif _hwnd_is_valid(invoking_hwnd) and invoking_hwnd != hwnd:
        _picker_owner_hwnd = invoking_hwnd

    ui_scale = getattr(getattr(getattr(context, "preferences", None), "system", None), "ui_scale", 1.0) or 1.0
    owner_rect = _win32_window_rect(_picker_owner_hwnd) if _hwnd_is_valid(_picker_owner_hwnd) else None
    work_area = _win32_work_area(_picker_owner_hwnd or hwnd)
    frame_overhead = _win32_frame_overhead(hwnd)
    x, y, w, h = _compute_picker_window_rect(
        owner_rect, work_area, ui_scale=ui_scale,
        saved_rect=_saved_picker_rect, frame_overhead=frame_overhead,
    )
    try:
        user32.SetWindowPos(int(hwnd), 0, x, y, w, h, _SWP_NOZORDER | _SWP_NOACTIVATE)
    except Exception:
        pass
    _apply_picker_window_title(hwnd)
    _apply_picker_stay_in_front(hwnd, _picker_owner_hwnd, _picker_stay_in_front)


def _focus_existing_picker_win32(context):
    api = _win32_user32()
    if api is None or not _hwnd_is_valid(_picker_hwnd):
        return
    _ctypes, _wt, user32, _mi, _get_ptr, _set_ptr = api
    try:
        if user32.IsIconic(int(_picker_hwnd)):
            user32.ShowWindow(int(_picker_hwnd), _SW_RESTORE)
        _apply_picker_window_title(_picker_hwnd)
        if _picker_stay_in_front:
            user32.SetWindowPos(
                int(_picker_hwnd), _HWND_TOP, 0, 0, 0, 0,
                _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOACTIVATE,
            )
        else:
            user32.BringWindowToTop(int(_picker_hwnd))
    except Exception:
        pass


def _is_picker_screen(screen):
    return screen is not None and bool(screen.get(FACE_PICKER_SCREEN_KEY))


def _region_is_open(region):
    if region.type in {"HEADER", "TOOL_HEADER", "FOOTER"}:
        return region.height > 1
    return region.width > 1


def _hide_area_regions(area, window=None, region_types=()):
    window = window or getattr(bpy.context, "window", None)
    screen = getattr(window, "screen", None) if window is not None else None
    closed_any = False
    for region_type in region_types:
        for region in area.regions:
            if region.type != region_type or not _region_is_open(region):
                continue
            closed_any = True
            try:
                override = {"window": window, "area": area, "region": region}
                if screen is not None:
                    override["screen"] = screen
                with bpy.context.temp_override(**override):
                    bpy.ops.screen.region_toggle(region_type=region_type)
            except Exception:
                try:
                    with bpy.context.temp_override(window=window, area=area, region=region):
                        bpy.ops.screen.region_toggle()
                except Exception:
                    pass
            break
    return closed_any


def _set_blend(mode):
    blend_set = getattr(gpu.state, "blend_set", None)
    if blend_set is not None:
        blend_set(mode)


def _ui_shader():
    shader = _shader_cache.get("uniform")
    if shader is not None:
        return shader
    try:
        shader = gpu.shader.from_builtin("UNIFORM_COLOR")
    except Exception:
        shader = gpu.shader.from_builtin("2D_UNIFORM_COLOR")
    _shader_cache["uniform"] = shader
    return shader


def _smooth_shader():
    shader = _shader_cache.get("smooth")
    if shader is not None:
        return shader
    try:
        shader = gpu.shader.from_builtin("SMOOTH_COLOR")
    except Exception:
        shader = gpu.shader.from_builtin("2D_SMOOTH_COLOR")
    _shader_cache["smooth"] = shader
    return shader


def _image_shader():
    shader = _shader_cache.get("image")
    if shader is not None:
        return shader
    try:
        shader = gpu.shader.from_builtin("IMAGE_SCENE_LINEAR_TO_REC709_SRGB")
    except Exception:
        shader = gpu.shader.from_builtin("IMAGE")
    _shader_cache["image"] = shader
    return shader


def _get_image_texture(image):
    if image is None:
        return None
    try:
        key = (image.as_pointer(), int(image.size[0]), int(image.size[1]))
    except Exception:
        return gpu.texture.from_image(image)
    cached = _texture_cache.get(key)
    if cached is not None:
        return cached
    texture = gpu.texture.from_image(image)
    if len(_texture_cache) >= _TEXTURE_CACHE_LIMIT:
        _texture_cache.clear()
    _texture_cache[key] = texture
    return texture


def _draw_rect(x, y, width, height, color):
    global _unit_quad_batch, _unit_quad_shader
    shader = _ui_shader()
    _set_blend("ALPHA")
    shader.bind()
    shader.uniform_float("color", color)
    if _unit_quad_batch is None or _unit_quad_shader is not shader:
        _unit_quad_batch = batch_for_shader(
            shader,
            "TRIS",
            {"pos": ((0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0))},
            indices=((0, 1, 2), (0, 2, 3)),
        )
        _unit_quad_shader = shader
    with gpu.matrix.push_pop():
        gpu.matrix.translate((x, y))
        gpu.matrix.scale((width, height))
        _unit_quad_batch.draw(shader)


def _draw_outline(x, y, width, height, color, thickness=2.0):
    _draw_rect(x, y, width, thickness, color)
    _draw_rect(x, y + height - thickness, width, thickness, color)
    _draw_rect(x, y, thickness, height, color)
    _draw_rect(x + width - thickness, y, thickness, height, color)


def _rgba(color, alpha=None):
    r, g, b = float(color[0]), float(color[1]), float(color[2])
    a = float(color[3]) if len(color) > 3 else 1.0
    if alpha is not None:
        a = float(alpha)
    return (max(0.0, min(1.0, r)), max(0.0, min(1.0, g)), max(0.0, min(1.0, b)), max(0.0, min(1.0, a)))


def _blend_rgba(a, b, factor):
    t = max(0.0, min(1.0, float(factor)))
    inv = 1.0 - t
    return (
        a[0] * inv + b[0] * t,
        a[1] * inv + b[1] * t,
        a[2] * inv + b[2] * t,
        a[3] * inv + b[3] * t,
    )


def _rounded_perimeter(x, y, w, h, radius, corners=(True, True, True, True), segments=6):
    r = max(0.0, min(float(radius), w * 0.5, h * 0.5))
    bl, br, tr, tl = corners
    specs = (
        (x + r, y + r, math.pi, 1.5 * math.pi, bl, (x, y)),
        (x + w - r, y + r, 1.5 * math.pi, 2.0 * math.pi, br, (x + w, y)),
        (x + w - r, y + h - r, 0.0, 0.5 * math.pi, tr, (x + w, y + h)),
        (x + r, y + h - r, 0.5 * math.pi, math.pi, tl, (x, y + h)),
    )
    pts = []
    for cx, cy, a0, a1, is_round, sharp in specs:
        if not is_round or r <= 0.5:
            pts.append(sharp)
            continue
        step = (a1 - a0) / segments
        for i in range(segments + 1):
            ang = a0 + step * i
            pts.append((cx + math.cos(ang) * r, cy + math.sin(ang) * r))
    return pts


class _CanvasBatch:
    """Single-draw-call batched 2D UI geometry builder (rounded rects, borders, icons)."""

    __slots__ = ("_pos", "_col")

    def __init__(self):
        self._pos = []
        self._col = []

    def rect(self, x, y, w, h, color):
        if w <= 0.0 or h <= 0.0:
            return
        p0, p1, p2, p3 = (x, y), (x + w, y), (x + w, y + h), (x, y + h)
        self._pos.extend((p0, p1, p2, p0, p2, p3))
        self._col.extend((color, color, color, color, color, color))

    def vgrad_rect(self, x, y, w, h, bottom_color, top_color):
        if w <= 0.0 or h <= 0.0:
            return
        p0, p1, p2, p3 = (x, y), (x + w, y), (x + w, y + h), (x, y + h)
        self._pos.extend((p0, p1, p2, p0, p2, p3))
        self._col.extend((bottom_color, bottom_color, top_color, bottom_color, top_color, top_color))

    def rounded_rect(self, x, y, w, h, radius, color, corners=(True, True, True, True), segments=6):
        if w <= 0.0 or h <= 0.0:
            return
        pts = _rounded_perimeter(x, y, w, h, radius, corners=corners, segments=segments)
        n = len(pts)
        if n < 3:
            return
        center = (x + w * 0.5, y + h * 0.5)
        pos = self._pos
        col = self._col
        for i in range(n):
            pos.append(center)
            pos.append(pts[i])
            pos.append(pts[(i + 1) % n])
            col.append(color)
            col.append(color)
            col.append(color)

    def rounded_border(self, x, y, w, h, radius, thickness, color, corners=(True, True, True, True), segments=6):
        t = max(float(thickness), 0.5)
        if w <= t * 2.0 or h <= t * 2.0:
            self.rounded_rect(x, y, w, h, radius, color, corners=corners, segments=segments)
            return
        r = max(0.0, min(float(radius), w * 0.5, h * 0.5))
        inner_r = max(r - t, 0.0)
        outer = _rounded_perimeter(x, y, w, h, r, corners=corners, segments=segments)
        # Keep identical vertex count between outer & inner rings for seamless quads.
        bl, br, tr, tl = corners
        specs = (
            (x + t + inner_r, y + t + inner_r, math.pi, 1.5 * math.pi, bl and r > 0.5, (x + t, y + t)),
            (x + w - t - inner_r, y + t + inner_r, 1.5 * math.pi, 2.0 * math.pi, br and r > 0.5, (x + w - t, y + t)),
            (x + w - t - inner_r, y + h - t - inner_r, 0.0, 0.5 * math.pi, tr and r > 0.5, (x + w - t, y + h - t)),
            (x + t + inner_r, y + h - t - inner_r, 0.5 * math.pi, math.pi, tl and r > 0.5, (x + t, y + h - t)),
        )
        inner = []
        for cx, cy, a0, a1, is_round, sharp in specs:
            if not is_round:
                inner.append(sharp)
                continue
            step = (a1 - a0) / segments
            for i in range(segments + 1):
                ang = a0 + step * i
                inner.append((cx + math.cos(ang) * inner_r, cy + math.sin(ang) * inner_r))
        n = len(outer)
        if n != len(inner) or n < 3:
            return
        pos = self._pos
        col = self._col
        for i in range(n):
            j = (i + 1) % n
            o0, o1, i0, i1 = outer[i], outer[j], inner[i], inner[j]
            pos.extend((o0, o1, i1, o0, i1, i0))
            col.extend((color, color, color, color, color, color))

    def rounded_corner_mask(self, x, y, w, h, radius, bg_color, corners=(False, False, True, True), segments=6):
        """Fill outer corner spandrels so rectangular thumbnails get clean rounded corners."""
        r = max(0.0, min(float(radius), w * 0.5, h * 0.5))
        if r <= 0.5:
            return
        bl, br, tr, tl = corners
        specs = (
            (bl, (x, y), x + r, y + r, math.pi, 1.5 * math.pi),
            (br, (x + w, y), x + w - r, y + r, 1.5 * math.pi, 2.0 * math.pi),
            (tr, (x + w, y + h), x + w - r, y + h - r, 0.0, 0.5 * math.pi),
            (tl, (x, y + h), x + r, y + h - r, 0.5 * math.pi, math.pi),
        )
        pos = self._pos
        col = self._col
        for enabled, corner_pt, cx, cy, a0, a1 in specs:
            if not enabled:
                continue
            step = (a1 - a0) / segments
            prev = (cx + math.cos(a0) * r, cy + math.sin(a0) * r)
            for i in range(1, segments + 1):
                ang = a0 + step * i
                curr = (cx + math.cos(ang) * r, cy + math.sin(ang) * r)
                pos.extend((corner_pt, prev, curr))
                col.extend((bg_color, bg_color, bg_color))
                prev = curr

    def line(self, x0, y0, x1, y1, thickness, color):
        dx = x1 - x0
        dy = y1 - y0
        length = math.hypot(dx, dy)
        if length <= 1e-4:
            return
        half = thickness * 0.5
        nx = -dy / length * half
        ny = dx / length * half
        p0 = (x0 + nx, y0 + ny)
        p1 = (x0 - nx, y0 - ny)
        p2 = (x1 - nx, y1 - ny)
        p3 = (x1 + nx, y1 + ny)
        self._pos.extend((p0, p1, p2, p0, p2, p3))
        self._col.extend((color, color, color, color, color, color))

    def circle(self, cx, cy, radius, color, segments=12):
        if radius <= 0.25:
            return
        center = (cx, cy)
        step = 2.0 * math.pi / segments
        prev = (cx + radius, cy)
        pos = self._pos
        col = self._col
        for i in range(1, segments + 1):
            ang = step * i
            curr = (cx + math.cos(ang) * radius, cy + math.sin(ang) * radius)
            pos.extend((center, prev, curr))
            col.extend((color, color, color))
            prev = curr

    def flush(self):
        if not self._pos:
            return
        try:
            shader = _smooth_shader()
        except Exception:
            self._pos.clear()
            self._col.clear()
            return
        _set_blend("ALPHA")
        shader.bind()
        batch = batch_for_shader(shader, "TRIS", {"pos": self._pos, "color": self._col})
        batch.draw(shader)
        self._pos.clear()
        self._col.clear()


def _picker_palette(context):
    theme = context.preferences.themes[0]
    widgets = theme.user_interface
    space_back = _rgba(theme.image_editor.space.back, 1.0)
    dark = (0.06, 0.065, 0.075, 1.0)
    light = (1.0, 1.0, 1.0, 1.0)
    bg = _blend_rgba(space_back, dark, 0.42)
    header_bg = _blend_rgba(space_back, dark, 0.26)
    trough = _blend_rgba(bg, dark, 0.48)
    surface = _blend_rgba(_rgba(widgets.wcol_toggle.inner, 1.0), bg, 0.25)
    surface_hover = _blend_rgba(surface, light, 0.10)
    accent = _rgba(widgets.wcol_toggle.inner_sel, 1.0)
    accent_hover = _blend_rgba(accent, light, 0.14)
    accent_soft = _blend_rgba(surface, accent, 0.30)
    text = _rgba(widgets.wcol_toggle.text, 1.0)
    text_muted = _blend_rgba(text, bg, 0.35)
    text_active = _rgba(widgets.wcol_toggle.text_sel, 1.0)
    return {
        "bg": bg,
        "header_bg": header_bg,
        "trough": trough,
        "surface": surface,
        "surface_hover": surface_hover,
        "card_bg": _blend_rgba(bg, light, 0.055),
        "card_bg_hover": _blend_rgba(bg, light, 0.095),
        "card_footer": _blend_rgba(bg, light, 0.075),
        "card_footer_hover": _blend_rgba(bg, light, 0.12),
        "card_footer_active": _blend_rgba(accent, dark, 0.18),
        "thumb_well": (0.085, 0.09, 0.10, 1.0),
        "accent": accent,
        "accent_hover": accent_hover,
        "accent_soft": accent_soft,
        "border": (1.0, 1.0, 1.0, 0.10),
        "border_hover": (1.0, 1.0, 1.0, 0.28),
        "divider": (1.0, 1.0, 1.0, 0.08),
        "shadow_top": (0.0, 0.0, 0.0, 0.28),
        "shadow_bottom": (0.0, 0.0, 0.0, 0.0),
        "text": text,
        "text_muted": text_muted,
        "text_active": text_active,
        "scroll_track": (1.0, 1.0, 1.0, 0.05),
        "scroll_thumb": (1.0, 1.0, 1.0, 0.22),
        "scroll_thumb_hover": (1.0, 1.0, 1.0, 0.40),
    }


def _fit_label_text(font, text, max_width):
    if not text or max_width <= 4.0:
        return ""
    text_w, _ = blf.dimensions(font, text)
    if text_w <= max_width:
        return text
    ell = "…"
    ell_w, _ = blf.dimensions(font, ell)
    if ell_w >= max_width:
        return ""
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if blf.dimensions(font, text[:mid])[0] + ell_w <= max_width:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo].rstrip() + ell if lo > 0 else ell


def _draw_label(text, x, y, width, height, size, color=(0.9, 0.9, 0.9, 1.0), align="CENTER", ellipsis=True):
    font = 0
    try:
        blf.size(font, size)
    except TypeError:
        blf.size(font, size, 72)
    blf.color(font, *color)
    draw_text = _fit_label_text(font, text, max(width - 4.0, 0.0)) if ellipsis else text
    if not draw_text:
        return
    text_w, _ = blf.dimensions(font, draw_text)
    _, ref_h = blf.dimensions(font, "Ag")
    if align == "LEFT":
        tx = x + 2.0
    elif align == "RIGHT":
        tx = x + max(width - text_w - 2.0, 2.0)
    else:
        tx = x + max((width - text_w) * 0.5, 2.0)
    ty = y + max((height - ref_h) * 0.5 + ref_h * 0.10, 1.0)
    blf.position(font, tx, ty, 0)
    blf.draw(font, draw_text)


def _picker_editor_area(window):
    if window is None or window.screen is None:
        return None
    for area in window.screen.areas:
        if area.type not in {"TOPBAR", "STATUSBAR"}:
            return area
    return None


def _picker_window_region(area):
    if area is None:
        return None
    for region in area.regions:
        if region.type == "WINDOW":
            return region
    return None


def _canvas_armature():
    obj = bpy.data.objects.get(_picker_armature_name)
    if obj is not None and obj.type == "ARMATURE":
        return obj
    return get_armature(bpy.context)


def _hit_at(x, y):
    # Check in reverse order so top-most controls (like header or scrollbar) win cleanly.
    for hit in reversed(_picker_hits):
        if hit["x"] <= x <= hit["x"] + hit["w"] and hit["y"] <= y <= hit["y"] + hit["h"]:
            return hit
    return None


def _hit_key(hit):
    if not hit:
        return None
    return (hit.get("kind"), hit.get("id"))


def _ensure_draw_handler():
    global _draw_handler
    if _draw_handler is not None:
        return
    try:
        _draw_handler = bpy.types.SpaceImageEditor.draw_handler_add(
            _draw_picker_overlay, (), "WINDOW", "POST_PIXEL"
        )
    except Exception:
        _draw_handler = None


def _remove_draw_handler():
    global _draw_handler
    if _draw_handler is None:
        return
    try:
        bpy.types.SpaceImageEditor.draw_handler_remove(_draw_handler, "WINDOW")
    except Exception:
        pass
    _draw_handler = None


def _draw_picker_overlay():
    context = bpy.context
    if not _is_picker_screen(getattr(context, "screen", None)):
        return
    area = getattr(context, "area", None)
    region = getattr(context, "region", None)
    if area is None or area.type != "IMAGE_EDITOR" or region is None or region.type != "WINDOW":
        return
    arma = _canvas_armature()
    picker = get_picker(arma)
    _draw_picker_canvas(context, region, picker)


def _draw_picker_canvas(context, region, picker):
    global _picker_hits, _picker_scroll
    _picker_hits = []
    ui = context.preferences.system.ui_scale or 1.0
    pal = _picker_palette(context)
    width = float(region.width)
    height = float(region.height)

    _draw_rect(0.0, 0.0, width, height, pal["bg"])

    pad = 12.0 * ui
    pad_top = 12.0 * ui
    gap = 7.0 * ui
    font_sm = 11.0 * ui
    font_md = 12.0 * ui
    font_title = 12.5 * ui
    r_sm = 5.0 * ui
    r_md = 7.0 * ui
    r_card = 8.0 * ui

    visible_expressions = expressions_for_mode(picker, picker.active_mode) if picker is not None else []
    count = len(visible_expressions)

    # Pre-calculate header layout to paint one clean elevated header surface behind controls.
    title_h = 26.0 * ui
    tab_h = 28.0 * ui
    opt_h = 22.0 * ui
    util_h = 26.0 * ui
    bone_mode = picker is not None and picker.active_mode == "BONE"
    wrap_options = bone_mode and width < (285.0 * ui)

    opt_rows = 2 if wrap_options else 1
    header_total_h = (
        pad_top
        + title_h + 6.0 * ui
        + tab_h + gap
        + (opt_h * opt_rows + (4.0 * ui if wrap_options else 0.0)) + gap
        + util_h + pad * 0.8
    )
    header_bottom = max(height - header_total_h, 0.0)

    batch = _CanvasBatch()
    deferred_labels = []

    batch.rect(0.0, header_bottom, width, height - header_bottom, pal["header_bg"])
    batch.rect(0.0, header_bottom, width, max(1.0, ui * 1.0), pal["divider"])

    # --- Row 1: Compact Header (Title + Count Badge + Soft Stay-in-Front Toggle) ---
    y = height - pad_top
    row_y = y - title_h
    btn_h = 22.0 * ui
    btn_y = row_y + (title_h - btn_h) * 0.5
    cy = btn_y + btn_h * 0.5

    pin_w = 58.0 * ui if width >= 240.0 * ui else 24.0 * ui
    pin_x = width - pad - pin_w
    pin_hover = _picker_hover_key == ("pin", None)
    if _picker_stay_in_front:
        pin_bg = pal["accent_hover"] if pin_hover else pal["accent_soft"]
        pin_border = pal["accent"]
        dot_col = pal["accent_hover"]
        pin_text_col = pal["text_active"]
    else:
        pin_bg = pal["surface_hover"] if pin_hover else pal["surface"]
        pin_border = pal["border_hover"] if pin_hover else pal["border"]
        dot_col = pal["text_muted"]
        pin_text_col = pal["text_muted"]
    batch.rounded_rect(pin_x, btn_y, pin_w, btn_h, r_sm, pin_bg)
    batch.rounded_border(pin_x, btn_y, pin_w, btn_h, r_sm, 1.0, pin_border)
    dot_r = 3.0 * ui
    if pin_w >= 46.0 * ui:
        batch.circle(pin_x + 9.5 * ui, cy, dot_r, dot_col)
        deferred_labels.append(("Front", pin_x + 15.5 * ui, btn_y, pin_w - 19.0 * ui, btn_h, font_sm, pin_text_col, "CENTER", False))
    else:
        batch.circle(pin_x + pin_w * 0.5, cy, dot_r, dot_col)
    _picker_hits.append({"kind": "pin", "x": pin_x, "y": btn_y, "w": pin_w, "h": btn_h})

    title_right = pin_x - 6.0 * ui
    badge_space = 0.0
    if count > 0 and title_right - pad > 155.0 * ui:
        badge_text = str(count)
        badge_w = max(22.0 * ui, (len(badge_text) * 7.5 + 12.0) * ui)
        badge_h = 18.0 * ui
        badge_x = title_right - badge_w
        badge_y = row_y + (title_h - badge_h) * 0.5
        batch.rounded_rect(badge_x, badge_y, badge_w, badge_h, badge_h * 0.5, pal["trough"])
        deferred_labels.append((badge_text, badge_x, badge_y, badge_w, badge_h, font_sm, pal["text_muted"], "CENTER", False))
        badge_space = badge_w + 6.0 * ui
    title_w = max(title_right - pad - badge_space, 20.0)
    deferred_labels.append((PICKER_WINDOW_TITLE, pad, row_y, title_w, title_h, font_title, pal["text"], "LEFT", True))

    y -= title_h + 6.0 * ui

    # --- Row 2: Segmented Pill Mode Switcher ---
    seg_x = pad
    seg_w = max(width - pad * 2.0, 80.0 * ui)
    seg_y = y - tab_h
    batch.rounded_rect(seg_x, seg_y, seg_w, tab_h, r_md, pal["trough"])
    batch.rounded_border(seg_x, seg_y, seg_w, tab_h, r_md, 1.0, pal["border"])
    inset = 2.5 * ui
    inner_tab_w = max((seg_w - inset * 3.0) * 0.5, 36.0 * ui)
    inner_tab_h = tab_h - inset * 2.0
    vis_x = seg_x + inset
    bone_x = vis_x + inner_tab_w + inset
    tab_y = seg_y + inset
    vis_active = picker is None or picker.active_mode == "VIS"
    bone_active = picker is not None and picker.active_mode == "BONE"

    for kind, tx, label_txt, is_act in (
        ("tab_vis", vis_x, "VIS Mesh", vis_active),
        ("tab_bone", bone_x, "Bone Based", bone_active),
    ):
        hovered = _picker_hover_key == (kind, None)
        if is_act:
            fill = pal["accent_hover"] if hovered else pal["accent"]
            txt_col = pal["text_active"]
            batch.rounded_rect(tx, tab_y, inner_tab_w, inner_tab_h, r_sm, fill)
        elif hovered:
            batch.rounded_rect(tx, tab_y, inner_tab_w, inner_tab_h, r_sm, pal["surface_hover"])
            txt_col = pal["text"]
        else:
            txt_col = pal["text_muted"]
        deferred_labels.append((label_txt, tx, tab_y, inner_tab_w, inner_tab_h, font_md, txt_col, "CENTER", True))
        _picker_hits.append({"kind": kind, "x": tx, "y": tab_y, "w": inner_tab_w, "h": inner_tab_h})
    y -= tab_h + gap

    # --- Row 3: Option Toggle Chips ---
    check = 15.0 * ui
    keyframes = bool(picker.insert_keyframes) if picker is not None else True

    def draw_checkbox(x_pos, y_top, label_txt, enabled, hit_kind, label_w):
        pill_h = opt_h
        pill_y = y_top - pill_h
        pill_w = check + 6.0 * ui + label_w + 6.0 * ui
        hovered = _picker_hover_key == (hit_kind, None)
        if hovered:
            batch.rounded_rect(x_pos - 3.0 * ui, pill_y, pill_w + 3.0 * ui, pill_h, r_sm, pal["surface_hover"])
        box_y = pill_y + (pill_h - check) * 0.5
        box_r = 4.0 * ui
        if enabled:
            batch.rounded_rect(x_pos, box_y, check, check, box_r, pal["accent_hover"] if hovered else pal["accent"])
            stroke_w = max(1.8 * ui, 1.5)
            batch.line(x_pos + 3.4 * ui, box_y + 7.5 * ui, x_pos + 6.5 * ui, box_y + 4.3 * ui, stroke_w, pal["text_active"])
            batch.line(x_pos + 6.0 * ui, box_y + 4.4 * ui, x_pos + 11.8 * ui, box_y + 10.9 * ui, stroke_w, pal["text_active"])
        else:
            batch.rounded_rect(x_pos, box_y, check, check, box_r, pal["trough"])
            batch.rounded_border(x_pos, box_y, check, check, box_r, 1.2, pal["border_hover"] if hovered else pal["border"])
        lbl_col = pal["text"] if (enabled or hovered) else pal["text_muted"]
        deferred_labels.append((label_txt, x_pos + check + 5.0 * ui, pill_y, label_w, pill_h, font_sm, lbl_col, "LEFT", True))
        _picker_hits.append({"kind": hit_kind, "x": x_pos - 3.0 * ui, "y": pill_y, "w": pill_w + 3.0 * ui, "h": pill_h})

    key_label_w = 68.0 * ui
    draw_checkbox(pad, y, "Keyframes", keyframes, "keyframes", key_label_w)
    if bone_mode:
        if wrap_options:
            y -= opt_h + 4.0 * ui
            draw_checkbox(pad, y, "Select Affected Bones", picker.select_affected_bones,
                          "select_affected_bones", max(width - pad * 2.0 - check - 12.0 * ui, 80.0 * ui))
        else:
            sel_x = pad + check + key_label_w + 12.0 * ui
            sel_w = max(width - pad - sel_x - check - 6.0 * ui, 96.0 * ui)
            draw_checkbox(sel_x, y, "Select Affected Bones", picker.select_affected_bones,
                          "select_affected_bones", sel_w)
    y -= opt_h + gap

    # --- Row 4: Unified Toolbar (Sort Dropdown + Columns Stepper) ---
    util_y = y - util_h
    columns = picker.columns if picker is not None else 3
    step_btn_w = 24.0 * ui
    step_num_w = 26.0 * ui
    stepper_w = step_btn_w * 2.0 + step_num_w
    stepper_x = width - pad - stepper_w
    show_cols_label = width >= 270.0 * ui
    cols_label_w = 32.0 * ui if show_cols_label else 0.0
    cols_label_x = stepper_x - cols_label_w - (4.0 * ui if show_cols_label else 0.0)

    batch.rounded_rect(stepper_x, util_y, stepper_w, util_h, r_sm, pal["trough"])
    batch.rounded_border(stepper_x, util_y, stepper_w, util_h, r_sm, 1.0, pal["border"])
    minus_x = stepper_x
    num_x = minus_x + step_btn_w
    plus_x = num_x + step_num_w

    minus_hover = _picker_hover_key == ("columns_minus", None) and columns > 1
    plus_hover = _picker_hover_key == ("columns_plus", None) and columns < 6
    if minus_hover:
        batch.rounded_rect(minus_x + 1.0, util_y + 1.0, step_btn_w - 1.0, util_h - 2.0, r_sm - 1.0,
                           pal["surface_hover"], (True, False, False, True))
    if plus_hover:
        batch.rounded_rect(plus_x, util_y + 1.0, step_btn_w - 1.0, util_h - 2.0, r_sm - 1.0,
                           pal["surface_hover"], (False, True, True, False))
    batch.rect(num_x, util_y + 4.0 * ui, 1.0, util_h - 8.0 * ui, pal["divider"])
    batch.rect(plus_x, util_y + 4.0 * ui, 1.0, util_h - 8.0 * ui, pal["divider"])

    mid_y = util_y + util_h * 0.5
    sym_half = 3.8 * ui
    minus_col = pal["text"] if columns > 1 else _blend_rgba(pal["text_muted"], pal["trough"], 0.45)
    plus_col = pal["text"] if columns < 6 else _blend_rgba(pal["text_muted"], pal["trough"], 0.45)
    mcx = minus_x + step_btn_w * 0.5
    pcx = plus_x + step_btn_w * 0.5
    batch.line(mcx - sym_half, mid_y, mcx + sym_half, mid_y, max(1.4 * ui, 1.2), minus_col)
    batch.line(pcx - sym_half, mid_y, pcx + sym_half, mid_y, max(1.4 * ui, 1.2), plus_col)
    batch.line(pcx, mid_y - sym_half, pcx, mid_y + sym_half, max(1.4 * ui, 1.2), plus_col)

    if show_cols_label:
        deferred_labels.append(("Cols", cols_label_x, util_y, cols_label_w, util_h, font_sm, pal["text_muted"], "RIGHT", False))
    deferred_labels.append((str(columns), num_x, util_y, step_num_w, util_h, font_sm, pal["text"], "CENTER", False))
    _picker_hits.append({"kind": "columns_minus", "x": minus_x, "y": util_y, "w": step_btn_w, "h": util_h})
    _picker_hits.append({"kind": "columns_plus", "x": plus_x, "y": util_y, "w": step_btn_w, "h": util_h})

    sort_right = (cols_label_x if show_cols_label else stepper_x) - 8.0 * ui
    sort_w = max(sort_right - pad, 1.0)
    sort_hover = _picker_hover_key == ("organize_by", None)
    sort_labels = {"MOVE": "Move", "ALPHABETICAL": "Alphabetical", "SIDE": "Side"}
    sort_value = sort_labels.get(picker.organize_by, "Move") if picker is not None else "Move"
    sort_text = f"Sort: {sort_value}" if sort_w >= 115.0 * ui else sort_value
    batch.rounded_rect(pad, util_y, sort_w, util_h, r_sm, pal["surface_hover"] if sort_hover else pal["surface"])
    batch.rounded_border(pad, util_y, sort_w, util_h, r_sm, 1.0, pal["border_hover"] if sort_hover else pal["border"])
    chev_x = pad + sort_w - 13.0 * ui
    chev_w = 3.5 * ui
    chev_h = 2.2 * ui
    chev_col = pal["text"] if (sort_hover or _sort_menu_open) else pal["text_muted"]
    if _sort_menu_open:
        batch.line(chev_x - chev_w, mid_y - chev_h, chev_x, mid_y + chev_h, max(1.3 * ui, 1.1), chev_col)
        batch.line(chev_x, mid_y + chev_h, chev_x + chev_w, mid_y - chev_h, max(1.3 * ui, 1.1), chev_col)
    else:
        batch.line(chev_x - chev_w, mid_y + chev_h, chev_x, mid_y - chev_h, max(1.3 * ui, 1.1), chev_col)
        batch.line(chev_x, mid_y - chev_h, chev_x + chev_w, mid_y + chev_h, max(1.3 * ui, 1.1), chev_col)
    deferred_labels.append((sort_text, pad + 7.0 * ui, util_y, max(sort_w - 24.0 * ui, 12.0), util_h, font_sm, pal["text"], "LEFT", True))
    _picker_hits.append({"kind": "organize_by", "x": pad, "y": util_y, "w": sort_w, "h": util_h})

    batch.flush()
    for lbl in deferred_labels:
        _draw_label(*lbl)

    def draw_sort_menu():
        if not _sort_menu_open or picker is None:
            return
        menu_items = (
            ("MOVE", "Move"),
            ("ALPHABETICAL", "Alphabetical"),
            ("SIDE", "Side"),
        )
        menu_pad = 4.0 * ui
        item_h = 24.0 * ui
        menu_w = min(max(sort_w, 132.0 * ui), max(width - pad * 2.0, 80.0 * ui))
        menu_h = len(menu_items) * item_h + menu_pad * 2.0
        menu_x = pad
        menu_top = util_y - 3.0 * ui
        menu_y = max(menu_top - menu_h, pad)
        menu_batch = _CanvasBatch()
        menu_labels = []
        menu_batch.rounded_rect(menu_x + 2.0 * ui, menu_y - 3.0 * ui, menu_w, menu_h, r_md, (0.0, 0.0, 0.0, 0.35))
        menu_batch.rounded_rect(menu_x, menu_y, menu_w, menu_h, r_md, pal["header_bg"])
        menu_batch.rounded_border(menu_x, menu_y, menu_w, menu_h, r_md, 1.0, pal["border_hover"])
        for idx, (val, lbl_text) in enumerate(menu_items):
            iy = menu_y + menu_h - menu_pad - (idx + 1) * item_h
            ix = menu_x + menu_pad
            iw = menu_w - menu_pad * 2.0
            is_sel = picker.organize_by == val
            is_hov = _picker_hover_key == ("organize_option", val)
            if is_sel:
                menu_batch.rounded_rect(ix, iy, iw, item_h, r_sm, pal["accent_hover"] if is_hov else pal["accent_soft"])
                menu_batch.circle(ix + 10.0 * ui, iy + item_h * 0.5, 2.8 * ui, pal["accent_hover"])
                t_col = pal["text_active"]
            elif is_hov:
                menu_batch.rounded_rect(ix, iy, iw, item_h, r_sm, pal["surface_hover"])
                t_col = pal["text"]
            else:
                t_col = pal["text_muted"]
            menu_labels.append((lbl_text, ix + 18.0 * ui, iy, max(iw - 22.0 * ui, 20.0), item_h, font_sm, t_col, "LEFT", True))
            _picker_hits.append({"kind": "organize_option", "id": val, "x": ix, "y": iy, "w": iw, "h": item_h})
        menu_batch.flush()
        for lbl in menu_labels:
            _draw_label(*lbl)

    clip_top = header_bottom
    clip_bottom = pad
    if picker is None:
        _draw_label("Select an imported armature", pad, clip_bottom + (clip_top - clip_bottom) * 0.5,
                    width - pad * 2.0, 24.0 * ui, font_md, pal["text_muted"], "CENTER", True)
        _set_blend("NONE")
        return
    if not visible_expressions:
        empty_text = (
            "No VIS expressions yet — use Setup in the Ultimate tab."
            if picker.active_mode == "VIS"
            else "No bone expressions yet — use Setup in the Ultimate tab."
        )
        _draw_label(empty_text, pad, clip_bottom + (clip_top - clip_bottom) * 0.5,
                    width - pad * 2.0, 24.0 * ui, font_sm, pal["text_muted"], "CENTER", True)
        draw_sort_menu()
        _set_blend("NONE")
        return

    cols = max(int(picker.columns), 1)
    name_h = 24.0 * ui
    grid_pad_top = 8.0 * ui
    visible_h = max(clip_top - clip_bottom - grid_pad_top, 1.0)
    full_inner_w = max(width - pad * 2.0, 1.0)

    def _grid_metrics(avail_w):
        cw = max((avail_w - gap * (cols - 1)) / cols, 24.0 * ui)
        ch = cw + name_h
        rows = math.ceil(count / cols)
        total_h = rows * ch + max(rows - 1, 0) * gap
        return cw, ch, total_h

    cell_w, cell_h, content_h = _grid_metrics(full_inner_w)
    needs_scroll = content_h > visible_h + 1.0
    scroll_gutter = 12.0 * ui if needs_scroll else 0.0
    inner_w = max(full_inner_w - scroll_gutter, 1.0)
    if needs_scroll:
        cell_w, cell_h, content_h = _grid_metrics(inner_w)

    img_h = cell_w
    max_scroll = max(content_h - visible_h, 0.0)
    _picker_scroll = min(max(_picker_scroll, 0.0), max_scroll)
    content_top = clip_top - grid_pad_top + _picker_scroll

    visible_cards = []
    for index, expr in enumerate(visible_expressions):
        row, col = divmod(index, cols)
        cell_x = pad + col * (cell_w + gap)
        cell_top = content_top - row * (cell_h + gap)
        cell_y = cell_top - cell_h
        if cell_top < clip_bottom or cell_y > clip_top:
            continue
        visible_cards.append((expr, cell_x, cell_y, cell_top))

    previous_scissor = gpu.state.scissor_get()
    scissor_h = max(int(clip_top) - int(clip_bottom), 0)
    gpu.state.scissor_test_set(True)
    gpu.state.scissor_set(int(pad), int(clip_bottom), int(full_inner_w), scissor_h)
    try:
        # Pass 1: Card base surfaces & thumbnail studio wells (1 batched draw call).
        base_batch = _CanvasBatch()
        for expr, cell_x, cell_y, _cell_top in visible_cards:
            is_hover = _picker_hover == expr.expression_id
            base_batch.rounded_rect(cell_x, cell_y, cell_w, cell_h, r_card,
                                    pal["card_bg_hover"] if is_hover else pal["card_bg"])
            base_batch.rounded_rect(cell_x, cell_y + name_h, cell_w, img_h, r_card,
                                    pal["thumb_well"], (False, False, True, True))
        base_batch.flush()

        # Pass 2: Expression thumbnails (cached GPUTexture + cached unit-quad batch).
        for expr, cell_x, cell_y, _cell_top in visible_cards:
            image = expr.image
            if image is None:
                continue
            img_y = cell_y + name_h
            try:
                texture = _get_image_texture(image)
                if texture is not None:
                    _draw_texture_2d_compat(texture, (cell_x, img_y), cell_w, img_h)
            except Exception:
                _clear_texture_cache()
                try:
                    texture = gpu.texture.from_image(image)
                    _draw_texture_2d_compat(texture, (cell_x, img_y), cell_w, img_h)
                except Exception:
                    pass

        # Pass 3: Rounded top-corner masks, footer strips, borders, active rings, and scroll fade (1 draw call).
        chrome_batch = _CanvasBatch()
        card_labels = []
        for expr, cell_x, cell_y, cell_top in visible_cards:
            is_active = expr.expression_id == picker.active_expression_id
            is_hover = _picker_hover == expr.expression_id
            name_y = cell_y
            img_y = name_y + name_h

            # Smooth rounded top corners over rectangular thumbnail texture.
            chrome_batch.rounded_corner_mask(cell_x, img_y, cell_w, img_h, r_card, pal["bg"], (False, False, True, True))

            if is_active:
                footer_col = pal["card_footer_active"]
                label_col = pal["text_active"]
            elif is_hover:
                footer_col = pal["card_footer_hover"]
                label_col = pal["text"]
            else:
                footer_col = pal["card_footer"]
                label_col = pal["text"]

            chrome_batch.rounded_rect(cell_x, name_y, cell_w, name_h, r_card, footer_col, (True, True, False, False))
            chrome_batch.rect(cell_x, img_y, cell_w, 1.0, pal["divider"])

            if is_active:
                chrome_batch.rounded_border(cell_x, cell_y, cell_w, cell_h, r_card, max(2.0 * ui, 1.8), pal["accent"])
            elif is_hover:
                chrome_batch.rounded_border(cell_x, cell_y, cell_w, cell_h, r_card, max(1.2 * ui, 1.0), pal["border_hover"])
            else:
                chrome_batch.rounded_border(cell_x, cell_y, cell_w, cell_h, r_card, 1.0, pal["border"])

            card_labels.append((expr.name, cell_x + 4.0 * ui, name_y, max(cell_w - 8.0 * ui, 8.0), name_h,
                                font_sm, label_col, "CENTER", True))
            hit_y0 = max(cell_y, clip_bottom)
            hit_y1 = min(cell_top, clip_top)
            if hit_y1 > hit_y0:
                _picker_hits.append(
                    {
                        "kind": "expression",
                        "id": expr.expression_id,
                        "x": cell_x,
                        "y": hit_y0,
                        "w": cell_w,
                        "h": hit_y1 - hit_y0,
                    }
                )

        # Subtle top scroll shadow under sticky header when scrolled.
        if _picker_scroll > 1.0:
            fade_h = min(10.0 * ui, scissor_h)
            chrome_batch.vgrad_rect(pad, clip_top - fade_h, full_inner_w, fade_h,
                                    pal["shadow_bottom"], pal["shadow_top"])

        # Sleek rounded scrollbar when content overflows.
        if needs_scroll and max_scroll > 0.0:
            sb_w = 5.0 * ui
            sb_x = pad + full_inner_w - sb_w - 1.0 * ui
            track_y = clip_bottom + 2.0 * ui
            track_h = max(clip_top - grid_pad_top - track_y, 20.0 * ui)
            thumb_ratio = min(max(visible_h / max(content_h, 1.0), 0.12), 1.0)
            thumb_h = max(track_h * thumb_ratio, 26.0 * ui)
            travel = max(track_h - thumb_h, 1.0)
            scroll_frac = _picker_scroll / max_scroll
            thumb_y = track_y + travel * (1.0 - scroll_frac)
            sb_active = _scrollbar_drag is not None or _picker_hover_key == ("scrollbar", None)
            chrome_batch.rounded_rect(sb_x, track_y, sb_w, track_h, sb_w * 0.5, pal["scroll_track"])
            chrome_batch.rounded_rect(
                sb_x, thumb_y, sb_w, thumb_h, sb_w * 0.5,
                pal["scroll_thumb_hover"] if sb_active else pal["scroll_thumb"],
            )
            _picker_hits.append({
                "kind": "scrollbar",
                "x": sb_x - 4.0 * ui,
                "y": track_y,
                "w": sb_w + 8.0 * ui,
                "h": track_h,
                "track_y": track_y,
                "track_h": track_h,
                "thumb_y": thumb_y,
                "thumb_h": thumb_h,
                "max_scroll": max_scroll,
            })

        chrome_batch.flush()
        for lbl in card_labels:
            _draw_label(*lbl)
    finally:
        gpu.state.scissor_set(*previous_scissor)
        gpu.state.scissor_test_set(False)

    draw_sort_menu()
    _set_blend("NONE")


def _apply_picker_hit(context, hit):
    global _picker_scroll, _picker_stay_in_front, _sort_menu_open
    kind = hit.get("kind")
    if kind != "organize_by" and kind != "organize_option":
        _sort_menu_open = False
    if kind == "pin":
        _picker_stay_in_front = not _picker_stay_in_front
        _apply_picker_stay_in_front(_picker_hwnd, _picker_owner_hwnd, _picker_stay_in_front)
        return True

    arma = _canvas_armature()
    picker = get_picker(arma)
    if picker is None:
        return False
    if kind == "keyframes":
        picker.insert_keyframes = not picker.insert_keyframes
        return True
    if kind == "select_affected_bones":
        picker.select_affected_bones = not picker.select_affected_bones
        return True
    if kind == "organize_by":
        _sort_menu_open = not _sort_menu_open
        return True
    if kind == "organize_option":
        val = hit.get("id")
        if val in {"MOVE", "ALPHABETICAL", "SIDE"}:
            picker.organize_by = val
            _picker_scroll = 0.0
        _sort_menu_open = False
        return True
    if kind == "columns_minus":
        picker.columns = max(picker.columns - 1, 1)
        return True
    if kind == "columns_plus":
        picker.columns = min(picker.columns + 1, 6)
        return True
    if kind == "tab_vis":
        if picker.updating_expression_id:
            return False
        picker.active_mode = "VIS"
        _picker_scroll = 0.0
        return True
    if kind == "tab_bone":
        if picker.updating_expression_id:
            return False
        picker.active_mode = "BONE"
        _picker_scroll = 0.0
        return True
    if kind == "expression":
        if picker.updating_expression_id:
            return False
        expression = find_expression(picker, hit.get("id"))
        if expression is None:
            return False
        apply_expression(context, arma, expression, picker.insert_keyframes)
        return True
    return False


def _start_picker_canvas(context, window, force=False):
    global _canvas_modal_running, _canvas_generation
    _ensure_draw_handler()
    if _canvas_modal_running and not force:
        return
    area = _picker_editor_area(window)
    region = _picker_window_region(area)
    if area is None or region is None:
        return
    _canvas_generation += 1
    try:
        with context.temp_override(window=window, area=area, region=region):
            bpy.ops.sub.face_picker_canvas("INVOKE_DEFAULT")
        _canvas_modal_running = True
    except Exception:
        try:
            bpy.ops.sub.face_picker_canvas("INVOKE_DEFAULT")
            _canvas_modal_running = True
        except Exception:
            pass


def _configure_picker_area(area, window=None):
    changed = False
    if area.type != "IMAGE_EDITOR":
        area.type = "IMAGE_EDITOR"
        changed = True
    space = area.spaces.active
    if space.image is not None:
        space.image = None
        changed = True
    for name in ("show_region_header", "show_region_tool_header", "show_region_ui",
                 "show_region_toolbar", "show_region_hud", "show_region_footer"):
        if hasattr(space, name) and getattr(space, name):
            setattr(space, name, False)
            changed = True
    if _hide_area_regions(area, window,
                          ("HEADER", "TOOL_HEADER", "TOOLS", "UI", "HUD", "FOOTER", "NAVIGATION_BAR")):
        changed = True
    if _hwnd_is_valid(_picker_hwnd):
        _apply_picker_window_title(_picker_hwnd)
    area.tag_redraw()
    return changed


_configure_retries_left = 0


def _schedule_picker_configure():
    global _configure_retries_left
    _configure_retries_left = 4
    try:
        if bpy.app.timers.is_registered(_deferred_configure_picker_window):
            return
        bpy.app.timers.register(_deferred_configure_picker_window, first_interval=0.02)
    except Exception:
        pass


def _deferred_configure_picker_window():
    global _configure_retries_left
    try:
        context = bpy.context
        window = find_face_picker_window(context)
        if window is None:
            _configure_retries_left = 0
            return None
        changed = False
        for area in window.screen.areas:
            if area.type not in {"TOPBAR", "STATUSBAR"}:
                if _configure_picker_area(area, window):
                    changed = True
        _start_picker_canvas(context, window)
        if not changed and _configure_retries_left <= 3:
            _configure_retries_left = 0
            return None
    except Exception:
        pass
    _configure_retries_left -= 1
    if _configure_retries_left > 0:
        return 0.06
    return None


def _new_window_after(before_ptrs, wm):
    for window in wm.windows:
        if window.as_pointer() not in before_ptrs:
            return window
    return None


def open_face_picker_window(context):
    global _picker_armature_name
    arma = get_armature(context)
    if arma is not None:
        _picker_armature_name = arma.name

    existing = find_face_picker_window(context)
    if existing is not None:
        for candidate in existing.screen.areas:
            if candidate.type not in {"TOPBAR", "STATUSBAR"}:
                _configure_picker_area(candidate, existing)
                break
        _focus_existing_picker_win32(context)
        _start_picker_canvas(context, existing, force=True)
        return existing, False

    wm = context.window_manager
    api = _win32_user32()
    invoking_hwnd = int(api[2].GetForegroundWindow() or 0) if api is not None else 0
    before_hwnds = set(_win32_process_hwnds()) if api is not None else set()
    before = {window.as_pointer() for window in wm.windows}
    # Blender creates and tracks a child of the invoking window. Its native
    # backend handles ownership and close/minimize behavior for that window.
    try:
        bpy.ops.wm.window_new()
    except RuntimeError:
        return None, False
    new_window = _new_window_after(before, wm)
    if new_window is None:
        return None, False
    new_window.screen[FACE_PICKER_SCREEN_KEY] = True

    _configure_new_picker_win32(context, before_hwnds, invoking_hwnd)

    for candidate in new_window.screen.areas:
        if candidate.type not in {"TOPBAR", "STATUSBAR"}:
            _configure_picker_area(candidate, new_window)
            break

    _schedule_picker_configure()

    _start_picker_canvas(context, new_window, force=True)
    return new_window, True


class SUB_PG_face_picker_track(PropertyGroup):
    name: StringProperty(name="Track", default="")


class SUB_PG_face_picker_track_choice(PropertyGroup):
    name: StringProperty(name="Track", default="")
    selected: BoolProperty(name="Assign", default=False)


class SUB_PG_face_picker_bone_choice(PropertyGroup):
    name: StringProperty(name="Bone", default="")
    selected: BoolProperty(name="Assign", default=False)


class SUB_PG_face_picker_expression(PropertyGroup):
    expression_id: StringProperty(name="ID", default="")
    name: StringProperty(name="Name", default="")
    image_path: StringProperty(name="Image Path", default="")
    image: PointerProperty(name="Thumbnail", type=bpy.types.Image)
    mode: StringProperty(name="Mode", default=EXPRESSION_MODE_VIS)
    bone_pose_json: StringProperty(name="Bone Pose JSON", default="{}")
    tracks: CollectionProperty(type=SUB_PG_face_picker_track)


class SUB_PG_face_picker_data(PropertyGroup):
    expressions: CollectionProperty(type=SUB_PG_face_picker_expression)
    active_expression_index: IntProperty(
        name="Active Expression",
        default=0,
        update=_on_active_expression_index_update,
    )
    active_expression_id: StringProperty(name="Active Expression ID", default="")
    active_mode: EnumProperty(
        name="Expression Type",
        description="Switch between VIS mesh and bone-based expression setup",
        items=(
            ("VIS", "VIS Mesh", "Visibility mesh expressions"),
            ("BONE", "Bone Based", "Bone animation expressions"),
        ),
        default="VIS",
    )
    source_folder: StringProperty(name="Model Folder", default="", subtype="DIR_PATH")
    camera: PointerProperty(name="Face Camera", type=bpy.types.Object)
    camera_size: IntProperty(
        name="Thumbnail Size",
        description="Square capture resolution in pixels",
        default=DEFAULT_CAMERA_SIZE,
        min=64,
        max=2048,
    )
    backup_resolution_x: IntProperty(default=0)
    backup_resolution_y: IntProperty(default=0)
    backup_resolution_stored: BoolProperty(default=False)
    updating_armature: PointerProperty(type=bpy.types.Object, options={"HIDDEN", "SKIP_SAVE"})
    updating_expression_id: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    updating_mode: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    update_restore: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    update_thumbnail: BoolProperty(name="Update Thumbnail", default=False, options={"SKIP_SAVE"})
    new_expression_name: StringProperty(name="Expression Name", default="")
    track_choices: CollectionProperty(type=SUB_PG_face_picker_track_choice)
    track_choices_index: IntProperty(name="Track Choice Index", default=0)
    bone_choices: CollectionProperty(type=SUB_PG_face_picker_bone_choice)
    bone_choices_index: IntProperty(name="Bone Choice Index", default=0)
    insert_keyframes: BoolProperty(
        name="Insert Keyframes",
        description="Insert keyframes when applying an expression. Also happens when Auto Key is enabled",
        default=True,
    )
    select_affected_bones: BoolProperty(
        name="Select Affected Bones",
        description="Select only the bones affected when applying a bone-based pose",
        default=False,
    )
    organize_by: EnumProperty(
        name="Organize by",
        items=(
            ("MOVE", "Move", "Keep matching names together, ignoring a trailing L or R"),
            ("ALPHABETICAL", "Alphabetical", "Sort by the full expression name"),
            ("SIDE", "Side", "Group left expressions together and right expressions together"),
        ),
        default="MOVE",
        update=_update_expression_order,
    )
    columns: IntProperty(name="Columns", default=3, min=1, max=6)
    setup_expanded: BoolProperty(name="Setup Expanded", default=True)


class SUB_UL_face_picker_track_choices(UIList):
    def draw_item(self, _context, layout, _data, item, _icon, _active_data, _active_propname, _index):
        if self.layout_type in {"DEFAULT", "COMPACT"}:
            row = layout.row(align=True)
            row.prop(item, "selected", text="")
            row.label(text=item.name, icon="HIDE_OFF")
        elif self.layout_type == "GRID":
            layout.alignment = "CENTER"
            layout.prop(item, "selected", text="")


class SUB_UL_face_picker_bone_choices(UIList):
    def draw_item(self, _context, layout, _data, item, _icon, _active_data, _active_propname, _index):
        if self.layout_type in {"DEFAULT", "COMPACT"}:
            row = layout.row(align=True)
            row.prop(item, "selected", text="")
            row.label(text=item.name, icon="BONE_DATA")
        elif self.layout_type == "GRID":
            layout.alignment = "CENTER"
            layout.prop(item, "selected", text="")


class SUB_UL_face_picker_expressions(UIList):
    def filter_items(self, _context, data, propname):
        items = getattr(data, propname)
        target = picker_mode_to_expression_mode(getattr(data, "active_mode", "VIS"))
        filter_flags = []
        for item in items:
            if expression_mode(item) == target:
                filter_flags.append(self.bitflag_filter_item)
            else:
                filter_flags.append(0)
        return filter_flags, []

    def draw_item(self, _context, layout, _data, item, _icon, _active_data, _active_propname, _index):
        icon_id = preview_icon(item.image)
        count = len(item.tracks) if expression_mode(item) == EXPRESSION_MODE_VIS else bone_count_for_expression(item)
        if self.layout_type in {"DEFAULT", "COMPACT"}:
            if icon_id:
                layout.label(text=item.name, icon_value=icon_id)
            else:
                layout.label(text=item.name, icon="IMAGE_DATA")
            layout.label(text=str(count))
        elif self.layout_type == "GRID":
            layout.alignment = "CENTER"
            col = layout.column(align=True)
            if icon_id:
                col.template_icon(icon_value=icon_id, scale=6.5)
            col.label(text=item.name, translate=False)


class SUB_OP_face_picker_apply(Operator):
    bl_idname = "sub.face_picker_apply"
    bl_label = "Apply Expression"
    bl_description = (
        "Enable this expression's vis tracks. Tracks that share a face-part "
        "word like Mouth or Eye are swapped; other parts stay as they are"
    )
    bl_options = {"REGISTER", "UNDO"}

    expression_id: StringProperty()

    @classmethod
    def poll(cls, context):
        picker = get_picker(get_armature(context))
        return picker is not None and not picker.updating_expression_id

    def execute(self, context):
        arma = get_armature(context)
        picker = get_picker(arma)
        if picker is None:
            self.report({"ERROR"}, "No face picker data on the armature")
            return {"CANCELLED"}
        expression = find_expression(picker, self.expression_id)
        if expression is None:
            self.report({"ERROR"}, "Expression was not found")
            return {"CANCELLED"}
        _changed, missing = apply_expression(context, arma, expression, picker.insert_keyframes)
        if missing:
            if expression_mode(expression) == EXPRESSION_MODE_BONE:
                self.report({"WARNING"}, f"Missing bones: {', '.join(missing)}")
            else:
                self.report({"WARNING"}, f"Missing vis tracks: {', '.join(missing)}")
        else:
            self.report({"INFO"}, f"Applied {expression.name}")
        return {"FINISHED"}


class SUB_OP_face_picker_organize(Operator):
    bl_idname = "sub.face_picker_organize"
    bl_label = "Organize by"
    bl_description = "Choose how expression thumbnails are grouped"
    bl_options = {"INTERNAL"}

    def invoke(self, context, event):
        return context.window_manager.invoke_popup(self, width=180)

    def draw(self, context):
        picker = get_picker(get_armature(context))
        if picker is not None:
            self.layout.prop(picker, "organize_by", expand=True)

    def execute(self, context):
        return {"FINISHED"}


class SUB_OP_face_picker_canvas(Operator):
    bl_description = 'Open the interactive face picker to select and arrange expression thumbnails'
    bl_idname = "sub.face_picker_canvas"
    bl_label = "Face Picker Canvas"
    bl_options = {"INTERNAL"}

    def _stop(self, context):
        global _canvas_modal_running, _picker_hover, _picker_hover_key, _scrollbar_drag
        global _picker_hwnd, _sort_menu_open
        timer = getattr(self, "_timer", None)
        if timer is not None:
            try:
                context.window_manager.event_timer_remove(timer)
            except Exception:
                pass
            self._timer = None
        if getattr(self, "_generation", None) == _canvas_generation:
            _canvas_modal_running = False
            _picker_hover = None
            _picker_hover_key = None
            _scrollbar_drag = None
            _sort_menu_open = False
            if find_face_picker_window(context) is None:
                _picker_hwnd = 0
        return {"CANCELLED"}

    def invoke(self, context, _event):
        global _canvas_modal_running
        self._generation = _canvas_generation
        window = find_face_picker_window(context) or context.window
        self._window_ptr = window.as_pointer() if window is not None else 0
        host = context.window_manager.windows[0] if context.window_manager.windows else context.window
        try:
            self._timer = context.window_manager.event_timer_add(0.5, window=host)
        except Exception:
            self._timer = None
        _canvas_modal_running = True
        context.window_manager.modal_handler_add(self)
        return {"RUNNING_MODAL"}

    def modal(self, context, event):
        global _picker_hover, _picker_hover_key, _picker_scroll, _scrollbar_drag, _sort_menu_open
        if getattr(self, "_generation", None) != _canvas_generation:
            return self._stop(context)
        window = find_face_picker_window(context)
        if window is None:
            return self._stop(context)
        if event.type == "TIMER":
            _remember_picker_window_rect()
            if _hwnd_is_valid(_picker_hwnd):
                _apply_picker_window_title(_picker_hwnd)
            return {"PASS_THROUGH"}
        current = getattr(context, "window", None)
        if current is None or current.as_pointer() != window.as_pointer():
            needs_redraw = False
            if _scrollbar_drag is not None and event.type == "LEFTMOUSE" and event.value == "RELEASE":
                _scrollbar_drag = None
                needs_redraw = True
            if _sort_menu_open and event.type == "LEFTMOUSE" and event.value == "PRESS":
                _sort_menu_open = False
                needs_redraw = True
            if _picker_hover_key is not None or _picker_hover is not None:
                _picker_hover = None
                _picker_hover_key = None
                needs_redraw = True
            if needs_redraw:
                area = _picker_editor_area(window)
                if area is not None:
                    area.tag_redraw()
            return {"PASS_THROUGH"}
        area = _picker_editor_area(window)
        region = _picker_window_region(area)
        if area is None or region is None:
            return {"PASS_THROUGH"}
        mouse_x = event.mouse_x - region.x
        mouse_y = event.mouse_y - region.y
        inside = 0 <= mouse_x < region.width and 0 <= mouse_y < region.height

        if _scrollbar_drag is not None:
            if event.type == "LEFTMOUSE" and event.value == "RELEASE":
                _scrollbar_drag = None
                area.tag_redraw()
                return {"RUNNING_MODAL"}
            if event.type == "MOUSEMOVE":
                start_y, start_scroll, travel, max_scroll = _scrollbar_drag
                delta = start_y - mouse_y
                _picker_scroll = min(max(start_scroll + (delta / max(travel, 1.0)) * max_scroll, 0.0), max_scroll)
                area.tag_redraw()
                return {"RUNNING_MODAL"}
            return {"RUNNING_MODAL"}

        if event.type == "ESC" and event.value == "PRESS" and _sort_menu_open:
            _sort_menu_open = False
            area.tag_redraw()
            return {"RUNNING_MODAL"}

        if event.type == "MOUSEMOVE":
            hit = _hit_at(mouse_x, mouse_y) if inside else None
            hover_key = _hit_key(hit)
            hover_expr = hit.get("id") if hit and hit.get("kind") == "expression" else None
            if hover_key != _picker_hover_key or hover_expr != _picker_hover:
                _picker_hover_key = hover_key
                _picker_hover = hover_expr
                area.tag_redraw()
            return {"PASS_THROUGH"}
        if event.type == "LEFTMOUSE" and event.value == "PRESS" and inside:
            hit = _hit_at(mouse_x, mouse_y)
            if hit and hit.get("kind") == "scrollbar":
                _sort_menu_open = False
                track_y = hit["track_y"]
                track_h = hit["track_h"]
                thumb_y = hit["thumb_y"]
                thumb_h = hit["thumb_h"]
                max_scroll = hit["max_scroll"]
                travel = max(track_h - thumb_h, 1.0)
                if not (thumb_y <= mouse_y <= thumb_y + thumb_h):
                    frac = 1.0 - ((mouse_y - track_y - thumb_h * 0.5) / travel)
                    _picker_scroll = min(max(frac * max_scroll, 0.0), max_scroll)
                _scrollbar_drag = (mouse_y, _picker_scroll, travel, max_scroll)
                area.tag_redraw()
                return {"RUNNING_MODAL"}
            if hit and _apply_picker_hit(context, hit):
                area.tag_redraw()
                return {"RUNNING_MODAL"}
            if _sort_menu_open:
                _sort_menu_open = False
                area.tag_redraw()
                return {"RUNNING_MODAL"}
        if event.type in {"WHEELUPMOUSE", "WHEELDOWNMOUSE"} and inside:
            step = 56.0 * (context.preferences.system.ui_scale or 1.0)
            if event.type == "WHEELUPMOUSE":
                _picker_scroll = max(_picker_scroll - step, 0.0)
            else:
                _picker_scroll += step
            area.tag_redraw()
            return {"RUNNING_MODAL"}
        return {"PASS_THROUGH"}


class SUB_OP_face_picker_popup(Operator):
    bl_idname = "sub.face_picker_popup"
    bl_label = "Easy Facial Animation"
    bl_description = "Open the expression picker in a separate window"

    @classmethod
    def poll(cls, context):
        return get_armature(context) is not None

    def execute(self, context):
        arma = get_armature(context)
        picker = get_picker(arma)
        if picker is not None:
            ensure_track_choices(arma)
            ensure_bone_choices(arma)
            if not picker.expressions:
                folder = resolve_source_folder(context, arma)
                if folder and resolve_picker_load_path(folder) is not None:
                    try:
                        load_picker_from_folder(arma, folder)
                    except Exception as exc:
                        self.report({"WARNING"}, f"Could not load expression library: {exc}")
        window, created = open_face_picker_window(context)
        if window is None:
            self.report({"ERROR"}, "Could not open a new window")
            return {"CANCELLED"}
        if created:
            self.report({"INFO"}, "Opened Easy Facial Animation window")
        else:
            self.report({"INFO"}, "Easy Facial Animation window is already open")
        return {"FINISHED"}


class SUB_OP_face_picker_create_camera(Operator):
    bl_idname = "sub.face_picker_create_camera"
    bl_label = "Create Face Camera"
    bl_description = "Create a square face camera aimed at the character's head"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return get_armature(context) is not None

    def execute(self, context):
        arma = get_armature(context)
        picker = get_picker(arma)
        if picker is None:
            self.report({"ERROR"}, "No face picker data on the armature")
            return {"CANCELLED"}

        size = picker.camera_size or DEFAULT_CAMERA_SIZE
        name = f"{arma.name}_FacePickerCam"
        cam_obj = picker.camera
        if cam_obj is None:
            cam_obj = bpy.data.objects.get(name)

        created = False
        if cam_obj is None or cam_obj.type != "CAMERA":
            cam_data = bpy.data.cameras.new(name)
            cam_obj = bpy.data.objects.new(name, cam_data)
            context.collection.objects.link(cam_obj)
            created = True

        cam_data = cam_obj.data
        target, distance = estimate_face_target(arma)
        configure_square_camera(cam_data, ortho_scale=max(distance * 0.9, 0.2))

        forward = (arma.matrix_world.to_quaternion() @ Vector((0.0, -1.0, 0.0))).normalized()
        location = target + forward * max(distance, 0.25)
        direction = target - location
        rotation = direction.to_track_quat("-Z", "Y") if direction.length > 0.0001 else cam_obj.matrix_world.to_quaternion()
        world_matrix = Matrix.LocRotScale(location, rotation, Vector((1.0, 1.0, 1.0)))
        cam_obj.parent = arma
        cam_obj.matrix_world = world_matrix

        picker.camera = cam_obj
        picker.camera_size = size
        apply_square_render(context, picker)

        area, _region = find_view3d(context)
        if area is not None:
            context.scene.camera = cam_obj
            area.spaces.active.region_3d.view_perspective = "CAMERA"

        self.report({"INFO"}, "Created face camera" if created else "Updated face camera")
        return {"FINISHED"}


class SUB_OP_face_picker_remove_camera(Operator):
    bl_description = 'Delete the camera created for face expression thumbnails'
    bl_idname = "sub.face_picker_remove_camera"
    bl_label = "Remove Face Camera"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        arma = get_armature(context)
        picker = get_picker(arma)
        return picker is not None and picker.camera is not None

    def execute(self, context):
        arma = get_armature(context)
        picker = get_picker(arma)
        camera = picker.camera
        picker.camera = None
        restore_render_size(context, picker)
        if camera is not None:
            cam_data = camera.data
            bpy.data.objects.remove(camera, do_unlink=True)
            if cam_data is not None and cam_data.users == 0:
                bpy.data.cameras.remove(cam_data)
        self.report({"INFO"}, "Removed face camera")
        return {"FINISHED"}


class SUB_OP_face_picker_view_camera(Operator):
    bl_idname = "sub.face_picker_view_camera"
    bl_label = "View Face Camera"
    bl_description = "Look through the face picker camera"

    @classmethod
    def poll(cls, context):
        arma = get_armature(context)
        picker = get_picker(arma)
        return picker is not None and picker.camera is not None

    def execute(self, context):
        arma = get_armature(context)
        picker = get_picker(arma)
        area, _region = find_view3d(context)
        if area is None:
            self.report({"ERROR"}, "No 3D Viewport found")
            return {"CANCELLED"}
        context.scene.camera = picker.camera
        apply_square_render(context, picker)
        area.spaces.active.region_3d.view_perspective = "CAMERA"
        return {"FINISHED"}


class SUB_OP_face_picker_refresh_tracks(Operator):
    bl_idname = "sub.face_picker_refresh_tracks"
    bl_label = "Refresh Vis Tracks"
    bl_description = "Reload visibility track names from Ultimate Animation Data"

    @classmethod
    def poll(cls, context):
        return get_armature(context) is not None

    def execute(self, context):
        count = refresh_track_choices(get_armature(context))
        self.report({"INFO"}, f"Loaded {count} visibility tracks")
        return {"FINISHED"}


class SUB_OP_face_picker_match_enabled(Operator):
    bl_idname = "sub.face_picker_match_enabled"
    bl_label = "Match Currently Enabled"
    bl_description = "Assign whatever visibility tracks are currently checked on"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        arma = get_armature(context)
        picker = get_picker(arma)
        return picker is not None and len(picker.track_choices) > 0

    def execute(self, context):
        arma = get_armature(context)
        picker = get_picker(arma)
        sap = get_sap(arma)
        enabled = {entry.name for entry in sap.vis_track_entries if entry.value}
        matched = 0
        for item in picker.track_choices:
            item.selected = item.name in enabled
            if item.selected:
                matched += 1
        self.report({"INFO"}, f"Assigned {matched} currently enabled tracks")
        return {"FINISHED"}


class SUB_OP_face_picker_select_facial(Operator):
    bl_idname = "sub.face_picker_select_facial"
    bl_label = "Select Facial Names"
    bl_description = "Check vis tracks whose names look like eyes, blinks, or mouths"

    @classmethod
    def poll(cls, context):
        arma = get_armature(context)
        picker = get_picker(arma)
        return picker is not None and len(picker.track_choices) > 0

    def execute(self, context):
        picker = get_picker(get_armature(context))
        matched = 0
        for item in picker.track_choices:
            lower = item.name.lower()
            item.selected = any(hint in lower for hint in FACIAL_TRACK_HINTS)
            if item.selected:
                matched += 1
        self.report({"INFO"}, f"Selected {matched} facial tracks")
        return {"FINISHED"}


class SUB_OP_face_picker_clear_tracks(Operator):
    bl_description = 'Clear the visibility and material tracks assigned to this expression'
    bl_idname = "sub.face_picker_clear_tracks"
    bl_label = "Clear Assigned Tracks"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        arma = get_armature(context)
        picker = get_picker(arma)
        return picker is not None and len(picker.track_choices) > 0

    def execute(self, context):
        picker = get_picker(get_armature(context))
        for item in picker.track_choices:
            item.selected = False
        return {"FINISHED"}


class SUB_OP_face_picker_refresh_bones(Operator):
    bl_idname = "sub.face_picker_refresh_bones"
    bl_label = "Refresh Bones"
    bl_description = "Reload bone names from the armature"

    @classmethod
    def poll(cls, context):
        return get_armature(context) is not None

    def execute(self, context):
        count = refresh_bone_choices(get_armature(context))
        self.report({"INFO"}, f"Loaded {count} bones")
        return {"FINISHED"}


class SUB_OP_face_picker_select_facial_bones(Operator):
    bl_idname = "sub.face_picker_select_facial_bones"
    bl_label = "Select Facial Bones"
    bl_description = "Check bones whose names look like eyes, brows, or mouths"

    @classmethod
    def poll(cls, context):
        arma = get_armature(context)
        picker = get_picker(arma)
        return picker is not None and len(picker.bone_choices) > 0

    def execute(self, context):
        picker = get_picker(get_armature(context))
        matched = 0
        for item in picker.bone_choices:
            item.selected = is_facial_bone_name(item.name)
            if item.selected:
                matched += 1
        self.report({"INFO"}, f"Selected {matched} facial bones")
        return {"FINISHED"}


class SUB_OP_face_picker_match_selected_bones(Operator):
    bl_idname = "sub.face_picker_match_selected_bones"
    bl_label = "Match Selected Pose Bones"
    bl_description = "Assign the bones currently selected in Pose Mode"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        arma = get_armature(context)
        picker = get_picker(arma)
        return picker is not None and len(picker.bone_choices) > 0

    def execute(self, context):
        arma = get_armature(context)
        picker = get_picker(arma)
        selected = {bone.name for bone in context.selected_pose_bones or []}
        matched = 0
        for item in picker.bone_choices:
            item.selected = item.name in selected
            if item.selected:
                matched += 1
        self.report({"INFO"}, f"Assigned {matched} selected pose bones")
        return {"FINISHED"}


class SUB_OP_face_picker_clear_bones(Operator):
    bl_description = 'Clear the pose bones assigned to this expression'
    bl_idname = "sub.face_picker_clear_bones"
    bl_label = "Clear Assigned Bones"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        arma = get_armature(context)
        picker = get_picker(arma)
        return picker is not None and len(picker.bone_choices) > 0

    def execute(self, context):
        picker = get_picker(get_armature(context))
        for item in picker.bone_choices:
            item.selected = False
        return {"FINISHED"}


class SUB_OP_face_picker_preview(Operator):
    bl_idname = "sub.face_picker_preview"
    bl_label = "Preview Assigned Tracks"
    bl_description = "Preview the current setup without inserting keyframes"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        arma = get_armature(context)
        picker = get_picker(arma)
        if picker is None or (picker.updating_expression_id and picker.updating_armature != arma):
            return False
        if expression_setup_mode(picker) == "BONE":
            return any(item.selected for item in picker.bone_choices)
        return any(item.selected for item in picker.track_choices)

    def execute(self, context):
        arma = get_armature(context)
        picker = get_picker(arma)
        if expression_setup_mode(picker) == "BONE":
            bones = selected_bone_names(picker)
            apply_smash_pose_data(
                arma,
                smash_pose_data_from_armature(arma, bone_filter=set(bones)),
                target_bones=set(bones),
            )
            self.report({"INFO"}, f"Previewing {len(bones)} bones")
            return {"FINISHED"}
        enable = selected_track_names(picker)
        if picker.updating_expression_id:
            preview_expression_update(arma, picker, enable)
        else:
            managed = managed_track_names(picker, enable)
            set_visibility_tracks(arma, set(enable), managed, insert_keyframes=False)
        self.report({"INFO"}, f"Previewing {len(enable)} tracks")
        return {"FINISHED"}


class SUB_OP_face_picker_add(Operator):
    bl_idname = "sub.face_picker_add"
    bl_label = "Capture & Add Expression"
    bl_description = "Take a thumbnail of the current expression and store its setup"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        arma = get_armature(context)
        picker = get_picker(arma)
        return picker is not None and not picker.updating_expression_id

    def execute(self, context):
        arma = get_armature(context)
        picker = get_picker(arma)
        name = picker.new_expression_name.strip()
        if not name:
            self.report({"ERROR"}, "Enter an expression name first")
            return {"CANCELLED"}

        if picker.active_mode == "BONE":
            ensure_bone_choices(arma)
            bones = selected_bone_names(picker)
            if not bones:
                self.report({"ERROR"}, "Assign at least one bone")
                return {"CANCELLED"}
        else:
            ensure_track_choices(arma)
            tracks = selected_track_names(picker)
            if not tracks:
                self.report({"ERROR"}, "Assign at least one visibility track")
                return {"CANCELLED"}

        expr_id = unique_expression_id(picker, sanitize_id(name))
        if picker.active_mode == "BONE":
            apply_smash_pose_data(
                arma,
                smash_pose_data_from_armature(arma, bone_filter=set(bones)),
                target_bones=set(bones),
            )
        else:
            set_visibility_tracks(arma, set(tracks), managed_track_names(picker, tracks), insert_keyframes=False)

        image = None
        try:
            image = capture_expression_thumbnail(
                context,
                arma,
                expr_id,
                picker.camera_size or DEFAULT_CAMERA_SIZE,
            )
        except Exception as exc:
            self.report({"WARNING"}, f"Added without thumbnail: {exc}")

        expr = picker.expressions.add()
        expr.expression_id = expr_id
        expr.name = name
        expr.image_path = ""
        expr.image = image
        if picker.active_mode == "BONE":
            set_expression_bone_data(expr, bones, arma)
        else:
            set_expression_vis_data(expr, tracks)
        picker.active_expression_index = len(picker.expressions) - 1
        picker.active_expression_id = expr_id
        picker.new_expression_name = ""
        self.report({"INFO"}, f"Added expression '{name}'")
        return {"FINISHED"}


class SUB_OP_face_picker_remove(Operator):
    bl_description = 'Delete the selected expression from the face picker'
    bl_idname = "sub.face_picker_remove"
    bl_label = "Remove Expression"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        arma = get_armature(context)
        picker = get_picker(arma)
        return picker is not None and not picker.updating_expression_id and len(picker.expressions) > 0

    def execute(self, context):
        arma = get_armature(context)
        picker = get_picker(arma)
        index = picker.active_expression_index
        if index < 0 or index >= len(picker.expressions):
            return {"CANCELLED"}
        expr = picker.expressions[index]
        if picker.active_expression_id == expr.expression_id:
            picker.active_expression_id = ""
        if expr.image is not None:
            image = expr.image
            expr.image = None
            if image.users <= 1:
                bpy.data.images.remove(image)
        picker.expressions.remove(index)
        picker.active_expression_index = min(index, max(len(picker.expressions) - 1, 0))
        return {"FINISHED"}


class SUB_OP_face_picker_load_selected(Operator):
    bl_idname = "sub.face_picker_load_selected"
    bl_label = "Load Expression Into Setup"
    bl_description = "Copy the selected expression's tracks back into the setup checklist"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        arma = get_armature(context)
        picker = get_picker(arma)
        return picker is not None and not picker.updating_expression_id and len(picker.expressions) > 0

    def execute(self, context):
        arma = get_armature(context)
        picker = get_picker(arma)
        if not picker.expressions:
            return {"CANCELLED"}
        index = min(max(picker.active_expression_index, 0), len(picker.expressions) - 1)
        expr = picker.expressions[index]
        picker.new_expression_name = expr.name
        picker.active_expression_id = expr.expression_id
        load_expression_assignments(arma, picker, expr)
        if expression_mode(expr) == EXPRESSION_MODE_BONE:
            picker.active_mode = "BONE"
            apply_bone_expression(context, arma, expr, insert_keyframes=False)
            return {"FINISHED"}
        picker.active_mode = "VIS"
        assigned = {track.name.casefold() for track in expr.tracks}
        set_visibility_tracks(arma, assigned, managed_track_names(picker, assigned), insert_keyframes=False)
        return {"FINISHED"}


class SUB_OP_face_picker_begin_update(Operator):
    bl_idname = "sub.face_picker_begin_update"
    bl_label = "Update Controlled Expressions"
    bl_description = "Edit the selected saved expression in place"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return SUB_OP_face_picker_load_selected.poll(context)

    def execute(self, context):
        arma = get_armature(context)
        picker = get_picker(arma)
        index = picker.active_expression_index
        if not 0 <= index < len(picker.expressions):
            return {"CANCELLED"}
        expr = picker.expressions[index]
        if not expr.expression_id:
            self.report({"ERROR"}, "The selected expression has no ID")
            return {"CANCELLED"}
        mode = "BONE" if expression_mode(expr) == EXPRESSION_MODE_BONE else "VIS"
        restore = {
            "name": picker.new_expression_name,
            "mode": picker.active_mode,
            "tracks": selected_track_names(picker),
            "bones": selected_bone_names(picker),
            "index": index,
            "active_id": picker.active_expression_id,
        }
        if mode == "BONE":
            pose = bone_pose_data_from_expression(expr)
            restore["pose"] = {
                name: snapshot_pose_channels(arma.pose.bones[name])
                for name in pose if name in arma.pose.bones
            }
        picker.updating_armature = arma
        picker.updating_expression_id = expr.expression_id
        picker.updating_mode = mode
        picker.update_restore = json.dumps(restore)
        picker.update_thumbnail = False
        picker.active_mode = mode
        picker.setup_expanded = True
        picker.new_expression_name = expr.name
        load_expression_assignments(arma, picker, expr)
        if mode == "BONE":
            apply_smash_pose_data(arma, pose)
        else:
            preview_expression_update(arma, picker, [track.name for track in expr.tracks])
        return {"FINISHED"}


class SUB_OP_face_picker_finish_update(Operator):
    bl_idname = "sub.face_picker_finish_update"
    bl_label = "Save Expression Changes"
    bl_description = "Finish editing the existing expression"
    bl_options = {"REGISTER", "UNDO"}

    cancel_update: BoolProperty(options={"HIDDEN", "SKIP_SAVE"})

    @classmethod
    def poll(cls, context):
        arma = get_armature(context)
        picker = get_picker(arma)
        return (picker is not None and bool(picker.updating_expression_id)
                and picker.updating_armature in (None, arma))

    def execute(self, context):
        arma = get_armature(context)
        picker = get_picker(arma)
        if self.cancel_update:
            cancel_expression_update(picker)
            return {"FINISHED"}

        if picker.updating_armature is None:
            self.report({"ERROR"}, "The rig used to start this edit was removed. Cancel the edit.")
            return {"CANCELLED"}
        expr = find_expression(picker, picker.updating_expression_id)
        mode = picker.updating_mode
        if expr is None or expression_mode(expr) != picker_mode_to_expression_mode(mode):
            self.report({"ERROR"}, "The expression changed during editing. Cancel and reopen it.")
            return {"CANCELLED"}
        name = picker.new_expression_name.strip()
        if not name:
            self.report({"ERROR"}, "Enter an expression name first")
            return {"CANCELLED"}
        if mode == "BONE":
            bones = {name for name in selected_bone_names(picker) if name in arma.pose.bones}
            if not bones:
                self.report({"ERROR"}, "Assign at least one bone")
                return {"CANCELLED"}
            pose = json.dumps(smash_pose_data_from_armature(arma, bone_filter=bones))
        else:
            ensure_track_choices(arma)
            tracks = selected_track_names(picker)
            if not tracks:
                self.report({"ERROR"}, "Assign at least one visibility track")
                return {"CANCELLED"}

        image = None
        if picker.update_thumbnail:
            before_capture = {}
            try:
                if mode == "VIS":
                    sap = get_sap(arma)
                    managed = visibility_scope(sap, picker, tracks)
                    managed_folded = {name.casefold() for name in managed}
                    before_capture = {entry.name: entry.value for entry in sap.vis_track_entries
                                      if entry.name.casefold() in managed_folded}
                    set_visibility_tracks(arma, set(tracks), managed, insert_keyframes=False)
                image = capture_expression_thumbnail(context, arma, expr.expression_id, picker.camera_size)
                if image is None:
                    raise RuntimeError("No image was captured")
            except Exception as exc:
                self.report({"ERROR"}, f"Thumbnail update failed: {exc}")
                return {"CANCELLED"}
            finally:
                if before_capture:
                    restore_visibility_values(arma, before_capture)

        expr.name = name
        if mode == "BONE":
            expr.tracks.clear()
            expr.bone_pose_json = pose
        else:
            set_expression_vis_data(expr, tracks)
        if image is not None:
            replace_expression_thumbnail(expr, image, arma)
        picker.active_mode = mode
        picker.active_expression_id = expr.expression_id
        picker.active_expression_index = next(i for i, item in enumerate(picker.expressions) if item == expr)
        picker.new_expression_name = ""
        reset_expression_update(picker)
        self.report({"INFO"}, f"Updated expression '{name}'")
        return {"FINISHED"}


class SUB_OP_face_picker_recapture(Operator):
    bl_idname = "sub.face_picker_recapture"
    bl_label = "Recapture Thumbnail"
    bl_description = "Replace the selected expression's thumbnail and setup with the current assignment"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        arma = get_armature(context)
        picker = get_picker(arma)
        return picker is not None and not picker.updating_expression_id and len(picker.expressions) > 0

    def execute(self, context):
        arma = get_armature(context)
        picker = get_picker(arma)
        index = picker.active_expression_index
        if index < 0 or index >= len(picker.expressions):
            return {"CANCELLED"}
        expr = picker.expressions[index]
        if expression_mode(expr) == EXPRESSION_MODE_BONE:
            ensure_bone_choices(arma)
            bones = selected_bone_names(picker)
            if not bones:
                bones = list(bone_pose_data_from_expression(expr).keys())
            if not bones:
                self.report({"ERROR"}, "Assign at least one bone")
                return {"CANCELLED"}
            apply_smash_pose_data(
                arma,
                smash_pose_data_from_armature(arma, bone_filter=set(bones)),
                target_bones=set(bones),
            )
            set_expression_bone_data(expr, bones, arma)
        else:
            tracks = selected_track_names(picker)
            if not tracks:
                tracks = [track.name for track in expr.tracks]
            if not tracks:
                self.report({"ERROR"}, "Assign at least one visibility track")
                return {"CANCELLED"}
            set_visibility_tracks(arma, set(tracks), managed_track_names(picker, tracks), insert_keyframes=False)
            set_expression_vis_data(expr, tracks)

        if picker.new_expression_name.strip():
            expr.name = picker.new_expression_name.strip()

        try:
            image = capture_expression_thumbnail(
                context,
                arma,
                expr.expression_id,
                picker.camera_size or DEFAULT_CAMERA_SIZE,
            )
            replace_expression_thumbnail(expr, image, arma)
        except Exception as exc:
            self.report({"WARNING"}, f"Updated setup, but thumbnail failed: {exc}")
            return {"FINISHED"}

        picker.active_expression_id = expr.expression_id
        self.report({"INFO"}, f"Updated {expr.name}")
        return {"FINISHED"}


class SUB_OP_face_picker_save(Operator):
    bl_idname = "sub.face_picker_save"
    bl_label = "Save Expression Menu"
    bl_description = "Save expressions and thumbnails to face_picker.json next to the loaded model"

    @classmethod
    def poll(cls, context):
        arma = get_armature(context)
        picker = get_picker(arma)
        return picker is not None and len(picker.expressions) > 0

    def execute(self, context):
        arma = get_armature(context)
        folder = resolve_source_folder(context, arma)
        if not folder:
            self.report({"ERROR"}, "Set the model folder first")
            return {"CANCELLED"}
        try:
            path = save_picker_to_folder(arma, folder)
        except Exception as exc:
            self.report({"ERROR"}, f"Save failed: {exc}")
            return {"CANCELLED"}
        self.report({"INFO"}, f"Saved {path}")
        return {"FINISHED"}


class SUB_OP_face_picker_load(Operator):
    bl_idname = "sub.face_picker_load"
    bl_label = "Load Expression Menu"
    bl_description = "Load saved expressions from the model folder"

    @classmethod
    def poll(cls, context):
        picker = get_picker(get_armature(context))
        return picker is not None and not picker.updating_expression_id

    def execute(self, context):
        arma = get_armature(context)
        folder = resolve_source_folder(context, arma)
        if not folder:
            self.report({"ERROR"}, "Set the model folder first")
            return {"CANCELLED"}
        path = resolve_picker_load_path(folder)
        if path is None:
            self.report(
                {"ERROR"},
                f"No saved expressions found in {folder}",
            )
            return {"CANCELLED"}
        try:
            count = load_picker_from_folder(arma, folder)
        except Exception as exc:
            self.report({"ERROR"}, f"Load failed: {exc}")
            return {"CANCELLED"}
        self.report({"INFO"}, f"Loaded {count} expressions")
        return {"FINISHED"}


def draw_expression_grid(layout, picker, columns, scale=6.0, picker_mode=None):
    mode = picker_mode or picker.active_mode
    visible = expressions_for_mode(picker, mode)
    if not visible:
        if mode == "BONE":
            layout.label(text="No bone expressions yet. Use Setup to add some.")
        else:
            layout.label(text="No VIS expressions yet. Use Setup to add some.")
        return
    columns = max(int(columns), 1)
    grid = layout.grid_flow(
        row_major=True,
        columns=columns,
        even_columns=True,
        even_rows=True,
        align=True,
    )
    for expr in visible:
        is_active = expr.expression_id == picker.active_expression_id
        cell = grid.box().column(align=True)
        icon_id = preview_icon(expr.image)
        if icon_id:
            cell.template_icon(icon_value=icon_id, scale=scale)
        op = cell.operator(
            SUB_OP_face_picker_apply.bl_idname,
            text=expr.name,
            depress=is_active,
        )
        op.expression_id = expr.expression_id


def draw_popup_picker_layout(layout, context):
    arma = get_armature(context)
    picker = get_picker(arma)
    if picker is None:
        layout.label(text="Select an imported armature")
        return
    row = layout.row(align=True)
    row.prop(picker, "active_mode", expand=True)
    row = layout.row(align=True)
    row.prop(picker, "insert_keyframes", text="Keyframes")
    if picker.active_mode == "BONE":
        row.prop(picker, "select_affected_bones", text="Select Affected Bones")
    row = layout.row(align=True)
    row.prop(picker, "columns", text="Columns")
    row.prop(picker, "organize_by", text="Organize by")
    layout.separator()
    visible = expressions_for_mode(picker, picker.active_mode)
    if not visible:
        if picker.active_mode == "BONE":
            layout.label(text="No bone expressions yet.")
        else:
            layout.label(text="No VIS expressions yet.")
        layout.label(text="Use Setup in the Ultimate tab first.")
        return
    region = getattr(context, "region", None)
    ui_scale = context.preferences.system.ui_scale or 1.0
    width = region.width if region is not None else 460 * ui_scale
    thumbnail_scale = max(1.0, min(10.0, (width / ui_scale - 40) / picker.columns / 20))
    draw_expression_grid(layout, picker, picker.columns, scale=thumbnail_scale, picker_mode=picker.active_mode)
    if picker.active_expression_id:
        active = find_expression(picker, picker.active_expression_id)
        if active is not None:
            layout.separator()
            layout.label(text=f"Active: {active.name}", icon="CHECKMARK")


def draw_face_picker_layout(layout, context, show_grid=True):
    arma = get_armature(context)
    picker = get_picker(arma)
    if arma is None or picker is None:
        layout.label(text="Select an armature to use Easy Facial Animation")
        return picker

    editing = bool(picker.updating_expression_id)
    if editing and picker.updating_armature not in (None, arma):
        owner = picker.updating_armature
        layout.label(text=f"Select {owner.name} to finish editing", icon="INFO")
        return picker
    mode = expression_setup_mode(picker)
    header = layout.row(align=True)
    header.operator(SUB_OP_face_picker_popup.bl_idname, icon="IMAGE_DATA", text="Open Expression Window")
    header.prop(picker, "insert_keyframes", text="Keyframes")
    if mode == "BONE":
        header.prop(picker, "select_affected_bones", text="Select Affected Bones")

    tab_row = layout.row(align=True)
    tab_row.enabled = not editing
    tab_row.prop(picker, "active_mode", expand=True)

    if show_grid:
        visible = expressions_for_mode(picker, mode)
        if visible:
            box = layout.box()
            row = box.row()
            row.prop(picker, "columns", text="Columns")
            draw_expression_grid(box, picker, picker.columns, scale=5.5, picker_mode=mode)

    setup = layout.box()
    header_row = setup.row()
    header_row.prop(
        picker,
        "setup_expanded",
        icon="TRIA_DOWN" if picker.setup_expanded else "TRIA_RIGHT",
        icon_only=True,
        emboss=False,
    )
    expression = find_expression(picker, picker.updating_expression_id) if editing else None
    header_row.label(text=f"Editing {expression.name}" if expression is not None else "Setup")
    if not picker.setup_expanded:
        return picker

    col = setup.column(align=True)
    col.prop(picker, "source_folder", text="Model Folder")
    row = col.row(align=True)
    row.operator(SUB_OP_face_picker_save.bl_idname, icon="FILE_TICK", text="Save Library")
    row.operator(SUB_OP_face_picker_load.bl_idname, icon="FILE_REFRESH", text="Load Library")

    col.separator()
    col.prop(picker, "camera_size", text="Capture Size")
    cam_row = col.row(align=True)
    cam_row.operator(SUB_OP_face_picker_create_camera.bl_idname, icon="CAMERA_DATA")
    cam_row.operator(SUB_OP_face_picker_view_camera.bl_idname, text="View")
    cam_row.operator(SUB_OP_face_picker_remove_camera.bl_idname, text="", icon="X")
    if picker.camera is not None:
        col.label(text=f"Camera: {picker.camera.name}", icon="CHECKMARK")
    else:
        col.label(text="No face camera yet", icon="INFO")

    col.separator()
    col.prop(picker, "new_expression_name", text="Name")

    if mode == "BONE":
        col.label(text="Assigned Bones")
        ensure_bone_choices(arma)
        row = col.row()
        row.template_list(
            "SUB_UL_face_picker_bone_choices",
            "",
            picker,
            "bone_choices",
            picker,
            "bone_choices_index",
            rows=8,
            maxrows=12,
        )
        bone_col = row.column(align=True)
        bone_col.operator(SUB_OP_face_picker_refresh_bones.bl_idname, icon="FILE_REFRESH", text="")
        bone_col.operator(SUB_OP_face_picker_match_selected_bones.bl_idname, icon="RESTRICT_SELECT_OFF", text="")
        bone_col.operator(SUB_OP_face_picker_select_facial_bones.bl_idname, icon="BONE_DATA", text="")
        bone_col.operator(SUB_OP_face_picker_clear_bones.bl_idname, icon="X", text="")
    else:
        col.label(text="Assigned Visibility Tracks")
        sap = get_sap(arma)
        if sap is None or len(sap.vis_track_entries) == 0:
            col.label(text="No vis tracks yet. Import an animation or auto-fill them first.", icon="INFO")
        elif len(picker.track_choices) != len(sap.vis_track_entries):
            col.label(text="Vis tracks changed. Refresh the list before assigning.", icon="ERROR")
        row = col.row()
        row.template_list(
            "SUB_UL_face_picker_track_choices",
            "",
            picker,
            "track_choices",
            picker,
            "track_choices_index",
            rows=8,
            maxrows=12,
        )
        track_col = row.column(align=True)
        track_col.operator(SUB_OP_face_picker_refresh_tracks.bl_idname, icon="FILE_REFRESH", text="")
        track_col.operator(SUB_OP_face_picker_match_enabled.bl_idname, icon="CHECKBOX_HLT", text="")
        track_col.operator(SUB_OP_face_picker_select_facial.bl_idname, icon="HIDE_OFF", text="")
        track_col.operator(SUB_OP_face_picker_clear_tracks.bl_idname, icon="X", text="")

    col.operator(SUB_OP_face_picker_preview.bl_idname, icon="HIDE_OFF" if mode == "VIS" else "BONE_DATA")
    if editing:
        col.prop(picker, "update_thumbnail")
        row = col.row(align=True)
        row.operator(SUB_OP_face_picker_finish_update.bl_idname, icon="CHECKMARK", text="Save Changes").cancel_update = False
        row.operator(SUB_OP_face_picker_finish_update.bl_idname, text="Cancel").cancel_update = True
    else:
        col.operator(SUB_OP_face_picker_add.bl_idname, icon="ADD")

    col.separator()
    col.label(text="Saved Expressions")
    visible_expressions = expressions_for_mode(picker, mode)
    row = col.row()
    row.template_list(
        "SUB_UL_face_picker_expressions",
        "",
        picker,
        "expressions",
        picker,
        "active_expression_index",
        rows=5,
        maxrows=8,
    )
    expr_col = row.column(align=True)
    expr_col.operator(SUB_OP_face_picker_remove.bl_idname, icon="REMOVE", text="")
    expr_col.operator(SUB_OP_face_picker_begin_update.bl_idname, icon="GREASEPENCIL", text="")
    expr_col.operator(SUB_OP_face_picker_load_selected.bl_idname, icon="IMPORT", text="")
    expr_col.operator(SUB_OP_face_picker_recapture.bl_idname, icon="RENDER_STILL", text="")

    if visible_expressions and 0 <= picker.active_expression_index < len(picker.expressions):
        expr = picker.expressions[picker.active_expression_index]
        if expression_mode(expr) == picker_mode_to_expression_mode(mode):
            if expression_mode(expr) == EXPRESSION_MODE_BONE:
                names = ", ".join(bone_pose_data_from_expression(expr).keys()) or "(no bones)"
            else:
                names = ", ".join(track.name for track in expr.tracks) or "(no tracks)"
            col.label(text=names)

    return picker


class SUB_PT_face_picker(Panel):
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Ultimate"
    bl_label = "Easy Facial Animation"
    bl_options = {"DEFAULT_CLOSED"}

    @classmethod
    def poll(cls, context):
        return False

    def draw(self, context):
        self.layout.use_property_decorate = False
        draw_face_picker_layout(self.layout, context, show_grid=True)

    def draw_header_preset(self, context):
        from ...core.ui_help import draw_panel_help
        draw_panel_help(self.layout, self)


class SUB_PT_face_picker_window(Panel):
    bl_space_type = "PROPERTIES"
    bl_region_type = "WINDOW"
    bl_context = "scene"
    bl_label = "Easy Facial Animation"
    bl_options = {"HIDE_HEADER"}
    bl_order = 0

    @classmethod
    def poll(cls, context):
        return _is_picker_screen(getattr(context, "screen", None))

    def draw(self, context):
        self.layout.use_property_decorate = False
        draw_popup_picker_layout(self.layout, context)



class SUB_PT_face_picker_anim_data(Panel):
    bl_label = "Easy Facial Animation"
    bl_space_type = "PROPERTIES"
    bl_region_type = "WINDOW"
    bl_context = "data"
    bl_options = {"DEFAULT_CLOSED"}
    bl_parent_id = "SUB_PT_sub_smush_anim_data_main"

    @classmethod
    def poll(cls, context):
        if not context.object:
            return False
        return context.object.type == "ARMATURE"

    def draw(self, context):
        self.layout.use_property_decorate = False
        draw_face_picker_layout(self.layout, context, show_grid=False)



def _draw_texture_2d_compat(texture, position, width, height):
    """Fast cached-batch draw_texture_2d that keeps correct gamma on Blender 5.0+.

    5.0 requires textures from gpu.texture.from_image() drawn inside a Python
    draw handler to declare the target colour space, or they render washed out.
    Reusing one unit-quad GPUBatch avoids allocating a new GPU buffer per thumbnail
    on every resize / scroll redraw.
    """
    global _unit_uv_quad_batch, _unit_uv_quad_shader
    try:
        shader = _image_shader()
        if _unit_uv_quad_batch is None or _unit_uv_quad_shader is not shader:
            coords = ((0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0))
            _unit_uv_quad_batch = batch_for_shader(
                shader,
                "TRIS",
                {"pos": coords, "texCoord": coords},
                indices=((0, 1, 2), (2, 3, 0)),
            )
            _unit_uv_quad_shader = shader
        with gpu.matrix.push_pop():
            gpu.matrix.translate(position)
            gpu.matrix.scale((width, height))
            shader.bind()
            shader.uniform_sampler("image", texture)
            _unit_uv_quad_batch.draw(shader)
        return
    except Exception:
        pass
    from gpu_extras.presets import draw_texture_2d
    try:
        draw_texture_2d(texture, position, width, height,
                        is_scene_linear_with_rec709_srgb_target=True)
    except TypeError:
        draw_texture_2d(texture, position, width, height)  # Blender 4.x
