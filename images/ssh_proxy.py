#!/usr/bin/env python3
"""SSH ProxyCommand: reach a host granted with ssh:NAME through the gateway's SSH relay."""
import json
import os
import select
import socket
import sys

GATEWAY = ('gateway', 8082)


def main(argv):
    host, port = argv
    try:
        gateway = socket.create_connection(GATEWAY, timeout=30)
    except OSError as error:
        sys.exit(f'fen: cannot reach the gateway SSH relay: {error}')
    with gateway:
        gateway.sendall(f'CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n'.encode())
        head = b''
        while b'\r\n\r\n' not in head and len(head) < 65536:
            data = gateway.recv(65536)
            if not data:
                break
            head += data
        status, _, rest = head.partition(b'\r\n\r\n')
        if not status.startswith(b'HTTP/1.1 200'):
            while len(rest) < 65536 and (data := gateway.recv(65536)):
                rest += data
            try:
                reason = json.loads(rest)['error']
            except (ValueError, KeyError, TypeError):
                reason = status.split(b'\r\n', 1)[0].decode(errors='replace') or 'connection closed'
            sys.exit(f'fen: SSH to {host}:{port} refused: {reason}. '
                     'The operator can grant it with: fen patch -a ssh:NAME RUN_ID (or -a ssh for any host)')
        gateway.settimeout(None)
        if rest:
            os.write(1, rest)
        readers = [0, gateway]
        while gateway in readers:
            for source in select.select(readers, [], [])[0]:
                if source == 0:
                    data = os.read(0, 65536)
                    if data:
                        gateway.sendall(data)
                    else:
                        readers.remove(0)
                        gateway.shutdown(socket.SHUT_WR)
                else:
                    data = gateway.recv(65536)
                    if not data:
                        readers.remove(gateway)
                        break
                    view = memoryview(data)
                    while view:
                        view = view[os.write(1, view):]


if __name__ == '__main__':
    if len(sys.argv) != 3:
        sys.exit('usage: ssh_proxy.py HOST PORT')
    main(sys.argv[1:])
