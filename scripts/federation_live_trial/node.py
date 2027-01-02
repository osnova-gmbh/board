"""One VPS board as its own OS process: disk SQLite + the real /remote/v1 federation listener."""
import json
import os
from pathlib import Path
import sys
import time

sys.path.insert(0, os.environ.get("BOARD_REPO") or str(Path(__file__).resolve().parents[2]))
from board import federation_http
from board.db import SqliteBoardStore
from board.federation import QuotaDigestConfig, QuotaDigestManager
from board.federation_crypto import FederationKeyStore

cfg = json.loads(sys.argv[1])
repo = SqliteBoardStore(Path(cfg["db"]))
keys = FederationKeyStore(repo)
keys.sync_trusted_keys(cfg["trusted_keys"])
crash_flag = cfg.get("crash_after_commit_flag")


def post_commit(handler, receipt, replayed):
    # Fault injection: die after the SQLite commit, before the HTTP ack leaves the process.
    if crash_flag and os.path.exists(crash_flag) and not replayed and receipt.get("op") == "thread.send":
        os.remove(crash_flag)
        print(json.dumps({"event": "crash_after_commit", "request_id": receipt.get("request_id")}), flush=True)
        os._exit(9)


qm = None
if cfg.get("quota_spend_1h") is not None:
    qm = QuotaDigestManager(repo, cfg["board_id"], QuotaDigestConfig(enabled=True, budget_1h_usd=10.0))
    qm.publish_local_digest(spend_1h_override=cfg["quota_spend_1h"], spend_1m_override=cfg["quota_spend_1h"] / 60)
srv = federation_http.start_server(
    "127.0.0.1", cfg["port"], board_id=cfg["board_id"], repository=repo, key_store=keys,
    hpke_private_key=cfg["hpke_private_key"],
    node_private_key_b64=cfg["node_private_key_b64"], gateway_auth_token=cfg.get("gateway_auth_token", ""),
    post_commit_hook=post_commit, quota_manager=qm,
)
print(json.dumps({"event": "ready", "board": cfg["board_id"], "pid": os.getpid(), "port": srv.server_address[1]}), flush=True)
while True:
    time.sleep(3600)
