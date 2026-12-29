"""Run the persistent Creator Library companion during the native rebuild."""
import argparse
from pathlib import Path
import sys

from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication

from native.services.paths import APP_STATE_DIR, INTERNAL_DIR, RUNTIME_DIR
from native.ui.creator_library import CreatorLibraryWindow


def _packaged_failure(message):
    """A windowed package has no console: show the reason, then stop."""
    from PySide6.QtWidgets import QMessageBox
    app = QApplication.instance() or QApplication(sys.argv[:1])
    QMessageBox.critical(None, 'Clipline', message)
    raise SystemExit(2)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ['work-through-stream']:
        from native.agent.stream_work import work
        return work(argv[1])
    parser = argparse.ArgumentParser(description='Clipline Creator Library')
    parser.add_argument('--workspace', type=Path, default=APP_STATE_DIR / 'creator')
    parser.add_argument('--runtime-manifest', type=Path,
                        help='Explicit qualified local editor/helper identities for the native companion')
    parser.add_argument('--intake-runtime-manifest', type=Path,
                        help='Explicit qualified local source-download identities and public Twitch client ID')
    parser.add_argument('--caption-runtime-manifest',type=Path,action='append',help='Explicit local caption runtime; repeat for selectable profiles, with no automatic installation')
    parser.add_argument("--export-runtime-manifest",type=Path,help="Explicit qualified native dual-export identities")
    parser.add_argument('--no-default-manifests', action='store_true',
                        help='Do not load pinned runtime manifests from <workspace>/runtime-manifests')
    args = parser.parse_args(argv)
    from native.services import packaged_runtime
    from native.services.runtime_manifests import resolve_workspace_manifests
    package = packaged_runtime.package_root()
    explicit = (args.runtime_manifest or args.intake_runtime_manifest or args.export_runtime_manifest
                or args.caption_runtime_manifest or args.no_default_manifests)
    provisioner = None
    if package is not None:
        if sys.stderr is None:
            APP_STATE_DIR.mkdir(parents=True, exist_ok=True)
            sys.stdout = sys.stderr = open(APP_STATE_DIR / 'creator.log', 'a', encoding='utf8', buffering=1)
        parser.error = _packaged_failure
    if package is not None and not explicit:
        try:
            manifests, provisioner = packaged_runtime.prepare(package, RUNTIME_DIR)
        except packaged_runtime.PackageError as error:
            _packaged_failure(str(error))
    else:
        manifests = resolve_workspace_manifests(
            args.workspace,
            editor=args.runtime_manifest,
            intake=args.intake_runtime_manifest,
            export=args.export_runtime_manifest,
            captions=args.caption_runtime_manifest,
            use_defaults=not args.no_default_manifests,
        )
    editor_runtime = intake_runtime = caption_runtime = export_runtime = None
    # Reject malformed opt-in configuration before the window starts library workers.
    if manifests.editor is not None:
        from native.services.editor_runtime import load_editor_runtime
        try:
            editor_runtime = load_editor_runtime(manifests.editor)
        except Exception:
            parser.error('The editor runtime configuration could not be loaded.')
    if manifests.intake is not None:
        from native.services.intake_runtime import load_intake_runtime
        try:
            intake_runtime = load_intake_runtime(manifests.intake)
        except Exception:
            parser.error('The source-download runtime configuration could not be loaded.')
    if manifests.captions:
        if editor_runtime is None:parser.error('Caption workflow requires the active native editor runtime.')
        from native.services.caption_runtime import load_caption_runtimes
        try:caption_runtime=load_caption_runtimes(manifests.captions)
        except Exception:parser.error('The caption runtime configuration could not be loaded.')
    if manifests.export is not None:
        if editor_runtime is None:parser.error("Export requires the active native editor runtime.")
        from native.services.export_runtime import load_export_runtime
        try:export_runtime=load_export_runtime(manifests.export)
        except Exception:parser.error("The export runtime configuration could not be loaded.")
    app = QApplication.instance() or QApplication(sys.argv[:1])
    app.setApplicationName('Clipline')
    app.setWindowIcon(QIcon(str(INTERNAL_DIR / 'static' / 'favicon.ico')))
    window = CreatorLibraryWindow(args.workspace, probe_python=editor_runtime.python if editor_runtime else None)
    if editor_runtime is not None:
        from native.ui.workspace_editor import EditorCompanionBinding
        controller = editor_runtime.controller(window.library,caption_runtime=caption_runtime,export_runtime=export_runtime)
        window.editor_binding = EditorCompanionBinding(window, controller)
        from native.ui.workspace_creative import CreativeCompanionBinding
        window.editor_binding.creative_binding = CreativeCompanionBinding(window.editor_binding)
    if intake_runtime is not None:
        from native.services.workspace_intake import WorkspaceIntakeController
        from native.ui.workspace_intake import IntakeCompanionBinding
        window.intake_binding = IntakeCompanionBinding(window, WorkspaceIntakeController(window.library, intake_runtime))
    if provisioner is not None:
        from native.ui.caption_setup import CaptionSetupBinding
        window.caption_setup_binding = CaptionSetupBinding(window, provisioner)
    window.show()
    return app.exec()


if __name__ == '__main__':
    raise SystemExit(main())
