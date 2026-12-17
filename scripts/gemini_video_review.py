"""Review the nightly low-resolution full-app Playwright WebM walkthrough with Gemini.

Gracefully skips (exit 0) when GEMINI_API_KEY is unset unless --strict is passed
(strict on main nightly, skippable in forks without repository secrets).
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_API_BASE = "https://generativelanguage.googleapis.com"
DEFAULT_MODEL = "gemini-2.5-flash"
DEFAULT_INLINE_MAX_BYTES = 10 * 1024 * 1024
WEBM_MAGIC = b"\x1a\x45\xdf\xa3"

PROMPT = """You are reviewing a nightly low-resolution (640x360) automated Playwright walkthrough video of the Board web app.
Inspect the recording across four required surfaces:
1. main_tabs: switching between needs you, working, waiting, done, all, and stats view.
2. settings: opening the Settings modal and switching across Runs, Reviews, Limits & Safety, and Decisions tabs.
3. screens: opening the Screens card view and stepping through cards.
4. messaging: selecting a thread, typing in the composer, submitting, and seeing the reply rendered in the conversation.

Report ONLY real visual defects (overlapping or clipped controls, blank/broken panels, unreadable text or broken contrast,
stuck spinners, missing surfaces, or visible error banners). Minor aesthetic preferences belong in should_fix, never must_fix.

Return strictly valid JSON with this schema:
{
  "verdict": "PASS" or "FAIL",
  "summary": "one short sentence summarizing visual health",
  "areas": {
    "main_tabs": "ok" or "issue",
    "settings": "ok" or "issue",
    "screens": "ok" or "issue",
    "messaging": "ok" or "issue"
  },
  "must_fix": ["blocking visual defect strings, empty if PASS"],
  "should_fix": ["minor visual polish strings, optional"]
}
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
    manifest_path = uat_dir / "manifest.json"
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            manifest = {}
        if isinstance(manifest, dict):
            wt = manifest.get("walkthrough")
            if isinstance(wt, dict) and isinstance(wt.get("video"), str):
                candidate = uat_dir / wt["video"]
                if candidate.is_file():
                    return candidate
            videos = manifest.get("videos")
            if isinstance(videos, list):
                for item in videos:
                    if isinstance(item, str):
                        candidate = uat_dir / item
                        if candidate.is_file():
                            return candidate
    found = sorted(uat_dir.rglob("*.webm"), key=lambda p: p.stat().st_mtime, reverse=True)
    return found[0] if found else None


def _validate_api_base(api_base: str) -> str:
    parsed = urllib.parse.urlparse(api_base)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"Unsupported API base URL: {api_base!r}")
    return api_base.rstrip("/")


def _http_request(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    data: bytes | None = None,
    timeout: float = 120.0,
) -> tuple[int, dict[str, str], bytes]:
    _validate_api_base(url)
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)  # noqa: S310 - scheme validated above
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - scheme validated above
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            return int(resp.status), resp_headers, resp.read()
    except urllib.error.HTTPError as exc:
        body = exc.read()
        resp_headers = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
        return int(exc.code), resp_headers, body


def _upload_file(api_base: str, api_key: str, video_path: Path, timeout: float) -> tuple[str, str]:
    """Upload a WebM via Gemini resumable Files API and wait until ACTIVE."""
    video_bytes = video_path.read_bytes()
    init_url = f"{api_base}/upload/v1beta/files"
    init_meta = json.dumps({"file": {"display_name": video_path.name}}).encode("utf-8")
    status, headers, body = _http_request(
        init_url,
        method="POST",
        headers={
            "x-goog-api-key": api_key,
            "X-Goog-Upload-Protocol": "resumable",
            "X-Goog-Upload-Command": "start",
            "X-Goog-Upload-Header-Content-Length": str(len(video_bytes)),
            "X-Goog-Upload-Header-Content-Type": "video/webm",
            "Content-Type": "application/json",
        },
        data=init_meta,
        timeout=timeout,
    )
    if status not in (200, 201):
        raise RuntimeError(f"Gemini upload init failed ({status}): {body.decode('utf-8', errors='replace')[:300]}")
    upload_url = headers.get("x-goog-upload-url")
    if not upload_url:
        raise RuntimeError("Gemini upload init returned no x-goog-upload-url header")
    _validate_api_base(upload_url)

    status, _, body = _http_request(
        upload_url,
        method="POST",
        headers={
            "Content-Length": str(len(video_bytes)),
            "X-Goog-Upload-Offset": "0",
            "X-Goog-Upload-Command": "upload, finalize",
            "Content-Type": "video/webm",
        },
        data=video_bytes,
        timeout=timeout,
    )
    if status not in (200, 201):
        raise RuntimeError(f"Gemini upload finalize failed ({status}): {body.decode('utf-8', errors='replace')[:300]}")
    payload = json.loads(body.decode("utf-8"))
    file_obj = payload.get("file") if isinstance(payload, dict) else None
    if not isinstance(file_obj, dict) or not file_obj.get("uri") or not file_obj.get("name"):
        raise RuntimeError(f"Gemini upload returned unexpected metadata: {payload!r}")

    name = str(file_obj["name"])
    uri = str(file_obj["uri"])
    state = str(file_obj.get("state") or "ACTIVE").upper()
    deadline = time.monotonic() + timeout
    while state == "PROCESSING" and time.monotonic() < deadline:
        time.sleep(0.5)
        st, _, poll_body = _http_request(
            f"{api_base}/v1beta/{name}",
            headers={"x-goog-api-key": api_key},
            timeout=30.0,
        )
        if st != 200:
            raise RuntimeError(f"Gemini file status poll failed ({st}): {poll_body.decode('utf-8', errors='replace')[:300]}")
        info = json.loads(poll_body.decode("utf-8"))
        state = str(info.get("state") or "").upper()
        uri = str(info.get("uri") or uri)
    if state != "ACTIVE":
        raise RuntimeError(f"Gemini file {name} did not become ACTIVE (state={state})")
    return name, uri


def _delete_file(api_base: str, api_key: str, file_name: str) -> None:
    try:
        _http_request(
            f"{api_base}/v1beta/{file_name}",
            method="DELETE",
            headers={"x-goog-api-key": api_key},
            timeout=15.0,
        )
    except (OSError, ValueError, urllib.error.URLError) as exc:
        print(f"warning: failed to delete uploaded Gemini file {file_name}: {exc}", file=sys.stderr)


def parse_review_verdict(raw_text: str) -> dict[str, Any]:
    """Parse and validate Gemini's JSON critique response fail-closed."""
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()
    parsed = json.loads(cleaned)
    if not isinstance(parsed, dict):
        raise ValueError("Gemini critique response is not a JSON object")
    verdict = str(parsed.get("verdict") or "").strip().upper()
    if verdict not in ("PASS", "FAIL"):
        raise ValueError(f"Invalid verdict in Gemini critique response: {verdict!r}")
    must_fix = parsed.get("must_fix")
    if must_fix is None:
        must_fix = []
    if not isinstance(must_fix, list) or not all(isinstance(x, str) for x in must_fix):
        raise ValueError("must_fix must be a list of strings")
    should_fix = parsed.get("should_fix")
    if should_fix is None:
        should_fix = []
    if not isinstance(should_fix, list) or not all(isinstance(x, str) for x in should_fix):
        raise ValueError("should_fix must be a list of strings")
    raw_areas = parsed.get("areas")
    areas: dict[str, str] = {str(k): str(v) for k, v in raw_areas.items()} if isinstance(raw_areas, dict) else {}
    return {
        "verdict": verdict,
        "summary": str(parsed.get("summary") or "").strip(),
        "areas": areas,
        "must_fix": [item.strip() for item in must_fix if item.strip()],
        "should_fix": [item.strip() for item in should_fix if item.strip()],
    }


def review_video(
    video_path: Path,
    *,
    api_key: str,
    model: str = DEFAULT_MODEL,
    api_base: str = DEFAULT_API_BASE,
    inline_max_bytes: int = DEFAULT_INLINE_MAX_BYTES,
    timeout: float = 120.0,
) -> dict[str, Any]:
    """Send a WebM video to Gemini and return the validated critique dictionary."""
    base = _validate_api_base(api_base)
    raw = video_path.read_bytes()
    if not raw or raw[:4] != WEBM_MAGIC:
        raise ValueError(f"{video_path} is not a valid non-empty WebM file")

    uploaded_name = ""
    try:
        if len(raw) <= inline_max_bytes:
            video_part: dict[str, Any] = {
                "inline_data": {
                    "mime_type": "video/webm",
                    "data": base64.b64encode(raw).decode("ascii"),
                }
            }
        else:
            uploaded_name, file_uri = _upload_file(base, api_key, video_path, timeout)
            video_part = {
                "file_data": {
                    "mime_type": "video/webm",
                    "file_uri": file_uri,
                }
            }

        req_body = json.dumps({
            "contents": [
                {
                    "role": "user",
                    "parts": [video_part, {"text": PROMPT}],
                }
            ],
            "generationConfig": {
                "temperature": 0.0,
                "responseMimeType": "application/json",
            },
        }).encode("utf-8")

        url = f"{base}/v1beta/models/{urllib.parse.quote(model, safe='')}:generateContent"
        status, _, body = _http_request(
            url,
            method="POST",
            headers={
                "x-goog-api-key": api_key,
                "Content-Type": "application/json",
            },
            data=req_body,
            timeout=timeout,
        )
        if status != 200:
            raise RuntimeError(f"Gemini generateContent failed ({status}): {body.decode('utf-8', errors='replace')[:400]}")
        resp = json.loads(body.decode("utf-8"))
        candidates = resp.get("candidates") if isinstance(resp, dict) else None
        if not isinstance(candidates, list) or not candidates:
            raise RuntimeError(f"Gemini returned no candidates: {resp!r}")
        parts = ((candidates[0].get("content") or {}).get("parts") or []) if isinstance(candidates[0], dict) else []
        text = "".join(str(p.get("text") or "") for p in parts if isinstance(p, dict))
        if not text.strip():
            raise RuntimeError("Gemini returned empty critique content")
        return parse_review_verdict(text)
    finally:
        if uploaded_name:
            _delete_file(base, api_key, uploaded_name)


def _write_report(out: Path | None, report: dict[str, Any]) -> None:
    if out is None:
        return
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--video", type=Path, help="Explicit path to a WebM walkthrough recording.")
    parser.add_argument("--uat-dir", type=Path, default=Path("uat-artifacts"), help="UAT output directory.")
    parser.add_argument("--out", type=Path, help="Path to write JSON review report.")
    parser.add_argument("--model", default=os.environ.get("GEMINI_VIDEO_MODEL") or DEFAULT_MODEL)
    parser.add_argument("--api-base", default=os.environ.get("GEMINI_API_BASE") or DEFAULT_API_BASE)
    parser.add_argument("--inline-max-bytes", type=int, default=DEFAULT_INLINE_MAX_BYTES)
    parser.add_argument("--timeout", type=float, default=120.0)
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Fail closed when GEMINI_API_KEY is unset (used on main nightly; omit in forks).",
    )
    args = parser.parse_args(argv)

    video_path = discover_video(args.video, args.uat_dir)
    if video_path is None:
        msg = "No WebM walkthrough video found to review"
        _write_report(args.out, {"status": "failed", "reason": msg, "strict": bool(args.strict)})
        print(f"FAILED: Gemini video review - {msg}", file=sys.stderr)
        return 1

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        if args.strict:
            msg = "GEMINI_API_KEY is not set in strict mode"
            _write_report(
                args.out,
                {"status": "failed", "reason": msg, "video": str(video_path), "strict": True},
            )
            print(f"FAILED: Gemini video review - {msg}", file=sys.stderr)
            return 1
        msg = "GEMINI_API_KEY is not set; skipping Gemini video review outside strict main nightly"
        _write_report(
            args.out,
            {"status": "skipped", "reason": msg, "video": str(video_path), "strict": False},
        )
        print(f"SKIPPED: {msg}")
        return 0

    try:
        review = review_video(
            video_path,
            api_key=api_key,
            model=args.model,
            api_base=args.api_base,
            inline_max_bytes=args.inline_max_bytes,
            timeout=args.timeout,
        )
    except Exception as exc:
        msg = f"{type(exc).__name__}: {exc}"
        _write_report(
            args.out,
            {"status": "failed", "reason": msg, "video": str(video_path), "model": args.model, "strict": bool(args.strict)},
        )
        print(f"FAILED: Gemini video review - {msg}", file=sys.stderr)
        return 1

    failed = review["verdict"] != "PASS" or bool(review["must_fix"])
    report = {
        "status": "failed" if failed else "passed",
        "video": str(video_path),
        "bytes": video_path.stat().st_size,
        "model": args.model,
        "strict": bool(args.strict),
        **review,
    }
    _write_report(args.out, report)

    if failed:
        print(f"FAILED: Gemini video review verdict={review['verdict']} - {review['summary']}", file=sys.stderr)
        for item in review["must_fix"]:
            print(f"FAILED: must_fix: {item}", file=sys.stderr)
        return 1

    print(f"PASSED: Gemini video review ({args.model}) - {review['summary']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
