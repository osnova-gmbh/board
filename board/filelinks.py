"""File links in answers: which file a path in a thread's answer names, and its text for the board's own reader.

14 Dec: on a phone the user could not read docs/design/remote-boards.md, which an answer named only as code text. Now
every path in an answer (docs/x.md, board/drivers.py, C:\\...\\x.py, a path:line) is a link when the file is there,
and a tap shows it inside the board (static/board.js, the file reader).

Where a file comes from, and nowhere else:
  1. the thread's own folder (its cwd), on disk;
  2. else the thread's repositories on GitHub (the folder's origin and its extra cloud repositories), on the branches
     the thread made (newest first), else main.
A path outside those folders and repositories is not served: no reading of arbitrary files, only what the board
already knows for that thread. The board's own data folder (sessions, keys, logs) is never served. Secrets are never
served either, also inside an allowed folder: .env files, credentials, tokens, keys, auth files, and the folders that
hold them (.ssh, .aws, .git, ...). Symlinks and '..' are resolved before any check: the check is on where the file
really is, and on the name it was asked by."""
from __future__ import annotations

import base64
import codecs
import stat
import os
import pathlib
import posixpath
import re
import threading
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from . import ghcalls, ownbranches, store
from .core import config

MAX_BYTES = 1024 * 1024           # a file is read up to 1 MB; the rest is said to be cut
MAX_PATHS = 200                   # paths one check may ask about
TREE_TTL = 300.0                  # s a repository's file list on one branch is trusted
REPOS_TTL = 60.0                  # s a thread's list of repositories is trusted
BRANCHES = 3                      # the thread's newest branches looked at on GitHub, before main
MARKDOWN = {".md", ".markdown", ".mdx"}
CLOCK = time.monotonic             # tests set the clock

# a folder that holds keys: nothing under it is served
SECRET_DIRS = {".hg", ".svn", ".bzr", ".ssh", ".aws", ".azure", ".gnupg", ".gpg", ".docker", ".kube", ".git", ".netrc.d", ".password-store",
               ".config/gh", "secrets", ".secrets", "credentials", ".credentials"}
# a file name (lower case) that holds keys, whole or as a word of its name (gh-token.txt, client_secret.json, auth.json)
SECRET_NAMES = {".netrc", "_netrc", ".npmrc", ".pypirc", ".git-credentials", ".gitconfig", ".htpasswd", "id_rsa",
                "id_dsa", "id_ecdsa", "id_ed25519", "known_hosts", "authorized_keys", "kubeconfig", ".boto", ".s3cfg",
                "settings.local.json", "relay.key", "session.key"}
SECRET_WORD = re.compile(r"(?:^|[._-])(?:credentials?|secrets?|tokens?|auth|oauth|passwords?|passwd|apikeys?|"
                         r"api[_-]keys?|private[_-]?keys?|keystore)(?:[._-]|$)")
SECRET_EXT = {".pem", ".key", ".p12", ".pfx", ".jks", ".keystore", ".kdbx", ".asc", ".gpg", ".ppk", ".crt", ".cer",
              ".der", ".p8"}
# a path with a line: docs/x.md:12, x.py:12:5, x.py:12-20, x.md#L12, x.md#L12-L20
_LINE = re.compile(r"^(?P<p>.+?)(?:(?::|#L)(?P<line>\d{1,7})(?:[:-]L?\d{1,7})?)$")
_DRIVE = re.compile(r"^[A-Za-z]:[\\/]")


@dataclass
class Hit:
    """Where a path a thread named lies: on disk (path) or on GitHub (repo, ref)."""
    rel: str                      # its path in the folder or repository, with / between parts
    line: int                     # the line it named, or 0
    path: pathlib.Path | None = None
    repo: str = ""                # owner/name
    ref: str = ""
    blob: str = ""
    identity: os.stat_result | None = None

    def where(self) -> str:
        return f"{self.repo} on {self.ref}" if self.repo else "the thread's folder"


def secret(rel: str) -> bool:
    """A path whose name or any folder on the way says it holds keys: never served, wherever it lies."""
    parts = [p for p in rel.replace("\\", "/").lower().split("/") if p and p != "."]
    if not parts:
        return True
    joined = "/".join(parts)
    if any(p in SECRET_DIRS for p in parts[:-1]) or any(f"/{d}/" in f"/{joined}" for d in SECRET_DIRS if "/" in d):
        return True
    name = parts[-1]
    if name in SECRET_NAMES or name in SECRET_DIRS:
        return True
    if any(SECRET_WORD.search(part) or part.startswith(".env") for part in parts):
        return True
    if name == ".env" or name.startswith((".env.", "env.")) or name.endswith(".env"):
        return True
    if pathlib.PurePosixPath(name).suffix in SECRET_EXT:
        return True
    return bool(SECRET_WORD.search(name))


def split_line(given: str) -> tuple[str, int]:
    """("docs/x.md", 12) from "docs/x.md:12" (also :12:5, :12-20, #L12, #L12-L20); the line is 0 when none is named."""
    s = given.strip()
    m = _LINE.match(s)
    if m and not (_DRIVE.match(s) and len(m.group("p")) < 2):
        return m.group("p"), int(m.group("line"))
    return s, 0


def clean(given: Any) -> str:
    """The path as written, without the quotes, backticks and brackets around it; '' for anything that is no path."""
    s = str(given or "").strip().strip("`'\"<>()[]").strip()
    if not s or len(s) > 400 or "\0" in s or "://" in s or config.is_unc(s) or "\n" in s:
        return ""
    return s


def _thread(tid: str) -> dict[str, Any] | None:
    with store.lock:
        t = store.state["threads"].get(tid)
        return dict(t) if isinstance(t, dict) else None


def folders(t: dict[str, Any]) -> list[pathlib.Path]:
    """The thread's own folders on disk: its folder (cwd), when it is there and no network path."""
    cwd = str(t.get("cwd") or "")
    if not cwd or config.is_unc(cwd) or not pathlib.Path(cwd).is_absolute():
        return []
    try:
        p = pathlib.Path(cwd).resolve()
    except (OSError, RuntimeError):
        return []
    return [p] if p.is_dir() else []


_lock = threading.Lock()
_repos: dict[tuple[str, str, str], tuple[float, list[str]]] = {}
_trees: dict[tuple[str, str], tuple[float, dict[str, str] | None]] = {}


def repos(tid: str, t: dict[str, Any]) -> list[str]:
    """owner/name of every repository the thread has: its folder's origin first, then its extra cloud repositories."""
    now = CLOCK()
    with _lock:
        key = (tid, str(t.get("cwd")), str(t.get("cloudRepos")))
        hit = _repos.get(key)
    if hit and hit[0] > now:
        return hit[1]
    from . import cloud                     # here: cloud needs runs, which needs much of the board
    try:
        urls = cloud.repos(t)
    except Exception:
        urls = []
    out = []
    for u in urls:
        m = cloud.GITHUB.search(u or "")
        if m and all(part not in (".", "..") for part in m.groups()):
            out.append(f"{m.group(1)}/{m.group(2)}")
    with _lock:
        _repos[key] = (now + REPOS_TTL, out)
    return out


def refs(tid: str) -> list[str]:
    """The branches to look on, in order: the thread's newest own branches, then main."""
    try:
        own = ownbranches.newest(tid, BRANCHES)
    except Exception:
        own = []
    return list(dict.fromkeys([b for b in own if b not in (".", "..", "main")] + ["main"]))


def tree(repo: str, ref: str) -> dict[str, str] | None:
    """Every file's path in the repository on that branch (one call, kept TREE_TTL); None when GitHub can't say."""
    now = CLOCK()
    key = (repo, ref)
    with _lock:
        hit = _trees.get(key)
    if hit and hit[0] > now:
        return hit[1]
    data = ghcalls.json_call("filelinks", ["api", f"repos/{repo}/git/trees/{quote(ref, safe='')}?recursive=1"],
                             timeout=20)
    # Pin a regular blob. The Contents endpoint can dereference a repository symlink.
    files = {x["path"]: x["sha"] for x in data.get("tree", [])
             if isinstance(x, dict) and x.get("mode") in ("100644", "100755") and x.get("type") == "blob"
             and isinstance(x.get("path"), str) and re.fullmatch("[0-9a-f]{40,64}", str(x.get("sha")))} if isinstance(data, dict) else None
    with _lock:
        if len(_trees) > 200:
            _trees.clear()
        _trees[key] = (now + TREE_TTL, files)          # a branch that is gone is not asked again for a while either
    return files


def _inside(p: pathlib.Path, root: pathlib.Path) -> bool:
    try:
        return p == root or p.is_relative_to(root)
    except (ValueError, OSError):
        return False


def _data() -> pathlib.Path:
    try:
        return config.DATA.resolve()
    except (OSError, RuntimeError):
        return config.DATA


def _on_disk(given: str, roots: list[pathlib.Path]) -> tuple[Hit | None, str]:
    """The file on disk inside one of the roots, and the path relative to the root it was named in (for GitHub)."""
    is_abs = bool(_DRIVE.match(given)) or given.startswith("/")
    if is_abs and _DRIVE.match(given) and os.name != "nt":
        # a Windows path on another system: only its place inside a thread folder can be looked up (on GitHub)
        low = given.replace("\\", "/").lower()
        for r in roots:
            base = str(r).replace("\\", "/").lower().rstrip("/") + "/"
            if low.startswith(base):
                return None, given.replace("\\", "/")[len(base):]
        return None, ""
    data = _data()
    rel_named = ""
    for root in roots:
        if is_abs:
            cand = pathlib.Path(given)
            try:
                named = cand.absolute()
            except OSError:
                continue
            if not _inside(pathlib.Path(os.path.normpath(named)), root):
                continue
            rel_named = pathlib.Path(os.path.normpath(named)).relative_to(root).as_posix()
        else:
            rel_named = posixpath.normpath(given.replace("\\", "/"))
            if rel_named.startswith("../") or rel_named == "..":
                continue
            cand = root / rel_named
        if secret(rel_named):
            return None, ""
        try:
            real = cand.resolve()                        # symlinks and '..' first, then the checks on where it is
        except (OSError, RuntimeError):
            return None, ""
        if not _inside(real, root) or _inside(real, data) or _inside(cand, data):
            return None, ""
        if secret(real.relative_to(root).as_posix()):
            return None, ""
        try:
            info = real.stat()
        except FileNotFoundError:
            return None, rel_named if real == cand else ""
        except OSError:
            return None, ""
        if not stat.S_ISREG(info.st_mode):
            return None, ""
        return Hit(rel=real.relative_to(root).as_posix(), line=0, path=real, identity=info), rel_named
    return None, rel_named


def find(tid: str, given: Any, github: bool = True) -> Hit | None:
    """Where the path the thread named lies, or None: not there, outside the thread's folders and repositories, or a
    secret. github: also look in the thread's repositories on GitHub when it is not on disk."""
    s = clean(given)
    if not s:
        return None
    s, line = split_line(s)
    s = s.replace(chr(92), "/")
    if (".." in s.split("/") or ":" in _DRIVE.sub("", s) or "%" in s or secret(s)
            or any(part != "." and part.endswith((" ", ".")) for part in s.split("/"))
            or any(ord(c) < 32 for c in s)):
        return None
    t = _thread(tid)
    if not t:
        return None
    roots = folders(t)
    if not roots and _DRIVE.match(s) and os.name != "nt":
        # The board may host a cloud thread whose recorded cwd is on Windows.
        base = str(t.get("cwd") or "").replace(chr(92), "/").rstrip("/") + "/"
        if not s.lower().startswith(base.lower()):
            return None
        s = s[len(base):]
    hit, rel = _on_disk(s, roots)
    if hit:
        hit.line = line
        return hit
    if not github or (roots and not rel):
        return None
    if not rel:
        if _DRIVE.match(s) or s.startswith("/"):
            return None                                  # an absolute path outside the thread's folders
        rel = s.replace("\\", "/")
    rel = posixpath.normpath(rel).lstrip("/") if rel else ""
    if not rel or rel == "." or rel.startswith("../") or rel == ".." or secret(rel):
        return None
    known = repos(tid, t)
    for ref in refs(tid) if known else []:
        for repo in known:
            files = tree(repo, ref)
            if files is not None and rel in files:
                return Hit(rel=rel, line=line, repo=repo, ref=ref, blob=files[rel])
    return None


def check(tid: str, paths: list[Any]) -> dict[str, dict[str, Any]]:
    """Which of these paths are links: {path as given: {"rel", "line", "where"}} for each that is there."""
    out: dict[str, dict[str, Any]] = {}
    for given in list(dict.fromkeys(str(p) for p in paths if isinstance(p, str)))[:MAX_PATHS]:
        hit = find(tid, given)
        if hit:
            out[given] = {"rel": hit.rel, "line": hit.line, "where": hit.where()}
    return out


def _text(raw: bytes) -> tuple[str, bool] | None:
    if b"\0" in raw or any(c < 32 and c not in (9, 10, 12, 13) for c in raw):
        return None                                  # not a text file
    cut = len(raw) > MAX_BYTES
    try:
        text = codecs.getincrementaldecoder("utf-8")().decode(raw[:MAX_BYTES], final=not cut)
        return text.replace("\r\n", "\n").replace("\r", "\n"), cut
    except UnicodeDecodeError:
        return None


def read(tid: str, given: Any) -> tuple[int, dict[str, Any]]:
    """(status, answer) for the reader: {"rel", "name", "where", "kind": "markdown"|"text", "text", "line", "cut"}."""
    # Re-check origin and extra repositories even when discovery was cached.
    with _lock:
        for key in list(_repos):
            if key[0] == tid:
                _repos.pop(key)
    hit = find(tid, given)
    if not hit:
        return 404, {"error": "that file isn't in this thread's folder or repositories (or it is one the board never shows)"}
    if hit.path is not None:
        try:
            def safe_open(path, flags):
                return os.open(path, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))

            with open(hit.path, "rb", opener=safe_open) as f:
                if not hit.identity or not os.path.samestat(hit.identity, os.fstat(f.fileno())):
                    return 404, {"error": "file changed"}
                raw = f.read(MAX_BYTES + 1)
        except OSError as e:
            return 404, {"error": f"couldn't read it: {type(e).__name__}"}
    else:
        blob = ghcalls.json_call("filelinks", ["api", f"repos/{hit.repo}/git/blobs/{hit.blob}"], timeout=30)
        if not isinstance(blob, dict) or blob.get("encoding") != "base64":
            return 502, {"error": "GitHub didn't give the file"}
        try:
            encoded = "".join(blob["content"][:2 * MAX_BYTES].split())
            raw = base64.b64decode(encoded[:(MAX_BYTES // 3 + 1) * 4], validate=True)
        except (ValueError, KeyError, TypeError, AttributeError):
            return 502, {"error": "invalid GitHub response"}
    got = _text(raw)
    if got is None:
        return 415, {"error": "that is not a text file"}
    text, cut = got
    name = hit.rel.rsplit("/", 1)[-1]
    kind = "markdown" if pathlib.PurePosixPath(name).suffix.lower() in MARKDOWN else "text"
    return 200, {"rel": hit.rel, "name": name, "where": hit.where(), "kind": kind, "text": text, "line": hit.line,
                 "cut": cut, "revision": hit.blob or str(hit.identity.st_mtime_ns if hit.identity else "")}
