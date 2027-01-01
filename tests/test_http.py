"""Run the public commands against loopback HTTP, TLS and proxy endpoints."""

import json
import os
import select
import shlex
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import unittest
from email.policy import HTTP
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
GENERATE = ["--generate-only", "--download-direct-fallback"]
REFRESH = ["--refresh-providers-only", "--request-timeout", "10", "--refresh-timeout", "120"]
PROFILE = b"""secret: old
external-controller: 127.0.0.1:9090
proxies:
proxy-groups:
proxy-providers:
  cached:
    type: http
"""
SECRET = "fixture-only/&value"
SUBSCRIPTION = "/subscription?token=private-fixture"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def forward(self, port):
        # Route only fixture authorities to loopback. Leave the client's Host
        # header intact for HTTP and relay TLS bytes untouched after CONNECT.
        with socket.create_connection(("127.0.0.1", port), timeout=5) as upstream:
            if self.command == "CONNECT":
                self.send_response_only(200)
                self.end_headers()
            else:
                target = urlsplit(self.path)
                path = target.path + ("?" + target.query if target.query else "")
                upstream.sendall(f"GET {path} HTTP/1.1\r\n".encode() + self.headers.as_bytes(policy=HTTP))
            peers = {self.connection: upstream, upstream: self.connection}
            while True:
                ready, _, _ = select.select(list(peers), [], [], 5)
                if not ready:
                    return
                for source in ready:
                    data = source.recv(65536)
                    if not data:
                        return
                    peers[source].sendall(data)

    def handle_request(self):
        server = self.server
        assert isinstance(server, Server)
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        authorized = self.headers.get("Authorization") == "Bearer " + SECRET
        server.calls.append((self.command, self.path, authorized, body))
        server.user_agents.append(self.headers.get("User-Agent"))
        server.hosts.append(self.headers.get_all("Host", []))
        server.proxy_auth.append("Proxy-Authorization" in self.headers)
        if server.routes:
            authority = self.path if self.command == "CONNECT" else urlsplit(self.path).netloc
            self.forward(server.routes[authority])
            return
        status, data = server.responses.get(self.path, (200, PROFILE))
        if status == 0:
            return  # closed connection before receiving a response
        self.send_response(status)
        if status in (301, 302):
            self.send_header("Location", data.decode())
        self.send_header("Content-Length", str(len(data) + server.extra_bytes))
        self.end_headers()
        if self.command == "CONNECT" and status == 200 and not server.tunnel:
            # Send EOF before the certificate. Drain ClientHello to avoid a TCP reset.
            self.connection.shutdown(socket.SHUT_WR)
            self.rfile.read()
            return
        if self.command == "CONNECT" and server.tunnel:
            # Terminate the tunnel locally so the client sees an untrusted certificate.
            try:
                server.tunnel.wrap_socket(self.connection, server_side=True).close()
            except ssl.SSLError:
                pass
            return
        self.wfile.write(data)

    do_GET = do_PUT = do_POST = do_CONNECT = handle_request


class Server(ThreadingHTTPServer):
    def __init__(self, context=None):
        super().__init__(("127.0.0.1", 0), Handler)
        self.calls = []
        self.user_agents = []
        self.hosts = []
        self.proxy_auth = []
        self.routes = {}
        self.responses = {}
        self.extra_bytes = 0
        self.tunnel: ssl.SSLContext | None = None
        if context:
            self.socket = context.wrap_socket(self.socket, server_side=True)
        scheme = "https" if context else "http"
        self.url = f"{scheme}://127.0.0.1:{self.server_port}"
        threading.Thread(target=self.serve_forever, args=(0.02,), daemon=True).start()

    def close(self):
        self.shutdown()
        self.server_close()


class Requests(unittest.TestCase):
    def server(self, context=None):
        server = Server(context)
        self.addCleanup(server.close)
        return server

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.root = self.base / "mihomo"
        self.root.mkdir()
        for name in ("meta-config", "meta-env", "meta_http.py", "meta-download"):
            shutil.copy(ROOT / name, self.root)
        for name in ("ip", "chown", "sleep"):
            (self.base / name).symlink_to("/usr/bin/true")
        self.origin = self.server()
        self.proxy = self.server()
        self.url = self.origin.url + SUBSCRIPTION
        self.config = self.root / "config.yaml"
        self.remote = self.root / "remote.yaml"
        self.config.write_bytes(PROFILE)
        self.remote.write_bytes(b"previous")
        # Give each controller an ephemeral port, without changing rendered YAML.
        env = self.root / "meta-env"
        env.write_text(env.read_text().replace("$CONTROLLER_HOST:9090", f"$CONTROLLER_HOST:{self.origin.server_port}"))
        self.env = {
            "PATH": f"{self.base}:{os.environ['PATH']}",
            "BIND": "127.0.0.1",
            "PASSWORD": SECRET,
            "CONFIG_URL": self.url,
        }

    def run_cli(self, args, rc=0, script="meta-config", cwd=None, **env):
        result = subprocess.run(
            ["bash", script, *args],
            cwd=cwd or self.root,
            env=self.env | env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        output = result.stdout + result.stderr
        for sensitive in (SECRET, "private-fixture", "sensitive response", "Traceback"):
            self.assertFalse(sensitive in output, "sensitive output or traceback")
        self.assertEqual(result.returncode, rc, output)
        self.assertFalse(list((cwd or self.root).glob(".*.yaml.*")))
        return [
            json.loads(line.removeprefix("META_CONFIG_STATUS "))
            for line in result.stdout.splitlines()
            if line.startswith("META_CONFIG_STATUS ")
        ]

    def assert_preserved(self):
        self.assertEqual(self.config.read_bytes(), PROFILE)
        self.assertEqual(self.remote.read_bytes(), b"previous")

    def test_atomic_generation(self):
        with self.remote.open("rb") as old_remote, self.config.open("rb") as old_config:
            records = self.run_cli(GENERATE)
            self.assertEqual(old_remote.read(), b"previous")
            self.assertEqual(old_config.read(), PROFILE)
        self.assertEqual(self.remote.read_bytes(), PROFILE)
        self.assertIn("secret: " + SECRET, self.config.read_text())
        self.assertEqual(records[0]["route"], "direct")
        self.assertEqual(records[-1]["stage"], "generate")
        self.assertEqual(len(self.origin.calls), 1)

    def test_download_user_agent_survives_redirect(self):
        self.origin.responses[SUBSCRIPTION] = (302, b"/profile")
        self.run_cli(GENERATE)
        self.assertEqual(self.origin.user_agents, ["MihomoProxyFetch/1.0"] * 2)

    def test_staged_generation(self):
        stage = self.base / ".mihomo-source-test"
        stage.mkdir(mode=0o700)
        shutil.copy(ROOT / "meta-config", stage)
        (stage / ".env").write_text(f"CONFIG_URL='{self.url}'\nCONTROLLER_SECRET='{SECRET}'\n")
        self.run_cli(GENERATE, cwd=stage, CONFIG_URL="", PASSWORD="")
        self.assertIn("secret: " + SECRET, (stage / "config.yaml").read_text())
        self.assertEqual(stage.stat().st_mode & 0o777, 0o700)
        self.assert_preserved()

    def test_empty_and_http_errors(self):
        for code in (200, 401, 403, 404, 500):
            with self.subTest(code=code):
                self.proxy.responses[self.url] = (code, b"" if code == 200 else b"sensitive response")
                self.proxy.calls.clear()
                self.run_cli(GENERATE, 65 if code == 200 else 8, HTTP_PROXY=self.proxy.url)
                self.assertEqual(len(self.proxy.calls), 1)
                self.assertEqual(self.origin.calls, [])
                self.assert_preserved()

    def test_invalid_url_is_terminal(self):
        records = self.run_cli(GENERATE, 7, CONFIG_URL="file:///private-fixture")
        self.assertEqual(records[-1]["attempt"], 1)
        self.assert_preserved()

    def test_truncated_body(self):
        self.origin.extra_bytes = 1
        self.run_cli(GENERATE, 4)
        self.assertEqual(len(self.origin.calls), 3)
        self.assert_preserved()

    def test_transport_fallback(self):
        self.proxy.responses[self.url] = (0, b"")
        records = self.run_cli(GENERATE, ALL_PROXY=self.proxy.url)
        self.assertEqual([r["route"] for r in records if r["stage"] == "download"], ["proxy", "direct"])
        self.assertEqual(len(self.proxy.calls), 1)
        self.assertEqual(len(self.origin.calls), 1)
        self.assertEqual(self.remote.read_bytes(), PROFILE)

    def test_manual_retry_keeps_proxy(self):
        self.proxy.responses[self.url] = (0, b"")
        self.run_cli(["--generate-only"], 4, http_proxy=self.proxy.url)
        self.assertEqual(len(self.proxy.calls), 3)
        self.assertFalse(self.origin.calls)
        self.assert_preserved()

    def test_no_proxy(self):
        for exclusion in ("127.0.0.1", "*", f"127.0.0.1:{self.origin.server_port}"):
            records = self.run_cli(GENERATE, HTTP_PROXY=self.proxy.url, NO_PROXY=exclusion)
            self.assertEqual(records[0]["route"], "direct")
        self.assertFalse(self.proxy.calls)
        self.assertEqual(len(self.origin.calls), 3)

    def test_domain_exclusions(self):
        for domain, route in (("node.lan.example", "direct"), ("notlan.example", "proxy")):
            result = subprocess.run(
                ["python3", "-I", "meta_http.py", "route"],
                cwd=self.root,
                env=self.env
                | dict(REQUEST_URL=f"https://{domain}/", HTTPS_PROXY=self.proxy.url, no_proxy="*.lan.example"),
                capture_output=True,
                check=True,
            )
            self.assertEqual(result.stdout.strip().decode(), route)

    def tls_context(self):
        cert, key = self.base / "cert.pem", self.base / "key.pem"
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-days",
                "1",
                "-subj",
                "/CN=localhost",
                "-addext",
                "subjectAltName=IP:127.0.0.1,DNS:second.example.test,DNS:third.example.test",
                "-keyout",
                key,
                "-out",
                cert,
            ],
            capture_output=True,
            check=True,
        )
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        return context, cert

    def test_https_origin_headers_inside_authenticated_tunnel(self):
        context, cert = self.tls_context()
        secure = self.server(context)
        self.proxy.routes = {"second.example.test:443": secure.server_port}
        self.run_cli(
            GENERATE,
            CONFIG_URL="https://second.example.test/profile",
            HTTPS_PROXY=self.proxy.url.replace("://", "://user:fixture@"),
            SSL_CERT_FILE=str(cert),
        )
        self.assertEqual(self.proxy.calls, [("CONNECT", "second.example.test:443", False, b"")])
        self.assertEqual(self.proxy.proxy_auth, [True])
        self.assertEqual(secure.proxy_auth, [False])
        self.assertEqual(secure.hosts, [["second.example.test"]])
        self.assertEqual(secure.user_agents, ["MihomoProxyFetch/1.0"])

    def test_proxied_host_and_user_agent_per_redirect(self):
        context, cert = self.tls_context()
        second = self.server(context)
        third = self.server(context)
        self.proxy.routes = {
            "first.example.test": self.origin.server_port,
            "second.example.test:443": second.server_port,
            "third.example.test:8443": third.server_port,
        }
        self.origin.responses["/start"] = (301, b"https://second.example.test/next")
        second.responses["/next"] = (302, b"https://third.example.test:8443/end")
        self.run_cli(
            GENERATE, CONFIG_URL="http://first.example.test/start", ALL_PROXY=self.proxy.url, SSL_CERT_FILE=str(cert)
        )
        self.assertEqual(
            [(method, path) for method, path, *_ in self.proxy.calls],
            [
                ("GET", "http://first.example.test/start"),
                ("CONNECT", "second.example.test:443"),
                ("CONNECT", "third.example.test:8443"),
            ],
        )
        for origin, host in [
            (self.origin, "first.example.test"),
            (second, "second.example.test"),
            (third, "third.example.test:8443"),
        ]:
            with self.subTest(host=host):
                self.assertEqual(origin.hosts, [[host]])
                self.assertEqual(origin.user_agents, ["MihomoProxyFetch/1.0"])
        self.assertEqual(self.remote.read_bytes(), PROFILE)

    def test_proxy_redirect_to_excluded_host_drops_proxy_auth(self):
        url = "http://first.example.test/start"
        self.proxy.responses[url] = (302, self.url.encode())
        self.run_cli(
            GENERATE, CONFIG_URL=url, HTTP_PROXY=self.proxy.url.replace("://", "://user:fixture@"), NO_PROXY="127.0.0.1"
        )
        self.assertEqual(self.proxy.proxy_auth, [True])
        self.assertEqual(self.origin.proxy_auth, [False])
        self.assertEqual(self.origin.hosts, [[urlsplit(self.url).netloc]])
        self.assertEqual(self.origin.user_agents, ["MihomoProxyFetch/1.0"])

    def test_encoded_host_bypasses_authenticated_proxy(self):
        target = f"http://%6cocalhost:{self.origin.server_port}/profile"
        proxy = self.proxy.url.replace("://", "://user:fixture@")
        records = self.run_cli(GENERATE, CONFIG_URL=target, HTTP_PROXY=proxy, NO_PROXY="localhost")
        self.assertEqual(records[0]["route"], "direct")
        self.assertFalse(self.proxy.calls)
        self.assertEqual(self.origin.proxy_auth, [False])

    def test_encoded_redirect_does_not_send_proxy_auth_to_origin(self):
        url = "http://first.example.test/start"
        target = f"http://%6cocalhost:{self.origin.server_port}/profile"
        proxy = self.proxy.url.replace("://", "://user:fixture@")
        for code in (301, 302):
            with self.subTest(code=code):
                self.proxy.responses[url] = (code, target.encode())
                self.proxy.proxy_auth.clear()
                self.origin.proxy_auth.clear()
                self.run_cli(GENERATE, CONFIG_URL=url, HTTP_PROXY=proxy, NO_PROXY="localhost")
                self.assertEqual(self.proxy.proxy_auth, [True])
                self.assertEqual(self.origin.proxy_auth, [False])
                self.assertEqual(self.origin.hosts[-1], [f"localhost:{self.origin.server_port}"])
                self.assertEqual(self.origin.calls[-1][1], "/profile")

    def test_connect_handshake_eof_retries_direct(self):
        context, cert = self.tls_context()
        secure = self.server(context)
        target = f"127.0.0.1:{secure.server_port}"
        self.proxy.responses[target] = (200, b"")
        records = self.run_cli(
            GENERATE, CONFIG_URL=secure.url + SUBSCRIPTION, HTTPS_PROXY=self.proxy.url, SSL_CERT_FILE=str(cert)
        )
        self.assertEqual(
            [(r["attempt"], r["route"], r["rc"], r["failure_class"]) for r in records if r["stage"] == "download"],
            [(1, "proxy", 4, "network"), (2, "direct", 0, "")],
        )
        self.assertEqual(self.proxy.calls, [("CONNECT", target, False, b"")])
        self.assertEqual(secure.calls, [("GET", SUBSCRIPTION, False, b"")])
        self.assertEqual(self.remote.read_bytes(), PROFILE)

    def test_https_verification_and_downgrade(self):
        context, cert = self.tls_context()
        secure = self.server(context)
        url = secure.url + SUBSCRIPTION
        records = self.run_cli(GENERATE, 5, CONFIG_URL=url)
        self.assertEqual(records[-1]["attempt"], 1)
        self.assertEqual(records[-1]["failure_class"], "certificate")
        self.assert_preserved()
        self.proxy.tunnel = context
        records = self.run_cli(GENERATE, 5, CONFIG_URL=url, https_proxy=self.proxy.url)
        self.assertEqual(records[-1]["attempt"], 1)
        self.assertEqual(records[-1]["route"], "proxy")
        self.assertEqual([call[0] for call in self.proxy.calls], ["CONNECT"])
        self.assert_preserved()
        secure.responses[SUBSCRIPTION] = (302, self.url.encode())
        self.run_cli(GENERATE, 8, CONFIG_URL=url, SSL_CERT_FILE=str(cert))
        self.assertFalse(self.origin.calls)
        self.assert_preserved()
        secure.responses.clear()
        self.run_cli(GENERATE, CONFIG_URL=url, SSL_CERT_FILE=str(cert))
        self.assertEqual(self.remote.read_bytes(), PROFILE)

    def test_connect_denied(self):
        target = f"127.0.0.1:{self.origin.server_port}"
        self.proxy.responses[target] = (407, b"sensitive response")
        self.run_cli(GENERATE, 8, CONFIG_URL="https://" + target + SUBSCRIPTION, HTTPS_PROXY=self.proxy.url)
        self.assertEqual([call[0] for call in self.proxy.calls], ["CONNECT"])
        self.assertFalse(self.origin.calls)
        self.assert_preserved()

    def providers(self):
        for kind in ("proxies", "rules"):
            self.origin.responses["/providers/" + kind] = (
                200,
                json.dumps(
                    {"providers": {"a/b c": {"vehicleType": "HTTP"}, "selector": {"vehicleType": "Compatible"}}}
                ).encode(),
            )

    def test_refresh(self):
        self.providers()
        for code in (204, 403):
            self.origin.calls.clear()
            self.origin.responses["/providers/rules/a%2Fb%20c"] = (code, b"")
            self.run_cli(REFRESH, 0 if code == 204 else 2, ALL_PROXY=self.proxy.url, PASSWORD="", CLASH_SECRET=SECRET)
            self.assertFalse(self.proxy.calls)
            self.assertEqual(
                self.origin.calls,
                [
                    ("GET", "/providers/proxies", True, b""),
                    ("PUT", "/providers/proxies/a%2Fb%20c", True, b""),
                    ("GET", "/providers/rules", True, b""),
                    ("PUT", "/providers/rules/a%2Fb%20c", True, b""),
                ],
            )
            self.assert_preserved()

    def test_controller_redirect_does_not_forward_credentials(self):
        self.providers()
        self.origin.responses["/providers/proxies"] = (302, self.proxy.url.encode())
        self.run_cli(REFRESH, 2)
        self.assertFalse(self.proxy.calls)
        self.assertIn(("PUT", "/providers/proxies/cached", True, b""), self.origin.calls)

    def test_no_credentials_in_child_arguments(self):
        self.providers()
        for tool in ("timeout", "python3", "sed", "awk", "env"):
            program = shutil.which(tool)
            assert program
            guard = self.base / tool
            guard.write_text(
                "#!/bin/bash\n"
                'case "$*" in *"$PASSWORD"*|*private-fixture*) exit 99 ;; esac\n'
                f'exec {shlex.quote(program)} "$@"\n'
            )
            guard.chmod(0o700)
        records = self.run_cli([])
        self.assertFalse(any(r["rc"] == 99 for r in records))
        self.assertEqual(self.origin.calls[-1][1], "/upgrade/ui")

    def test_full_reload_and_ui(self):
        self.providers()
        self.run_cli([])
        payload = b'{"path": "", "payload": ""}'
        self.assertEqual(self.origin.calls[1], ("PUT", "/configs?force=true", True, payload))
        self.assertEqual(self.origin.calls[-1], ("POST", "/upgrade/ui", True, payload))

    def test_package_download(self):
        script = self.root / "meta-download"
        script.write_text(script.read_text().replace("https://github.q2zy.com", self.origin.url))
        (self.root / "deb").mkdir()
        self.run_cli([], script="meta-download", MIHOMO_TAG="v1", MIHOMO_SUFFIX="-local")
        self.assertEqual(self.origin.user_agents, ["MihomoProxyFetch/1.0"])
        self.assertTrue(self.origin.calls[0][1].endswith("/mihomo-linux-amd64-v1-v1.19.11.deb"))
        self.assertEqual((self.root / "deb/mihomo-linux-amd64-local-v1.19.11.deb").read_bytes(), PROFILE)

    def test_managed_scripts(self):
        for script in [*ROOT.glob("meta-*"), *ROOT.glob("*.py")]:
            if script.suffix == ".local":
                continue
            self.assertNotIn("wget", script.read_text().lower(), script.name)
        source = (ROOT / "meta-config").read_text().splitlines()
        self.assertIn("# meta-config-interface: 1", source)
        self.assertIn("# meta-config-download-interface: 1", source)


if __name__ == "__main__":
    unittest.main()
