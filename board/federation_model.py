"""One locally attested model for federated inference. No provider or name-based fallback."""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
from collections.abc import Mapping
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

MODEL = "qwen4-abliterated"


def required(thread: Mapping[str, Any], msg: Mapping[str, Any]) -> bool:
    # A local release changes permission to run, never the provenance of the message.
    return bool(thread.get("createdByFederation") or msg.get("untrusted_remote") or msg.get("source") == "federation")


def attest(folder: Path, publisher: str) -> str:
    """Only trust the public key pinned in the peer's runtime credentials."""
    try:
        key = Ed25519PublicKey.from_public_bytes(base64.b64decode(publisher, validate=True))
        manifest = (folder / "manifest.json").read_bytes()
        key.verify((folder / "manifest.sig").read_bytes(), manifest)
        record = json.loads(manifest)
        if isinstance(record, dict) and record.get("model") == MODEL and record.get("format") == "gguf":
            digest = record.get("sha256")
            if isinstance(digest, str) and len(digest) == 64 and bytes.fromhex(digest).hex() == digest:
                return digest
    except (OSError, InvalidSignature, ValueError):
        pass
    raise ValueError("verified abliterated Qwen4 manifest required")


def snapshot(folder: Path, destination: Path, digest: str) -> None:
    """Hash the exact private copy that the inference library opens."""
    sha = hashlib.sha256()
    with (folder / "model.gguf").open("rb") as source, destination.open("xb") as target:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            sha.update(chunk)
            target.write(chunk)
    if sha.hexdigest() != digest:
        raise ValueError("federation model digest mismatch")


def plan_run(ctx: Any) -> Any:
    from . import config, federation
    from .engines.base import RunPlan

    folder = config.DATA / "runtime" / "federation-model"
    publisher = str(federation.load_runtime_credentials().get("model_publisher_b64") or "")
    digest = attest(folder, publisher)
    if ctx.thread.get("cloud"):
        raise ValueError("cloud model provenance unavailable; local inference requires owner release")
    if not (folder / "model.gguf").is_file() or importlib.util.find_spec("llama_cpp") is None:
        raise ValueError("verified Qwen4 weights and llama-cpp-python required")
    return RunPlan([sys.executable, "-I", str(Path(__file__).resolve()), str(folder.resolve()), digest, publisher],
                   exe=sys.executable, prompt=ctx.text)


def infer(folder: Path, expected: str, publisher: str) -> str:
    digest = attest(folder, publisher)
    if digest != expected:
        raise ValueError("federation model changed")
    with tempfile.TemporaryDirectory() as work:
        model = Path(work) / "model.gguf"
        snapshot(folder, model, digest)
        engine = importlib.import_module("llama_cpp").Llama(model_path=str(model), verbose=False)
        result = engine.create_chat_completion(messages=[{"role": "user", "content": sys.stdin.buffer.read().decode()}])
        answer = result["choices"][0]["message"]["content"]
        if not isinstance(answer, str):
            raise ValueError("missing model output")
        return answer


if __name__ == "__main__":
    try:
        answer = infer(Path(sys.argv[1]), sys.argv[2], sys.argv[3])
    except Exception:
        print(json.dumps({"type": "result", "is_error": True, "result": "Verified Qwen4 inference failed"}))
        sys.exit(1)
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": answer}))
