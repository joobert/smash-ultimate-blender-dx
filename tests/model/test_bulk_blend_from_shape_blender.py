"""Bulk Blend from Shape across all shape keys in Mesh Edit Mode.

blender --background --factory-startup --python-exit-code 1 --python tests/model/test_bulk_blend_from_shape_blender.py
"""
import importlib.util
from pathlib import Path

import bmesh
import bpy
from mathutils import Vector

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location(
    "bulk_blend_from_shape",
    ROOT / "source" / "model" / "tools" / "bulk_blend_from_shape.py",
)
bulk_blend = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bulk_blend)


def close(a, b, tol=1e-5):
    return (Vector(a) - Vector(b)).length <= tol


def build_test_mesh(name="FaceMesh"):
    if bpy.context.mode != "OBJECT":
        bpy.ops.object.mode_set(mode="OBJECT")
    bpy.ops.mesh.primitive_cube_add()
    obj = bpy.context.active_object
    obj.name = name
    mesh = obj.data
    mesh.name = name

    basis = obj.shape_key_add(name="Basis", from_mix=False)
    smile = obj.shape_key_add(name="Smile", from_mix=False)
    blink = obj.shape_key_add(name="Blink", from_mix=False)
    tweak = obj.shape_key_add(name="BrowTweak", from_mix=False)
    child = obj.shape_key_add(name="SmileWide", from_mix=False)
    child.relative_key = smile

    v0 = basis.data[0].co.copy()
    v1 = basis.data[1].co.copy()

    # Vertex 0 (selected in most tests)
    smile.data[0].co = v0 + Vector((1.0, 0.0, 0.0))
    blink.data[0].co = v0 + Vector((0.0, 2.0, 0.0))
    tweak.data[0].co = v0 + Vector((0.0, 0.0, 4.0))
    child.data[0].co = v0 + Vector((1.0, 0.5, 0.0))  # +0.5y relative to Smile

    # Vertex 1 (unselected control vertex — must never move unless selected)
    smile.data[1].co = v1 + Vector((3.0, 0.0, 0.0))
    blink.data[1].co = v1 + Vector((0.0, 3.0, 0.0))
    tweak.data[1].co = v1 + Vector((0.0, 0.0, 3.0))
    child.data[1].co = v1 + Vector((3.0, 1.0, 0.0))

    return obj, v0, v1


def select_verts(mesh, indices):
    bm = bmesh.from_edit_mesh(mesh)
    bm.verts.ensure_lookup_table()
    wanted = set(indices)
    for vert in bm.verts:
        vert.select = vert.index in wanted
    bmesh.update_edit_mesh(mesh, loop_triangles=False, destructive=False)


def key_delta(mesh, key_name, vert_index, ref_co):
    return mesh.shape_keys.key_blocks[key_name].data[vert_index].co - ref_co


bulk_blend.register()
try:
    # Menu entry is registered on VIEW3D_MT_edit_mesh_vertices.
    menu_draw_funcs = list(bpy.types.VIEW3D_MT_edit_mesh_vertices._dyn_ui_initialize())
    assert bulk_blend.draw_bulk_blend_menu in menu_draw_funcs

    # 1. Poll checks: Object Mode fails; Edit Mode with < 2 keys fails; >= 2 keys passes.
    bpy.ops.mesh.primitive_cube_add()
    plain = bpy.context.active_object
    assert not bpy.ops.sub.bulk_blend_from_shape.poll()
    bpy.ops.object.mode_set(mode="EDIT")
    assert not bpy.ops.sub.bulk_blend_from_shape.poll()
    bpy.ops.object.mode_set(mode="OBJECT")
    plain.shape_key_add(name="Basis", from_mix=False)
    bpy.ops.object.mode_set(mode="EDIT")
    assert not bpy.ops.sub.bulk_blend_from_shape.poll()
    bpy.ops.object.mode_set(mode="OBJECT")
    plain.shape_key_add(name="Key1", from_mix=False)
    bpy.ops.object.mode_set(mode="EDIT")
    assert bpy.ops.sub.bulk_blend_from_shape.poll()
    # Cancels cleanly when no vertices are selected.
    select_verts(plain.data, [])
    assert bpy.ops.sub.bulk_blend_from_shape(shape="Basis") == {"CANCELLED"}
    bpy.ops.object.mode_set(mode="OBJECT")
    bpy.data.objects.remove(plain, do_unlink=True)

    # 2. Add=True from BrowTweak (+0,0,4), blend=0.5, include_basis=True, include_source=False.
    obj, v0, v1 = build_test_mesh("AddTrueAll")
    obj.active_shape_key_index = 0  # Active on Basis to also verify no double-apply on exit
    bpy.ops.object.mode_set(mode="EDIT")
    select_verts(obj.data, [0])
    res = bpy.ops.sub.bulk_blend_from_shape(
        shape="BrowTweak",
        blend=0.5,
        add=True,
        include_basis=True,
        include_source=False,
    )
    assert res == {"FINISHED"}, res
    bpy.ops.object.mode_set(mode="OBJECT")
    assert close(key_delta(obj.data, "Basis", 0, v0), (0.0, 0.0, 2.0))
    assert close(key_delta(obj.data, "Smile", 0, v0), (1.0, 0.0, 2.0))
    assert close(key_delta(obj.data, "Blink", 0, v0), (0.0, 2.0, 2.0))
    assert close(key_delta(obj.data, "SmileWide", 0, v0), (1.0, 0.5, 2.0))
    assert close(key_delta(obj.data, "BrowTweak", 0, v0), (0.0, 0.0, 4.0))  # source untouched
    # Unselected vertex 1 is completely untouched on every key.
    assert close(key_delta(obj.data, "Basis", 1, v1), (0.0, 0.0, 0.0))
    assert close(key_delta(obj.data, "Smile", 1, v1), (3.0, 0.0, 0.0))
    assert close(key_delta(obj.data, "Blink", 1, v1), (0.0, 3.0, 0.0))
    assert close(key_delta(obj.data, "BrowTweak", 1, v1), (0.0, 0.0, 3.0))
    bpy.data.objects.remove(obj, do_unlink=True)

    # 3. Add=True from custom relative_key shape (SmileWide, relative to Smile -> delta (0, 0.5, 0)).
    obj, v0, v1 = build_test_mesh("CustomRelKey")
    obj.active_shape_key_index = 2  # Blink
    bpy.ops.object.mode_set(mode="EDIT")
    select_verts(obj.data, [0])
    res = bpy.ops.sub.bulk_blend_from_shape(
        shape="SmileWide",
        blend=2.0,
        add=True,
        include_basis=False,
        include_source=True,
    )
    assert res == {"FINISHED"}, res
    bpy.ops.object.mode_set(mode="OBJECT")
    assert close(key_delta(obj.data, "Basis", 0, v0), (0.0, 0.0, 0.0))  # include_basis=False
    assert close(key_delta(obj.data, "Smile", 0, v0), (1.0, 1.0, 0.0))
    assert close(key_delta(obj.data, "Blink", 0, v0), (0.0, 3.0, 0.0))
    assert close(key_delta(obj.data, "BrowTweak", 0, v0), (0.0, 1.0, 4.0))
    assert close(key_delta(obj.data, "SmileWide", 0, v0), (1.0, 1.5, 0.0))  # include_source=True
    bpy.data.objects.remove(obj, do_unlink=True)

    # 4. Add=False (blend/lerp) reset all shape keys back to Basis at 100%, and partial blend at 50%.
    obj, v0, v1 = build_test_mesh("ResetToBasis")
    obj.active_shape_key_index = 1  # Smile
    bpy.ops.object.mode_set(mode="EDIT")
    select_verts(obj.data, [0])
    res = bpy.ops.sub.bulk_blend_from_shape(
        shape="Basis",
        blend=0.5,
        add=False,
        include_basis=True,
        include_source=False,
    )
    assert res == {"FINISHED"}, res
    bpy.ops.object.mode_set(mode="OBJECT")
    assert close(key_delta(obj.data, "Basis", 0, v0), (0.0, 0.0, 0.0))
    assert close(key_delta(obj.data, "Smile", 0, v0), (0.5, 0.0, 0.0))
    assert close(key_delta(obj.data, "Blink", 0, v0), (0.0, 1.0, 0.0))
    assert close(key_delta(obj.data, "BrowTweak", 0, v0), (0.0, 0.0, 2.0))
    assert close(key_delta(obj.data, "SmileWide", 0, v0), (0.5, 0.25, 0.0))

    # Full reset (blend=1.0, add=False) snaps every expression to Basis on selected vertex.
    bpy.ops.object.mode_set(mode="EDIT")
    select_verts(obj.data, [0])
    assert bpy.ops.sub.bulk_blend_from_shape(shape="Basis", blend=1.0, add=False) == {"FINISHED"}
    bpy.ops.object.mode_set(mode="OBJECT")
    for kb in obj.data.shape_keys.key_blocks:
        assert close(key_delta(obj.data, kb.name, 0, v0), (0.0, 0.0, 0.0)), kb.name
    bpy.data.objects.remove(obj, do_unlink=True)

    # 5. Locked shape keys: skip_locked=True leaves locked keys untouched; skip_locked=False updates them.
    obj, v0, v1 = build_test_mesh("LockedKeysSkip")
    obj.data.shape_keys.key_blocks["Blink"].lock_shape = True
    obj.active_shape_key_index = 1
    bpy.ops.object.mode_set(mode="EDIT")
    select_verts(obj.data, [0])
    assert bpy.ops.sub.bulk_blend_from_shape(
        shape="BrowTweak", blend=1.0, add=True, skip_locked=True
    ) == {"FINISHED"}
    bpy.ops.object.mode_set(mode="OBJECT")
    assert close(key_delta(obj.data, "Smile", 0, v0), (1.0, 0.0, 4.0))
    assert close(key_delta(obj.data, "Blink", 0, v0), (0.0, 2.0, 0.0))  # skipped!
    bpy.data.objects.remove(obj, do_unlink=True)

    obj, v0, v1 = build_test_mesh("LockedKeysForce")
    obj.data.shape_keys.key_blocks["Blink"].lock_shape = True
    obj.active_shape_key_index = 1
    bpy.ops.object.mode_set(mode="EDIT")
    select_verts(obj.data, [0])
    assert bpy.ops.sub.bulk_blend_from_shape(
        shape="BrowTweak", blend=0.5, add=True, skip_locked=False
    ) == {"FINISHED"}
    bpy.ops.object.mode_set(mode="OBJECT")
    assert close(key_delta(obj.data, "Blink", 0, v0), (0.0, 2.0, 2.0))  # updated!
    bpy.data.objects.remove(obj, do_unlink=True)

    # 6. Live uncommitted Edit Mode edit on active source key is captured and not double-applied on exit.
    obj, v0, v1 = build_test_mesh("LiveEdit")
    obj.active_shape_key_index = 3  # BrowTweak
    bpy.ops.object.mode_set(mode="EDIT")
    select_verts(obj.data, [0])
    bm = bmesh.from_edit_mesh(obj.data)
    bm.verts.ensure_lookup_table()
    bm.verts[0].co = v0 + Vector((0.0, 0.0, 6.0))  # edited live from +4z to +6z
    bmesh.update_edit_mesh(obj.data)
    assert bpy.ops.sub.bulk_blend_from_shape(
        shape="BrowTweak", blend=0.5, add=True, include_basis=True
    ) == {"FINISHED"}
    bpy.ops.object.mode_set(mode="OBJECT")
    assert close(key_delta(obj.data, "BrowTweak", 0, v0), (0.0, 0.0, 6.0))
    assert close(key_delta(obj.data, "Basis", 0, v0), (0.0, 0.0, 3.0))
    assert close(key_delta(obj.data, "Smile", 0, v0), (1.0, 0.0, 3.0))
    assert close(key_delta(obj.data, "Blink", 0, v0), (0.0, 2.0, 3.0))
    bpy.data.objects.remove(obj, do_unlink=True)

    # 7. Single-step Edit Mode Undo restores every modified shape key.
    obj, v0, v1 = build_test_mesh("UndoTest")
    obj.active_shape_key_index = 1
    bpy.ops.object.mode_set(mode="EDIT")
    select_verts(obj.data, [0])
    bpy.ops.ed.undo_push(message="before bulk blend")
    assert bpy.ops.sub.bulk_blend_from_shape(
        "EXEC_DEFAULT", True, shape="BrowTweak", blend=1.0, add=True
    ) == {"FINISHED"}
    bpy.ops.ed.undo()
    bpy.ops.object.mode_set(mode="OBJECT")
    assert close(key_delta(obj.data, "Basis", 0, v0), (0.0, 0.0, 0.0))
    assert close(key_delta(obj.data, "Smile", 0, v0), (1.0, 0.0, 0.0))
    assert close(key_delta(obj.data, "Blink", 0, v0), (0.0, 2.0, 0.0))
    assert close(key_delta(obj.data, "BrowTweak", 0, v0), (0.0, 0.0, 4.0))
    bpy.data.objects.remove(obj, do_unlink=True)

    # 8. Multi-object Edit Mode applies to all meshes containing the source shape key.
    obj_a, v0_a, _ = build_test_mesh("MultiA")
    obj_b, v0_b, _ = build_test_mesh("MultiB")
    bpy.ops.object.select_all(action="DESELECT")
    obj_a.select_set(True)
    obj_b.select_set(True)
    bpy.context.view_layer.objects.active = obj_a
    bpy.ops.object.mode_set(mode="EDIT")
    select_verts(obj_a.data, [0])
    select_verts(obj_b.data, [0])
    assert bpy.ops.sub.bulk_blend_from_shape(shape="BrowTweak", blend=0.5, add=True) == {"FINISHED"}
    bpy.ops.object.mode_set(mode="OBJECT")
    assert close(key_delta(obj_a.data, "Smile", 0, v0_a), (1.0, 0.0, 2.0))
    assert close(key_delta(obj_b.data, "Smile", 0, v0_b), (1.0, 0.0, 2.0))
    bpy.data.objects.remove(obj_a, do_unlink=True)
    bpy.data.objects.remove(obj_b, do_unlink=True)

    # 9. Switching from a 5-key mesh to a 2-key mesh works cleanly without stale enum indices,
    #    and draw() displays an info hint when Add=True on Basis.
    from types import SimpleNamespace

    class _FakeLayout:
        def __init__(self):
            self.labels = []
            self.props = []
            self.use_property_split = False
            self.use_property_decorate = True

        def prop(self, _data, name):
            self.props.append(name)

        def separator(self):
            pass

        def label(self, text="", icon="NONE"):
            self.labels.append((text, icon))

    bpy.ops.mesh.primitive_cube_add()
    small = bpy.context.active_object
    small_basis = small.shape_key_add(name="Basis", from_mix=False)
    small_k1 = small.shape_key_add(name="Expr1", from_mix=False)
    sv0 = small_basis.data[0].co.copy()
    small_k1.data[0].co = sv0 + Vector((2.0, 0.0, 0.0))
    small.active_shape_key_index = 1
    bpy.ops.object.mode_set(mode="EDIT")
    select_verts(small.data, [0])

    layout_basis_add = _FakeLayout()
    bulk_blend.SUB_OT_bulk_blend_from_shape.draw(
        SimpleNamespace(layout=layout_basis_add, shape="Basis", add=True),
        bpy.context,
    )
    assert any("Uncheck 'Add'" in text for text, _ in layout_basis_add.labels), layout_basis_add.labels

    layout_basis_blend = _FakeLayout()
    bulk_blend.SUB_OT_bulk_blend_from_shape.draw(
        SimpleNamespace(layout=layout_basis_blend, shape="Basis", add=False),
        bpy.context,
    )
    assert not layout_basis_blend.labels, layout_basis_blend.labels

    assert bpy.ops.sub.bulk_blend_from_shape(shape="Basis", blend=1.0, add=False) == {"FINISHED"}
    bpy.ops.object.mode_set(mode="OBJECT")
    assert close(key_delta(small.data, "Expr1", 0, sv0), (0.0, 0.0, 0.0))
    bpy.data.objects.remove(small, do_unlink=True)

finally:
    bulk_blend.unregister()

menu_draw_funcs_after = list(bpy.types.VIEW3D_MT_edit_mesh_vertices._dyn_ui_initialize())
assert bulk_blend.draw_bulk_blend_menu not in menu_draw_funcs_after
assert not bulk_blend.SUB_OT_bulk_blend_from_shape.is_registered
print("BULK BLEND FROM SHAPE TEST PASSED")
