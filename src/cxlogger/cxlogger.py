import os
import sys
import json
import logging
import atexit
from typing import Dict, Any, Optional, Union, Tuple

from opentelemetry import _logs as otel_logs
from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler
from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
from opentelemetry.sdk.resources import Resource

# Restored strictly to gRPC
from opentelemetry.exporter.otlp.proto.grpc._log_exporter import OTLPLogExporter

from .exceptions import CoralogixConfigurationError

# Identify the core logging module's source file to safely skip it during stack traversal
_srcfile = os.path.normcase(logging._srcfile) if hasattr(logging, '_srcfile') else None
ExcInfoType = Union[bool, tuple, Exception, None]


class _OTelErrorCaptureHandler(logging.Handler):
    """
    Omniscient interceptor that catches any background errors from OTel or gRPC
    libraries during the lifecycle of the logger.
    """
    def __init__(self):
        super().__init__()
        self.errors = []

    def emit(self, record):
        if record.levelno >= logging.WARNING:
            self.errors.append(f"[{record.name}] {self.format(record)}")


class _CallerMetadataFilter(logging.Filter):
    """
    Dynamically walks the stack to find the true execution context,
    bypassing both the standard logging framework and this SDK's wrapper.
    """
    def filter(self, record):
        try:
            f = sys._getframe()
            while f:
                co = f.f_code
                filename = os.path.normcase(co.co_filename)
                base_name = os.path.basename(filename)

                is_logging = (filename == _srcfile)
                f_self = f.f_locals.get('self')
                is_sdk_class = f_self is not None and f_self.__class__.__name__ in ('CoralogixOTelLogger', '_CallerMetadataFilter')
                is_wrapper_file = base_name.startswith('cxlogger.py')

                if not is_logging and not is_sdk_class and not is_wrapper_file:
                    record.pathname = co.co_filename
                    record.filename = base_name
                    record.lineno = f.f_lineno
                    record.funcName = co.co_name
                    break

                f = f.f_back
        except Exception:
            pass
        return True


class CoralogixOTelLogger:
    """
    A production-grade OpenTelemetry logger for sending structured JSON
    directly to Coralogix via their official OTLP gRPC endpoint.
    """

    _LEVEL_MAP = {
        "DEBUG": logging.DEBUG,
        "INFO": logging.INFO,
        "WARNING": logging.WARNING,
        "ERROR": logging.ERROR,
        "CRITICAL": logging.CRITICAL,
        "WARN": logging.WARNING,
        "ERR": logging.ERROR,
        "CRIT": logging.CRITICAL
    }

    def __init__(
        self,
        app_name: str,
        subsystem_name: str,
        logger_name: Optional[str] = None,
        api_key: Optional[str] = None,
        domain: Optional[str] = None,
        log_level: str = "info",
        flush_delay_ms=5000,
        cert_path: Optional[str] = None
    ):
        self.app_name = app_name
        self.subsystem_name = subsystem_name
        self.logger_name = logger_name or f"cx_{app_name}_{subsystem_name}"
        self.cert_path = cert_path

        effective_api_key = api_key or os.environ.get("CORALOGIX_API_KEY")
        if not effective_api_key:
            raise CoralogixConfigurationError(
                "Coralogix API key is missing. You must provide it via the 'api_key' parameter "
                "or set the 'CORALOGIX_API_KEY' environment variable."
            )

        if domain is None:
            env_region = os.environ.get("CORALOGIX_REGION")
            self.domain = f"{env_region.lower()}.coralogix.com" if env_region else "us1.coralogix.com"
        else:
            self.domain = domain

        self.log_level_repr = log_level.upper()
        self.log_level_int = self._LEVEL_MAP.get(self.log_level_repr, logging.INFO)

        current_provider = otel_logs.get_logger_provider()

        if isinstance(current_provider, LoggerProvider):
            self.provider = current_provider
        else:
            resource = Resource.create({
                "cx.application.name": self.app_name,
                "cx.subsystem.name": self.subsystem_name,
                "service.name": f"{app_name}-logger"
            })
            self.provider = LoggerProvider(resource=resource)
            otel_logs.set_logger_provider(self.provider)

            # Restored back to the gRPC port 443 standard endpoint
            endpoint = f"https://ingress.{self.domain}:443"

            exporter_kwargs = {
                "endpoint": endpoint,
                "headers": {"authorization": f"Bearer {effective_api_key}"}
            }
            if self.cert_path and os.path.exists(self.cert_path):
                exporter_kwargs["certificate_file"] = self.cert_path

            exporter = OTLPLogExporter(**exporter_kwargs)
            self.provider.add_log_record_processor(
                BatchLogRecordProcessor(
                    exporter,
                    max_queue_size=2048,
                    max_export_batch_size=50,
                    schedule_delay_millis=flush_delay_ms
                )
            )

        self.logger = logging.getLogger(self.logger_name)
        self.logger.setLevel(self.log_level_int)

        # Attach the dynamic stack filter to correct caller metadata
        if not any(isinstance(f, _CallerMetadataFilter) for f in self.logger.filters):
            self.logger.addFilter(_CallerMetadataFilter())

        # Attach the OTel handler so Python logging routes to the OpenTelemetry pipeline
        has_otel_handler = any(isinstance(h, LoggingHandler) for h in self.logger.handlers)
        if not has_otel_handler:
            self._otel_handler = LoggingHandler(level=self.log_level_int, logger_provider=self.provider)
            self.logger.addHandler(self._otel_handler)

        # Attach directly to the internal OTel logger to catch background gRPC errors
        self._error_capture = _OTelErrorCaptureHandler()
        otel_internal_logger = logging.getLogger("opentelemetry")
        otel_internal_logger.setLevel(logging.WARNING)
        if not any(isinstance(h, _OTelErrorCaptureHandler) for h in otel_internal_logger.handlers):
            otel_internal_logger.addHandler(self._error_capture)

        # Safely flush upon normal script termination
        atexit.register(self.flush)

    def __repr__(self) -> str:
        return (
            f"CoralogixOTelLogger("
            f"app_name={self.app_name!r}, "
            f"subsystem_name={self.subsystem_name!r}, "
            f"logger_name={self.logger_name!r}, "
            f"api_key='***', "
            f"domain={self.domain!r}, "
            f"log_level={self.log_level_repr!r}, "
            f"cert_path={self.cert_path!r}"
            f")"
        )

    def __str__(self) -> str:
        return f"<Coralogix Logger | App: {self.app_name} | Subsystem: {self.subsystem_name} | Level: {self.log_level_repr}>"

    def _log(self, msg: str, payload: Dict[str, Any], level: Optional[str] = None, exc_info: ExcInfoType = None) -> None:
        emit_level = self._LEVEL_MAP.get(level.upper(), self.log_level_int) if level else self.log_level_int
        try:
            json.dumps(payload)
            self.logger.log(emit_level, msg, extra={"payload": payload}, exc_info=exc_info)
        except TypeError as e:
            fallback_extra = {
                "payload": {
                    "event_type": "logger_serialization_error",
                    "error": str(e),
                    "app": self.app_name
                }
            }
            self.logger.error("Serialization Error", extra=fallback_extra, exc_info=e)

    def _transform(self, level: str, msg: str, payload: Optional[Dict[str, Any]] = None, exc_info: ExcInfoType = None) -> None:
        safe_payload = {"message": msg}
        if payload is not None:
            if isinstance(payload, dict):
                safe_payload.update(payload)
            else:
                safe_payload.update({
                    "event_type": "logger_payload_type_error",
                    "logger_warning": f"Passed an invalid payload type ({type(payload).__name__}). Expected 'dict'.",
                    "rejected_raw_payload": str(payload)[:500]
                })
                level = "ERROR"
        self._log(msg, safe_payload, level=level, exc_info=exc_info)

    def debug(self, msg: str, payload: Optional[Dict[str, Any]] = None, exc_info: ExcInfoType = None) -> None:
        self._transform("DEBUG", msg, payload, exc_info=exc_info)

    def info(self, msg: str, payload: Optional[Dict[str, Any]] = None, exc_info: ExcInfoType = None) -> None:
        self._transform("INFO", msg, payload, exc_info=exc_info)

    def warning(self, msg: str, payload: Optional[Dict[str, Any]] = None, exc_info: ExcInfoType = None) -> None:
        self._transform("WARNING", msg, payload, exc_info=exc_info)

    def error(self, msg: str, payload: Optional[Dict[str, Any]] = None, exc_info: ExcInfoType = None) -> None:
        self._transform("ERROR", msg, payload, exc_info=exc_info)

    def critical(self, msg: str, payload: Optional[Dict[str, Any]] = None, exc_info: ExcInfoType = None) -> None:
        self._transform("CRITICAL", msg, payload, exc_info=exc_info)

    def flush(self) -> Tuple[bool, str]:
        """
        Forces an immediate flush of the telemetry pipeline.
        Returns:
            Tuple[bool, str]: (Success boolean, Exact Error String if it failed)
        """
        # Imports done locally to prevent NameError during Python atexit teardown sequence
        import sys

        if not (hasattr(self, 'provider') and hasattr(self.provider, 'force_flush')):
            return True, ""

        # Clear any errors from previous background attempts
        if hasattr(self, '_error_capture'):
            self._error_capture.errors.clear()

        # Trigger flush, giving the gRPC exporter up to 30 seconds to connect and upload
        success = self.provider.force_flush(timeout_millis=30000)

        # Check if our interceptor caught any errors
        has_errors = hasattr(self, '_error_capture') and len(self._error_capture.errors) > 0

        # If OTel reports success AND no errors were caught, we are good!
        if success and not has_errors:
            return True, ""

        # Grab the exact error from the OTel gRPC library
        if has_errors:
            exact_error = " | ".join(self._error_capture.errors)
        else:
            exact_error = "Connection hung or failed silently"

        return False, exact_error
