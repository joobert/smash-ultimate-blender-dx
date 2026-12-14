# Native component math & IK library

The library is bundled for Windows (`native/bin/sub_ik_match_native.dll`), Linux
(`libsub_ik_match_native.so`) and macOS (`libsub_ik_match_native.dylib`, universal).
The `Build Native IK Component Library` workflow builds all three on every push to
`dev` that touches this crate and commits them.

It provides fast detached linear-algebra and expression-projection routines
(`sub_component_*` ABI) used by `source/rig/components/component_native.py` for
finger and custom component matching, with automatic NumPy fallbacks
(`SUB_NATIVE_COMPONENTS=0` disables the native backend).

Solid Texture previews also use this library's optional `sub_solid_overlay_v1`
export to sample and blend animated overlays from float32 arrays. Blender keeps
ownership of image reads and uploads. Older builds use the NumPy path. Run
`tests/model/test_solid_preview_motion_blender.py` in background Blender to
compare the native pixels with NumPy and time first and repeated playback.

The crate also retains its standalone two-bone IK solver kernel and CLI from
before limb IK moved to direct analytic calibration in `source/rig/ik/ik_channels.py`.

## Build and stage

From the repository root, with Rust (and MSVC on Windows) installed:

```powershell
python native/ik_match/build.py
```

This runs release tests, builds with the locked offline dependencies, copies the
library for the current platform into `native/bin`, and stages dependency license notices. Offline builds
require the dependencies to have been cached. The recorded build used Rust
1.89.0. Numerical golden tests must pass when updating compilers or dependencies.
Restart Blender after replacing a DLL that it has loaded.

To build without staging:

```powershell
cargo test --offline --locked --manifest-path native/ik_match/Cargo.toml --release
cargo build --offline --locked --manifest-path native/ik_match/Cargo.toml --release
```

## Validation

```powershell
$env:PYTHONIOENCODING='utf-8'
python tests/run_blender_test.py --blender 'C:\Program Files\Blender Foundation\Blender 4.5\blender.exe' tests/rig/test_component_native_blender.py
```

## Provenance and licenses

Solver logic follows Blender `v4.5.0`, copyright NaN Holding BV / Blender Authors:

- https://github.com/blender/blender/tree/v4.5.0/intern/iksolver/intern
- https://github.com/blender/blender/blob/v4.5.0/source/blender/ikplugin/intern/iksolver_plugin.cc
- https://github.com/blender/blender/blob/v4.5.0/source/blender/blenlib/intern/math_matrix_c.cc

`inverse4.rs` adapts the vendored Eigen packet inverse under MPL-2.0, with the
original Intel, Gael Guennebaud and Benoit Jacob notices retained. Other crate
source files are GPL-2.0-or-later. Full texts and dependency notices accompany
the source in `LICENSES/`. The Python diagnostic inverse reference carries the
same upstream attribution. The compact golden fixture contains captured
numeric matrices from Blender 5.2.1; it requires no model assets at test time.

See `docs/dev/native-ik-adoption.md` for measured results.
