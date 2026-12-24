"""Background Blender entry point. Results contain arrays only, never RNA pointers."""
import importlib
import json
import os
from pathlib import Path
import sys
import types

import bpy
import numpy as np


def load_baker():
    # Import the small bake engine without executing the add-on's UI package
    # initializers. Workers start with factory preferences so unrelated enabled
    # add-ons and startup timers cannot interfere with the background job.
    root = Path(__file__).resolve().parents[3]
    package = '_ultimate_bake_worker'
    for suffix, path in [('', root), ('.source', root / 'source'),
                         ('.source.core', root / 'source/core'),
                         ('.source.anim', root / 'source/anim'),
                         ('.source.anim.retargeting', root / 'source/anim/retargeting')]:
        module = types.ModuleType(package + suffix)
        module.__path__ = [str(path)]
        sys.modules[module.__name__] = module
    return importlib.import_module(package + '.source.anim.retargeting.fast_bake')


def main():
    config = Path(sys.argv[sys.argv.index('--') + 1])
    job = json.loads(config.read_text(encoding='utf-8'))
    baker = load_baker()
    # Driver paths must resolve on first evaluation. Otherwise the wrist is
    # evaluated in FK and the fingers are keyed relative to the wrong parent.
    factories = {'FLOAT': bpy.props.FloatProperty, 'BOOLEAN': bpy.props.BoolProperty}
    for owner, properties in job['ik_properties'].items():
        for name, (kind, default) in properties.items():
            setattr(getattr(bpy.types, owner), name, factories[kind](default=default))
    bpy.ops.wm.open_mainfile(filepath=job['snapshot'], load_ui=False, use_scripts=False)
    scene = bpy.data.scenes[job['scene']]
    bpy.context.window.scene = scene
    bpy.context.window.view_layer = scene.view_layers[job['view_layer']]
    source, dest = bpy.data.objects[job['source']], bpy.data.objects[job['dest']]
    source.animation_data_create()
    dest.animation_data_create()
    plan = baker._RigSamplePlan(source, dest, job['bones'])
    source_basis, dest_basis = job['bases']
    with baker._evaluation_scene(bpy.context, source, dest) as (eval_scene, eval_vl, get_dg):
        for item in job['actions']:
            steps = baker._sample_steps(
                eval_scene, eval_vl, get_dg, source, dest,
                bpy.data.actions[item['name']], plan,
                source_basis, dest_basis, item['slot'],
                interactive=job.get('interactive', False),
            )
            while True:
                try:
                    _, fraction = next(steps)
                except StopIteration as done:
                    frames, modes, locs, rots, scales = done.value
                    break
                # Progress is advisory. A locked progress file must not fail a clip.
                try:
                    config.with_suffix('.progress').write_text(
                        f"{item['index']} {fraction}", encoding='ascii')
                except OSError:
                    pass
            output = config.parent / f"result-{item['index']}.npz"
            temporary = output.with_suffix('.partial')
            with open(temporary, 'wb') as stream:
                np.savez(
                    stream,
                    frames=frames,
                    modes=np.asarray(modes),
                    locs=locs,
                    rots=rots,
                    scales=scales,
                )
            os.replace(temporary, output)


if __name__ == '__main__':
    main()
