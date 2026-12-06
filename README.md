# Order Middleware Mock API

A small Python (FastAPI) project that mocks an order middleware service with:

- **Order creation API** (`POST /api/orders`)
- **Order status API** (`GET /api/orders/{order_id}/status`)
- **Retry handling** for configurable upstream HTTP status codes (exponential backoff)
- **Failed transaction tracking** and endpoints to retry failed transactions

The project simulates an upstream order system internally, so you can test retry and failure handling in a single running service.

## Project structure

```text
Middleware/
  app/
    __init__.py
    config.py            # Retry/status-code configuration
    main.py              # FastAPI app and API endpoints
    mock_upstream.py     # Mock upstream order system (supports simulated failures)
    models.py            # Pydantic models
    retry_handler.py     # Retry logic (configurable status codes + backoff)
    transaction_store.py # JSON-backed failed/success transaction store
  data/
    failed_transactions.json  # Created at runtime
  .env.example
  requirements.txt
  run.py
  README.md
```

## Requirements

- Python 3.10+ (recommended)

## Setup

From the `Middleware` folder:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

Optional: copy `.env.example` to `.env` and adjust values (the app also works with defaults).

## Run

```powershell
python run.py
```

Or:

```powershell
uvicorn app.main:app --reload
```

The API will be available at:

- API base: `http://127.0.0.1:8000`
- Swagger UI: `http://127.0.0.1:8000/docs`
- Health check: `http://127.0.0.1:8000/health`

## Configuration (retry behavior)

Configured via environment variables (see `.env.example`):

- `RETRY_STATUS_CODES` (default: `408,429,500,502,503,504`)
  - Upstream status codes that should be retried automatically.
- `MAX_RETRIES` (default: `3`)
  - Number of retries after the initial attempt (total attempts = `1 + MAX_RETRIES`).
- `RETRY_BACKOFF_SECONDS` (default: `1.0`)
  - Initial delay before the first retry.
- `RETRY_BACKOFF_MULTIPLIER` (default: `2.0`)
  - Backoff multiplier applied after each retry.
- `REQUEST_TIMEOUT_SECONDS` (default: `5.0`)
  - Reserved for real HTTP upstream calls/timeouts.
- `FAILED_TRANSACTIONS_FILE` (default: `data/failed_transactions.json`)
  - JSON file where transaction records are stored.

## API overview

### Create order (mock)

`POST /api/orders`

Example body:

```json
{
  "customer_id": "CUST-1001",
  "currency": "USD",
  "notes": "Test order",
  "items": [
    { "sku": "SKU-APPLE-01", "quantity": 2, "unit_price": 19.99 },
    { "sku": "SKU-CASE-01", "quantity": 1, "unit_price": 9.99 }
  ]
}
```

#### Simulate upstream failures (to test retries)

You can pass an optional `mock` field to simulate upstream failures:

```json
{
  "customer_id": "CUST-1001",
  "currency": "USD",
  "items": [
    { "sku": "SKU-APPLE-01", "quantity": 1, "unit_price": 19.99 }
  ],
  "mock": {
    "fail_with_status": 503,
    "fail_times": 2
  }
}
```

This tells the mock upstream to return `503` for the first 2 attempts, then succeed.
With default settings (`MAX_RETRIES=3`), the middleware will retry and the request should succeed.

If you set `fail_times` higher than the allowed retries (e.g. `fail_times=5`), the request will fail after retries and the transaction will be recorded as **FAILED**.

### Get order status (mock)

`GET /api/orders/{order_id}/status`

For testing retry behavior on status lookups, you can use query params:

- `fail_with_status` (e.g. `500`)
- `fail_times` (e.g. `2`)

Example:

```text
GET /api/orders/<order_id>/status?fail_with_status=500&fail_times=1
```

### Failed transactions and manual retry

- `GET /api/transactions` - list all transactions (optional `?status=FAILED`)
- `GET /api/transactions/failed` - list failed transactions only
- `POST /api/transactions/{transaction_id}/retry` - retry a specific failed transaction
- `POST /api/transactions/retry-all` - retry all failed transactions

By default, `retry-all` only retries transactions whose last failure status code is in the configured `RETRY_STATUS_CODES`. You can override with:

```text
POST /api/transactions/retry-all?only_retryable_status_codes=false
```

## PowerShell test examples

### 1) Successful order creation

```powershell
$body = @{
  customer_id = "CUST-1001"
  currency = "USD"
  items = @(
    @{ sku = "SKU-1"; quantity = 2; unit_price = 10.50 }
  )
} | ConvertTo-Json -Depth 5

Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/api/orders" -ContentType "application/json" -Body $body
```

### 2) Order creation that fails twice with 503 then succeeds (retry demo)

```powershell
$body = @{
  customer_id = "CUST-1002"
  currency = "USD"
  items = @(
    @{ sku = "SKU-2"; quantity = 1; unit_price = 25.00 }
  )
  mock = @{
    fail_with_status = 503
    fail_times = 2
  }
} | ConvertTo-Json -Depth 5

Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/api/orders" -ContentType "application/json" -Body $body
```

### 3) Order creation that exhausts retries and is stored as failed

```powershell
$body = @{
  customer_id = "CUST-1003"
  currency = "USD"
  items = @(
    @{ sku = "SKU-3"; quantity = 1; unit_price = 99.00 }
  )
  mock = @{
    fail_with_status = 500
    fail_times = 10
  }
} | ConvertTo-Json -Depth 5

try {
  Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/api/orders" -ContentType "application/json" -Body $body
} catch {
  $_.ErrorDetails.Message
}
```

### 4) List failed transactions and retry one

```powershell
Invoke-RestMethod -Method Get -Uri "http://127.0.0.1:8000/api/transactions/failed"

# Replace <transaction_id> with an actual failed transaction id
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/api/transactions/<transaction_id>/retry"
```

## Notes

- This is a mock/demo middleware. The "upstream" is simulated in-process.
- Retry logic is applied to configured status codes (default includes common transient failures like `429` and `5xx`).
- Failed transactions are persisted to `data/failed_transactions.json` so they can be inspected and retried.
- For real upstream integrations, you would replace the mock upstream calls with HTTP client calls and add idempotency keys for safe order-create retries.
