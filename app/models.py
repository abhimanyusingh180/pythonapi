from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Optional
from uuid import uuid4

from pydantic import BaseModel, Field


class OrderStatus(str, Enum):
    PENDING = "PENDING"
    CONFIRMED = "CONFIRMED"
    PROCESSING = "PROCESSING"
    SHIPPED = "SHIPPED"
    DELIVERED = "DELIVERED"
    CANCELLED = "CANCELLED"
    FAILED = "FAILED"


class OrderItem(BaseModel):
    sku: str = Field(..., min_length=1, description="Product SKU")
    name: Optional[str] = Field(default=None, description="Product name")
    quantity: int = Field(..., ge=1, description="Quantity ordered")
    unit_price: float = Field(..., ge=0, description="Unit price")


class Address(BaseModel):
    line1: Optional[str] = None
    line2: Optional[str] = None
    city: Optional[str] = None
    state: Optional[str] = None
    postal_code: Optional[str] = None
    country: Optional[str] = None


class MockBehavior(BaseModel):
    """Optional mock controls used to simulate upstream failures for testing."""

    fail_with_status: Optional[int] = Field(
        default=None,
        description="HTTP status code to simulate from the upstream (e.g. 500, 503).",
    )
    fail_times: int = Field(
        default=0,
        ge=0,
        description="Number of times to fail before succeeding. 0 means no simulated failure.",
    )
    delay_seconds: float = Field(
        default=0.0,
        ge=0.0,
        description="Optional artificial delay to simulate slow upstream responses.",
    )


class OrderCreateRequest(BaseModel):
    external_order_id: Optional[str] = Field(
        default=None,
        description="External system order ID (e.g. Salesforce Order ID).",
    )
    customer_id: str = Field(..., min_length=1)
    customer_name: Optional[str] = None
    customer_email: Optional[str] = None
    items: List[OrderItem] = Field(..., min_length=1)
    currency: str = Field(default="USD", min_length=3, max_length=3)
    shipping_address: Optional[Address] = None
    billing_address: Optional[Address] = None
    notes: Optional[str] = None
    callback_url: Optional[str] = Field(
        default=None,
        description="Optional callback URL to notify when order status changes.",
    )
    metadata: Dict[str, Any] = Field(default_factory=dict)
    mock: Optional[MockBehavior] = Field(
        default=None,
        description="Testing-only controls to simulate upstream failures/retries.",
    )


class Order(BaseModel):
    order_id: str
    external_order_id: Optional[str] = None
    customer_id: str
    customer_name: Optional[str] = None
    customer_email: Optional[str] = None
    items: List[OrderItem]
    currency: str
    shipping_address: Optional[Address] = None
    billing_address: Optional[Address] = None
    notes: Optional[str] = None
    callback_url: Optional[str] = None
    metadata: Dict[str, Any] = Field(default_factory=dict)
    total_amount: float
    status: OrderStatus
    created_at: str
    updated_at: str


class OrderCreateResponse(BaseModel):
    success: bool
    order: Optional[Order] = None
    transaction_id: str
    correlation_id: str
    attempts: int
    message: str
    idempotent_replay: bool = False


class OrderStatusResponse(BaseModel):
    success: bool
    order_id: str
    status: Optional[OrderStatus] = None
    transaction_id: str
    correlation_id: str
    attempts: int
    message: str
    order: Optional[Order] = None


class OrderStatusUpdateRequest(BaseModel):
    status: OrderStatus
    reason: Optional[str] = None
    notify_callback: bool = True


class TransactionStatus(str, Enum):
    PENDING = "PENDING"
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    RETRYING = "RETRYING"


class TransactionRecord(BaseModel):
    transaction_id: str = Field(default_factory=lambda: str(uuid4()))
    correlation_id: str = Field(default_factory=lambda: str(uuid4()))
    idempotency_key: Optional[str] = None
    operation: str  # e.g. "create_order", "get_order_status"
    payload: Dict[str, Any]
    status: TransactionStatus = TransactionStatus.PENDING
    attempts: int = 0
    last_status_code: Optional[int] = None
    last_error: Optional[str] = None
    response: Optional[Dict[str, Any]] = None
    resource_id: Optional[str] = None  # e.g. order_id
    created_at: str = Field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )
    updated_at: str = Field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )

    def touch(self) -> None:
        self.updated_at = datetime.now(timezone.utc).isoformat()


class ErrorResponse(BaseModel):
    success: bool = False
    error: Dict[str, Any]
    correlation_id: Optional[str] = None
