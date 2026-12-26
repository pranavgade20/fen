"""Revocable, byte-for-byte Unix socket forwarding, including Docker exec streams."""
import os
from pathlib import Path
import select
import signal
import socket
import socketserver
import sys
import threading


class Relay:
    def __init__(self, path, upstream, preamble=b"", uid=1000):
        # upstream is a Unix socket path or a (host, port) TCP address. The
        # preamble is sent upstream before any client bytes, e.g. a token.
        self.path, self.preamble = Path(path), preamble
        self.family = socket.AF_INET if isinstance(upstream, tuple) else socket.AF_UNIX
        self.upstream = upstream if isinstance(upstream, tuple) else str(upstream)
        self.lock = threading.Lock()
        self.connections = set()
        self.closed = False
        relay = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                with socket.socket(relay.family, socket.SOCK_STREAM) as remote:
                    with relay.lock:
                        if relay.closed:
                            return
                        relay.connections.update((self.request, remote))
                    try:
                        remote.connect(relay.upstream)
                        if relay.preamble:
                            remote.sendall(relay.preamble)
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
            # chmod first: a helper container cannot modify a file it gave away.
            self.path.chmod(0o600)
            os.chown(self.path, uid, uid)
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


def main(argv):
    """Serve PATH inside a helper container: socket_relay.py PATH unix:SOCKET|tcp:HOST:PORT.

    On macOS, host Unix sockets cannot cross Docker Desktop's file sharing, so
    Fen runs this relay inside the Docker VM. FEN_RELAY_TOKEN, when set, is
    sent as the first line of every upstream connection.
    """
    path, upstream = Path(argv[0]), argv[1]
    kind, _, address = upstream.partition(":")
    if kind == "tcp":
        host, _, port = address.rpartition(":")
        upstream = (host, int(port))
    elif kind != "unix":
        raise SystemExit("Upstream must be unix:PATH or tcp:HOST:PORT")
    else:
        upstream = address
    token = os.environ.pop("FEN_RELAY_TOKEN", "")
    path.unlink(missing_ok=True)  # A previous relay for this run was killed.
    relay = Relay(path, upstream, (token + "\n").encode() if token else b"")
    stopped = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stopped.set())
    print("ready", flush=True)
    stopped.wait()
    relay.close()


if __name__ == "__main__":
    main(sys.argv[1:])
