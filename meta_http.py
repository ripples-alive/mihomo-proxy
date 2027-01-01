"""One HTTP operation per invocation. URLs and credentials stay in the environment."""

import base64
import errno
import http.client
import json
import os
import socket
import ssl
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlsplit
from urllib.request import (
    HTTPRedirectHandler,
    ProxyHandler,
    Request,
    build_opener,
    getproxies_environment,
)


def proxy_for(url):
    target = urlsplit(url)
    proxies = getproxies_environment()
    host = (target.hostname or "").rstrip(".")
    port = target.port or (443 if target.scheme == "https" else 80)
    for entry in proxies.get("no", "").lower().split(","):
        suffix = entry.strip().removeprefix("*.").lstrip(".")
        if suffix == "*" or suffix == host:
            return None
        suffix = suffix.removesuffix(f":{port}").strip("[]").rstrip(".")
        if suffix and (host == suffix or host.endswith("." + suffix)):
            return None
    return proxies.get(target.scheme) or proxies.get("all")


def configure_proxy(request):
    proxy = proxy_for(request.full_url)
    if not proxy:
        return
    address = urlsplit(proxy if "://" in proxy else "http://" + proxy)
    if address.scheme != "http" or not address.hostname:
        raise ValueError
    if address.username:
        credentials = unquote(address.username) + ":" + unquote(address.password or "")
        token = base64.b64encode(credentials.encode()).decode("ascii")
        request.add_unredirected_header("Proxy-Authorization", "Basic " + token)
    request.set_proxy(address.netloc.rsplit("@", 1)[-1], "http")


class DownloadRedirects(HTTPRedirectHandler):
    def __init__(self, use_proxy):
        self.use_proxy = use_proxy

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        scheme = urlsplit(newurl).scheme
        if scheme != "https" and not (req.type == scheme == "http"):
            return None
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected and self.use_proxy:
            configure_proxy(redirected)
        return redirected


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def download(url, route, timeout):
    request = Request(url, headers={"User-Agent": "MihomoProxyFetch/1.0"})
    if request.type not in ("http", "https") or not request.host:
        return 7
    use_proxy = route == "proxy"
    if use_proxy:
        configure_proxy(request)
    opener = build_opener(ProxyHandler({}), DownloadRedirects(use_proxy))
    with opener.open(request, timeout=timeout) as response:
        if response.status == 206:
            return 8
        # A sized read can silently return EOF before Content-Length.
        while chunk := response.read(64 * 1024):
            sys.stdout.buffer.write(chunk)
        if response.length:
            return 4
    sys.stdout.buffer.flush()
    return 0


def controller(url, method, timeout):
    data = None
    if method == "POST" or url.endswith("/configs?force=true"):
        data = b'{"path": "", "payload": ""}'
    request = Request(url, data=data, method=method)
    request.add_unredirected_header("Authorization", "Bearer " + os.environ["PASSWORD"])
    if data:
        request.add_header("Content-Type", "application/json")
    opener = build_opener(ProxyHandler({}), NoRedirects())
    with opener.open(request, timeout=timeout) as response:
        body = response.read()
        if method == "GET":
            providers = json.loads(body)["providers"]
            for name, provider in providers.items():
                if provider.get("vehicleType") == "HTTP":
                    print(quote(name, safe=""))
    return 0


def failure_code(error):
    # CONNECT rejections arrive as OSError without errno, not HTTPError.
    if isinstance(error, HTTPError) or str(error).startswith("Tunnel connection failed:"):
        return 8
    if isinstance(error, ssl.SSLEOFError):
        return 4
    if isinstance(error, ssl.SSLError):
        return 5
    if isinstance(error, TimeoutError):
        return 124
    if isinstance(error, (ConnectionError, http.client.IncompleteRead)):
        return 4
    if isinstance(error, socket.gaierror):
        return 4 if error.errno == socket.EAI_AGAIN else 7
    if isinstance(error, OSError):
        if error.errno in (errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ENETDOWN):
            return 4
        if error.errno in (errno.EACCES, errno.ENOSPC, errno.EIO, errno.EROFS):
            return 3
    return 7


def main():
    action, *args = sys.argv[1:]
    url = os.environ["REQUEST_URL"]
    if action == "route":
        print("proxy" if proxy_for(url) else "direct")
        return 0
    mode, seconds = args
    if action == "download":
        return download(url, mode, int(seconds))
    if action == "controller":
        return controller(url, mode, int(seconds))
    return 64


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        # urllib exceptions can contain the entire URL or server-supplied text.
        reason = exc.reason if isinstance(exc, URLError) and not isinstance(exc, HTTPError) else exc
        sys.exit(failure_code(reason))
