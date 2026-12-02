"""testmon.net behind an HTTP proxy; see environment_proxy in testmon_core."""

import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from xmlrpc.client import ServerProxy, dumps

import pytest

from testmon import testmon_core

SERVER = "http://testmon.invalid:8000/"  # resolves nowhere: only a proxy gets a request there


@pytest.fixture
def proxy(monkeypatch):
    """A stand-in for an HTTP proxy that answers the tunnelled requests itself.

    `proxy.requests` lists (method, target, Proxy-Authorization, x-api-key).
    """

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def record(self):
            sent = [self.headers[name] for name in ("Proxy-Authorization", "x-api-key")]
            httpd.requests.append((self.command, self.path, *sent))

        def do_CONNECT(self):  # pylint: disable=invalid-name
            self.record()
            self.send_response(httpd.status)
            self.end_headers()
            self.close_connection = httpd.status != 200  # a tunnel stays open

        def do_POST(self):  # pylint: disable=invalid-name
            self.record()
            self.rfile.read(int(self.headers["Content-Length"]))
            response = dumps(([],), methodresponse=True).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/xml")
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

        def log_message(self, format, *args):  # pylint: disable=redefined-builtin
            pass

    for variable in ("http_proxy", "HTTP_PROXY", "no_proxy", "NO_PROXY"):
        monkeypatch.delenv(variable, raising=False)
    with HTTPServer(("127.0.0.1", 0), Handler) as httpd:
        httpd.requests = []
        httpd.status = 200
        httpd.address = f"127.0.0.1:{httpd.server_port}"
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        yield httpd
        httpd.shutdown()
        thread.join()


def filenames(url):
    """Call testmon.net at `url` twice, the way the plugin does."""
    transport = testmon_core.timeout_transport(url, headers=[("x-api-key", "k")])
    remote = testmon_core.RemoteDB(ServerProxy(url, transport=transport))
    try:
        return [remote.filenames(1), remote.filenames(1)]
    finally:
        remote.close()


@pytest.mark.parametrize(
    "variable, authorization",
    [
        ("http://user:p%40ss@{}", "Basic dXNlcjpwQHNz"),  # user:p@ss
        ("{}", None),
    ],
    ids=["url-with-credentials", "host-and-port"],
)
def test_requests_go_through_the_proxy_of_the_environment(
    proxy, monkeypatch, variable, authorization
):
    monkeypatch.setenv("http_proxy", variable.format(proxy.address))

    assert filenames(SERVER) == [[], []]

    assert proxy.requests == [
        ("CONNECT", "testmon.invalid:8000", authorization, None),
        ("POST", "/", None, "k"),
        ("POST", "/", None, "k"),
    ]


def test_no_proxy_host_is_reached_directly(proxy, monkeypatch):
    monkeypatch.setenv("http_proxy", f"http://{proxy.address}")
    monkeypatch.setenv("no_proxy", "localhost,127.0.0.1")

    assert filenames(f"http://{proxy.address}/") == [[], []]

    assert [method for method, *_ in proxy.requests] == ["POST", "POST"]


def test_refusing_proxy_is_a_remote_error(proxy, monkeypatch):
    monkeypatch.setenv("http_proxy", f"http://{proxy.address}")
    proxy.status = 407

    with pytest.raises(testmon_core.REMOTE_ERRORS, match="407"):
        filenames(SERVER)
