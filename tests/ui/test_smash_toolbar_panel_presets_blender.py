"""Panel Presets were retired in favour of Studio Hub tabs: toolbars saved with the
old Panel Presets button must keep drawing without it, and it can't be re-added."""
from pathlib import Path
from types import SimpleNamespace

fixture = Path(__file__).with_name('test_smash_toolbar_blender.py')
exec(compile(fixture.read_text(), str(fixture), 'exec'))

assert not hasattr(scene, 'sub_panel_presets')
assert bpy.types.Panel.bl_rna_get_subclass_py('SUB_PT_panel_presets') is None
assert bpy.ops.sub.toolbar_add(idname='sub.toolbar_panel_presets', props='{}') == {'CANCELLED'}

legacy = buttons.add()
legacy.idname, legacy.label = 'sub.toolbar_panel_presets', 'Panel Presets'
moved = []
cursor = SimpleNamespace(add=moved.append)
bar = Layout()
toolbar._draw_button(bar, bpy.context, cursor, len(buttons) - 1, legacy)
assert bar.calls == [] and moved == [], (bar.calls, moved)
buttons.remove(len(buttons) - 1)
print('RETIRED PANEL PRESETS TOOLBAR BUTTON PASSED')
