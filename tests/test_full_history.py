import json
import os
import tempfile
import sys
from pathlib import Path

TEST_DATA = Path(tempfile.mkdtemp(prefix="board-full-history-"))
os.environ["BOARD_DATA"] = str(TEST_DATA)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
for name in list(sys.modules):
    if name == "board" or name.startswith("board."):
        del sys.modules[name]
from board import config, store, threads

assert config.DATA == TEST_DATA


def test_complete_history(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'DATA', tmp_path)
    monkeypatch.setattr(config, 'STATE_FILE', tmp_path / 'state.json')
    def message(i):
        return {'id': f'm{i:03}', 'thread': 'T540', 'at': f'2026-12-15T12:{i:02}:00Z',
                'state': 'answered', 'text': f'question {i}', 'answer': 'long ' + 'x' * 7000}
    live = [message(i) for i in range(45, 55)]
    monkeypatch.setattr(store, 'state', {'messages': live, 'permissions': []})
    (tmp_path / 'archive').mkdir()
    (tmp_path / 'archive-messages').mkdir()
    (tmp_path / 'archive' / 'clean.json').write_text(json.dumps({
        'thread': 'T540', 'ccid': 'aaaaaaaa', 'messages': [message(i) for i in range(20, 45)]}))
    (tmp_path / 'archive-messages' / 'T540.1.json').write_text(json.dumps([message(i) for i in range(20)]))
    # A duplicate archived record is superseded by the live record.
    (tmp_path / 'archive' / 'duplicate.json').write_text(json.dumps({'messages': [message(45)]}))
    paths = {}
    for cid, minute in [('aaaaaaaa', '00'), ('bbbbbbbb', '44')]:
        path = tmp_path / (cid + '.jsonl')
        path.write_text(json.dumps({'type': 'assistant', 'uuid': cid, 'timestamp': f'2026-12-15T11:{minute}:00Z',
                                   'message': {'content': [{'type': 'text', 'text': 'session ' + 'z' * 8000}]}}) + '\n')
        paths[cid] = path
    monkeypatch.setattr(threads, 'conversation_file', paths.get)
    t = {'id': 'T540', 'ccid': 'bbbbbbbb', 'oldCcids': ['aaaaaaaa']}
    first = threads.history_page(t, limit=17)
    got = first['messages'][:]
    # New arrivals must not shift the exclusive boundary of the next page.
    live.append({**message(59), 'id': 'new'})
    page = first
    while page['next']:
        page = threads.history_page(t, before=page['next'], limit=17)
        got.extend(page['messages'])
    assert len(got) == 57
    assert len({m['id'] for m in got}) == 57
    assert all(len(m['answer']) > 6000 for m in got)
    assert got[0]['id'] == 'm054'
    assert {m['id'] for m in got[-2:]} == {'conversation:aaaaaaaa', 'conversation:bbbbbbbb'}


def test_invalid_cursor():
    import pytest
    with pytest.raises(ValueError, match='invalid history cursor'):
        threads.history_page({'id': 'no-such-thread'}, before='invalid')


def test_conversation_turns_after_board_adoption(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'DATA', tmp_path)
    monkeypatch.setattr(config, 'STATE_FILE', tmp_path / 'state.json')
    monkeypatch.setattr(store, 'state', {'messages': [{'id': 'board-1', 'thread': 'T', 'at': '2026-01-01T00:00:00Z',
                                                       'text': 'board question', 'answer': 'board answer'}], 'permissions': []})
    path = tmp_path / 'session.jsonl'
    entries = [('user', 'framed board question (message board-1)'), ('assistant', 'board answer'),
               ('user', 'outside board'), ('assistant', 'outside reply')]
    path.write_text('\n'.join(json.dumps({'type': role, 'uuid': str(i), 'timestamp': '2026-01-02T00:00:00Z',
                                        'message': {'content': text}}) for i, (role, text) in enumerate(entries)))
    monkeypatch.setattr(threads, 'conversation_file', lambda _: path)
    page = threads.history_page({'id': 'T', 'ccid': '', 'oldCcids': ['aaaaaaaa']})
    assert len(page['messages']) == 3
    assert {m.get('text') for m in page['messages']} == {'board question', 'outside board', ''}
