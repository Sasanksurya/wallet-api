import os

from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StrictInt

from .service import Wallet, WalletError

Amount = StrictInt  # floats and strings are rejected, not coerced


class NewAccount(BaseModel):
    name: str | None = None


class DepositIn(BaseModel):
    amount_paise: Amount = Field(gt=0, le=10**12)


class TransferIn(BaseModel):
    from_account: str
    to_account: str
    amount_paise: Amount = Field(gt=0, le=10**12)


def create_app(db_path=None):
    wallet = Wallet(db_path or os.environ.get("WALLET_DB", "wallet.db"))
    app = FastAPI(title="Wallet API")

    @app.exception_handler(WalletError)
    async def wallet_error(_: Request, exc: WalletError):
        return JSONResponse(status_code=exc.status, content={"error": exc.code, "message": exc.message})

    @app.post("/accounts", status_code=201)
    def create_account(body: NewAccount | None = None):
        return wallet.create_account(body.name if body else None)

    @app.get("/accounts/{account_id}")
    def get_account(account_id: str):
        return wallet.get_account(account_id)

    @app.post("/accounts/{account_id}/deposits", status_code=201)
    def deposit(account_id: str, body: DepositIn, idempotency_key: str | None = Header(default=None)):
        return wallet.deposit(account_id, body.amount_paise, idempotency_key)

    @app.post("/transfers", status_code=201)
    def transfer(body: TransferIn, idempotency_key: str | None = Header(default=None)):
        return wallet.transfer(body.from_account, body.to_account, body.amount_paise, idempotency_key)

    return app

