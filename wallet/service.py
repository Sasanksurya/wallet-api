"""Wallet logic. All money is integer paise. All state lives in SQLite.

Every operation runs inside one BEGIN IMMEDIATE transaction, so SQLite
serialises writers and a check-then-update can never interleave with another.
"""
import contextlib
import hashlib
import json
import sqlite3
import uuid

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id TEXT PRIMARY KEY,
    name TEXT,
    balance INTEGER NOT NULL DEFAULT 0 CHECK (balance >= 0)
);
-- Append-only ledger: balance == SUM(delta) per account. Used to verify
-- that money never appears or disappears.
CREATE TABLE IF NOT EXISTS ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,            -- 'deposit' | 'transfer_out' | 'transfer_in'
    account_id TEXT NOT NULL REFERENCES accounts(id),
    delta INTEGER NOT NULL,
    transfer_id TEXT
);
CREATE TABLE IF NOT EXISTS idempotency_keys (
    key TEXT PRIMARY KEY,
    request_hash TEXT NOT NULL,
    response TEXT NOT NULL
);
"""


class WalletError(Exception):
    status = 400
    code = "error"

    def __init__(self, message):
        super().__init__(message)
        self.message = message


class AccountNotFound(WalletError):
    status, code = 404, "account_not_found"


class InsufficientFunds(WalletError):
    status, code = 422, "insufficient_funds"


class InvalidTransfer(WalletError):
    status, code = 422, "invalid_transfer"


class IdempotencyConflict(WalletError):
    status, code = 409, "idempotency_key_reused"


class Wallet:
    def __init__(self, path="wallet.db"):
        self.path = path
        conn = sqlite3.connect(self.path)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(SCHEMA)
        conn.commit()
        conn.close()

    @contextlib.contextmanager
    def _tx(self):
        conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    # --- idempotency -------------------------------------------------------
    @staticmethod
    def _hash(op, payload):
        raw = json.dumps([op, payload], sort_keys=True)
        return hashlib.sha256(raw.encode()).hexdigest()

    def _run(self, c, key, op, payload, fn):
        """Run fn once per idempotency key. Only successes are remembered, so a
        refused transfer can be retried with the same key after a deposit."""
        if key is None:
            return fn(c)
        h = self._hash(op, payload)
        row = c.execute(
            "SELECT request_hash, response FROM idempotency_keys WHERE key=?", (key,)
        ).fetchone()
        if row:
            if row[0] != h:
                raise IdempotencyConflict("Idempotency-Key was used with a different request")
            return json.loads(row[1])
        result = fn(c)
        c.execute(
            "INSERT INTO idempotency_keys (key, request_hash, response) VALUES (?,?,?)",
            (key, h, json.dumps(result)),
        )
        return result

    # --- helpers -----------------------------------------------------------
    @staticmethod
    def _balance(c, account_id):
        row = c.execute("SELECT balance FROM accounts WHERE id=?", (account_id,)).fetchone()
        if row is None:
            raise AccountNotFound(f"account {account_id} not found")
        return row[0]

    # --- operations --------------------------------------------------------
    def create_account(self, name=None):
        account_id = uuid.uuid4().hex[:12]
        with self._tx() as c:
            c.execute("INSERT INTO accounts (id, name) VALUES (?,?)", (account_id, name))
        return {"id": account_id, "name": name, "balance_paise": 0}

    def get_account(self, account_id):
        with self._tx() as c:
            bal = self._balance(c, account_id)
            name = c.execute("SELECT name FROM accounts WHERE id=?", (account_id,)).fetchone()[0]
        return {"id": account_id, "name": name, "balance_paise": bal}

    def deposit(self, account_id, amount, key=None):
        def fn(c):
            self._balance(c, account_id)  # 404 if missing
            c.execute("UPDATE accounts SET balance = balance + ? WHERE id=?", (amount, account_id))
            c.execute(
                "INSERT INTO ledger (kind, account_id, delta) VALUES ('deposit',?,?)",
                (account_id, amount),
            )
            return {"id": account_id, "balance_paise": self._balance(c, account_id)}

        with self._tx() as c:
            return self._run(c, key, "deposit", [account_id, amount], fn)

    def transfer(self, from_id, to_id, amount, key=None):
        def fn(c):
            if from_id == to_id:
                raise InvalidTransfer("cannot transfer to the same account")
            self._balance(c, from_id)
            self._balance(c, to_id)
            # The balance check and the debit are ONE statement: no gap in
            # which another writer could spend the same money.
            cur = c.execute(
                "UPDATE accounts SET balance = balance - ? WHERE id=? AND balance >= ?",
                (amount, from_id, amount),
            )
            if cur.rowcount != 1:
                raise InsufficientFunds("balance too low for this transfer")
            c.execute("UPDATE accounts SET balance = balance + ? WHERE id=?", (amount, to_id))
            tid = uuid.uuid4().hex
            c.executemany(
                "INSERT INTO ledger (kind, account_id, delta, transfer_id) VALUES (?,?,?,?)",
                [("transfer_out", from_id, -amount, tid), ("transfer_in", to_id, amount, tid)],
            )
            return {
                "transfer_id": tid,
                "from_account": {"id": from_id, "balance_paise": self._balance(c, from_id)},
                "to_account": {"id": to_id, "balance_paise": self._balance(c, to_id)},
                "amount_paise": amount,
            }

        with self._tx() as c:
            return self._run(c, key, "transfer", [from_id, to_id, amount], fn)

    def audit(self):
        """Consistency check: returns (total_balances, total_deposited, mismatched_accounts)."""
        with self._tx() as c:
            total = c.execute("SELECT COALESCE(SUM(balance),0) FROM accounts").fetchone()[0]
            deposited = c.execute(
                "SELECT COALESCE(SUM(delta),0) FROM ledger WHERE kind='deposit'"
            ).fetchone()[0]
            bad = c.execute(
                """SELECT a.id FROM accounts a
                   WHERE a.balance != (SELECT COALESCE(SUM(delta),0) FROM ledger WHERE account_id=a.id)"""
            ).fetchall()
        return total, deposited, [r[0] for r in bad]
