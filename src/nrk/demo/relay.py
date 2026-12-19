"""A disposable, loopback-only TCP forwarder for the customer's inbound address."""
import select
import socket
import socketserver
import threading


class Forward(socketserver.BaseRequestHandler):
    def handle(self):
        with socket.create_connection(("127.0.0.1", self.server.target), timeout=3) as peer:
            while not self.server.closed.is_set():
                ready, _, _ = select.select([self.request, peer], [], [], 0.1)
                for source in ready:
                    data = source.recv(65536)
                    if not data:
                        return
                    (peer if source is self.request else self.request).sendall(data)


class Relay(socketserver.ThreadingTCPServer):
    def __init__(self, target):
        self.target = target
        self.closed = threading.Event()
        super().__init__(("127.0.0.1", 0), Forward)
        self.host = "127.0.0.1:%d" % self.server_address[1]
        self.thread = threading.Thread(target=self.serve_forever, args=(0.05,), daemon=True)
        self.thread.start()

    def handle_error(self, request, client_address):
        # Closing an established relay can reset either TCP stream.
        pass

    def close(self):
        if not self.closed.is_set():
            self.closed.set()
            self.shutdown()
            self.server_close()
            self.thread.join()
