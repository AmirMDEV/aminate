# Changelog

## Version 0.3.20

- Instant Retop transfers skin weights to the original rig influences on a separate quad mesh.
- Enable **Closest quad count** to try multiple Maya remeshes and keep the result nearest the target.
- Marked edges in Feature-guided retopology display in bright pink.

## Version 0.3.19

- Run Guided Retop inside Maya using open edge chains or closed loops.
- Verify continuous quad strips and optionally search for the closest passing quad count.
- Add Amanda tutorial screenshots and a GIF to the offline tutorial.

## Version 0.3.18

- Added a dedicated Retop Tool tab with Maya-native automatic retopology and guided Instant Meshes workflows.
- See progress as Instant Retop remeshes and transfers UVs, materials and texture assignments. It also keeps pivots and preserves hard edges where possible.
- Select an edge loop or face loop from one selected edge.
- Added an offline Retop Tool lesson.
- Added imported-rig reference conversion with shot animation and animation layer preservation.

## Version 0.3.17

- Transfer matched animated custom channels, such as facial sliders, when enabled.
- Sample changing animation layer and group weights, preserve fractional key times, and leave unmatched target channels alone.
- Cancel before writing keys or undo the finished retarget in one step.

## Version 0.3.16

- Show the current step while copying a rig for a teacher demo.
- Show frame and control pair counts during retargeting. Keep base and animation layer key times, including fractional frames.

## Version 0.3.15

- Preserve copied animation when duplicating a teacher demo. Text note pointers no longer interfere with resolving the rig from a selected control.
- Key the text and pointer together. Editing a note preserves its visibility keys.
- Delete only marked teacher demos and their helpers. Keep unrelated objects and layers with similar names.

## Version 0.3.14

- Add guided Manual Setup beside automatic IK/FK detection, with control selection and Channel Box capture.
- Improve verified IK/FK matching, pose preservation, saved mappings and failure rollback.
- Add direct character resizing alongside reusable rig scale controls, and support more verified rig structures.
- Add Parent Manager follow targets, attach points, timeline markers and practice lessons.


## Version 0.3.13 - 2026-11-04

- Add visible Apply Hotkey and Reset Default controls for Tween Machine, Floating Channel Box and Floating Graph Editor in Scene Helpers. Show the current saved binding and unapplied changes; leaving a field no longer saves automatically.
- Preserve invalid or conflicting hotkey drafts for correction while retaining the saved binding. Reset uses the existing collision checks, and text-entry suppression remains in place.
- Resolve a selected child control to its character hierarchy before Duplicate Teacher Demo Rig, including sibling geometry. Deduplicate controls from one character and reject selections spanning different characters.
- Match copied hierarchy nodes by parent/name/type instead of global traversal order. Preserve construction shapes, verify visible geometry before accepting an offset, prefer a suitable global control for complex rigs, and reject distorted copies. Track created UUIDs for failure and normal duplicate cleanup.
- Keep shortcut capture, saved bindings and Apply/Reset buttons reachable in the compact Scene Helpers Floating windows section.
- Add focused hotkey-editor and teacher-rig-root regression checks to the reliable change gate. Update the Rig Scale smoke assertion to check the completed full source comparison and retained compact snapshot identities.

## Version 0.3.12 - 2026-11-04

- Tween Machine now creates keys during slider changes as well as percentage-button clicks, independently of Maya Auto Key. Slider groove clicks choose the clicked percentage. Reusing the popup follows the current controls and frame, including frame zero.
- Key animated channels directly so a rejected preview setAttr cannot prevent key creation. Failed edits remain retryable.
- Preserve key order, count and values when Auto Snap moves dense fractional keys to whole frames. Report failed and partial retimes accurately.
- Preserve imported Timeline Notes identifiers so repeated imports update existing notes instead of duplicating them; report import failures accurately.
- Add regression checks for automatic keying, retained-popup targeting, absolute slider input, snap collisions, retime failures and note import identity.

## Version 0.3.11 - 2026-10-16

- Add frame progress and Cancel to Hand / Foot Hold Suggest Range. Cancellation preserves the previous range and suggestion and restores the original frame, including callback failures. Normal Maya frame evaluation remains enabled.
- Reuse the progress dialog across scans and guard against re-entry. Add four cancellation and completed-result regression tests.
- Verified in one fresh Maya 2026.2 session with the Magpie production rig: actual Suggest Range and Cancel clicks during a 10,000-frame scan, repeated cancellation, unchanged completed results and preserved selection/time. History restored original animation keys and a recovery checkpoint on a disposable saved scene. All 29 workflow modules loaded from the installed runtime; the fixed bottom bar and 37 icon buttons passed.
- This improves responsiveness and safe interruption. It does not promise faster evaluation of every rig or exhaustive crash-free operation.

## Version 0.3.10 - 2026-10-15

- Evaluate shared source key times once during Controls Retargeter baking, preserving authored output times and sampling all source values before target writes.
- Replace Hand / Foot Hold mirror lookup's whole-scene transform scan with exact opposite-name queries, retaining ambiguity and already-used-target checks.
- Verified on a second production rig, Magpie, in the same Maya 2026.2 process: 9,666 nodes, 214 joints, 14 skin clusters and 73,802 mesh vertices. Identical retarget output took 2.92 seconds instead of 4.99 seconds; normal scene evaluations fell from 20 to 11. Mirror lookup in the loaded scene took 0.00029 seconds instead of 0.209 seconds. These timings are scene-specific.
- Exercised all 26 pages and representative retarget, contact, picker, onion skin, parenting, pivot, IK/FK, notes, styling, video, pencil, skinning, rig building, mocap, root motion, smear and preference workflows. Rechecked Graph Editor close/reopen and actual bottom-bar collapse/expand controls.
- Added regression coverage for sparse retarget keys, source-before-target ordering, time restoration and mirror ambiguity. Package and installed-file parity passed. Live checks retained existing native UI; fresh startup, History restore and a full Magpie export are not claimed. Full-range contact suggestions remain costly because the rig requires normal scene evaluation.

## Version 0.3.9 - 2026-10-15

- Fix Floating Graph Editor close/reopen and hotkey toggle by preserving the native editor and floating host.
- Restrict Cycle Inf to intended curves, verify writes, preserve selections, and support one-step Undo. Display feedback for Cycle Inf, Euler Flip, and Refresh.
- Speed up Control Picker and Rig Scale analysis using scan-local query caches. Picker scans preserve selection.
- Verified on Amanda in the same Maya 2026.2 instance: 8,284 nodes, 827 joints, 52 skin clusters, and 1,205 identical picker records. Picker scan 2.79 to 1.98 seconds; profiled rig analysis 40.50 to 7.25 seconds. Fresh startup remains untested.

## Version 0.3.8 - 2026-10-15

- Made the bottom Toolkit Bar compact by default, with a persistent collapse control and optional History/Layers rows. Hidden layer controls stop polling the scene.
- Preserved retained UI during repeated launches and installer updates; a loaded session asks for a restart instead of hot-reloading Maya widgets.
- Added Control Rig Builder, Multi-Performer Mocap and Root Motion from the private development line, plus its accumulated Pencil, History and docking reliability fixes.
- Fixed a Retarget panel construction error and stopped History from changing Maya security preferences.
- Restricted the offline tutorial export to public reader-facing content.

- Simplified every tool page into task groups with secondary options behind disclosures. Added Quick Start task shortcuts, toolbar favourites and a More tools menu.
- Kept both toolbar package buttons connected to ZIP creation. An unnamed scene or a scene missing on disk now shows a Save Scene First popup before packaging starts.
- Added clear create/update actions, retarget scope, visual Picker default, Pencil drawing/layer groups, History snapshot management, and separated skinning tasks.
- Added Onion Skin preview switching, Channel Box selection pinning, optional Graph Editor Outliner, and central window shortcuts/opacity in Customization.
- Improved narrow panel layouts and added a shared UI module to both runtime and installer manifests.
- Carried forward the toolbar fixes: empty selection does nothing, layer-aware keyed-control lookup, safe static-curve cleanup, undo handling and honest tool-opening errors.
- Validation: 31 automated check groups; all 26 panels constructed in Maya 2026.2; live selection/undo/static-curve checks; 100 repeated toolbar launches; actual collapse/details clicks; installer callback with retained UI. These checks do not guarantee every rig or third-party plug-in combination.

## Version 0.3.7 - 2026-08-01

This release collects the work made since the previous public release, v0.3.5. It includes the work that was planned for the never-published v0.3.6, plus the final v0.3.7 Pencil and reference-video fixes. The list below explains what changed in simple terms.

### Animator's Pencil: drawing, editing, and layers

- A single click now makes a small dot. It no longer makes a random long line.
- Holding the mouse button and dragging draws continuously in real time. The last part of a stroke is kept even when the reference video or Maya briefly hitches.
- The Start Drawing button turns bright green while drawing is active, so it is easy to see which mode is on.
- Changing pencil size, opacity, or other settings safely re-arms the drawing tools instead of making drawing or marquee selection stop.
- Drawing and marquee selection now keep separate mouse contexts. Switching tools no longer leaves the old tool partly active.
- The Pencil view has a clear Active Drawing area, quick-start help, layer controls, layer opacity, visibility, locked-layer handling, renaming, and a saved camera-space position.
- Pencil marks stay attached to the camera they were drawn for. They no longer wander when the Maya perspective view changes.
- The eraser works while you drag, can erase more than the newest line, and finds marks on the selected layer and current frame.
- The eraser can remove the correct part of a stroke instead of only deleting the last complete mark. Whole-stroke erase still works when the selected text covers the whole stroke.
- Brush radius, eraser radius, hotkeys, RGB colour controls, swatches, menus, and shape buttons now use the same active settings.
- The shape library can make boxes, circles, arrows, and other simple marks with camera-correct corners.
- Marquee selection is drawn over the viewport, not off to the side. A full mark can be moved, resized, and rescaled.
- A marquee can also select only part of a mark. The selected part can be moved without deleting the rest of the drawing.
- The temporary yellow transform box is removed when the transform is finished, so it does not become a permanent mark.
- Marquee and shape boxes use the ordered camera corners. They no longer appear rotated or skewed just because the viewport is in perspective.
- Missed mouse-up callbacks and short input gaps are recovered, so a stroke does not end early.
- Tooltips, navigation fallback, action groups, and the tool picker make it easier to find and use the Pencil commands.
- Pencil layers keep their visibility, opacity, and frame data when you switch layers or cameras.
- One-frame drawings, onion-skin support, Camera Notes, saved views, undo, and redraw refreshes are kept in the same camera-space workflow.

### Reference video and camera workflow

- Reference videos can be attached as normal videos or lighter proxy clips. Short clips, MKV files, and audio settings are handled more safely.
- The reference viewer can fill the main view, show a smaller corner view, or float as a freeform window.
- The viewer has controls for size, start frame, opacity, audio, close/reopen, and saved-view names.
- Dragging the title bar changes the viewer from its old corner position to freeform mode. It can be moved to another monitor and made large there.
- The reference image plane is private to the reference viewer camera. It is not shown in the normal Perspective or other Maya viewports.
- Changing the main Maya camera no longer makes the viewer lose the selected layer's draw-over marks.
- Attaching a video can switch the active main viewport to the same Pencil View camera as the reference viewer, so you can draw over the large video view.
- Restore Previous Camera returns the main viewport to the user's earlier Perspective or other camera. The user's camera is never permanently replaced.
- Reference viewer image planes, draw-overs, and camera data are cleaned up safely when a viewer closes or a scene is reopened.
- Package Scene keeps reference paths portable when a scene is moved to another machine.

### Aminate window, shelf, and tutorial

- The product name is now Aminate everywhere. Old Maya Workflow Anim Tools wording was removed from the user-facing flow.
- The Aminate shelf button keeps the full mascot icon visible and uses a readable label while keeping the same launch action.
- The main Aminate window follows Maya's native workbench style. Search, Tool Picker, Jump To, and grouped tool sections make the large toolset easier to browse.
- The visual system uses Maya Graphite, Studio Contrast, and Toolkit Spectrum colours so the window stays clear without looking like a separate app.
- The fixed bottom Toolkit Bar and Game Mode controls keep their icons and labels aligned instead of clipping or drifting.
- Help, coach text, the footer, Donate, and followamir links are easier to reach without covering the tools.
- The layout responds to narrow and wide windows, including small 360-pixel widths and large monitor layouts.
- The offline tutorial now covers all 23 tools with picture-first steps, search, categories, FAQ answers, theme controls, and local media.
- tutorial.html is available at the project root for quick local opening. The tutorial is packaged as its own offline ZIP and is not placed inside the main Aminate installer ZIP.

### Animation and rig tools

- Rig Scale is simpler to use and bakes keys at the original key times, including fractional times. It does not add a key on every frame by default.
- The original-key-time rule is now the default for every Aminate baking system.
- Controls Retargeter keeps the first source pose exactly and transfers sparse key times without adding unwanted keys.
- The Control Picker updates its buttons from the current rig and gives clear feedback when a control is missing.
- Character Skinning offers Track A and Track B flows with safer selection and transfer steps.
- Dynamic Pivot uses the chosen frame range and keeps the current frame safe while it works.
- Dynamic Parenting and Universal IK/FK have clearer setup, cleanup, and current-frame behaviour.
- Surface Contact and Hand/Foot Hold include visible setup and bake feedback.
- Selected-animation FBX export exports only what the user selected and keeps the result reviewable.
- Smear Frames can create static and Unreal-friendly morph-style outputs without changing the original rig.
- Animation Layers controls, Retime Every N, Key Full Blocking Poses, and 1080p Playblast are easier to run from the same tool window.

### History, performance, and Maya safety

- Game Mode asks before enabling Auto History, so the user can choose whether Maya should record extra history.
- History Timeline can jump safely, show branches, group related actions, and restore a saved point without deleting the scene.
- Heavy rigs and saved-view panels do less work while idle, so the Aminate window opens and responds faster.
- Controller panels load only when needed. The Qt6Core dock path is guarded so a missing dock widget does not crash startup.
- Closing Aminate hides its UI and releases its own state. It does not purge Maya modules, delete workspaces, or remove the user's scene data.
- The right dock is created once, with a floating fallback when Maya cannot dock it normally. The bottom bar also cleans itself up when the window closes.
- Startup, update, installer, backup, and crash paths are more careful about unsaved scenes and the one existing Maya session.
- Install and update checks show which version is actually running, and they keep unrelated Maya tools untouched.

### Packaging and release

- Aminate now has a self-contained, versioned drag-and-drop installer for Maya, plus a legacy installer fallback.
- Dropping the same installer into the same Maya session again is safe and does not duplicate shelves, modules, or startup entries.
- The installer, manifest, source, and installed runtime report matching versions and file hashes.
- The main Aminate ZIP contains the Maya installer and tool files. The offline tutorial is a separate ZIP asset so it can be downloaded on its own.
- The public repository is now `AmirMDEV/aminate`, with the release package and tutorial asset clearly named.
- The Pencil and reference-video camera workflows are marked as beta testing features in the notes. The release version itself is stable and is not labelled beta.

## Version 0.3.5 - 2026-06-21

- Bumped Aminate package metadata, UI labels, README install copy, and release ZIP naming to `Version 0.3.5` / `v0.3.5`.
- Made release ZIP paths derive from the manifest tag so future package parity checks, completion matrix evidence, and build outputs follow the current release automatically.
- Added the runtime package parity unit test to the static release audit so the ZIP payload hash guard is checked as part of release readiness.
- Published the latest private Smear Frames, docking, Toolkit Bar, report-index, stale-evidence, release-audit, installed-runtime parity, and package ZIP parity work as the 0.3.5 public-facing update.
- Fixed same-session Maya drag-and-drop updates by adding a versioned installer file name, keeping the legacy installer as a fallback, copying installer files into the installed runtime, and evicting the drop-file import cache after each run.
- Added `AMINATE_RELEASE_PROCESS.md` and tightened parity checks so every future release blocks misplaced `manifest.json`, stale installer metadata, or a broken versioned drag-and-drop update package.

## Version 0.3.4 - 2026-05-08

- Added an Aminate report indexer that summarizes tracked verification reports by type, age, pass/fail status, dry-run state, crash-health fields, screenshot path coverage, stale status, and expected negative guard reports.
- Added CSV output to the Aminate report indexer so release and stability audits can filter report type, age, pass/fail state, stale status, crash-health fields, and screenshot coverage in spreadsheet tools.
- Tightened the Aminate report index screenshot audit so optional screenshot paths with matching `*_screenshot_saved: false` are tracked as configured-but-unsaved instead of false missing screenshot evidence.
- Added screenshot proof-state fields to the Aminate report index so audits distinguish saved claimed screenshots, configured-unsaved paths, legacy unqualified paths, and missing claimed screenshots.
- Added Maya vs MotionBuilder family classification and `--family` filtering to the Aminate report index so Maya release audits can exclude older MoBu smoke reports without deleting their history.
- Made the Aminate report index default to the Maya family while preserving `--family all` for mixed Maya/MotionBuilder history, with a static guard for family classification.
- Hardened the Aminate completion gate with evidence file age metadata plus an optional `--max-age-days` stale-proof guard and `--report` output override for non-destructive audit runs.
- Added a static Aminate release audit wrapper that compiles audit scripts, runs static guards, checks completion evidence freshness, refreshes a Maya-family release report index, and writes combined JSON/Markdown release-decision reports without launching Maya.
- Added a release-audit static regression test that guards stale-only release decisions, blocked failure states, and prevents static audit JSON outputs from indexing themselves as verification reports.
- Added expected dry-run guard classification to the Aminate report index and release audit so deliberate dry-run safety reports are separated from unexpected dry-run evidence.
- Added a read-only Aminate runtime package parity static test that detects release-package and installed-copy drift, then synced the installed Maya `Aminate` runtime back to the current release payload.
- Hardened Aminate JSON report loaders to accept UTF-8 BOM files, preventing Windows-written reports from being misclassified as invalid JSON.
- Added `--installed-root` to the static release audit so package parity can include the current installed Maya `Aminate` runtime when release or shelf-path confidence needs it.
- Made the runtime package parity check write a stable JSON artifact so release audits preserve package/install drift evidence without feeding it back into the `*report.json` index.
- Added optional legacy installed-runtime detection to the package parity guard so old `AmirAminate` folders can be warned on or release-blocked deliberately.
- Surfaced runtime package parity warning counts in the top-level static release audit so legacy runtime drift is visible without opening the parity artifact separately.
- Extended the runtime package parity guard to verify `Aminate_v0.3.4.zip` hashes against repo source files and the drag-and-drop installer, catching stale release ZIP payloads.
- Re-tested Smear Frames against the installed Aminate runtime, not just the repo modules. The verifier now supports `--module-root`, the suite forwards it, the installed Amanda GUI proof moves selected target vertices after Edit Target In Viewport, isolates the active morph/VAT target, confirms repo/package/installed runtime hash parity, and avoids parallel Maya GUI sessions after an Autodesk ADP crash event was caught when testing beside an open Maya session.
- Improved Smear Frames editability: selected mesh vertices now become the smear mask, generated smears store that vertex set, Edit Target In Viewport unlocks the editable target and selects those vertices for direct component editing, and VAT editing hides non-active target frames so only the active smeared frame is visible.
- Added a step-by-step Smear Frames Amanda rig test. It runs in a sacrificial Maya GUI session, duplicates Amanda's `body_geo` as the disposable animated source, then proves Static Mesh, Unreal Morph Target, Unreal Morph Sequence/VAT, viewport edit handoff, cleanup, and crash-health status step by step.
- Fixed a dock-width regression where Aminate could technically dock into Maya but collapse to a 160px strip, making the docked UI unusable while animating.
- Added screenshot-backed Aminate dock verification that fails if the docked main window is too narrow, not visible, not parented under Maya's workspace control, installs the old key filter, or cannot survive a real Amanda keying/scrub/idle loop.
- Restored Aminate's main window to dock by default, including the shelf command, drag-and-drop installer, installed Maya runtime copy, and release package.
- Disabled the global Aminate `S` key event filter by default so normal Maya animation keying stays owned by Maya while Aminate is open; the old filter is now opt-in with `AMINATE_ENABLE_APP_KEY_FILTER=1`.
- Reused an already docked Aminate workspace when reopening the tool instead of closing and rebuilding live Qt panels during an animation session.
- Hardened Animation Assistant's viewport badge manager against deleted Maya Qt widgets so stale resize/show/move events cannot crash or spam errors after panels close.
- Added a docked Amanda animation GUI verifier that opens Aminate docked, keys and scrubs a temporary control in the Amanda scene, confirms the temp node is cleaned up, waits idle, and checks Maya remains responsive.
- Tightened the bottom-docked Toolkit Bar layout so its history strip, animation-layer controls, shortcut icons, and Game Animation Mode button no longer overlap or overflow in Maya's bottom layout.
- Made the Toolkit Bar grip safe: it is enabled, uses a move cursor, and restores bottom docking without using Maya's crash-prone floating workspace path.
- Replaced the crash-prone custom Qt hover popup with native tooltip text plus 56px tooltip metadata, while keeping the Customization tab preview for icon size, opacity, and wording.
- Added Toolkit Bar tooltip preview controls to the Customization tab so icon size, opacity, and wording mode can be tuned live and verified with a preview screenshot.
- Changed Aminate startup to lazy-load tab contents only when a tab is opened, preventing heavy Amanda scenes from loading every embedded tool panel and background UI path at once.
- Expanded the Toolkit Bar verifier to save a bar-only screenshot and to fail on visible widget overflow, overlap, missing screenshots, floating workspace state, or a nonfunctional safe grip click.
- Restored default bottom docking for the standalone Toolkit Bar, including the Toolkit Bar tab restore button and shelf/launch verifier path, so it no longer needs `AMINATE_DOCK_TOOLKIT_BAR=1` to attach to Maya's bottom layout.
- Added a narrow Toolkit Bar bottom-dock verifier that checks the real Maya workspace control is visible, nonfloating, parented under `studentCoreTimelineButtonBarWindowWorkspaceControl`, and populated with toolbar buttons without taking over mouse or keyboard input.
- Verified Hand / Foot Hold's live Amanda GUI action path through the crash-health harness, covering Save New Hold, disable, enable, update, delete picked hold, delete all holds, cleanup, and no fresh Maya crash events.
- Hardened Contact Hold against Maya OpenCL/GPU-evaluator crashes by switching contact-hold network edits to serial evaluation and disabling GPU Override when available; the verifier now keeps volatile hold-row actions inside one bounded transaction and stores long temporary DAG paths.
- Verified Timeline Notes' live Amanda GUI action path through the crash-health harness, covering Add Note, Update Picked Note, current-frame note reading, tooltip HTML, Delete Picked Note, and cleanup without fresh Maya crash events.
- Verified Rotation Doctor's live Amanda GUI action path through the crash-health harness, covering Analyze Selected, Use Best Fix, Fix Flips, Flip Current Key, Clear List, and cleanup without fresh Maya crash events.
- Fixed Rotation Doctor's sorted report-tree selection mapping so GUI-selected rows apply fixes to the correct controller report instead of using sorted row numbers as unsorted report indices.
- Verified Video Reference's narrowed live Amanda GUI action path through the crash-health harness, covering PNG tracing-card creation, start-frame retiming, Follow Picked Object mode, follow-group constraints, and cleanup without fresh Maya crash events.
- Hardened the Video Reference action verifier against stale temporary DAG paths, Maya-cleared scratch PNG folders, and target-picker UI sync resetting the placement mode before the real Make Tracing Card button is clicked.
- Verified Smear Frames' live Amanda GUI action path through the crash-health harness, covering Static Mesh, Unreal Morph Target, Unreal Morph Sequence/VAT, Select Last Smear, Edit Target In Viewport, visibility keys, VAT manifest frames/targets, and cleanup without fresh Maya crash events.
- Hardened the Smear Frames action verifier against Maya returning `None` for already-parented duplicate meshes and stale temporary source paths between static/morph/VAT steps, while preserving GUI button-path proof for each output mode.
- Verified Dynamic Pivot / Universal IK-FK's live Amanda GUI action path through the crash-health harness, covering Create Pivot, Move Pivot, Turn From Pivot, Clear Pivot, Find From What You Picked, Save Switch, exact saved-profile Load, FK -> IK, IK -> FK, keyed switch frames, and cleanup without fresh Maya crash events.
- Hardened the Pivot/IK-FK action verifier against stale saved-switch profile selection by requiring exact combo selection, using the same profile-resolution path as the real switch buttons, and rebuilding the volatile temporary IK/FK verifier chain when Maya discards those scene nodes between bounded command-port steps.
- Expanded the broad Maya workflow smoke test so Dynamic Pivot proves repositioned-pivot rotation on parented controls, preventing the earlier false-origin pivot regression from returning.
- Verified Animation Styling's live Amanda GUI action path through the crash-health harness, covering Spider-Verse stepped tangents, hold-current keys, selected-key holds, overlap scan/clear, toggle cleanup, and helper cleanup without fresh Maya crash events.
- Fixed Surface Contact live GUI action proof so the embedded Amanda action harness now clicks Load Selected, Check Setup, Create/Update, Refresh, Key State, Turn Off, Turn On, Delete Selected, Delete All, and cleanup in a crash-health-wrapped sacrificial Maya session. Turn On/Off now keys the enabled channel when it is already animated, and the saved-contact table rebuild blocks selection signals to avoid stale Qt row state.
- Fixed Dynamic Parenting's `Snap To Parent` action so it snaps to the visible parent control instead of the hidden maintained-offset locator, then verified Add Object, Pick Parent, Snap, Switch, World, Delete Picked Switch, Delete All Switches, and cleanup through the real embedded Maya GUI action harness on Amanda without crash events.
- Hardened action GUI verifier transport by running command-port payloads in Maya's global namespace, parsing null-separated command-port JSON markers, binding scene paths safely in action verifier launch helpers, and evicting stale installed Aminate modules from sacrificial verifier sessions when they do not come from the repo under test.
- Hardened Hand / Foot Hold `Save New Hold` against exact duplicate rows for the same control, frame range, axes, and rotation setting; the crash-health harness now records the remaining sacrificial Maya `OpenCL.dll` crash after the create-hold step instead of counting the path as passing.
- Hardened Aminate's normal launch path against Maya GUI crashes by stopping routine `maya_*` module purges/reloads while Qt panels are live; full development reloads are now opt-in with `AMINATE_DEV_RELOAD_MODULES=1`.
- Hardened the shelf command, drag-and-drop installer launch, Amanda GUI verifier, and live GUI verifier scripts so they reuse loaded Aminate modules instead of invalidating Shiboken/Qt wrappers during normal use.
- Removed direct `shiboken.delete()` from duplicate Aminate workflow-widget cleanup and switched the Amanda GUI verifier to Maya's clean-start-plus-command-port scene-load pattern instead of `maya.exe -file`.
- Added a live Amanda GUI verifier for Animation Assistant pose balance that drives the embedded panel controls, proves Amanda foot contacts create a filled support polygon, verifies green balanced and red unbalanced feedback, and confirms helper cleanup.
- Hardened Hand / Foot Hold saved-row refresh and delete actions by clearing stale table selection and blocking table signals while rows are rebuilt, reducing crash risk after enabling, disabling, or deleting saved holds.
- Added a live Amanda GUI verifier for the Customization tab that drives the embedded panel, applies a timeline highlight color through the real Qt controls, verifies optionVar persistence and native display-color application, restores prior settings, and confirms Maya stays responsive afterward.
- Added a live Amanda GUI verifier for Video Reference's embedded UI state, covering placement-mode control enablement without media/image-plane actions while the media-action path remains marked unsafe after a post-run Maya crash.
- Added a live Amanda GUI verifier for Rotation Doctor's embedded UI state, covering the expected buttons, report columns, read-only detail preview, and initial status without triggering the unsafe analyze/fix button path.
- Added a live Amanda GUI verifier for Surface Contact's embedded UI state, covering contact controls, table columns, read-only report area, and initial status without creating live contact callbacks.
- Added a live Amanda GUI verifier for Smear Frames' embedded UI state, covering output modes, default offsets, strength, visibility keying, and action labels without generating meshes in the Amanda scene.
- Added a live Amanda GUI verifier for Dynamic Pivot and Universal IK/FK embedded UI state, covering pivot modes, IK/FK profile controls, default switch values, and read-only help without running pivot or switch actions.
- Added a live Amanda GUI verifier for Animation Styling's embedded UI state, covering the Spider-Verse button, hold controls, scan/clear actions, guide text, and initial status without mutating the Amanda scene.
- Added a live Amanda GUI verifier for Hand / Foot Hold's embedded UI state, covering embedding, labels, saved-hold table behavior, axis defaults, read-only fields, and initial status without running the known-unsafe hold action path.
- Added a live Amanda GUI verifier for Dynamic Parenting's embedded UI state, covering embedding, object/parent controls, target table behavior, offset defaults, advanced-section state, and history labels without running the known-unsafe action button flow.
- Added a live Amanda GUI verifier for Reference Manager's embedded UI state, covering package controls, safe defaults, table behavior, intro text, and real Amanda dependency scanning without opening dialogs or creating a package.
- Added a live Amanda GUI verifier for Timeline Notes' embedded UI state, covering labels, marking menu actions, notes/customize tabs, read-only current-frame notes, and customization controls without creating notes or touching file dialogs.
- Fixed Control Picker visual grouping so head/neck controls land in the visible `Head / Neck` group instead of the non-rendered `Head` group, and expanded the smoke test with a 5,000-control grouping performance guard.
- Added a GUI action health harness that refuses action-heavy verifier runs while another Maya GUI is open unless explicitly allowed, captures before/after Maya process state, validates verifier JSON reports, and fails on fresh Maya crash events; checked both the refusal and deliberate-allow dry-run paths with Amanda open.
- Hardened the shared Amanda all-tab command-port verifier so a written pass report is rechecked against live Maya process state, Autodesk crash reporter state, and fresh Windows Maya crash events before the run can count as passing.
- Split the shared Amanda all-tab command-port verifier into a bootstrap call, one bounded command-port call per tab, and a separate rig-summary call, with a static regression test that blocks `maya.exe -file` startup, broad `sys.modules` purges, and loss of health checks.
- Added a run-ready Dynamic Parenting action GUI verifier that loads Amanda, creates temporary verifier controls, drives the embedded Add Object / Pick Parent / Switch / Snap / World / Delete buttons through split command-port steps, and is intended to be run only in a clean sacrificial Maya session behind the GUI action health harness.
- Added a run-ready Hand / Foot Hold action GUI verifier that loads Amanda, creates temporary left/right foot verifier controls, drives the embedded Use Picked / Add Other Side / Check Setup / Save / Use Original Motion / Use Hold / Update / Delete actions through split command-port steps, and is intended to be run only in a clean sacrificial Maya session behind the GUI action health harness.
- Added a run-ready Surface Contact action GUI verifier that loads Amanda, creates temporary verifier controls and a mesh surface, drives the embedded Load Selected / Check Setup / Create Contact / Key State / Refresh / Turn On-Off / Delete actions through split command-port steps, and is intended to be run only in a clean sacrificial Maya session behind the GUI action health harness.
- Added a run-ready Animation Styling action GUI verifier that loads Amanda, creates temporary verifier controls, drives the embedded Spider-Verse / Hold Current Key / Hold Selected Existing Keys / Scan Overlaps / Clear Timeline Warnings / option toggles through split command-port steps, and is intended to be run only in a clean sacrificial Maya session behind the GUI action health harness.
- Added a run-ready Dynamic Pivot / Universal IK-FK action GUI verifier that loads Amanda, creates temporary verifier controls and a deterministic IK/FK test chain, drives the embedded Create Pivot / Move Pivot / Turn From Pivot / Clear Pivot / Find From What You Picked / Save Switch / Load / FK-to-IK / IK-to-FK actions through split command-port steps, and is intended to be run only in a clean sacrificial Maya session behind the GUI action health harness.
- Added a run-ready Smear Frames action GUI verifier that loads Amanda, creates temporary animated test geometry, drives Static Mesh / Unreal Morph Target / Unreal Morph Sequence creation plus Select Last Smear and Edit Target In Viewport through split command-port steps, and is intended to be run only in a clean sacrificial Maya session behind the GUI action health harness.
- Added a narrowed run-ready Video Reference action GUI verifier that loads Amanda, creates a tiny PNG reference, drives Use Selected Object / Make Tracing Card / Update Current Card / Follow Picked Object through split command-port steps, and avoids file dialogs, MP4 proxying, drawing-manager launch, and draw-tool activation until the gated media lane is proven safe behind the GUI action health harness.
- Added a sequential remaining-action verifier suite runner that wraps Dynamic Parenting, Hand / Foot Hold, Surface Contact, Animation Styling, Dynamic Pivot / Universal IK-FK, Smear Frames, and narrowed Video Reference through the crash-health harness one at a time, refuses to mix with an existing Maya GUI unless explicitly allowed, and cleans up only the Maya/CER processes each verifier started so the next case can run from a fresh GUI.
- Added a run-ready Rotation Doctor action GUI verifier that opens Amanda in a fresh sacrificial GUI session, creates temporary animated rotation controls after the embedded panel is open, drives Analyze Selected / Use Best Fix / Flip Current Key / Clear List through separate bounded command-port steps, and is intended to be run only behind the GUI action health harness.
- Added a run-ready Timeline Notes action GUI verifier that opens Amanda in a fresh sacrificial GUI session, drives Add Note / Update Picked Note / current-frame note reading / Delete Picked Note through separate bounded command-port steps, and avoids file dialogs, color dialogs, screenshots, and long embedded report-writing transactions.
- Expanded the sequential action verifier suite so Rotation Doctor and Timeline Notes can run after the original seven action verifiers when `--include-high-risk` is passed, while keeping the no-argument suite on the lower-risk default batch.
- Added `--wait-for-no-maya` to the action verifier suite so a full crash-gated batch can wait for the user's current Maya session to close before launching sacrificial GUI test sessions.
- Hardened action-suite wait mode so Autodesk crash reporter windows block verifier launch just like Maya itself, with a static regression test covering Maya/CER filtering and high-risk suite gating.
- Added a machine-checkable goal completion gate that maps the Aminate audit objective to required GUI, real-rig, performance, hotkey, history, retargeting, and crash-health action evidence, and fails until the remaining real action verifier reports are non-dry-run passes.
- Added a one-command PowerShell audit wrapper that waits for Maya/CER to close, runs the default seven action verifiers first, then runs the higher-risk Rotation Doctor and Timeline Notes action checks before rerunning the completion gate.
- Fixed Control Picker visual body-map grouping so Body hand and finger controls use the same `Left Hand / Fingers` and `Right Hand / Fingers` groups as the list view.
- Hardened Control Picker visual-map rebuilds and selection syncing against stale Qt button wrappers after repeated Aminate reloads in the same Maya GUI session.
- Added a focused Control Picker grouping smoke test for hand, finger, arm, leg, and spine visual placement.
- Hardened Tween Machine, Floating Channel Box, and Floating Graph Editor hotkey reassignment so duplicate helper hotkeys and unrecognized key names are rejected with clear status messages.
- Expanded the feature-contract smoke to cover friendly typed hotkey variants, manager reassignment updates, and hotkey conflict rejection.
- Added a live Amanda GUI verifier for Scene Text Notes that drives the Scene Helpers panel without mouse or keyboard input, selects the Resize In Viewport wrap box, scales it in Maya, and proves wrapping updates from 2 lines to 5 lines.
- Added a live Amanda GUI verifier for helper hotkeys that uses synthetic Qt events inside Maya to prove Tween Machine, Floating Channel Box, and Floating Graph Editor toggles work without physical keyboard input, including an installed-package parity run.
- Refreshed the completion matrix evidence notes for hotkeys, Scene Text Notes, Magpie retargeting, Control Picker grouping, and History Timeline restore so the audit output points at the current live GUI reports.
- Added a goal-completion audit that separates real Maya GUI evidence from standalone/synthetic smoke coverage and records the remaining weaker areas before the whole Aminate audit can be called complete.
- Added a live GUI verifier for Animators Pencil and Onion Skin on the Magpie real-rig scene, driving the embedded Aminate panels through Qt without physical mouse or keyboard input.
- Verified Animators Pencil GUI buttons for layer creation, stamp tools, drag-draw context, marquee context, viewport move/rotate/scale gizmo handoff, translucent marks, copy/paste, erase, and ghost build/clear.
- Verified Onion Skin GUI buttons on real visible character meshes for attach, refresh, fast silhouette image planes, 3D ghost mesh cache, and clear/detach; the report records refresh timing so slow heavy-rig onion paths stay visible.
- Added Magpie real-rig GUI verification for Controls Retargeter: Maya now starts cleanly first, opens the heavy retarget scene through the background command port, clicks the embedded Qt Retargeter buttons, auto-maps animated `Magpie_Run` controls to the unanimated target rig, and proves direct-value baking after forcing the target off-source.
- Added live History Timeline GUI restore verification on the Magpie rig for Save Step, the main Jump to Selected Snapshot button, marker/direct restore, and security-popup suppression with no physical mouse or keyboard input.
- Fixed the Magpie GUI verifier launch path to avoid opening the heavy scene from Maya's command-line `-file` startup path, which could crash Maya before Aminate had stabilized; verifiers now open Maya first and load the rig from the running GUI session with `prompt=False`.
- Added a background-command-port Amanda GUI verifier that opens the Amanda V3 test copy in a real Maya GUI session, launches Aminate, switches every tab without mouse or keyboard takeover, and records rig plus tab health.
- Added an Amanda GUI functional verifier for Control Picker scanning, exact skin transfer, Character Skinning analysis, Rig Scale analysis, and pose-balance contact candidate detection against the real Amanda rig.
- Changed Character Skinning so Amanda-style blendShape/FFD history becomes a yellow baked-history warning instead of a hard red blocker, matching the Rig Scale export behavior for production character meshes.
- Restored strict bottom docking for the standalone Toolkit Bar so Maya must attach it to the bottom layout instead of silently leaving it floating.
- Replaced the Aminate shelf/app button icon with the selected calmer animation-pet mascot option and archived the full option sheet, crops, previous icon, and style guide under `branding/`.
- Changed normal Toolkit Bar opens to floating/non-docked by default and gated bottom docking behind `AMINATE_DOCK_TOOLKIT_BAR=1` to avoid Maya crashes from the bottom workspace-control path.
- Made the startup crash-recovery hook opt-in for drag-and-drop installs so installing Aminate does not reintroduce the Maya startup crash path.
- Changed Aminate shelf and drag-drop launch to open as a normal floating window first, avoiding the Maya dock path that can crash during script startup.
- Made Toolkit Bar auto-open opt-in during Aminate launch so opening the main script cannot crash Maya while it is still stabilizing; live dock verifiers enable the opt-in explicitly.
- Removed the Aminate shelf icon overlay text and transparentized the icon frame so the mascot shows without the AMN label or white border in Maya.
- Restored the Toolkit Bar dock request so Maya creates it as a bottom-docked control instead of first making it floating.
- Reworked the Toolkit Bar icon set in the calmer Aminate app-icon style and increased displayed toolbar icon sizes so buttons are easier to see in Maya.
- Added a Scene Helpers checkbox that decides whether hiding Aminate keeps the docked Toolkit Bar and floating helper popups visible; by default Aminate now hides those extras with the main UI.
- Added generated matching Toolkit Bar icons for nudge left, nudge right, insert inbetween, Tween Machine, cut key, reset pose, bake on twos, select animated, clean static curves, and package zip.
- Added a one-click Toolkit Bar mesh button with a generated icon that combines selected mesh objects, freezes the combined transform, selects the result, and enters Edit Pivot mode.
- Added Timeline Notes range overlays on Maya's time slider so note sections stay visibly colored even when Maya's native bookmark drawing changes.
- Replaced the native timeline note hover with an Aminate-styled translucent bubble that fades in and shows the full formatted note, title, and frame range.
- Added a Timeline Notes `Customize` tab for overlay visibility, range bar height, hover bubble opacity, and default note color.
- Expanded Timeline Notes standalone and live verification coverage for overlay geometry, persisted customization settings, and the new customization controls.
- Improved Character Skinning exact-copy mapping so multiple source meshes can map to matching target meshes by readable names instead of relying only on order.
- Added Controls Retargeter regression coverage proving Auto Map By Name preserves left-to-left and spine-to-spine matches and bakes absolute source values when Maya is parked on an offset frame.
- Added focused Animation Assistant pose-balance smoke coverage for balanced contact triangles, unbalanced COG positions, two-contact support lines, helper drawing, and cleanup.
- Added an Aminate Customization tab for persisted timeline highlight, keyframe emphasis, Timeline Notes, and Graph Editor tangent/curve colors, with safe fallback when Maya does not expose native color slots in the current session.
- Added a first Smear Frames tab that creates clean, keyed, Unreal-friendly static smear meshes from a selected animated mesh without keeping rig or deformer history.
- Added an Unreal morph-target output mode for Smear Frames, including keyed blendShape weight handoff around the active smear frame for FBX-style engine workflows.
- Added a one-button Animation Styling Spider-Verse preset that turns on twos, stepped curves, auto-hold, and applies a current-key hold when a keyed control is selected.
- Fixed Timeline Notes live verification so the combined Aminate UI reload path keeps the verifier's highlighted-range hook, allowing the GUI overlay/customization proof to run reliably through the Maya bridge.
- Improved Animators Pencil selected-mark editing with direct Maya viewport move, rotate, and scale gizmo handoff plus smoke coverage for selected-mark deletion.
- Added a Smear Frames Unreal morph-sequence output mode that bakes adjacent smear frames into keyed morph targets with a JSON manifest on the output mesh.
- Added Smear Frames viewport edit handoff so generated morph targets and morph-sequence targets can be unhidden, selected, and adjusted directly with Maya manipulators.
- Added Animators Pencil translucent review toggling plus panel-scoped default shortcuts for draw, marquee select, erase, and translucency, with installed UI smoke coverage for text-field-safe hotkeys.
- Added `aminate_completion_matrix.py`, `maya_aminate_customization_smoke_test.py`, and `maya_smear_frames_smoke_test.py` so the long-form audit now has an explicit pass/partial/missing gate instead of relying on scattered smoke output.
- Hardened Rig Scale against production rig layouts with separated mesh and skeleton roots, multiple mesh shapes per transform, and Maya API skin-weight failures by adding a `skinPercent` fallback and real-rig smoke coverage for Magpie.
- Hardened Rig Scale export copies for Amanda-style stacked deformers by baking evaluated mesh history, copying transform-nested influence joints, and writing exact skin weights without Maya normalization.
- Updated the real-rig audit matrix so Rig Scale now proves analyze, export-copy creation, verification, and cleanup rather than only checking setup.

## Version 0.3.3 - 2026-05-08

- Added a viewport-resizable Scene Text Notes wrap box: each scene note now gets a selectable rectangle control, and scaling that control updates the note wrapping width and height without typing Box W / Box H values.
- Changed Controls Retargeter direct bake to copy source channel values by default, kept `Keep Target Offset` as an explicit opt-in, and added regression coverage for foot-control offsets on later timeline frames.
- Improved Controls Retargeter Auto Map By Name so left controls prefer left controls, right controls prefer right controls, and center controls pair by core name before mirrored fallback matching.
- Clarified Character Skinning exact-copy labels and status messages for one-source-to-many-targets and many-source-to-many-targets workflows.
- Improved Control Picker grouping so hand and finger controls sort under Body as left/right hand-finger subgroups instead of being split away from the main body hierarchy.
- Hardened History Timeline snapshot save/restore against trusted-rig Maya Safe Mode / Trust Center prompts by suppressing scene file prompts before history file operations.
- Added `aminate_feature_contract_smoke.py` for fast module/API/hotkey/control-picker contract checks and `aminate_known_rig_preflight.py` for locating, opening, renderer-switching, and saving sanitized Amanda/Magpie test-rig copies.
- Made live UI and drag-drop installer smoke harnesses use normal Python for the Windows broker when launched from `mayapy`, and blocked foreground bridge bootstrap unless `AMINATE_ALLOW_FOREGROUND_BOOTSTRAP=1` is set.
- Added MP4 and GIF tutorial media for Foot Hold, Auto Package In Zip, Auto Selection Sets, Game Animation Mode, Render Environment, and Dynamic Parent, and upgraded the local docs renderer to show multiple tutorial media items per tool.
- Added Alex Lee to Aminate Special Thanks for the Tween Machine idea.
- Added the new Tween Machine, Character Skinning frozen-transform, and Scene Helpers feedback-text GIF tutorials to the bundled local documentation page.
- Optimized heavy-rig performance paths: Tween Machine preview now batches transform-channel writes, animated-control discovery uses one scene connection query instead of one query per animation curve, Auto Snap avoids constant idle polling when Maya exposes a time-unit event, texture reload folder indexing is capped, and tutorial auto-recording no longer rebuilds a full dependency-node scene index on every poll.
- Expanded `maya_aminate_heavy_rig_perf_smoke.py` into an eight-module performance smoke covering Timing Tools, Contact Hold, Surface Contact, Rotation Doctor, Rig Scale Export, Skin Transfer, Skinning Cleanup, and Timeline Notes with configurable synthetic control counts.

## Version 0.3.2 - 2026-05-03

- Made the Tween Machine popup smaller by default and resizable so it fits smaller classroom screens while still showing the live percentage readout.
- Restyled Tween Machine to match Aminate's dark floating Channel Box / Graph Editor chrome, changed the default Tween hotkey to the single-key Backquote shortcut with old `Ctrl+Alt+T` defaults migrating automatically, and added a dedicated low-impact Tween Machine Maya smoke.
- Added a local Animbot-style Aminate tutorial page with searchable tool sections, a button index, existing screenshot media, an Onion Skin GIF example, and an `Open Tutorials` button in Quick Start; release packaging and the drag-and-drop installer now copy the `docs` directory beside the installed Maya scripts.
- Changed Tween Machine into a cursor-side translucent inbetween bar with `0%` and `100%` endpoints, clickable blue tick marks, live slider preview, release-only key writing, a default single-key Backquote hotkey, customizable opacity, and cached tween data so slider drags do not rescan animation curves or spam key writes on heavy rigs.
- Added a heavy-rig Aminate performance smoke with 600 controls and 3,600 keyed channels to keep Tween Machine preview, release keying, selected Toolkit Bar actions, and no-selection animated-control lookup within fast budgets.
- Fixed Controls Retargeter Maintain Offset baking so each target keeps its starting offset from the source at the source control's first keyed frame, preventing foot controls from baking with the wrong offset when Maya is parked later in the shot.
- Added a Special Thanks section at the bottom of the Aminate Quick Start tab crediting student testing and feature ideas for Controls Retargeter, Character Skinning, frozen character skinning, and Dynamic Parenting.
- Redesigned `Controls Retargeter (Face and Body)` into clear source-to-target control pair rows with pick-from-selection buttons, automatic blank-row creation, ignored empty rows, faster name-based Auto Map, and Reduce Keys that keeps the exact source keyframes.
- Split Aminate's custom tab navigation arrows so `<<` sits on the left side of the top tab bar and `>>` sits on the right side.
- Simplified Character Skinning transform cleanup into one primary button: `Replace Mesh With Frozen Transform Mesh`, which builds the verified frozen mesh, replaces the selected skinned mesh, preserves weights/materials/UVs/normals, and keeps the old mesh hidden as a backup.
- Renamed `Character Freeze` to `Character Skinning` in the Aminate UI and added a super-simple exact skin transfer workflow in that same tab: select the skinned source mesh, select the matching target mesh, then click `Copy Selected Pair Now`.
- Added green/red readiness badges to Character Skinning exact skin transfer so source skinning and target topology are checked before copying, and hardened Aminate relaunch/install so stale docked UI closes before the latest modules reload.
- Fixed the Aminate top tab bar so tab labels keep readable widths instead of collapsing into single-letter tabs, removed the tiny native Qt overflow triangles, and kept only the custom `<<` and `>>` navigation buttons.
- Added a dedicated all-tabs Aminate resize smoke that can test either the repo copy or the installed Maya scripts copy, and verified all 21 tabs expose vertical and horizontal scroll ranges when squashed to `220x180`.
- Made Aminate tab scrollbars visibly thick enough to use with a normal mouse, and hardened dockable child panels so automated standalone resize tests use plain dialogs when no Maya main window exists.
- Removed Qt's built-in tab overflow buttons beside the Aminate tab arrows, made the custom tab arrows larger and highlighted, and added smoke coverage for the custom-only tab navigation state.
- Made the main Aminate window scale down for smaller monitors, reduced the startup minimum size to `160x120`, enabled horizontal scrollbars on every tab, loosened shell layout constraints, and clamped startup window size to the active screen.
- Fixed `Aminate_v0.3.1.zip` release packaging so `manifest.json` exists at the package root and inside the payload folder, and fixed the drag-and-drop installer manifest copy path used during Maya install.
- Renamed generated Aminate release packaging from `student_package` to `release_package`, renamed release build scripts, and changed the packaged Maya drag-and-drop installer name to `Aminate drag and drop this onto Maya viewport.py` for clearer public/private release installs.
- Added a Rotation Doctor `Flip Current Key` button, Floating Graph Editor `Euler Flip` button, and public command for Blender-style Euler key flipping, correcting selected Graph Editor rotation keys or current-frame keyed controls to the nearest safe equivalent value.
- Added a Scene Helpers `Disable Maya Security Popups` button for trusted classroom rigs that trigger repeated Maya Safe Mode / Trust Center dialogs during open, save, or History Timeline restore.
- Added an Auto History warning popup explaining that rigs like Amanda can break automatic snapshot save and restore when Maya security popups interrupt file operations.

## Version 0.3.1 - 2026-04-24

- Added a `Character Freeze` tab for skinned character meshes such as RapidRig output, creating a checked frozen copy with translate and rotate reset to `0,0,0` and scale reset to `1,1,1` while preserving skin influences, vertex weights, materials, UVs, hard or soft edges, and normals before optional replacement.
- Fixed Character Freeze analysis for RapidRig-style meshes such as `low` when Maya has no hidden original mesh shape, downgrading that case from a red blocker to a yellow visible-mesh fallback path.
- Added an `Animation Assistant` tab with a pose-balance tool that lets you pick a floor plane, center of gravity control, and contact points, then shows balanced or unbalanced viewport badges plus support line or polygon drawing in the scene.
- Tightened the pose-balance viewport badge so it overlays the live viewport instead of reserving panel space, and switched balance refresh to a faster coalesced transform-watch path.
- Fixed pose-balance badge duplication by purging stale viewport badge widgets and comparing stable Qt object identities instead of transient Python wrapper identities.
- Added explicit left and right tab navigation buttons on the Aminate tab bar so users can move across tabs without relying on a mouse wheel.
- Added `Aminate Mobu`, a MotionBuilder sibling tool with a live tool window, Scene Cleaner buttons, best-namespace skeleton auto-mapping, characterization through fingers and extra spine links, and popup warnings for unlocked definitions plus wrong control-rig keying mode.
- Added MotionBuilder live smoke coverage for Aminate Mobu that loads the Mia tutorial scene, creates disposable cameras and markers, proves Scene Cleaner behavior, proves Mia characterization and control-rig creation, and records warning-path evidence.
- Added a MotionBuilder student-package builder and launcher for Aminate Mobu so the runtime can be zipped and run from MotionBuilder Python tools outside the repo.
- Added `aminate_mobu_history.py`, a MotionBuilder full-scene History Timeline companion with sidecar snapshot files, restore-to-original-scene flow, branching after historical restores, milestones, cap cleanup, and Auto History based on MotionBuilder scene digests.
- Added `aminate_mobu_history_live_smoke.py` and a writable Mia history test lane that prove save, restore, branch creation, and Auto History in live MotionBuilder without mouse or keyboard input.
- Extended the Aminate Mobu student package so the MotionBuilder History Timeline runtime ships in the zip and is reachable from the main Aminate Mobu tool window.
- Changed Aminate Mobu to open through a Maya-styled PySide shell when PySide is available in MotionBuilder, reusing the same dark Aminate chrome, intro-card treatment, footer branding, and Donate button language as the Maya tool.
- Tightened MotionBuilder History Timeline styling to better match the Maya source UI by giving the strip fixed-size parity, moving title and intro chrome into shared stylesheet selectors, and switching status feedback onto declarative Aminate state styles.
- Changed Scene Cleaner so default-named markers with transform animation are preserved as prop markers, renamed with a user-chosen base such as `Gun_1`, and only non-animated junk default markers are deleted.
- Changed Aminate Mobu main Qt launch so repeated imports or launches reuse one `aminateMobuWindow` and close duplicate copies instead of stacking extra panels.
- Added a theme toggle in Aminate Mobu that switches the whole MotionBuilder Qt chrome between native styling and a darker modernized native look, while keeping one panel and verifying the main window with live screenshots.
- Added a `Set all curves to stepped curves` Spider-Verse styling option so held-key animation can force scene curves to stepped tangents and jump cleanly from pose to pose.
- Changed Floating Graph Editor back to `Ctrl+Semicolon` and moved graph hotkey handling onto the same raw app-wide tap path as the Floating Channel Box, so tapping the hotkey opens and closes the graph editor reliably from the viewport.
- Improved Floating Channel Box numeric dragging so spinbox edits are queued and flushed at a capped rate instead of writing Maya attributes, undo chunks, and status messages on every tiny value change.
- Changed keyframe warning toasts into a queued viewport notification system, so the Auto-Key warning appears first and the non-30/60 fps game-animation reminder follows after it once per session instead of merging into one popup.
- Fixed Floating Graph Editor hotkey toggle so pressing the graph shortcut again while the graph is open now closes the docked or floating graph editor cleanly instead of leaving stale Qt graph windows behind.
- Changed Floating Graph Editor to use one dockable Maya workspace control, so the same graph window can float or dock without spawning duplicate copies.
- Changed Floating Graph Editor default hotkey from `Ctrl+Semicolon` to `Ctrl+Backslash`, since live Maya still reserves the semicolon and quote cluster for bookmark and gamma shortcuts; old default installs now auto-migrate to the new free nearby key.
- Fixed Scene Helpers text note Auto Wrap so each wrapped line keeps its own text-curve layout and stacked line spacing, instead of collapsing characters and overprinting multiple lines on top of each other.
- Changed Floating Graph Editor outliner startup so it opens in DAG-only mode by default, hiding dependency-node clutter unless the user changes the native outliner filter.
- Changed Floating Graph Editor default hotkey from `Ctrl+Alt+G` to `Apostrophe`, keeping it close to the `#` Floating Channel Box key on UK keyboards and migrating old default installs automatically.
- Changed Game Animation Mode buttons so the on state turns fully blue and gets a soft blue glow in both the Toolkit Bar and Scene Helpers, including synced state updates.
- Added a proprietary source-available license for Aminate that allows unmodified private, educational, internal, commercial, and redistributed use with attribution, while prohibiting modification, derivative works, rebranding, forks, and claims of ownership.
- Fixed Floating Channel Box behavior so it no longer stays above every Windows app, no longer draws the blue outline, can be dragged more reliably, and keeps editing the cached Maya selection even after popup focus changes.
- Added a bottom-center Auto-Key warning toast that appears for four seconds when keyframes are created while Maya Auto Key is off, then slides/fades behind the bottom UI.
- Stored Scene Helpers Teacher Demo plain-English edit logs inside the Maya scene as normal text curves plus string metadata, so students can read the notes even without Aminate installed.
- Fixed the Floating Graph Editor shell so the embedded Outliner and native Graph Editor fill the whole floating panel, use Maya pane split percentages correctly, and resize with the window instead of staying cramped at the top.
- Added a compact `Cycle Inf` button to the Floating Graph Editor header that sets selected or visible curves to pre/post cycle infinity and turns on infinity display in the Graph Editor view.
- Widened the Floating Graph Editor default window and made the Outliner/Graph split resize proportionally so both sides stay usable instead of cramped.
- Added a native Outliner to the left side of the Floating Graph Editor, using a resizable split panel so graph curves and scene hierarchy can stay visible together.
- Flattened Floating Graph Editor buttons so the panel reads as a clean overlay rather than Maya's default raised button style.
- Added Scene Helpers text note Auto Wrap controls with width and height box fields so long feedback notes wrap into multiple text-curve lines and scale down to fit the requested space.
- Added a Toolkit Bar `Tween` button that opens a styled Tween Machine slider near Maya's time slider and keys selected controls as a percentage between the previous and next keys.
- Moved the embedded Toolkit Bar out of Scene Helpers and into the Toolkit Bar tab, using the same full icon set as the docked timeline bar with synced Game Animation Mode and Animation Layer state.
- Replaced the Game Animation Mode glyph with an image-generated blue game-animation figure icon and white Game Animation Mode button styling in the Toolkit Bar and Scene Helpers.
- Fixed Floating Channel Box and Floating Graph Editor access so popups open near the cursor, clamp back onto the active screen, the channel box can be dragged by its header, `#` hotkey matching works on shifted keyboard layouts, and the graph editor resets to a stable size when opened.
- Added Scene Helpers Teacher Demo Edit Log so duplicated teacher-preview rigs show student-readable bullet points for changed transforms and custom attributes, with undone edits disappearing when values return to the duplicate baseline.
- Added `Animation Styling` tab for Spider-Verse-style held keys with configurable hold length, automatic duplicate-key creation, manual hold application, and red timeline overlap warnings.
- Added a dedicated Scene Helpers Game Animation Mode area with per-action checkboxes for 30 fps, realtime playback, Time Slider update view All, autosave, viewport activation, texture reload, and weighted tangent conversion.
- Changed Game Animation Mode so it converts existing animation curves and future tangent defaults to weighted tangents when the Weighted Tangents option is enabled.
- Added Floating Graph Editor to Scene Helpers: toggle a semi-transparent native Maya Graph Editor clone with a customizable hotkey and opacity.
- Changed Floating Channel Box default hotkey to `#` and added customizable opacity.

## Version 0.3 BETA - 2026-04-20

- Fixed Scene Helpers Teacher Demo rig duplication so duplicated constraints and skinClusters are copied with the rig, skinned mesh transforms avoid double-offset inheritance, and duplicated controls drive the duplicated skeleton and mesh with matching animation.
- Fixed Scene Helpers text note placement so new notes and moved notes spawn directly on the selected control pivot, text curves stay locally attached to the note, and the live pointer spline starts at the note instead of a distant world-space text root.
- Hardened Aminate launch and startup so shelf, drag-and-drop installer, and Maya startup always purge stale Aminate modules, put the installed `Aminate` runtime first, and open one latest docked window only.
- Changed Scene Helpers text notes so default size is `15`, the size spin box resizes the selected note live, exact numeric size entry is supported, and pointer lines use constrained curve endpoints that keep following animated anchor controls.
- Added Scene Helpers text note sizing with a larger default note size, stored per-note size metadata, and an `Apply Style` control that updates both color and size for selected notes.
- Fixed Scene Helpers text notes so all generated text-curve shapes are parented under the note, forced visible for viewport use, and organized under one shared `aminateSceneTextNotes_GRP` outliner group.
- Fixed Scene Helpers teacher demo duplication so duplicate rigs preserve control override colors, hidden skeleton/display-layer visibility, and mesh material assignments more faithfully while removing copied nodes from original display layers to avoid stray bone/helper clutter.
- Added Scene Helpers `Delete Teacher Demo` cleanup so all Aminate teacher-demo duplicate groups and helper display layers can be removed from the UI.
- Hardened Aminate relaunch cleanup so opening the docked tool repeatedly leaves one latest visible Aminate window instead of stale duplicate widgets.
- Added Scene Helpers text notes for student feedback: create scene-native text curve notes, list existing notes, key visibility on/off, recolor notes, move them beside selected controls, draw a pointer line to the selected body part, and delete notes from the UI.
- Renamed the user-facing `Student Core` tab, panel title, and help copy to `Toolkit Bar` so the UI uses the same name as the docked timeline bar.
- Added a Scene Helpers `Duplicate Rig For Teacher Demo` button that duplicates the selected rig root into an isolated renamed copy, preserves keyed control and joint animation, moves the copy with a clean offset group, and puts it in its own display layer for student demonstration edits.
- Added a real Auto History on/off toggle in the Toolkit Bar and History Timeline tab. Auto History now defaults off for performance, stops the background watcher completely when disabled, and still allows manual Save Step and Save Milestone snapshots.
- Fixed History Timeline camera navigation hiccups so viewport/default camera moves are ignored by auto snapshots, undo names are normalized, common tumble/dolly/track/view actions are skipped before expensive scene scans, and keyed camera animation is still captured through animation curves.
- Hardened History Timeline for large snapshot counts so UI refreshes cap visible rows, toolbar markers stay bounded, storage totals use manifest data instead of statting every snapshot file, queued UI refreshes are coalesced, stale timer objects are deleted, and risky one-shot snapshot helpers reuse a controller.
- Added stronger Aminate performance guards so History Timeline keeps only one auto-snapshot timer, uses a slower idle polling interval, and Surface Contact only installs live callbacks when enabled contact records exist.
- Added Aminate scriptJob cleanup for repeated live reloads so duplicate History Timeline scene-change jobs, Auto Snap idle jobs, and Surface Contact idle jobs do not stack up and slow Maya down.
- Fixed History Timeline restore cleanup so it refreshes Maya Outliner panels without switching them into dependency-node mode, preventing rig utility nodes and animation curves from cluttering the Outliner.
- Fixed History Timeline scene switching so opening or saving a different Maya file refreshes the History UI and shows only that file's own sidecar snapshots.
- Changed the History Timeline `History active` status pill to use square rectangular corners in the Toolkit Bar.
- Changed the History Timeline `H+` activation button to use square rectangular corners in the Toolkit Bar.
- Improved History Timeline editing so toolbar squares and snapshot rows stay synced, selected snapshots can be renamed, recolored through a color picker, and marked or unmarked as milestones after creation.
- Added a compact History Timeline status pill to the Toolkit Bar so unsaved scenes clearly show `Save scene required`, and snapshot save/restore now force Maya file prompts off before full-scene snapshot file operations to reduce save/load dialog flashes.
- Tightened History Timeline auto snapshot triggers so object creation, keyframe creation/deletion, constraint creation, constraint keying, Auto Key output, and any `animCurve*` attribute are captured while timeline scrubbing stays ignored, with clearer save-the-scene-first messaging.
- Fixed History Timeline storage so snapshots always resolve to the history folder beside the real Maya scene file, even when a snapshot scene is opened directly, and fallback snapshot saving no longer overwrites the original scene file.
- Changed History Timeline auto snapshots so labels are brief action summaries, notes describe affected objects and changed nodes, marker/table tooltips show the full label and note, and snapshot table columns can be resized.
- Fixed History Timeline restore settling so selecting an animated object after jumping back to a snapshot does not create a new branch or auto snapshot while Maya finishes refreshing keyframe data.
- Fixed Aminate dock focus so pressing `S` in the tool panel no longer switches picker/tab UI instead of setting a Maya keyframe.
- Changed History Timeline auto snapshotting so rapid key deletes, transform drags, and auto-key edits are batched into one snapshot after a quiet window, and no snapshot is made when the scene summary did not materially change.
- Restyled the combined Aminate window with a shared History Timeline-inspired dark theme for tab pages, tab headers, intro cards, forms, tables, status, and scrollbars.
- Fixed History Timeline auto snapshots so snapshot file/meta writes are globally ignored for a short baseline reset window, preventing one scrub or snapshot action from chaining into multiple snapshots.
- Changed the Toolkit Bar animation-layer color action so it auto-assigns the next palette color in the background instead of opening a color picker dialog.
- Fixed History Timeline auto snapshot detection so timeline scrubbing updates the baseline without creating new snapshots.
- Fixed History Timeline branch restores so future snapshots stay visible, branches only fork when editing an older snapshot inside the same branch, and automatic snapshots avoid interrupting Maya input with save/status prompts.
- Fixed History Timeline sync so manual Save Step creates one snapshot, the Toolkit Bar history squares refresh with the full tab, and Delete All clears every square.
- Added History Timeline transform and material custom auto-save triggers, branch renaming, branched-from display, and total history folder size display.
- Added custom History Timeline auto-save rules, with the default full snapshot mode still on and optional tick boxes for keyframes, constraints, nodes, animation layers, parenting, and references.
- Added visible History Timeline branching so working from an older snapshot creates a new colored branch, and the UI can filter or switch between branches.
- Fixed History Timeline restore so jumping to a snapshot no longer creates a new snapshot or reshuffles the visible history, and added Delete All plus a per-scene snapshot cap.
- Changed the Toolkit Bar History Timeline strip so it sits above the animation-layer bar, stays tiny, and starts default after-action snapshot capture.
- Added `History Timeline` with full-scene sidecar snapshots, a hidden scene metadata node, restore-safe milestone rows, changed-node metadata, and a compact Toolkit Bar history strip.
- Changed the Toolkit Bar to use a compact side drag-grip icon instead of a visible named title strip.
- Added a one-click Toolkit Bar `Zip` folder button that saves the current scene, packages references plus external files, creates a zip, and opens the package folder.
- Changed the Toolkit Bar animation-layer menu to use Maya's real `BaseAnimation` layer with a friendly `Base Animation` label instead of a fake duplicate base row.
- Made Reference Manager packaging safer by copying the saved scene into the package instead of renaming, saving, and reopening the live Maya scene during zip creation.
- Made Reference Manager packaging copy-only by default so the open Maya scene and saved scene file are not changed unless the user explicitly ticks `Save current scene first`.
- Expanded the Toolkit Bar animation-layer strip so it spans the bar and can create, delete, switch, rename, color, mute, solo, lock, weight, add selected controls, and remove selected controls from animation layers.
- Improved Reference Manager dependency labels so missing file rows show clearer types such as `Material Texture`, `Image Plane`, `Audio`, `Alembic Cache`, and `GPU Cache`.
- Updated Reference Manager packaging so packaged scenes keep the original `.ma` or `.mb` file type, avoiding Maya's unknown-data file-format-change error.
- Added Reference Manager unknown-data scan and cleanup buttons for unknown nodes and unknown plugin records.
- Replaced Aminate shelf icon and Game Animation Mode icon with a blue emergency-sign-style stick figure without a door or exit arrow.
- Added drag-to-draw shape marks and a dedicated Marquee Select Marks mode to Animators Pencil for a simpler viewport-first drawing flow.
- Added freehand drag sampling so Animators Pencil Pencil and Brush strokes follow the viewport drag path.
- Hardened Scene Helpers render-environment cleanup so stale numbered helper roots do not break camera preset data after repeated setup runs.
- Added Toolkit Bar animation-layer controls so the colored layer bar can switch layers, rename the current layer, and pick the current layer color.
- Renamed the docked Student Core timeline bar to `Toolkit Bar` and added a far-right blue Game Animation Mode toggle with a custom game icon and active highlight.
- Renamed the user-facing tool to `Aminate`, including the main window, shelf button, installer message, and student package label.
- Added `Animation Layer Tint` to Scene Helpers and the docked Student Core timeline bar so the active animation layer name and color stay visible above Maya's timeline.
- Added a `Reference Manager` tab that saves the current scene and packages the packaged scene, Maya references, textures, image planes, audio, caches, and a manifest into one zip.
- Added Reference Manager runtime packaging, GUI smoke coverage, screenshot capture coverage, and a standalone Maya smoke test.
- Updated the drag-and-drop installer startup hook so Maya opens the combined Aminate and the docked Student Core timeline bar on launch.
- Removed the visible `Core` text from the Student Core timeline bar and added same-style icon buttons for each workflow tab.
- Expanded timeline bar and Reference Manager tooltips so every icon and control explains what it does.
- Moved the embedded Student Core strip out of Timeline Notes and kept it in Scene Helpers so it stays aligned with the docked Student Core timeline bar.
- Replaced workflow-bar letter glyphs with drawn icons for the guide, scene helpers, package, parenting, holds, surface contact, pivot, IK/FK, retarget, picker, pencil, onion skin, rotation, skin, rig scale, video, and notes tools.
- Added a `Student Core` tab with compact animBot-style color-coded shortcut buttons.
- Added a small dockable Student Core timeline bar that opens above Maya's timeline for quick student timing work.
- Added an `Open Timeline Bar` restore button in the Student Core panel and kept the shortcut strip available above Timeline Notes.
- Added Student Core commands for key nudging, inbetween insert, current-frame key removal, reset pose, bake-on-twos, animated-control selection, and static-curve cleanup.
- Added `Animators Pencil` as a new tab with native Maya Blue Pencil buttons plus scene-native curve/text drawing fallback.
- Added scene-backed pencil layers, layer ordering, camera moves, locked/static/animation layer states, undo/redo buttons, mark cut/copy/paste/delete, simple transforms, keys, duplicate previous key, retiming, frame markers, and ghost rebuilds.
- Added icon-based Animators Pencil drawing and shape popup menus for pencil, brush, eraser, text, line, arrow, rectangle, and ellipse tools.
- Added Camera Notes controls inside Animators Pencil so drawing a mark can create or update a review camera keyed to the exact current viewport view on that frame.
- Stored script-managed pencil drawings as real Maya curve/text nodes with JSON attrs so annotations stay visible in the scene even without the script installed.
- Added Animators Pencil runtime packaging, combined-tool integration, README coverage, screenshot capture coverage, and live smoke coverage.
- Added `Control Picker` as a new tab in the Aminate dock.
- Added scene-backed control discovery, category grouping, drag reordering, label edits, category edits, and keyable-attribute inspection for the new picker.
- Added Face and Body list-view subgrouping with nested left/right sections for eyes, eyebrows, arms, and legs so mirrored rigs stay easier to scan and mirror later.
- Merged face head and neck controls into one Face `Head` subgroup and removed head and neck from Body grouping so rows do not duplicate across sections.
- Added face subgroups for cheeks, ears, upper lip, lower lip, lips, nose, jaw, and tongue, plus stricter `L_` / `R_` leg side matching so left and right leg rows stay separate.
- Made Face and Body group rows selectable so picking a category or subgroup selects every leaf control beneath that row.
- Folded plural eye/eyebrow variants together, plus added Body `COG` handling for center-of-gravity controls.
- Wired the new picker into the combined launcher, installer bundle, live GUI smoke, screenshot capture list, README, and workspace map.
- Broadened control discovery heuristics so plain rig controls without a strict `ctrl` suffix are more likely to be found.
- Preserved manual picker order across rescans instead of forcing a label sort.
- Added the new picker runtime to the packaged student bundle and refreshed the drag-and-drop installer path.
- Added two-way picker selection sync with the Maya viewport.
- Added a visual picker page alongside the list view, with side-aware chips for faster body-map navigation.
- Made visual picker selection sticky in Maya and the viewport, with a multi-control marquee path that keeps broader visual picks from collapsing back to a single row.
- Split Control Picker scanning into controls, geometry, and skeleton roots so the picker can stay organized by source type instead of grabbing everything in one pass.
- Tightened Control Picker role filters so controls now resolve from NURBS curves and surfaces, geometry from real geometry shapes, and skeleton from joints only.
- Broadened FK/IK grouping to catch fuzzy switching attrs like `switch`, `blend`, `mode`, or `fk_ik` style names on the control itself.
- Added fuzzy FK/IK attribute detection so controls with switch/blend/mode style FK/IK attrs can land under the FK/IK group even when the attr name is not exact.
- Tightened role filters so skeleton mode only accepts joints, geometry mode only accepts geometry shapes, and control mode only accepts NURBS curve or surface controls.
- Disabled Control Picker row drag reorder so drag gestures stay selection-focused in the list view.
- Reworked the Control Picker visual into a body-map layout with a mannequin-style backdrop and side-aware anchors for face, arms, hands, legs, and feet.
- Dynamic Pivot now bakes a bright, target-sized temporary marker turn across the highlighted Time Slider range (or only the current frame with no highlight). It uses Maya's correct row-vector pivot order, preserves `rotatePivotTranslate` and every fixed transform component, requires exact full world-matrix results, handles parent/child selections once in parent-first order, adds shape-preserving guard keys, rolls back atomically on unsafe controls, preserves time and selection, and reuses the marker for later disjoint ranges. A copied Amanda rig now proves two moved-pivot ranges, unchanged outside frames, current-frame fallback, save/reopen, source SHA preservation, four inspected screenshots, and a tutorial GIF.
- Fixed partial marquee rebuilds leaving copied Pencil fragments hidden until a later dependency-graph refresh; rebuilt fragments now dirty their visibility cache immediately.
