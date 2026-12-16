"""Reproduce the nine platform skip reports from the exact retained CI merge tree."""
import io
import pathlib
import subprocess
import sys
import tarfile
import tempfile
root=pathlib.Path(__file__).resolve().parents[4]
with tempfile.TemporaryDirectory(prefix='.t800-skip-audit-',dir=root) as tmp:
    data=subprocess.check_output(['git','archive','5f0041281f673b89c3a73bfaa9be53de7b86f89c'],cwd=root)
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        archive.extractall(tmp,filter='data')
    command=[sys.executable,'-m','pytest','tests/test_continuity.py::CodexDefaults::test_a_folder_codex_writes_in_names_this_user','tests/test_save_when_state_is_held.py::Held::test_a_real_reader_without_share_delete','tests/test_windows_browser_profile_lifecycle.py','-v','-rs','-p','no:cacheprovider']
    print('CI tree:5f0041281f673b89c3a73bfaa9be53de7b86f89c; platform Linux; isolated git archive; selected Windows-only cases',flush=True)
    code=subprocess.call(command,cwd=tmp)
    sys.exit(code)
