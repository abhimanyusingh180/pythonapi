# Order Middleware Mock API (Salesforce-friendly)

A Python (FastAPI) middleware-style mock service for testing integrations (e.g. Salesforce -> Middleware -> ERP/OMS).

It provides:

- **Order creation API** (`POST /api/v1/orders`)
- **Order status API** (`GET /api/v1/orders/{order_id}/status`)
- **Order details API** (`GET /api/v1/orders/{order_id}`)
- **Order status update simulation** (`PATCH /api/v1/orders/{order_id}/status`) for demo flows
- **Retry handling** for configurable upstream HTTP status codes (exponential backoff)
- **Failed transaction tracking** and manual retry endpoints
- **Optional API key auth** (`X-API-Key`)
- **Idempotency support** for order creation (`Idempotency-Key`)
- **Correlation IDs** (`X-Correlation-Id` / `X-Request-Id`) for traceability
- **Optional callback webhook** on status updates (`callback_url` in create order)

The upstream system is simulated internally, so you can test retries/failures in one deployable service.

## Project structure

```text
Middleware/
  app/
    config.py            # Env-based settings (retry/auth/etc.)
    main.py              # FastAPI app and endpoints
    mock_upstream.py     # Mock upstream order system (simulated failures/status updates)
    models.py            # Pydantic models
    retry_handler.py     # Retry logic (configurable status codes + backoff)
    transaction_store.py # JSON-backed transaction store
  data/
    failed_transactions.json  # Created at runtime
  .env.example
  requirements.txt
  run.py
  README.md
```

## Run locally

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python run.py
```

API:
- `http://127.0.0.1:8000/health`
- `http://127.0.0.1:8000/docs`

## Deploy (Render)

- **Build command:** `pip install -r requirements.txt`
- **Start command:** `uvicorn app.main:app --host 0.0.0.0 --port $PORT`
- **Root directory:** repo root (leave blank)

## Environment variables (optional)

All have defaults.

- `API_KEY` - if set, requests must include `X-API-Key: <value>` (recommended for hosted demos)
- `RETRY_STATUS_CODES` (default `408,429,500,502,503,504`)
- `MAX_RETRIES` (default `3`)
- `RETRY_BACKOFF_SECONDS` (default `1.0`)
- `RETRY_BACKOFF_MULTIPLIER` (default `2.0`)
- `REQUEST_TIMEOUT_SECONDS` (default `5.0`)
- `FAILED_TRANSACTIONS_FILE` (default `data/failed_transactions.json`)
- `CALLBACK_TIMEOUT_SECONDS` (default `5.0`)
- `SALESFORCE_CALLBACK_MODE` (`webhook` default, or `salesforce_platform_event`, `salesforce_direct_update`, `none`)
- `SF_LOGIN_URL`, `SF_CLIENT_ID`, `SF_USERNAME`, `SF_PRIVATE_KEY` / `SF_PRIVATE_KEY_FILE`, `SF_API_VERSION`, `SF_PLATFORM_EVENT_NAME` (for Salesforce push modes)

## Salesforce integration (mock middleware) flow

### Option A (recommended to start): Salesforce pulls status (polling)
1. **Salesforce (Apex callout / Named Credential)** calls `POST /api/v1/orders`
2. Middleware returns `order_id`, `transaction_id`, `correlation_id`, and status
3. Salesforce polls `GET /api/v1/orders/{order_id}/status` (or stores `order_id`)
4. For demo/testing, you can simulate ERP status progression via `PATCH /api/v1/orders/{order_id}/status`

### Option B: Middleware pushes status updates to Salesforce (Platform Event)
Set `SALESFORCE_CALLBACK_MODE=salesforce_platform_event` and configure:

- `SF_LOGIN_URL` (e.g. `https://login.salesforce.com` or `https://test.salesforce.com`)
- `SF_CLIENT_ID` (Connected App consumer key)
- `SF_USERNAME` (integration user)
- `SF_PRIVATE_KEY` (PEM private key, JWT Bearer flow) or `SF_PRIVATE_KEY_FILE`
- `SF_API_VERSION` (default `v60.0`)
- `SF_PLATFORM_EVENT_NAME` (default `Order_Status_Update__e`)

When `PATCH /api/v1/orders/{order_id}/status` is called, the middleware will (best-effort) publish a Platform Event to Salesforce with fields:
- `External_Order_Id__c`
- `Middleware_Order_Id__c`
- `Status__c`
- `Correlation_Id__c`
- `Event_Type__c`
- `Message__c`

> You can rename these fields in `app/salesforce_client.py` to match your Salesforce Platform Event schema.

### Option C: Middleware direct-updates Salesforce Order (simple alternative)
Set `SALESFORCE_CALLBACK_MODE=salesforce_direct_update` and configure the same Salesforce auth vars.
The middleware will `PATCH` the Salesforce Order record using `external_order_id` as the Salesforce Order Id. (Field mapping is in `app/salesforce_client.py`.)

### Webhook mode (generic)
`SALESFORCE_CALLBACK_MODE=webhook` (default): if an order has `callback_url`, status updates trigger a POST to that URL.

### Recommended headers from Salesforce

- `Content-Type: application/json`
- `X-API-Key: <your-key>` (if `API_KEY` is configured)
- `Idempotency-Key: <unique-key>` (recommended for create order; prevents duplicates on retries)
- `X-Correlation-Id: <salesforce-trace-id>` (optional but useful)

## API examples

### 1) Create order (realistic payload)

`POST /api/v1/orders`

```json
{
  "external_order_id": "SF-ORDER-000123",
  "customer_id": "001xx000003NGSAAA4",
  "customer_name": "Acme Corp",
  "customer_email": "ops@acme.example",
  "currency": "USD",
  "items": [
    {
      "sku": "SKU-1001",
      "name": "Widget A",
      "quantity": 2,
      "unit_price": 49.99
    }
  ],
  "shipping_address": {
    "line1": "123 Main St",
    "city": "Dallas",
    "state": "TX",
    "postal_code": "75001",
    "country": "US"
  },
  "notes": "Created from Salesforce",
  "callback_url": "https://example.com/webhook/order-status",
  "metadata": {
    "source": "salesforce",
    "opportunity_id": "006xx000001234AAA"
  }
}
```

### 2) Simulate upstream failure + retry (testing)

Add `mock` to the create request:

```json
{
  "external_order_id": "SF-ORDER-000124",
  "customer_id": "001xx000003NGSAAA4",
  "currency": "USD",
  "items": [
    { "sku": "SKU-1001", "quantity": 1, "unit_price": 49.99 }
  ],
  "mock": {
    "fail_with_status": 503,
    "fail_times": 2
  }
}
```

With default settings, the middleware retries and succeeds (response includes `attempts`).

### 3) Check order status

`GET /api/v1/orders/{order_id}/status`

### 4) Simulate ERP status update (and callback)

`PATCH /api/v1/orders/{order_id}/status`

```json
{
  "status": "SHIPPED",
  "reason": "Carrier picked up package",
  "notify_callback": true
}
```

### 5) View / retry failed transactions

- `GET /api/v1/transactions/failed`
- `POST /api/v1/transactions/{transaction_id}/retry`
- `POST /api/v1/transactions/retry-all`

## Notes

- This is a mock/demo middleware. Upstream is simulated in-process.
- Failed transactions are stored in `data/failed_transactions.json` (ephemeral on some free hosts).
- For real production integrations, use persistent storage (DB), real auth (OAuth/JWT/mTLS), idempotent downstream calls, and structured observability.
