"""One trusted A1 call. The transaction driver owns cancellation and commit."""
from contextlib import closing
import json
import os
from pathlib import Path
import runpy
import sqlite3
import sys
import threading

BASE = Path(__file__).parent
driver = runpy.run_path(str(BASE / "outbox_worker.py"))
storage = runpy.run_path(str(BASE / "outbox_db.py"))


def main():
    packet = json.loads(sys.stdin.readline())
    plan, = packet["steps"]
    if plan["run"] != packet["run"] or plan["variant"] != packet["variant"]:
        raise ValueError("wrong cancellation input")
    database = Path(sys.argv[1])
    service = BASE / "reserve.py"
    handler = runpy.run_path(str(service))["reserve"]
    common = {k: plan[k] for k in ("run", "trace", "call", "tx", "step", "key", "units")}
    cancelled = threading.Event()

    def emit(kind, **fields):
        print(json.dumps(dict(common, type=kind, version=1, **fields)), flush=True)

    def signal():
        cancelled.set()
        emit("cancel")

    emit("capabilities", observer="sqlite", observations=["phase", "reply", "staged", "writes"])
    emit("reset", snapshot=storage["read"](database))
    with closing(sqlite3.connect(database.as_uri() + "?mode=rw", uri=True, timeout=1,
                                 isolation_level=None, cached_statements=0)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN IMMEDIATE")
        emit("begin")
        tx = driver["Transaction"](db, plan, service)
        db.set_authorizer(driver["service_access"])
        try:
            reply = handler(tx, plan["key"], plan["units"])
        finally:
            db.set_authorizer(None)
        if not db.in_transaction:
            raise ValueError("service changed transaction boundary")
        writes = {name: [dict(row) for row in db.execute(query)]
                  for name, query in storage["QUERIES"].items()}
        emit("staged", reply=reply, visits=tx.visits, writes=writes)
        if plan["schedule"] == "before":
            signal()
        if cancelled.is_set() and plan["variant"] != "ignore-before":
            db.execute("ROLLBACK")
            emit("rollback-ack")
        else:
            emit("commit-requested")
            if plan["schedule"] == "lost":
                # Race cancellation with COMMIT. The parent never gets a completion packet.
                caller = threading.Thread(target=signal)
                caller.start()
                db.execute("COMMIT")
                caller.join()
                os._exit(75)
            db.execute("COMMIT")
            emit("commit-ack")
            if plan["schedule"] == "after":
                signal()
    emit("close")


if __name__ == "__main__":
    main()
