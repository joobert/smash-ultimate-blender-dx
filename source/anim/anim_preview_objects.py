"""Auto-load and auto-hide held items and grab/throw victims from a Smash Ultimate game dump.

Follows the animation-name rules from Ultimate Studio (``crates/ssbu_moves/src/preview_extras.rs``):
- Item swing/use animations (e.g. ``f02itembatswing4``, ``item_club_swing_4``) attach
  ``item/<folder>/model/body/c00`` by its ``Have`` grip bone to the fighter's ``HaveR``
  hand bone (without inheriting animated hand-bone scale).
- Grab and throw animations (e.g. ``a00throwf``, ``e00catchwait``) load a stand-in
  fighter from ``fighter/<victim>/`` and link its ``Rot`` bone to the attacker's
  ``Throw`` bone via :mod:`.throw_preview`.

Loaded preview objects are cached in a dedicated ``SUB Preview Objects`` collection
and simply hidden/unhidden as the user switches animations.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

import bpy
from bpy.types import Operator
from mathutils import Matrix

from . import throw_preview
from ..core import game_files
from ..core.blender_compat import assign_action


PREVIEW_COLLECTION_NAME = "SUB Preview Objects"
PREVIEW_MANAGED_KEY = "sub_anim_preview_managed"
PREVIEW_ROLE_KEY = "sub_anim_preview_role"
PREVIEW_KEY_PROP = "sub_anim_preview_key"
PREVIEW_OWNER_KEY = "sub_anim_preview_owner"
PREVIEW_ANCHOR_NAME_KEY = "sub_anim_preview_anchor"
PREVIEW_ACTION_SOURCE_KEY = "sub_anim_preview_source"
PREVIEW_ACTION_VICTIM_KEY = "sub_anim_preview_victim"

_LOC_CONSTRAINT = "SUB Preview Item Loc"
_ROT_CONSTRAINT = "SUB Preview Item Rot"
_SCALE_CONSTRAINT = "SUB Preview Item Scale"

# Battering items that share h04swing1/3/4/4charge/dash.
SWING_ITEM_CHOICES: tuple[tuple[str, str, str], ...] = (
    ("beamsword", "Beam Sword", "Use Beam Sword on shared h04swing* animations"),
    ("club", "Ore Club", "Use Ore Club on shared h04swing* animations"),
    ("homerunbat", "Home-Run Bat", "Use Home-Run Bat on shared h04swing* animations"),
    ("starrod", "Star Rod", "Use Star Rod on shared h04swing* animations"),
    ("ripstick", "Lip's Stick", "Use Lip's Stick on shared h04swing* animations"),
    ("firebar", "Fire Bar", "Use Fire Bar on shared h04swing* animations"),
    ("killsword", "Killing Edge", "Use Killing Edge on shared h04swing* animations"),
    ("deathscythe", "Death's Scythe", "Use Death's Scythe on shared h04swing* animations"),
)

# Shooting items that share h11itemshoot* animations.
SHOOT_ITEM_CHOICES: tuple[tuple[str, str, str], ...] = (
    ("raygun", "Ray Gun", "Use Ray Gun on shared h11itemshoot* animations"),
    ("fireflower", "Fire Flower", "Use Fire Flower on shared h11itemshoot* animations"),
    ("steeldiver", "Steel Diver", "Use Steel Diver on shared h11itemshoot* animations"),
    ("drill", "Drill", "Use Drill on shared h11itemshoot* animations"),
    ("revengeshooter", "Rage Blaster", "Use Rage Blaster on shared h11itemshoot* animations"),
    ("staff", "Staff", "Use Staff on shared h11itemshoot* animations"),
    ("bananagun", "Banana Gun", "Use Banana Gun on shared h11itemshoot* animations"),
    ("magicpot", "Gust Bellows", "Use Gust Bellows on shared h11itemshoot* animations"),
)

_SWING_ITEM_FALLBACKS: tuple[str, ...] = tuple(item[0] for item in SWING_ITEM_CHOICES)
_SHOOT_ITEM_FALLBACKS: tuple[str, ...] = tuple(item[0] for item in SHOOT_ITEM_CHOICES)
_LIGHT_ITEM_FALLBACKS: tuple[str, ...] = (
    "pokeball", "bombhei", "greenshell", "capsule", "banana", "deku",
    "smartbomb", "smokescreen", "bumper", "sensorbomb", "unira", "pitfall", "soccerball",
)
_EAT_ITEM_FALLBACKS: tuple[str, ...] = ("maximtomato", "heart", "fairybottle", "tabemono")
_HEAVY_ITEM_FALLBACKS: tuple[str, ...] = ("box", "carrierbox", "barrel", "powderbox")

# Explicit item-specific motion prefixes (after stripping optional leading "item").
# Ordered longest-prefix first so specific names always win.
_SPECIFIC_ITEM_PREFIXES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("revengeshooter", ("revengeshooter",)),
    ("goldenhammer", ("goldenhammer", "hammer")),
    ("deathscythe", ("deathscythe",)),
    ("specialflag", ("specialflag",)),
    ("fireflower", ("fireflower",)),
    ("rocketbelt", ("rocketbelt",)),
    ("backshield", ("backshield",)),
    ("superscope", ("superscope",)),
    ("steeldiver", ("steeldiver",)),
    ("homerunbat", ("homerunbat",)),
    ("beamsword", ("beamsword",)),
    ("bananagun", ("bananagun",)),
    ("boomerang", ("boomerang",)),
    ("superleaf", ("superleaf",)),
    ("bunnyhood", ("usagihat",)),
    ("killsword", ("killsword",)),
    ("magicpot", ("magicpot",)),
    ("lipstick", ("ripstick",)),
    ("ripstick", ("ripstick",)),
    ("warpstar", ("warpstar",)),
    ("usagihat", ("usagihat",)),
    ("firebar", ("firebar",)),
    ("starrod", ("starrod",)),
    ("fflower", ("fireflower",)),
    ("dragoon", ("dragoonset", "dragoon")),
    ("genesis", ("genesisset", "genesis")),
    ("raygun", ("raygun",)),
    ("hammer", ("hammer",)),
    ("assist", ("assist",)),
    ("sword", ("beamsword",)),
    ("scope", ("superscope",)),
    ("grass", ("grass",)),
    ("drill", ("drill",)),
    ("staff", ("staff",)),
    ("badge", ("badge",)),
    ("lgun", ("raygun",)),
    ("club", ("club",)),
    ("bat", ("homerunbat",)),
)

# Specific swing*<item> suffixes (like h06swing4bat.nuanmb -> "swing4bat").
_SWING_SUFFIX_ITEMS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("deathscythe", ("deathscythe",)),
    ("killsword", ("killsword",)),
    ("beamsword", ("beamsword",)),
    ("homerunbat", ("homerunbat",)),
    ("lipstick", ("ripstick",)),
    ("ripstick", ("ripstick",)),
    ("firebar", ("firebar",)),
    ("starrod", ("starrod",)),
    ("sword", ("beamsword",)),
    ("club", ("club",)),
    ("bat", ("homerunbat",)),
)

_GENERIC_SWING_MOTIONS: frozenset[str] = frozenset({
    "swing",
    "swing1",
    "swing3",
    "swing4",
    "swing4charge",
    "swingcharge",
    "swingdash",
})

_GENERIC_HOLD_ITEM_MOTIONS: frozenset[str] = frozenset({
    "waititem",
    "walkslowitem",
    "walkmiddleitem",
    "walkfastitem",
    "squatwaititem",
})

# Maps compact thrower/grabber motion name -> (victim_motion_stem, is_throw).
_VICTIM_MOTIONS: dict[str, tuple[str, bool]] = {
    "catchpull": ("capturepulledhi", False),
    "catchdashpull": ("capturepulledhi", False),
    "catchturnpull": ("capturepulledhi", False),
    "catchwait": ("capturewaithi", False),
    "catchattack": ("capturedamagehi", False),
    "catchcut": ("capturecut", False),
    "throwf": ("thrownf", True),
    "throwb": ("thrownb", True),
    "throwhi": ("thrownhi", True),
    "throwlw": ("thrownlw", True),
}

_DUP_SUFFIX_RE = re.compile(r"\.\d{3,}$")
_SLOT_PREFIX_RE = re.compile(r"^[a-z]\d{2}(?=[a-z_])", re.IGNORECASE)
_C_SLOT_RE = re.compile(r"^c\d+$", re.IGNORECASE)

# Match import_model.py bone axis convention (SSBU Y-up X-major -> Blender Z-up Y-major).
_Y_UP_TO_Z_UP = Matrix.Rotation(1.5707963267948966, 4, "X")
_X_MAJOR_TO_Y_MAJOR = Matrix.Rotation(-1.5707963267948966, 4, "Z")
_DEFAULT_GRIP_MATRIX = _Y_UP_TO_Z_UP @ _X_MAJOR_TO_Y_MAJOR

_syncing = False
_sync_timer_scheduled = False
_last_synced_state: dict[str, tuple] = {}
_forced_victim_actions: dict[str, str] = {}
_item_scale_cache: dict[str, dict] = {}
_victim_anim_enum_items: list[tuple[str, str, str]] = []
_last_status_note: str = ""
# Why the data.arc can't be read, until the next refresh.
_last_arc_error: str = ""
_last_disabled_clean = False
_msgbus_owner = object()


def is_preview_object(obj) -> bool:
    return bool(obj is not None and obj.get(PREVIEW_MANAGED_KEY))


def get_status_note() -> str:
    return _last_arc_error or _last_status_note


def _fetch(folder: Path, *, recursive: bool = False) -> None:
    """Extract a folder if the game files come from a data.arc."""
    global _last_arc_error
    try:
        game_files.fetch(folder, recursive=recursive)
    except game_files.ArcError as error:
        if _last_arc_error != str(error):
            print(f"Smash_ultimate_blender: {error}")
        _last_arc_error = str(error)


def clear_cache() -> None:
    global _last_status_note, _last_disabled_clean, _last_arc_error
    _last_arc_error = ""
    game_files.retry()
    _last_synced_state.clear()
    _item_scale_cache.clear()
    _last_status_note = ""
    _last_disabled_clean = False


def normalize_motion_name(action_name: str) -> str:
    """Return a compact lowercase motion key from a Blender action or file name.

    Examples:
        ``f02itembatswing4.nuanmb`` -> ``itembatswing4``
        ``item_bat_swing_4.001``    -> ``itembatswing4``
        ``a00throwhi``              -> ``throwhi``
        ``e00catch_wait``           -> ``catchwait``
    """
    if not action_name:
        return ""
    stem = action_name.strip()
    if not stem:
        return ""
    if stem.endswith(" SAP Data") or stem.endswith(" Camera Data"):
        return ""
    stem = _DUP_SUFFIX_RE.sub("", stem)
    lower = stem.lower()
    for ext in (".nuanmb", ".rawanim"):
        if lower.endswith(ext):
            stem = stem[: -len(ext)]
            lower = stem.lower()
            break
    # Strip optional leading slot/group prefix like "f02", "a00", "e01".
    stripped = _SLOT_PREFIX_RE.sub("", stem, count=1)
    if stripped:
        stem = stripped
    return stem.lower().replace("_", "").replace("-", "").replace(" ", "")


def _ordered_candidates(preferred: str, fallbacks: tuple[str, ...]) -> tuple[str, ...]:
    pref = (preferred or "").strip().lower()
    if pref and pref in fallbacks:
        return (pref,) + tuple(item for item in fallbacks if item != pref)
    if pref:
        return (pref,) + fallbacks
    return fallbacks


def item_plan_for_motion(
    action_name: str,
    *,
    swing_item: str = "beamsword",
    shoot_item: str = "raygun",
) -> tuple[tuple[str, ...], str]:
    """Return ``(candidate_item_folders, attach_bone_name)`` for an animation.

    Covers both real fighter ``.nuanmb`` filenames (``h06swing4bat``, ``h04swing4``,
    ``h05itemhammerwait``, ``h07itemscrew``, ``h08itemdragoonride``, ``h08itemwarpstar``,
    ``h11itemshoot``, ``h12itemscopefire``, ``h13itemassist``, ``h14gekikarawait``,
    ``h15itemgrasspull``, ``h16itemgenesisfire``, ``h00light*``, ``h01/h02lightthrow*``,
    ``h03heavy*``) and ``motion_list.bin`` names (``item_bat_swing_4``, ``item_club_swing_4``,
    ``item_fflower_shoot_loop``, ``item_magicpot_wait``, etc.).

    Heavy carry/throw animations attach to ``throw``; riding animations (Warp Star,
    Dragoon Ride) attach to ``rot``; handheld items attach to ``haver``.
    """
    compact = normalize_motion_name(action_name)
    if not compact:
        return (), "haver"

    # 1. Explicit item-prefixed names: item_bat_swing_4, h05itemhammerwait, h12itemscopefire, etc.
    if compact.startswith("item"):
        rest = compact[4:]
        if not rest:
            return (), "haver"
        for prefix, folders in _SPECIFIC_ITEM_PREFIXES:
            if rest.startswith(prefix):
                if prefix in ("warpstar", "dragoon"):
                    return folders, "trans"
                return folders, "haver"
        if rest == "handgrip":
            return _ordered_candidates(swing_item, _SWING_ITEM_FALLBACKS), "haver"
        if rest == "handsmash":
            return ("bumper",) + _LIGHT_ITEM_FALLBACKS, "haver"
        if rest == "handhave":
            return ("bombhei", "greenshell", "assist", "heart") + _LIGHT_ITEM_FALLBACKS, "haver"
        if rest == "handpickup":
            return _LIGHT_ITEM_FALLBACKS, "haver"
        if rest.startswith("shoot") and not rest.startswith("shootlegs"):
            return _ordered_candidates(shoot_item, _SHOOT_ITEM_FALLBACKS), "haver"
        if rest.startswith("lighteat") or rest.startswith("lightwalkeat") or rest.startswith("heal"):
            return _EAT_ITEM_FALLBACKS, "haver"
        if rest.startswith("lightget") or rest.startswith("lightwalkget") or rest.startswith("lightthrow"):
            return _LIGHT_ITEM_FALLBACKS, "haver"
        if rest.startswith("heavyget") or rest.startswith("heavywalk") or rest.startswith("heavythrow"):
            return _HEAVY_ITEM_FALLBACKS, "throw"
        return (), "haver"

    # 2. Swing filenames without "item" prefix (h06swing4bat, h04swing1/3/4/4charge/dash).
    if compact.startswith("swing"):
        for suffix, folders in _SWING_SUFFIX_ITEMS:
            if compact.endswith(suffix):
                return folders, "haver"
        if compact in _GENERIC_SWING_MOTIONS:
            return _ordered_candidates(swing_item, _SWING_ITEM_FALLBACKS), "haver"
        return (), "haver"

    # 3. Non-"item"-prefixed hNN filenames (h00light*, h01/h02lightthrow*, h03heavy*, h07screwfall, h14gekikarawait).
    if compact.startswith("lighteat") or compact.startswith("lightwalkeat"):
        return _EAT_ITEM_FALLBACKS, "haver"
    if compact.startswith("lightget") or compact.startswith("lightwalkget") or compact.startswith("lightthrow"):
        return _LIGHT_ITEM_FALLBACKS, "haver"
    if compact.startswith("heavyget") or compact.startswith("heavywalk") or compact.startswith("heavythrow"):
        return _HEAVY_ITEM_FALLBACKS, "throw"
    if compact.startswith("magicpot"):
        return ("magicpot",), "haver"
    if compact.startswith("specialflag"):
        return ("specialflag",), "haver"
    if compact in _GENERIC_HOLD_ITEM_MOTIONS:
        return _LIGHT_ITEM_FALLBACKS, "haver"

    return (), "haver"


def item_candidates_for_motion(
    action_name: str,
    *,
    swing_item: str = "beamsword",
    shoot_item: str = "raygun",
) -> tuple[str, ...]:
    """Return ordered candidate Smash Ultimate ``item/<folder>`` names for an animation."""
    candidates, _attach = item_plan_for_motion(
        action_name, swing_item=swing_item, shoot_item=shoot_item
    )
    return candidates


def item_for_motion(
    action_name: str,
    *,
    swing_item: str = "beamsword",
    shoot_item: str = "raygun",
) -> str | None:
    """Return the primary Smash Ultimate ``item/<folder>`` name for an item animation, or None."""
    candidates = item_candidates_for_motion(
        action_name, swing_item=swing_item, shoot_item=shoot_item
    )
    return candidates[0] if candidates else None


def victim_motion_for_action(action_name: str) -> tuple[str, bool] | None:
    """Return ``(victim_motion_stem, is_throw)`` for grab/throw animations, or None."""
    compact = normalize_motion_name(action_name)
    return _VICTIM_MOTIONS.get(compact)


def resolve_dump_roots(raw_path: str) -> list[Path]:
    """Return candidate Smash Ultimate dump roots (including ``romfs``/``data`` if present).

    For a ``data.arc`` it's the folder its files are extracted to, so ``_fetch`` a folder of it
    before looking inside.
    """
    if not raw_path:
        return []
    arc_root = game_files.arc_root(raw_path)
    if arc_root is not None:
        return [arc_root]
    expanded = os.path.expanduser(bpy.path.abspath(raw_path).strip())
    if not expanded:
        return []
    base = Path(expanded)
    if not base.is_dir():
        return []
    roots = [base]
    for sub in ("romfs", "data"):
        candidate = base / sub
        if candidate.is_dir() and candidate not in roots:
            roots.append(candidate)
    return roots


def _has_importable_model_files(folder: Path) -> bool:
    if not folder.is_dir():
        return False
    try:
        names = [entry.name.lower() for entry in folder.iterdir() if entry.is_file()]
    except OSError:
        return False
    return all(
        any(name.endswith(suffix) for name in names)
        for suffix in (".numdlb", ".numshb", ".nusktb", ".numatb")
    )


def _pick_costume_dir(body_dir: Path, prefer: str = "c00", *, require_model: bool = False) -> Path | None:
    if not body_dir.is_dir():
        return None
    preferred = body_dir / prefer
    if preferred.is_dir() and (not require_model or _has_importable_model_files(preferred)):
        return preferred
    try:
        subs = sorted(
            (entry for entry in body_dir.iterdir() if entry.is_dir() and _C_SLOT_RE.match(entry.name)),
            key=lambda p: p.name.casefold(),
        )
    except OSError:
        return None
    for sub in subs:
        if not require_model or _has_importable_model_files(sub):
            return sub
    return None


def resolve_item_model_dir(dump_path: str, item_folder: str) -> Path | None:
    """Locate an item's model folder in the game dump (prefers ``model/body/c00``)."""
    for root in resolve_dump_roots(dump_path):
        model_root = root / "item" / item_folder / "model"
        _fetch(model_root, recursive=True)
        if not model_root.is_dir():
            continue
        # Prefer standard body/c00, then normal/c00, then any model part subfolder.
        for part_name in ("body", "normal"):
            found = _pick_costume_dir(model_root / part_name, "c00", require_model=True)
            if found is not None:
                return found
            direct_part = model_root / part_name
            if _has_importable_model_files(direct_part):
                return direct_part
        # Direct model files or cXX slots inside model/.
        found = _pick_costume_dir(model_root, "c00", require_model=True)
        if found is not None:
            return found
        if _has_importable_model_files(model_root):
            return model_root
        try:
            subdirs = sorted(
                (entry for entry in model_root.iterdir() if entry.is_dir()),
                key=lambda p: p.name.casefold(),
            )
        except OSError:
            subdirs = []
        for sub in subdirs:
            found = _pick_costume_dir(sub, "c00", require_model=True)
            if found is not None:
                return found
            if _has_importable_model_files(sub):
                return sub
    return None


def resolve_first_item_model(
    dump_path: str, candidates: tuple[str, ...]
) -> tuple[str, Path] | None:
    """Return ``(item_folder, model_dir)`` for the first candidate present in the game dump."""
    for folder in candidates:
        model_dir = resolve_item_model_dir(dump_path, folder)
        if model_dir is not None:
            return folder, model_dir
    return None


def resolve_fighter_body(dump_path: str, fighter: str) -> tuple[Path, Path | None] | None:
    """Locate ``fighter/<fighter>/model/body/c00`` and its matching motion folder in the dump."""
    fighter_clean = fighter.strip().lower()
    if not fighter_clean:
        return None
    roots = resolve_dump_roots(dump_path)
    model_dir = None
    for root in roots:
        body_dir = root / "fighter" / fighter_clean / "model" / "body"
        _fetch(body_dir / "c00")
        model_dir = _pick_costume_dir(body_dir, "c00", require_model=True)
        if model_dir is not None:
            break
    if model_dir is None:
        return None

    motion_dir = None
    for root in roots:
        body_dir = root / "fighter" / fighter_clean / "motion" / "body"
        _fetch(body_dir / "c00")
        motion_dir = _pick_costume_dir(body_dir, "c00", require_model=False)
        if motion_dir is not None:
            break
    return model_dir, motion_dir


def find_victim_motion_file(motion_dir: Path | None, victim_motion: str) -> Path | None:
    """Find ``<3-char prefix><victim_motion>.nuanmb`` (or exact ``<victim_motion>.nuanmb``).

    The exact length check prefers ``e01thrownf.nuanmb`` over ``e01thrownbigf.nuanmb``.
    """
    if motion_dir is None or not motion_dir.is_dir():
        return None
    target = victim_motion.lower()
    prefixed: list[Path] = []
    exact: list[Path] = []
    try:
        entries = list(motion_dir.iterdir())
    except OSError:
        return None
    for entry in entries:
        if not entry.is_file():
            continue
        name = entry.name.lower()
        if not name.endswith(".nuanmb"):
            continue
        stem = name[:-7]
        if len(stem) == len(target) + 3 and stem.endswith(target):
            prefixed.append(entry)
        elif stem == target:
            exact.append(entry)
    if prefixed:
        prefixed.sort(key=lambda p: p.name.casefold())
        return prefixed[0]
    if exact:
        exact.sort(key=lambda p: p.name.casefold())
        return exact[0]
    return None


def _infer_fighter_name(armature: bpy.types.Object) -> str | None:
    folder_raw = armature.get("sub_smash_model_folder") or (
        armature.data.get("sub_smash_model_folder") if armature.data else None
    )
    if not folder_raw:
        return None
    parts = [p.lower() for p in Path(str(folder_raw)).parts]
    for index, part in enumerate(parts):
        if part == "fighter" and index + 1 < len(parts):
            return parts[index + 1]
    return None


def _get_or_create_preview_collection(scene: bpy.types.Scene) -> bpy.types.Collection:
    col = bpy.data.collections.get(PREVIEW_COLLECTION_NAME)
    if col is None:
        col = bpy.data.collections.new(PREVIEW_COLLECTION_NAME)
    if col.name not in scene.collection.children:
        scene.collection.children.link(col)
    return col


def _set_tree_hidden(armature: bpy.types.Object, hidden: bool) -> bool:
    """Hide or unhide an armature and its child meshes. Returns True if visibility changed."""
    changed = False
    targets = [armature] + [obj for obj in armature.children_recursive if obj.type == "MESH"]
    for obj in targets:
        if obj.hide_viewport != hidden:
            obj.hide_viewport = hidden
            changed = True
        if obj.hide_render != hidden:
            obj.hide_render = hidden
            changed = True
        try:
            if obj.hide_get() != hidden:
                obj.hide_set(hidden)
                changed = True
        except RuntimeError:
            pass
    return changed


def _find_cached_preview_armature(
    scene: bpy.types.Scene, role: str, key: str, owner_name: str
) -> bpy.types.Object | None:
    for obj in scene.objects:
        if (
            obj.type == "ARMATURE"
            and obj.get(PREVIEW_MANAGED_KEY)
            and obj.get(PREVIEW_ROLE_KEY) == role
            and obj.get(PREVIEW_KEY_PROP) == key
            and obj.get(PREVIEW_OWNER_KEY) == owner_name
        ):
            return obj
    return None


def _tag_preview_tree(
    armature: bpy.types.Object, role: str, key: str, owner_name: str
) -> None:
    for obj in [armature] + list(armature.children_recursive):
        obj[PREVIEW_MANAGED_KEY] = True
        obj[PREVIEW_ROLE_KEY] = role
        obj[PREVIEW_KEY_PROP] = key
        obj[PREVIEW_OWNER_KEY] = owner_name


def resolve_item_scale(dump_path: str, item_folder: str) -> float:
    """Return the item's in-game ``scale`` from ``item/common/param/param.prc`` (default 1.0)."""
    roots = resolve_dump_roots(dump_path)
    if not roots:
        return 1.0
    cache_key = str(roots[0])
    scales = _item_scale_cache.get(cache_key)
    if scales is None:
        scales = {}
        for root in roots:
            _fetch(root / "item" / "common" / "param")
        prc_path = next(
            (r / "item" / "common" / "param" / "param.prc" for r in roots if (r / "item" / "common" / "param" / "param.prc").is_file()),
            None,
        )
        if prc_path is not None:
            try:
                from ...dependencies import pyprc

                param = pyprc.param(str(prc_path))
                h_name = pyprc.hash("name_hash")
                h_scale = pyprc.hash("scale")
                top = list(param)
                if top:
                    _, params_list = top[0]
                    for entry in list(params_list):
                        name_h = None
                        sc = None
                        for k, v in list(entry):
                            if k == h_name and v.type == pyprc.PARAM_TYPE_HASH:
                                name_h = v.value
                            elif k == h_scale and v.type == pyprc.PARAM_TYPE_FLOAT:
                                sc = float(v.value)
                        if name_h is not None and sc is not None and sc > 0.0:
                            scales[name_h] = sc
            except Exception:
                scales = {}
        _item_scale_cache[cache_key] = scales

    if not scales:
        return 1.0
    try:
        from ...dependencies import pyprc

        val = scales.get(pyprc.hash(item_folder.lower()))
        if val is not None and val > 0.0:
            return float(val)
    except Exception:
        pass
    return 1.0


def _ensure_item_anchor(
    scene: bpy.types.Scene,
    collection: bpy.types.Collection,
    item_arma: bpy.types.Object,
    fighter: bpy.types.Object,
    haver_bone_name: str,
    item_folder: str,
    item_scale: float = 1.0,
) -> bpy.types.Object:
    anchor_name = item_arma.get(PREVIEW_ANCHOR_NAME_KEY)
    anchor = bpy.data.objects.get(anchor_name) if anchor_name else None
    if anchor is None or anchor.type != "EMPTY":
        anchor = bpy.data.objects.new(f"SUB Preview Grip ({item_folder})", None)
        anchor.empty_display_type = "PLAIN_AXES"
        anchor.empty_display_size = 0.001
        collection.objects.link(anchor)
    elif collection not in anchor.users_collection:
        collection.objects.link(anchor)

    anchor[PREVIEW_MANAGED_KEY] = True
    anchor[PREVIEW_ROLE_KEY] = "item_anchor"
    anchor[PREVIEW_KEY_PROP] = item_folder
    anchor[PREVIEW_OWNER_KEY] = fighter.name
    # Keep hide_viewport=False so Blender's depsgraph always evaluates the anchor's constraints!
    anchor.hide_viewport = False
    anchor.hide_render = True
    anchor.hide_select = True
    try:
        anchor.hide_set(True)
    except RuntimeError:
        pass

    loc = anchor.constraints.get(_LOC_CONSTRAINT)
    if loc is None or loc.type != "COPY_LOCATION":
        if loc is not None:
            anchor.constraints.remove(loc)
        loc = anchor.constraints.new("COPY_LOCATION")
        loc.name = _LOC_CONSTRAINT
    loc.target = fighter
    loc.subtarget = haver_bone_name
    loc.target_space = "WORLD"
    loc.owner_space = "WORLD"

    rot = anchor.constraints.get(_ROT_CONSTRAINT)
    if rot is None or rot.type != "COPY_ROTATION":
        if rot is not None:
            anchor.constraints.remove(rot)
        rot = anchor.constraints.new("COPY_ROTATION")
        rot.name = _ROT_CONSTRAINT
    rot.target = fighter
    rot.subtarget = haver_bone_name
    rot.target_space = "WORLD"
    rot.owner_space = "WORLD"

    # Follow object-level scale of the fighter, but ignore animated bone scale on HaveR.
    scl = anchor.constraints.get(_SCALE_CONSTRAINT)
    if scl is None or scl.type != "COPY_SCALE":
        if scl is not None:
            anchor.constraints.remove(scl)
        scl = anchor.constraints.new("COPY_SCALE")
        scl.name = _SCALE_CONSTRAINT
    scl.target = fighter
    scl.subtarget = ""
    scl.target_space = "WORLD"
    scl.owner_space = "WORLD"

    grip_names = ("have", "ride", "throw", "seat") if item_folder in ("dragoonset", "dragoon", "warpstar") else ("have",)
    have_bone = None
    for grip_name in grip_names:
        have_bone = next(
            (b for b in item_arma.data.bones if b.name.casefold() == grip_name),
            None,
        )
        if have_bone is not None:
            break
    grip_matrix = have_bone.matrix_local.copy() if have_bone is not None else _DEFAULT_GRIP_MATRIX.copy()

    item_arma.parent = anchor
    item_arma.matrix_parent_inverse = Matrix.Identity(4)
    scale_mat = Matrix.Diagonal((item_scale, item_scale, item_scale, 1.0))
    item_arma.matrix_basis = scale_mat @ grip_matrix.inverted()
    item_arma[PREVIEW_ANCHOR_NAME_KEY] = anchor.name
    return anchor


def _sync_item_for_fighter(
    context: bpy.types.Context,
    scene: bpy.types.Scene,
    fighter: bpy.types.Object,
    item_candidates: tuple[str, ...],
    attach_bone_key: str,
    dump_path: str,
) -> tuple[bool, str]:
    """Show/load the best matching item for ``fighter`` and hide other items owned by ``fighter``."""
    changed = False
    note = ""

    def hide_owned_items(keep_key: str | None = None) -> bool:
        did_hide = False
        for obj in scene.objects:
            if (
                obj.type == "ARMATURE"
                and obj.get(PREVIEW_MANAGED_KEY)
                and obj.get(PREVIEW_ROLE_KEY) == "item"
                and obj.get(PREVIEW_OWNER_KEY) == fighter.name
                and obj.get(PREVIEW_KEY_PROP) != keep_key
            ):
                if _set_tree_hidden(obj, True):
                    did_hide = True
        return did_hide

    if not item_candidates:
        if hide_owned_items(None):
            changed = True
        return changed, note

    attach_bone = throw_preview.find_bone(fighter, attach_bone_key)
    if attach_bone is None and attach_bone_key != "haver":
        attach_bone = throw_preview.find_bone(fighter, "haver")
    if attach_bone is None:
        if hide_owned_items(None):
            changed = True
        return changed, f"Held item '{item_candidates[0]}': fighter has no {attach_bone_key} bone."

    # Pick the first candidate already cached or available in the game dump.
    item_folder = None
    item_arma = None
    model_dir = None
    for candidate in item_candidates:
        cached = _find_cached_preview_armature(scene, "item", candidate, fighter.name)
        if cached is not None:
            item_folder = candidate
            item_arma = cached
            break
        resolved = resolve_item_model_dir(dump_path, candidate)
        if resolved is not None:
            item_folder = candidate
            model_dir = resolved
            break

    if item_folder is None:
        if hide_owned_items(None):
            changed = True
        primary = item_candidates[0]
        return changed, f"Held item: item/{primary}/model not found in Game Dump."

    if hide_owned_items(item_folder):
        changed = True

    col = _get_or_create_preview_collection(scene)
    if item_arma is None:
        from ..model.import_model import import_model_folder_silent

        item_arma, _meshes = import_model_folder_silent(
            context,
            model_dir,
            target_collection=col,
            armature_name=f"SUB Preview Item ({item_folder})",
        )
        if item_arma is None:
            return changed, f"Held item: failed to import item/{item_folder}."
        _tag_preview_tree(item_arma, "item", item_folder, fighter.name)
        changed = True

    item_scale = resolve_item_scale(dump_path, item_folder)
    _ensure_item_anchor(scene, col, item_arma, fighter, attach_bone.name, item_folder, item_scale=item_scale)
    if _set_tree_hidden(item_arma, False):
        changed = True
    return changed, f"Showing item: {item_folder}"


def _has_manual_thrown_partner(scene: bpy.types.Scene, fighter: bpy.types.Object) -> bool:
    for obj in scene.objects:
        if (
            obj.type == "ARMATURE"
            and not is_preview_object(obj)
            and getattr(obj, "sub_make_thrown", False)
            and getattr(obj, "sub_thrown_attacker", None) == fighter
        ):
            return True
    return False


def _find_cached_victim_action(victim_fighter: str, anim_path: Path) -> bpy.types.Action | None:
    target_path = str(anim_path.resolve())
    for action in bpy.data.actions:
        if (
            action.get(PREVIEW_ACTION_SOURCE_KEY) == target_path
            and action.get(PREVIEW_ACTION_VICTIM_KEY) == victim_fighter
            and not action.name.endswith(" SAP Data")
        ):
            return action
    return None


def _assign_victim_animation(
    context: bpy.types.Context,
    scene: bpy.types.Scene,
    victim: bpy.types.Object,
    victim_fighter: str,
    anim_path: Path,
) -> bool:
    """Import (once) and assign ``anim_path`` onto ``victim`` without disturbing user state."""
    from . import import_anim

    cached = _find_cached_victim_action(victim_fighter, anim_path)
    if cached is not None:
        if victim.animation_data is None:
            victim.animation_data_create()
        if victim.animation_data.action != cached:
            # Sparse thrown clips & override_translation tracks omit channels; clear stale pose first.
            import_anim.reset_bones_to_rest_pose(victim)
            assign_action(victim.animation_data, cached)
            sap_action = bpy.data.actions.get(f"{victim.name} {cached.name} SAP Data")
            if sap_action is not None and victim.data is not None:
                data_anim = victim.data.animation_data_create()
                assign_action(data_anim, sap_action)
            return True
        return False

    view_layer = context.view_layer
    old_active = view_layer.objects.active
    old_selected = tuple(context.selected_objects)
    old_mode = old_active.mode if old_active is not None else "OBJECT"
    old_frame_start = scene.frame_start
    old_frame_end = scene.frame_end
    old_frame_current = scene.frame_current
    old_auto_key = scene.tool_settings.use_keyframe_insert_auto

    try:
        scene.tool_settings.use_keyframe_insert_auto = False
        if old_active is not None and old_mode != "OBJECT":
            bpy.ops.object.mode_set(mode="OBJECT", toggle=False)
        for obj in list(context.selected_objects):
            obj.select_set(False)
        victim.select_set(True)
        view_layer.objects.active = victim

        import_anim.reset_bones_to_rest_pose(victim)
        with throw_preview.without_link(context, victim), import_anim._importing_anim_scope():
            import_anim._import_model_anim(
                context,
                str(anim_path),
                True,
                True,
                True,
                old_frame_start,
                armature_object=victim,
            )

        action = victim.animation_data.action if victim.animation_data else None
        if action is not None:
            resolved_path = str(anim_path.resolve())
            action[PREVIEW_ACTION_SOURCE_KEY] = resolved_path
            action[PREVIEW_ACTION_VICTIM_KEY] = victim_fighter
            action.use_fake_user = False
            sap_action = bpy.data.actions.get(f"{victim.name} {action.name} SAP Data")
            if sap_action is not None:
                sap_action[PREVIEW_ACTION_SOURCE_KEY] = resolved_path
                sap_action[PREVIEW_ACTION_VICTIM_KEY] = victim_fighter
                sap_action.use_fake_user = False
        return True
    finally:
        scene.tool_settings.use_keyframe_insert_auto = old_auto_key
        scene.frame_start = old_frame_start
        scene.frame_end = old_frame_end
        scene.frame_set(old_frame_current)
        try:
            if context.object is not None and context.object.mode != "OBJECT":
                bpy.ops.object.mode_set(mode="OBJECT", toggle=False)
        except Exception:
            pass
        try:
            for obj in list(context.selected_objects):
                obj.select_set(False)
            for obj in old_selected:
                if obj is not None and obj.name in bpy.data.objects:
                    try:
                        obj.select_set(True)
                    except Exception:
                        pass
            if old_active is not None and old_active.name in bpy.data.objects:
                view_layer.objects.active = old_active
                if old_mode != "OBJECT":
                    bpy.ops.object.mode_set(mode=old_mode, toggle=False)
        except Exception:
            pass


def _raw_attacker_motion_folders(
    fighter: bpy.types.Object,
    scene: bpy.types.Scene | None = None,
) -> tuple[str, ...]:
    """Return raw, unverified animation folder strings for ``fighter`` without filesystem I/O."""
    raw_folders: list[str] = []
    try:
        from .import_anim import anim_folder_for_armature

        bound = anim_folder_for_armature(fighter)
        if bound:
            raw_folders.append(bound)
    except Exception:
        pass

    ssp = getattr(scene, "sub_scene_properties", None) if scene is not None else None
    if ssp is not None:
        primary = getattr(ssp, "animation_import_folder_path", "") or ""
        if primary:
            raw_folders.append(primary)
        for item in getattr(ssp, "animation_import_folders", ()):
            p = getattr(item, "path", "") or ""
            if p:
                raw_folders.append(p)
    return tuple(raw_folders)


def _attacker_motion_folders(
    fighter: bpy.types.Object,
    scene: bpy.types.Scene | None = None,
) -> list[Path]:
    """Return the main fighter's animation folder(s), deduplicated in priority order."""
    seen: set[str] = set()
    folders: list[Path] = []
    for raw in _raw_attacker_motion_folders(fighter, scene):
        expanded = os.path.expanduser(bpy.path.abspath(raw).strip())
        if not expanded:
            continue
        key = os.path.normcase(os.path.normpath(expanded))
        if key in seen:
            continue
        seen.add(key)
        path = Path(expanded)
        if path.is_dir():
            folders.append(path)
    return folders


def list_attacker_anim_files(
    fighter: bpy.types.Object | None,
    scene: bpy.types.Scene | None = None,
) -> list[Path]:
    """List ``.nuanmb`` / ``.rawanim`` files in the main fighter's animation folder(s).

    Thrown and capture animations are listed first, followed alphabetically by the rest.
    """
    if fighter is None:
        return []
    seen: set[str] = set()
    files: list[Path] = []
    for folder in _attacker_motion_folders(fighter, scene):
        try:
            entries = list(folder.iterdir())
        except OSError:
            continue
        for entry in entries:
            if not entry.is_file():
                continue
            if entry.suffix.lower() not in (".nuanmb", ".rawanim"):
                continue
            key = entry.name.lower()
            if key in seen:
                continue
            seen.add(key)
            files.append(entry)

    def _sort_key(p: Path) -> tuple[int, str]:
        low = p.stem.lower()
        priority = 0 if ("thrown" in low or "capture" in low) else 1
        return (priority, low)

    files.sort(key=_sort_key)
    return files


def _resolve_victim_anim_override(
    ssp: object | None,
    fighter: bpy.types.Object,
    scene: bpy.types.Scene | None = None,
) -> Path | None:
    raw = (getattr(ssp, "anim_preview_victim_anim", "") or "").strip() if ssp is not None else ""
    if not raw:
        return None
    direct = Path(os.path.expanduser(bpy.path.abspath(raw)))
    if direct.is_file():
        return direct
    target_name = direct.name.lower()
    for folder in _attacker_motion_folders(fighter, scene):
        candidate = folder / direct.name
        if candidate.is_file():
            return candidate
        try:
            for entry in folder.iterdir():
                if entry.is_file() and entry.name.lower() == target_name:
                    return entry
        except OSError:
            continue
    return None


def _resolve_victim_plan(
    dump_path: str,
    fighter: bpy.types.Object,
    victim_motion: str,
    is_throw: bool,
    preferred_victim: str,
    *,
    scene: bpy.types.Scene | None = None,
    override_anim_path: Path | None = None,
    allow_unanimated: bool = False,
) -> tuple[str, Path, Path | None, str] | None:
    """Return ``(victim_fighter, model_dir, anim_path, note_suffix)`` or None."""
    attacker_fighter = _infer_fighter_name(fighter)
    picked = (preferred_victim or "mario").strip().lower() or "mario"

    # Explicit user override from the main armature's animation folder wins;
    # otherwise prefer the main fighter's animation folder(s) for all victim animations
    # (throws and grabs alike), falling back to the victim's dump motion folder.
    attacker_anim_path = override_anim_path
    if attacker_anim_path is None:
        for folder in _attacker_motion_folders(fighter, scene):
            attacker_anim_path = find_victim_motion_file(folder, victim_motion)
            if attacker_anim_path is not None:
                break

    candidates: list[str] = []
    for name in (picked, "mario", attacker_fighter):
        if name and name not in candidates:
            candidates.append(name)

    fallback_model: tuple[str, Path, str] | None = None
    for candidate in candidates:
        resolved = resolve_fighter_body(dump_path, candidate)
        if resolved is None:
            continue
        model_dir, motion_dir = resolved
        if fallback_model is None:
            note = "" if candidate == picked else f" ({picked} not found, using {candidate})"
            fallback_model = (candidate, model_dir, note)
        anim_path = attacker_anim_path or find_victim_motion_file(motion_dir, victim_motion)
        if anim_path is None:
            continue
        note_suffix = ""
        if candidate != picked:
            note_suffix = f" ({picked} missing {victim_motion}, using {candidate})"
        return candidate, model_dir, anim_path, note_suffix

    if allow_unanimated and fallback_model is not None:
        candidate, model_dir, note_suffix = fallback_model
        return candidate, model_dir, None, note_suffix

    return None


def _sync_victim_for_fighter(
    context: bpy.types.Context,
    scene: bpy.types.Scene,
    fighter: bpy.types.Object,
    victim_info: tuple[str, bool] | None,
    dump_path: str,
    preferred_victim: str,
    *,
    override_anim_path: Path | None = None,
    allow_unanimated: bool = False,
) -> tuple[bool, str]:
    changed = False

    def hide_owned_victims(keep_key: str | None = None) -> bool:
        did_hide = False
        for obj in scene.objects:
            if (
                obj.type == "ARMATURE"
                and obj.get(PREVIEW_MANAGED_KEY)
                and obj.get(PREVIEW_ROLE_KEY) == "victim"
                and obj.get(PREVIEW_OWNER_KEY) == fighter.name
                and obj.get(PREVIEW_KEY_PROP) != keep_key
            ):
                if _set_tree_hidden(obj, True):
                    did_hide = True
        return did_hide

    if victim_info is None:
        if hide_owned_victims(None):
            changed = True
        return changed, ""

    victim_motion, is_throw = victim_info
    if _has_manual_thrown_partner(scene, fighter):
        if hide_owned_victims(None):
            changed = True
        return changed, "Throw victim: using existing manual thrown partner."

    if throw_preview.find_bone(fighter, "throw") is None:
        if hide_owned_victims(None):
            changed = True
        return changed, "Throw victim: fighter has no Throw bone."

    plan = _resolve_victim_plan(
        dump_path,
        fighter,
        victim_motion,
        is_throw,
        preferred_victim,
        scene=scene,
        override_anim_path=override_anim_path,
        allow_unanimated=allow_unanimated,
    )
    if plan is None:
        if hide_owned_victims(None):
            changed = True
        return changed, f"Throw victim: no fighter with body model and '{victim_motion}' found in Game Dump."

    victim_fighter, model_dir, anim_path, note_suffix = plan
    if hide_owned_victims(victim_fighter):
        changed = True

    victim_arma = _find_cached_preview_armature(scene, "victim", victim_fighter, fighter.name)
    col = _get_or_create_preview_collection(scene)
    if victim_arma is None:
        from ..model.import_model import import_model_folder_silent

        victim_arma, _meshes = import_model_folder_silent(
            context,
            model_dir,
            target_collection=col,
            armature_name=f"SUB Preview Victim ({victim_fighter})",
        )
        if victim_arma is None:
            return changed, f"Throw victim: failed to import fighter/{victim_fighter}."
        _tag_preview_tree(victim_arma, "victim", victim_fighter, fighter.name)
        if "sub_smash_model_folder" in victim_arma:
            del victim_arma["sub_smash_model_folder"]
        if victim_arma.data is not None and "sub_smash_model_folder" in victim_arma.data:
            del victim_arma.data["sub_smash_model_folder"]
        changed = True

    attacker_folders = _attacker_motion_folders(fighter, scene)
    if attacker_folders:
        try:
            from .import_anim import ANIM_FOLDER_KEY

            victim_arma[ANIM_FOLDER_KEY] = str(attacker_folders[0])
            if victim_arma.data is not None:
                victim_arma.data[ANIM_FOLDER_KEY] = str(attacker_folders[0])
        except Exception:
            pass

    if _set_tree_hidden(victim_arma, False):
        changed = True

    if getattr(victim_arma, "sub_thrown_attacker", None) != fighter:
        victim_arma.sub_thrown_attacker = fighter
    if not getattr(victim_arma, "sub_make_thrown", False):
        victim_arma.sub_make_thrown = True
    throw_preview.update_link(victim_arma, context)

    if anim_path is not None:
        if _assign_victim_animation(context, scene, victim_arma, victim_fighter, anim_path):
            changed = True
        return changed, f"Showing victim: {victim_fighter} ({anim_path.name}){note_suffix}"

    return changed, f"Showing victim: {victim_fighter}{note_suffix}"


def _hide_all_managed_objects(scene: bpy.types.Scene) -> bool:
    changed = False
    for obj in scene.objects:
        if obj.type == "ARMATURE" and obj.get(PREVIEW_MANAGED_KEY):
            if _set_tree_hidden(obj, True):
                changed = True
    return changed


def _notify_smash_viewport() -> None:
    try:
        from ..viewport.smash_viewport import invalidate_animation_state

        invalidate_animation_state(redraw=True)
    except Exception:
        pass


def _get_game_dump_folder(context: bpy.types.Context | None) -> str:
    try:
        return game_files.game_dump_path(context)
    except Exception:
        return ""


def _effective_action_name(fighter: bpy.types.Object) -> str:
    """Return the fighter's active animation name, resolving the base layer when Animation Layers / NLA is active."""
    anim = getattr(fighter, "animation_data", None)
    if anim is None:
        return ""

    candidates: list[str] = []
    try:
        from .layers import anim_layers_compat as layers

        base = layers.base_action(fighter)
        if base is not None and base.name not in candidates:
            candidates.append(base.name)
    except Exception:
        pass

    if anim.action is not None and anim.action.name not in candidates:
        candidates.append(anim.action.name)

    for track in getattr(anim, "nla_tracks", ()):
        if track.mute:
            continue
        for strip in track.strips:
            if not strip.mute and strip.action is not None and strip.action.name not in candidates:
                candidates.append(strip.action.name)

    for name in candidates:
        if item_plan_for_motion(name)[0] or victim_motion_for_action(name) is not None:
            return name
    return candidates[0] if candidates else ""


def on_auto_load_toggled(context: bpy.types.Context | None = None) -> None:
    """Handle explicit toggles of ``auto_load_anim_objects``."""
    ctx = context or bpy.context
    scene = getattr(ctx, "scene", None) if ctx is not None else None
    ssp = getattr(scene, "sub_scene_properties", None) if scene is not None else None
    if ssp is not None and not bool(getattr(ssp, "auto_load_anim_objects", False)):
        _forced_victim_actions.clear()
    clear_cache()
    sync_scene(ctx, force=True)


def sync_scene(context: bpy.types.Context | None = None, *, force: bool = False) -> bool:
    """Sync managed preview items and throw/grab victims for the active scene.

    Returns True if any preview object was loaded, hidden, unhidden, or updated.
    """
    global _syncing, _last_status_note, _last_disabled_clean
    if _syncing:
        return False
    ctx = context or bpy.context
    if ctx is None:
        return False
    scene = getattr(ctx, "scene", None)
    if scene is None:
        return False
    ssp = getattr(scene, "sub_scene_properties", None)
    if ssp is None:
        return False

    try:
        from .import_anim import is_importing_anim

        if is_importing_anim() and not force:
            return False
    except Exception:
        pass
    try:
        from ..swing.live_physics import is_sampling

        if is_sampling():
            return False
    except Exception:
        pass

    enabled = bool(getattr(ssp, "auto_load_anim_objects", False))
    if not enabled:
        if not _forced_victim_actions:
            if force or not _last_disabled_clean or _last_synced_state:
                _syncing = True
                try:
                    _last_synced_state.clear()
                    changed = _hide_all_managed_objects(scene)
                    _last_status_note = ""
                    _last_disabled_clean = True
                    if changed:
                        _notify_smash_viewport()
                    return changed
                finally:
                    _syncing = False
            return False

        # Auto-load is OFF, but one or more fighters have an explicitly loaded victim via
        # "Load Victim on Current Animation" / "Victim Anim": keep that victim visible while
        # the fighter stays on the same animation, and hide it as soon as the animation changes.
        dump_path = _get_game_dump_folder(ctx)
        victim_fighter = (getattr(ssp, "anim_preview_victim_fighter", "mario") or "mario").strip().lower()
        raw_override = (getattr(ssp, "anim_preview_victim_anim", "") or "").strip()
        fighters_by_name = {
            obj.name: obj
            for obj in scene.objects
            if obj.type == "ARMATURE" and not is_preview_object(obj)
        }

        forced_states: list[tuple[str, bpy.types.Object | None, str, bool, tuple | None]] = []
        needs_forced_work = force
        for fname, expected_action in list(_forced_victim_actions.items()):
            fighter = fighters_by_name.get(fname)
            if fighter is None:
                forced_states.append((fname, None, "", False, None))
                needs_forced_work = True
                continue
            action_name = _effective_action_name(fighter)
            still_forced = action_name == expected_action
            if not still_forced:
                forced_states.append((fname, fighter, action_name, False, None))
                needs_forced_work = True
                continue
            state_key = (
                "__FORCED_ONLY__",
                action_name,
                dump_path,
                victim_fighter,
                _raw_attacker_motion_folders(fighter, scene),
                raw_override,
            )
            forced_states.append((fname, fighter, action_name, True, state_key))
            if _last_synced_state.get(fname) != state_key:
                needs_forced_work = True

        if not needs_forced_work:
            return False

        _syncing = True
        try:
            any_changed = False
            # Hide any managed items since auto-load is off.
            for obj in scene.objects:
                if (
                    obj.type == "ARMATURE"
                    and obj.get(PREVIEW_MANAGED_KEY)
                    and obj.get(PREVIEW_ROLE_KEY) == "item"
                ):
                    if _set_tree_hidden(obj, True):
                        any_changed = True

            has_valid_dump = bool(resolve_dump_roots(dump_path))
            for fname, fighter, action_name, still_forced, state_key in forced_states:
                if not still_forced or fighter is None:
                    _forced_victim_actions.pop(fname, None)
                    _last_synced_state.pop(fname, None)
                    for obj in scene.objects:
                        if (
                            obj.type == "ARMATURE"
                            and obj.get(PREVIEW_MANAGED_KEY)
                            and obj.get(PREVIEW_ROLE_KEY) == "victim"
                            and obj.get(PREVIEW_OWNER_KEY) == fname
                        ):
                            if _set_tree_hidden(obj, True):
                                any_changed = True
                    continue

                if not force and _last_synced_state.get(fname) == state_key:
                    continue
                if not has_valid_dump:
                    continue
                victim_info = victim_motion_for_action(action_name) if action_name else None
                if victim_info is None:
                    victim_info = ("capturewaithi", False)
                override_anim_path = _resolve_victim_anim_override(ssp, fighter, scene)
                victim_changed, victim_note = _sync_victim_for_fighter(
                    ctx,
                    scene,
                    fighter,
                    victim_info,
                    dump_path,
                    victim_fighter,
                    override_anim_path=override_anim_path,
                    allow_unanimated=True,
                )
                _last_synced_state[fname] = state_key
                if victim_note:
                    _last_status_note = victim_note
                if victim_changed:
                    any_changed = True

            if not _forced_victim_actions:
                _last_synced_state.clear()
                _last_disabled_clean = True
                _last_status_note = ""
            if any_changed:
                ctx.view_layer.update()
                _notify_smash_viewport()
            return any_changed
        finally:
            _syncing = False

    _last_disabled_clean = False
    dump_path = _get_game_dump_folder(ctx)
    show_items = bool(getattr(ssp, "anim_preview_load_items", True))
    show_victim = bool(getattr(ssp, "anim_preview_load_throws", True))
    victim_fighter = (getattr(ssp, "anim_preview_victim_fighter", "mario") or "mario").strip().lower()
    swing_item = (getattr(ssp, "anim_preview_swing_item", "beamsword") or "beamsword").strip().lower()
    shoot_item = (getattr(ssp, "anim_preview_shoot_item", "raygun") or "raygun").strip().lower()
    raw_override = (getattr(ssp, "anim_preview_victim_anim", "") or "").strip()

    fighters = [
        obj
        for obj in scene.objects
        if obj.type == "ARMATURE" and not is_preview_object(obj)
    ]

    # Fast in-memory check before any filesystem I/O (important on frequent depsgraph/msgbus events).
    fighter_states: list[tuple[bpy.types.Object, str, bool, tuple]] = []
    seen_fighters: set[str] = set()
    needs_work = force
    for fighter in fighters:
        seen_fighters.add(fighter.name)
        action_name = _effective_action_name(fighter)
        forced_here = fighter.name in _forced_victim_actions and _forced_victim_actions.get(fighter.name) == action_name
        if fighter.name in _forced_victim_actions and not forced_here:
            del _forced_victim_actions[fighter.name]
        state_key = (
            action_name,
            dump_path,
            show_items,
            show_victim,
            victim_fighter,
            swing_item,
            shoot_item,
            _raw_attacker_motion_folders(fighter, scene),
            raw_override,
            forced_here,
        )
        fighter_states.append((fighter, action_name, forced_here, state_key))
        if _last_synced_state.get(fighter.name) != state_key:
            needs_work = True

    if not needs_work and not any(stale not in seen_fighters for stale in _last_synced_state):
        return False

    if not resolve_dump_roots(dump_path):
        _last_status_note = "Set a valid Game Dump folder or data.arc to auto-load animation objects."
        if force:
            _syncing = True
            try:
                changed = _hide_all_managed_objects(scene)
                if changed:
                    _notify_smash_viewport()
                return changed
            finally:
                _syncing = False
        return False

    active_obj = getattr(ctx, "active_object", None)
    any_changed = False
    any_evaluated = False
    active_note = ""
    fallback_note = ""

    _syncing = True
    try:
        for fighter, action_name, forced_here, state_key in fighter_states:
            if not force and _last_synced_state.get(fighter.name) == state_key:
                continue
            any_evaluated = True
            override_anim_path = _resolve_victim_anim_override(ssp, fighter, scene)

            if show_items and action_name:
                item_candidates, attach_bone_key = item_plan_for_motion(
                    action_name, swing_item=swing_item, shoot_item=shoot_item
                )
            else:
                item_candidates, attach_bone_key = (), "haver"
            victim_info = victim_motion_for_action(action_name) if (show_victim and action_name) else None
            if victim_info is None and forced_here and show_victim:
                victim_info = ("capturewaithi", False)

            item_changed, item_note = _sync_item_for_fighter(
                ctx, scene, fighter, item_candidates, attach_bone_key, dump_path
            )
            victim_changed, victim_note = _sync_victim_for_fighter(
                ctx,
                scene,
                fighter,
                victim_info,
                dump_path,
                victim_fighter,
                override_anim_path=override_anim_path,
                allow_unanimated=forced_here,
            )

            _last_synced_state[fighter.name] = state_key
            if item_changed or victim_changed:
                any_changed = True

            combined = " | ".join(n for n in (item_note, victim_note) if n)
            if fighter == active_obj:
                active_note = combined
            elif combined and not fallback_note:
                fallback_note = combined

        # Clean up cached keys for deleted fighters and hide orphaned managed objects.
        for stale in list(_last_synced_state.keys()):
            if stale not in seen_fighters:
                del _last_synced_state[stale]
                any_evaluated = True
                for obj in scene.objects:
                    if (
                        obj.type == "ARMATURE"
                        and obj.get(PREVIEW_MANAGED_KEY)
                        and obj.get(PREVIEW_OWNER_KEY) == stale
                    ):
                        if _set_tree_hidden(obj, True):
                            any_changed = True

        if active_note:
            _last_status_note = active_note
        elif fallback_note:
            _last_status_note = fallback_note
        elif force or any_changed or any_evaluated:
            _last_status_note = ""

        if any_changed:
            ctx.view_layer.update()
            _notify_smash_viewport()
        return any_changed
    finally:
        _syncing = False


def clear_preview_objects(scene: bpy.types.Scene | None = None) -> int:
    """Remove all managed preview objects, cached preview actions, and empty collection."""
    global _last_status_note
    removed = 0
    managed_objs = [obj for obj in list(bpy.data.objects) if is_preview_object(obj)]
    datas_to_check = []
    materials_to_check = set()
    images_to_check = set()
    for obj in managed_objs:
        if obj.data is not None:
            datas_to_check.append(obj.data)
            if isinstance(obj.data, bpy.types.Mesh):
                for mat in obj.data.materials:
                    if mat is None:
                        continue
                    materials_to_check.add(mat)
                    node_tree = getattr(mat, "node_tree", None)
                    if node_tree is not None:
                        for node in node_tree.nodes:
                            img = getattr(node, "image", None)
                            if img is not None:
                                images_to_check.add(img)
        bpy.data.objects.remove(obj, do_unlink=True)
        removed += 1

    for data in datas_to_check:
        if data.users != 0:
            continue
        if isinstance(data, bpy.types.Armature):
            bpy.data.armatures.remove(data)
        elif isinstance(data, bpy.types.Mesh):
            bpy.data.meshes.remove(data)

    for mat in materials_to_check:
        try:
            if mat.users == 0:
                bpy.data.materials.remove(mat)
        except ReferenceError:
            pass

    for img in images_to_check:
        try:
            if img.users == 0:
                bpy.data.images.remove(img)
        except ReferenceError:
            pass

    for action in list(bpy.data.actions):
        if action.get(PREVIEW_ACTION_SOURCE_KEY) and action.users == 0:
            bpy.data.actions.remove(action)

    col = bpy.data.collections.get(PREVIEW_COLLECTION_NAME)
    if col is not None and not col.objects and not col.children:
        bpy.data.collections.remove(col)

    _last_synced_state.clear()
    _forced_victim_actions.clear()
    _last_status_note = ""
    if removed > 0:
        _notify_smash_viewport()
    return removed


def _deferred_sync():
    global _sync_timer_scheduled
    _sync_timer_scheduled = False
    try:
        ctx = bpy.context
        if ctx is not None and ctx.mode in {"OBJECT", "POSE"}:
            sync_scene(ctx)
    except Exception:
        pass
    return None


def schedule_sync(context: bpy.types.Context | None = None) -> None:
    """Defer ``sync_scene`` onto a Blender timer so depsgraph/msgbus callbacks stay safe."""
    global _sync_timer_scheduled
    if _syncing or _sync_timer_scheduled:
        return
    ctx = context or bpy.context
    if ctx is None:
        return
    scene = getattr(ctx, "scene", None)
    if scene is None:
        return
    ssp = getattr(scene, "sub_scene_properties", None)
    if ssp is None:
        return

    enabled = bool(getattr(ssp, "auto_load_anim_objects", False))
    if not enabled:
        if not _forced_victim_actions:
            if _last_disabled_clean and not _last_synced_state:
                return
        else:
            dump_path = _get_game_dump_folder(ctx)
            victim_fighter = (getattr(ssp, "anim_preview_victim_fighter", "mario") or "mario").strip().lower()
            raw_override = (getattr(ssp, "anim_preview_victim_anim", "") or "").strip()
            fighters_by_name = {
                obj.name: obj
                for obj in scene.objects
                if obj.type == "ARMATURE" and not is_preview_object(obj)
            }
            changed = False
            for fname, expected_action in _forced_victim_actions.items():
                fighter = fighters_by_name.get(fname)
                if fighter is None:
                    changed = True
                    break
                action_name = _effective_action_name(fighter)
                if action_name != expected_action:
                    changed = True
                    break
                state_key = (
                    "__FORCED_ONLY__",
                    action_name,
                    dump_path,
                    victim_fighter,
                    _raw_attacker_motion_folders(fighter, scene),
                    raw_override,
                )
                if _last_synced_state.get(fname) != state_key:
                    changed = True
                    break
            if not changed:
                return
    else:
        dump_path = _get_game_dump_folder(ctx)
        show_items = bool(getattr(ssp, "anim_preview_load_items", True))
        show_victim = bool(getattr(ssp, "anim_preview_load_throws", True))
        victim_fighter = (getattr(ssp, "anim_preview_victim_fighter", "mario") or "mario").strip().lower()
        swing_item = (getattr(ssp, "anim_preview_swing_item", "beamsword") or "beamsword").strip().lower()
        shoot_item = (getattr(ssp, "anim_preview_shoot_item", "raygun") or "raygun").strip().lower()
        raw_override = (getattr(ssp, "anim_preview_victim_anim", "") or "").strip()

        seen_fighters: set[str] = set()
        changed = False
        for fighter in scene.objects:
            if fighter.type != "ARMATURE" or is_preview_object(fighter):
                continue
            seen_fighters.add(fighter.name)
            action_name = _effective_action_name(fighter)
            forced_here = fighter.name in _forced_victim_actions and _forced_victim_actions.get(fighter.name) == action_name
            state_key = (
                action_name,
                dump_path,
                show_items,
                show_victim,
                victim_fighter,
                swing_item,
                shoot_item,
                _raw_attacker_motion_folders(fighter, scene),
                raw_override,
                forced_here,
            )
            if _last_synced_state.get(fighter.name) != state_key:
                changed = True
                break
        if not changed and not any(stale not in seen_fighters for stale in _last_synced_state):
            return

    _sync_timer_scheduled = True
    try:
        bpy.app.timers.register(_deferred_sync, first_interval=0.0)
    except Exception:
        _sync_timer_scheduled = False


def _on_action_change_msgbus(*_args):
    try:
        ctx = bpy.context
        if ctx is not None and ctx.mode in {"OBJECT", "POSE"}:
            schedule_sync(ctx)
    except Exception:
        pass


def _subscribe_action_changes():
    try:
        bpy.msgbus.clear_by_owner(_msgbus_owner)
        bpy.msgbus.subscribe_rna(
            key=(bpy.types.AnimData, "action"),
            owner=_msgbus_owner,
            args=(),
            notify=_on_action_change_msgbus,
        )
    except Exception:
        pass


def _unsubscribe_action_changes():
    try:
        bpy.msgbus.clear_by_owner(_msgbus_owner)
    except Exception:
        pass


@bpy.app.handlers.persistent
def _on_load_post(_dummy):
    _forced_victim_actions.clear()
    clear_cache()
    _subscribe_action_changes()


def load_victim_on_current_animation(context: bpy.types.Context | None = None) -> tuple[bool, str]:
    """Load and attach the victim fighter onto the active fighter for its current animation.

    Works for both standard grab/throw animations and custom/non-throw animations,
    even when ``auto_load_anim_objects`` is disabled.
    """
    global _syncing, _last_status_note, _last_disabled_clean
    ctx = context or bpy.context
    if ctx is None or getattr(ctx, "scene", None) is None:
        return False, "No active scene."
    scene = ctx.scene
    ssp = getattr(scene, "sub_scene_properties", None)
    if ssp is None:
        return False, "Missing scene properties."

    dump_path = _get_game_dump_folder(ctx)
    if not resolve_dump_roots(dump_path):
        note = "Set a valid Game Dump folder or data.arc to load a victim."
        _last_status_note = note
        return False, note

    fighter = getattr(ctx, "active_object", None)
    if fighter is None or fighter.type != "ARMATURE" or is_preview_object(fighter):
        fighter = next(
            (obj for obj in scene.objects if obj.type == "ARMATURE" and not is_preview_object(obj)),
            None,
        )
    if fighter is None:
        note = "Select a fighter armature to load a victim onto."
        _last_status_note = note
        return False, note

    victim_fighter = (getattr(ssp, "anim_preview_victim_fighter", "mario") or "mario").strip().lower()
    action_name = _effective_action_name(fighter)
    victim_info = victim_motion_for_action(action_name) if action_name else None
    if victim_info is None:
        victim_info = ("capturewaithi", False)
    override_anim_path = _resolve_victim_anim_override(ssp, fighter, scene)

    _syncing = True
    try:
        changed, note = _sync_victim_for_fighter(
            ctx,
            scene,
            fighter,
            victim_info,
            dump_path,
            victim_fighter,
            override_anim_path=override_anim_path,
            allow_unanimated=True,
        )
        ok = note.startswith("Showing victim:")
        if ok:
            _forced_victim_actions[fighter.name] = action_name
            if bool(getattr(ssp, "auto_load_anim_objects", False)):
                _last_synced_state.pop(fighter.name, None)
            else:
                raw_override = (getattr(ssp, "anim_preview_victim_anim", "") or "").strip()
                _last_synced_state[fighter.name] = (
                    "__FORCED_ONLY__",
                    action_name,
                    dump_path,
                    victim_fighter,
                    _raw_attacker_motion_folders(fighter, scene),
                    raw_override,
                )
            _last_disabled_clean = False
        _last_status_note = note
        if changed:
            ctx.view_layer.update()
            _notify_smash_viewport()
        return ok, note
    finally:
        _syncing = False


def _active_main_fighter(context: bpy.types.Context | None) -> bpy.types.Object | None:
    if context is None or getattr(context, "scene", None) is None:
        return None
    fighter = getattr(context, "active_object", None)
    if fighter is not None and fighter.type == "ARMATURE" and not is_preview_object(fighter):
        return fighter
    return next(
        (obj for obj in context.scene.objects if obj.type == "ARMATURE" and not is_preview_object(obj)),
        None,
    )


def _victim_anim_enum_callback(self, context):
    global _victim_anim_enum_items
    items = [("__AUTO__", "Auto (Match Animation)", "Automatically match the grab/throw victim animation")]
    fighter = _active_main_fighter(context)
    scene = getattr(context, "scene", None) if context is not None else None
    for path in list_attacker_anim_files(fighter, scene):
        items.append((str(path), path.name, str(path)))
    _victim_anim_enum_items = items
    return _victim_anim_enum_items


class SUB_OP_pick_victim_anim(Operator):
    bl_idname = "sub.pick_victim_anim"
    bl_label = "Choose Victim Animation"
    bl_description = "Pick an animation from the main armature's animation folder to play on the victim"
    bl_property = "anim_file"
    bl_options = {"UNDO"}

    anim_file: bpy.props.EnumProperty(
        name="Victim Animation",
        items=_victim_anim_enum_callback,
    )

    def invoke(self, context, event):
        context.window_manager.invoke_search_popup(self)
        return {"RUNNING_MODAL"}

    def execute(self, context):
        ssp = getattr(context.scene, "sub_scene_properties", None)
        if ssp is None:
            return {"CANCELLED"}
        if self.anim_file == "__AUTO__":
            ssp.anim_preview_victim_anim = ""
        else:
            ssp.anim_preview_victim_anim = self.anim_file
            # Apply immediately onto the victim even if auto-load is off or on a custom animation.
            ok, note = load_victim_on_current_animation(context)
            if note:
                self.report({"INFO"} if ok else {"WARNING"}, note)
        return {"FINISHED"}


class SUB_OP_clear_victim_anim(Operator):
    bl_idname = "sub.clear_victim_anim"
    bl_label = "Reset Victim Animation to Auto"
    bl_description = "Clear the manual victim animation override and return to auto-matching"
    bl_options = {"UNDO"}

    def execute(self, context):
        ssp = getattr(context.scene, "sub_scene_properties", None)
        if ssp is not None:
            ssp.anim_preview_victim_anim = ""
        return {"FINISHED"}


class SUB_OP_load_victim_on_current_anim(Operator):
    bl_idname = "sub.load_victim_on_current_anim"
    bl_label = "Load Victim on Current Animation"
    bl_description = "Load the victim fighter from the Game Dump and attach it to the active fighter on the current animation"
    bl_options = {"UNDO"}

    def execute(self, context):
        ok, note = load_victim_on_current_animation(context)
        if note:
            self.report({"INFO"} if ok else {"WARNING"}, note)
        return {"FINISHED"} if ok else {"CANCELLED"}


class SUB_OP_refresh_anim_preview_objects(Operator):
    bl_idname = "sub.refresh_anim_preview_objects"
    bl_label = "Refresh Animation Objects"
    bl_description = "Re-check the active animation and load/update its related item or throw victim from the Game Dump"

    def execute(self, context):
        clear_cache()
        sync_scene(context, force=True)
        note = get_status_note()
        if note:
            self.report({"INFO"}, note)
        return {"FINISHED"}


class SUB_OP_clear_anim_preview_objects(Operator):
    bl_idname = "sub.clear_anim_preview_objects"
    bl_label = "Clear Preview Objects"
    bl_description = "Remove all auto-loaded item and throw victim preview objects from this blend file"
    bl_options = {"UNDO"}

    def execute(self, context):
        ssp = getattr(context.scene, "sub_scene_properties", None)
        if ssp is not None and getattr(ssp, "auto_load_anim_objects", False):
            ssp.auto_load_anim_objects = False
        count = clear_preview_objects(context.scene)
        self.report({"INFO"}, f"Removed {count} preview object(s).")
        return {"FINISHED"}


def register():
    bpy.utils.register_class(SUB_OP_pick_victim_anim)
    bpy.utils.register_class(SUB_OP_clear_victim_anim)
    bpy.utils.register_class(SUB_OP_load_victim_on_current_anim)
    bpy.utils.register_class(SUB_OP_refresh_anim_preview_objects)
    bpy.utils.register_class(SUB_OP_clear_anim_preview_objects)
    if _on_load_post not in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.append(_on_load_post)
    _subscribe_action_changes()


def unregister():
    global _sync_timer_scheduled
    _unsubscribe_action_changes()
    if bpy.app.timers.is_registered(_deferred_sync):
        bpy.app.timers.unregister(_deferred_sync)
    _sync_timer_scheduled = False
    if _on_load_post in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(_on_load_post)
    bpy.utils.unregister_class(SUB_OP_clear_anim_preview_objects)
    bpy.utils.unregister_class(SUB_OP_refresh_anim_preview_objects)
    bpy.utils.unregister_class(SUB_OP_load_victim_on_current_anim)
    bpy.utils.unregister_class(SUB_OP_clear_victim_anim)
    bpy.utils.unregister_class(SUB_OP_pick_victim_anim)
    clear_cache()
