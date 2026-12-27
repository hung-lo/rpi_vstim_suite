import signal

import pytest


@pytest.fixture
def default_stop_signals():
    """Undo ignored signals, which background shell jobs and `nohup` pass to children."""
    handlers = {
        signal.SIGINT: signal.default_int_handler,
        signal.SIGTERM: signal.SIG_DFL,
        signal.SIGHUP: signal.SIG_DFL,
    }
    previous = {signum: signal.signal(signum, handler) for signum, handler in handlers.items()}
    yield
    for signum, handler in previous.items():
        signal.signal(signum, handler)
