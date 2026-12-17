"""One application lifespan and shutdown sequence for the two local listeners."""
import asyncio
import logging
import signal
from contextlib import nullcontext

import uvicorn
from starlette.responses import Response


class RequestLogFilter(logging.Filter):
    """Uvicorn logs HTTP URLs on access and WebSocket URLs on error."""

    def filter(self, record):
        if isinstance(record.args, tuple):
            if record.name == "uvicorn.access" and len(record.args) == 5:
                index = 2
            elif "WebSocket %s" in str(record.msg) and len(record.args) >= 2:
                index = 1
            else:
                return True
            values = list(record.args)
            values[index] = str(values[index]).partition("?")[0]
            record.args = tuple(values)
        return True


def install_log_filters():
    for channel in ("uvicorn.access", "uvicorn.error"):
        logger = logging.getLogger(channel)
        if not any(isinstance(f, RequestLogFilter) for f in logger.filters):
            logger.addFilter(RequestLogFilter())


def dashboard_only(app):
    """Expose the UI and its APIs on the optional LAN listener."""
    async def dashboard(scope, receive, send):
        path = scope["path"]
        if scope["type"] == "websocket":
            if path != "/ws":
                return await send({"type": "websocket.close", "code": 1008})
        elif (path not in ("/", "/app", "/health", "/readyz")
              and not path.startswith(("/api/", "/app/", "/auth/", "/session/", "/explain/", "/export/"))):
            return await Response(status_code=404)(scope, receive, send)
        return await app({**scope, "ledger.dashboard_only": True}, receive, send)
    return dashboard


class _Listener(uvicorn.Server):
    # The parent owns signal handling for both servers. Older supported
    # Uvicorn releases call install_signal_handlers instead.
    def capture_signals(self):
        return nullcontext()

    def install_signal_handlers(self):
        pass


async def serve_both(app, host, port, tls_port, cert, key):
    if port == tls_port:
        raise ValueError("Use separate ports for HTTP and HTTPS.")
    plain = _Listener(uvicorn.Config(app, host=host, port=port, lifespan="off"))
    secure = _Listener(uvicorn.Config(dashboard_only(app), host=host, port=tls_port, lifespan="off",
                                      ssl_certfile=str(cert), ssl_keyfile=str(key)))

    def shutdown(sig, frame):
        for listener in (plain, secure):
            listener.handle_exit(sig, frame)

    previous = {sig: signal.signal(sig, shutdown) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        async with app.router.lifespan_context(app):
            tasks = [asyncio.create_task(server.serve()) for server in (plain, secure)]
            try:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                plain.should_exit = secure.should_exit = True
                await asyncio.gather(*tasks)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
