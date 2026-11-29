"""Tiny HTTP client for the tests: serves an App on a free port and talks to it the way the browser does (token and Origin when required)."""
import json
import re
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from qcp_demo.server import make_handler


class Client:
    def __init__(self, app):
        self.app = app
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.port = self.srv.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        page = urllib.request.urlopen(self.base + "/").read().decode()
        m = re.search(r'name="qcp-token" content="([^"]*)"', page)
        self.token = m.group(1) if m else None

    def headers(self, extra=None):
        h = {"Content-Type": "application/json", "Origin": self.base}
        if self.token:
            h["X-QCP-Token"] = self.token
        return {**h, **(extra or {})}

    def post(self, route, body, **kw):
        req = urllib.request.Request(self.base + route, data=json.dumps(body).encode(), headers=self.headers(kw.get("headers")))
        return json.load(urllib.request.urlopen(req))

    def get(self, route):
        return json.load(urllib.request.urlopen(self.base + route))

    def close(self):
        self.srv.shutdown()
