"""Small RFC 6455 transport for the server's one-way event subscription."""
import base64
import hashlib
import select
import socket
import struct
import time

from .events import APIError

MAX_FRAME = 1024 * 1024


def accept_key(key):
    try:
        if len(base64.b64decode(key, validate=True)) != 16:
            return None
    except (ValueError, TypeError):
        return None
    return base64.b64encode(hashlib.sha1(
        (key + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode('ascii')
    ).digest()).decode('ascii')


def send_frame(sock, opcode, payload=b''):
    length = len(payload)
    if length < 126:
        header = bytes((0x80 | opcode, length))
    elif length < 65536:
        header = bytes((0x80 | opcode, 126)) + struct.pack('!H', length)
    else:
        header = bytes((0x80 | opcode, 127)) + struct.pack('!Q', length)
    sock.sendall(header + payload)


def read_exact(sock, size):
    result = bytearray()
    while len(result) < size:
        part = sock.recv(size - len(result))
        if not part:
            raise EOFError
        result.extend(part)
    return bytes(result)


def read_frame(sock):
    first, second = read_exact(sock, 2)
    opcode, final = first & 15, bool(first & 128)
    if first & 0x70 or not second & 128 or opcode not in (0, 1, 2, 8, 9, 10):
        raise ValueError('invalid frame')
    length = second & 127
    if length == 126:
        length = struct.unpack('!H', read_exact(sock, 2))[0]
        if length < 126:
            raise ValueError('noncanonical frame length')
    elif length == 127:
        length = struct.unpack('!Q', read_exact(sock, 8))[0]
        if length < 65536 or length >> 63:
            raise ValueError('noncanonical frame length')
    if length > MAX_FRAME or (opcode >= 8 and (not final or length > 125)):
        raise ValueError('oversized or fragmented frame')
    mask = read_exact(sock, 4)
    payload = read_exact(sock, length)
    return opcode, final, bytes(x ^ mask[i % 4] for i, x in enumerate(payload))


def close_frame(sock, code):
    try:
        send_frame(sock, 8, struct.pack('!H', code))
    except OSError:
        pass


def serve(sock, events, epoch, after, expires_at, stop, encode):
    """Page by exclusive cursor; later commits are read from the same source."""
    sock.settimeout(1.0)
    fragmented = None
    fragments = bytearray()
    try:
        while not stop.is_set():
            if expires_at is not None and time.monotonic() >= expires_at:
                close_frame(sock, 4401)
                return
            try:
                page = events.page(after, 50, epoch)
            except APIError:
                close_frame(sock, 4408)
                return
            for event in page['items']:
                if expires_at is not None and time.monotonic() >= expires_at:
                    close_frame(sock, 4401)
                    return
                send_frame(sock, 1, encode(event))
                after = event['seq']
            ready, _, _ = select.select([sock], [], [], 0 if page['next_after'] else 0.05)
            if not ready:
                continue
            opcode, final, payload = read_frame(sock)
            if opcode == 8:
                if len(payload) == 1:
                    raise ValueError('invalid close')
                send_frame(sock, 8, payload)
                return
            if opcode == 9:
                send_frame(sock, 10, payload)
            elif opcode == 0:
                if fragmented is None:
                    raise ValueError('unexpected continuation')
                fragments.extend(payload)
                if len(fragments) > MAX_FRAME:
                    raise ValueError('oversized message')
                if final:
                    if fragmented == 1:
                        fragments.decode('utf-8')
                    fragmented, fragments = None, bytearray()
            elif opcode in (1, 2):
                if fragmented is not None:
                    raise ValueError('interleaved message')
                if final and opcode == 1:
                    payload.decode('utf-8')
                elif not final:
                    fragmented, fragments = opcode, bytearray(payload)
    except (ValueError, UnicodeDecodeError):
        close_frame(sock, 1002)
    except (socket.timeout, TimeoutError):
        close_frame(sock, 4408)
    except (OSError, EOFError):
        pass
