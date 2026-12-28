"""Use a single monotonic deadline for endpoint lookup and TCP connection."""
from __future__ import annotations

import json
import socket
import subprocess
import sys
import time


# getaddrinfo has no timeout and a blocked thread cannot be cancelled. A small
# isolated process receives just the host and port and can be reaped on expiry.
_LOOKUP = """
import json, socket, sys
host, port = json.load(sys.stdin)
json.dump(socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM), sys.stdout)
"""


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Connection deadline expired")
    return remaining


def _addresses(host: str, port: int, deadline: float) -> list:
    for family in (socket.AF_INET, socket.AF_INET6):
        try:
            socket.inet_pton(family, host)
        except OSError:
            continue
        return [(family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (host, port))]

    _remaining(deadline)
    with subprocess.Popen(
        [sys.executable, "-I", "-S", "-B", "-c", _LOOKUP], env={},
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    ) as resolver:
        try:
            data, _ = resolver.communicate(json.dumps([host, port]).encode(), timeout=_remaining(deadline))
        except (TimeoutError, subprocess.TimeoutExpired) as exc:
            resolver.kill()
            resolver.communicate()
            raise TimeoutError("Name resolution deadline expired") from exc
        finally:
            if resolver.poll() is None:
                resolver.kill()
        if resolver.returncode:
            raise socket.gaierror("Name resolution failed")
    try:
        rows = json.loads(data)
    except (ValueError, RecursionError) as exc:
        raise socket.gaierror("Invalid name resolution result") from exc
    if not isinstance(rows, list) or not all(
        isinstance(row, list) and len(row) == 5 and all(type(n) is int for n in row[:3])
        and isinstance(row[4], list) and len(row[4]) in (2, 4)
        and isinstance(row[4][0], str) and all(type(n) is int for n in row[4][1:])
        for row in rows
    ):
        raise socket.gaierror("Invalid name resolution result")
    return rows


def connect_before_deadline(address, timeout, source_address=None, *, deadline: float) -> socket.socket:
    """Match HTTPConnection's connection hook, preserving address order."""
    deadline = min(deadline, time.monotonic() + timeout)
    last_error = None
    for family, kind, protocol, _, target in _addresses(*address, deadline):
        _remaining(deadline)
        sock = None
        try:
            sock = socket.socket(family, kind, protocol)
            if source_address:
                sock.bind(source_address)
            sock.settimeout(_remaining(deadline))
            sock.connect(tuple(target))
            # Carry only the residual wait into the HTTP or TLS setup.
            sock.settimeout(_remaining(deadline))
            connected, sock = sock, None
            return connected
        except OSError as exc:
            last_error = exc
        finally:
            if sock is not None:
                sock.close()
    _remaining(deadline)
    raise last_error or socket.gaierror("Name resolution returned no addresses")
