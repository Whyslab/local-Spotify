"""
Smoke test for the production launcher.

Nothing else imports adder/server.py, so a change that broke its imports went
undetected until systemd tried to start the service. Importing it here means
the test suite fails first instead.
"""

import importlib
import os

os.environ.setdefault("API_TOKEN", "test-token")


def test_server_module_imports():
    module = importlib.import_module("adder.server")
    assert hasattr(module, "main")


def test_server_has_host_and_port():
    module = importlib.import_module("adder.server")
    assert isinstance(module.PORT, int)
    assert isinstance(module.HOST, str)
    assert module.HOST, "HOST must not be empty"


def test_entry_point_is_callable():
    module = importlib.import_module("adder.server")
    assert callable(module.main)


def test_successful_health_polls_stay_out_of_the_journal():
    """Сторож опрашивает /health каждые 10 с: 360 строк в час в журнале."""
    import logging

    from adder import app as app_module  # noqa: F401 -- вешает фильтр

    access = logging.getLogger("uvicorn.access")

    def record(path, status):
        return logging.LogRecord(
            "uvicorn.access",
            logging.INFO,
            __file__,
            1,
            '%s - "%s %s HTTP/%s" %d',
            ("127.0.0.1:1", "GET", path, "1.1", status),
            None,
        )

    assert not access.filter(record("/health", 200))
    assert not access.filter(record("/health?full=1", 200))
    assert access.filter(record("/health", 503))
    assert access.filter(record("/api/library", 200))
