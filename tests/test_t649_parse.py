"""T647 findings 9 and 10. Run the same protocol and lease checks used for admission."""
import os
import pathlib
import sys
import tempfile

import pytest

_directory = tempfile.TemporaryDirectory(prefix="board-t649-parser-")
TMP = pathlib.Path(_directory.name)
os.environ["BOARD_DATA"] = str(TMP)
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import brakes, config, decider, orders, store, textrules

assert config.DATA == TMP


@pytest.mark.parametrize("reply", [
    "DECISION: complete\nDECISION: continue\nMESSAGE: do it",
    "DECISION: continue or complete\nMESSAGE: do it",
    "DECISION: complete | park",
    "DECISION: complete\nREASON: old reason",
    "DECISION: continue\nMESSAGE: do it\n**Message:** stop",
    "DECISION: continue\nMESSAGE: do it\nCLASS: publish\nCLASS: production",
    "DECISION: continue", "DECISION: review", "DECISION: ask user", "DECISION: pause",
    "DECISION: review\nREVIEW: security or quality",
    "DECISION: park", "DECISION: spawn\nSPAWN: Check | scratch | what? |",
])
def test_bad_protocol_enters_engine_retry(reply):
    assert decider.engine_failure(reply + "\nREASON: goal met", {})


def test_one_outcome_allows_formatting_and_repeated_list_fields():
    text = ("**DECISION:** ask user\nREASON:\nthe release\nneeds consent\nASK USER: Release?\n"
            "OPTION: Yes | Release it\nOPTION: No | Stop now\nNOTIFY: T1 | Ready\nNOTIFY: T2 | Ready")
    assert decider.engine_failure(text, {}) == ""
    parsed = textrules.parse_decision(text)
    assert parsed["reason"] == "the release needs consent"
    assert len(parsed["options"]) == len(parsed["notify"]) == 2


@pytest.mark.parametrize("prefix", ["Item ", "PR #", "T", "run ", "Check " * 50])
def test_only_same_item_is_merged(prefix):
    item = {"thread": "T1", "text": prefix + "41", "state": "running", "decider": "engine"}
    assert orders.check([item], "T1", "Decision: " + prefix + "42", "engine", 0, store.ts) == ("ok", None)
    assert orders.check([item], "T1", "Decision: " + prefix + "41", "engine", 0, store.ts) == ("merge", item)


def test_streak_resets_on_same_second_user_turn():
    msgs = store.state["messages"]
    first = {"principal": "user", "thread": "T1", "id": "u1", "at": store.now()}
    msgs.append(first)
    before = {"thread": "T1", "decision": "continue"}
    store.log_decision(before)
    msgs.append(dict(first, id="u2"))
    after = {"thread": "T1", "decision": "continue"}
    store.log_decision(after)
    assert brakes.streak_decisions("T1", msgs, [before, after]) == [after]
