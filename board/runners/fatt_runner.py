"""Standalone Fatt bridge. Keep prompts off argv and convert the final summary to a Board result."""
import json
import pathlib
import socket
import subprocess
import sys
import tempfile
import time


def send_prompt(path: pathlib.Path, prompt: str, child: subprocess.Popen[bytes]) -> None:
    deadline = time.monotonic() + 15
    while not path.exists() or (sys.platform == "win32" and not path.stat().st_size):
        if child.poll() is not None or time.monotonic() >= deadline:
            raise RuntimeError("Fatt control endpoint unavailable")
        time.sleep(0.02)
    if sys.platform == "win32":
        host, port = path.read_text().strip().split(":")
        if host != "127.0.0.1":
            raise ValueError("invalid control endpoint")
        sock = socket.create_connection((host, int(port)), timeout=5)
    else:
        sock = socket.socket(socket.AF_UNIX)
    with sock:
        sock.settimeout(5)
        if sys.platform != "win32":
            sock.connect(str(path))
        packet = {"jsonrpc": "2.0", "id": 1, "method": "prompt", "params": {"text": prompt}}
        sock.sendall((json.dumps(packet, ensure_ascii=False) + "\n").encode())
        with sock.makefile("rb") as stream:
            if "result" not in json.loads(stream.readline(4096)):
                raise RuntimeError("Fatt rejected the prompt")


def main() -> int:
    cfg = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
    prompt = sys.stdin.buffer.read().decode()
    with tempfile.TemporaryDirectory() as tmp:
        path = pathlib.Path(tmp) / "control"
        with subprocess.Popen([*cfg["argv"], "--control-sock", str(path)], stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as child:
            try:
                send_prompt(path, prompt, child)
                output, _ = child.communicate()
            finally:
                if child.poll() is None:
                    child.kill()
    summary = json.loads(output.splitlines()[-1])
    usage = summary["usage"]
    failed = bool(child.returncode or summary.get("error"))
    print(json.dumps({"type": "result", "subtype": "error" if failed else "success", "is_error": failed,
                      "result": "Fatt run failed" if failed else summary["final_text"], "model": cfg["model"],
                      "usage": usage, "total_cost_usd": usage["micro_usd"] / 1_000_000}))
    return int(failed)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, RuntimeError, ValueError, KeyError, IndexError, TypeError):
        sys.exit("Fatt failed to start or returned an invalid summary")
