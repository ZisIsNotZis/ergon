"""Keep native Windows browser rehearsals on the current Ergon origin."""
from contextlib import contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import urlsplit


@contextmanager
def local_preview_proxy(url):
    origin = urlsplit(url)
    if origin.scheme != "http" or origin.hostname != "127.0.0.1" or not origin.port:
        raise ValueError("Use this Ergon instance for the browser preview.")

    class Proxy(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def reject(self, status):
            try:
                self.send_error(status)
            except ConnectionError:
                pass

        def do_CONNECT(self):
            self.reject(403)

        def forward(self):
            target = urlsplit(self.path)
            if (target.scheme, target.netloc) != (origin.scheme, origin.netloc):
                self.reject(403)
                return
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 <= length <= 64 * 1024 * 1024:
                self.reject(413)
                return
            headers = {key: value for key, value in self.headers.items()
                       if key.lower() not in {"connection", "proxy-connection", "transfer-encoding"}}
            upstream = HTTPConnection(origin.hostname, origin.port, timeout=25)
            try:
                path = target.path + ("?" + target.query if target.query else "")
                upstream.request(self.command, path, self.rfile.read(length) if length else None,
                                 headers=headers)
                response = upstream.getresponse()
                self.send_response(response.status)
                for key, value in response.getheaders():
                    if key.lower() not in {"connection", "transfer-encoding"}:
                        self.send_header(key, value)
                self.end_headers()
                while chunk := response.read(65536):
                    self.wfile.write(chunk)
            except ConnectionError:
                pass
            finally:
                upstream.close()

        do_GET = do_POST = do_HEAD = forward

    with ThreadingHTTPServer(("127.0.0.1", 0), Proxy) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            worker.join()
