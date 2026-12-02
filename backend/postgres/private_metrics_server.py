"""Opt-in private IPv4 mutual-TLS server for the operations metrics WSGI app.

The server binds only to loopback or RFC1918 IPv4 addresses and requires a
client certificate issued by a dedicated metrics-client CA. The WSGI gateway
must still enforce its bearer identity and exact supervisor authorization.
No listener is created until start() is explicitly called.
"""
import ipaddress
import math
import os
import socketserver
import ssl
import threading
import time
from wsgiref.simple_server import ServerHandler, WSGIServer, WSGIRequestHandler


_PRIVATE_NETWORKS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
)
_MIN_SOCKET_TIMEOUT = 0.1
_MAX_SOCKET_TIMEOUT = 10.0
_MIN_CLOSE_TIMEOUT = 0.01
_MAX_CLOSE_TIMEOUT = 30.0


def _bind_host(value):
    if not isinstance(value, str):
        raise ValueError("metrics_bind_host_invalid")
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        raise ValueError("metrics_bind_host_invalid") from None
    if address.version != 4 or not (
            address.is_loopback or any(address in network for network in _PRIVATE_NETWORKS)):
        raise ValueError("metrics_bind_host_must_be_loopback_or_rfc1918")
    return str(address)


def _port(value):
    if type(value) is not int or not 0 <= value <= 65535:
        raise ValueError("metrics_bind_port_invalid")
    return value


def _timeout(value, *, minimum, maximum, code):
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or not minimum <= value <= maximum):
        raise ValueError(code)
    return float(value)


def _tls_paths(certificate_file, private_key_file, client_ca_file):
    try:
        paths = tuple(os.fspath(path) for path in (
            certificate_file, private_key_file, client_ca_file,
        ))
    except TypeError:
        raise ValueError("metrics_tls_files_required") from None
    if any(not isinstance(path, str) or not path for path in paths):
        raise ValueError("metrics_tls_files_required")
    return paths


class _NullWriter:
    def write(self, value):
        return len(value)

    def flush(self):
        return None


_NULL_WRITER = _NullWriter()


class _MetricsServerHandler(ServerHandler):
    server_software = "FuelOpsMetrics"


class _QuietMetricsHandler(WSGIRequestHandler):
    server_version = "FuelOpsMetrics"
    sys_version = ""

    def version_string(self):
        return self.server_version

    def log_message(self, _format, *args):
        # Request paths and headers are intentionally not written to logs.
        return None

    def get_stderr(self):
        # Do not let the standard WSGI handler print exception details that
        # could contain credentials or request data.
        return _NULL_WRITER

    def handle(self):
        # Use a fixed ServerHandler class to avoid exposing the Python version
        # in the HTTP Server response header.
        self.raw_requestline = self.rfile.readline(65537)
        if len(self.raw_requestline) > 65536:
            self.requestline = ""
            self.request_version = ""
            self.command = ""
            self.send_error(414)
            return
        if not self.parse_request():
            return
        handler = _MetricsServerHandler(
            self.rfile, self.wfile, self.get_stderr(), self.get_environ(),
            multithread=False,
        )
        handler.request_handler = self
        handler.run(self.server.get_app())


class _PrivateMetricsWSGIServer(WSGIServer):
    allow_reuse_address = False
    request_queue_size = 8

    def __init__(self, address, application, handler_class, tls_context,
                 socket_timeout_seconds):
        self._tls_context = tls_context
        self._tls_context_lock = threading.Lock()
        self._socket_timeout_seconds = socket_timeout_seconds
        super().__init__(address, handler_class)
        self.set_app(application)

    def replace_tls_context(self, context):
        """Atomically use a validated context for subsequent TLS handshakes."""
        if not isinstance(context, ssl.SSLContext):
            raise ValueError("metrics_tls_context_invalid")
        with self._tls_context_lock:
            self._tls_context = context

    def server_bind(self):
        # Avoid HTTPServer.server_bind's reverse-DNS lookup. Bind only the
        # already validated IP literal supplied by the caller.
        socketserver.TCPServer.server_bind(self)
        self.server_name = self.server_address[0]
        self.server_port = self.server_address[1]
        self.setup_environ()

    def get_request(self):
        connection, address = socketserver.TCPServer.get_request(self)
        connection.settimeout(self._socket_timeout_seconds)
        with self._tls_context_lock:
            tls_context = self._tls_context
        try:
            secure = tls_context.wrap_socket(connection, server_side=True)
        except (OSError, ssl.SSLError):
            connection.close()
            raise
        secure.settimeout(self._socket_timeout_seconds)
        return secure, address

    def handle_error(self, _request, _client_address):
        # TLS handshake failures and request errors are deliberately silent;
        # no peer-supplied values or exception strings are retained.
        return None


class PrivateMetricsTLSServer:
    """Serve one WSGI metrics app on a private IPv4 socket with mandatory mTLS.

    Construction is inert. start() creates the listener and a single
    synchronous WSGI serving thread; one scrape is handled at a time. close()
    stops accepting requests and waits for the active request to finish.

    The client CA should be dedicated to monitoring clients. The application
    remains responsible for its independent bearer-token verification and
    exact global-supervisor authorization.
    """

    def __init__(self, application, *, certificate_file, private_key_file,
                 client_ca_file, host="127.0.0.1", port=9443,
                 socket_timeout_seconds=5.0):
        if not callable(application):
            raise ValueError("metrics_wsgi_application_required")
        self._application = application
        self._host = _bind_host(host)
        self._port = _port(port)
        if self._port == 0 and not ipaddress.ip_address(self._host).is_loopback:
            raise ValueError("metrics_ephemeral_port_loopback_only")
        self._socket_timeout = _timeout(
            socket_timeout_seconds, minimum=_MIN_SOCKET_TIMEOUT,
            maximum=_MAX_SOCKET_TIMEOUT, code="metrics_socket_timeout_invalid",
        )
        self._certificate_file, self._private_key_file, self._client_ca_file = (
            _tls_paths(certificate_file, private_key_file, client_ca_file)
        )
        self._lock = threading.Lock()
        self._close_lock = threading.Lock()
        self._state = "new"
        self._server = None
        self._thread = None
        self._shutdown_thread = None

    def _context(self, paths=None):
        if paths is None:
            paths = (
                self._certificate_file,
                self._private_key_file,
                self._client_ca_file,
            )
        certificate_file, private_key_file, client_ca_file = paths
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.options |= ssl.OP_NO_COMPRESSION
        if hasattr(ssl, "OP_NO_RENEGOTIATION"):
            context.options |= ssl.OP_NO_RENEGOTIATION
        context.verify_mode = ssl.CERT_REQUIRED
        context.load_cert_chain(
            certfile=certificate_file,
            keyfile=private_key_file,
        )
        context.load_verify_locations(cafile=client_ca_file)
        return context

    def start(self):
        """Create the private TLS listener and start serving explicitly."""
        with self._lock:
            if self._state != "new":
                raise RuntimeError("metrics_tls_server_not_startable")
            self._state = "starting"

        server = None
        try:
            context = self._context()
            server = _PrivateMetricsWSGIServer(
                (self._host, self._port), self._application,
                _QuietMetricsHandler, context, self._socket_timeout,
            )
            thread = threading.Thread(
                target=server.serve_forever,
                kwargs={"poll_interval": 0.1},
                name="fuelops-private-metrics-tls",
                daemon=True,
            )
            thread.start()
        except Exception:
            if server is not None:
                try:
                    server.server_close()
                except Exception:
                    pass
            with self._lock:
                self._state = "failed"
            raise RuntimeError("metrics_tls_server_start_failed") from None

        with self._lock:
            self._server = server
            self._thread = thread
            self._state = "running"
        return self

    def reload_certificates(self, *, certificate_file=None,
                            private_key_file=None, client_ca_file=None):
        """Validate a complete replacement bundle and swap future handshakes.

        Supply all three paths together, or omit all three to reload the
        currently configured files. Existing TLS connections are not
        interrupted. A failed candidate never replaces the active context.
        """
        supplied = (certificate_file, private_key_file, client_ca_file)
        if any(path is not None for path in supplied) and not all(
                path is not None for path in supplied):
            raise ValueError("metrics_tls_files_required")

        with self._lock:
            if self._state != "running" or self._server is None:
                raise RuntimeError("metrics_tls_server_not_running")
            server = self._server
            current_paths = (
                self._certificate_file,
                self._private_key_file,
                self._client_ca_file,
            )

        paths = _tls_paths(*(supplied if all(
            path is not None for path in supplied
        ) else current_paths))
        try:
            candidate = self._context(paths)
        except Exception:
            # Keep the last-known-good context and never disclose file paths,
            # OpenSSL diagnostics, certificate contents or private-key data.
            raise RuntimeError("metrics_tls_certificate_reload_failed") from None

        with self._lock:
            if self._state != "running" or self._server is not server:
                raise RuntimeError("metrics_tls_server_not_running")
            server.replace_tls_context(candidate)
            self._certificate_file, self._private_key_file, self._client_ca_file = paths
        return True

    @property
    def bound_port(self):
        with self._lock:
            if self._state != "running" or self._server is None:
                return None
            return self._server.server_port

    def close(self, *, timeout_seconds=5.0):
        """Stop accepting, drain the current request and close the listener.

        A False result means shutdown did not finish within the caller's
        bounded wait; call close() again after the active request settles.
        Do not close the underlying metrics host/pools until this returns True.
        """
        timeout = _timeout(
            timeout_seconds, minimum=_MIN_CLOSE_TIMEOUT,
            maximum=_MAX_CLOSE_TIMEOUT, code="metrics_close_timeout_invalid",
        )
        deadline = time.monotonic() + timeout
        with self._close_lock:
            with self._lock:
                if self._state in ("new", "closed"):
                    return True
                if self._state == "failed":
                    self._state = "closed"
                    return True
                if self._state not in ("running", "closing", "stopped"):
                    return False
                self._state = "closing"
                server = self._server
                thread = self._thread
                shutdown_thread = self._shutdown_thread
                if shutdown_thread is None:
                    shutdown_thread = threading.Thread(
                        target=server.shutdown,
                        name="fuelops-private-metrics-shutdown",
                        daemon=True,
                    )
                    self._shutdown_thread = shutdown_thread
                    shutdown_thread.start()

            if thread is threading.current_thread():
                return False
            shutdown_thread.join(max(0.0, deadline - time.monotonic()))
            if shutdown_thread.is_alive():
                return False
            server.server_close()
            thread.join(max(0.0, deadline - time.monotonic()))
            if thread.is_alive():
                return False
            with self._lock:
                self._state = "closed"
            return True

    def status_snapshot(self):
        """Return lifecycle state only; never expose paths or peer identity."""
        with self._lock:
            state = self._state
            thread = self._thread
        if state == "running" and thread is not None and not thread.is_alive():
            state = "stopped"
        return {"state": state}
