# Changelog

Patch notes shown by the plugin's updater. When you bump `bl_info['version']` in
`__init__.py`, add a section for that version at the top:

    ## 1.0.1 - 2026-12-15
    - One short, user-facing line per change

The updater shows every section newer than the user's installed version, and
the "What's New" popup shows them once after the update installs. Sections
that aren't headed by a version number (like "Unreleased") are never shown.

## Unreleased

- Import Stage (Stage tab) loads a whole stage in one go: every model with its motion, lights, ambient light, reflections, color grading, and render params. A dropdown lists the stages of your game dump or `data.arc` by name, and Import Custom Stage opens a stage or mod folder.
- Stages with several areas, seasons, or rooms get a Look menu that switches models and lighting together and keeps your edits. Remove Stage takes the whole stage out again without touching your other objects.
- Smash Viewport (Windows) shows stages with their own ambient light, color correction, bloom, and background color, and plays each stage model's material animation.
- Stages play much faster in Smash Viewport (Windows), often close to 60 fps. Fast Playback lets the renderer play the clips of stage models directly, and gives a model back to Blender as soon as you edit it.
- Importing a stage sets the scene to 60 fps, the game's speed, if it still has Blender's default of 24.
- Adding a fighter to a stage no longer reloads the stage.
- Importing a model no longer loses its materials after many different models were imported.
- Import Render Folder reads stages that number or name their lighting files, and export keeps those names.
- A button at the right of Blender's top bar opens your model, animation, swing.prc or stage light in Ultimate Studio, the new name of SSBH Studio. An animation you haven't changed opens straight from its own file; anything else is exported first, and it asks before replacing files.
- Ultimate Studio's Open in Blender button opens its model, animation, swing.prc, stage light or ambient light in Blender. If the model is already in the scene, you choose to keep it, replace it, or add a copy. Both need a version of Ultimate Studio that has that button.
- Smash Viewport (Windows) uses Ultimate Studio's renderer, which runs the game's own material shaders, so skin, metal, hair, and glow look much closer to the game.
- Smash Viewport opens in about 1 second instead of 8 and uses about 40% less graphics memory. The first load of a model can take up to about a second longer.
- Soft edges and glowing effects blend over the 3D View background, and copied photos keep them.
- The floor grid no longer shows through characters while an animation plays in Smash Viewport.
- Switching workspace while an animation plays no longer leaves models hidden in the workspace you left.
- Saving or turning off Smash Viewport no longer unhides or unlocks meshes you hid or made unselectable.
- Smash Viewport switches the scene to the Standard view transform so colors match the game, and gives your own setting back when you turn it off.
- Smash Viewport shows stage light changes right away, and a missing or broken light file resets to the default lights.
- Material animations stay in step with the pose when you change the playback range.
- Smash Viewport picks up a second character's files after you export them again, and returns to your previous render engine after undo or reopening a file.
- Auto Swing is rebuilt. It starts each piece of hair or cloth from a similar vanilla fighter or from its own values, plays every animation in the model's animation folder plus the current one, and fits physics, limits, collisions and connections until the cloth stays out of the body.
- Auto Swing leaves a group alone unless it finds something clearly better, so good swing data is not replaced. Legs that show through gaps and cloth that is pulled apart count as faults too.
- The Auto Swing panel says what happened to each group, and its buttons load the animations that still clip at the right moment. Esc stops a run.
- The Selected Bones button of a swing group adds the chains of the selected bones instead of failing with an error.
- Live Swing handles skirt chains (`Is Skirt`) like the game.
- Use the game's `data.arc` as the game dump: set Vanilla Game Files to data.arc in the add-on preferences instead of extracting everything with ArcExplorer. Model I/O and Animation I/O list it as a Data.arc folder, where you pick a fighter by name (hover for the internal one) and which part of it to import.

## 0.9.3 - 2026-12-23

- Animation export runs about 4.5x faster, or 2.5x with a live IK rig.
- IK baking is more accurate: limbs and attached props stay in place under uneven squash and stretch.
- Studio Hub sorts the Ultimate tab into Model, Anim, Rig, Prep, and Stage tabs, replacing Panel Presets.
- Bulk Animation Files (Prep tab) edits bone, visibility, and material tracks across a whole folder of animations.
- A failed or cancelled IK bake restores your clips, action slots, and rig.
- Bulk Blend from Shape (`Vertex -> Bulk Blend from Shape` in Mesh Edit Mode and Model Tools -> Mesh -> Shape Keys) blends selected vertices from any shape key across all shape keys at once, matching Blender's Blend/Add behavior with options for Include Basis, Include Source Shape, and Skip Locked plus single-step Undo.
- IK baking keys whole frames by default, matching `.nuanmb` export. Turn on Preserve Subframes for slow motion, motion blur, or scaled NLA playback, and Also Export Raw Animation in the export dialog to keep subframe keys in a paired `.rawanim`.
- IK baking keeps stepped (`CONSTANT`) holds, avoids 360° Euler flips, zero-scale pose corruption, and Bezier overshoot, and no longer fails on closely spaced subframe keys.
- Live NLA baking respects solo tracks, active actions layered over strips, and scaled or repeated strips. Animation Layers bakes cover the full layer stack.
- Bulk IK isolates poses per clip, preserves custom switch actions, and strips IK helper curves without touching other action slots.
- Bulk Animation Files can remove, rename, copy, or change flags on tracks, with a preview, in-place backups and undo, and overwrite confirmation when saving to another folder. It starts on the motion folder of your loaded model.
- Model and Animation importers and exporters are merged into Model I/O and Animation I/O panels. A saved Panel Presets Smash Toolbar button is hidden.
- Port Visibility Animation in the armature's visibility tracks now opens Bulk Animation Files, so tracks are paired in the panel instead of a text file.
- Export Doctor warns when an animation has keyframes that move LegC or ClavicleC, with a one-click fix that clears them and keeps the pose. After a batch export, using a fix re-checks every exported animation instead of only the active one.
- LegC and ClavicleC are no longer hidden or made unselectable by the Animation Rig, IK tools, or reopening a file. Files where they were already locked are unlocked once when opened, while manual locks are preserved afterward.
- Mirror Selected Bones (Model Tools) keeps the name of a bone without L or R and adds a `FLIP` suffix to its mirrored copy (`Badge` -> `BadgeFLIP`), and Mirror Vertex Groups swaps matching `FLIP` pairs.
- Remove Keyframes from "C" Bones (Animation Utilities) returns LegC and ClavicleC to rest for the whole animation and re-keys their child bones so the pose stays the same.
- Studio Hub panels stay visible across 3D View modes (Object, Pose, Edit, Sculpt, and Paint) on their active tab instead of disappearing when switching modes.
- Compact Studio Hub tabs share the available width and keep help on the right.
- Retargeting lets you review bone mappings before binding, and auto-populate or mirror finger chains.
- Long operations show progress in the status bar, and cancelling a GIF capture clears it.
- Animation Rig & IK splits into Anim Rig and IK Tools modes with flat collapsible sections for Custom IK Bones, Live Floor Contact, Pin in Place, and Bulk IK.
- Bake Actions bakes object motion into root bones and can keep IK controls editable.
- Poses, Mirror & Utilities puts Mirror and Rotate side by side and combines the Idle Pose Library and User Poses behind one switch.
- Animation Scroll can start without a selection and follows the selected armature.
- Model Tools moves to the Model tab and splits into Mesh and Armature tabs that follow the active object; each group says once what it needs, and Roll Value Copier and Magic Exo Skel Maker fold away on the Armature tab.
- Model Tools adds Apply Pose as Rest Pose for the whole armature, preserving mesh modifiers, custom normals and shape keys.
- Blender can redraw during batch imports, exports, and edits. Press Esc between items to stop and keep finished work.
- Materials & Renamer combines Re-Import, Copy (sharing one target armature), and Renamer modes, with Convert to Principled BSDF always at the bottom.
- Solid shading adds a Smash option for material colors and skin shading, and Texture supports animated eyes.

## 0.9.2 - 2026-12-11

- Animation Objects (Misc. panel) auto-loads held items and grab/throw victims from your Game Dump folder, attaches them to `HaveR`, `Throw`, or `Trans` with in-game item scales, and hides or switches them automatically as you change animations (including with Animation Layers / NLA).
- Throw victims prefer clips from the main fighter's animation folder, add a searchable Victim Anim picker plus Load Victim on Current Animation, route exports to the main armature's folder, and auto-enable the Thrown export preset while restoring your previous export settings afterward.
- Animation import now honors full `TransformFlags` (`override_compensate_scale`, root-bone `override_rotation` and `override_scale`, and zero-scale `override_scale` tracks without corrupting rotations) and resets bones to rest pose before vectorized imports and cached victim swaps.
- Add-on Preferences adds named Default Model Import Folders with a matching Folder dropdown in the Model Importer, compact side-by-side Folder / Single import buttons, and Blender's built-in search bar on the model list.
- Animation Layers now renders inline inside Animation Tools instead of a floating popover, removing duplicate sections from the Importer and Exporter while keeping Import Into and batch layer export controls.
- Mirror Animation adds Smash Y Anim Flip (Studio SB `anim_flip`) to the panel and both Mirror Action / Mirror All Actions dialogs.
- Retargeting now allows Custom Bones to target already-mapped Core/limb bones (such as a 3rd spine bone following `Waist`), exposes the optional Lower Spine slot in the Core UI, recreates missing `_RET` helpers under Skip Existing Constraints, and avoids creating orphan `_RET` bones or dangling constraints when a target bone is missing.
- Minimum supported Blender version is now **Blender 5.0+** (Blender 4.x support removed), Blender 5.3+ `Action.fcurves` shims are handled cleanly via layered channelbags, and Solid Preview now tolerates removed materials and objects without crashing.

## 0.9.1 - 2026-12-05

- Auto Swing sets up swing chains in one click: it applies vanilla presets and fixes wherever the mesh clips into the body. Physics you've already tuned are kept.
- Smash Viewport plays back about twice as fast on dense models (Fast Playback, on by default). Picking Smash Viewport as the Render Engine turns it on.
- Texture conversion, the native IK accelerator and AI upscaling now work on Linux and macOS.
- Ultimate Tex 0.4.0 encodes BC2 and odd-size BC textures, so Export Doctor now only warns about them.
- Smart un-Exo removes Exo bones in four guided steps: cleanup, weight transfer, bone alignment and final removal.
- Eye Look uses three bones: BL_EyeLook aims both eyes, and BL_EyeLookL and BL_EyeLookR offset each eye. With Auto Keying on, keying BL_EyeLook keys both.
- GIF capture offers 60 FPS, and 30 FPS at half speed (like the 30 FPS timeline) or full speed. It defaults to the timeline's rate.
- Pin in Place works backward: Pin Here on the frame to hold, then End Pin Here on an earlier frame, with Release Blend easing into the pin.
- Model and animation imports and single and bulk retargeting bakes run faster. Bake Actions adds a Skip Unkeyed Bones option for sparse clips.
- Animation export and rig import matching skip bones with no keyframes instead of treating them as keyed at rest.
- FootRollIK and ToeIK store their solver keys on the controls, like the hand and foot controls (IK rig revision 5). Update IK Rig moves older leg rigs over without re-solving. ArmIK controls can be moved, rotated and scaled independently.
- Animation Scroll switches actions faster, no longer forces Pose Mode, and only takes the mouse wheel over the Action Editor's Action selector. Picking an action from that dropdown while it's on updates the frame range.
- Easy Facial Animation opens as a compact window beside the viewport and remembers its size and position between sessions. On Windows it stays above Blender without taking focus, with a Front toggle to unpin it.
- Animation Exporter and Idle Pose Library each have their own Folder picker, defaulting to the importer's folder and remembered per armature.
- Single-frame IK matching (FK to IK Match on the current frame, idle poses, new IK Tools controls) writes Bezier keys and leaves the interpolation of existing keys alone. Whole-animation matching stays Linear.
- Armature Collection Presets restore each object's viewport and render visibility. Collapse Outliner After Apply is an optional setting.
- Swing Data: Paste Collisions can apply to a whole chain, New Connection adds Recursive Creation and bone eyedroppers, and swing bone settings show tooltips. Live Swing Physics runs faster.
- Smash Toolbar can add the Animation Importer, Panel Presets and Idle Pose Library lists from a right-click on their names, and keeps its settings when the add-on is disabled and re-enabled.
- Model Tools adds Set Roll Values for Armature, and Remove Selected Bones works from Pose Mode. Model export remembers the last folder per scene.
- Bake Constrained carries SAP visibility and material actions across more reliably.
- Without eye look bones, the CustomVector31 mouse operator edits EyeL/EyeR directly again.
- Fixes: the Retargeting panel no longer disappears when mapped bones are missing, Blender 5.2 no longer crashes while a live bake redraws its progress, Export Doctor no longer flags IK controls that are baked automatically, and visibility keys edited during playback are styled once playback stops.

## 0.9.0 - Pre-release (2026-12-01)

- Pre-release of **Smash Ultimate Blender Deluxe** (`joobert/smash-ultimate-blender-dx`), building on the original `ssbucarlos/smash-ultimate-blender` and `CrusherD2/smash-ultimate-blender` projects ahead of the v1.0.0 stable release.
- Export Doctor automatically reveals and expands itself in the Ultimate sidebar when preflight finds issues, and warns on camera framing mismatches (non-16:9 render aspect ratio, non-perspective projection, or non-zero lens shift) with one-click fixes.
- Retargeting workflow redesign: a six-step panel (Groundwork, Line Up, Map Bones, Bind, Check the Motion, Bake) with a collapsible Guided Mode, motion browsing, adjustment-pose tools, improved mapping controls and pose/foot/toe matching, front-orthographic Line Up framing, the SmashIK preset applied after creating arm and leg IK controls, binding from edited mappings (name matching off by default), and stale retarget constraints on unmapped IK-driven bones removed on full rebind.
- Swing Data panel redesign: two-column chain/bone lists with Bone, Chain, Collisions and Presets tabs, collision shape icons on chain and bone rows, one Collision Shapes panel (All view plus per-type filters) with an in-panel add form, "Collide with" buttons for the active swing bone or its chain, Select Active Bone, and Follow Viewport Selection. Import/Export swing.prc moved to the top of Ultimate Swing Data; the sidebar Swing panel keeps Live Swing Physics, Transfer Collisions, and Add Null Swing Bones.
- Swing Auto-Detect (161s to 0.4s) and swing.prc import (24s to 0.7s) batch their ParamLabels.csv writes.
- Retargeting ignores constraints without a target when finding the retarget source armature.
- Retargeting: Create Scale Offset and Create Rotation Offset are merged into one Create Transforms Offset button that also adds Location; adjust location, rotation and scale together in the sidebar, then Apply.
- Matched IK solver keys now live on the hand/foot and pole controls (revision 4), so deleting or retiming control keys removes or moves the matching solver keys too and limbs interpolate cleanly instead of flipping. Update IK Rig moves existing revision-3 hidden keys onto the controls without re-solving, adds a Remove NLA Strips option (kept in the backup and auto-reverted if the strips animated the rig), and remains compatible with Pin in Place, Animation Layers, and Mirror Animation.
- Revamped IK solver and matching (revision 3): replaces correction/fade/pole-orbit helpers with a single hidden IK solve per limb, pose/rotation-offset bones that preserve sliding FK joints 1:1, and on-demand stretch/scale/pull constraints. Includes Follow Parent/Child for stretched chains, endpoint-only Pose Mode hiding (with per-limb Hide Hand and Hide Foot/Toe options), hand/foot control scale pass-through, orange HandIK/FootIK rig widgets, combined Animation Rig creation matching, and safe in-place IK rig upgrades (adapted to preserve Pin in Place, Leg Pull, styled vs plain IK controls, and Animation Layers).
- Retargeting alignment and proximity mapping upgrades: persistent Scale/Rotation Offset controls inside Retargeting > Actions > Conversion (using non-destructive source parent empties), categorized proximity bone mapping, Add Selected Bones for custom bones, empty custom-list preservation, and safer legacy-slot/copy-snapshot batch baking.
- Smash Viewport and workflow fixes: live textured Edit Mode preview, faster pose uploads and undo model reuse, stale deleted-armature guards, isolated-component follows-parent toggle and standalone import matching, and Mirror Animation defaulting to include fingers.
- Rotate Animation creates a turned copy of the base action, keeping travel and gameplay-root keys. Choose the pivot and rotate the whole action, scene range, or current frame.
- Model Tools > VIS Mesh Bake samples facial poses into new Smash meshes, maps weights onto the destination rig, and links any existing matching visibility tracks.
- Live Swing Physics previews swing chains, collisions, connections, wind, and motion-specific blend data during Blender playback. The Swing panel includes pause, reset, single-step, and collision visibility controls.
- Live Swing Physics runs during one-frame playback and supports both Blender Z-up and Smash Y-up wind axes.
- Add Null Swing Bones creates a connected `_null` endpoint for each selected terminal swing bone in Edit or Pose Mode. It copies the parent's length, direction, and roll.
- Follow Scene uses your scene's color management settings when saving a render with Smash Viewport enabled.
- Solid Preview prepares hidden expression textures ahead of time so playback can reuse them at visibility changes.
- Mirrored idle poses now swap and reflect finger poses.
- Smash Viewport refreshes skinning and mesh visibility when a model is shown again in the Outliner.
- Standard knee IK poles face forward, and lifting a foot bends sideways or straight legs toward their poles.
- Pin in Place holds a matched rig's foot or hand while you edit the body. Use Pin Here and End Pin Here to set the interval, Release Blend to ease back into the animation, and Resume Pin to return a limb to an earlier contact point. Pins preserve animated bone offsets and stay smooth between frames on export.
- Camera animation import handles constant tracks and named camera nodes. Perspective export uses the scene's render aspect and pixel aspect to sample the vertical field of view.
- Transfer Swing Collisions copies shapes and assigns them to matching swing bones or to the selected chain by bone order. Existing assignments are kept.
- Port Visibility Animation previews and copies explicitly mapped tracks between matching .nuanmb files. It writes changed animations to a separate output folder and can hold or trim visibility when durations differ.
- Plugin Updates defaults to Stable (main). Testers can opt into Development (dev) for commit-based update prompts and return to the published Stable build through Preferences.
- Import timed material and visibility overlays from the Animation Importer's Material and Visibility Layers panel. The overlays use Blender's NLA, preserve the pose action and play only over their strip range. Browse a folder, import checked files, and mute or remove each overlay independently.
- Animation export follows the evaluated NLA stack, including visibility, materials and camera settings. Mute reference tracks before exporting. For batch export, turn on Apply Other Layers to include the layers above the base action.
- Animation Layers integration is opt-in under Preferences > Add-ons. It adds companion layers for materials, visibility and camera lens settings. Turning Animation Layers off preserves the keyed actions and their slots, and turning it back on carries edits made while it was off into the base layer.
- With Animation Layers on, imports can replace the base layer or add a new layer. Importing onto an existing IK rig and switching motions both preserve the layer stack.
- Idle poses, IK matching and bakes, Bulk IK, and component matching key the active Animation Layers layer while keeping its blend mode. Export Doctor lists the contributing layers, flags gaps in frame coverage and can resync the companion layers.
- Loop & Transition Lab finds discontinuities in bone motion, visibility and materials. It can fix loop endpoints, match tangents and preview repeated loops or A → B transitions before restoring the original animation.
- Transition previews include Aerial → Fall. Dash → Run can read the switch frame from ACMD, and motions with the Move flag carry their position across repeats and transitions.
- Use Split Bones / Vis in the Dope Sheet header to edit bones above visibility and materials. The layout includes Align and Merge, with material tracks collapsed by default.
- Animation search matches both file names and move names such as Jab. Import Selected Animations clears successful selections and leaves failures checked for retry.
- The model browser checks Auto-import Default Eyelid when it finds a00defaulteyelid in the model's motion folder.
- The Facial Picker opens in a Blender-owned window. Edit an existing expression from the pencil button, then save or cancel. The expression keeps its ID, and the optional thumbnail replacement is applied after capture succeeds.
- Mirror Animation swaps left and right while preserving the character's facing and direction of travel. It handles tilted bones, asymmetric rigs, IK targets and keyed pole angles while preserving the face rig and the curves' handles, modifiers, extrapolation and mute state. This workflow replaces the separate Smash Y Anim Flip option.
- Model Tools can mirror custom left/right vertex groups. Action reassignment preserves the selected keyed slot.
- Animation imports suspend Floor Contact during IK matching. Mirroring floor calibration copies the offset to an existing opposite limb, and IK Tools creates plain controls while Create Animation Rig and Add IK apply rig widgets.
- Leg Pull sliders draw each knee toward its KneeIK control while leg Stretch and Chain are on. On rigs with H_Exo_ bones, bake-and-remove tools can also key the helper-constraint pose and mute those constraints afterward.
- Selecting a rig control preserves the current tool and orientation by default. Use Auto-Switch Tool for Rig Controls in Add-on Preferences to enable automatic switching.
- Open .nutexb and Replace with .nutexb load Smash textures directly in Blender. Imports use the texture's color space, and export copies unedited files through unchanged, including game textures Blender cannot decode. Painted textures retain their original format and mipmaps when re-encoded.
- Texture copy-through can locate sources relative to the .blend after a project moves and recognizes unchanged contents even when timestamps differ. Export Doctor flags texture format, dimension and color-space problems and shows which textures will be copied or re-encoded.
- Resize Textures replaces Optimize Textures and adds 2× and 4× upscaling. On Windows, color textures can use Real-ESRGAN while data maps and alpha retain their separate processing.
- Pasting images through Add > Image > From Clipboard preserves transparency on Windows, including semi-transparent pixels.
- Collada import on Blender 5.x includes the meshes from BrawlBox exports. The Brawlbox Model importer is available alongside Collada when the BrawlBox add-on is enabled.
- Model export can write flip.prc alongside update.prc in the matching fighter motion folder. The selected vanilla flip.prc supplies the reference for custom bones, FLIP meshes and left/right materials. Include Swing Bones also exports the swing bones into flip.prc.
- Model export restores selection, hidden meshes and pose position on exit. It preserves the previous mesh and material files if a replacement fails, and keeps same-named meshes in their original order.
- Export Doctor checks only the models or actions included in the export. Animation Only checks the active action.
- Stage Tools can import and export a stage's render folder, switch light sets and edit render_param.prc values. Export preserves untouched files, and Smash Viewport displays the stage reflection cube map and color grading LUT.
- Enable Smash Viewport Engine Automatically is an optional preference for Blender startup and file loads. It is also available in the Misc panel.
- Long operations show progress beside the cursor. Esc stops supported batches after the current item and keeps completed work.
- Background bake workers use clean preferences, handle worker exit without reporting false missing clips and show the affected clip and log when a bake fails.
- Model export skips profiling unless Print Debug Timing Stats is on. IK matching uses the native accelerator, and creating swing chains or shapes avoids repeated writes to ParamLabels.csv.
- Updates install the exact build selected by the updater and restore the previous installation if a file replacement fails. Update and What's New prompts wait for the splash screen to close.
- Enabling another copy disables the active copy before registering shared classes. A failed enable cleans up so the add-on can be retried, and disabling and re-enabling works in the same Blender session.
- Retargeting and swing presets keep your edits while untouched presets update with the add-on. The Retargeting panel also flags an active copy of the separate Expy Kit add-on.
- Undo now works one step at a time across more material, rigging, swing and animation tools.

## Pre-Deluxe History (Smash Ultimate Blender Tools)

The entries below preserve the pre-Deluxe changelog history from the earlier fork series.

### 5.0.4 - 2026-11-17

- Open Smash Toolbar from Blender's editor selector. Add commands and settings from their right-click menus, then arrange them as buttons or groups.
- Add the Animation Importer and Idle Pose Library to Smash Toolbar. Import or apply items directly, or open a larger searchable list.
- The Animation Importer selects the animation under the cursor on the first click after scrolling.
- Smash Viewport removes a model as soon as its armature and child meshes are deleted.

### 5.0.3 - 2026-11-17

- New hand and foot IK controls follow the orientation of the hands and feet they drive. Their longer widgets make them easier to pick.

### 5.0.2 - 2026-11-17

- Smash Viewport refreshes the pose after bones are reparented in Edit Mode, preventing the model from twisting until the next edit.

### 5.0.1 - 2026-11-17

- Smash Viewport shows separate poses for copies of the same fighter, refreshes after armature edits and follows camera pans while zoomed in.
- Facial Picker thumbnails capture Smash Viewport when active, with overlays and gizmos hidden.
- Browse material and visibility layer animations in a folder separate from the regular Animation Importer.
- The model export file picker includes its export options again. Export also restores hidden facial meshes after it finishes.
- Mesh Data properties, including vertex groups and shape keys, are available while Smash Viewport is active.

### 5.0.0 - 2026-11-16

- Smash Viewport supports Vulkan playback with improved GPU readback, color and transparency. Playback updates reuse visibility data and reduce repeated bone uploads.
- Locked orthographic views stay aligned with the model while you animate or zoom. Moved meshes follow the armature, deleted meshes disappear from the preview, and material animation affects the intended material.
- Solid shading in Texture color mode previews Smash textures, animated materials, eye motion and facial visibility. Playback reuses material lookups and skips unchanged preview updates.
- Import material and visibility tracks from a .nuanmb as an overlay on the current animation. Eye-look keys are included when exporting from NLA tweak mode.
- The Facial Picker can sort expressions by move, name or side. Whole-face expressions replace each other, and individual parts such as the mouth and eyes can be combined.
- The Windows Facial Picker opens above Blender. Its Update Controlled Expressions workflow edits a saved expression in place and can optionally replace its thumbnail.
- GIF capture offers 24, 30 and 60 FPS. Profile Playback and Find Slow Animation Parts help identify costly animation updates.
- Linked collection presets preserve imported materials. Mirroring bones selects the new counterparts, and IK matching on helper-bone rigs and swing.prc export run faster.

### 4.9.10 - 2026-11-14

- Use the Animation Importer to pair forward, back, up and down throw and thrown animations from the attacker's motion folder.
- Link the victim to the attacker's Throw bone to preview the pair in Blender. Export uses the victim's authored motion.

### 4.8.0 - 2026-09-23
- Drag and drop Smash files onto the 3D Viewport or Outliner to import them: model files, animations (.nuanmb/.rawanim), swing.prc, stage lighting and .shpcanim. A single drop can mix types, and animations and swing.prc go onto the model that was just imported. Also under File > Import > Smash Ultimate
- Mirror Animation: IK controls now move to the other side with the body, and keyed IK pole angles are swapped and flipped
- Mirror Animation: custom bones (including ones with unusual rest orientations) mirror correctly and follow their parents' mirrored pose, so meshes line up even on rigs with slightly uneven left/right bones
- Mirror Animation: swing bones now move to the other side with the body instead of staying put
- Mirror Animation: the whole face rig is left alone (including Teeth and names like Downlip), and unrelated bones that just contain face-like letters (e.g. "flip") are no longer skipped
- Mirror Animation: expression sliders and eye pads mirror correctly
- New update popup with patch notes and Update Now / Remind Me Later / Skip This Version. You can turn it off in Preferences > Add-ons > Plugin Updates
- Updates that need a newer Blender are shown in the sidebar but can't be installed until you update Blender
- A "What's New" popup appears once after the plugin updates, and you can reopen it from Preferences
- The update check runs in the background, so it no longer slows down Blender startup
- Update Now offers to save unsaved changes before Blender restarts

### 4.7.1 - 2026-09-22
- Much faster animation rig creation and finger matching with a native solver on Windows (e.g. a 55-frame Machamp animation: finger matching went from about 1 minute to about 1 second)
- New Add > Image > From Clipboard in the 3D Viewport: paste a copied image (or a copied image path) as a reference image
- Model export has a "Convert Non-Smash Materials" option (on by default), and the Export Doctor has a matching default in its settings
- The Export Doctor now checks only the animations you are exporting, not every action in the file
- Fixes for applying IK animation, bulk IK and material conversion

### 4.7.0 - 2026-09-16
- Custom Components moved into the Animation Tools sidebar, with a new Match Animation button
- Custom Components gained face poses, a bake/remove workflow, appearance presets, and Make Custom Components (work in progress)
- Importing onto an Animation Rig now matches IK, finger sliders and custom components
- Keyframable Expression dropdown for mouth and eyelid poses, with a Strength control
- Match Finger Controls to Animation, a "Both" finger display mode, and faster finger and component matching
- The native IK accelerator is on by default and makes whole-animation IK matching much faster, with an off switch in Preferences
- IK viewport buttons sit on the widget face (they can be turned off), and connected chain tips extend correctly
- Hide Off-Mode Bones hides FK bones on limbs posed in IK, and IK controls on limbs posed in FK
- Raw anims store the animation rig and match isolated foot roll/toe handles
- Mirror Animation handles custom bones in rest space
- Raw animation export runs the Export Doctor checks first
- Preference to hide the "?" help buttons on Ultimate panels

### 4.6.0 - 2026-09-11
- IK Floor Contact places foot IK controls on the floor and locks their contact
- New FootRollIK, improved reverse foot IK, and a "Stretch Chain" option for stretch IK
- Custom IK: build IK on any bone chain and save or load it as a preset
- Ultimate Motion List integration: load blend frames and flags from the motion list onto an action, and place cancel markers
- Copy Materials From Armature copies materials from another armature onto meshes with the same names
- Panels reorganized, and every Ultimate panel has a "?" button that opens its documentation
- Faster IK matching, baking and import-with-IK, and faster visual bakes using parallel Blender workers
- Finger sliders fixed on Blender 4.x, and their bake is faster
- Bulk channel edits keep the interpolation of keyframes they don't touch
- Removed the "Bake and Exit" checkbox from the bake dialogs
- Fixed animation export

### 4.5.0 - 2026-09-08
- New Export Doctor: checks models and animations before export, fixes safe issues in one click, and can block invalid exports
- Stage Tools: import a Battlefield stage, scaled to your fighter's in-game size, as a size reference
- Optimize Textures previews and halves texture sizes for the active material
- Faster model export, and faster model and animation loading
- Animation Folders: keep several animation folders and switch between them
- Per-model export folders (in Preferences) match each imported model folder to its export destination
- Armature Collection Presets can be linked to a model folder so they apply automatically on import
- Toggle and Key IK Stretch
- Move panels and reset the panel order from Panel Presets
- IK fixes

### 4.4.0 - 2026-09-05
- Panel Presets: built-in All / Animate / Modeling layouts that control which Ultimate panels are shown and in what order
- Armature Collection Presets: save, apply, import and export bone collection setups, with a match report before applying
- Timeline FPS shortcut buttons, plus Play Animation Sequence and next/previous action buttons
- Import a whole animation folder or only selected animations, and purge unused visibility tracks
- Refresh Bone Drawing, and extra ParamLabels files that receive newly generated hashes
- Add or remove IK, Eye Look and Finger Sliders in one click, optionally baking them first
- IK/FK switches ease smoothly, and bakes key into the Animation Layers strip
- Raw Animations have their own panel and can import a single .rawanim file
- Retargeting Guided Mode walks through presets, animations, binding and baking step by step
- Relink Smash Model Folder and Reload Smash Model for Smash Viewport
- Smash Viewport fixes: no black ghost mesh, hair material animations follow the right animation, and Rendered shading no longer restarts sampling endlessly
- Trans exports round-trip correctly, animation saves retry when Windows locks the file, and raw anims import into Blender 5 action slots
