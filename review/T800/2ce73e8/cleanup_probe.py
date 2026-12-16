"""Exercise the unmodified new async test cleanup with real gate/HTTP and SQLite lock contention."""
import importlib.util
import json
import pathlib
import sqlite3
import threading
from contextlib import closing
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location('new_boundary', ROOT / 'tests/test_readable_tool_boundary.py')
boundary = importlib.util.module_from_spec(spec)
spec.loader.exec_module(boundary)


def require(value, message):
    if not value:
        raise AssertionError(message)


def main():
    case = boundary.ReadableToolBoundary('test_real_request_runs_decision_prompt_with_complete_task')
    paused, resume, joining, released = (threading.Event() for _ in range(4))
    worker_box, failures, observations = [], [], []
    original_join = threading.Thread.join
    case.setUp()
    root = case.data
    database = root / 'board.db'
    original_save = case.store.save_and_push

    def delayed_real_save():
        if threading.current_thread().name.endswith('(decide)'):
            worker_box.append(threading.current_thread())
            paused.set()
            require(resume.wait(8), 'real persistence was never released')
        return original_save()

    def observed_join(worker, *args, **kwargs):
        if worker_box and worker is worker_box[0]:
            observations.append({'phase': 'cleanup_join_enter', 'directory_exists': root.exists(),
                                 'worker_alive': worker.is_alive()})
            joining.set()
            result = original_join(worker, *args, **kwargs)
            if not worker.is_alive():
                with closing(sqlite3.connect(database)) as con:
                    require(con.execute('PRAGMA integrity_check').fetchone()[0] == 'ok', 'invalid real database')
                    states = con.execute('SELECT state FROM permissions').fetchall()
                    require(states and all(s[0] == 'denied' for s in states), 'final decision not persisted')
                    observations.append({'phase': 'joined_before_delete', 'persisted_states': states})
            return result
        return original_join(worker, *args, **kwargs)

    case.enterContext(mock.patch.object(case.store, 'save_and_push', delayed_real_save))
    with mock.patch.object(threading.Thread, 'join', observed_join):
        try:
            # This is the exact changed upstream test, including its registered finish_decisions cleanup.
            case.test_real_request_runs_decision_prompt_with_complete_task()
            require(paused.wait(5), 'async worker never reached final persistence')
            require(worker_box[0].is_alive(), 'worker already finished before contention')
            con = sqlite3.connect(database, check_same_thread=False)
            con.execute('BEGIN IMMEDIATE')
            observations.append({'phase': 'hook_returned_before_final_save', 'database_exists': database.exists(),
                                 'persisted_states': con.execute('SELECT state FROM permissions').fetchall()})
            resume.set()

            def release_database():
                try:
                    require(joining.wait(5), 'new cleanup did not join the decision worker')
                    # Wait with a real write lock held: the worker must still be alive and BOARD_DATA intact.
                    require(not released.wait(0.25), 'unexpected early release')
                    require(root.exists() and worker_box[0].is_alive(), 'data deleted before worker completion')
                except BaseException as error:
                    failures.append(repr(error))
                finally:
                    con.commit()
                    con.close()
                    released.set()

            controller = threading.Thread(target=release_database, name='review-sqlite-lock-release')
            controller.start()
            clean = case.doCleanups()
            original_join(controller, timeout=5)
            require(clean, 'upstream cleanup reported failure')
            require(not controller.is_alive() and not failures, str(failures))
            require(not worker_box[0].is_alive(), 'decision worker survived cleanup')
            require(not root.exists(), 'temporary Board data not deleted')
            require(not list(root.parent.glob(root.name + '*')), 'temporary database residue')
            observations.append({'phase': 'cleanup_complete', 'directory_exists': root.exists(),
                                 'worker_alive': worker_box[0].is_alive(), 'sqlite_lock_released': released.is_set()})
        finally:
            resume.set()
            case.doCleanups()
    print(json.dumps({'head': '2ce73e82b7b4bca7eeb6e5b7857afa85e4989f7c', 'result': 'PASS',
                      'observations': observations, 'limitations': 'Linux real SQLite/filesystem; no Windows certification'}, indent=2))


if __name__ == '__main__':
    main()
