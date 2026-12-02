# Wallet API

A small wallet service: accounts hold a balance in **paise** (integers, never floats); money moves between accounts. FastAPI + SQLite.

## Run

```bash
pip install -r requirements.txt
uvicorn wallet.main:create_app --factory      # http://127.0.0.1:8000/docs
pytest -q                                      # tests
```
Data is stored in `wallet.db` (override with `WALLET_DB=/path/to.db`), so it survives restarts.

## API

| Method | Path | Body |
|---|---|---|
| POST | `/accounts` | `{"name": "optional"}` |
| GET | `/accounts/{id}` | |
| POST | `/accounts/{id}/deposits` | `{"amount_paise": 5000}` |
| POST | `/transfers` | `{"from_account": "...", "to_account": "...", "amount_paise": 1000}` |

Deposits and transfers accept an optional `Idempotency-Key` header. Errors return `{"error": code, "message": ...}`:
404 unknown account, 422 invalid amount / insufficient funds / same-account transfer, 409 key reused with a different request.

```bash
curl -X POST localhost:8000/accounts
curl -X POST localhost:8000/accounts/<id>/deposits -H 'content-type: application/json' -d '{"amount_paise": 5000}'
```

## How correctness is handled

- Every operation runs in one `BEGIN IMMEDIATE` SQLite transaction, so writers are serialised.
- The balance check and debit are a single `UPDATE ... WHERE balance >= amount`; a `CHECK (balance >= 0)` constraint is a second backstop.
- An append-only `ledger` records every balance change. `Wallet.audit()` checks that total balances equal total deposits and that each balance equals its ledger sum; the concurrency test uses it.
- Idempotency keys are stored in the same transaction as the money movement, so a crash can't apply one without the other. Only successful results are remembered.

## What I'd change

Money movement is safe, but SQLite allows a single writer at a time, so throughput is limited. With more time I'd move to Postgres with row-level locks (locking accounts in a fixed id order to avoid deadlocks) and add expiry for old idempotency keys.
