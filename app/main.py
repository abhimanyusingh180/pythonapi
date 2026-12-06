from __future__ import annotations

from typing import Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import JSONResponse

from app.config import settings
from app.mock_upstream import MockUpstreamService
from app.models import (
    MockBehavior,
    OrderCreateRequest,
    OrderCreateResponse,
    OrderStatusResponse,
    TransactionRecord,
    TransactionStatus,
)
from app.retry_handler import execute_with_retry
from app.transaction_store import TransactionStore

app = FastAPI(
    title="Order Middleware Mock API",
    version="1.0.0",
    description=(
        "Mock middleware service for order creation and order status lookups. "
        "Includes retry handling for configurable upstream status codes and "
        "failed-transaction tracking with manual retry."
    ),
)

upstream = MockUpstreamService()
store = TransactionStore(settings.failed_transactions_file)


@app.get("/health")
def health() -> dict:
    return {
        "status": "ok",
        "service": "order-middleware-mock",
        "retry_status_codes": settings.retry_status_codes,
        "max_retries": settings.max_retries,
    }


def _is_retryable_status(status_code: Optional[int]) -> bool:
    return status_code is not None and status_code in settings.retry_status_codes


def _record_failure(
    record: TransactionRecord,
    *,
    attempts: int,
    status_code: Optional[int],
    error: Optional[str],
    response: Optional[dict],
) -> TransactionRecord:
    record.attempts = attempts
    record.last_status_code = status_code
    record.last_error = error
    record.response = response
    record.status = TransactionStatus.FAILED
    return store.save(record)


def _record_success(
    record: TransactionRecord,
    *,
    attempts: int,
    status_code: int,
    response: Optional[dict],
) -> TransactionRecord:
    record.attempts = attempts
    record.last_status_code = status_code
    record.last_error = None
    record.response = response
    record.status = TransactionStatus.SUCCESS
    return store.save(record)


@app.post("/api/orders", response_model=OrderCreateResponse, status_code=201)
def create_order(request: OrderCreateRequest):
    """Create an order through the middleware.

    The middleware forwards the request to the (mock) upstream order service.
    If the upstream returns a configured retryable status code (e.g. 429, 500,
    502, 503, 504), the request is retried with exponential backoff.
    If all attempts fail, the transaction is stored as FAILED for later retry.
    """
    record = TransactionRecord(
        operation="create_order",
        payload=request.model_dump(),
        status=TransactionStatus.PENDING,
    )
    store.save(record)

    simulation_key = record.transaction_id

    def operation():
        return upstream.create_order(request, simulation_key=simulation_key)

    result, attempts, last_error = execute_with_retry(
        operation, settings=settings, operation_name="create_order"
    )

    if result.ok:
        _record_success(
            record,
            attempts=attempts,
            status_code=result.status_code,
            response=result.body,
        )
        return OrderCreateResponse(
            success=True,
            order=result.body,
            transaction_id=record.transaction_id,
            attempts=attempts,
            message="Order created successfully.",
        )

    _record_failure(
        record,
        attempts=attempts,
        status_code=result.status_code,
        error=last_error,
        response=result.body if isinstance(result.body, dict) else None,
    )

    return JSONResponse(
        status_code=502,
        content=OrderCreateResponse(
            success=False,
            order=None,
            transaction_id=record.transaction_id,
            attempts=attempts,
            message=(
                f"Order creation failed after {attempts} attempt(s): {last_error}. "
                f"Transaction recorded as FAILED and can be retried via "
                f"POST /api/transactions/{record.transaction_id}/retry."
            ),
        ).model_dump(),
    )


def _get_order_status_internal(
    order_id: str, mock: Optional[MockBehavior] = None
) -> OrderStatusResponse | JSONResponse:
    record = TransactionRecord(
        operation="get_order_status",
        payload={
            "order_id": order_id,
            "mock": mock.model_dump() if mock else None,
        },
        status=TransactionStatus.PENDING,
    )
    store.save(record)

    def operation():
        return upstream.get_order_status(order_id, mock=mock)

    result, attempts, last_error = execute_with_retry(
        operation, settings=settings, operation_name="get_order_status"
    )

    if result.ok:
        body = result.body or {}
        _record_success(
            record,
            attempts=attempts,
            status_code=result.status_code,
            response=body,
        )
        return OrderStatusResponse(
            success=True,
            order_id=order_id,
            status=body.get("status"),
            transaction_id=record.transaction_id,
            attempts=attempts,
            message="Order status fetched successfully.",
            order=body.get("order"),
        )

    _record_failure(
        record,
        attempts=attempts,
        status_code=result.status_code,
        error=last_error,
        response=result.body if isinstance(result.body, dict) else None,
    )

    status_code = 404 if result.status_code == 404 else 502
    return JSONResponse(
        status_code=status_code,
        content=OrderStatusResponse(
            success=False,
            order_id=order_id,
            status=None,
            transaction_id=record.transaction_id,
            attempts=attempts,
            message=(
                f"Order status lookup failed after {attempts} attempt(s): {last_error}. "
                f"Transaction recorded as FAILED."
            ),
            order=None,
        ).model_dump(),
    )


@app.get("/api/orders/{order_id}/status", response_model=OrderStatusResponse)
def get_order_status(
    order_id: str,
    fail_with_status: Optional[int] = Query(
        default=None,
        description="Testing only: simulate upstream status code failure.",
    ),
    fail_times: int = Query(
        default=0,
        ge=0,
        description="Testing only: number of times to simulate failure before success.",
    ),
):
    """Fetch order status through the middleware with retry handling."""
    mock = None
    if fail_with_status is not None:
        mock = MockBehavior(fail_with_status=fail_with_status, fail_times=fail_times)
    return _get_order_status_internal(order_id=order_id, mock=mock)


@app.get("/api/orders/{order_id}", response_model=OrderStatusResponse)
def get_order(order_id: str):
    """Convenience endpoint to fetch order details/status."""
    return _get_order_status_internal(order_id=order_id, mock=None)


@app.get("/api/transactions")
def list_transactions(
    status: Optional[TransactionStatus] = Query(default=None),
):
    """List tracked transactions, optionally filtered by status."""
    records = store.list(status=status)
    return {"count": len(records), "transactions": [r.model_dump() for r in records]}


@app.get("/api/transactions/failed")
def list_failed_transactions():
    """List failed transactions that may be retried."""
    records = store.list_failed()
    return {"count": len(records), "transactions": [r.model_dump() for r in records]}


def _retry_record(record: TransactionRecord):
    """Internal helper to retry a single failed/pending transaction."""
    if record.operation == "create_order":
        request = OrderCreateRequest.model_validate(record.payload)
        simulation_key = record.transaction_id

        def operation():
            return upstream.create_order(request, simulation_key=simulation_key)

        result, attempts, last_error = execute_with_retry(
            operation, settings=settings, operation_name="create_order"
        )
        total_attempts = record.attempts + attempts

        if result.ok:
            updated = _record_success(
                record,
                attempts=total_attempts,
                status_code=result.status_code,
                response=result.body,
            )
            return True, attempts, updated

        updated = _record_failure(
            record,
            attempts=total_attempts,
            status_code=result.status_code,
            error=last_error,
            response=result.body if isinstance(result.body, dict) else None,
        )
        return False, attempts, updated

    if record.operation == "get_order_status":
        payload = record.payload
        order_id = payload.get("order_id")
        mock_payload = payload.get("mock")
        mock = MockBehavior.model_validate(mock_payload) if mock_payload else None
        if not order_id:
            raise HTTPException(status_code=400, detail="Invalid transaction payload: missing order_id")

        def operation():
            return upstream.get_order_status(order_id, mock=mock)

        result, attempts, last_error = execute_with_retry(
            operation, settings=settings, operation_name="get_order_status"
        )
        total_attempts = record.attempts + attempts

        if result.ok:
            updated = _record_success(
                record,
                attempts=total_attempts,
                status_code=result.status_code,
                response=result.body,
            )
            return True, attempts, updated

        updated = _record_failure(
            record,
            attempts=total_attempts,
            status_code=result.status_code,
            error=last_error,
            response=result.body if isinstance(result.body, dict) else None,
        )
        return False, attempts, updated

    raise HTTPException(
        status_code=400,
        detail=f"Unsupported operation type: {record.operation}",
    )


@app.post("/api/transactions/{transaction_id}/retry")
def retry_transaction(transaction_id: str):
    """Retry a previously failed transaction.

    Retries are allowed for failed transactions. This is especially useful when the
    original failure was caused by a retryable upstream status code (e.g. 503) but
    retries were exhausted at the time.
    """
    record = store.get(transaction_id)
    if record is None:
        raise HTTPException(status_code=404, detail="Transaction not found")

    if record.status == TransactionStatus.SUCCESS:
        return {
            "success": True,
            "message": "Transaction already succeeded; no retry needed.",
            "transaction": record.model_dump(),
        }

    if record.status not in {TransactionStatus.FAILED, TransactionStatus.PENDING}:
        raise HTTPException(
            status_code=409,
            detail=f"Transaction in status {record.status} cannot be retried.",
        )

    record.status = TransactionStatus.RETRYING
    store.save(record)

    ok, attempts, updated = _retry_record(record)
    if ok:
        return {
            "success": True,
            "message": "Transaction retried successfully.",
            "transaction": updated.model_dump(),
        }

    return JSONResponse(
        status_code=502,
        content={
            "success": False,
            "message": f"Retry failed after {attempts} attempt(s): {updated.last_error}",
            "transaction": updated.model_dump(),
        },
    )


@app.post("/api/transactions/retry-all")
def retry_all_failed_transactions(
    only_retryable_status_codes: bool = Query(
        default=True,
        description=(
            "When true, only retry failed transactions whose last status code is in "
            "the configured retry status codes."
        ),
    ),
):
    """Retry all failed transactions.

    By default, only retries transactions that failed with a configured retryable
    status code (e.g. 408/429/5xx). Set only_retryable_status_codes=false to
    attempt all failed transactions.
    """
    failed = store.list_failed()
    results = []
    retried = 0
    skipped = 0

    for record in failed:
        if only_retryable_status_codes and not _is_retryable_status(record.last_status_code):
            skipped += 1
            results.append(
                {
                    "transaction_id": record.transaction_id,
                    "skipped": True,
                    "reason": (
                        f"Last status code {record.last_status_code} is not in configured "
                        f"retry_status_codes {settings.retry_status_codes}."
                    ),
                }
            )
            continue

        # Mark as retrying then retry.
        record.status = TransactionStatus.RETRYING
        store.save(record)
        ok, attempts, updated = _retry_record(record)
        retried += 1
        results.append(
            {
                "transaction_id": record.transaction_id,
                "skipped": False,
                "success": ok,
                "attempts": attempts,
                "transaction": updated.model_dump(),
            }
        )

    return {
        "total_failed": len(failed),
        "retried": retried,
        "skipped": skipped,
        "results": results,
    }
