import os
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from database import Base, get_db
from server import app

TEST_DB = "sqlite:///./test_taxi.db"
engine_t = create_engine(TEST_DB, connect_args={"check_same_thread": False})
SessionT = sessionmaker(autocommit=False, autoflush=False, bind=engine_t)


def override_db():
    db = SessionT()
    try:
        yield db
    finally:
        db.close()


app.dependency_overrides[get_db] = override_db


@pytest.fixture(scope="session", autouse=True)
def setup_db():
    Base.metadata.drop_all(bind=engine_t)
    Base.metadata.create_all(bind=engine_t)
    yield
    Base.metadata.drop_all(bind=engine_t)
    engine_t.dispose()
    if os.path.exists("./test_taxi.db"):
        os.remove("./test_taxi.db")


@pytest.fixture(scope="session")
def client():
    return TestClient(app)


def auth_hdr(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture(scope="session")
def tokens(client):
    accounts = [
        {"login": "pass_user", "password": "password123", "account_type": "client"},
        {"login": "driver_one", "password": "password123", "account_type": "driver"},
        {"login": "driver_two", "password": "password123", "account_type": "driver"},
    ]
    res = {}
    for acc in accounts:
        r = client.post("/api/auth/register", json=acc)
        assert r.status_code == 200
        res[acc["login"]] = r.json()["access_token"]
    return res


def test_auth_flow(client):
    r = client.post("/api/auth/register", json={"login": "demo_user", "password": "pass123", "account_type": "client"})
    assert r.status_code == 200

    bad = client.post("/api/auth/login", json={"login": "demo_user", "password": "wrong"})
    assert bad.status_code == 401

    ok = client.post("/api/auth/login", json={"login": "demo_user", "password": "pass123"})
    assert ok.status_code == 200


def test_negative_fare_validation(client, tokens):
    r = client.post(
        "/api/rides",
        json={"pickup_address": "Центр", "dropoff_address": "Вокзал", "fare": -50},
        headers=auth_hdr(tokens["pass_user"]),
    )
    assert r.status_code == 422


def test_roles_and_workflow_with_ws(client, tokens):
    c_hdr = auth_hdr(tokens["pass_user"])
    d1_hdr = auth_hdr(tokens["driver_one"])
    d2_hdr = auth_hdr(tokens["driver_two"])

    forbidden = client.post(
        "/api/rides",
        json={"pickup_address": "А", "dropoff_address": "Б", "fare": 300},
        headers=d1_hdr,
    )
    assert forbidden.status_code == 403

    with client.websocket_connect(f"/ws?token={tokens['driver_one']}") as ws:
        ride = client.post(
            "/api/rides",
            json={"pickup_address": "Мира 10", "dropoff_address": "Парк", "fare": 500, "comment": "С багажом"},
            headers=c_hdr,
        ).json()
        ride_id = ride["ride_id"]

        event = ws.receive_json()
        assert event["type"] == "ride_published"
        assert event["payload"]["id"] == ride_id

    assert client.post(f"/api/rides/{ride_id}/bids", json={"proposed_fare": 480, "arrival_minutes": 4}, headers=d1_hdr).status_code == 200
    assert client.post(f"/api/rides/{ride_id}/bids", json={"proposed_fare": 450, "arrival_minutes": 3}, headers=d1_hdr).status_code == 400
    assert client.post(f"/api/rides/{ride_id}/bids", json={"proposed_fare": 520, "arrival_minutes": 6}, headers=d2_hdr).status_code == 200

    history = client.get("/api/rides/client-history", headers=c_hdr).json()
    current = next(x for x in history if x["id"] == ride_id)
    bid = next(b for b in current["bids"] if b["driver_login"] == "driver_one")

    assert client.post(f"/api/rides/{ride_id}/confirm-bid/{bid['id']}", headers=c_hdr).status_code == 200
    assert client.post(f"/api/rides/{ride_id}/finish", headers=d1_hdr).status_code == 200
