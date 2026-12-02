import random
import threading

import pytest
from fastapi.testclient import TestClient

from wallet.main import create_app
from wallet.service import InsufficientFunds, Wallet


@pytest.fixture
def client(tmp_path):
    return TestClient(create_app(str(tmp_path / "w.db")))


def make_account(client, deposit=0):
    acc = client.post("/accounts", json={}).json()
    if deposit:
        client.post(f"/accounts/{acc['id']}/deposits", json={"amount_paise": deposit})
    return acc["id"]


def balance(client, acc):
    return client.get(f"/accounts/{acc}").json()["balance_paise"]


# --- the two required tests -------------------------------------------------
def test_transfer_succeeds(client):
    a, b = make_account(client, 10_000), make_account(client)
    r = client.post("/transfers", json={"from_account": a, "to_account": b, "amount_paise": 2_500})
    assert r.status_code == 201
    assert balance(client, a) == 7_500
    assert balance(client, b) == 2_500


def test_transfer_refused_when_balance_too_low(client):
    a, b = make_account(client, 1_000), make_account(client)
    r = client.post("/transfers", json={"from_account": a, "to_account": b, "amount_paise": 1_001})
    assert r.status_code == 422
    assert r.json()["error"] == "insufficient_funds"
    assert balance(client, a) == 1_000  # untouched
    assert balance(client, b) == 0


# --- extra input checks -----------------------------------------------------
@pytest.mark.parametrize("amount", [0, -5, 1.5, "100", True])
def test_bad_amounts_rejected(client, amount):
    a = make_account(client, 100)
    assert client.post(f"/accounts/{a}/deposits", json={"amount_paise": amount}).status_code == 422


def test_unknown_account_and_self_transfer(client):
    a = make_account(client, 100)
    assert client.get("/accounts/nope").status_code == 404
    r = client.post("/transfers", json={"from_account": a, "to_account": a, "amount_paise": 1})
    assert r.status_code == 422


# --- stretch: idempotency ---------------------------------------------------
def test_idempotent_transfer_applies_once(client):
    a, b = make_account(client, 10_000), make_account(client)
    body = {"from_account": a, "to_account": b, "amount_paise": 3_000}
    h = {"Idempotency-Key": "k1"}
    r1 = client.post("/transfers", json=body, headers=h)
    r2 = client.post("/transfers", json=body, headers=h)
    assert r1.json() == r2.json()
    assert balance(client, a) == 7_000 and balance(client, b) == 3_000


def test_idempotent_deposit_applies_once(client):
    a = make_account(client)
    for _ in range(3):
        client.post(f"/accounts/{a}/deposits", json={"amount_paise": 500}, headers={"Idempotency-Key": "d1"})
    assert balance(client, a) == 500


def test_idempotency_key_reused_with_different_body_is_rejected(client):
    a, b = make_account(client, 10_000), make_account(client)
    h = {"Idempotency-Key": "k2"}
    client.post("/transfers", json={"from_account": a, "to_account": b, "amount_paise": 100}, headers=h)
    r = client.post("/transfers", json={"from_account": a, "to_account": b, "amount_paise": 200}, headers=h)
    assert r.status_code == 409
    assert balance(client, a) == 9_900


# --- stretch: concurrency ---------------------------------------------------
def test_concurrent_transfers_conserve_money(tmp_path):
    w = Wallet(str(tmp_path / "c.db"))
    ids = [w.create_account()["id"] for _ in range(4)]
    for i in ids:
        w.deposit(i, 10_000)
    total_before = 4 * 10_000
    refused, lock = [0], threading.Lock()

    def worker(seed):
        rng = random.Random(seed)
        for _ in range(40):
            src, dst = rng.sample(ids, 2)
            try:
                w.transfer(src, dst, rng.randint(1, 6_000))
            except InsufficientFunds:
                with lock:
                    refused[0] += 1

    threads = [threading.Thread(target=worker, args=(s,)) for s in range(16)]
    [t.start() for t in threads]
    [t.join() for t in threads]

    total, deposited, mismatched = w.audit()
    assert total == total_before == deposited       # nothing created or destroyed
    assert mismatched == []                         # every balance matches its ledger
    assert all(w.get_account(i)["balance_paise"] >= 0 for i in ids)
    assert refused[0] > 0                           # the test did exercise refusals


def test_concurrent_overspend_only_one_wins(tmp_path):
    """Two simultaneous 800-paise transfers from a 1000-paise account: exactly one succeeds."""
    w = Wallet(str(tmp_path / "o.db"))
    a, b = w.create_account()["id"], w.create_account()["id"]
    w.deposit(a, 1_000)
    results = []

    def go():
        try:
            w.transfer(a, b, 800)
            results.append("ok")
        except InsufficientFunds:
            results.append("refused")

    ts = [threading.Thread(target=go) for _ in range(2)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sorted(results) == ["ok", "refused"]
    assert w.get_account(a)["balance_paise"] == 200


# --- stretch: persistence ---------------------------------------------------
def test_data_survives_restart(tmp_path):
    path = str(tmp_path / "p.db")
    w1 = Wallet(path)
    a = w1.create_account("alice")["id"]
    w1.deposit(a, 4_200)
    w2 = Wallet(path)  # "restart": a brand new object on the same file
    assert w2.get_account(a)["balance_paise"] == 4_200
