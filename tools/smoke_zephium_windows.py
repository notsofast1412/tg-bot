"""Exercise two real URL hand-offs on an isolated Windows desktop with Zephium installed."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from queue import Queue
import secrets
from threading import Thread

from paintwatch.platform import open_normal_browser, zephium_executable


def main():
    visits = Queue()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.startswith("/seen/"):
                visits.put(self.path.removeprefix("/seen/"))
            body = b"<script>if(location.hash)fetch('/seen/'+location.hash.slice(1))</script>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    print(f"Using {zephium_executable()}", flush=True)
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            for _ in range(2):
                marker = secrets.token_hex(16)
                url = f"http://127.0.0.1:{server.server_port}/zephium-tab#{marker}"
                open_normal_browser(url, "zephium")
                assert visits.get(timeout=60) == marker, "Unexpected tab URL"
        finally:
            server.shutdown()
    print("Zephium loaded both assigned URLs including their unique fragments.")


if __name__ == "__main__":
    main()
