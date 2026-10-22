"""Revocable, byte-for-byte Unix socket forwarding, including Docker exec streams."""
import os
from pathlib import Path
import select
import socket
import socketserver
import threading


class Relay:
    def __init__(self, path, upstream):
        self.path, self.upstream = Path(path), str(upstream)
        self.lock = threading.Lock()
        self.connections = set()
        self.closed = False
        relay = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as remote:
                    with relay.lock:
                        if relay.closed:
                            return
                        relay.connections.update((self.request, remote))
                    try:
                        remote.connect(relay.upstream)
                        readers = [self.request, remote]
                        while readers:
                            ready, _, _ = select.select(readers, [], [])
                            for source in ready:
                                target = remote if source is self.request else self.request
                                data = source.recv(65536)
                                if data:
                                    target.sendall(data)
                                else:
                                    readers.remove(source)
                                    target.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass  # Peer closure or revocation terminates this stream.
                    finally:
                        with relay.lock:
                            relay.connections.difference_update((self.request, remote))

        class Server(socketserver.ThreadingUnixStreamServer):
            daemon_threads = True
            block_on_close = False

        self.server = Server(str(self.path), Handler)
        try:
            os.chown(self.path, 1000, 1000)
            self.path.chmod(0o600)
            self.thread = threading.Thread(target=self.server.serve_forever,
                                           kwargs={"poll_interval": 0.05}, daemon=True)
            self.thread.start()
        except BaseException:
            self.server.server_close()
            self.path.unlink(missing_ok=True)
            raise

    def close(self):
        with self.lock:
            self.closed = True
            for connection in self.connections:
                try:
                    connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.path.unlink(missing_ok=True)
