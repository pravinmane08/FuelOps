"""Synthetic mutual-TLS and private-bind contracts for the metrics server."""
import http.client
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import unittest

from postgres.private_metrics_server import PrivateMetricsTLSServer, _bind_host


def wsgi_app(environ, start_response):
    if environ.get("HTTP_AUTHORIZATION") != "Bearer synthetic-metrics-token":
        start_response("401 Unauthorized", [("Content-Type", "application/json")])
        return [b'{"error":"authentication_required"}']
    start_response("200 OK", [("Content-Type", "text/plain")])
    return [b"synthetic-metrics\n"]


@unittest.skipUnless(shutil.which("openssl"), "OpenSSL is required for ephemeral TLS fixtures")
class PrivateMetricsTLSServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory(prefix="fuelops-mtls-")
        root = Path(cls.directory.name)
        cls.ca = root / "ca.crt"
        cls.ca_key = root / "ca.key"
        cls.server_cert = root / "server.crt"
        cls.server_key = root / "server.key"
        cls.client_cert = root / "client.crt"
        cls.client_key = root / "client.key"

        def run(*args):
            subprocess.run(
                ["openssl", *args], check=True, capture_output=True, timeout=15,
            )

        run("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-sha256",
            "-days", "1", "-keyout", str(cls.ca_key), "-out", str(cls.ca),
            "-subj", "/CN=FuelOps Synthetic Test CA",
            "-addext", "basicConstraints=critical,CA:TRUE",
            "-addext", "keyUsage=critical,keyCertSign,cRLSign")

        server_csr = root / "server.csr"
        server_ext = root / "server.ext"
        server_ext.write_text(
            "subjectAltName=IP:127.0.0.1\n"
            "extendedKeyUsage=serverAuth\n"
            "keyUsage=critical,digitalSignature,keyEncipherment\n",
            encoding="ascii",
        )
        run("req", "-newkey", "rsa:2048", "-nodes", "-keyout", str(cls.server_key),
            "-out", str(server_csr), "-subj", "/CN=127.0.0.1")
        run("x509", "-req", "-in", str(server_csr), "-CA", str(cls.ca),
            "-CAkey", str(cls.ca_key), "-CAcreateserial", "-out", str(cls.server_cert),
            "-days", "1", "-sha256", "-extfile", str(server_ext))

        rotated_server_csr = root / "rotated-server.csr"
        cls.rotated_server_cert = root / "rotated-server.crt"
        cls.rotated_server_key = root / "rotated-server.key"
        run("req", "-newkey", "rsa:2048", "-nodes",
            "-keyout", str(cls.rotated_server_key),
            "-out", str(rotated_server_csr),
            "-subj", "/CN=rotated.synthetic.invalid")
        run("x509", "-req", "-in", str(rotated_server_csr), "-CA", str(cls.ca),
            "-CAkey", str(cls.ca_key), "-CAcreateserial",
            "-out", str(cls.rotated_server_cert), "-days", "1",
            "-sha256", "-extfile", str(server_ext))

        client_csr = root / "client.csr"
        client_ext = root / "client.ext"
        client_ext.write_text(
            "extendedKeyUsage=clientAuth\n"
            "keyUsage=critical,digitalSignature,keyEncipherment\n",
            encoding="ascii",
        )
        run("req", "-newkey", "rsa:2048", "-nodes", "-keyout", str(cls.client_key),
            "-out", str(client_csr), "-subj", "/CN=synthetic-metrics-client")
        run("x509", "-req", "-in", str(client_csr), "-CA", str(cls.ca),
            "-CAkey", str(cls.ca_key), "-CAcreateserial", "-out", str(cls.client_cert),
            "-days", "1", "-sha256", "-extfile", str(client_ext))

    @classmethod
    def tearDownClass(cls):
        cls.directory.cleanup()

    def make_server(self, **kwargs):
        values = {
            "application": wsgi_app,
            "certificate_file": self.server_cert,
            "private_key_file": self.server_key,
            "client_ca_file": self.ca,
            "host": "127.0.0.1",
            "port": 0,
        }
        values.update(kwargs)
        return PrivateMetricsTLSServer(**values)

    def peer_certificate(self, server):
        client_context = ssl.create_default_context(cafile=str(self.ca))
        client_context.load_cert_chain(str(self.client_cert), str(self.client_key))
        connection = socket.create_connection(
            ("127.0.0.1", server.bound_port), timeout=2,
        )
        try:
            secure = client_context.wrap_socket(
                connection, server_hostname="127.0.0.1",
            )
            try:
                return secure.getpeercert(binary_form=True)
            finally:
                secure.close()
        except Exception:
            connection.close()
            raise

    def test_private_bind_policy_accepts_loopback_and_rfc1918_only(self):
        for host in ("127.0.0.1", "10.1.2.3", "172.16.0.1", "172.31.255.254", "192.168.1.20"):
            self.assertEqual(_bind_host(host), host)
        for host in ("8.8.8.8", "1.1.1.1", "192.0.2.1", "169.254.1.2",
                     "0.0.0.0", "224.0.0.1", "localhost", "::1"):
            with self.subTest(host=host), self.assertRaises(ValueError):
                _bind_host(host)

    def test_constructor_is_inert_and_configuration_is_bounded(self):
        server = self.make_server()
        self.assertEqual(server.status_snapshot(), {"state": "new"})
        self.assertIsNone(server.bound_port)
        self.assertTrue(server.close())
        for kwargs in (
            {"host": "8.8.8.8"}, {"host": "10.1.2.3", "port": 0},
            {"port": -1}, {"port": True},
            {"socket_timeout_seconds": 0}, {"socket_timeout_seconds": 11},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.make_server(**kwargs)

    def test_tls_requires_client_certificates_and_tls_1_2_minimum(self):
        context = self.make_server()._context()
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertEqual(context.minimum_version, ssl.TLSVersion.TLSv1_2)

    def test_mtls_does_not_replace_wsgi_bearer_gate(self):
        server = self.make_server().start()
        self.addCleanup(lambda: server.close(timeout_seconds=2))
        port = server.bound_port
        self.assertIsInstance(port, int)
        self.assertGreater(port, 0)

        client_context = ssl.create_default_context(cafile=str(self.ca))
        client_context.load_cert_chain(str(self.client_cert), str(self.client_key))
        unauthenticated = http.client.HTTPSConnection(
            "127.0.0.1", port, context=client_context, timeout=2,
        )
        unauthenticated.request("GET", "/v1/operations/metrics")
        denied = unauthenticated.getresponse()
        self.assertEqual(denied.status, 401)
        self.assertEqual(denied.read(), b'{"error":"authentication_required"}')
        unauthenticated.close()

        authenticated = http.client.HTTPSConnection(
            "127.0.0.1", port, context=client_context, timeout=2,
        )
        authenticated.request(
            "GET", "/v1/operations/metrics",
            headers={"Authorization": "Bearer synthetic-metrics-token"},
        )
        response = authenticated.getresponse()
        self.assertEqual(response.status, 200)
        self.assertEqual(response.read(), b"synthetic-metrics\n")
        self.assertEqual(response.getheader("Server"), "FuelOpsMetrics")
        authenticated.close()

    def test_client_certificate_is_mandatory(self):
        server = self.make_server().start()
        self.addCleanup(lambda: server.close(timeout_seconds=2))
        client_context = ssl.create_default_context(cafile=str(self.ca))
        connection = http.client.HTTPSConnection(
            "127.0.0.1", server.bound_port, context=client_context, timeout=2,
        )
        with self.assertRaises((OSError, ssl.SSLError, http.client.HTTPException)):
            connection.request("GET", "/v1/operations/metrics")
            response = connection.getresponse()
            response.read()
        connection.close()

    def test_close_is_bounded_and_can_be_retried_after_active_request(self):
        entered = threading.Event()
        release = threading.Event()

        def blocked_app(_environ, start_response):
            entered.set()
            release.wait(2)
            start_response("200 OK", [("Content-Type", "text/plain")])
            return [b"done"]

        server = self.make_server(application=blocked_app).start()
        client_context = ssl.create_default_context(cafile=str(self.ca))
        client_context.load_cert_chain(str(self.client_cert), str(self.client_key))

        def request():
            connection = http.client.HTTPSConnection(
                "127.0.0.1", server.bound_port, context=client_context, timeout=3,
            )
            try:
                connection.request("GET", "/metrics")
                connection.getresponse().read()
            finally:
                connection.close()

        worker = threading.Thread(target=request)
        worker.start()
        self.assertTrue(entered.wait(1))
        self.assertFalse(server.close(timeout_seconds=0.02))
        release.set()
        worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertTrue(server.close(timeout_seconds=2))
        self.assertEqual(server.status_snapshot(), {"state": "closed"})

    def test_invalid_tls_material_fails_closed_without_path_disclosure(self):
        server = self.make_server(certificate_file="/missing/synthetic-cert.pem")
        with self.assertRaisesRegex(RuntimeError, "metrics_tls_server_start_failed") as caught:
            server.start()
        self.assertNotIn("/missing", str(caught.exception))
        self.assertEqual(server.status_snapshot(), {"state": "failed"})

    def test_certificate_bundle_rotation_updates_future_handshakes(self):
        server = self.make_server().start()
        try:
            original = self.peer_certificate(server)
            self.assertTrue(original)
            self.assertTrue(server.reload_certificates(
                certificate_file=self.rotated_server_cert,
                private_key_file=self.rotated_server_key,
                client_ca_file=self.ca,
            ))
            rotated = self.peer_certificate(server)
            self.assertNotEqual(original, rotated)
            self.assertEqual(server.status_snapshot(), {"state": "running"})
        finally:
            self.assertTrue(server.close(timeout_seconds=2))

    def test_invalid_rotation_preserves_last_known_good_context(self):
        server = self.make_server().start()
        try:
            original = self.peer_certificate(server)
            with tempfile.TemporaryDirectory(prefix="fuelops-invalid-rotation-") as directory:
                invalid_certificate = Path(directory) / "invalid.crt"
                invalid_certificate.write_text("synthetic invalid certificate\\n", encoding="ascii")
                with self.assertRaisesRegex(
                    RuntimeError, "metrics_tls_certificate_reload_failed",
                ) as caught:
                    server.reload_certificates(
                        certificate_file=invalid_certificate,
                        private_key_file=self.server_key,
                        client_ca_file=self.ca,
                    )
                self.assertNotIn(directory, str(caught.exception))
            self.assertEqual(self.peer_certificate(server), original)
            self.assertEqual(server.status_snapshot(), {"state": "running"})
        finally:
            self.assertTrue(server.close(timeout_seconds=2))

    def test_certificate_reload_requires_complete_bundle_and_running_server(self):
        server = self.make_server()
        with self.assertRaisesRegex(
            RuntimeError, "metrics_tls_server_not_running",
        ):
            server.reload_certificates()
        with self.assertRaisesRegex(ValueError, "metrics_tls_files_required"):
            server.reload_certificates(certificate_file=self.rotated_server_cert)
        self.assertTrue(server.close())


if __name__ == "__main__":
    unittest.main()
