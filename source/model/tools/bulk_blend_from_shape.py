import bmesh
import bpy
from bpy.props import BoolProperty, EnumProperty, FloatProperty
from bpy.types import Operator


# Keep dynamic EnumProperty items alive in Python so Blender's RNA never reads freed strings.
_SHAPE_KEY_ITEMS_CACHE = []


def _source_mesh_object(context):
    if context is None:
        return None
    obj = getattr(context, "edit_object", None) or getattr(context, "active_object", None)
    if obj is None or obj.type != "MESH" or obj.data is None:
        return None
    return obj


def _shape_key_items(self, context):
    global _SHAPE_KEY_ITEMS_CACHE
    items = []
    obj = _source_mesh_object(context)
    if obj is not None and obj.data.shape_keys is not None:
        for index, kb in enumerate(obj.data.shape_keys.key_blocks):
            items.append((kb.name, kb.name, f"Blend from shape key '{kb.name}'", index))
    if not items:
        items.append(("", "None", "No shape keys available", 0))
    _SHAPE_KEY_ITEMS_CACHE = items
    return _SHAPE_KEY_ITEMS_CACHE


def _iter_edit_meshes(context):
    seen = set()
    objects = list(getattr(context, "objects_in_mode_unique_data", None) or [])
    edit_obj = getattr(context, "edit_object", None)
    if edit_obj is not None and edit_obj not in objects:
        objects.insert(0, edit_obj)
    for obj in objects:
        if obj is None or obj.type != "MESH" or obj.data is None or obj.data in seen:
            continue
        seen.add(obj.data)
        yield obj


def _relative_descendant_indices(shape_keys, active_index):
    """Indices of shape keys transitively relative to active_index (excluding active_index)."""
    if not getattr(shape_keys, "use_relative", True):
        return []
    key_blocks = shape_keys.key_blocks
    name_to_index = {kb.name: idx for idx, kb in enumerate(key_blocks)}
    descendants = []
    for idx, kb in enumerate(key_blocks):
        if idx == active_index:
            continue
        cur = kb
        visited = {idx}
        while cur is not None:
            rel = cur.relative_key
            if rel is None or rel == cur:
                break
            rel_idx = name_to_index.get(rel.name)
            if rel_idx is None or rel_idx in visited:
                break
            if rel_idx == active_index:
                descendants.append(idx)
                break
            visited.add(rel_idx)
            cur = rel
    return descendants


def bulk_blend_from_shape_on_mesh(
    obj,
    source_name,
    blend=1.0,
    add=True,
    include_basis=True,
    include_source=False,
    skip_locked=True,
):
    """Blend selected vertices from source_name across shape keys on an Edit Mode mesh.

    Returns (verts_affected, keys_updated, locked_skipped).
    """
    if obj is None or obj.type != "MESH" or obj.data is None or obj.mode != "EDIT":
        return (0, 0, 0)
    mesh = obj.data
    shape_keys = mesh.shape_keys
    if shape_keys is None or not shape_keys.key_blocks:
        return (0, 0, 0)

    key_blocks = shape_keys.key_blocks
    source_index = key_blocks.find(source_name)
    if source_index < 0:
        return (0, 0, 0)

    bm = bmesh.from_edit_mesh(mesh)
    shape_layers = bm.verts.layers.shape
    layers = []
    for idx, kb in enumerate(key_blocks):
        layer = shape_layers.get(kb.name)
        if layer is None and idx < len(shape_layers):
            layer = shape_layers[idx]
        layers.append(layer)
    source_layer = layers[source_index]
    if source_layer is None:
        return (0, 0, 0)

    basis_kb = shape_keys.reference_key or key_blocks[0]
    basis_index = key_blocks.find(basis_kb.name)
    if basis_index < 0:
        basis_index = 0

    source_kb = key_blocks[source_index]
    source_rel_kb = source_kb.relative_key or basis_kb
    source_rel_index = key_blocks.find(source_rel_kb.name)
    if source_rel_index < 0:
        source_rel_index = basis_index
    source_rel_layer = layers[source_rel_index]
    if source_rel_layer is None:
        return (0, 0, 0)

    target_indices = []
    locked_skipped = 0
    for idx, kb in enumerate(key_blocks):
        if layers[idx] is None:
            continue
        if idx == source_index and not include_source:
            continue
        if idx == basis_index and not include_basis:
            continue
        if skip_locked and getattr(kb, "lock_shape", False):
            locked_skipped += 1
            continue
        target_indices.append(idx)

    selected_verts = [v for v in bm.verts if v.select and not v.hide]
    if not selected_verts or not target_indices:
        return (len(selected_verts), 0, locked_skipped)

    active_index = obj.active_shape_key_index
    if not (0 <= active_index < len(layers)):
        active_index = -1
    active_layer = layers[active_index] if active_index >= 0 else None
    relative_descendants = (
        _relative_descendant_indices(shape_keys, active_index) if active_layer is not None else []
    )
    descendant_layers = [layers[idx] for idx in relative_descendants if layers[idx] is not None]
    target_pairs = [(idx, layers[idx]) for idx in target_indices]

    for vert in selected_verts:
        # Flush any uncommitted Edit Mode movement on the active shape key into
        # its shape layer and relative descendants so the source snapshot sees
        # live edits and exiting Edit Mode does not double-apply the delta.
        if active_layer is not None:
            pending = vert.co - vert[active_layer]
            if pending.length_squared > 0.0:
                vert[active_layer] = vert.co.copy()
                for desc_layer in descendant_layers:
                    vert[desc_layer] = vert[desc_layer] + pending

        src_co = vert[source_layer].copy()
        if add:
            delta = (src_co - vert[source_rel_layer]) * blend
            for idx, layer in target_pairs:
                new_co = vert[layer] + delta
                vert[layer] = new_co
                if idx == active_index:
                    vert.co = new_co
        else:
            for idx, layer in target_pairs:
                cur_co = vert[layer]
                new_co = cur_co + (src_co - cur_co) * blend
                vert[layer] = new_co
                if idx == active_index:
                    vert.co = new_co

    bm.normal_update()
    bmesh.update_edit_mesh(mesh, loop_triangles=False, destructive=False)
    return (len(selected_verts), len(target_indices), locked_skipped)


class SUB_OT_bulk_blend_from_shape(Operator):
    bl_idname = "sub.bulk_blend_from_shape"
    bl_label = "Bulk Blend from Shape"
    bl_description = "Blend selected vertices from a chosen shape key across all shape keys"
    bl_options = {"REGISTER", "UNDO"}

    shape: EnumProperty(
        name="Shape",
        description="Shape key to use for blending",
        items=_shape_key_items,
        options={"SKIP_SAVE"},
    )
    blend: FloatProperty(
        name="Blend",
        description="Blending factor",
        default=1.0,
        soft_min=-2.0,
        soft_max=2.0,
        min=-1000.0,
        max=1000.0,
    )
    add: BoolProperty(
        name="Add",
        description="Add rather than blend between shapes",
        default=True,
    )
    include_basis: BoolProperty(
        name="Include Basis",
        description="Also apply the blend to the Basis (reference) shape key",
        default=True,
    )
    include_source: BoolProperty(
        name="Include Source Shape",
        description="Also apply the blend to the source shape key itself",
        default=False,
    )
    skip_locked: BoolProperty(
        name="Skip Locked",
        description="Leave locked shape keys unchanged",
        default=True,
    )

    @classmethod
    def poll(cls, context):
        if context.mode != "EDIT_MESH":
            cls.poll_message_set("Requires Mesh Edit Mode")
            return False
        obj = _source_mesh_object(context)
        if obj is None:
            cls.poll_message_set("Requires an active mesh in Edit Mode")
            return False
        shape_keys = obj.data.shape_keys
        if shape_keys is None or len(shape_keys.key_blocks) < 2:
            cls.poll_message_set("Active mesh needs at least 2 shape keys")
            return False
        return True

    def invoke(self, context, _event):
        obj = _source_mesh_object(context)
        if obj is not None and obj.data.shape_keys is not None:
            key_blocks = obj.data.shape_keys.key_blocks
            valid_names = {kb.name for kb in key_blocks}
            if not self.properties.is_property_set("shape") or self.shape not in valid_names:
                active_kb = obj.active_shape_key
                self.shape = active_kb.name if active_kb is not None else key_blocks[0].name
        return context.window_manager.invoke_props_dialog(self)

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False

        layout.prop(self, "shape")
        layout.prop(self, "blend")
        layout.prop(self, "add")

        obj = _source_mesh_object(context)
        if self.add and obj is not None and obj.data.shape_keys is not None:
            key_blocks = obj.data.shape_keys.key_blocks
            source_kb = key_blocks.get(self.shape)
            if source_kb is not None:
                basis_kb = obj.data.shape_keys.reference_key or key_blocks[0]
                rel_kb = source_kb.relative_key or basis_kb
                if rel_kb == source_kb:
                    layout.label(text=f"Uncheck 'Add' to blend toward {source_kb.name}.", icon="INFO")

        layout.separator()
        layout.prop(self, "include_basis")
        layout.prop(self, "include_source")
        layout.prop(self, "skip_locked")

    def execute(self, context):
        if not self.shape:
            self.report({"WARNING"}, "No source shape key selected.")
            return {"CANCELLED"}

        meshes_updated = 0
        total_verts = 0
        total_keys = 0
        total_locked = 0
        any_selected_verts = False

        for obj in _iter_edit_meshes(context):
            verts, keys, locked = bulk_blend_from_shape_on_mesh(
                obj,
                source_name=self.shape,
                blend=self.blend,
                add=self.add,
                include_basis=self.include_basis,
                include_source=self.include_source,
                skip_locked=self.skip_locked,
            )
            if verts > 0:
                any_selected_verts = True
            total_locked += locked
            if verts > 0 and keys > 0:
                meshes_updated += 1
                total_verts += verts
                total_keys += keys

        if not any_selected_verts:
            self.report({"WARNING"}, "No vertices selected.")
            return {"CANCELLED"}
        if total_keys == 0:
            if total_locked > 0:
                self.report({"WARNING"}, "No target shape keys updated (remaining shape keys are locked).")
            else:
                self.report({"WARNING"}, "No target shape keys matched the selected options.")
            return {"CANCELLED"}

        summary = f"Blended '{self.shape}' across {total_keys} shape key(s)"
        if meshes_updated > 1:
            summary += f" on {meshes_updated} meshes"
        summary += f" ({total_verts} vertex/vertices)"
        if total_locked > 0:
            summary += f", skipped {total_locked} locked"
        self.report({"INFO"}, summary + ".")
        return {"FINISHED"}


def draw_bulk_blend_menu(self, _context):
    self.layout.separator()
    self.layout.operator(
        SUB_OT_bulk_blend_from_shape.bl_idname,
        text="Bulk Blend from Shape",
    )


def register():
    if not SUB_OT_bulk_blend_from_shape.is_registered:
        bpy.utils.register_class(SUB_OT_bulk_blend_from_shape)
    menu = getattr(bpy.types, "VIEW3D_MT_edit_mesh_vertices", None)
    if menu is not None:
        try:
            menu.remove(draw_bulk_blend_menu)
        except ValueError:
            pass
        menu.append(draw_bulk_blend_menu)


def unregister():
    menu = getattr(bpy.types, "VIEW3D_MT_edit_mesh_vertices", None)
    if menu is not None:
        try:
            menu.remove(draw_bulk_blend_menu)
        except ValueError:
            pass
    if SUB_OT_bulk_blend_from_shape.is_registered:
        bpy.utils.unregister_class(SUB_OT_bulk_blend_from_shape)
