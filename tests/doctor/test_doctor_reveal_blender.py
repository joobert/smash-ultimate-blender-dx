from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

fixture = Path(__file__).resolve().parents[1] / 'core' / 'test_addon_registration_blender.py'
exec(compile(fixture.read_text(encoding='utf-8').split('addon_utils.disable(MODULE')[0], str(fixture), 'exec'))

core = importlib.import_module(MODULE + '.source.doctor.core')
ui = importlib.import_module(MODULE + '.source.doctor.ui')
state = bpy.context.scene.sub_doctor
reporter = SimpleNamespace(report=lambda level, message: None)
state.run_before_export = True
state.block_on_errors = True

for severity in (core.INFO, core.WARNING, core.ERROR):
    result = core.DoctorResult('test', severity, 'Test finding', blocking=severity == core.ERROR)
    with patch.object(ui, 'run_checks', return_value=[result]), patch.object(ui, 'reveal_export_doctor') as reveal:
        allowed = ui.preflight(bpy.context, reporter, 'ANIM')
        assert allowed == (severity != core.ERROR)
        reveal.assert_called_once_with(bpy.context)

with patch.object(ui, 'run_checks', return_value=[]), patch.object(ui, 'reveal_export_doctor') as reveal:
    assert ui.preflight(bpy.context, reporter, 'ANIM')
    reveal.assert_not_called()

state.run_before_export = False
result = core.DoctorResult('camera_framing', core.WARNING, 'Camera aspect', blocking=False)
with patch.object(ui, 'run_checks', return_value=[result]), patch.object(ui, 'reveal_export_doctor') as reveal:
    assert ui.preflight(bpy.context, reporter, 'ANIM')
    reveal.assert_not_called()

ssp = bpy.context.scene.sub_scene_properties
ssp.ui_hub_tab = 'MODEL'
hub = importlib.import_module(MODULE + '.source.ui.studio_hub')
assert not hub.panel_in_active_tab(bpy.context, ui.PANEL_ID)
state.show_errors = state.show_warnings = state.show_info = False
state.panel_expanded = False
with patch.object(bpy.app.timers, 'register') as register:
    ui.reveal_export_doctor(bpy.context)
    callback = register.call_args.args[0]
assert ssp.ui_hub_tab == 'PREP' and hub.panel_in_active_tab(bpy.context, ui.PANEL_ID)
assert state.show_errors and state.show_warnings and state.show_info
assert state.panel_expanded
assert 'HIDE_HEADER' in ui.SUB_PT_smash_export_doctor.bl_options

class Layout:
    def panel_prop(self, owner, property_name):
        return self, self if getattr(owner, property_name) else None
    def label(self, **kwargs):
        pass

layout = Layout()
contents = []
panel = SimpleNamespace(layout=layout, _draw_contents=lambda body, context: contents.append(body))
ui.SUB_PT_smash_export_doctor.draw(panel, bpy.context)
assert contents == [layout]
state.panel_expanded = False
contents.clear()
ui.SUB_PT_smash_export_doctor.draw(panel, bpy.context)
assert not contents
with patch.object(bpy.app.timers, 'register'), patch.object(bpy.ops.wm, 'call_panel') as popup:
    assert callback() is None
    popup.assert_not_called()
for area in bpy.context.screen.areas:
    if area.type == 'VIEW_3D':
        assert area.spaces.active.show_region_ui
print('DOCTOR REVEAL PASSED')
profile.cleanup()
