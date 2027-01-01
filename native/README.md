# Smash Viewport native plugin

The separate [native component math library](ik_match/README.md) (`native/bin/sub_ik_match_native.dll` / `libsub_ik_match_native.so` / `.dylib`) accelerates finger and custom component matching via `source/rig/components/component_native.py` with automatic NumPy fallbacks (`SUB_NATIVE_COMPONENTS=0` to disable). Its build and validation are independent from the viewport renderer described below.

Blender's Python GPU overlay cannot match the game. This crate wraps SSBH
Studio's `ssbh_wgpu`, which generates its shaders from the game's decompiled
ones, renders offscreen, and the addon blends that image into a 3D View set to
**Rendered**.

Solid / Material shading stay Workbench / EEVEE.

CI ships plugins for all three platforms so Smash Viewport works after an
addon update:

- Windows: `native/bin/ssbh_blender_preview.dll` (DX12)
- Linux: `native/bin/libssbh_blender_preview.so` (Vulkan)
- macOS: `native/bin/libssbh_blender_preview.dylib` (Metal, Intel + Apple Silicon)

Linux and macOS use CPU blit into the viewport. Windows uses DX12/OpenGL
interop with Blender's OpenGL backend and CPU readback with its Vulkan backend.
Current builds submit readback at frame change and upload only the covered
rectangle, packed as three RGBA8 pixels per four floats. During Fast Playback
the plugin also plays the `.nuanmb` clips of unedited stage models itself
(`src/clips.rs`, `source/viewport/smash_vp_stage_play.py`). An older plugin
without these functions still works, only slower. Rebuild and replace the matching file when the crate changes.

## Build

1. Put `ssbh_wgpu` at `native/vendor/ssbh_wgpu`.
   Copy `vendor/ssbh_wgpu` from an Ultimate Studio checkout at the commit in
   `native/ssbu_studio.rev`. The repository is private, so CI reads it with the
   `SSBH_STUDIO_DEPLOY_KEY` secret, the private half of a read-only deploy key of
   that repository. To replace it, make a new key pair with `ssh-keygen -t ed25519`,
   add the public half to Ultimate Studio (Settings > Deploy keys, no write access) and
   put the private half in this repository's secret. To copy that exact commit from
   a local checkout, run this from the addon folder:

   ```
   mkdir -p native/vendor
   git -C ../ultimate-studio archive "$(cat native/ssbu_studio.rev)" vendor/ssbh_wgpu | tar -x -C native
   ```
2. A current nightly Rust, the toolchain CI uses. With an older default toolchain, build with `cargo +nightly build --release`.
3. From `native/ssbh_blender_preview/`:

```
python patch_vendor.py
cargo build --release
```

Copy the result over the shipped plugin:

- Windows: `target/release/ssbh_blender_preview.dll` → `native/bin/ssbh_blender_preview.dll`
- Linux: `target/release/libssbh_blender_preview.so` → `native/bin/libssbh_blender_preview.so`
- macOS: `target/release/libssbh_blender_preview.dylib` → `native/bin/libssbh_blender_preview.dylib`

The addon searches `native/bin/` then `target/release/` then `target/debug/`.

A plugin built on your own machine contains its folder paths. Before committing one,
build with `RUSTFLAGS` set to `--remap-path-prefix=<your home folder>=/home`.

Do not commit `vendor/`, `target/`, or `*.reload.dll`. Do not put a
machine-specific path in `Cargo.toml`.

The patch step adds per-mesh transforms, pose uploads without the debug skeleton
and opaque coverage, and shrinks render targets that only Ultimate Studio's overlays
use. It stops with an error if the renderer source changed underneath it. Use a
local vendor copy, not a junction to another checkout. CI applies the same patch.

Frames are premultiplied color in sRGB bytes. The addon decodes and blends them,
so edges stay smooth and glow shows over the backdrop. Saved captures use
straight alpha.

## Regression checks

Run `Blender --background --factory-startup --python-exit-code 1 --python native/ssbh_blender_preview/test_viewport.py` from the repository root. Optional arguments after `--` are the Vegito model folder, transformation `.nuanmb`, and built plugin path. The optional GPU checks verify opaque animated hair, mesh translation/reset, material reset/reapply, transparent background, and report the median material-update time across five 120-frame samples.

Material animation now uploads only changed material entries. Mesh transform sync shares armature inverse matrices and uploads only changed meshes. These optimizations preserve rendering quality; the material microbenchmark is not an end-to-end viewport FPS measurement.
