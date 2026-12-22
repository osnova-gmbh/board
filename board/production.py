"""The board's automatic paths stay out of the user's own production repositories (policy.is_production_repo).
A skip is written once per repository per day as a decision line, never as a card for the user."""
import threading
import time

from . import policy, store

_lock = threading.Lock()
_told: dict[str, str] = {}                               # repo: the day its skip was last written


def skip(repo: str, path: str) -> bool:
    """True when repo is a production repository, so the automatic path (path: which one) leaves it alone."""
    repo = str(repo or "").strip().lower()
    if not policy.is_production_repo(repo):
        return False
    day = time.strftime("%Y-%m-%d")
    with _lock:
        first = _told.get(repo) != day
        _told[repo] = day
    if first:
        store.log_decision({"decision": "production-skip", "source": "rule", "repo": repo, "path": path,
                            "message": f"{repo} is a production repository: automatic {path} leaves it alone"})
    return True
