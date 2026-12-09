"""F012 (P0.4 logging contract): a real Postgres error on the 500 path logs no message body.

Postgres quotes the failing row (`DETAIL: Failing row contains (...)`) or the rejected input in
its error text, and SQLAlchemy appends the bound parameters. The response envelope never carried
either; these tests pin that the `http.unhandled_exception` log line does not either.
"""

import json
from collections.abc import Callable
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.persistence.db import DbSession

Logs = Callable[[], list[dict[str, Any]]]

BODY = "SENTINEL-HTTP-BODY Assalam o alaikum, fee details please"


def add_probe_routes(app: FastAPI) -> None:
    @app.get("/probe/check-violation")
    def check_violation(db: DbSession) -> None:
        db.execute(text("CREATE TEMP TABLE probe_bodies (body text NOT NULL CHECK (length(body) < 10))"))
        db.execute(text("INSERT INTO probe_bodies (body) VALUES (:body)"), {"body": BODY})

    @app.get("/probe/data-error")
    def data_error(db: DbSession) -> None:
        db.execute(text("SELECT CAST(:body AS integer)"), {"body": BODY})


@pytest.mark.parametrize(("path", "sqlstate"), [("/probe/check-violation", "23514"), ("/probe/data-error", "22P02")])
def test_unhandled_database_error_logs_no_row_values_or_parameters(
    app: FastAPI, json_logs: Logs, path: str, sqlstate: str
) -> None:
    add_probe_routes(app)
    response = TestClient(app, raise_server_exceptions=False).get(path)
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "INTERNAL_ERROR"
    entries = json_logs()
    logged = json.dumps(entries)
    assert "SENTINEL-HTTP-BODY" not in logged and "Assalam" not in logged
    [unhandled] = [e for e in entries if e["event"] == "http.unhandled_exception"]
    trace = unhandled["error"]["traceback"]
    assert unhandled["error"]["class"] in {"IntegrityError", "DataError"}
    assert f"sqlstate={sqlstate}" in trace and "[database error text withheld]" in trace
    assert "[parameters" not in trace and "DETAIL" not in trace
    if sqlstate == "23514":
        assert "constraint=probe_bodies_body_check" in trace and "table=probe_bodies" in trace
