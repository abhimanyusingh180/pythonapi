import os
from dataclasses import dataclass, field
from typing import List


def _parse_status_codes(value: str) -> List[int]:
    return [int(code.strip()) for code in value.split(",") if code.strip()]


@dataclass
class Settings:
    app_name: str = os.getenv("APP_NAME", "order-middleware-mock")
    api_key: str = os.getenv("API_KEY", "")  # If empty, auth is disabled (local dev)
    retry_status_codes: List[int] = field(
        default_factory=lambda: _parse_status_codes(
            os.getenv("RETRY_STATUS_CODES", "408,429,500,502,503,504")
        )
    )
    max_retries: int = int(os.getenv("MAX_RETRIES", "3"))
    retry_backoff_seconds: float = float(os.getenv("RETRY_BACKOFF_SECONDS", "1.0"))
    retry_backoff_multiplier: float = float(os.getenv("RETRY_BACKOFF_MULTIPLIER", "2.0"))
    request_timeout_seconds: float = float(os.getenv("REQUEST_TIMEOUT_SECONDS", "5.0"))
    failed_transactions_file: str = os.getenv(
        "FAILED_TRANSACTIONS_FILE", "data/failed_transactions.json"
    )
    callback_timeout_seconds: float = float(os.getenv("CALLBACK_TIMEOUT_SECONDS", "5.0"))

    # Push-to-Salesforce settings (optional)
    # Modes: none | webhook | salesforce_platform_event | salesforce_direct_update
    salesforce_callback_mode: str = os.getenv("SALESFORCE_CALLBACK_MODE", "webhook").strip().lower()
    sf_login_url: str = os.getenv("SF_LOGIN_URL", "https://login.salesforce.com").rstrip("/")
    sf_client_id: str = os.getenv("SF_CLIENT_ID", "")
    sf_username: str = os.getenv("SF_USERNAME", "")
    sf_private_key: str = os.getenv("SF_PRIVATE_KEY", "").replace("\\n", "\n")
    sf_private_key_file: str = os.getenv("SF_PRIVATE_KEY_FILE", "")
    sf_api_version: str = os.getenv("SF_API_VERSION", "v60.0")
    sf_platform_event_name: str = os.getenv("SF_PLATFORM_EVENT_NAME", "Order_Status_Update__e")
    sf_order_object: str = os.getenv("SF_ORDER_OBJECT", "Order")
    sf_timeout_seconds: float = float(os.getenv("SF_TIMEOUT_SECONDS", "10.0"))


settings = Settings()
