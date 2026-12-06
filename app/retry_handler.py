import time
from dataclasses import dataclass
from typing import Any, Callable, Optional, Tuple

from app.config import Settings


@dataclass
class UpstreamResult:
    ok: bool
    status_code: int
    body: Any = None
    error: Optional[str] = None


class RetryableOperationError(Exception):
    """Raised when an operation fails in a retryable way (e.g. timeout)."""


def execute_with_retry(
    operation: Callable[[], UpstreamResult],
    settings: Settings,
    operation_name: str = "operation",
) -> Tuple[UpstreamResult, int, Optional[str]]:
    """
    Execute an operation with retries on configured status codes.

    Returns:
        (result, attempts, last_error)
        - result: the final UpstreamResult (may be a failure)
        - attempts: number of attempts made
        - last_error: last error message, if any
    """
    attempts = 0
    last_error: Optional[str] = None
    backoff = settings.retry_backoff_seconds
    max_attempts = max(1, settings.max_retries + 1)  # initial try + retries

    for attempt in range(1, max_attempts + 1):
        attempts = attempt
        try:
            result = operation()
        except RetryableOperationError as exc:
            last_error = str(exc)
            result = UpstreamResult(
                ok=False,
                status_code=503,
                body=None,
                error=last_error,
            )
        except Exception as exc:  # noqa: BLE001 - surface unexpected errors as failures
            last_error = f"{type(exc).__name__}: {exc}"
            result = UpstreamResult(
                ok=False,
                status_code=500,
                body=None,
                error=last_error,
            )

        if result.ok:
            return result, attempts, None

        last_error = result.error or f"Upstream returned status {result.status_code}"

        should_retry = result.status_code in settings.retry_status_codes
        has_more_attempts = attempt < max_attempts

        if should_retry and has_more_attempts:
            # Wait before retrying. Backoff grows by multiplier.
            time.sleep(backoff)
            backoff *= settings.retry_backoff_multiplier
            continue

        # Either non-retryable failure or retries exhausted.
        return result, attempts, last_error

    # Defensive fallback (should not be reached).
    return (
        UpstreamResult(ok=False, status_code=500, body=None, error=last_error),
        attempts,
        last_error or f"{operation_name} failed",
    )
