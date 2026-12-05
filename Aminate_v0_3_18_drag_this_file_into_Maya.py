from __future__ import absolute_import, division, print_function

import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import traceback


PACKAGE_FOLDER_NAME = "Aminate"
PAYLOAD_DIR_NAME = "aminate_package"
DEFAULT_MANIFEST_FILE_NAME = "manifest.json"
RETOPOLOGY_PLUGIN_FILE = "aminateRetopologySurface.py"
_RETOPOLOGY_MODULE_FILE = "AminateRetopology.mod"
_RETOPOLOGY_MODULE_HEADER = b"# Managed by the Aminate installer.\n"
_RETOPOLOGY_MODULE_RECORD = b"+ AminateRetopology %s ../scripts/Aminate\nplug-ins: .\nPYTHONPATH+:=.\n"
_RETOPOLOGY_MODULE_PATTERN = re.compile(
    re.escape(_RETOPOLOGY_MODULE_HEADER + _RETOPOLOGY_MODULE_RECORD).replace(
        b"%s", rb"[0-9]+\.[0-9]+\.[0-9]+"
    )
)
DEFAULT_RUNTIME_FILES = [
    "maya_control_rig_modules.py",
    "aminate_skeleton_map.py",
    "maya_control_rig_builder.py",
    "maya_multi_performer_mocap.py",
    "maya_control_rig_ui.py",

    "aminate.py",
    "maya_anim_workflow_tools.py",
    "aminate_package_manifest.py",
    "maya_aminate_customization.py",
    "maya_aminate_theme.py",
    "maya_aminate_layout.py",
    "maya_aminate_ui.py",
    "maya_animation_assistant.py",
    "maya_animation_styling.py",
    "maya_aminate_icon_manifest.py",
    "maya_aminate_pencil_action_groups_bridge.py",
    "maya_aminate_pencil_view_video_bridge.py",
    "maya_animators_pencil.py",
    "maya_contact_hold.py",
    "maya_control_picker.py",
    "maya_crash_recovery.py",
    "maya_dynamic_parent_pivot.py",
    "maya_dynamic_parenting_tool.py",
    "maya_parent_manager.py",
    "maya_parent_manager_tutorial.py",
    "maya_parent_manager_ui.py",
    "maya_face_retarget.py",
    "maya_floating_channel_box.py",
    "maya_history_timeline.py",
    "maya_onion_skin.py",
    "maya_reference_manager.py",
    "maya_rig_reference_conversion.py",
    "maya_rig_scale_export.py",
    "maya_rig_scale_setup.py",
    "maya_root_motion.py",
    "maya_selected_animation_fbx_export.py",
    "maya_rotation_doctor.py",
    "maya_shelf_utils.py",
    "maya_skin_transfer.py",
    "maya_skinning_cleanup.py",
    "maya_guided_quadrangulation.py",
    "maya_retop_tool.py",
    "aminate_quadriflow_worker.py",
    "maya_retopology_uv.py",
    "maya_retopology_materials.py",
    "maya_retopology_quad_recovery.py",
    "maya_retopology_deformation.py",
    "maya_retopology_disk_patch.py",
    "maya_retopology_corridor.py",
    "maya_retopology_fixed_diagonals.py",
    "aminateRetopologySurface.py",
    "maya_retopology_indexed_surface.py",
    "maya_retopology_global.py",
    "maya_retopology_quadwild.py",
    "maya_retopology_global_bake.py",
    "maya_retopology_global_flow.py",
    "maya_retopology_global_fit.py",
    "maya_retopology_exact_guide_sheet.py",
    "maya_retopology_pose_band.py",
    "maya_retopology_pose_band_adapter.py",
    "maya_retopology_pose_owner_refit.py",
    "maya_retopology_animation_samples.py",
    "maya_retopology_global_flat.py",
    "maya_retopology_chart_lattice.py",
    "maya_retopology_repaired_seams.py",
    "maya_retopology_affine_uv_certificate.py",
    "maya_retopology_certified_contacts.py",
    "maya_retopology_coincident_knots.py",
    "maya_retopology_native_split_repair.py",
    "maya_retopology_indexed_strips.py",
    "maya_retopology_indexed_strips_native.py",
    "maya_retopology_exact_mixed_sheets.py",
    "maya_retopology_exact_mixed_sheets_native.py",
    "maya_retopology_exact_flow_rebalance.py",
    "maya_retopology_indexed_ring_refinement.py",
    "maya_retopology_indexed_sparse_corridor.py",
    "maya_retopology_uv_contour.py",
    "maya_retopology_exact_band.py",
    "maya_retopology_authored_transition.py",
    "maya_retopology_authored_transition_attrs.py",
    "maya_retopology_authored_transition_native.py",
    "maya_retopology_global_transfer.py",
    "maya_retopology_verified_projection.py",
    "maya_retopology_regional_rebuild.py",
    "maya_retopology_review.py",
    "maya_retopology_preservation.py",
    "maya_retopology_refinement_validation.py",
    "maya_retopology_sector_layout.py",
    "maya_retopology_sector_surface.py",
    "maya_retopology_sector_validation.py",
    "maya_retopology_triangle_refinement.py",
    "maya_retopology_feature_guides.py",
    "maya_retopology_mixed_feature_flow.py",
    "maya_retopology_native_subdivision.py",
    "maya_retopology_local_patch.py",
    "maya_retopology_patch_validation.py",
    "maya_retopology_uv_accuracy.py",
    "maya_retopology_uv_validation.py",
    "maya_quad_texture_review.py",
    "aminate_bend_mesh.py",
    "aminate_mouth_retopology.py",
    "aminate_tapered_retopology.py",
    "aminate_tube_retopology.py",
    "maya_smear_frames.py",
    "maya_surface_contact.py",
    "maya_timeline_notes.py",
    "maya_timing_tools.py",
    "maya_universal_ikfk_switcher.py",
    "maya_ikfk_matching.py",
    "maya_video_reference_tool.py",
    "maya_youtube_sync.py",
    "combine_freeze_pivot_icon.png",
    "game_animation_mode_icon.png",
    "aminate_icon.png",
    "toolkit_bake_twos_icon.png",
    "toolkit_clean_static_icon.png",
    "toolkit_cut_key_icon.png",
    "toolkit_insert_inbetween_icon.png",
    "toolkit_nudge_left_icon.png",
    "toolkit_nudge_right_icon.png",
    "toolkit_package_zip_icon.png",
    "toolkit_reset_pose_icon.png",
    "toolkit_select_animated_icon.png",
    "toolkit_tween_machine_icon.png",
]
DEFAULT_STATIC_DIRS = [
    "branding",
]


def _managed_user_setup_block(destination_root):
    return "\n".join(
        [
            "try:",
            "    import sys",
            "    import os",
            "    import maya.cmds as _amir_maya_cmds",
            "    import maya.utils as _amir_maya_utils",
            "    _amir_workflow_root = r\"{0}\"".format(destination_root),
            "    def _amir_workflow_prepare_runtime():",
            "        try:",
            "            while _amir_workflow_root in sys.path:",
            "                sys.path.remove(_amir_workflow_root)",
            "            sys.path.insert(0, _amir_workflow_root)",
            "        except Exception:",
            "            pass",
            "    _amir_workflow_prepare_runtime()",
            "    def _amir_workflow_schedule(function, delay_ms=1000):",
            "        try:",
            "            from PySide6 import QtCore as _amir_qt_core",
            "        except Exception:",
            "            try:",
            "                from PySide2 import QtCore as _amir_qt_core",
            "            except Exception:",
            "                _amir_qt_core = None",
            "        if _amir_qt_core:",
            "            _amir_qt_core.QTimer.singleShot(int(delay_ms), function)",
            "        else:",
            "            _amir_maya_utils.executeDeferred(function)",
            "    def _amir_workflow_main_window_ready():",
            "        try:",
            "            import maya.OpenMayaUI as _amir_omui",
            "            if _amir_omui.MQtUtil.mainWindow() is None:",
            "                return False",
            "        except Exception:",
            "            return False",
            "        try:",
            "            return bool(_amir_maya_cmds.window('MayaWindow', exists=True))",
            "        except Exception:",
            "            return False",
            "    def _amir_workflow_bootstrap_startup():",
            "        if getattr(sys, '_aminate_startup_bootstrapped_root', '') == _amir_workflow_root:",
            "            return",
            "        sys._aminate_startup_bootstrapped = True",
            "        sys._aminate_startup_bootstrapped_root = _amir_workflow_root",
            "        _amir_workflow_prepare_runtime()",
            "        try:",
            "            import maya_crash_recovery as _amir_maya_crash_recovery",
            "            _amir_maya_crash_recovery.bootstrap_crash_recovery(startup_prompt=True)",
            "        except Exception:",
            "            pass",
            "        if os.environ.get('AMINATE_AUTO_OPEN_ON_MAYA_STARTUP') == '1':",
            "            try:",
            "                import aminate as _amir_aminate",
            "                _amir_aminate.launch_aminate(dock=True, initial_tab='quick_start')",
            "            except Exception:",
            "                pass",
            "    def _amir_workflow_wait_for_startup(attempt=0):",
            "        if int(attempt) >= 8 and _amir_workflow_main_window_ready():",
            "            _amir_workflow_bootstrap_startup()",
            "            return",
            "        if int(attempt) < 120:",
            "            _amir_workflow_schedule(lambda: _amir_workflow_wait_for_startup(int(attempt) + 1), 1000)",
            "    _amir_maya_utils.executeDeferred(lambda: _amir_workflow_wait_for_startup(0))",
            "except Exception:",
            "    pass",
        ]
    )


def _upsert_block(text_value, begin_marker, end_marker, block_body):
    managed_block = "{0}\n{1}\n{2}\n".format(begin_marker, block_body.rstrip(), end_marker)
    if begin_marker in text_value and end_marker in text_value:
        prefix, remainder = text_value.split(begin_marker, 1)
        _, suffix = remainder.split(end_marker, 1)
        updated = prefix.rstrip() + "\n\n" + managed_block + suffix.lstrip("\r\n")
        return updated
    if text_value and not text_value.endswith(("\n", "\r")):
        text_value += "\n"
    if text_value:
        text_value += "\n"
    return text_value + managed_block


def _ensure_user_setup_hook(cmds, destination_root):
    import maya_crash_recovery

    scripts_dir = cmds.internalVar(userScriptDir=True)
    user_setup_path = os.path.join(scripts_dir, "userSetup.py")
    existing_text = ""
    if os.path.exists(user_setup_path):
        with open(user_setup_path, "r") as handle:
            existing_text = handle.read()
    updated_text = _upsert_block(
        existing_text,
        maya_crash_recovery.USER_SETUP_BEGIN,
        maya_crash_recovery.USER_SETUP_END,
        _managed_user_setup_block(destination_root),
    )
    if updated_text != existing_text:
        with open(user_setup_path, "w") as handle:
            handle.write(updated_text)


def _maya_api():
    import maya.cmds as cmds  # type: ignore

    return cmds


def _source_root():
    here = os.path.dirname(os.path.abspath(__file__))
    packaged_root = os.path.join(here, PAYLOAD_DIR_NAME)
    if os.path.isdir(packaged_root):
        return packaged_root
    return here


def _load_manifest(source_root):
    manifest_path = os.path.join(source_root, DEFAULT_MANIFEST_FILE_NAME)
    if not os.path.exists(manifest_path):
        sibling_manifest = os.path.join(os.path.dirname(source_root), DEFAULT_MANIFEST_FILE_NAME)
        if os.path.exists(sibling_manifest):
            manifest_path = sibling_manifest
    if not os.path.exists(manifest_path):
        try:
            from aminate_package_manifest import (
                MANIFEST_FILE_NAME as package_manifest_file_name,
                RELEASE_TAG,
                RELEASE_VERSION_LABEL,
                RUNTIME_FILES,
                STATIC_DIRS,
            )
            return {
                "package_name": PACKAGE_FOLDER_NAME,
                "version": RELEASE_VERSION_LABEL,
                "release_tag": RELEASE_TAG,
                "runtime_files": list(RUNTIME_FILES),
                "static_dirs": list(STATIC_DIRS),
                "manifest_file_name": package_manifest_file_name,
            }
        except Exception:
            pass
        return {
            "package_name": PACKAGE_FOLDER_NAME,
            "version": "dev",
            "runtime_files": list(DEFAULT_RUNTIME_FILES),
            "static_dirs": list(DEFAULT_STATIC_DIRS),
        }
    with open(manifest_path, "r") as handle:
        return json.load(handle)


def _install_root(cmds):
    scripts_dir = cmds.internalVar(userScriptDir=True)
    return os.path.join(scripts_dir, PACKAGE_FOLDER_NAME)


def _same_path(left, right):
    """Return True when two paths resolve to the same file-system entry."""
    try:
        return os.path.normcase(os.path.realpath(left)) == os.path.normcase(
            os.path.realpath(right)
        )
    except (OSError, TypeError):
        return False


def _copy_runtime_files(source_root, destination_root, runtime_files):
    if not os.path.isdir(destination_root):
        os.makedirs(destination_root)
    for file_name in runtime_files:
        source_path = os.path.join(source_root, file_name)
        if not os.path.exists(source_path):
            raise RuntimeError("Missing runtime file in installer payload: {0}".format(file_name))
        destination_path = os.path.join(destination_root, file_name)
        if not _same_path(source_path, destination_path):
            shutil.copy2(source_path, destination_path)
    manifest_path = os.path.join(source_root, DEFAULT_MANIFEST_FILE_NAME)
    if not os.path.exists(manifest_path):
        sibling_manifest = os.path.join(os.path.dirname(source_root), DEFAULT_MANIFEST_FILE_NAME)
        if os.path.exists(sibling_manifest):
            manifest_path = sibling_manifest
    if os.path.exists(manifest_path):
        destination_path = os.path.join(destination_root, DEFAULT_MANIFEST_FILE_NAME)
        if not _same_path(manifest_path, destination_path):
            shutil.copy2(manifest_path, destination_path)


def _copy_static_dirs(source_root, destination_root, static_dirs):
    if not os.path.isdir(destination_root):
        os.makedirs(destination_root)
    for dir_name in static_dirs:
        source_path = os.path.join(source_root, dir_name)
        if not os.path.isdir(source_path):
            raise RuntimeError("Missing static directory in installer payload: {0}".format(dir_name))
        destination_path = os.path.join(destination_root, dir_name)
        if _same_path(source_path, destination_path):
            continue
        if os.path.isdir(destination_path):
            shutil.rmtree(destination_path)
        shutil.copytree(source_path, destination_path)


def _copy_installer_files(source_root, destination_root, manifest):
    package_root = os.path.dirname(source_root) if os.path.basename(source_root) == PAYLOAD_DIR_NAME else source_root
    installer_files = list(manifest.get("installer_files") or [])
    current_path = os.path.abspath(__file__)
    current_name = os.path.basename(current_path)
    if current_name not in installer_files:
        installer_files.insert(0, current_name)
    for file_name in installer_files:
        source_path = os.path.join(package_root, file_name)
        if not os.path.exists(source_path) and file_name == current_name:
            source_path = current_path
        if not os.path.exists(source_path):
            continue
        destination_path = os.path.join(destination_root, file_name)
        if not _same_path(source_path, destination_path):
            shutil.copy2(source_path, destination_path)


def _read_retopology_module(path):
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise RuntimeError("Aminate will not replace the unrelated module at {0}.".format(path))
    try:
        content = path.read_bytes()
    except FileNotFoundError:
        return None
    if not _RETOPOLOGY_MODULE_PATTERN.fullmatch(content.replace(b"\r\n", b"\n")):
        raise RuntimeError("Aminate will not replace the unrelated module at {0}.".format(path))
    return content


def _install_retopology_module(destination_root, release_tag, *, check_only=False):
    """Make the installed plug-in discoverable before Maya opens a saved scene."""
    root = Path(os.path.abspath(destination_root))
    if root.name != PACKAGE_FOLDER_NAME or root.parent.name != "scripts":
        raise ValueError("The Retopology module requires Maya's scripts/Aminate install folder.")
    version = re.fullmatch(r"v([0-9]+\.[0-9]+\.[0-9]+)(?:-[A-Za-z0-9.-]+)?", release_tag or "")
    if not version:
        raise ValueError("The Retopology module requires the package's versioned release tag.")
    expected = _RETOPOLOGY_MODULE_HEADER + _RETOPOLOGY_MODULE_RECORD % version[1].encode("ascii")
    target = root.parent.parent / "modules" / _RETOPOLOGY_MODULE_FILE
    previous = _read_retopology_module(target)
    if check_only:
        return str(target)
    if not (root / RETOPOLOGY_PLUGIN_FILE).is_file():
        raise RuntimeError("Installed Retopology plug-in missing from {0}.".format(root))
    if previous == expected:
        return str(target)

    target.parent.mkdir(parents=True, exist_ok=True)
    # Stage outside Maya's module search directories. A first install never
    # replaces a file that appeared after the ownership check.
    with tempfile.NamedTemporaryFile(prefix=".aminate-retopology-", dir=target.parent.parent,
                                     delete=False) as temporary:
        staged = Path(temporary.name)
        try:
            temporary.write(expected)
            temporary.close()
            if _read_retopology_module(target) != previous:
                raise RuntimeError("The Retopology module changed during its install.")
            if previous is None:
                if os.name == "nt":
                    os.rename(staged, target)  # Windows rename refuses an existing destination.
                else:
                    os.link(staged, target)
            else:
                os.replace(staged, target)
            if _read_retopology_module(target) != expected:
                raise RuntimeError("The Retopology module failed installed readback.")
        finally:
            staged.unlink(missing_ok=True)
    return str(target)


def install_aminate_from_dragdrop():
    cmds = _maya_api()
    source_root = _source_root()
    manifest = _load_manifest(source_root)
    runtime_files = manifest.get("runtime_files") or list(DEFAULT_RUNTIME_FILES)
    static_dirs = manifest.get("static_dirs") or list(DEFAULT_STATIC_DIRS)
    destination_root = _install_root(cmds)
    has_retopology_plugin = RETOPOLOGY_PLUGIN_FILE in runtime_files
    if has_retopology_plugin:
        _install_retopology_module(destination_root, manifest.get("release_tag"), check_only=True)
    _copy_runtime_files(source_root, destination_root, runtime_files)
    _copy_static_dirs(source_root, destination_root, static_dirs)
    _copy_installer_files(source_root, destination_root, manifest)
    module_path = (_install_retopology_module(destination_root, manifest.get("release_tag"))
                   if has_retopology_plugin else None)

    while destination_root in sys.path:
        sys.path.remove(destination_root)
    sys.path.insert(0, destination_root)

    aminate = sys.modules.get("aminate")
    restart_required = aminate is not None
    if aminate is None:
        import aminate

    if os.environ.get("AMINATE_ENABLE_STARTUP_RECOVERY") == "1":
        import maya_crash_recovery
        _ensure_user_setup_hook(cmds, destination_root)
        maya_crash_recovery.bootstrap_crash_recovery(startup_prompt=False)
    button_name = aminate.install_aminate_shelf_button(repo_path=destination_root)
    window = None
    if not restart_required:
        window = aminate.launch_aminate(dock=True, initial_tab="quick_start")
    version = manifest.get("version") or "unknown"
    install_message = 'Installed <hl>Aminate</hl> {0}'.format(version)
    if restart_required:
        install_message += '. Restart Maya before reopening Aminate.'
    cmds.inViewMessage(
        amg=install_message,
        pos="midCenterTop",
        fade=True,
    )
    return {
        "button_name": button_name,
        "destination_root": destination_root,
        "version": version,
        "window_title": window.windowTitle() if window else "",
        "restart_required": restart_required,
        "retopology_module": module_path,
    }


def _evict_this_drop_module():
    module_name = globals().get("__name__", "")
    if module_name and module_name != "__main__":
        sys.modules.pop(module_name, None)


def onMayaDroppedPythonFile(*_args):
    try:
        result = install_aminate_from_dragdrop()
        print("AMINATE_DRAGDROP_INSTALL: {0}".format(json.dumps(result, sort_keys=True)))
    except Exception:
        traceback.print_exc()
        raise
    finally:
        _evict_this_drop_module()


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] in ("--check-retopology-module", "--install-retopology-module"):
        print(_install_retopology_module(sys.argv[2], sys.argv[3], check_only=sys.argv[1].startswith("--check")))
    else:
        try:
            result = install_aminate_from_dragdrop()
            print("AMINATE_DRAGDROP_INSTALL: {0}".format(json.dumps(result, sort_keys=True)))
        except Exception:
            traceback.print_exc()
            raise
