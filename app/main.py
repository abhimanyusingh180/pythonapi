from __future__ import annotations

import logging
from typing import Optional
from uuid import uuid4

import httpx
from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from app.config import settings
from app.mock_upstream import MockUpstreamService
from app.models import (
    MockBehavior,
    OrderCreateRequest,
    OrderCreateResponse,
    OrderStatusResponse,
    OrderStatusUpdateRequest,
    TransactionRecord,
    TransactionStatus,
)
from app.retry_handler import execute_with_retry
from app.salesforce_client import SalesforceClient
from app.transaction_store import TransactionStore

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logger = logging.getLogger("order-middleware")

app = FastAPI(
    title="Order Middleware Mock API",
    version="2.1.0",
    description=(
        "Mock middleware service for order creation and order status lookups. "
        "Designed for Salesforce/external system integration testing. "
        "Includes API-key auth (optional), idempotency, retry handling for configurable "
        "upstream status codes, failed-transaction tracking, and Salesforce push/webhook callbacks."
    ),
)

upstream = MockUpstreamService()
store = TransactionStore(settings.failed_transactions_file)
salesforce_client = SalesforceClient(settings)


def require_api_key(x_api_key: Optional[str] = Header(default=None, alias="X-API-Key")) -> None:
    """Optional API key auth.

    If API_KEY env var is not set, auth is disabled for local development.
    If set, callers must pass the same value in X-API-Key header.
    """
    if not settings.api_key:
        return
    if x_api_key != settings.api_key:
        raise HTTPException(status_code=401, detail="Invalid or missing API key")


def get_correlation_id(
    x_correlation_id: Optional[str] = Header(default=None, alias="X-Correlation-Id"),
    x_request_id: Optional[str] = Header(default=None, alias="X-Request-Id"),
) -> str:
    return x_correlation_id or x_request_id or str(uuid4())


@app.middleware("http")
async def add_request_context(request: Request, call_next):
    correlation_id = request.headers.get("X-Correlation-Id") or request.headers.get("X-Request-Id") or str(uuid4())
    request.state.correlation_id = correlation_id
    response = await call_next(request)
    response.headers["X-Correlation-Id"] = correlation_id
    return response


@app.get("/health")
def health() -> dict:
    return {
        "status": "ok",
        "service": settings.app_name,
        "version": "2.1.0",
        "retry_status_codes": settings.retry_status_codes,
        "max_retries": settings.max_retries,
        "auth_enabled": bool(settings.api_key),
        "salesforce_callback_mode": settings.salesforce_callback_mode,
        "salesforce_push_configured": salesforce_client.is_configured_for_push(),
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
    resource_id: Optional[str] = None,
) -> TransactionRecord:
    record.attempts = attempts
    record.last_status_code = status_code
    record.last_error = error
    record.response = response
    if resource_id:
        record.resource_id = resource_id
    record.status = TransactionStatus.FAILED
    return store.save(record)


def _record_success(
    record: TransactionRecord,
    *,
    attempts: int,
    status_code: int,
    response: Optional[dict],
    resource_id: Optional[str] = None,
) -> TransactionRecord:
    record.attempts = attempts
    record.last_status_code = status_code
    record.last_error = None
    record.response = response
    if resource_id:
        record.resource_id = resource_id
    record.status = TransactionStatus.SUCCESS
    return store.save(record)


def _send_callback(callback_url: str, payload: dict) -> None:
    """Best-effort callback notification."""
    try:
        with httpx.Client(timeout=settings.callback_timeout_seconds) as client:
            resp = client.post(callback_url, json=payload)
            logger.info("Callback POST %s -> %s", callback_url, resp.status_code)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Callback POST failed for %s: %s", callback_url, exc)


def _push_to_salesforce(order: dict, event_type: str, correlation_id: str) -> None:
    """Best-effort push to Salesforce (Platform Event / direct update)."""
    try:
        result = salesforce_client.push_order_status_update(
            order=order,
            correlation_id=correlation_id,
            event_type=event_type,
        )
        logger.info("Salesforce push result: %s", result)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Salesforce push failed: %s", exc)


def _build_order_callback_payload(order: dict, event_type: str, correlation_id: str) -> dict:
    return {
        "event_type": event_type,
        "correlation_id": correlation_id,
        "order_id": order.get("order_id"),
        "external_order_id": order.get("external_order_id"),
        "status": order.get("status"),
        "updated_at": order.get("updated_at"),
        "order": order,
    }


def _create_order_internal(
    request: OrderCreateRequest,
    correlation_id: str,
    idempotency_key: Optional[str],
) -> OrderCreateResponse | JSONResponse:
    # Idempotency: if the same key was already used successfully, return the same result.
    if idempotency_key:
        existing = store.find_successful_create_by_idempotency_key(idempotency_key)
        if existing and existing.response:
            existing_order = existing.response.get("order") or existing.response
            return OrderCreateResponse(
                success=True,
                order=existing_order,
                transaction_id=existing.transaction_id,
                correlation_id=existing.correlation_id,
                attempts=existing.attempts,
                message="Idempotent replay: order already created for this Idempotency-Key.",
                idempotent_replay=True,
            )

    record = TransactionRecord(
        operation="create_order",
        payload=request.model_dump(),
        status=TransactionStatus.PENDING,
        correlation_id=correlation_id,
        idempotency_key=idempotency_key,
    )
    store.save(record)

    simulation_key = record.transaction_id

    def operation():
        return upstream.create_order(request, simulation_key=simulation_key)

    result, attempts, last_error = execute_with_retry(
        operation, settings=settings, operation_name="create_order"
    )

    if result.ok:
        body = result.body or {}
        order_id = body.get("order_id")
        saved = _record_success(
            record,
            attempts=attempts,
            status_code=result.status_code,
            response=body,
            resource_id=order_id,
        )
        return OrderCreateResponse(
            success=True,
            order=body,
            transaction_id=saved.transaction_id,
            correlation_id=saved.correlation_id,
            attempts=attempts,
            message="Order created successfully.",
            idempotent_replay=False,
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
            correlation_id=record.correlation_id,
            attempts=attempts,
            message=(
                f"Order creation failed after {attempts} attempt(s): {last_error}. "
                f"Transaction recorded as FAILED and can be retried."
            ),
            idempotent_replay=False,
        ).model_dump(),
    )


@app.post("/api/orders", response_model=OrderCreateResponse, status_code=201, tags=["Orders"])
@app.post("/api/v1/orders", response_model=OrderCreateResponse, status_code=201, tags=["Orders"])
def create_order(
    request: OrderCreateRequest,
    _: None = Depends(require_api_key),
    correlation_id: str = Depends(get_correlation_id),
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
):
    """Create an order through the middleware.

    Salesforce integration notes:
    - Send `X-API-Key` if API auth is enabled.
    - Send `Idempotency-Key` to prevent duplicate order creation on retries.
    - Send `external_order_id` as the Salesforce Order/Opportunity Id for traceability.
    """
    return _create_order_internal(request, correlation_id=correlation_id, idempotency_key=idempotency_key)


def _get_order_status_internal(
    order_id: str, correlation_id: str, mock: Optional[MockBehavior] = None
) -> OrderStatusResponse | JSONResponse:
    record = TransactionRecord(
        operation="get_order_status",
        payload={"order_id": order_id, "mock": mock.model_dump() if mock else None},
        status=TransactionStatus.PENDING,
        correlation_id=correlation_id,
        resource_id=order_id,
    )
    store.save(record)

    def operation():
        return upstream.get_order_status(order_id, mock=mock)

    result, attempts, last_error = execute_with_retry(
        operation, settings=settings, operation_name="get_order_status"
    )

    if result.ok:
        body = result.body or {}
        _record_success(record, attempts=attempts, status_code=result.status_code, response=body, resource_id=order_id)
        return OrderStatusResponse(
            success=True,
            order_id=order_id,
            status=body.get("status"),
            transaction_id=record.transaction_id,
            correlation_id=record.correlation_id,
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
        resource_id=order_id,
    )

    status_code = 404 if result.status_code == 404 else 502
    return JSONResponse(
        status_code=status_code,
        content=OrderStatusResponse(
            success=False,
            order_id=order_id,
            status=None,
            transaction_id=record.transaction_id,
            correlation_id=record.correlation_id,
            attempts=attempts,
            message=f"Order status lookup failed after {attempts} attempt(s): {last_error}.",
            order=None,
        ).model_dump(),
    )


@app.get("/api/orders/{order_id}/status", response_model=OrderStatusResponse, tags=["Orders"])
@app.get("/api/v1/orders/{order_id}/status", response_model=OrderStatusResponse, tags=["Orders"])
def get_order_status(
    order_id: str,
    fail_with_status: Optional[int] = Query(default=None, description="Testing only: simulate upstream status code failure."),
    fail_times: int = Query(default=0, ge=0, description="Testing only: number of times to simulate failure before success."),
    _: None = Depends(require_api_key),
    correlation_id: str = Depends(get_correlation_id),
):
    """Fetch order status through the middleware with retry handling."""
    mock = None
    if fail_with_status is not None:
        mock = MockBehavior(fail_with_status=fail_with_status, fail_times=fail_times)
    return _get_order_status_internal(order_id=order_id, correlation_id=correlation_id, mock=mock)


@app.get("/api/orders/{order_id}", tags=["Orders"])
@app.get("/api/v1/orders/{order_id}", tags=["Orders"])
def get_order(
    order_id: str,
    _: None = Depends(require_api_key),
    correlation_id: str = Depends(get_correlation_id),
):
    """Get order details."""
    result = upstream.get_order(order_id)
    if not result.ok:
        status_code = result.status_code if result.status_code in (400, 401, 403, 404) else 502
        raise HTTPException(status_code=status_code, detail=result.error or "Failed to fetch order")
    return {"success": True, "correlation_id": correlation_id, "order": result.body}


@app.patch("/api/orders/{order_id}/status", tags=["Orders"])
@app.patch("/api/v1/orders/{order_id}/status", tags=["Orders"])
def update_order_status(
    order_id: str,
    request: OrderStatusUpdateRequest,
    background_tasks: BackgroundTasks,
    _: None = Depends(require_api_key),
    correlation_id: str = Depends(get_correlation_id),
):
    """Simulate an upstream/ERP status update for an order.

    Useful for Salesforce integration demos: create an order, then update its status
    to PROCESSING/SHIPPED/etc.

    Push behavior depends on SALESFORCE_CALLBACK_MODE:
    - webhook: POSTs status callback to order.callback_url (if present)
    - salesforce_platform_event / salesforce_direct_update: pushes update to Salesforce
    - none: no outbound push
    """
    result = upstream.update_order_status(order_id, status=request.status, reason=request.reason)
    if not result.ok:
        status_code = result.status_code if result.status_code in (400, 401, 403, 404) else 502
        raise HTTPException(status_code=status_code, detail=result.error or "Failed to update order status")

    order = result.body or {}
    mode = settings.salesforce_callback_mode
    callback_scheduled = False
    salesforce_push_scheduled = False

    if request.notify_callback:
        if mode == "webhook":
            callback_url = order.get("callback_url")
            if callback_url:
                payload = _build_order_callback_payload(order, event_type="order.status.changed", correlation_id=correlation_id)
                background_tasks.add_task(_send_callback, callback_url, payload)
                callback_scheduled = True
        elif mode in ("salesforce_platform_event", "salesforce_direct_update"):
            background_tasks.add_task(_push_to_salesforce, order, "order.status.changed", correlation_id)
            salesforce_push_scheduled = True
        # mode == "none" => no outbound push

    return {
        "success": True,
        "message": "Order status updated.",
        "correlation_id": correlation_id,
        "callback_mode": mode,
        "callback_scheduled": callback_scheduled,
        "salesforce_push_scheduled": salesforce_push_scheduled,
        "order": order,
    }


@app.get("/api/transactions", tags=["Transactions"])
@app.get("/api/v1/transactions", tags=["Transactions"])
def list_transactions(
    status: Optional[TransactionStatus] = Query(default=None),
    _: None = Depends(require_api_key),
):
    """List tracked transactions, optionally filtered by status."""
    records = store.list(status=status)
    return {"count": len(records), "transactions": [r.model_dump() for r in records]}


@app.get("/api/transactions/failed", tags=["Transactions"])
@app.get("/api/v1/transactions/failed", tags=["Transactions"])
def list_failed_transactions(_: None = Depends(require_api_key)):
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
            body = result.body or {}
            updated = _record_success(
                record,
                attempts=total_attempts,
                status_code=result.status_code,
                response=body,
                resource_id=body.get("order_id"),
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
                resource_id=order_id,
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

    raise HTTPException(status_code=400, detail=f"Unsupported operation type: {record.operation}")


@app.post("/api/transactions/{transaction_id}/retry", tags=["Transactions"])
@app.post("/api/v1/transactions/{transaction_id}/retry", tags=["Transactions"])
def retry_transaction(transaction_id: str, _: None = Depends(require_api_key)):
    """Retry a previously failed transaction."""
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
        raise HTTPException(status_code=409, detail=f"Transaction in status {record.status} cannot be retried.")

    record.status = TransactionStatus.RETRYING
    store.save(record)

    ok, attempts, updated = _retry_record(record)
    if ok:
        return {"success": True, "message": "Transaction retried successfully.", "transaction": updated.model_dump()}

    return JSONResponse(
        status_code=502,
        content={
            "success": False,
            "message": f"Retry failed after {attempts} attempt(s): {updated.last_error}",
            "transaction": updated.model_dump(),
        },
    )


@app.post("/api/transactions/retry-all", tags=["Transactions"])
@app.post("/api/v1/transactions/retry-all", tags=["Transactions"])
def retry_all_failed_transactions(
    only_retryable_status_codes: bool = Query(
        default=True,
        description="When true, only retry failed transactions whose last status code is in the configured retry status codes.",
    ),
    _: None = Depends(require_api_key),
):
    """Retry all failed transactions."""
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
                    "reason": f"Last status code {record.last_status_code} is not in configured retry_status_codes {settings.retry_status_codes}.",
                }
            )
            continue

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

    return {"total_failed": len(failed), "retried": retried, "skipped": skipped, "results": results}
