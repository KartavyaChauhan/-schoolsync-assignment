from __future__ import annotations

import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

from schoolsync.config import Settings
from schoolsync.main import create_app

TEST_DB = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql://schoolsync:schoolsync@localhost:5432/schoolsync_test",
)
GV_KEY = "gv_live_7f3a9c51e2"
SR_KEY = "sr_live_2b81d4a6f0"


@pytest.fixture(scope="module")
def client():
    settings = Settings(database_url=TEST_DB, test_database_url=TEST_DB)
    app = create_app(settings)
    with TestClient(app) as tc:
        yield tc


def _insert_raw(dataset: str, tenant: str, rows: list[dict], source_file: str = "int_test.csv") -> None:
    with psycopg.connect(TEST_DB, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO raw_records (tenant_id, dataset, source_file, source_row, row_data) VALUES (%s,%s,%s,%s,%s)",
                [(tenant, dataset, source_file, idx, Jsonb(r)) for idx, r in enumerate(rows, 1)],
            )


def _wait_build(client: TestClient, tenant: str, key: str, dataset: str, version: int) -> dict:
    r = client.post(
        f"/v1/tenants/{tenant}/datasets/{dataset}/builds",
        headers={"X-Api-Key": key},
        json={"version": version},
    )
    assert r.status_code == 202, r.text
    job_id = r.json()["job_id"]
    for _ in range(100):
        jr = client.get(f"/v1/tenants/{tenant}/jobs/{job_id}", headers={"X-Api-Key": key})
        assert jr.status_code == 200
        job = jr.json()
        if job["status"] in ("succeeded", "failed"):
            return job
        time.sleep(0.05)
    raise AssertionError("Build timed out")


def test_hostile_column_names_do_no_harm(client: TestClient):
    ds = f"zz_hostile_{uuid.uuid4().hex[:8]}"
    hostile_col = 'marks; DROP TABLE raw_records; -- "'
    _insert_raw(
        ds,
        "green_valley",
        [
            {"ID": "S1", hostile_col: "42"},
            {"ID": "S2", hostile_col: "58"},
        ],
    )
    res = client.post(
        "/v1/tenants/green_valley/suggestions",
        headers={"X-Api-Key": GV_KEY},
        json={
            "dataset": ds,
            "columns": [
                {"source_name": "ID", "meaning": "student_id", "type": "text", "can_be_empty": False, "part_of_id": True},
                {"source_name": hostile_col, "meaning": "marks", "type": "integer", "can_be_empty": False, "part_of_id": False},
            ],
        },
    )
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["decision"] == "approved"
    job = _wait_build(client, "green_valley", GV_KEY, ds, body["version"])
    assert job["status"] == "succeeded" and job["rows_loaded"] == 2

    rows_resp = client.get(
        f"/v1/tenants/green_valley/datasets/{ds}/rows",
        headers={"X-Api-Key": GV_KEY},
    )
    assert rows_resp.status_code == 200
    assert [r["marks"] for r in rows_resp.json()["rows"]] == [42, 58]


def test_tenant_isolation_and_tenant_mismatch(client: TestClient):
    ds = f"zz_iso_{uuid.uuid4().hex[:8]}"
    _insert_raw(ds, "green_valley", [{"ID": "S1"}])

    # Body tenant_id mismatch -> 422
    r422 = client.post(
        "/v1/tenants/green_valley/suggestions",
        headers={"X-Api-Key": GV_KEY},
        json={
            "tenant_id": "sunrise",
            "dataset": ds,
            "columns": [{"source_name": "ID", "meaning": "student_id", "type": "text", "can_be_empty": False, "part_of_id": True}],
        },
    )
    assert r422.status_code == 422

    # Sunrise key querying green_valley dataset -> 404
    r404 = client.get(f"/v1/tenants/green_valley/datasets/{ds}/versions", headers={"X-Api-Key": SR_KEY})
    assert r404.status_code == 404


def test_join_validation_errors(client: TestClient):
    ds1 = f"zz_j1_{uuid.uuid4().hex[:8]}"
    ds2 = f"zz_j2_{uuid.uuid4().hex[:8]}"
    _insert_raw(ds1, "green_valley", [{"ID": "1", "M": "10"}])
    _insert_raw(ds2, "green_valley", [{"ID": "1", "M": "10"}])

    s1 = client.post(
        "/v1/tenants/green_valley/suggestions",
        headers={"X-Api-Key": GV_KEY},
        json={
            "dataset": ds1,
            "columns": [
                {"source_name": "ID", "meaning": "student_id", "type": "text", "can_be_empty": False, "part_of_id": True},
                {"source_name": "M", "meaning": "marks", "type": "integer", "can_be_empty": False, "part_of_id": False},
            ],
        },
    ).json()
    s2 = client.post(
        "/v1/tenants/green_valley/suggestions",
        headers={"X-Api-Key": GV_KEY},
        json={
            "dataset": ds2,
            "columns": [
                {"source_name": "ID", "meaning": "student_id", "type": "integer", "can_be_empty": False, "part_of_id": True},
            ],
        },
    ).json()

    _wait_build(client, "green_valley", GV_KEY, ds1, s1["version"])
    _wait_build(client, "green_valley", GV_KEY, ds2, s2["version"])

    # Type mismatch (text vs integer) -> 422
    r = client.post(
        "/v1/tenants/green_valley/joins/check",
        headers={"X-Api-Key": GV_KEY},
        json={"left": {"dataset": ds1, "column": "student_id"}, "right": {"dataset": ds2, "column": "student_id"}},
    )
    assert r.status_code == 422

    # Missing column -> 422
    r2 = client.post(
        "/v1/tenants/green_valley/joins/check",
        headers={"X-Api-Key": GV_KEY},
        json={"left": {"dataset": ds1, "column": "marks"}, "right": {"dataset": ds2, "column": "marks"}},
    )
    assert r2.status_code == 422


def test_bonus_activate_checks_and_rollback(client: TestClient):
    ds = f"zz_bon_{uuid.uuid4().hex[:8]}"
    _insert_raw(
        ds,
        "green_valley",
        [
            {"ID": "S1", "M": "10"},
            {"ID": "S2", "M": "20"},
        ],
    )
    v1 = client.post(
        "/v1/tenants/green_valley/suggestions",
        headers={"X-Api-Key": GV_KEY},
        json={
            "dataset": ds,
            "columns": [
                {"source_name": "ID", "meaning": "student_id", "type": "text", "can_be_empty": False, "part_of_id": True},
                {"source_name": "M", "meaning": "marks", "type": "integer", "can_be_empty": False, "part_of_id": False},
            ],
        },
    ).json()["version"]

    # Activate v1 (builds automatically if not yet built)
    a1 = client.post(f"/v1/tenants/green_valley/datasets/{ds}/versions/{v1}/activate", headers={"X-Api-Key": GV_KEY})
    assert a1.status_code == 200 and a1.json()["active_version"] == v1

    # Add a row with decimal mark in a new source file -> v2 widens integer -> decimal without losing v1 rows or changing v1 sums
    _insert_raw(ds, "green_valley", [{"ID": "S3", "M": "15.5"}], source_file="int_test_2.csv")
    v2 = client.post(
        "/v1/tenants/green_valley/suggestions",
        headers={"X-Api-Key": GV_KEY},
        json={
            "dataset": ds,
            "columns": [
                {"source_name": "ID", "meaning": "student_id", "type": "text", "can_be_empty": False, "part_of_id": True},
                {"source_name": "M", "meaning": "marks", "type": "decimal", "can_be_empty": False, "part_of_id": False},
            ],
        },
    ).json()["version"]

    # Concurrent reads during activate + rollback must never fail or mix versions
    errors = []

    def reader_loop():
        for _ in range(15):
            r = client.get(f"/v1/tenants/green_valley/datasets/{ds}/rows", headers={"X-Api-Key": GV_KEY})
            if r.status_code != 200:
                errors.append((r.status_code, r.text))
            else:
                body = r.json()
                if body["version"] == v1 and len(body["rows"]) != 2:
                    errors.append(("v1_mismatch", len(body["rows"])))
                if body["version"] == v2 and len(body["rows"]) != 3:
                    errors.append(("v2_mismatch", len(body["rows"])))

    with ThreadPoolExecutor(max_workers=2) as pool:
        fut = pool.submit(reader_loop)
        a2 = client.post(f"/v1/tenants/green_valley/datasets/{ds}/versions/{v2}/activate", headers={"X-Api-Key": GV_KEY})
        assert a2.status_code == 200 and a2.json()["active_version"] == v2
        rb = client.post(f"/v1/tenants/green_valley/datasets/{ds}/versions/{v2}/rollback", headers={"X-Api-Key": GV_KEY})
        assert rb.status_code == 200 and rb.json()["active_version"] == v1
        fut.result()

    assert errors == []

    # Now create v3 that changes M to empty_values=["20"] with can_be_empty=False -> rejects S2 -> activate MUST refuse (409)
    s3 = client.post(
        "/v1/tenants/green_valley/suggestions",
        headers={"X-Api-Key": GV_KEY},
        json={
            "dataset": ds,
            "columns": [
                {"source_name": "ID", "meaning": "student_id", "type": "text", "can_be_empty": False, "part_of_id": True},
                {"source_name": "M", "meaning": "marks", "type": "decimal", "can_be_empty": False, "part_of_id": False, "empty_values": ["20"]},
            ],
        },
    ).json()
    # Approve won't pass because not_empty fails, so instead test via numeric sum change or can_be_empty=True with empty_values=["20"]
    # Wait: if can_be_empty=True and empty_values=["20"], S2 loads with marks=NULL so sum changes (30 != 10)!
    v3_resp = client.post(
        "/v1/tenants/green_valley/suggestions",
        headers={"X-Api-Key": GV_KEY},
        json={
            "dataset": ds,
            "columns": [
                {"source_name": "ID", "meaning": "student_id", "type": "text", "can_be_empty": False, "part_of_id": True},
                {"source_name": "M", "meaning": "marks", "type": "decimal", "can_be_empty": True, "part_of_id": False, "empty_values": ["20"]},
            ],
        },
    ).json()
    v3 = client.post(
        f"/v1/tenants/green_valley/suggestions/{v3_resp['suggestion_id']}/approve",
        headers={"X-Api-Key": GV_KEY},
        json={"approved_by": "test"},
    ).json()["version"]
    a3 = client.post(f"/v1/tenants/green_valley/datasets/{ds}/versions/{v3}/activate", headers={"X-Api-Key": GV_KEY})
    assert a3.status_code == 409
