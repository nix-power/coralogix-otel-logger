# Coralogix OTel Logger

A production-grade, highly resilient OpenTelemetry (OTel) logger for Python applications sending structured data directly to Coralogix via OTLP gRPC.

Based on official [Coralogix Python OpenTelemetry SDK](https://coralogix.com/docs/integrations/sdks/python-sdk/) specifications.

---

## Why This Exists

Standard logging implementations in containerized, CI/CD, or ephemeral Python environments frequently suffer from silent dropped logs, broken stack traces, or deadlocks. This SDK addresses those core challenges:

1. **Persistent Service Architecture:** Avoids fragile context-manager (`with` statement) lifecycles. Initializes once as a background provider, allowing telemetry to stream asynchronously without continuously spinning up and destroying gRPC threads.
2. **Explicit Network Verification:** Provides a deterministic `flush()` call that returns a `(success: bool, error_details: str)` tuple. If network delivery fails or times out, your script receives the exact underlying gRPC error string to halt pipelines or trigger critical security compliance alerts.
3. **Additive Handler Integration:** Seamlessly attaches to existing Python `logging.Logger` instances. Keeps console output human-readable while streaming structured metadata as OpenTelemetry attributes via `extra`.
4. **Accurate Caller Metadata:** Walks execution stacks dynamically (`_CallerMetadataFilter`) to bypass SDK wrapper frames. Logs accurately report the true file, function, and line number of your caller code, even inside IPython or Jupyter environments.
5. **Background Error Interception:** Listens to internal OpenTelemetry warnings and errors during runtime, capturing background gRPC or network transport failures for full diagnostics upon flushing.

---

## Installation

```bash
pip install coralogix-otel-logger
```

---

## Environment Configuration

Configure the SDK using constructor parameters or standard infrastructure environment variables:

| Environment Variable | Expected Values | Behavior |
| :--- | :--- | :--- |
| `CORALOGIX_API_KEY` | `str` (e.g., `cx-...`) | The private Send-Your-Data administrative token. Used automatically if `api_key` is omitted in the constructor. |
| `CORALOGIX_REGION` | `eu1`, `eu2`, `us1`, `us2`, `us3`, `ap1`, `ap2`, `ap3` | Resolves the target endpoint automatically to `https://ingress.{region}.coralogix.com:443`. Defaults to `us1`. |

---

## Basic Usage & Delivery Verification

Instantiate `CoralogixOTelLogger` once during application setup. For critical compliance steps or ephemeral scripts where delivery must be guaranteed before termination, call `.flush()` to verify the batch transmission.

```python
import sys
from cxlogger import CoralogixOTelLogger

# 1. Initialize the logger
cx_logger = CoralogixOTelLogger(
    app_name="ldap-manager",
    subsystem_name="dynamic-approvers",
    api_key="your-coralogix-token",
    flush_delay_ms=5000
)

# 2. Emit structured log events
audit_payload = {
    "execution_context": {"environment": "production"},
    "modified_groups": ["devops", "secops"],
    "event_id": "MR-1042"
}

cx_logger.info(
    "LDAP modifications audit for production completed successfully",
    payload=audit_payload
)

# 3. Explicitly verify network delivery (Ideal for batch/CI jobs)
flush_success, flush_error = cx_logger.flush()

if not flush_success:
    print(f"CRITICAL SECURITY COMPLIANCE FAULT: Audit log rejected.", file=sys.stderr)
    print(f"Underlying Error: {flush_error}", file=sys.stderr)
    sys.exit(1)
```

---

## Integration Patterns

### Pattern 1: Direct SDK Instance
Initialize the SDK targeting a specific logger name. Terminal output stays clean, while rich dictionary payloads stream directly to Coralogix as OTel attributes.

```python
import logging
from cxlogger import CoralogixOTelLogger

# Standard application logger setup
logger = logging.getLogger("auth_service")
logger.addHandler(logging.StreamHandler())

# Bind Coralogix SDK to the exact same logger name
cx_logger = CoralogixOTelLogger(
    app_name="auth-api",
    subsystem_name="audit",
    logger_name="auth_service"
)

# Logs clean text to stdout AND sends rich structured telemetry to Coralogix
cx_logger.info("User authenticated", payload={"user_id": "usr_99", "mfa_used": True})
```

### Pattern 2: Pure Native Python Logging (Downstream Modules)
Import and configure `CoralogixOTelLogger` **once** at your entry point (e.g., `main.py`). Downstream modules can write standard Python `logging` code without requiring any SDK imports.

**1. Application Entry Point (`main.py`):**
```python
import logging
from cxlogger import CoralogixOTelLogger

# Set up logging and attach the Coralogix handler globally
cx_plugin = CoralogixOTelLogger(
    app_name="auth-api",
    subsystem_name="database",
    logger_name="auth_service"
)
```

**2. Downstream Module (`lib/database.py`):**
```python
import logging
# No SDK imports needed in downstream files!

logger = logging.getLogger("auth_service")

# Native `extra={"payload": ...}` is automatically translated into Coralogix JSON attributes
logger.info(
    "Database connection pool initialized",
    extra={"payload": {"pool_size": 20, "db_region": "us-east-1"}}
)
```

---

## Telemetry Transport & Flushing

* **Asynchronous Batching:** OpenTelemetry collects logs in memory and exports them every `flush_delay_ms` milliseconds (default: `5000` ms) using a background worker thread.
* **Synchronous Flushing:** Calling `cx_logger.flush()` forces an immediate, synchronous flush of the batch queue with a 30-second timeout window.
* **Return Contract:** `flush()` returns a `Tuple[bool, str]`:
  * `(True, "")` — Telemetry flushed and accepted by Coralogix gRPC endpoint without errors.
  * `(False, "error message")` — Delivery failed, timed out, or encountered gRPC/authentication errors.
* **Script Termination:** `cx_logger` automatically registers an `atexit` hook to attempt a final background flush when Python terminates normally.

---

## What Happens Without Explicit `.flush()`?

If your application code does not explicitly call `cx_logger.flush()`, the SDK falls back to standard asynchronous "fire-and-forget" telemetry behavior:

* **Periodic Network Uploads:** The background thread continues to batch and send logs every `flush_delay_ms` automatically in the background.
* **Automatic `atexit` Attempt:** When the Python interpreter exits cleanly, the registered `atexit` hook triggers a final best-effort flush before the process closes.
* **No Pipeline Error Signals:** If network delivery fails, an invalid API key is supplied, or the endpoint is blocked, the script will exit successfully (`exit 0`). You will not receive inline return values or exceptions to trigger pipeline failures.
* **Risk on Abrupt Termination:** If the process is forcefully killed (`SIGKILL`, `kill -9`), crashes via unhandled native errors, or is terminated by a container supervisor, queued logs within the `flush_delay_ms` window will be lost without an explicit flush.

### Usage Recommendations

* **Long-Running Services (Web APIs, Workers, Daemons):** Omit `.flush()`. Let the background worker thread and `atexit` hook stream logs naturally.
* **Ephemeral Scripts & Compliance Pipelines (CI/CD, Audit Jobs):** Always call `flush()` explicitly to verify network delivery and fail execution if telemetry ingestion fails.

---

## UI Rendering & Schema Alignment

OpenTelemetry maps log messages to the OTLP protocol `body` block. To ensure the Coralogix web console displays readable text headers in dashboard grids, this SDK automatically injects a root-level `"message"` key inside the `attributes.payload` namespace.

> **Note:** Ensure `"message"` is designated as a String field in your Coralogix account's **Schema Manager** settings to maintain uniform column styling across all services.

---

## Fail-Safe Typing Enforcement

The `payload` argument strictly expects a standard Python dictionary (`dict`).

If an invalid type (such as a string or list) is passed into `payload`, the logger will not raise an unhandled exception or crash runtime execution. Instead, it catches the error, sets the log level to `ERROR`, and emits a structural misuse notification payload directly to your Coralogix dashboard.

---

## License

Apache 2.0 License.
