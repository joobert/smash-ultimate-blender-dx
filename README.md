<h1 align="center">
  Smash Ultimate Blender Deluxe
</h1>

<h6 align="center">
  Blender 5.0+ add-on for Super Smash Bros. Ultimate models, animations, rigging, and shaders
</h6>

<p align="center">
  <img height="170" alt="Smash Ultimate Blender Deluxe" src="docs/readme/icon.png">
</p>

<p align="center">
  <a href="#system-requirements"><img alt="Blender 5.0+" src="https://img.shields.io/badge/Blender-5.0%2B-ea7600?logo=blender&logoColor=white"></a>
  <a href="https://github.com/ssbucarlos/smash-ultimate-blender/wiki"><img alt="Classic Wiki" src="https://img.shields.io/badge/classic%20wiki-guide-2ea44f"></a>
  <a href="CHANGELOG.md"><img alt="Changelog" src="https://img.shields.io/badge/changelog-0.9.3%20pre--release-0070f3"></a>
  <a href="CONTRIBUTING.md"><img alt="Contributing" src="https://img.shields.io/badge/contributing-dev%20branch-6f42c1"></a>
</p>

---

**Smash Ultimate Blender Deluxe** (`joobert/smash-ultimate-blender-dx`) is a Blender add-on for working with *Super Smash Bros. Ultimate* models, animations, materials, stage lighting, live swing physics, and retargeting.

It grew out of [ssbucarlos/smash-ultimate-blender](https://github.com/ssbucarlos/smash-ultimate-blender) and [CrusherD2/smash-ultimate-blender](https://github.com/CrusherD2/smash-ultimate-blender) (Animation Workflow). It keeps the original SSBH import/export pipeline and adds the tools you actually need day-to-day in Blender: **Smash Viewport**, an independent IK/FK **Animation Rig** with **Custom Components** and **Pin in Place**, **Live Swing Physics**, **Loop & Transition Lab**, **Animation Layers / NLA** support, **Stage Tools**, `flip.prc` generation, direct `.nutexb` resizing and AI upscaling, a six-step **Retargeting** workflow, and **Export Doctor**.

If you only want basic vanilla model and animation import/export, [ssbucarlos/smash-ultimate-blender](https://github.com/ssbucarlos/smash-ultimate-blender) is still out there. Use **Smash Ultimate Blender Deluxe** when you want the full rigging, animation, and shader toolkit.

It works together with [Ultimate Studio](https://github.com/joobert/ultimate-studio), the desktop editor for movesets, effects, stages and audio: [send models and animations back and forth](#open-in-ultimate-studio) with one click.

![Mario in Smash Viewport with the Ultimate tab](docs/readme/blender-overview.png)

## Smash Viewport

A custom render engine that draws Smash Ultimate shaders right inside Blender using the `ssbh_wgpu` renderer from Ultimate Studio, which runs shaders converted from the game's own.

![Mario idle in Smash Viewport](docs/readme/smash-viewport.png)

1. Go to **Properties → Render → Render Engine → Smash Viewport**.
2. Switch the 3D Viewport to **Rendered** shading (not Solid or Material Preview).
3. Floor grid and other viewport overlays still live under **Viewport Overlays** — hide them there if you want a clean backdrop.

![Smash Viewport render settings](docs/readme/smash-viewport-settings.png)

- **Background & Lighting:** Pick a clear color, use **Training Lights** for a quick default, or load a stage `light.nuanmb` (or edit stage suns live from **Stage Tools**).
- **Non-Smash meshes & ortho views:** Non-Smash meshes (like retarget sources) still get basic lighting so they aren't black silhouettes, and Numpad ortho views automatically use a pulled-back perspective so Smash shaders still light properly.
- **Older `.blend` files:** Use **Relink Smash Model Folder** to point old scenes back at their original `.numshb` folder.

Prebuilt native plugins are bundled in the add-on ZIP:

| OS | File | GPU API |
| --- | --- | --- |
| Windows | `native/bin/ssbh_blender_preview.dll` | DX12 |
| Linux | `native/bin/libssbh_blender_preview.so` | Vulkan |
| macOS | `native/bin/libssbh_blender_preview.dylib` | Metal (Intel + Apple Silicon) |

After updating native plugins, **fully quit and reopen Blender** (F3 reload isn't enough for the OS to swap the loaded library). See [`native/README.md`](native/README.md) if you want to build them yourself.

---

## Features

Panels in the 3D Viewport's **Ultimate** sidebar tab (`N`) have a small **?** button in their header linking straight to docs (you can turn those off in add-on preferences). Hover any control for a quick tooltip. Long operations report progress in Blender's bottom status bar, and batch imports/edits let Blender redraw between items so you can press **Esc** to stop while keeping finished work.

### Animation Importer and Exporter

![Ultimate tab: model and animation importer](docs/readme/ultimate-tab.png)

- **Folders & multi-select:** Browse single `.nuanmb` files or add animation folders (including parent folders, symlinks, and Windows junctions). Remembered folders stay saved per armature in the `.blend`, with Ctrl/Shift multi-select and **Import Selected / All** (transform, material, and visibility options).
- **Automatic rig matching:** Importing transforms onto a rig with IK, finger sliders, or custom components fits those controls to the incoming motion automatically, for single and batch imports alike.
- **Batch export & presets:** Export the active action or batch-export checked actions to any loaded folder (using evaluated rig samples directly and yielding during batch preflight checks and writes). Includes bone override lists, a **Thrown** keep-list preset (omits fingers/helpers and strips location keys), and `Purge Current` / `Purge All Anims` for unused visibility tracks.
- **Motion List integration:** The **Ultimate Motion List** panel reads and updates `motion_list.bin/.yml/.yaml` alongside exports — cancel frames as timeline markers, blend frames, and Turn/Loop/Move flags. See [Motion list integration](docs/motion-list.md).

### Raw Animations

Use **Ultimate → Anim → Animation I/O → Raw** when you want to save and re-edit unbaked, sparse keyframe clips (`.rawanim`) instead of working back from baked `.nuanmb` files.

- Browse a `rawanims` folder (auto-discovered beside fighter `motion/body` folders) and import selected, all, or individual files.
- **Export Raw Animation** saves your active clip along with its rig setup (controller bones, widgets, constraints, drivers, finger modes, and keyframe handles) so re-importing doesn't need an FK-to-IK rematch.
- Turn on **Include Raw with .NUANMB Export** (or **Also Export Raw Animation** in the `.nuanmb` export dialog) to write a paired `.rawanim` automatically whenever a `.nuanmb` export passes preflight and retain subframe keys in Blender.

### Model Folders and Export Settings

- Set named **Default Model Import Folders** (shown in the Model I/O panel's `Folder:` dropdown), default vanilla `.nusktb`, and export folders in add-on preferences, or map individual source model directories to their export folders with **Add Model Folder** (follows symlinks and Windows junctions).
- **Auto-import Default Eyelid** checks itself automatically when the selected costume's motion folder (or `c00` fallback) contains `a00defaulteyelid.nuanmb`.
- Model export defaults to **Order Only** (keeps vanilla bone order with your Blender bone transforms), with **Order & Values** and **No Link** options available. See [Model workflow folders](docs/model-workflow-folders.md).

### Export Doctor

Runs 22 preflight checks before model or animation export (materials, texture dimensions and color spaces, weights, modifiers, transforms, naming collisions, unbaked IK controls, moved LegC / ClavicleC bones, camera framing, missing paths, and more).

- If preflight spots a blocking issue, Export Doctor opens itself in the Ultimate tab instead of silently writing broken files.
- Click any result to select the offending object, material, bone, or action, or hit **Fix Safe Issues** to clean up common problems in one click.
- Non-Smash materials can automatically convert to basic Smash materials on export (configurable under Preflight Settings).

### Bulk Animation Files

Edits a whole folder of `.nuanmb` files at once without importing them (**Ultimate → Prep**). It uses the motion folder that came with your model; pick another one from the folder menu. **Port Visibility Animation** in the armature's visibility tracks also opens this panel in Visibility → Copy mode.

- **Remove** bone, visibility, or material tracks. For bones you can reset only Location, Rotation, or Scale to the rest pose, and **Keep Children in Place** re-keys direct children so they don't move.
- **Rename** tracks one by one or with find and replace.
- **Copy** tracks from another folder. Files are matched by name, each track can go to a different name, and partial-channel bone copies can pick a `model.nusktb` skeleton when adding new tracks.
- **Flags** turns Compensate Scale and the override flags on or off per bone.
- **List Files to Change** previews the edit. When saving in place with **Back Up Originals First** on, **Undo Last Edit** puts the old files back (backups are kept in `_bulk_backups` inside the folder; delete it before you ship the mod). Saving to **Other Folder** prompts before overwriting existing files instead of writing `_bulk_backups` there.

### Animation Tools

![Animation rig controls on Mario](docs/readme/animation-rig.png)

- **Animation Rig & Rig Extras:** One-click control rig on any `smush_blender_import` armature with optional arm/leg IK (including extra arms like `HandL2`), **Finger Sliders** (sliders, Smash finger circles, or both), and **Eye Look** (`BL_EyeLook` driving `CustomVector31`). Add or **Bake & Remove** IK, Eyes, Fingers, and Custom Components individually anytime.
- **Independent IK & FK:** IK and FK stay on separate channels with keyable **Switch to IK** / **Switch to FK** per Arms, Legs, or Both, optional **IK Stretch** / **Stretch Chain** with **ArmIK Pull**, **Custom IK** chains, **Hide Off-Mode Bones**, viewport gizmo buttons (**Switch FK**, **Plant**, **Release**), fast whole-frame IK baking with optional **Preserve Subframes** and full rollback on error/cancel (handling non-uniform/mirrored parent scale, stepped holds, and live NLA/Layers), and 1:1 analytic FK-to-IK matching powered by a bundled [Rust math library](native/ik_match/README.md) (with NumPy fallback). See [IK/FK workflow](docs/ik-fk-workflow.md).
- **Live Floor Contact, Heel Roll & Pin in Place:** Calibrate heel/toe or palm/finger points to keep limbs grounded on a live floor, use reverse heel lift (`FootRollIK`) and multi-joint toe bending (`ToeBendIKL/R`), or lock a hand/foot in place with **Pin in Place** while animating the rest of the body. See [Live IK floor contact](docs/ik-floor-contact.md).
- **Custom Components:** Build reusable JSON control presets for bones the standard rig doesn't cover — captured-pose bone eyes, eyelids/blinks, mouth expressions (with Expression dropdown, 0–1 Strength slider, and intermediate checkpoints), look targets, isolated handles, extra IK chains, tail/wing/jaw rotation sliders, and customizable widget shapes. See [Custom animation rig components](docs/custom-components.md).
- **Loop & Transition Lab:** Scores loop seams per bone with a viewport heatmap, fixes endpoints and tangents (**Reconcile Endpoints** / **Match Tangents**), and previews loops or game-style A → B transitions. See [Loop & Transition Lab](docs/loop-transition-lab.md).
- **Poses, Mirror & Utilities:** Includes an **Idle Pose Library**, **User Poses**, Y/X/Z **Mirror Animation** (single or all loaded actions, including **Smash Y Anim Flip**), **Rotate Animation**, and quick helpers under **Animation Utilities** (Transfer Hip to Trans, Ground Character, Remove Swing Anim, **Remove Keyframes from "C" Bones**, and more).
- **Animation Layers & NLA:** Works with plain NLA tracks and with the separate *Animation Layers* add-on (if you own it), including synced material, visibility, and camera data layers so `.nuanmb` export matches every unmuted layer in the viewport.
- **Action Navigation & Captures:** On the Action Editor header, use **Start Animation Scroll** (can start with no selection and follows the selected armature as you mouse wheel through actions), **Start Sequence**, `Ctrl+Up`/`Ctrl+Down`, Timeline FPS presets, or **GIF or Photo** to copy transparent screenshots and 30/60 FPS GIFs right to the clipboard.

### Smash Toolbar

Switch any Blender editor area to **Smash Toolbar** to build a strip of your favorite buttons and lists. Right-click commands, settings, or the Animation I/O / Idle Pose Library lists and pick **Add to Smash Toolbar**, then organize groups and icons from its gear menu.

### Model Tools

![Model Tools and the rest of the Ultimate tab](docs/readme/model-tools.png)

- Limit weights to 4, **Mirror Selected Bones** (adds a `FLIP` suffix for bones without `L`/`R`) and **Mirror Vertex Groups** (swaps both `L`/`R` and `FLIP` pairs), mirror meshes, unstack UVs, convert shape keys to meshes, **Bulk Blend from Shape** (also in Edit Mode under **Vertex → Bulk Blend from Shape** to blend selected vertices from any shape key across all shape keys at once, with Basis, source, and lock controls), **Apply Pose as Rest Pose** (under **Whole Armature**, bakes enabled Armature modifiers into child meshes, shape keys, and custom normals while keeping modifier stacks intact), clean up unweighted/selected bones, copy bone roll, and refresh bone display.
- **Magic Exo Skel Maker** lives inside Model Tools (build, preview modifiers, un-exo, bone align, weight transfer, and cleanup).
- **VIS Mesh Bake:** Bake facial poses into new Smash vis meshes with transferred weights and linked visibility tracks.
- **`flip.prc` Export:** Generate `flip.prc` alongside `update.prc` from a vanilla reference for custom bones, FLIP meshes, left/right materials, and swing bones.
- **Attribute Renamer:** Built into **Materials & Renamer → Renamer** for fixing UV/color attribute names and renaming material/image datablocks. See [Attribute Renamer](docs/attribute-renamer.md).

### Texture Resizing

Open **Resize Textures** from any Ultimate material to downsample (halve dimensions) or upscale (2×/4×) assigned images with a live size preview.

- **Local AI Upscaling:** Uses `realesrgan-ncnn-vulkan` locally (Vulkan on Windows/Linux, Metal on macOS) with a one-click checksum-verified download, *General Detail* / *Illustration* / *Fast Illustration* models, **Seamless Edges** tiling, and safe defaults that keep alpha and normal/data maps clean unless you opt in.
- Resized images support Undo and pack into the `.blend` (save the file and export textures to write updated `.nutexb` files).

### Materials

Edit Ultimate shader booleans, floats, vectors, textures, samplers, blend states, and rasterizer states under **Material Properties → Ultimate Material Data**, copy settings from another material, or reload materials from disk with [Material Re-Importer](docs/material-reimporter.md).

- **Solid Shading Preview:** In the **Solid** shading popover, choose **Texture** for original textures with animated eyes or **Smash** for material tinting and skin shading (both keep your lighting, and **Smash Studio** is available as an optional studio light).

### Swing Physics

Import, edit, and export `swing.prc` chains, per-bone physics, and collision shapes (spheres, ovals, ellipsoids, capsules, planes, and connections) under **Ultimate → Swing** and **Object Data Properties → Ultimate Swing Data**. Includes **Add Null Swing Bones** for terminal `_null` endpoints and reusable bone/chain presets.

**Auto Swing** sets chains up for you: group them by what they are (skirt, cape, hair...), and it plays the fighter's animations with the game's physics to find values, limits, collision shapes, and connections that keep the cloth out of the body. Groups that are already good are left alone.

Turn on **Live Swing Physics** to simulate swing bones right on the timeline (editable data or attached PRC, with automatic `swingblend.prc` loading, Smash Y-up or Blender Z-up wind, **Pause**, **Reset**, **Step 1/60 s**, **Whole Frames**, and **Show Collisions**).

### Armature Collection Presets

Save and reapply an armature's scene collections, materials, bone collections, bone colors/shapes, and display settings. Store presets per `.blend`, globally, or in a custom folder, preview exact/fuzzy matches before applying, and optionally **Link to Model Folder** to auto-apply a preset on import.

### Easy Facial Animation

Compact floating window (stays on top on Windows unless you toggle **Front** off) for vis-mesh and bone-based expressions with thumbnails, JSON expression libraries, vis-track previews, and face-camera controls. *(For captured-pose bone eyes/eyelids/mouth controls, use [Custom animation rig components](docs/custom-components.md).)*

### Misc.

- **Animation Objects:** Point **Vanilla Game Files** in add-on preferences at your Smash Ultimate dump, or [straight at the game's `data.arc`](docs/model-workflow-folders.md#using-dataarc-instead-of-a-game-dump), to automatically load, scale, attach, and hide/unhide held items and grab/throw victims as you switch animations (with Swing/Shoot/Victim selectors, a searchable Victim Anim picker, and manual throw pairing).
- **Eye Look (`CustomVector31`):** Set up `EyeL`/`EyeR` tracks, add `BL_EyeLook` (`BL_EyeLookL`/`BL_EyeLookR`), match from material, preview live, and bake for export.
- **Convert All to Principled BSDF** / **Revert to Smash Material**, plus a quick Smash Viewport toggle.

### Retargeting

Embeds Expy Kit in a six-step workflow (**Groundwork → Line Up → Map Bones → Bind → Check the Motion → Bake**) with an optional **Guided Mode**, Smash / `SmashIK` auto-presets, saved bone-map presets, non-destructive transform offsets, pose/foot/toe matching, and batch action baking.

- **Step 3 Mapping Tools:** Review mappings before continuing to Bind, use **Auto Populate Finger** to fill chains from a mapped joint or selected base bone, mirror sides without an active bone, and edit or clear a populated **Lower Spine** in Core.
- **Bake Actions:** Bakes object motion onto root bones such as `Trans` (re-bake older clips to replace object keys) and keeps IK controls editable when **Keep IK Bones** is enabled.

### Stage Tools

- **Import Stage:** Pick a stage by name in the **Stage** dropdown, which lists the stages of your **Vanilla Game Files** (a game dump or `data.arc`, set in the add-on preferences), and press **Import Game Stage**. **Import Custom Stage** opens a stage folder of your own (the one with `normal` or `battle` in it, also inside a mod). **Form** picks the normal or the Battlefield / Omega version. Both load every model with its motion, plus lights, ambient light, reflections, color grading, and render params. **Look** switches between the areas, seasons, or rooms of a stage and keeps your edits. **Remove Stage** (the trash icon) takes it all out again and leaves your other objects alone.
- **Import / Export Render Folder:** Load a whole stage `render/` folder (`lightNN.nuanmb` light sets, `reflection_cubemap.nutexb`, `chara.shpcanim` / `stage.shpcanim`, `render_param.prc`, and color-grading LUT preview). Export only rewrites files you edited and keeps untouched files byte-identical.
- **Drive Smash Viewport:** Editing lights in Stage Tools updates Smash Viewport live. Swap cubemaps, tweak `render_param.prc` values with ParamLabels names, or drop in a scaled **Battlefield Reference** stage for judging fighter proportions.

### Animation Data and Blender 5

- Full Blender 5.x Action Slots / F-Curve support with automatic SAP action sync so visibility and material tracks stay attached to the active animation.
- `ParamLabels.csv` lives outside the add-on folder (`%APPDATA%/Smash Ultimate Labels` on Windows) so updates never wipe custom hashes, with **Append New Hashes** for quick batch additions.

### Studio Hub

The Ultimate tab opens with five workflow tabs — **Model**, **Anim**, **Rig**, **Prep**, and **Stage** — and shows only the panels for the tab you pick (narrow sidebars distribute the five icon tabs evenly with the help button on the right). Panels stay visible across 3D View modes (Object, Pose, Edit, Sculpt, and Paint) on their active tab:

- **Model**: Model I/O (Import | Export), Materials & Renamer, Model Tools, Armature Collection Presets
- **Anim**: Animation I/O (Import | Export | Raw), Poses, Mirror & Utilities, Loop & Transition Lab, Retargeting
- **Rig**: Animation Rig & IK, Easy Facial Animation, Eye Look, Swing
- **Prep**: Export Doctor, Bulk Animation Files, Smash Viewport & Utilities
- **Stage**: Stage Tools

#### Open in Ultimate Studio

The button at the right end of Blender's top bar opens the model, animation, swing.prc or stage light you last opened or sent in [Ultimate Studio](https://github.com/joobert/ultimate-studio), which reloads it if it is already open. The arrow beside it lists everything else in the scene you can send. An animation you haven't changed opens straight from its own file. Anything else is exported first, and you see which files it will replace unless you turn that off for the folder. **Open in Blender** in Ultimate Studio does the reverse, and starts Blender if it is closed.

Includes an optional [Simple Tabs startup patch](patches/simple-tabs-immediate-startup.patch).

### Helper Bones (`BL_*`)

Prefix custom helper bones with `BL_` to automatically exclude them from model and animation exports. Note that `BL_` only excludes the bone — bake and remove IK controls with the rig operators before final export.

---

## Core SSBH Support

Everything from the original [ssbucarlos/smash-ultimate-blender](https://github.com/ssbucarlos/smash-ultimate-blender) add-on is included (see the [classic wiki](https://github.com/ssbucarlos/smash-ultimate-blender/wiki) for core tutorials):

- Import/export for `.numdlb`, `.numshb`, `.nusktb`, `.nuhlpb`, `update.prc`, `flip.prc`, `.numeshexb`, `.adjb`, `.numatb`, `.nutexb`, `.nuanmb`, `swing.prc`, and camera `.nuanmb`
- Collada `.dae` import on Blender 5.x (including BrawlBox exports)
- Smash material conversion (Principled BSDF and Fortnite FPv3 `_D`/`_M`/`_S` maps), vis/mat drivers, and original eye modal

---

## Installation

1. Download the [Stable ZIP (`main`)](https://github.com/joobert/smash-ultimate-blender-dx/archive/refs/heads/main.zip).
2. In Blender, go to **Edit → Preferences → Add-ons → Install From Disk** and select the ZIP.
3. Enable **Smash Ultimate Blender Deluxe**.
4. Press `N` in the 3D Viewport and open the **Ultimate** tab.
   - *Missing a specific panel?* Switch tabs in the **Studio Hub** bar at the top of the Ultimate tab.

## System Requirements

- 64-bit **Blender 5.0+** on Windows, Linux, or macOS (Intel & Apple Silicon).
- **Smash Viewport** needs a working DX12 (Windows), Vulkan (Linux), or Metal (macOS) GPU driver.

If Blender runs fine but the add-on won't enable, please [open an issue](https://github.com/joobert/smash-ultimate-blender-dx/issues).

## Updating & Uninstalling

### Auto-updater

Pick your update channel under **Preferences → Add-ons → Smash Ultimate Blender Deluxe → Plugin Updates**:

- **Stable (`main`)** *(default)* — notifies you on new version releases.
- **Development (`dev`)** *(opt-in)* — offers new commits between releases (with **Skip This Build** and an easy **Install Stable** switch back).

The updater checks at startup, downloads the exact commit, offers to save unsaved files before restarting Blender, and shows a one-time **What's New** popup from [`CHANGELOG.md`](CHANGELOG.md) (you can turn the popup off in preferences). If an update touches the native Smash Viewport or Swing Physics libraries, fully quit Blender once afterward so the new binary can load.

> **Upgrading from an older Smash Ultimate Blender Tools install** (`CrusherD2/smash-ultimate-blender` or `joobert/smash-ultimate-blender`): disable and remove the old add-on, restart Blender, and install the **Smash Ultimate Blender Deluxe** ZIP once. Your existing config, presets, and `ParamLabels.csv` carry over automatically.

### Manual Update / Uninstall

Disable the add-on, restart Blender, click **Remove**, and (for manual updates) install the new ZIP.

## Troubleshooting

1. **Export problems:** Run **Export Doctor** in the Ultimate tab, then check the [wiki export guide](https://github.com/ssbucarlos/smash-ultimate-blender/wiki/Read-this-if-you-have-export-issues.-Or-want-to-avoid-Export-Issues).
2. Check [Known Blender Issues](https://github.com/ssbucarlos/smash-ultimate-blender/wiki/Known-Blender-Issues).
3. Still stuck? File a bug or feature request on [joobert/smash-ultimate-blender-dx issues](https://github.com/joobert/smash-ultimate-blender-dx/issues).

## Contributing & Tests

All development happens on **`dev`** — `main` is only updated by merging `dev` for stable releases. Branch off `dev`, open PRs targeting `dev`, and test via the Development update channel. See [`CONTRIBUTING.md`](CONTRIBUTING.md) for the full workflow and layout.

```bash
python -m pytest tests                                           # pure-Python tests
python tests/run_blender_test.py --blender /path/to/blender      # Blender integration tests
```
*(Tests that need local fighter assets you don't have print `SKIP` and pass.)*

## Useful Tools

- [SSBH Editor](https://github.com/ScanMountGoat/ssbh_editor)
- [Ultimate Tex](https://github.com/ScanMountGoat/ultimate_tex)
- [Switch Toolbox](https://github.com/KillzXGaming/Switch-Toolbox)

## Credits & Special Thanks

- **Carlos Aguilar** ([ssbucarlos/smash-ultimate-blender](https://github.com/ssbucarlos/smash-ultimate-blender)) — original Smash Ultimate Blender add-on, core SSBH import/export pipeline, and wiki
- **ScanMountGoat (SMG)** — [ssbh_data_py](https://github.com/ScanMountGoat/ssbh_data_py), [SSBH Editor](https://github.com/ScanMountGoat/ssbh_editor) / `ssbh_wgpu`, [Ultimate Tex](https://github.com/ScanMountGoat/ultimate_tex), and CrossMod shader reference
- **CrusherD2** ([CrusherD2/smash-ultimate-blender](https://github.com/CrusherD2/smash-ultimate-blender)) — Animation Workflow foundation, Smash Viewport, Animation Rig, Retargeting workflow, and ongoing contributions to Smash Ultimate Blender Deluxe
- **Directal** ([DirectalArrowYT/DirectWorkflow](https://github.com/DirectalArrowYT/DirectWorkflow)) — workflow ideas and features ported from the DirectWorkflow fork
- **Carlos Eduardo Barreto** ([Expy Kit](https://github.com/carlosedubarreto/ExPy-Kit)) — retargeting engine embedded in the Retargeting tab
- **Rokoko** — UI patterns used as reference for the Magic Exo Skel Maker panels
