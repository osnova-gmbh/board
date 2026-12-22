"""GitHub's answers to the attribution reads of a merge (policy.attribution_check) for a clean pull request in a public
repository: its visibility, its commits ending at the pinned head and its title and description. Test stand-ins for
GitHub answer these with clean_pr_answer and keep their own answers for everything else."""
import re
from typing import Any

PULL = re.compile(r"repos/[\w.-]+/[\w.-]+/pulls/(\d+)")
COMMITS = re.compile(r"repos/[\w.-]+/[\w.-]+/pulls/\d+/commits\?.*")
REPOSITORY = re.compile(r"repos/[\w.-]+/[\w.-]+")


def clean_pr_answer(args: list[str], head: str, *, repository: dict[str, Any] | None = None) -> Any:
    """The answer to one gh call, or None when it is not an attribution read. With `repository`, the repository read
    is answered too: that answer, marked public."""
    if len(args) != 2 or args[0] != "api":
        return None
    if COMMITS.fullmatch(args[1]):
        return [{"sha": head, "author": {"login": "owner"}, "commit": {"message": "work", "author": {"name": "owner"}}}]
    if m := PULL.fullmatch(args[1]):
        return {"number": int(m.group(1)), "title": "work", "body": "A clean description.", "user": {"login": "owner"}}
    if repository is not None and REPOSITORY.fullmatch(args[1]):
        return {**repository, "visibility": "public"}
    return None


def pr_text_answer(args: list[str]) -> Any:
    """GitHub's REST view of a pull request with a clean title and description, or None for another request."""
    if len(args) == 2 and args[0] == "api" and (m := PULL.fullmatch(args[1])):
        return {"number": int(m.group(1)), "title": "work", "body": "A clean description.", "user": {"login": "owner"}}
    return None


def with_clean_pr(view: Any, head: str) -> Any:
    """A stand-in for policy._gh_json that answers the attribution reads for a clean pull request at `head` in a public
    repository and hands every other read to `view`."""
    def answer(args: list[str], cwd: str) -> Any:
        clean = clean_pr_answer(args, head, repository={"default_branch": "main"})
        return clean if clean is not None else view(args, cwd)
    return answer
