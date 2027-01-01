"""Find what a stage folder holds. No Blender here, so tests can run it on any folder.

    <stage>/normal | battle/
        model/<set>/model.numdlb ...
        motion/<set>/<set>_00.nuanmb
        render/light/*.nuanmb, *.shpcanim, reflection_cubemap*.nutexb, render_param*.prc
        lut/color_grading_lut.nutexb
        param/*.stprm

Many stages have several looks: the areas of Castle Siege, the seasons of Yoshi's
Island, day and night. Their files are named after the look, in a different way in
every stage, so the names are reduced to a key they share: ``chara_s01``,
``reflection_cubemap_01`` and ``render_param_1`` are all look 1.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

FORMS = ("normal", "battle")
RENDER_KINDS = ("cubemap", "chara", "stage", "params", "light", "stprm")
# Looks are listed from the first of these that has more than one. The others
# (fighter light along a path, a light for every camera) don't change the stage.
_LOOK_KINDS = ("cubemap", "stage")

_KIND_NAMES = {
    "cubemap": re.compile(r"reflection_cubemap"),
    "chara": re.compile(r"chara(?![a-z])"),
    "stage": re.compile(r"stage(?![a-z])"),
    "params": re.compile(r"render_param"),
    "light": re.compile(r"light(?:_?set)?"),
}
_NUMBER = re.compile(r"(?:st|s)?0*(\d+)")
# Drawn only while the game changes to another stage (Stage Morph) or area, and ink that nobody shot yet.
_STARTS_HIDDEN = re.compile(r"(?:^|_)(?:transition|tsunagi|ink\d*)(?:_|$)")
_MODEL_AREA = re.compile(r"(?:^|_)s(\d\d)(?=_|$)")


@dataclass
class StageModel:
    name: str
    folder: Path
    motion: Path | None = None
    # The look this model belongs to, None when it is in all of them.
    area: int | str | None = None

    @property
    def starts_hidden(self) -> bool:
        return _STARTS_HIDDEN.search(self.name) is not None


@dataclass
class StageForm:
    """One playable form of a stage and everything found for it."""
    root: Path
    models: list[StageModel] = field(default_factory=list)
    # kind -> {look key: file}. The key is a number, a name, or "" for the plain file.
    files: dict = field(default_factory=dict)
    lut: Path | None = None
    looks: list = field(default_factory=list)

    @property
    def stage_name(self) -> str:
        return self.root.parent.name if self.root.name in FORMS else self.root.name

    @property
    def form_name(self) -> str:
        return self.root.name if self.root.name in FORMS else ""

    @property
    def render_dir(self) -> Path | None:
        path = self.root / "render"
        return path if path.is_dir() else None

    @property
    def has_lighting(self) -> bool:
        """Whether the render folder holds something. Stage params sit outside of it."""
        return any(found for kind, found in self.files.items() if kind != "stprm")

    def file_for(self, kind, look) -> Path | None:
        """The file of this kind for a look, or the one the stage uses by default."""
        found = self.files.get(kind) or {}
        for key in (look, "", 0, "default"):
            if key in found:
                return found[key]
        return next(iter(found.values()), None)

    def model_shown(self, model, look) -> bool:
        """False for the models of another area, which sit in the same place, and for what starts hidden."""
        if model.starts_hidden:
            return False
        if model.area is None or not self.looks:
            return True
        if isinstance(look, int) and all(other.area != look for other in self.models):
            return True
        return model.area == look


def look_key(stem, kind):
    """The look a file belongs to: a number, a name, or "" for the plain file."""
    match = _KIND_NAMES[kind].search(stem)
    if match is None:
        return stem
    before, after = stem[:match.start()].strip("_"), stem[match.end():].strip("_")
    if before:  # dark_chara, dark_light00
        return before
    if after.endswith("set"):
        after = after[:-3].rstrip("_")
    if kind == "light":
        # light00_bridge goes with chara_bridge.
        after = re.sub(r"^\d+_(?=\D)", "", after)
    return _number(after)


def _number(text):
    match = _NUMBER.fullmatch(text)
    return int(match.group(1)) if match else text


def look_label(form, look) -> str:
    if isinstance(look, int):
        areas = any(model.area is not None for model in form.models)
        return f"{'Area' if areas else 'Look'} {form.looks.index(look) + 1 if look in form.looks else look + 1}"
    text = re.sub(r"(?<=\d)(?=[^\W\d])", " ", str(look or "default"))
    return text.replace("_", " ").title()


def _sorted_files(folder, *suffixes):
    if not folder.is_dir():
        return []
    return sorted(p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in suffixes)


def grid_kind(stem):
    """"chara" or "stage" for the name of an ambient grid, None for any other name."""
    # "stage" can also be part of the look's name, so the end counts first.
    return next((k for k in ("chara", "stage") if re.search(rf"(^|_){k}$", stem)), None) \
        or next((k for k in ("chara", "stage") if stem.startswith(k)), None)


def light_files(render):
    return _sorted_files(Path(render) / "light", ".nuanmb")


def _render_files(render):
    files = {kind: {} for kind in RENDER_KINDS}
    for path in light_files(render):
        files["light"].setdefault(look_key(path.stem, "light"), path)
    for path in _sorted_files(render, ".shpcanim", ".shpc", ".nutexb", ".prc"):
        suffix, stem = path.suffix.lower(), path.stem
        if suffix == ".nutexb":
            kind = "cubemap" if "reflection_cubemap" in stem else None
        elif suffix == ".prc":
            kind = "params" if "render_param" in stem else None
        else:
            kind = grid_kind(stem)
        if kind is not None:
            files[kind].setdefault(look_key(stem, kind), path)
    params = _sorted_files(render.parent / "param", ".stprm")
    for path in params:
        match = re.search(r"_(\d+)$", path.stem) if len(params) > 1 else None
        files["stprm"].setdefault(int(match.group(1)) if match else "", path)
    for found in files.values():
        # A plain file next to numbered ones is the first: render_param, render_param_1.
        if "" in found and 0 not in found and any(isinstance(key, int) for key in found):
            found[0] = found[""]
    return files


def _looks(files):
    for kind in _LOOK_KINDS:
        found = files.get(kind) or {}
        keys = [key for key in found if not (key == "" and 0 in found)]
        if len(keys) > 1:
            first = {"": 0, "default": 0, 0: 0}
            return sorted(keys, key=lambda k: (first.get(k, 1), isinstance(k, str), k if isinstance(k, int) else 0, str(k)))
    return []


def _named_look(name, looks):
    """The look that is part of a model's name: far_plains_set is in "01plains"."""
    tokens = name.lower().split("_")
    best = None
    for look in looks:
        text = re.sub(r"^\d+(?=\D)", "", str(look).lower())
        words = [word.removesuffix("room") or word for word in text.split("_") if word]
        found = words and (text.replace("_", "") in tokens or all(
            any(token == word or (len(word) > 3 and token.startswith(word)) for token in tokens) for word in words))
        if found and (best is None or len(str(look)) > len(str(best))):
            best = look
    return best


def _assign_named_looks(models, looks):
    """Tell the models of each season, biome or room apart, when their names do."""
    names = [look for look in looks if isinstance(look, str) and look not in ("", "default")]
    if not names or any(model.area is not None for model in models):
        return
    found = {model.name: _named_look(model.name, names) for model in models if not model.starts_hidden}
    used = {look for look in found.values() if look is not None}
    if len(used) < 2 or len(used) * 2 < len(names):
        return
    # Rooms can have a code too: everything with w02 is in the room of running_water_w02.
    codes = {}
    for name, look in found.items():
        for code in re.findall(r"(?:^|_)([a-z]\d\d)(?=_|$)", name) if look is not None else ():
            codes.setdefault(code, set()).add(look)
    for model in models:
        model.area = found.get(model.name)
        if model.area is None and not model.starts_hidden:
            for code in re.findall(r"(?:^|_)([a-z]\d\d)(?=_|$)", model.name):
                if len(codes.get(code, ())) == 1:
                    model.area = next(iter(codes[code]))


def default_motion(model_folder, motion_root) -> Path | None:
    """The clip a model plays on its own: model.nuanmb, or the first of its motion folder."""
    own = model_folder / "model.nuanmb"
    if own.is_file():
        return own
    name = model_folder.name
    folder = motion_root / name
    clips = _sorted_files(folder, ".nuanmb")
    for stem in (f"{name}_00", name, name.removesuffix("_set"), f"{name.removesuffix('_set')}_00"):
        for clip in clips:
            if clip.stem.lower() == stem.lower():
                return clip
    return None


def _find_models(root):
    """Model folders below ``root``, in Ultimate Studio's order (it sorts by path)."""
    base = root / "model"
    found = []

    def walk(folder, depth):
        for child in sorted(p for p in folder.iterdir() if p.is_dir()):
            if any(child.glob("*.numdlb")) and any(child.glob("*.numshb")):
                found.append(child)
            elif depth < 2:
                walk(child, depth + 1)

    if base.is_dir():
        walk(base, 0)
    models = []
    for folder in found:
        match = _MODEL_AREA.search(folder.name)
        models.append(StageModel(
            folder.name, folder, default_motion(folder, root / "motion"),
            int(match.group(1)) if match else None))
    if len({m.area for m in models if m.area is not None}) < 2:
        for model in models:
            model.area = None
    return models


def _is_form(folder) -> bool:
    return (folder / "model").is_dir() or (folder / "render").is_dir()


def _stage_roots(folder):
    """Every stage form inside a stage, a mod or a folder of stages."""
    if _is_form(folder):
        return [folder]
    found = []

    def walk(current, depth):
        for child in sorted(p for p in current.iterdir() if p.is_dir()):
            if _is_form(child):
                found.append(child)
            elif depth < 3:
                walk(child, depth + 1)

    walk(folder, 0)
    # A mod can hold fighters too; those have a model folder but nothing for a stage.
    stages = [p for p in found if p.name in FORMS or (p / "render").is_dir()]
    return stages


def game_stages_dir(dump_roots) -> Path | None:
    """The stage folder of a game dump. The dump can also be set to that folder itself."""
    for root in map(Path, dump_roots):
        if (root / "stage").is_dir():
            return root / "stage"
        if root.name.lower() == "stage":
            return root
    return None


def game_stages(stages_dir, form="normal") -> list[str]:
    """The folder names of the stages that have models for this form."""
    if stages_dir is None:
        return []
    try:
        return sorted(p.name for p in Path(stages_dir).iterdir() if (p / form / "model").is_dir())
    except OSError:
        return []


def find_form(folder, form="normal") -> StageForm:
    """Read the stage in ``folder``, or the one that ``folder`` is a part of.

    Raises ValueError with a message for the user when there is no stage, or several.
    """
    folder = Path(folder)
    if not folder.is_dir():
        raise ValueError(f"Folder not found: {folder}")
    # The model, motion or render folder of a stage, or something in it.
    root = next((p for p in (folder, *folder.parents[:4]) if p.name in FORMS and _is_form(p)), None)
    if root is None:
        roots = _stage_roots(folder)
        if not roots and folder.name in ("model", "render", "motion") and _is_form(folder.parent):
            roots = [folder.parent]
        if not roots:
            raise ValueError(
                f"No stage in {folder}. Pick a stage folder, the one that has a normal or battle folder in it.")
        stages = sorted({p.parent if p.name in FORMS else p for p in roots})
        if len(stages) > 1:
            names = ", ".join(p.name for p in stages[:6]) + (", ..." if len(stages) > 6 else "")
            raise ValueError(f"{len(stages)} stages in this folder ({names}). Pick one of them.")
        root = next((p for p in roots if p.name == form), roots[0])
    form = read_render_folder(root / "render")
    form.models = _find_models(root)
    _assign_named_looks(form.models, form.looks)
    return form


def read_render_folder(render) -> StageForm:
    """The lighting files of a render folder and what belongs to them, without the models."""
    render = Path(render)
    files = _render_files(render)
    lut = render.parent / "lut" / "color_grading_lut.nutexb"
    return StageForm(render.parent, [], files, lut if lut.is_file() else None, _looks(files))
