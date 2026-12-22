"""Review the nightly low-resolution full-app Playwright walkthrough through a board engine on the subscription.

The route (W2.7): the review is a scheduled run on the board's own PC. It records the walkthrough there (--record) and
asks the Claude Code CLI the board already runs (BOARD_CLAUDE, else `claude` on PATH) to look at it: the account's
subscription, never an API key. API keys are taken out of the engine's environment, so a key left on the PC can't
turn the review into a paid call. The GitHub nightly records and uploads the walkthrough only: it needs no secret.

The engine reads the walkthrough's four screenshots (one per surface; it reads images, not WebM) with its read-only
Read/Glob tools, and answers with the JSON verdict below. A FAIL verdict or any must_fix item fails the run (exit 1);
a missing walkthrough, a missing engine or an unreadable answer fails too: the run is never green without a review.

Schedule it on the PC, e.g. daily after the GitHub nightly:
    uv run python -I scripts/nightly_video_review.py --record --out uat-artifacts/video-review.json
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
WEBM_MAGIC = b"\x1a\x45\xdf\xa3"
# keys that would bill a call to an API account instead of the subscription the board signs in with
API_KEYS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "GEMINI_API_KEY", "GOOGLE_API_KEY", "OPENAI_API_KEY")
SESSION_VARS = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_CHILD_SESSION")
READ_TOOLS = "Read,Glob"
SYSTEM = ("You review screenshots of an automated UI walkthrough. You may read files with Read and Glob; you cannot "
          "change anything. Answer only in the format the message asks for, with nothing before or after it.")

PROMPT = """You are reviewing the nightly automated Playwright walkthrough of the Board web app.
The walkthrough video is {video} (recorded at a low 640x360). Its screenshots, one per surface, are these files
(read each with Read); they are taken at the browser's 1280x720 viewport, which is expected:
{shots}
Each screenshot is a single still at the end of its step, so it shows one state of the surface, not every tab the
walkthrough passed through. Only judge what the screenshot shows; don't report the states it can't show.
Inspect the four required surfaces:
1. main_tabs: the thread list on the right with its tabs (needs you, working, paused, waiting, done, all).
2. settings: the Settings modal, on its last tab (Decisions).
3. screens: the Screens view. In this app it is the left panel showing one thread as a card (thread id, title, its
   status line, the latest answer, its action buttons and a composer); the thread list stays visible on the right.
   A left-panel thread card is the correct Screens view, not a missing surface.
4. messaging: a selected thread in the left panel, the composer, and the reply rendered in the conversation.

Report ONLY real visual defects (overlapping or clipped controls, blank/broken panels, unreadable text or broken contrast,
stuck spinners, missing surfaces, or visible error banners). Minor aesthetic preferences belong in should_fix, never must_fix.
A surface whose screenshot is missing or unreadable is an issue.

Return strictly valid JSON with this schema:
{{
  "verdict": "PASS" or "FAIL",
  "summary": "one short sentence summarizing visual health",
  "areas": {{
    "main_tabs": "ok" or "issue",
    "settings": "ok" or "issue",
    "screens": "ok" or "issue",
    "messaging": "ok" or "issue"
  }},
  "must_fix": ["blocking visual defect strings, empty if PASS"],
  "should_fix": ["minor visual polish strings, optional"]
}}
"""


def discover_video(video: Path | None, uat_dir: Path | None) -> Path | None:
    """Resolve the walkthrough WebM video from --video or --uat-dir."""
    if video is not None:
        return video if video.is_file() else None
    if uat_dir is None or not uat_dir.is_dir():
        return None
    preferred = uat_dir / "walkthrough" / "full-app-walkthrough.webm"
    if preferred.is_file():
        return preferred
    wt = _manifest(uat_dir).get("walkthrough")
    if isinstance(wt, dict) and isinstance(wt.get("video"), str) and (uat_dir / wt["video"]).is_file():
        return uat_dir / wt["video"]
    found = sorted(uat_dir.rglob("*.webm"), key=lambda p: p.stat().st_mtime, reverse=True)
    return found[0] if found else None


def _manifest(uat_dir: Path) -> dict[str, Any]:
    try:
        manifest = json.loads((uat_dir / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return manifest if isinstance(manifest, dict) else {}


def discover_screenshots(video_path: Path) -> list[Path]:
    """The walkthrough's screenshots next to its video (01_main_tabs.png ... 04_messaging.png)."""
    return sorted(p for p in video_path.parent.glob("*.png") if p.is_file())


def parse_review_verdict(raw_text: str) -> dict[str, Any]:
    """Parse and validate the engine's JSON critique fail-closed."""
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()
    parsed = json.loads(cleaned)
    if not isinstance(parsed, dict):
        raise ValueError("critique response is not a JSON object")
    verdict = str(parsed.get("verdict") or "").strip().upper()
    if verdict not in ("PASS", "FAIL"):
        raise ValueError(f"invalid verdict in critique response: {verdict!r}")
    lists: dict[str, list[str]] = {}
    for key in ("must_fix", "should_fix"):
        items = parsed.get(key)
        items = [] if items is None else items
        if not isinstance(items, list) or not all(isinstance(x, str) for x in items):
            raise ValueError(f"{key} must be a list of strings")
        lists[key] = [x.strip() for x in items if x.strip()]
    raw_areas = parsed.get("areas")
    areas = {str(k): str(v) for k, v in raw_areas.items()} if isinstance(raw_areas, dict) else {}
    return {"verdict": verdict, "summary": str(parsed.get("summary") or "").strip(), "areas": areas, **lists}


def engine_command() -> str:
    """The Claude Code CLI the board runs: BOARD_CLAUDE, else `claude` on PATH ('' when there is none)."""
    exe = os.environ.get("BOARD_CLAUDE", "").strip()
    return exe if exe else (shutil.which("claude") or "")


def engine_env() -> dict[str, str]:
    """The engine's environment: the PC's own, without API keys (the subscription pays) or a parent session's marks."""
    return {k: v for k, v in os.environ.items() if k not in API_KEYS and k not in SESSION_VARS}


def review_video(video_path: Path, *, exe: str, model: str = "", timeout: float = 600.0) -> dict[str, Any]:
    """Ask the engine for its verdict on the walkthrough; returns the validated critique (raises on any failure)."""
    raw = video_path.read_bytes()
    if not raw or raw[:4] != WEBM_MAGIC:
        raise ValueError(f"{video_path} is not a valid non-empty WebM file")
    shots = discover_screenshots(video_path)
    if not shots:
        raise ValueError(f"no walkthrough screenshots next to {video_path}")
    prompt = PROMPT.format(video=video_path.resolve(), shots="\n".join(f"- {p.resolve()}" for p in shots))
    args = [exe, "-p", "--output-format", "json", "--no-session-persistence", "--strict-mcp-config",
            "--permission-mode", "default", "--system-prompt", SYSTEM, "--tools", READ_TOOLS,
            "--allowedTools", READ_TOOLS, "--disallowedTools", "Bash,Edit,MultiEdit,Write,NotebookEdit"]
    if model:
        args += ["--model", model]
    r = subprocess.run(args, cwd=str(video_path.parent), input=prompt, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=timeout, env=engine_env())
    lines = (r.stdout or "").strip().splitlines()
    try:
        out = json.loads(lines[-1]) if lines else {}
    except ValueError:
        out = {}
    if not isinstance(out, dict) or not out:
        raise RuntimeError(f"engine gave no result (exit {r.returncode}): {(r.stderr or r.stdout or '').strip()[-300:]}")
    if out.get("is_error"):
        raise RuntimeError(f"engine call failed: {str(out.get('result') or '')[:300]}")
    text = str(out.get("result") or "").strip()
    if not text:
        raise RuntimeError("engine returned an empty critique")
    return parse_review_verdict(text)


def record_walkthrough(uat_dir: Path) -> int:
    """Record the low-resolution walkthrough on this PC (the nightly browser test with recording on)."""
    env = {**os.environ, "BOARD_UAT_OUT": str(uat_dir), "BOARD_RECORD_UAT": "1", "BOARD_RECORD_WALKTHROUGH": "1"}
    cmd = [sys.executable, "-m", "pytest", str(ROOT / "tests" / "browser" / "test_nightly_walkthrough.py"),
           "-q", "-p", "no:cacheprovider"]
    return subprocess.run(cmd, cwd=str(ROOT), env=env, check=False).returncode


def _write_report(out: Path | None, report: dict[str, Any]) -> None:
    if out is None:
        return
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


def _fail(out: Path | None, msg: str, **extra: Any) -> int:
    _write_report(out, {"status": "failed", "reason": msg, **extra})
    print(f"FAILED: nightly video review - {msg}", file=sys.stderr)
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--video", type=Path, help="Explicit path to a WebM walkthrough recording.")
    parser.add_argument("--uat-dir", type=Path, default=Path("uat-artifacts"), help="UAT output directory.")
    parser.add_argument("--out", type=Path, help="Path to write the JSON review report.")
    parser.add_argument("--record", action="store_true", help="Record the walkthrough on this PC first.")
    parser.add_argument("--model", default=os.environ.get("BOARD_VIDEO_REVIEW_MODEL", ""),
                        help="Engine model (default: the CLI's own).")
    parser.add_argument("--timeout", type=float, default=600.0)
    args = parser.parse_args(argv)

    if args.record and (code := record_walkthrough(args.uat_dir)) != 0:
        return _fail(args.out, f"walkthrough recording failed (pytest exit {code})")
    video_path = discover_video(args.video, args.uat_dir)
    if video_path is None:
        return _fail(args.out, "no WebM walkthrough video found to review")
    exe = engine_command()
    if not exe:
        return _fail(args.out, "no engine: set BOARD_CLAUDE or put the Claude Code CLI on PATH", video=str(video_path))
    try:
        review = review_video(video_path, exe=exe, model=args.model, timeout=args.timeout)
    except Exception as exc:
        return _fail(args.out, f"{type(exc).__name__}: {exc}", video=str(video_path))

    failed = review["verdict"] != "PASS" or bool(review["must_fix"])
    _write_report(args.out, {"status": "failed" if failed else "passed", "engine": "claude", "video": str(video_path),
                             "bytes": video_path.stat().st_size, "model": args.model or "default", **review})
    if failed:
        print(f"FAILED: nightly video review verdict={review['verdict']} - {review['summary']}", file=sys.stderr)
        for item in review["must_fix"]:
            print(f"FAILED: must_fix: {item}", file=sys.stderr)
        return 1
    print(f"PASSED: nightly video review (claude engine) - {review['summary']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
