"""The swing chain panel shows each tab's settings and handles empty rigs."""
from pathlib import Path
from types import SimpleNamespace

fixture = Path(__file__).resolve().parents[1] / 'core' / 'test_addon_registration_blender.py'
exec(compile(fixture.read_text(encoding='utf-8').split('floor = importlib.import_module')[0], str(fixture), 'exec'))
ui = importlib.import_module(MODULE + '.source.swing.ui')
panel = ui.SUB_PT_swing_bone_chains


class Recorder:
    def __init__(self, log):
        self.log = log

    def _child(self, *_args, **_kwargs):
        return Recorder(self.log)

    row = column = split = box = grid_flow = _child

    def prop(self, _owner, name, **_kwargs):
        self.log.append(('prop', name))

    def operator(self, idname, **_kwargs):
        self.log.append(('operator', idname))
        log = self.log

        class Props:
            def __setattr__(self, key, value):
                log.append(('set', key, value))
        return Props()

    def menu(self, name, **_kwargs):
        self.log.append(('menu', name))

    def label(self, text='', **_kwargs):
        self.log.append(('label', text))

    def template_list(self, list_type, _id, _owner, collection, *_args, **_kwargs):
        self.log.append(('list', collection))

    def separator(self, **_kwargs):
        pass


def draw(arma_obj):
    log = []
    proxy = SimpleNamespace(layout=Recorder(log), **{
        name: getattr(panel, name)
        for name in ('draw_bone_tab', 'draw_chain_tab', 'draw_collisions_tab', 'draw_presets_tab')})
    panel.draw(proxy, SimpleNamespace(object=arma_obj, scene=bpy.context.scene))
    return log


arma = bpy.data.armatures.new('SwingPanelTest')
obj = bpy.data.objects.new('SwingPanelTest', arma)
ssd = arma.sub_swing_data

log = draw(obj)
assert ('prop', 'active_tab') not in log, log
assert ('operator', 'sub.swing_bone_chain_auto_detect') in log
assert any(entry[0] == 'label' and 'Auto-Detect' in entry[1] for entry in log), log

chain = ssd.swing_bone_chains.add()
log = draw(obj)
assert ('prop', 'active_tab') in log
assert ('prop', 'air_resistance') not in log, 'a chain without bones has no bone settings'

for _ in range(2):
    chain.swing_bones.add()
bone_props = {name for name, _ in ui.BONE_SCALAR_PROPS + ui.BONE_RANGE_PROPS} | {'ground_hit'}
copied = {'air_resistance', 'water_resistance', 'angle_z', 'angle_y', 'collision_size', 'friction_rate',
          'goal_strength', 'inertial_mass', 'local_gravity', 'fall_speed_scale', 'ground_hit', 'wind_affect'}
assert bone_props == copied, bone_props ^ copied

ssd.active_tab = 'BONE'
props = [entry[1] for entry in draw(obj) if entry[0] == 'prop']
assert set(props) >= bone_props, props
for name, _ in ui.BONE_RANGE_PROPS:
    assert props.count(name) == 2, 'min and max share one row'
log = draw(obj)
assert ('operator', 'wm.call_menu') in log and ('set', 'name', 'SUB_MT_swing_bone_apply_values') in log, log
assert hasattr(bpy.types, 'SUB_MT_swing_bone_apply_values')

ssd.active_tab = 'CHAIN'
log = draw(obj)
assert {('prop', name) for name in ui.CHAIN_PROPS} <= set(log), log
assert ('prop', 'air_resistance') not in log

ssd.active_tab = 'COLLISIONS'
assert ('list', 'collisions') in draw(obj)

ssd.active_tab = 'PRESETS'
log = draw(obj)
assert ('prop', 'sub_swing_preset') in log and ('prop', 'sub_swing_chain_preset') in log, log

print('SWING_PANEL_UI_OK')

# The New Connection form shows Recursive Creation and an eyedropper for each bone field.
Recorder.prop_search = lambda self, _owner, name, *_args, **_kwargs: self.log.append(('prop', name))
form_log = []
ssd.shape_draft.adding = 'CONNECTION'
ui.SUB_PT_swing_collision_shapes.draw_add_form(Recorder(form_log), SimpleNamespace(object=obj), ssd)
assert ('prop', 'recursive') in form_log, form_log
assert form_log.count(('operator', 'sub.swing_draft_pick_active_bone')) == 2, form_log
ssd.shape_draft.adding = 'NONE'
print('SWING_CONNECTION_FORM_UI_OK')

# Every bone setting shown in the panel explains itself on hover.
swing_bone_rna = chain.swing_bones[0].bl_rna.properties
for name in sorted(bone_props):
    assert swing_bone_rna[name].description, f'{name} has no tooltip'
print('SWING_BONE_TOOLTIPS_OK')


# The Auto Swing panel lists groups, the selected group's type and chains, and one button that runs every group.
group = ssd.swing_groups.add()
group.chains.add().name = chain.name
group.swing_type = 'HAIR'
auto_log = []
ui.SUB_PT_swing_auto_swing.draw(SimpleNamespace(layout=Recorder(auto_log)), SimpleNamespace(object=obj))
assert ('list', 'swing_groups') in auto_log and ('list', 'chains') in auto_log, auto_log
assert ('prop', 'swing_type') in auto_log and ('prop', 'use_vanilla_physics') in auto_log
assert ('operator', 'sub.swing_auto_swing') in auto_log and ('set', 'scope', 'ALL') in auto_log

# After a run it says what happened to every group, and jumps to what still clips.
auto = importlib.import_module(MODULE + '.source.swing.auto_swing')
score = dict(clipping=0.5, cost=1.0)
piece = dict(label='Hair', chains=[0], like=['daisy', 's_hair1'], before=score, after=dict(clipping=0.1, cost=0.2),
             kept=False, skipped=None, worst=[dict(animation='c05attackairn', frame=12, bone='S_Hair1', part='Head')])
obj.data[auto._RUN] = 1
auto._REPORTS[obj.data.session_uid] = (1, dict(groups=[piece], animations=40))
assert auto.verdict(piece) == '80% less clipping'
report_log = []
ui.SUB_PT_swing_auto_swing.draw(SimpleNamespace(layout=Recorder(report_log)), SimpleNamespace(object=obj))
assert ('operator', 'sub.swing_auto_swing_show') in report_log and ('set', 'frame', 12) in report_log, report_log
print('SWING_AUTO_SWING_PANEL_OK')
