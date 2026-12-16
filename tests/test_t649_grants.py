"""Quoted go-aheads must describe the approved step and remain provisional until admission."""
import os
import pathlib
import sys
import tempfile

import pytest

_directory = tempfile.TemporaryDirectory(prefix="board-quoted-grants-")
DATA = pathlib.Path(_directory.name)
os.environ["BOARD_DATA"] = str(DATA)
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
for name in list(sys.modules):
    if name == "board" or name.startswith("board."):
        del sys.modules[name]
from board import config, grants

assert config.DATA == DATA

QUOTE = "Read the local fixture"
SEND = "Email the customer"


@pytest.mark.parametrize("text", [QUOTE, QUOTE + " and email the customer.", QUOTE + ". Email the customer."])
def test_unrelated_span_does_not_authorize_email_even_when_message_names_email(text):
    thread = {"id": "T1"}
    messages = [{"principal": "user", "id": "m1", "thread": "T1", "text": text}]
    assert grants.user_said(thread, ["real-people"], QUOTE, messages) == []
    assert thread == {"id": "T1"}
    thread["goAheads"] = {"user": {"real-people": {"why": grants.SAID + QUOTE}}}
    assert grants.recheck_said(thread, messages) == ["real-people"]
    assert thread == {"id": "T1"}


def test_preview_isolated_and_commit_rechecks_refusal():
    thread = {"id": "T1"}
    grants.card_allowed(thread, ["merge-pr"], "r1")
    messages = [{"principal": "user", "id": "m1", "thread": "T1", "text": SEND}]
    preview, classes = grants.preview_said(thread, ["real-people", "production"], SEND, messages)
    assert classes == ["real-people"]
    assert grants.for_next(preview)["real-people"] == "user"
    assert grants.for_next(thread) == {"merge-pr": "user"}
    assert "saidOnce" not in thread
    grants.card_refused(thread, classes, SEND, "r1")
    assert grants.user_said(thread, classes, SEND, messages) == []
    assert "saidOnce" not in thread
    assert grants.for_next(thread) == {"merge-pr": "user"}


def test_remote_archive_without_production_target_grants_no_deploy():
    words = "update s-1a2b3c4d5 to archive 0a1b2c3d4e5f"
    messages = [{"thread": "T1", "text": f"Explicit yes: {words} over the SSH tunnel only."}]
    assert grants.user_said({"id": "T1"}, ["production"], words, messages) == []
