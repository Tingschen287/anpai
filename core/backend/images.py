"""Session images: chunked upload, local verification, authorized read and capability.

Everything here runs inside the service process with the standard library only.
PNG and JPEG are parsed by hand: file signature, chunk/marker structure, real
dimensions, animation, truncation and (for JPEG) every Huffman scan is decoded
to its exact block count. Pixels are never reconstructed and no thumbnail is
derived: a pure-Python decoder cannot do 16 million pixels in acceptable time,
and a decoder dependency has not been approved. Clients scale the authorized
original locally. No image or storage service is called; bytes only leave the
machine when the user sends them through the selected executor.

Normalization strips metadata without re-encoding pixels: PNG keeps only its
critical and colour chunks, JPEG drops every APPn/COM segment except the Adobe
colour marker and a minimal EXIF orientation tag (GPS, embedded thumbnails,
XMP, ICC and text never survive).
"""
import base64
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import stat
import struct
import tempfile
import threading
import time
import zlib
from datetime import datetime, timedelta
from pathlib import Path

from core.api.events import APIError
from core.store import StoreError

from .events import rows
from .registry import caller, validate
from .sessions import UNCONFIGURED, connector, connector_unavailable, now, save_text

MAX_IMAGES = 4
MAX_IMAGE_BYTES = 4 * 1024 * 1024
MAX_TOTAL_BYTES = 8 * 1024 * 1024
MAX_CHUNK_BYTES = 512 * 1024
MAX_CHUNKS = MAX_IMAGE_BYTES // MAX_CHUNK_BYTES
MAX_CHUNK_TEXT = 4 * ((MAX_CHUNK_BYTES + 2) // 3)
MAX_EDGE = 4096
MAX_PIXELS = 16_000_000
UNBOUND_TTL = 24 * 3600
SESSION_UNBOUND_BYTES = 64 * 1024 * 1024
PRINCIPAL_UNBOUND_BYTES = 256 * 1024 * 1024
SWEEP_INTERVAL = 60
FORMATS = ('image/jpeg', 'image/png')
SUPPORT_TABLE = Path(__file__).resolve().parents[1] / 'connectors' / 'image_support.json'
FEATURES = 'X-Anpai-Features'
_LOG = logging.getLogger(__name__)
_swept = [0.0]
_lock = threading.Lock()
_support_cache = {}


class ImageError(Exception):
    """One defective image refuses the whole batch; the reason is displayable."""

    def __init__(self, code, reason):
        super().__init__(reason)
        self.code, self.reason = code, reason


def rejected(exc):
    return APIError(400, 'IMAGE_REJECTED', exc.reason)


# --- verification and normalization (pure functions) ------------------------

def _dims(width, height):
    if max(width, height) > MAX_EDGE:
        raise ImageError('TOO_LARGE', f'图片长边超过 {MAX_EDGE} 像素，请缩小后再发')
    if width * height > MAX_PIXELS:
        raise ImageError('TOO_MANY_PIXELS', '图片总像素超过 1600 万，请缩小后再发')


_PNG_SIG = b'\x89PNG\r\n\x1a\n'
_PNG_COLOUR = (b'cHRM', b'gAMA', b'iCCP', b'sRGB')
_PNG_DEPTH = {0: (1, 2, 4, 8, 16), 2: (8, 16), 3: (1, 2, 4, 8), 4: (8, 16), 6: (8, 16)}
_PNG_CHANNELS = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}


def _png(data):
    if not data.startswith(_PNG_SIG):
        raise ImageError('FORMAT', '不是 PNG 图片')
    pos, chunks = 8, []
    while True:
        if pos + 12 > len(data) or int.from_bytes(data[pos:pos + 4], 'big') > len(data) - pos - 12:
            raise ImageError('DAMAGED', 'PNG 数据不完整')
        length = int.from_bytes(data[pos:pos + 4], 'big')
        kind, raw = data[pos + 4:pos + 8], data[pos:pos + 12 + length]
        if not re.fullmatch(b'[A-Za-z]{4}', kind) or zlib.crc32(raw[4:-4]) != int.from_bytes(raw[-4:], 'big'):
            raise ImageError('DAMAGED', 'PNG 数据块损坏')
        chunks.append((kind, raw))
        pos += 12 + length
        if kind == b'IEND':
            if pos != len(data) or length:
                raise ImageError('DAMAGED', 'PNG 结尾不合法')
            break
    if not chunks or chunks[0][0] != b'IHDR' or len(chunks[0][1]) != 25:
        raise ImageError('DAMAGED', 'PNG 缺少文件头')
    width, height, depth, colour, compression, filter_method, interlace = struct.unpack('>IIBBBBB', chunks[0][1][8:21])
    if compression or filter_method:
        raise ImageError('DAMAGED', 'PNG 文件头不合法')
    if interlace:
        raise ImageError('UNSUPPORTED', '暂不支持交错 PNG，请另存为普通 PNG')
    if colour not in _PNG_CHANNELS or depth not in _PNG_DEPTH[colour]:
        raise ImageError('UNSUPPORTED', '不支持这种 PNG 编码')
    if not width or not height:
        raise ImageError('DAMAGED', 'PNG 尺寸不合法')
    _dims(width, height)
    kept, idat, palette, seen_data = [], bytearray(), None, False
    for kind, raw in chunks[1:-1]:
        body = raw[8:-4]
        if kind in (b'IHDR', b'IEND', b'fcTL', b'fdAT'):
            raise ImageError('DAMAGED', 'PNG 数据块顺序不合法')
        if kind == b'acTL':
            raise ImageError('ANIMATED', '不支持动图，请发静态图片')
        if kind == b'IDAT':
            if colour == 3 and palette is None:
                raise ImageError('DAMAGED', 'PNG 缺少调色板')
            seen_data = True
            kept.append(raw)
            idat.extend(body)
            continue
        if seen_data:
            continue  # ancillary chunks after the pixels carry no picture information
        if kind == b'PLTE':
            if (colour == 3 and palette is not None) or colour == 0 or not body or len(body) % 3 or len(body) > 768:
                raise ImageError('DAMAGED', 'PNG 调色板不合法')
            if colour == 3 and len(body) // 3 > 1 << depth:
                raise ImageError('DAMAGED', 'PNG 调色板超出位深')
            palette = body
        elif kind == b'tRNS':
            if colour == 3:
                if not 0 < len(body) <= 1 << depth:
                    raise ImageError('DAMAGED', 'PNG 透明信息不合法')
            elif len(body) != {0: 2, 2: 6}.get(colour, -1):
                raise ImageError('DAMAGED', 'PNG 透明信息不合法')
        elif kind in _PNG_COLOUR:
            if len(body) < {b'cHRM': 32, b'gAMA': 4, b'sRGB': 1}.get(kind, 22):
                raise ImageError('DAMAGED', 'PNG 色彩信息不合法')
        elif not kind[0] & 0x20:
            raise ImageError('UNSUPPORTED', 'PNG 含有无法识别的关键数据块')
        else:
            continue  # text, time, physical, EXIF, background, ... are dropped
        kept.append(raw)
    if not seen_data:
        raise ImageError('DAMAGED', 'PNG 没有图像数据')
    _png_inflate(bytes(idat), width, height, _PNG_CHANNELS[colour] * depth)
    return {'media_type': 'image/png', 'width': width, 'height': height,
            'data': _PNG_SIG + chunks[0][1] + b''.join(kept) + chunks[-1][1]}


def _png_inflate(idat, width, height, bits):
    """Inflate every scanline to exactly the declared size and check each filter type.
    PNG is lossless, so a complete, well-formed stream is a decodable picture."""
    rowbytes = (width * bits + 7) // 8
    expected = height * (rowbytes + 1)
    inflate, out, offset = zlib.decompressobj(), bytearray(), 0
    while offset < len(idat) and len(out) <= expected:
        out += inflate.decompress(idat[offset:offset + 65536], expected + 1 - len(out))
        offset += 65536
    if len(out) != expected or not inflate.eof or inflate.unused_data:
        raise ImageError('DAMAGED', 'PNG 像素数据不完整或过大')
    if any(out[y * (rowbytes + 1)] > 4 for y in range(height)):
        raise ImageError('DAMAGED', 'PNG 像素数据损坏')


# --- JPEG ---------------------------------------------------------------------

class _Bits:
    """Entropy-coded segment reader: FF00 stuffing, restart markers and truncation."""

    def __init__(self, data, start, end):
        self.d, self.i, self.end, self.acc, self.n = data, start, end, 0, 0

    def _byte(self):
        d, i = self.d, self.i
        if i >= self.end:
            raise ImageError('DAMAGED', 'JPEG 图像数据不完整')
        if d[i] == 0xFF:
            if d[i + 1] != 0x00:
                raise ImageError('DAMAGED', 'JPEG 图像数据不完整')
            self.i = i + 2
            return 0xFF
        self.i = i + 1
        return d[i]

    def get(self, count):
        while self.n < count:
            self.acc = (self.acc << 8) | self._byte()
            self.n += 8
        self.n -= count
        return (self.acc >> self.n) & ((1 << count) - 1)

    def decode(self, table):
        code = 0
        for length in range(1, 17):
            code = (code << 1) | self.get(1)
            found = table.get((length, code))
            if found is not None:
                return found
        raise ImageError('DAMAGED', 'JPEG 数据损坏')

    def restart(self, number):
        self.acc = self.n = 0
        if self.d[self.i:self.i + 2] != bytes((0xFF, 0xD0 + number)):
            raise ImageError('DAMAGED', 'JPEG 缺少重启标记')
        self.i += 2

    def finish(self):
        if any(b != 0xFF for b in self.d[self.i:self.end]):
            raise ImageError('DAMAGED', 'JPEG 图像数据多于声明的大小')


def _huffman(counts, values):
    table, code, used = {}, 0, 0
    for length in range(1, 17):
        for _ in range(counts[length - 1]):
            if used >= len(values):
                raise ImageError('DAMAGED', 'JPEG 解码表不合法')
            table[(length, code)], used, code = values[used], used + 1, code + 1
        if code > 1 << length:
            raise ImageError('DAMAGED', 'JPEG 解码表不合法')
        code <<= 1
    if used != len(values):
        raise ImageError('DAMAGED', 'JPEG 解码表不合法')
    return table


def _exif_orientation(tiff):
    try:
        order = {b'II': '<', b'MM': '>'}[tiff[:2]]
        if struct.unpack(order + 'H', tiff[2:4])[0] != 42:
            return None
        offset = struct.unpack(order + 'I', tiff[4:8])[0]
        count = struct.unpack(order + 'H', tiff[offset:offset + 2])[0]
        for k in range(min(count, 256)):
            entry = tiff[offset + 2 + 12 * k:offset + 14 + 12 * k]
            tag, kind, number = struct.unpack(order + 'HHI', entry[:8])
            if tag == 0x0112 and kind == 3 and number == 1:
                value = struct.unpack(order + 'H', entry[8:10])[0]
                return value if 1 <= value <= 8 else None
    except (KeyError, struct.error):
        pass
    return None


def _orientation_tag(value):
    """The only EXIF data kept: one Orientation tag, nothing else."""
    tiff = (b'II\x2a\x00\x08\x00\x00\x00' + struct.pack('<H', 1) + struct.pack('<HHI', 0x0112, 3, 1)
            + struct.pack('<H', value) + b'\x00\x00' + struct.pack('<I', 0))
    return b'\xff\xe1' + struct.pack('>H', 8 + len(tiff)) + b'Exif\x00\x00' + tiff


def _ac_first(bits, table, ss, se, mask, eobrun):
    """First progressive AC scan: records which coefficients become nonzero."""
    if eobrun:
        return mask, eobrun - 1
    k = ss
    while k <= se:
        rs = bits.decode(table)
        run, size = rs >> 4, rs & 15
        if size:
            k += run
            if k > se:
                raise ImageError('DAMAGED', 'JPEG 数据损坏')
            bits.get(size)
            mask |= 1 << k
        elif run != 15:
            return mask, (1 << run) + (bits.get(run) if run else 0)
        else:
            k += 15
        k += 1
    return mask, 0


def _ac_refine(bits, table, ss, se, mask, eobrun):
    """Refinement AC scan: every coefficient that is already nonzero when the scan
    passes over it carries one correction bit (libjpeg jdphuff.c decode_mcu_AC_refine)."""
    if eobrun:
        _corrections(bits, mask, ss, se)
        return mask, eobrun - 1
    k, band = ss, None
    while band is None:
        rs = bits.decode(table)
        run, size = rs >> 4, rs & 15
        fresh = bool(size)
        if fresh:
            bits.get(1)  # sign; a new coefficient is always one bit at this level
        elif run != 15:
            band = (1 << run) + (bits.get(run) if run else 0)
            break
        while True:
            if mask >> k & 1:
                bits.get(1)
            else:
                run -= 1
                if run < 0:
                    break
            k += 1
            if k > se:
                break
        if fresh:
            if k > se:
                raise ImageError('DAMAGED', 'JPEG 数据损坏')
            mask |= 1 << k
        if k > se:
            return mask, 0
    _corrections(bits, mask, k, se)
    return mask, band


def _corrections(bits, mask, start, end):
    k = start
    while k <= end:
        if mask >> k & 1:
            bits.get(1)
        k += 1


def _jpeg_frame(body, progressive):
    if len(body) < 6:
        raise ImageError('DAMAGED', 'JPEG 帧头不合法')
    precision, height, width, count = struct.unpack('>BHHB', body[:6])
    if precision != 8:
        raise ImageError('UNSUPPORTED', '不支持这种 JPEG 精度')
    if not width or not height:
        raise ImageError('DAMAGED', 'JPEG 尺寸不合法')
    if count not in (1, 3) or len(body) != 6 + 3 * count:
        raise ImageError('UNSUPPORTED', '不支持这种 JPEG 颜色')
    comps, hmax, vmax = [], 1, 1
    for k in range(count):
        identity, sampling, tq = body[6 + 3 * k:9 + 3 * k]
        h, v = sampling >> 4, sampling & 15
        if not 1 <= h <= 4 or not 1 <= v <= 4 or h * v > 4:
            raise ImageError('DAMAGED', 'JPEG 采样因子不合法')
        comps.append({'id': identity, 'h': h, 'v': v, 'tq': tq})
        hmax, vmax = max(hmax, h), max(vmax, v)
    if (count == 1 and (comps[0]['h'] != 1 or comps[0]['v'] != 1)) or sum(c['h'] * c['v'] for c in comps) > 10:
        raise ImageError('DAMAGED', 'JPEG 采样因子不合法')
    _dims(width, height)
    return {'width': width, 'height': height, 'comps': comps, 'progressive': progressive, 'hmax': hmax, 'vmax': vmax,
            'mcux': -(-width // (8 * hmax)), 'mcuy': -(-height // (8 * vmax))}


def _jpeg_tables(body, into, marker):
    k = 0
    while k < len(body):
        selector = body[k]
        if marker == 0xDB:
            if selector >> 4:
                raise ImageError('UNSUPPORTED', '不支持 16 位量化表')
            if k + 65 > len(body):
                raise ImageError('DAMAGED', 'JPEG 量化表不完整')
            into[selector & 15] = True
            k += 65
        else:
            counts = body[k + 1:k + 17]
            total = sum(counts)
            if not total or k + 17 + total > len(body):
                raise ImageError('DAMAGED', 'JPEG 解码表不完整')
            into[(selector >> 4, selector & 15)] = _huffman(counts, body[k + 17:k + 17 + total])
            k += 17 + total


def _jpeg_scan(data, start, frame, tables, quant, restart, state):
    """Verify one scan: header, tables and every block down to the terminating marker."""
    if start + 2 > len(data):
        raise ImageError('DAMAGED', 'JPEG 数据不完整')
    size = (data[start] << 8) | data[start + 1]
    head = data[start + 2:start + size]
    count = head[0] if head else 0
    if size < 8 or start + size > len(data) or not 1 <= count <= len(frame['comps']) or len(head) != 1 + 2 * count + 3:
        raise ImageError('DAMAGED', 'JPEG 扫描头不合法')
    comps = []
    for k in range(count):
        identity, selectors = head[1 + 2 * k], head[2 + 2 * k]
        comp = next((c for c in frame['comps'] if c['id'] == identity), None)
        if comp is None or any(comp is c for c, _, _ in comps) or comp['tq'] not in quant:
            raise ImageError('DAMAGED', 'JPEG 扫描引用了未定义的分量或量化表')
        comps.append((comp, selectors >> 4, selectors & 15))
    ss, se, a = head[-3], head[-2], head[-1]
    ah, al = a >> 4, a & 15
    progressive = frame['progressive']
    if not progressive:
        if (ss, se, ah, al) != (0, 63, 0, 0):
            raise ImageError('DAMAGED', 'JPEG 扫描参数不合法')
    elif ss > se or se > 63 or ah not in (al, al + 1) or (ss == 0 and se) or (ss and count != 1):
        raise ImageError('DAMAGED', 'JPEG 扫描参数不合法')
    for comp, tdc, tac in comps:
        if (ss == 0 and (0, tdc) not in tables) or (ss != 0 and (1, tac) not in tables) or (
                not progressive and ((0, tdc) not in tables or (1, tac) not in tables)):
            raise ImageError('DAMAGED', 'JPEG 缺少解码表')
    i = start + size
    while True:
        if i + 1 >= len(data):
            raise ImageError('DAMAGED', 'JPEG 图像数据不完整')
        if data[i] != 0xFF:
            i += 1
        elif data[i + 1] == 0xFF:
            i += 1
        elif data[i + 1] == 0 or 0xD0 <= data[i + 1] <= 0xD7:
            i += 2
        else:
            break
    bits = _Bits(data, start + size, i)
    hmax, vmax = frame['hmax'], frame['vmax']
    if count > 1:
        units = frame['mcux'] * frame['mcuy']
    else:
        comp = comps[0][0]
        columns, lines = -(-frame['width'] * comp['h'] // hmax), -(-frame['height'] * comp['v'] // vmax)
        units = -(-columns // 8) * -(-lines // 8)
    if progressive and ss:
        state.setdefault(comps[0][0]['id'], [0] * units)
    eobrun = 0
    for unit in range(units):
        if restart and unit and unit % restart == 0:
            bits.restart((unit // restart - 1) % 7)
            eobrun = 0
        for comp, tdc, tac in comps:
            for _ in range(comp['h'] * comp['v'] if count > 1 else 1):
                if not progressive:
                    size = bits.decode(tables[(0, tdc)])
                    if size > 15:
                        raise ImageError('DAMAGED', 'JPEG 数据损坏')
                    bits.get(size)
                    k = 1
                    while k < 64:
                        rs = bits.decode(tables[(1, tac)])
                        run, size = rs >> 4, rs & 15
                        if size:
                            k += run
                            if k > 63:
                                raise ImageError('DAMAGED', 'JPEG 数据损坏')
                            bits.get(size)
                        elif run != 15:
                            break
                        else:
                            k += 15
                        k += 1
                elif ss == 0:
                    if ah:
                        bits.get(1)
                    else:
                        size = bits.decode(tables[(0, tdc)])
                        if size > 15:
                            raise ImageError('DAMAGED', 'JPEG 数据损坏')
                        bits.get(size)
                else:
                    masks, index = state[comp['id']], unit
                    masks[index], eobrun = (_ac_refine(bits, tables[(1, tac)], ss, se, masks[index], eobrun) if ah
                                            else _ac_first(bits, tables[(1, tac)], ss, se, masks[index], eobrun))
    bits.finish()
    return i


def _jpeg(data):
    if not data.startswith(b'\xff\xd8'):
        raise ImageError('FORMAT', '不是 JPEG 图片')
    out, tables, quant, state = [b'\xff\xd8'], {}, {}, {}
    frame = restart = scans = orientation = adobe = None
    i, n = 2, len(data)
    while True:
        while i < n and data[i] == 0xFF:
            i += 1
        if i >= n:
            raise ImageError('DAMAGED', 'JPEG 数据不完整')
        marker, i = data[i], i + 1
        if marker == 0xD9:
            if i != n:
                raise ImageError('DAMAGED', 'JPEG 结尾之后还有数据')
            break
        if marker in (0x00, 0x01, 0xD8) or 0xD0 <= marker <= 0xD7 or marker >= 0xF0:
            raise ImageError('DAMAGED', 'JPEG 标记不合法')
        if i + 2 > n:
            raise ImageError('DAMAGED', 'JPEG 数据不完整')
        size = (data[i] << 8) | data[i + 1]
        if size < 2 or i + size > n:
            raise ImageError('DAMAGED', 'JPEG 段长度不合法')
        raw, body = data[i - 2:i + size], data[i + 2:i + size]
        i += size
        if marker in (0xC0, 0xC1, 0xC2):
            if frame is not None:
                raise ImageError('UNSUPPORTED', '不支持多帧 JPEG')
            frame = _jpeg_frame(body, marker == 0xC2)
            out.append(raw)
        elif marker in (0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCC, 0xCD, 0xCE, 0xCF):
            raise ImageError('UNSUPPORTED', '不支持这种 JPEG 编码，请另存为普通 JPEG')
        elif marker == 0xC4:
            _jpeg_tables(body, tables, 0xC4)
            out.append(raw)
        elif marker == 0xDB:
            _jpeg_tables(body, quant, 0xDB)
            out.append(raw)
        elif marker == 0xDD:
            if len(body) != 2:
                raise ImageError('DAMAGED', 'JPEG 重启间隔不合法')
            restart = struct.unpack('>H', body)[0]
            out.append(raw)
        elif marker == 0xDA:
            if frame is None:
                raise ImageError('DAMAGED', 'JPEG 缺少帧头')
            begin = i - size - 2
            i = _jpeg_scan(data, begin + 2, frame, tables, quant, restart, state)
            out.append(data[begin:i])
            scans = (scans or 0) + 1
        elif 0xE0 <= marker <= 0xEF or marker == 0xFE:
            # APPn and COM carry text, GPS, embedded thumbnails, XMP and profiles: none is kept.
            if marker == 0xE1 and body.startswith(b'Exif\x00\x00'):
                orientation = _exif_orientation(body[6:]) or orientation
            elif marker == 0xEE and body.startswith(b'Adobe') and len(body) == 12:
                adobe = raw
        else:
            raise ImageError('DAMAGED', 'JPEG 标记不合法')
    if frame is None or not scans:
        raise ImageError('DAMAGED', 'JPEG 没有图像数据')
    head = out[:1]
    if orientation not in (None, 1):
        head.append(_orientation_tag(orientation))
    if adobe:
        head.append(adobe)
    return {'media_type': 'image/jpeg', 'width': frame['width'], 'height': frame['height'],
            'data': b''.join(head + out[1:])}


def process_image(data, media_type=None):
    """Verify and normalize one image. Any defect refuses it, so the whole batch is refused."""
    if len(data) > MAX_IMAGE_BYTES:
        raise ImageError('TOO_LARGE', '单张图片不能超过 4 MiB')
    if len(data) < 16:
        raise ImageError('DAMAGED', '图片文件不完整')
    if data.startswith(_PNG_SIG):
        info = _png(data)
    elif data.startswith(b'\xff\xd8'):
        info = _jpeg(data)
    else:
        raise ImageError('FORMAT', '仅支持 PNG 和 JPEG 图片')
    if media_type is not None and media_type != info['media_type']:
        raise ImageError('FORMAT', '文件内容和声明的格式不一致')
    info['sha256'] = hashlib.sha256(info['data']).hexdigest()
    return info


# --- private files --------------------------------------------------------------

class ImageFiles:
    """`<data_dir>/images/{stage,orig}`: owner-only directories and files, no symlinks.
    Stored files are named by the digest of the normalized bytes, never by a user path."""

    def __init__(self, data_dir):
        self.root = Path(data_dir) / 'images'

    def _directory(self, *parts):
        path = self.root.parent
        for name in ('images', *parts):
            path = path / name
            try:
                path.mkdir(mode=0o700)
            except FileExistsError:
                pass
            info = path.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
                raise StoreError('CONFLICT', '图片目录不安全')
        return path

    @staticmethod
    def _check(info):
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid():
            raise OSError('unsafe image file')

    def put_chunk(self, upload_id, seq, data):
        return self._write(self.stage(upload_id) / f'{seq:02d}', data)

    def stage(self, upload_id):
        return self._directory('stage', upload_id)

    def chunk(self, upload_id, seq, size):
        return self._read(self.stage(upload_id) / f'{seq:02d}', size)

    def drop_stage(self, upload_id):
        shutil.rmtree(self.root / 'stage' / upload_id, ignore_errors=True)

    def _write(self, path, data):
        digest = hashlib.sha256(data).hexdigest()
        if path.is_symlink():
            raise StoreError('CONFLICT', '图片文件不安全')
        if path.exists():
            if hashlib.sha256(self._read(path, len(data))).hexdigest() != digest:
                raise StoreError('CONFLICT', '已存图片与摘要不符')
            return digest
        fd, tmp = tempfile.mkstemp(dir=path.parent)
        try:
            with os.fdopen(fd, 'wb') as out:
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        return digest

    def _read(self, path, size):
        try:
            fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
            try:
                self._check(os.fstat(fd))
                with os.fdopen(fd, 'rb', closefd=False) as source:
                    data = source.read(size + 1)
            finally:
                os.close(fd)
        except OSError:
            raise StoreError('CONFLICT', '图片文件不可读') from None
        if len(data) != size:
            raise StoreError('CONFLICT', '图片文件大小不符')
        return data

    def save(self, info):
        extension = 'png' if info['media_type'] == 'image/png' else 'jpg'
        return self._write(self._directory('orig', info['sha256'][:2]) / f"{info['sha256']}.{extension}", info['data'])

    def load(self, digest, media_type, size):
        extension = 'png' if media_type == 'image/png' else 'jpg'
        data = self._read(self._directory('orig', digest[:2]) / f'{digest}.{extension}', size)
        if hashlib.sha256(data).hexdigest() != digest:
            raise StoreError('CONFLICT', '图片摘要不符')
        return data

    def remove_unreferenced(self, digests):
        for digest in digests:
            for candidate in (self._directory('orig', digest[:2])).glob(f'{digest}.*'):
                candidate.unlink(missing_ok=True)

    def orphans(self, live):
        """Files under orig/ whose digest has no live row (a crash between file and ledger writes)."""
        base = self._directory('orig')
        found = set()
        for shard in base.iterdir():
            if shard.is_dir() and not shard.is_symlink():
                found.update(path.name.split('.')[0] for path in shard.glob('*.*'))
        return found - set(live)

    def stale_stages(self, live):
        base = self._directory('stage')
        return {path.name for path in base.iterdir() if path.is_dir() and not path.is_symlink()} - set(live)


# --- capability ----------------------------------------------------------------

def _evidence_sound(item, base):
    """One combination row is usable only when it is complete, within product limits, and every
    evidence file under `base` exists with the recorded digest; at least one must be an isolated
    recognition test. Help text, argument parsing, exit codes or previews are not evidence."""
    if (not isinstance(item, dict) or set(item) != {'cli', 'version', 'model', 'launch', 'max_images', 'formats', 'evidence'}
            or item['launch'] not in ('new', 'resume') or type(item['max_images']) is not int
            or not 0 <= item['max_images'] <= MAX_IMAGES or not isinstance(item['formats'], list)
            or not set(item['formats']) <= set(FORMATS) or not isinstance(item['evidence'], list) or not item['evidence']):
        return False
    recognized = False
    for proof in item['evidence']:
        if (not isinstance(proof, dict) or set(proof) != {'kind', 'ref', 'sha256', 'verified_at'}
                or not isinstance(proof['ref'], str) or not isinstance(proof['sha256'], str)
                or not re.fullmatch(r'[a-f0-9]{64}', proof['sha256'])
                or proof['ref'].startswith('/') or '..' in Path(proof['ref']).parts or '\\' in proof['ref']):
            return False
        try:
            content = (base / proof['ref']).read_bytes()
        except OSError:
            return False
        if hashlib.sha256(content).hexdigest() != proof['sha256']:
            return False
        recognized |= proof['kind'] == 'isolated_recognition'
    return recognized


def support_table(backend=None):
    """Verified executor combinations keyed by (cli, version, model, launch). Tests may inject
    `backend.image_support` as a mapping of the same rows; they go through the same checks."""
    table = getattr(backend, 'image_support', None)
    if table is not None:
        items = table.values() if isinstance(table, dict) and all(isinstance(v, dict) for v in table.values()) else ()
        return {(item['cli'], item['version'], item['model'], item['launch']): item for item in items if _evidence_sound(item, SUPPORT_TABLE.parent)}
    try:
        stamp = SUPPORT_TABLE.stat().st_mtime_ns
    except OSError:
        return {}
    with _lock:
        if _support_cache.get('stamp') == stamp:
            return _support_cache['rows']
    try:
        document = json.loads(SUPPORT_TABLE.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        document = {}
    items = document.get('combinations') if isinstance(document, dict) else None
    valid = {(item['cli'], item['version'], item['model'], item['launch']): item
             for item in (items if isinstance(items, list) else []) if _evidence_sound(item, SUPPORT_TABLE.parent)}
    with _lock:
        _support_cache.update(stamp=stamp, rows=valid)
    return valid


def binding(backend, session):
    """What a capability is bound to: executor cli, installed version, model and launch mode."""
    store = backend.store
    bot = store.get_bot(session['bot_id'])
    definition = store._session_bot_definition(session, bot) or bot['definition']
    executor = next((item for item in definition['executors'] if item['cli'] == session['cli']), {})
    earlier = rows(store, 'SELECT 1 FROM session_input_resources mine JOIN session_input_resources other'
                         ' ON other.resource_id=mine.resource_id JOIN session_turns t ON t.session_id=other.session_id'
                         ' WHERE mine.session_id=? LIMIT 1', session['id'])
    return {'cli': session['cli'], 'version': getattr(connector(backend, session['cli']), 'version', None),
            'model': executor.get('model'), 'launch': 'resume' if earlier else 'new'}


def capability(backend, session):
    """Unverified executors accept no images; the client shows the reason and keeps the draft."""
    scope = binding(backend, session)
    view = {'state': 'unverified', 'reason': '这个执行器还没验证过看图，现在只能发文字', 'max_images': 0,
            'formats': list(FORMATS), 'max_bytes_per_image': MAX_IMAGE_BYTES, 'max_bytes_total': MAX_TOTAL_BYTES,
            'max_edge': MAX_EDGE, 'max_pixels': MAX_PIXELS, 'batch': 'all_or_nothing', 'binding': scope}
    driver = connector(backend, session['cli'])
    if driver is UNCONFIGURED or connector_unavailable(driver, session['cli']):
        return {**view, 'state': 'unavailable', 'reason': '执行器现在不可用，只能发文字'}
    row = support_table(backend).get((scope['cli'], scope['version'], scope['model'], scope['launch']))
    if row is None:
        return view
    if not getattr(type(driver), 'image_input', False):
        return {**view, 'state': 'unavailable', 'reason': '这个执行器的当前版本不能传图片，只能发文字'}
    if not row['max_images']:
        return {**view, 'state': 'text_only', 'reason': '这个执行器只接收文字，看不了图片'}
    return {**view, 'state': 'available', 'reason': None, 'max_images': row['max_images'], 'formats': row['formats']}


def require_capability(backend, session, images):
    """Re-checked inside the send transaction: a changed capability refuses before anything is written."""
    view = capability(backend, session)
    if view['state'] != 'available':
        raise APIError(409, 'IMAGE_CAPABILITY_CHANGED', view['reason'])
    if len(images) > view['max_images']:
        raise APIError(409, 'IMAGE_CAPABILITY_CHANGED', f"这个执行器一次最多看 {view['max_images']} 张图片，现在是 {len(images)} 张")
    return view


def sweep(backend, force=False):
    """Reclaim expired uploads and unbound images; files referenced by a bound image stay."""
    if not force and time.monotonic() - _swept[0] < SWEEP_INTERVAL:
        return None
    _swept[0] = time.monotonic()
    files, clock = ImageFiles(backend.data_dir), getattr(backend, 'image_now', None) or now
    stale, digests = backend.store.images.expire(now=clock())
    for upload_id in stale:
        files.drop_stage(upload_id)
    live = backend.store.images.referenced(digests)
    files.remove_unreferenced(digests - live)
    return len(stale)


def startup(backend):
    """Reclaim what an interrupted process left: stale stages and files no row references."""
    files = ImageFiles(backend.data_dir)
    sweep(backend, force=True)
    try:
        open_uploads = {row['id'] for row in rows(backend.store, "SELECT id FROM image_uploads WHERE state='open'")}
        for upload_id in files.stale_stages(open_uploads):
            files.drop_stage(upload_id)
        live = {row['sha256'] for row in rows(backend.store, "SELECT DISTINCT sha256 FROM images")}
        files.remove_unreferenced(files.orphans(live))
    except OSError:
        _LOG.warning('Image cleanup could not finish')


# --- HTTP operations -----------------------------------------------------------

def clock(backend):
    return getattr(backend, 'image_now', None) or now


def _session(backend, params, headers):
    """Uploads and sends belong to the window principal of a human session."""
    if headers.get('X-Anpai-Session'):
        raise APIError(403, 'FORBIDDEN')
    session = backend.store.get_session(params['id'])
    if session['origin'] == 'event':
        raise APIError(403, 'FORBIDDEN')
    return session, 'local'


def get_capability(backend, params, query, body, headers):
    session, _ = _session(backend, params, headers)
    sweep(backend)
    return 200, capability(backend, session)


def uuid_hex():
    return secrets.token_hex(16)


def _shift(stamp, seconds):
    return (datetime.fromisoformat(stamp.replace('Z', '+00:00')) + timedelta(seconds=seconds)).isoformat().replace('+00:00', 'Z')


def start_upload(backend, params, query, body, headers):
    validate('ImageUploadStart', body)
    session, principal = _session(backend, params, headers)
    upload_id = uuid_hex()

    def run():
        ledger, stamp = backend.store.images, clock(backend)
        # Unbound bytes (open uploads plus ready images) are capped per session and per principal.
        if (ledger.unbound_bytes(session['id'], principal) + body['total_bytes'] > SESSION_UNBOUND_BYTES
                or ledger.principal_unbound_bytes(principal) + body['total_bytes'] > PRINCIPAL_UNBOUND_BYTES):
            raise APIError(429, 'RATE_LIMITED', '未发送的图片太多，请等它们过期或先发送')
        expires = _shift(stamp(), UNBOUND_TTL)
        ledger.start_upload(upload_id, session['id'], principal, body['media_type'], body['total_bytes'],
                            -(-body['total_bytes'] // MAX_CHUNK_BYTES), now=stamp(), expires_at=expires)
        return 201, {'upload_id': upload_id, 'state': 'open', 'chunk_max_bytes': MAX_CHUNK_BYTES,
                     'chunks': -(-body['total_bytes'] // MAX_CHUNK_BYTES), 'expires_at': expires}
    return backend.once('post_session_image_uploads', params, headers, {**body, 'upload_id': upload_id}, run)[:2]


def put_chunk(backend, params, query, body, headers):
    validate('ImageChunk', body)
    session, principal = _session(backend, params, headers)
    try:
        index, raw = int(params['index']), base64.b64decode(body['data'], validate=True)
    except ValueError:
        raise APIError(400, 'INVALID_REQUEST') from None
    digest = hashlib.sha256(raw).hexdigest()

    def run():
        ledger = backend.store.images
        upload = ledger.upload(params['upload_id'])
        if upload['session_id'] != session['id'] or upload['principal'] != principal:
            raise APIError(403, 'FORBIDDEN')
        if upload['state'] != 'open' or upload['expires_at'] <= clock(backend)():
            raise APIError(410, 'CURSOR_EXPIRED', '这次上传已过期，请重新上传')
        # Every chunk but the last has the full size, so the count cannot be padded or truncated.
        expected = MAX_CHUNK_BYTES if index < upload['chunks'] - 1 else upload['total_bytes'] - MAX_CHUNK_BYTES * (upload['chunks'] - 1)
        if not 0 <= index < upload['chunks'] or len(raw) != expected:
            raise APIError(400, 'INVALID_REQUEST')
        if index not in ledger.chunks(upload['id']):
            ImageFiles(backend.data_dir).put_chunk(upload['id'], index, raw)
        received = ledger.put_chunk(upload['id'], index, digest, len(raw))
        return 200, {'upload_id': upload['id'], 'index': index, 'received': received}
    return backend.once('put_session_image_chunk', params, headers,
                        {'index': index, 'sha256': digest, 'bytes': len(raw)}, run)[:2]


def complete_upload(backend, params, query, body, headers):
    validate('ImageUploadComplete', body)
    session, principal = _session(backend, params, headers)
    prepared = {}

    def prepare(ledger, upload):
        """Assembly, verification and files happen before the ledger transaction; stored files are
        content addressed, so a retry that repeats this work changes nothing."""
        files, pieces = ImageFiles(backend.data_dir), []
        chunks = ledger.chunks(upload['id'])
        if set(chunks) != set(range(upload['chunks'])):
            raise APIError(409, 'CONFLICT', '图片还没有传完')
        for seq in range(upload['chunks']):
            piece = files.chunk(upload['id'], seq, chunks[seq]['bytes'])
            if hashlib.sha256(piece).hexdigest() != chunks[seq]['sha256']:
                raise APIError(409, 'CONFLICT')
            pieces.append(piece)
        data = b''.join(pieces)
        if len(data) != upload['total_bytes'] or hashlib.sha256(data).hexdigest() != body['sha256']:
            raise APIError(400, 'IMAGE_REJECTED', '图片内容和摘要不一致，请重新上传')
        try:
            info = process_image(data, upload['media_type'])
        except ImageError as exc:
            raise rejected(exc) from None
        prepared.update(info, image_id=uuid_hex(), upload_id=upload['id'], upload_sha256=body['sha256'],
                        upload_bytes=len(data), files=files, stored=files.save(info))
        del data, pieces

    def run():
        ledger, stamp = backend.store.images, clock(backend)
        upload = ledger.upload(params['upload_id'])
        if upload['session_id'] != session['id'] or upload['principal'] != principal:
            raise APIError(403, 'FORBIDDEN')
        if upload['state'] == 'completed':
            return 200, image_view(ledger.image_of_upload(upload['id']))
        if upload['state'] != 'open' or upload['expires_at'] <= stamp():
            raise APIError(410, 'CURSOR_EXPIRED', '这次上传已过期，请重新上传')
        if not prepared:
            prepare(ledger, upload)
        created = stamp()
        ledger.create_image({'id': prepared['image_id'], 'session_id': session['id'], 'principal': principal,
                             'upload_id': upload['id'], 'created_at': created,
                             'expires_at': _shift(created, UNBOUND_TTL), 'bytes': len(prepared['data']),
                             **{key: prepared[key] for key in ('media_type', 'width', 'height', 'upload_bytes', 'upload_sha256')},
                             'sha256': prepared['stored']})
        ledger.finish_upload(upload['id'], now=created)
        prepared['files'].drop_stage(upload['id'])
        return 200, image_view(ledger.get_image(prepared['image_id']))
    return backend.once('post_session_image_complete', params, headers, {'sha256': body['sha256']}, run)[:2]


def image_view(image):
    """What the client keeps: the opaque reference plus facts it can show before a read."""
    return {'upload_id': image['upload_id'], 'state': 'completed', 'expires_at': image['expires_at'],
            'image': {'id': image['id'], 'sha256': image['sha256'], 'media_type': image['media_type'],
                      'width': image['width'], 'height': image['height'], 'bytes': image['bytes']}}


def get_image(backend, params, query, body, headers):
    """Authorized read of a normalized original; only the window reads images. A session callback
    has no image route: connectors receive short-lived copies from the service, never over HTTP."""
    caller(headers)
    image = backend.store.images.get_image(params['image_id'])
    if image['session_id'] != params['id'] or (image['state'] != 'bound' and image['expires_at'] <= clock(backend)()):
        raise APIError(404, 'NOT_FOUND')
    try:
        data = ImageFiles(backend.data_dir).load(image['sha256'], image['media_type'], image['bytes'])
    except StoreError:
        raise APIError(409, 'CONFLICT') from None
    return 200, {'id': image['id'], 'sha256': image['sha256'], 'media_type': image['media_type'],
                 'data': base64.b64encode(data).decode('ascii')}


def bind_images(backend, session_id, principal, mid, refs):
    """Inside the send transaction: every reference must name a ready, unexpired image of this
    session and principal with the digest the client recorded, and the batch must fit the total."""
    ledger = backend.store.images
    found, total = [], 0
    for ref in refs:
        try:
            image = ledger.get_image(ref['id'])
        except StoreError:
            raise APIError(400, 'IMAGE_REJECTED', '图片引用无效或已过期，请重新添加') from None
        if image['sha256'] != ref['sha256'] or image['state'] != 'ready' or image['expires_at'] <= clock(backend)():
            raise APIError(400, 'IMAGE_REJECTED', '图片引用无效或已过期，请重新添加')
        if image['session_id'] != session_id or image['principal'] != principal:
            raise APIError(403, 'FORBIDDEN')
        total += image['upload_bytes']
        found.append(image)
    if total > MAX_TOTAL_BYTES:
        raise APIError(400, 'IMAGE_REJECTED', '这条消息的图片合计不能超过 8 MiB')
    try:
        ledger.bind(mid, session_id, principal, [image['id'] for image in found], now=clock(backend)())
    except StoreError as exc:
        if exc.code == 'FORBIDDEN':
            raise APIError(403, 'FORBIDDEN') from None
        raise APIError(400, 'IMAGE_REJECTED', '图片已经被另一条消息使用，请重新添加') from None
    return [{'id': image['id'], 'sha256': image['sha256'], 'media_type': image['media_type']} for image in found]


def message_images(backend, mid):
    return [{'id': row['id'], 'sha256': row['sha256']} for row in backend.store.images.images_for_message(mid)]


def turn_delivery(backend, turn_id, headers):
    """`delivery` is only reported for turns that carry images, and only to a client that
    declared the feature, so an older client never meets a field it cannot decode."""
    found = backend.store.images.delivery(turn_id)
    return found if found and headers.get(FEATURES) else None


OPERATIONS = {
    'get_session_image_capability': get_capability,
    'post_session_image_uploads': start_upload,
    'put_session_image_chunk': put_chunk,
    'post_session_image_complete': complete_upload,
    'get_session_image': get_image,
}
