"""Import and export a stage's whole render/ folder in one go.

    render/light/lightNN.nuanmb   light sets
    render/reflection_cubemap.nutexb
    render/chara.shpcanim, render/stage.shpcanim
    render/render_param.prc
    ../lut/color_grading_lut.nutexb   preview only, never written

Export copies every file you didn't change byte-for-byte and rewrites the rest.
"""
from __future__ import annotations

import shutil
from pathlib import Path

import bpy
from bpy.props import StringProperty
from bpy.types import Operator

from ..core.progress import BatchOperator, Progress, finish_steps
from . import cubemap, light_nuanmb, render_param, shpcanim

SHPC_ROLES = ("chara", "stage")
SHPC_ROLE_KEY = "sub_stage_shpc_role"


def resolve_render_folder(folder) -> Path:
    """Accept the render/ folder itself or the stage folder that contains it."""
    folder = Path(folder)
    if (folder / "light").is_dir() or (folder / "render_param.prc").is_file():
        return folder
    if (folder / "render").is_dir():
        return folder / "render"
    raise ValueError(f"{folder} has no light/ folder or render_param.prc. Pick a stage's render folder.")


def _shpc_root_for(context, role):
    for obj in context.scene.objects:
        if obj.get(shpcanim.ROOT_MARKER) and obj.get(SHPC_ROLE_KEY) == role:
            return obj
    return None


def import_render_folder(context, folder):
    """Load everything the folder has. Returns [(file name, "loaded" | "missing" | error text)]."""
    return finish_steps(_import_steps(context, folder))


def _import_steps(context, folder, modal=False):
    render = resolve_render_folder(folder)
    ssp = context.scene.sub_scene_properties
    lights = sorted((render / "light").glob("light*.nuanmb")) if (render / "light").is_dir() else []
    shpcs = [render / f"{role}.shpcanim" for role in SHPC_ROLES]
    cube = render / "reflection_cubemap.nutexb"
    params = render / "render_param.prc"
    lut = render.parent / "lut" / "color_grading_lut.nutexb"
    report = []

    steps = [*shpcs, *lights, cube, params, lut]
    with Progress(context, total=len(steps), label="Importing stage render folder", modal=modal, cancellable=True) as progress:
        done = 0

        # SH grids first: their import widens the scene range, and the light sets
        # set the range they need afterwards.
        for path, role in zip(shpcs, SHPC_ROLES):
            if not (yield from progress.before_item(done, path.name)):
                return report
            done += 1
            if not path.is_file():
                report.append((path.name, "missing"))
                continue
            try:
                root, _shan = shpcanim.import_shpcanim(context, str(path))
                root[SHPC_ROLE_KEY] = role
                report.append((path.name, "loaded"))
            except Exception as error:
                report.append((path.name, str(error)))

        first = None
        for path in lights:
            if not (yield from progress.before_item(done, path.name)):
                break
            done += 1
            try:
                collection, _count, _frames = light_nuanmb.import_stage_light(context, str(path), 1)
                first = first or collection
                report.append((f"light/{path.name}", "loaded"))
            except Exception as error:
                report.append((f"light/{path.name}", str(error)))
        if not lights:
            report.append(("light/", "missing"))
        if first is not None:
            light_nuanmb.set_active_light_set(context, first)
        if progress.cancel_requested:
            return report

        if not (yield from progress.before_item(done, cube.name)):
            return report
        done += 1
        if cube.is_file():
            try:
                cubemap.load_cubemap(context, cube)
                report.append((cube.name, "loaded"))
            except Exception as error:
                report.append((cube.name, str(error)))
        else:
            report.append((cube.name, "missing"))

        if not (yield from progress.before_item(done, params.name)):
            return report
        done += 1
        if params.is_file():
            try:
                render_param.load_render_params(context, params)
                report.append((params.name, "loaded"))
            except Exception as error:
                report.append((params.name, str(error)))
        else:
            report.append((params.name, "missing"))

        if not (yield from progress.before_item(done, lut.name)):
            return report
        done += 1
        cubemap.set_color_lut(context, lut if lut.is_file() else "")
        report.append(("../lut/" + lut.name, "loaded" if lut.is_file() else "missing"))
        progress.update(len(steps))

    ssp.stage_render_folder = str(render)
    ssp.last_stage_light_dir = str(render / "light")
    ssp.last_stage_shpc_dir = str(render)
    return report


def _copy(source, destination):
    if Path(source).resolve() != Path(destination).resolve():
        shutil.copyfile(source, destination)


def export_render_folder(context, folder):
    """Write the scene's stage lighting into ``folder``. Returns [(file name, "copied" | "written")]."""
    return finish_steps(_export_steps(context, folder))


def _export_steps(context, folder, modal=False):
    out = Path(folder)
    ssp = context.scene.sub_scene_properties
    sets = light_nuanmb.light_set_collections()
    roots = [(role, _shpc_root_for(context, role)) for role in SHPC_ROLES]
    roots = [(role, root) for role, root in roots if root is not None]
    cube = ssp.stage_cubemap_path
    has_params = bool(context.scene.sub_stage_render_params_source)
    total = len(sets) + len(roots) + bool(cube) + has_params
    if total == 0:
        raise ValueError("Nothing to export. Import a stage render folder first.")
    out.mkdir(parents=True, exist_ok=True)
    report = []

    with Progress(context, total=total, label="Exporting stage render folder", modal=modal, cancellable=True) as progress:
        done = 0
        if sets:
            (out / "light").mkdir(exist_ok=True)
        for collection in sets:
            name = f"{light_nuanmb.light_set_name(collection)}.nuanmb"
            if not (yield from progress.before_item(done, name)):
                return report
            done += 1
            path = out / "light" / name
            source = collection.get("sub_stage_light_source") or ""
            if source and Path(source).is_file() and not light_nuanmb.light_set_changed(context, collection):
                _copy(source, path)
                report.append((f"light/{name}", "copied"))
                continue
            light_nuanmb.export_stage_light(context, str(path), collection=collection)
            # The written file is now this set's unedited state.
            collection[light_nuanmb.SET_BASELINE_KEY] = light_nuanmb.light_set_digest(context, collection)
            report.append((f"light/{name}", "written"))

        for role, root in roots:
            name = f"{role}.shpcanim"
            if not (yield from progress.before_item(done, name)):
                return report
            done += 1
            path = out / name
            original = shpcanim.original_shpc_bytes(root)
            if original and not shpcanim.shpc_changed(root):
                path.write_bytes(original)
                report.append((name, "copied"))
            else:
                shpcanim.export_shpcanim(context, str(path), root=root)
                report.append((name, "written"))

        if cube:
            if not (yield from progress.before_item(done, "reflection_cubemap.nutexb")):
                return report
            done += 1
            if not Path(cube).is_file():
                raise ValueError(f"Reflection cube map is missing: {cube}")
            _copy(cube, out / "reflection_cubemap.nutexb")
            report.append(("reflection_cubemap.nutexb", "copied"))

        if has_params:
            if not (yield from progress.before_item(done, "render_param.prc")):
                return report
            done += 1
            report.append(("render_param.prc", render_param.export_render_params(context, out / "render_param.prc")))
        progress.update(total)
    return report


def _summary(report):
    good = {"loaded", "copied", "written"}
    parts = [f"{name}: {status}" for name, status in report]
    problems = [f"{name}: {status}" for name, status in report if status not in good | {"missing"}]
    return ", ".join(parts), problems


class _FolderPicker:
    directory: StringProperty(subtype="DIR_PATH")
    filter_folder: bpy.props.BoolProperty(default=True, options={"HIDDEN"})

    def invoke(self, context, event):
        folder = context.scene.sub_scene_properties.stage_render_folder
        if folder:
            self.directory = folder
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}


class SUB_OP_import_stage_render_folder(BatchOperator, Operator, _FolderPicker):
    bl_idname = "sub.import_stage_render_folder"
    bl_label = "Import Render Folder"
    bl_description = "Load a stage's render/ folder: every light set, the reflection cube map, both SH grids, render_param.prc and the color grading LUT"
    bl_options = {"REGISTER", "UNDO"}

    def batch_steps(self, context):
        try:
            report = yield from _import_steps(context, self.directory, getattr(self, '_batch_timer', None) is not None)
        except Exception as error:
            self.report({"ERROR"}, str(error))
            return {"CANCELLED"}
        if not report or not any(status != "missing" for _name, status in report):
            if report:
                self.report({"WARNING"}, _summary(report)[0])
            return {"CANCELLED"}
        text, problems = _summary(report)
        for problem in problems:
            self.report({"WARNING"}, problem)
        self.report({"INFO"}, text)
        return {"FINISHED"}


class SUB_OP_export_stage_render_folder(BatchOperator, Operator, _FolderPicker):
    bl_idname = "sub.export_stage_render_folder"
    bl_label = "Export Render Folder"
    bl_description = "Write the stage lighting to a render/ folder. Unchanged files are copied byte-for-byte; the color grading LUT is never written"
    bl_options = {"REGISTER"}

    def batch_steps(self, context):
        try:
            report = yield from _export_steps(context, self.directory, getattr(self, '_batch_timer', None) is not None)
        except Exception as error:
            self.report({"ERROR"}, str(error))
            return {"CANCELLED"}
        if not report:
            return {"CANCELLED"}
        written = sum(1 for _name, status in report if status == "written")
        self.report({"INFO"}, f"{written} written, {len(report) - written} copied. " + _summary(report)[0])
        return {"FINISHED"}


classes = (
    SUB_OP_import_stage_render_folder,
    SUB_OP_export_stage_render_folder,
)


def file_status(context):
    """[(label, icon)] for the panel checklist. Light sets are only hashed on export (it samples every frame)."""
    ssp = context.scene.sub_scene_properties
    rows = []
    for collection in light_nuanmb.light_set_collections():
        rows.append((f"light/{light_nuanmb.light_set_name(collection)}", "CHECKMARK"))
    for role in SHPC_ROLES:
        root = _shpc_root_for(context, role)
        if root is None:
            rows.append((f"{role}.shpcanim", "X"))
        else:
            rows.append((f"{role}.shpcanim", "MODIFIER" if shpcanim.shpc_changed(root) else "CHECKMARK"))
    rows.append(("reflection_cubemap", "CHECKMARK" if ssp.stage_cubemap_path else "X"))
    if context.scene.sub_stage_render_params_source:
        rows.append(("render_param.prc", "MODIFIER" if render_param.render_params_changed(context) else "CHECKMARK"))
    else:
        rows.append(("render_param.prc", "X"))
    rows.append(("color_grading_lut (preview)", "CHECKMARK" if ssp.stage_lut_path else "X"))
    return rows
