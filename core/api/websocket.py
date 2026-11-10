"""Small RFC 6455 transport for the server's one-way event subscription."""
import base64
import hashlib
import select
import socket
import struct
import time

from .events import APIError

MAX_FRAME = 1024 * 1024
FRAGMENT_SIZE = 16 * 1024
SEND_TIMEOUT = 1.0


def accept_key(key):
    try:
        if len(base64.b64decode(key, validate=True)) != 16:
            return None
    except (ValueError, TypeError):
        return None
    return base64.b64encode(hashlib.sha1(
        (key + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode('ascii')
    ).digest()).decode('ascii')


def frame_bytes(opcode, payload=b'', *, final=True):
    length = len(payload)
    first = (0x80 if final else 0) | opcode
    if length < 126:
        header = bytes((first, length))
    elif length < 65536:
        header = bytes((first, 126)) + struct.pack('!H', length)
    else:
        header = bytes((first, 127)) + struct.pack('!Q', length)
    return header + payload


class SlowConsumer(Exception):
    def __init__(self, remaining, started):
        self.remaining = remaining
        self.started = started


def finish_slow_close(sock, remaining, code=4408):
    """Complete an already-started frame before emitting the 4408 control frame.

    Wait for the peer to read rather than truncate a frame. Service shutdown
    interrupts this socket, even when the peer never resumes reading.
    """
    try:
        sock.settimeout(None)
        close = frame_bytes(8, struct.pack('!H', code)) if code is not None else b''
        sock.sendall(remaining + close)
    except OSError:
        pass


def send_frame(sock, opcode, payload=b'', *, final=True):
    data = frame_bytes(opcode, payload, final=final)
    sent = 0
    try:
        while sent < len(data):
            count = sock.send(data[sent:])
            if not count:
                raise OSError('socket closed')
            sent += count
    except (socket.timeout, TimeoutError):
        # An unsent frame can be discarded. A partial one cannot be interleaved.
        raise SlowConsumer(data[sent:] if sent else b'', bool(sent)) from None


def send_message(sock, payload):
    """Fragment large messages so a stalled write has a bounded frame to finish."""
    for offset in range(0, max(len(payload), 1), FRAGMENT_SIZE):
        final = offset + FRAGMENT_SIZE >= len(payload)
        send_frame(sock, 1 if offset == 0 else 0,
                   payload[offset:offset + FRAGMENT_SIZE], final=final)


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
    except SlowConsumer as slow:
        # If the close frame itself started, complete it rather than send two.
        finish_slow_close(sock, slow.remaining, None if slow.started else code)
    except OSError:
        pass


def serve(sock, events, epoch, after, expires_at, stop, encode):
    """Page by exclusive cursor; later commits are read from the same source."""
    sock.settimeout(SEND_TIMEOUT)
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
                send_message(sock, encode(event))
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
    except SlowConsumer as slow:
        # Do not retain the fetched page or message while the slow peer drains.
        slow.__traceback__ = None
        slow.__context__ = None
        page = event = None
        finish_slow_close(sock, slow.remaining)
    except (socket.timeout, TimeoutError):
        close_frame(sock, 4408)
    except (OSError, EOFError):
        pass
