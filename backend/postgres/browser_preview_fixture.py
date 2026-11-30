"""Loopback-only browser smoke fixture. Never use a production database.

The browser owns only an opaque synthetic session ID. This process owns an
isolated disposable schema and a real verified correction gateway. It prints
one readiness line and removes the schema on termination.
"""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import signal
import threading
import time
import uuid
from wsgiref.simple_server import WSGIRequestHandler, make_server

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict

from identity_adapter import TokenVerificationError
from postgres import synthetic_preview_host
from postgres.correction_gateway import application as correction_gateway
from postgres.migrate import apply_migrations
from postgres.test_postgres_correction import CORRECT
from postgres.test_postgres_ledger import CLOSE, OPEN

WEB = Path(__file__).resolve().parents[2] / "web"
ISSUER = "https://issuer.synthetic.invalid"
AUDIENCE = "fuelops-synthetic"
SESSIONS = {
    "viewer-session": "synthetic-viewer-token",
    "other-session": "synthetic-other-token",
    "supervisor-session": "synthetic-supervisor-token",
    "other-supervisor-session": "synthetic-other-supervisor-token",
}


class QuietHandler(WSGIRequestHandler):
    def log_message(self, *_args):
        pass


def verifier(token):
    identities = {
        "synthetic-viewer-token": ("tenant-a", "viewer-a", "viewer"),
        "synthetic-other-token": ("tenant-b", "viewer-b", "viewer"),
        "synthetic-supervisor-token": ("tenant-a", "supervisor", "supervisor"),
        "synthetic-other-supervisor-token": ("tenant-b", "supervisor-b", "supervisor"),
    }
    if token not in identities:
        raise TokenVerificationError()
    tenant, actor, role = identities[token]
    return {"iss": ISSUER, "aud": AUDIENCE, "exp": time.time() + 300,
            "sub": actor, "tenant": tenant, "role": role,
            "stations": ["station-1"]}


def main():
    dsn = os.environ.get("FUELOPS_POSTGRES_DSN", "")
    # This harness is deliberately narrower than the reusable adapter. Refuse
    # remote hosts or any database other than the disposable CI test database.
    config = conninfo_to_dict(dsn)
    if (config.get("host") not in {"localhost", "127.0.0.1"}
            or config.get("dbname") != "fuelops_test"
            or config.get("user") != "fuelops_test"):
        raise SystemExit("browser fixture requires the loopback fuelops_test database")

    schema = "fuelops_browser_" + uuid.uuid4().hex
    admin = psycopg.connect(dsn, autocommit=True)
    created = False
    server = None
    thread = None

    def connect():
        conn = psycopg.connect(dsn)
        try:
            conn.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
            conn.commit()
            return conn
        except BaseException:
            conn.close()
            raise

    try:
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        created = True
        with connect() as db:
            apply_migrations(db, expected_schema=schema)
            db.execute(OPEN, ("tenant-a", "station-1", "shift-1", "diesel",
                              100000, "operator", "open-1"))
            db.execute(CLOSE, ("tenant-a", "station-1", "shift-1", "diesel",
                               100000, 110000, 6000, 59000, "operator", "close-1"))
            db.execute(CORRECT, ("tenant-a", "station-1", "shift-1", 59000, 60000,
                                 "cash_count_error", "supervisor", "fix-1"))
            # A second real, scoped fact exercises the negative signed-delta
            # path in Chromium rather than relying only on a mocked response.
            db.execute(OPEN, ("tenant-a", "station-1", "shift-2", "diesel",
                              100000, "operator", "open-2"))
            db.execute(CLOSE, ("tenant-a", "station-1", "shift-2", "diesel",
                               100000, 110000, 6000, 59000, "operator", "close-2"))
            db.execute(CORRECT, ("tenant-a", "station-1", "shift-2", 59000, 55000,
                                 "entry_error", "supervisor", "fix-2"))

        @contextmanager
        def scope(*, deadline=None):
            with connect() as conn:
                yield conn

        gateway = correction_gateway(
            scope, verifier, ISSUER, AUDIENCE, lambda _event: None,
        )
        app = synthetic_preview_host.application(gateway, WEB, SESSIONS.get)
        server = make_server("127.0.0.1", 0, app, handler_class=QuietHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        stopped = threading.Event()
        signal.signal(signal.SIGTERM, lambda *_args: stopped.set())
        signal.signal(signal.SIGINT, lambda *_args: stopped.set())
        print(json.dumps({"origin": "http://127.0.0.1:" + str(server.server_port)}),
              flush=True)
        stopped.wait()
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(5)
        if created:
            admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
        admin.close()


if __name__ == "__main__":
    main()
