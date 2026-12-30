"""The git options every engine call uses (docs/engines.md). Pure: no board imports; config.GIT_SAFE is this list."""
import os

# every git option that makes a read run a program, switched off (with --no-pager, --no-ext-diff and --no-textconv).
# core.attributesFile= drops the user-level attributes file, so a clean/smudge/process filter named there never runs.
# --no-optional-locks: "git status" otherwise takes index.lock to save its refreshed index. Killed by a time limit or a
# board stop meanwhile, it leaves the empty lock behind, and every later commit in that folder fails.
GIT_SAFE = ["-c", "core.fsmonitor=false", "-c", "core.hooksPath=NUL" if os.name == "nt" else "core.hooksPath=/dev/null",
            "-c", "diff.external=", "-c", "core.pager=cat", "-c", "submodule.recurse=false", "-c", "status.submoduleSummary=false",
            "-c", "gpg.program=false", "-c", "core.attributesFile=", "-c", "core.sshCommand=false", "-c", "credential.helper=", "--no-pager",
            "--no-optional-locks"]
