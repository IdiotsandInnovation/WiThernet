"""Fake internet server: /whoami returns the client IP, /blob?n=N streams N bytes.
Every request is logged as '<client-ip> <path>' to the file given as argv[1]."""
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

LOG = open(sys.argv[1], "a", buffering=1)


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, *a):
        pass

    def do_GET(self):
        url = urlparse(self.path)
        LOG.write(f"{self.client_address[0]} {url.path}\n")
        if url.path == "/whoami":
            body = self.client_address[0].encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        n = int(parse_qs(url.query).get("n", ["1000000"])[0])
        self.send_response(200)
        self.send_header("Content-Length", str(n))
        self.end_headers()
        chunk = b"\0" * 65536
        try:
            while n > 0:
                self.wfile.write(chunk[:n])
                n -= len(chunk)
        except OSError:
            pass


def udp_game_server():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("1.1.1.1", 27015))
    while True:
        data, addr = sock.recvfrom(2048)
        sock.sendto(data, addr)


class Server6(ThreadingHTTPServer):
    address_family = socket.AF_INET6


threading.Thread(target=udp_game_server, daemon=True).start()
threading.Thread(target=Server6(("2606:4700:4700::1111", 80), H).serve_forever,
                 daemon=True).start()
ThreadingHTTPServer(("1.1.1.1", 80), H).serve_forever()
