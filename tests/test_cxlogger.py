import os
import sys
import pytest
import logging
from unittest.mock import patch, MagicMock

from cxlogger.cxlogger import CoralogixOTelLogger, _CallerMetadataFilter
from cxlogger.exceptions import CoralogixConfigurationError
from opentelemetry.instrumentation.logging.handler import LoggingHandler


class _FakeLoggerProvider:
    """Minimal LoggerProvider replacement used to isolate unit tests from global OTel state."""

    def __init__(self, resource=None):
        self.resource = resource
        self.processors = []
        self.force_flush = MagicMock(return_value=True)

    def add_log_record_processor(self, processor):
        self.processors.append(processor)


@pytest.fixture(autouse=True)
def mock_otel_infrastructure():
    grpc_logger = logging.getLogger(
        "opentelemetry.exporter.otlp.proto.grpc"
    )

    original_handlers = list(grpc_logger.handlers)
    original_level = grpc_logger.level
    original_propagate = grpc_logger.propagate

    grpc_logger.handlers.clear()
    grpc_logger.setLevel(logging.NOTSET)
    grpc_logger.propagate = True

    existing_logger_names = set(
        logging.Logger.manager.loggerDict
    )

    with patch(
        "cxlogger.cxlogger.LoggerProvider",
        _FakeLoggerProvider
    ), patch(
        "cxlogger.cxlogger.otel_logs.get_logger_provider",
        return_value=object()
    ) as mock_get_provider, patch(
        "cxlogger.cxlogger.otel_logs.set_logger_provider"
    ) as mock_set_provider, patch(
        "cxlogger.cxlogger.OTLPLogExporter"
    ) as mock_exporter, patch(
        "cxlogger.cxlogger.BatchLogRecordProcessor"
    ) as mock_processor, patch(
        "cxlogger.cxlogger.Resource.create"
    ) as mock_resource:

        yield {
            "get_provider": mock_get_provider,
            "set_provider": mock_set_provider,
            "exporter": mock_exporter,
            "processor": mock_processor,
            "resource": mock_resource,
        }

    grpc_logger.handlers.clear()
    grpc_logger.handlers.extend(original_handlers)
    grpc_logger.setLevel(original_level)
    grpc_logger.propagate = original_propagate

    # Remove loggers created by an individual test so handlers/filters do not
    # leak into later tests through Python's process-wide logger registry.
    new_logger_names = (
        set(logging.Logger.manager.loggerDict)
        - existing_logger_names
    )

    for logger_name in new_logger_names:
        logger_obj = logging.Logger.manager.loggerDict.get(
            logger_name
        )

        if isinstance(logger_obj, logging.Logger):
            logger_obj.handlers.clear()
            logger_obj.filters.clear()

        logging.Logger.manager.loggerDict.pop(
            logger_name,
            None
        )


@pytest.fixture
def clean_env():
    with patch.dict(os.environ, {}, clear=True):
        yield


class TestCoralogixOTelLogger:
    # ==========================================
    # 1. INITIALIZATION & CONFIGURATION TESTS
    # ==========================================

    def test_init_fails_when_both_keys_missing(
        self,
        clean_env
    ):
        with pytest.raises(
            CoralogixConfigurationError,
            match="Coralogix API key is missing"
        ):
            CoralogixOTelLogger(
                app_name="app",
                subsystem_name="sub"
            )

    def test_init_succeeds_with_constructor_arg_only(
        self,
        clean_env
    ):
        logger = CoralogixOTelLogger(
            app_name="app",
            subsystem_name="sub",
            api_key="explicit-key-123"
        )

        assert logger.app_name == "app"
        assert logger.subsystem_name == "sub"

    @patch.dict(
        os.environ,
        {"CORALOGIX_API_KEY": "env-key-456"}
    )
    def test_init_succeeds_with_env_var_only(self):
        logger = CoralogixOTelLogger(
            app_name="app",
            subsystem_name="sub"
        )

        assert logger.logger_name == "cx_app_sub"

    def test_init_with_explicit_args(
        self,
        clean_env
    ):
        logger = CoralogixOTelLogger(
            app_name="test-app",
            subsystem_name="test-sub",
            logger_name="my_custom_logger",
            api_key="explicit-key",
            domain="custom.coralogix.com",
            log_level="debug",
            flush_delay_ms=5000
        )

        assert logger.domain == "custom.coralogix.com"
        assert logger.log_level_int == logging.DEBUG
        assert logger.logger_name == "my_custom_logger"

    @patch.dict(
        os.environ,
        {
            "CORALOGIX_API_KEY": "env-key",
            "CORALOGIX_REGION": "EU2"
        }
    )
    def test_init_with_env_region(self):
        logger = CoralogixOTelLogger(
            app_name="app",
            subsystem_name="sub"
        )

        assert logger.domain == "eu2.coralogix.com"

    @patch.dict(
        os.environ,
        {"CORALOGIX_API_KEY": "env-key"}
    )
    def test_init_default_region(self):
        logger = CoralogixOTelLogger(
            app_name="app",
            subsystem_name="sub"
        )

        assert logger.domain == "us1.coralogix.com"

    def test_exporter_configuration(
        self,
        mock_otel_infrastructure,
        clean_env
    ):
        CoralogixOTelLogger(
            app_name="app",
            subsystem_name="sub",
            api_key="test-key",
            domain="eu2.coralogix.com"
        )

        mock_exporter = mock_otel_infrastructure[
            "exporter"
        ]

        mock_exporter.assert_called_once_with(
            endpoint=(
                "https://ingress.eu2.coralogix.com:443"
            ),
            headers={
                "authorization": "Bearer test-key"
            }
        )

    def test_explicit_api_key_overrides_environment(
        self,
        mock_otel_infrastructure
    ):
        with patch.dict(
            os.environ,
            {"CORALOGIX_API_KEY": "env-key"}
        ):
            CoralogixOTelLogger(
                app_name="app",
                subsystem_name="sub",
                api_key="explicit-key"
            )

        _, kwargs = mock_otel_infrastructure[
            "exporter"
        ].call_args

        assert (
            kwargs["headers"]["authorization"]
            == "Bearer explicit-key"
        )

    def test_custom_certificate_is_passed_to_exporter(
        self,
        mock_otel_infrastructure,
        clean_env
    ):
        with patch(
            "cxlogger.cxlogger.os.path.exists",
            return_value=True
        ):
            CoralogixOTelLogger(
                app_name="app",
                subsystem_name="sub",
                api_key="test-key",
                cert_path="/tmp/custom-ca.pem"
            )

        _, kwargs = mock_otel_infrastructure[
            "exporter"
        ].call_args

        assert (
            kwargs["certificate_file"]
            == "/tmp/custom-ca.pem"
        )

    # ==========================================
    # 2. OTEL PIPELINE & LOGGER INTEGRATION
    # ==========================================

    def test_flush_delay_parameter_routing(
        self,
        mock_otel_infrastructure,
        clean_env
    ):
        CoralogixOTelLogger(
            app_name="app",
            subsystem_name="sub",
            api_key="test-key",
            flush_delay_ms=200
        )

        mock_processor = mock_otel_infrastructure[
            "processor"
        ]

        mock_processor.assert_called_once()

        _, kwargs = mock_processor.call_args

        assert kwargs["schedule_delay_millis"] == 200
        assert kwargs["max_export_batch_size"] == 50
        assert kwargs["max_queue_size"] == 2048

    def test_additive_logger_behavior(
        self,
        clean_env
    ):
        native_logger = logging.getLogger(
            "company.main.logger"
        )

        stream_handler = logging.StreamHandler()
        native_logger.addHandler(stream_handler)

        CoralogixOTelLogger(
            app_name="app",
            subsystem_name="sub",
            api_key="test-key",
            logger_name="company.main.logger"
        )

        assert stream_handler in native_logger.handlers

        otel_handlers = [
            handler
            for handler in native_logger.handlers
            if isinstance(handler, LoggingHandler)
        ]

        assert len(otel_handlers) == 1
        assert otel_handlers[0]._log_code_attributes is True

        assert any(
            isinstance(
                filter_,
                _CallerMetadataFilter
            )
            for filter_ in native_logger.filters
        )

    def test_does_not_add_duplicate_otel_handler(
        self,
        mock_otel_infrastructure,
        clean_env
    ):
        existing_provider = _FakeLoggerProvider()

        mock_otel_infrastructure[
            "get_provider"
        ].return_value = existing_provider

        CoralogixOTelLogger(
            app_name="app",
            subsystem_name="sub",
            logger_name="shared_logger",
            api_key="test-key"
        )

        CoralogixOTelLogger(
            app_name="app",
            subsystem_name="sub",
            logger_name="shared_logger",
            api_key="test-key"
        )

        shared_logger = logging.getLogger(
            "shared_logger"
        )

        assert sum(
            isinstance(handler, LoggingHandler)
            for handler in shared_logger.handlers
        ) == 1

    def test_reuses_existing_logger_provider(
        self,
        mock_otel_infrastructure,
        clean_env
    ):
        existing_provider = _FakeLoggerProvider()

        mock_otel_infrastructure[
            "get_provider"
        ].return_value = existing_provider

        logger = CoralogixOTelLogger(
            app_name="app",
            subsystem_name="sub",
            api_key="explicit-key"
        )

        assert logger.provider is existing_provider

        mock_otel_infrastructure[
            "resource"
        ].assert_not_called()

        mock_otel_infrastructure[
            "exporter"
        ].assert_not_called()

        mock_otel_infrastructure[
            "processor"
        ].assert_not_called()

        mock_otel_infrastructure[
            "set_provider"
        ].assert_not_called()

    # ==========================================
    # 3. OTEL/gRPC INTERNAL ERROR LOGGING
    # ==========================================

    def test_otel_grpc_logger_is_configured_for_stdout(
        self,
        clean_env
    ):
        CoralogixOTelLogger(
            app_name="app",
            subsystem_name="sub",
            api_key="test-key"
        )

        grpc_logger = logging.getLogger(
            "opentelemetry.exporter.otlp.proto.grpc"
        )

        assert grpc_logger.level == logging.WARNING
        assert grpc_logger.propagate is False

        assert any(
            isinstance(
                handler,
                logging.StreamHandler
            )
            and handler.stream is sys.stdout
            and handler.level == logging.WARNING
            for handler in grpc_logger.handlers
        )

    def test_otel_grpc_warning_is_written_to_stdout(
        self,
        clean_env,
        capsys
    ):
        CoralogixOTelLogger(
            app_name="app",
            subsystem_name="sub",
            api_key="test-key"
        )

        exporter_logger = logging.getLogger(
            "opentelemetry.exporter.otlp.proto.grpc.exporter"
        )

        exporter_logger.warning(
            "gRPC request failed: UNAUTHENTICATED"
        )

        captured = capsys.readouterr()

        assert "UNAUTHENTICATED" in captured.out
        assert "WARNING" in captured.out
        assert (
            "opentelemetry.exporter.otlp.proto.grpc.exporter"
            in captured.out
        )

    def test_does_not_add_duplicate_grpc_stdout_handler(
        self,
        clean_env
    ):
        CoralogixOTelLogger(
            app_name="app-one",
            subsystem_name="sub",
            api_key="test-key"
        )

        CoralogixOTelLogger(
            app_name="app-two",
            subsystem_name="sub",
            api_key="test-key"
        )

        grpc_logger = logging.getLogger(
            "opentelemetry.exporter.otlp.proto.grpc"
        )

        stdout_handlers = [
            handler
            for handler in grpc_logger.handlers
            if isinstance(
                handler,
                logging.StreamHandler
            )
            and handler.stream is sys.stdout
        ]

        assert len(stdout_handlers) == 1

    # ==========================================
    # 4. STRING REPRESENTATION TESTS
    # ==========================================

    @patch.dict(
        os.environ,
        {"CORALOGIX_API_KEY": "env-key"}
    )
    def test_str_and_repr(self):
        logger = CoralogixOTelLogger(
            app_name="app",
            subsystem_name="sub",
            log_level="warning"
        )

        assert str(logger) == (
            "<Coralogix Logger | "
            "App: app | "
            "Subsystem: sub | "
            "Level: WARNING>"
        )

        repr_str = repr(logger)

        assert "app_name='app'" in repr_str
        assert "api_key='***'" in repr_str

    # ==========================================
    # 5. PAYLOAD TRANSFORMATION & SAFETY TESTS
    # ==========================================

    @patch.dict(
        os.environ,
        {"CORALOGIX_API_KEY": "env-key"}
    )
    def test_valid_payload_transformation(self):
        logger = CoralogixOTelLogger(
            app_name="app",
            subsystem_name="sub"
        )

        with patch.object(
            logger.logger,
            "log"
        ) as mock_log:
            logger.info(
                "Test message",
                payload={
                    "user": "john.doe"
                }
            )

            args, kwargs = mock_log.call_args

            assert args[0] == logging.INFO
            assert args[1] == "Test message"

            assert (
                kwargs["extra"]["payload"]["message"]
                == "Test message"
            )

            assert (
                kwargs["extra"]["payload"]["user"]
                == "john.doe"
            )

    @patch.dict(
        os.environ,
        {"CORALOGIX_API_KEY": "env-key"}
    )
    def test_invalid_payload_type_defense(self):
        logger = CoralogixOTelLogger(
            app_name="app",
            subsystem_name="sub"
        )

        with patch.object(
            logger.logger,
            "log"
        ) as mock_log:
            logger.info(
                "Test message",
                payload=[
                    "invalid",
                    "list"
                ]
            )

            args, kwargs = mock_log.call_args
            payload = kwargs["extra"]["payload"]

            assert args[0] == logging.ERROR
            assert args[1] == "Test message"

            assert payload["message"] == "Test message"

            assert (
                payload["event_type"]
                == "logger_payload_type_error"
            )

            assert (
                "invalid payload type (list)"
                in payload["logger_warning"]
            )

    @patch.dict(
        os.environ,
        {"CORALOGIX_API_KEY": "env-key"}
    )
    def test_unserializable_json_defense(self):
        logger = CoralogixOTelLogger(
            app_name="app",
            subsystem_name="sub"
        )

        with patch.object(
            logger.logger,
            "error"
        ) as mock_error:
            logger.info(
                "Test message",
                payload={
                    "bad_key": {
                        1,
                        2,
                        3
                    }
                }
            )

            args, kwargs = mock_error.call_args

            assert args[0] == "Serialization Error"

            assert (
                kwargs["extra"]["payload"]["event_type"]
                == "logger_serialization_error"
            )

            assert (
                "is not JSON serializable"
                in kwargs["extra"]["payload"]["error"]
            )

    # ==========================================
    # 6. LOGGING METHOD ROUTING TESTS
    # ==========================================

    @patch.dict(
        os.environ,
        {"CORALOGIX_API_KEY": "env-key"}
    )
    @pytest.mark.parametrize(
        "method_name, expected_level",
        [
            ("debug", logging.DEBUG),
            ("info", logging.INFO),
            ("warning", logging.WARNING),
            ("error", logging.ERROR),
            ("critical", logging.CRITICAL),
        ]
    )
    def test_log_level_routing(
        self,
        method_name,
        expected_level
    ):
        logger = CoralogixOTelLogger(
            app_name="app",
            subsystem_name="sub"
        )

        with patch.object(
            logger.logger,
            "log"
        ) as mock_log:
            getattr(
                logger,
                method_name
            )("Test route")

            args, _ = mock_log.call_args

            assert args[0] == expected_level

    @patch.dict(
        os.environ,
        {"CORALOGIX_API_KEY": "env-key"}
    )
    def test_exc_info_is_forwarded(self):
        logger = CoralogixOTelLogger(
            app_name="app",
            subsystem_name="sub"
        )

        with patch.object(
            logger.logger,
            "log"
        ) as mock_log:
            logger.error(
                "Operation failed",
                exc_info=True
            )

            _, kwargs = mock_log.call_args

            assert kwargs["exc_info"] is True

    # ==========================================
    # 7. FLUSH TESTS
    # ==========================================

    @patch.dict(
        os.environ,
        {"CORALOGIX_API_KEY": "env-key"}
    )
    def test_force_flush_success(self):
        logger = CoralogixOTelLogger(
            app_name="app",
            subsystem_name="sub"
        )

        logger.provider.force_flush = MagicMock(
            return_value=True
        )

        result = logger.flush()

        assert result is True

        logger.provider.force_flush.assert_called_once_with(
            timeout_millis=30_000
        )

    @patch.dict(
        os.environ,
        {"CORALOGIX_API_KEY": "env-key"}
    )
    def test_force_flush_timeout(self):
        logger = CoralogixOTelLogger(
            app_name="app",
            subsystem_name="sub"
        )

        logger.provider.force_flush = MagicMock(
            return_value=False
        )

        result = logger.flush()

        assert result is False

        logger.provider.force_flush.assert_called_once_with(
            timeout_millis=30_000
        )

    def test_flush_returns_true_when_provider_is_missing(
        self
    ):
        logger = object.__new__(
            CoralogixOTelLogger
        )

        assert logger.flush() is True

    # ==========================================
    # 8. OTEL API COMPATIBILITY
    # ==========================================

    def test_import_uses_no_deprecated_otel_modules(self):
        import subprocess

        # Scoped to cxlogger.cxlogger: upstream OTel packages may still raise their own deprecations.
        result = subprocess.run(
            [sys.executable, "-W", "error::DeprecationWarning:cxlogger.cxlogger", "-c", "import cxlogger"],
            capture_output=True,
            text=True
        )

        assert result.returncode == 0, result.stderr

    # ==========================================
    # 9. CALLER METADATA FILTER TESTS
    # ==========================================

    def test_caller_metadata_filter_rewrites_record(
        self
    ):
        filter_instance = _CallerMetadataFilter()

        record = logging.LogRecord(
            name="test",
            level=logging.INFO,
            pathname="/dummy/path/cxlogger.py",
            lineno=144,
            msg="test",
            args=(),
            exc_info=None
        )

        filter_instance.filter(record)

        assert record.filename != "cxlogger.py"
        assert record.filename == os.path.basename(
            __file__
        )
