import threading
import time
from datetime import datetime, timezone
from typing import Dict, Optional
from uuid import uuid4

from app.models import MockBehavior, Order, OrderCreateRequest, OrderStatus
from app.retry_handler import UpstreamResult


class MockUpstreamService:
    """Simulates an upstream order management system.

    Supports configurable failure simulation to test middleware retry behavior.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._orders: Dict[str, Order] = {}
        # Tracks how many simulated failures have been emitted per simulation key.
        self._failure_counters: Dict[str, int] = {}

    def _now(self) -> str:
        return datetime.now(timezone.utc).isoformat()

    def _maybe_simulate_failure(
        self, operation: str, key: str, mock: Optional[MockBehavior]
    ) -> Optional[UpstreamResult]:
        if mock is None or mock.fail_with_status is None or mock.fail_times <= 0:
            return None

        if mock.delay_seconds > 0:
            time.sleep(mock.delay_seconds)

        sim_key = f"{operation}:{key}:{mock.fail_with_status}:{mock.fail_times}"
        with self._lock:
            count = self._failure_counters.get(sim_key, 0)
            if count < mock.fail_times:
                self._failure_counters[sim_key] = count + 1
                return UpstreamResult(
                    ok=False,
                    status_code=mock.fail_with_status,
                    body={
                        "error": "Simulated upstream failure",
                        "status_code": mock.fail_with_status,
                        "failure_number": count + 1,
                        "failures_remaining": mock.fail_times - (count + 1),
                    },
                    error=f"Simulated upstream failure ({mock.fail_with_status})",
                )
        return None

    def create_order(self, request: OrderCreateRequest, simulation_key: str) -> UpstreamResult:
        failure = self._maybe_simulate_failure("create_order", simulation_key, request.mock)
        if failure is not None:
            return failure

        now = self._now()
        total_amount = sum(item.quantity * item.unit_price for item in request.items)
        order = Order(
            order_id=str(uuid4()),
            external_order_id=request.external_order_id,
            customer_id=request.customer_id,
            customer_name=request.customer_name,
            customer_email=request.customer_email,
            items=request.items,
            currency=request.currency,
            shipping_address=request.shipping_address,
            billing_address=request.billing_address,
            notes=request.notes,
            callback_url=request.callback_url,
            metadata=request.metadata or {},
            total_amount=round(total_amount, 2),
            status=OrderStatus.CONFIRMED,
            created_at=now,
            updated_at=now,
        )
        with self._lock:
            self._orders[order.order_id] = order

        return UpstreamResult(ok=True, status_code=201, body=order.model_dump())

    def get_order(self, order_id: str, mock: Optional[MockBehavior] = None) -> UpstreamResult:
        failure = self._maybe_simulate_failure("get_order", order_id, mock)
        if failure is not None:
            return failure

        with self._lock:
            order = self._orders.get(order_id)

        if order is None:
            return UpstreamResult(
                ok=False,
                status_code=404,
                body={"error": "Order not found", "order_id": order_id},
                error="Order not found",
            )

        return UpstreamResult(ok=True, status_code=200, body=order.model_dump())

    def get_order_status(
        self, order_id: str, mock: Optional[MockBehavior] = None
    ) -> UpstreamResult:
        failure = self._maybe_simulate_failure("get_order_status", order_id, mock)
        if failure is not None:
            return failure

        with self._lock:
            order = self._orders.get(order_id)

        if order is None:
            return UpstreamResult(
                ok=False,
                status_code=404,
                body={"error": "Order not found", "order_id": order_id},
                error="Order not found",
            )

        return UpstreamResult(
            ok=True,
            status_code=200,
            body={
                "order_id": order.order_id,
                "status": order.status.value,
                "order": order.model_dump(),
            },
        )

    def update_order_status(self, order_id: str, status: OrderStatus, reason: Optional[str] = None) -> UpstreamResult:
        with self._lock:
            order = self._orders.get(order_id)
            if order is None:
                return UpstreamResult(
                    ok=False,
                    status_code=404,
                    body={"error": "Order not found", "order_id": order_id},
                    error="Order not found",
                )
            updated = order.model_copy(deep=True)
            updated.status = status
            updated.updated_at = self._now()
            if reason:
                updated.metadata = {**(updated.metadata or {}), "last_status_reason": reason}
            self._orders[order_id] = updated

        return UpstreamResult(ok=True, status_code=200, body=updated.model_dump())
