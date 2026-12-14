"""Apply the current armature deformation without consuming the live modifiers."""

from contextlib import ExitStack

import bpy
import numpy as np

from .armature_rolls import editable_armature


def _coordinates(points):
    coords = np.empty(len(points) * 3, dtype=np.float32)
    points.foreach_get("co", coords)
    return coords


def _restore_shared_mesh(obj, original):
    copy = obj.data
    obj.data = original
    bpy.data.meshes.remove(copy)


def _write_coordinates(mesh, arrays):
    mesh.vertices.foreach_set("co", arrays[0])
    if mesh.shape_keys:
        for block, values in zip(mesh.shape_keys.key_blocks, arrays[1:]):
            block.data.foreach_set("co", values)
    mesh.update()


def _deformed_coordinates(context, obj, rig):
    # Object.copy duplicates the modifier stack, including weights, masks and
    # preserve-volume settings. Apply only the matching copies on scratch data.
    scratch = obj.copy()
    mesh = obj.data.copy()
    try:
        scratch.data = mesh
        scratch.hide_viewport = False
        context.scene.collection.objects.link(scratch)
        for mod in list(scratch.modifiers):
            if mod.type != 'ARMATURE' or mod.object != rig:
                scratch.modifiers.remove(mod)
            else:
                mod.show_viewport = True

        # Blender cannot apply a modifier directly to a shape-keyed mesh.
        # Deform the basis and every key independently, retaining the live keys.
        keys = obj.data.shape_keys
        if keys:
            scratch.shape_key_clear()
        blocks = keys.key_blocks if keys else (None,)
        results = []
        with context.temp_override(object=scratch, active_object=scratch):
            for block in blocks:
                if block is not None:
                    mesh.vertices.foreach_set("co", _coordinates(block.data))
                    mesh.update()
                for mod in list(scratch.modifiers):
                    name = mod.name
                    if block is not None and block != blocks[-1]:
                        # Keep a copy for the next shape.
                        if 'FINISHED' not in bpy.ops.object.modifier_copy(modifier=name):
                            raise RuntimeError(f"Could not duplicate {name} on {obj.name}")
                    context.view_layer.update()
                    if 'FINISHED' not in bpy.ops.object.modifier_apply(modifier=name):
                        raise RuntimeError(f"Could not apply {name} on {obj.name}")
                results.append(_coordinates(mesh.vertices))
        return [results[0], *results] if keys else results
    finally:
        bpy.data.objects.remove(scratch, do_unlink=True)
        bpy.data.meshes.remove(mesh)


class SUB_OT_apply_pose_as_rest_pose(bpy.types.Operator):
    bl_idname = "sub.apply_pose_as_rest_pose"
    bl_label = "Apply Pose as Rest Pose"
    bl_description = ("Bake this armature's deformation into its child meshes and shape keys, "
                      "then make the whole pose the new rest pose. Keep the original modifiers")
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return editable_armature(context, cls) and context.active_object.data.pose_position == 'POSE'

    def execute(self, context):
        rig = context.active_object
        mode = rig.mode
        targets = [obj for obj in rig.children_recursive if obj.type == 'MESH'
                   and any(m.type == 'ARMATURE' and m.object == rig for m in obj.modifiers)]
        for obj in targets:
            if not obj.is_editable or not obj.data.is_editable:
                self.report({'ERROR'}, f"Cannot edit child mesh {obj.name}")
                return {'CANCELLED'}

        try:
            if mode != 'OBJECT':
                bpy.ops.object.mode_set(mode='OBJECT')
            # Undo mesh edits if a later modifier or the final pose apply fails.
            with ExitStack() as rollback:
                staged = [(obj, _deformed_coordinates(context, obj, rig)) for obj in targets]
                for obj, coords in staged:
                    mesh = obj.data
                    if mesh.users > 1:
                        obj.data = mesh.copy()
                        rollback.callback(_restore_shared_mesh, obj, mesh)
                    else:
                        original = [_coordinates(mesh.vertices)]
                        if mesh.shape_keys:
                            original.extend(_coordinates(k.data) for k in mesh.shape_keys.key_blocks)
                        rollback.callback(_write_coordinates, mesh, original)
                    _write_coordinates(obj.data, coords)
                bpy.ops.object.mode_set(mode='POSE')
                if 'FINISHED' not in bpy.ops.pose.armature_apply(selected=False):
                    raise RuntimeError("Could not apply the armature pose")
                rollback.pop_all()
        except RuntimeError as error:
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}
        finally:
            if rig.mode != mode:
                bpy.ops.object.mode_set(mode=mode)
        self.report({'INFO'}, f"Applied rest pose to {rig.name} and {len(targets)} mesh(es)")
        return {'FINISHED'}
