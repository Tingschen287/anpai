"""Session images on a real ledger: chunked upload, local verification, capability, binding, delivery and reclaim.

Every picture is synthesized here with the standard library (PNG by hand, JPEG by a tiny
valid encoder). No real image, path or model is used.
"""
import base64
import hashlib
import http.client
import json
import os
import socket
import stat
import struct
import tempfile
import threading
import unittest
import uuid
import zlib
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from core.api import APIError, LocalService
from core.api.service import Handler, MAX_BODY
from core.backend import Backend, Connector, ledger
from core.backend import images as service
from core.backend.sessions import Turn, dispatch
from core.store import Store, StoreError

BOT = {'name': 'lead', 'avatar': 'L', 'type': 'lead', 'mode': 'resident',
       'executors': [{'cli': 'script', 'model': 'fixture', 'effort': 'low'}], 'studio': 'm1',
       'brief': 'm1/brief.md', 'listen': {'version': 1, 'rules': []}, 'trust': 'owner'}
PNG_SIG = b'\x89PNG\r\n\x1a\n'
CHUNK = service.MAX_CHUNK_BYTES
FEATURE = {'X-Anpai-Features': 'images'}


class Script(Connector):
    """Keeps each turn; `outcome` is the delivery report a connector would make."""
    version, capabilities = 'test', {'interrupt': True}
    supervisor_capabilities = frozenset({'conversation', 'decision', 'task', 'dispatch', 'ledger_read_once'})

    def __init__(self, outcome=None):
        self.outcome, self.sent = outcome, []

    def start(self, session, executor):
        return 'native-' + session['id']

    def send(self, turn, text):
        self.sent.append((turn, text))
        if self.outcome:
            turn.image_delivery(*self.outcome)


def driver(takes_images=False, outcome=None):
    """A connector build; only one that declares image_input can be handed pictures."""
    cls = type('ImageScript' if takes_images else 'TextScript', (Script,), {'image_input': True} if takes_images else {})
    return cls(outcome)


def chunk(kind, payload):
    return struct.pack('>I', len(payload)) + kind + payload + struct.pack('>I', zlib.crc32(kind + payload))


def png(width, height, *, colour=2, depth=8, extra=(), interlace=0, rows=None):
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[colour]
    rowbytes = (width * channels * depth + 7) // 8
    raw = b''.join(b'\x00' + bytes(rowbytes) for _ in range(height if rows is None else rows))
    header = struct.pack('>IIBBBBB', width, height, depth, colour, 0, 0, interlace)
    return PNG_SIG + chunk(b'IHDR', header) + b''.join(extra) + chunk(b'IDAT', zlib.compress(raw)) + chunk(b'IEND', b'')


class Bits:
    def __init__(self):
        self.acc = self.n = 0
        self.out = bytearray()

    def put(self, text):
        for bit in text:
            self.acc = self.acc << 1 | (bit == '1')
            self.n += 1
            if self.n == 8:
                self.out.append(self.acc)
                if self.acc == 0xFF:
                    self.out.append(0)
                self.acc = self.n = 0

    def pad(self):
        while self.n:
            self.put('1')

    def restart(self, number):
        self.pad()
        self.out += bytes((0xFF, 0xD0 + number))


def jpeg(width, height, *, sampling=((1, 1),), progressive=False, restart=0, app=(), trailing=b'', orientation=None,
         eoi=True, cut=0, swap=None):
    """A minimal valid JPEG: every block is DC 0 then EOB, coded with one-bit codes."""
    def seg(marker, payload):
        return bytes((0xFF, marker)) + struct.pack('>H', len(payload) + 2) + payload

    ids = [1, 2, 3][:len(sampling)]
    out = [b'\xff\xd8', *[seg(0xE1, item) for item in app]]
    if orientation:
        out.append(seg(0xE1, b'Exif\x00\x00II\x2a\x00\x08\x00\x00\x00' + struct.pack('<H', 1) + struct.pack('<HHI', 0x0112, 3, 1)
                       + struct.pack('<H', orientation) + b'\x00\x00' + struct.pack('<I', 0)))
    out.append(seg(0xDB, b'\x00' + bytes([1] * 64)))
    out.append(seg(0xC2 if progressive else 0xC0, bytes([8]) + struct.pack('>HH', height, width) + bytes([len(ids)])
                   + b''.join(bytes((cid, sampling[k][0] << 4 | sampling[k][1], 0)) for k, cid in enumerate(ids))))
    one = bytes([1] + [0] * 15)
    out.append(seg(0xC4, b'\x00' + one + b'\x00' + b'\x10' + one + b'\x00'))
    if restart:
        out.append(seg(0xDD, struct.pack('>H', restart)))
    hmax, vmax = max(s[0] for s in sampling), max(s[1] for s in sampling)
    per = [h * v for h, v in sampling]
    mcus = (-(-width // (8 * hmax))) * (-(-height // (8 * vmax)))

    def scan(ids_, ss, se, bits_per_unit, units, restarts):
        writer = Bits()
        for unit in range(units):
            if restarts and unit and unit % restarts == 0:
                writer.restart((unit // restarts - 1) % 8)
            for _ in range(bits_per_unit(unit)):
                writer.put('0')
        if swap is not None:
            writer.out[swap] ^= 0x55
        writer.pad()
        head = bytes([len(ids_)]) + b''.join(bytes((cid, 0)) for cid in ids_) + bytes((ss, se, 0))
        return seg(0xDA, head) + bytes(writer.out)

    if progressive:
        out.append(scan(ids, 0, 0, lambda unit: sum(per), mcus, restart))
        for k, cid in enumerate(ids):
            blocks = -(-(-(-width * sampling[k][0] // hmax)) // 8) * -(-(-(-height * sampling[k][1] // vmax)) // 8)
            out.append(scan([cid], 1, 63, lambda unit: 1, blocks, restart))
    else:
        out.append(scan(ids, 0, 63, lambda unit: 2 * sum(per), mcus, restart))  # DC then EOB for every block
    if eoi:
        out.append(b'\xff\xd9')
    data = b''.join(out) + trailing
    return data[:len(data) - cut] if cut else data


def exif_app(text):
    return b'Exif\x00\x00II\x2a\x00GPS' + text.encode('utf-8')


class ImageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir, self.work = Path(tmp.name) / 'data', Path(tmp.name) / 'workspace'
        brief = self.work / BOT['brief']
        brief.parent.mkdir(parents=True)
        brief.write_text('Synthetic job brief', encoding='utf-8')
        self.proof_dir = self.work / 'fixtures' / 'image-evidence'
        self.proof_dir.mkdir(parents=True)
        patch = mock.patch.object(service, 'SUPPORT_TABLE', self.proof_dir.parent / 'image_support.json')
        patch.start()
        self.addCleanup(patch.stop)

    def open(self, connector=None, support=None):
        self.connector = connector if connector is not None else driver()
        self.store = ledger(self.dir)
        self.addCleanup(self.store.close)
        self.backend = Backend(self.store, self.dir, {'script': self.connector}).start()
        if support is not None:
            self.backend.image_support = support
        self.addCleanup(self.backend.close)
        self.bot = self.call('post_bots', BOT)[1]

    def call(self, op, body=None, headers=None, query=None, key=None, **params):
        headers = {'Idempotency-Key': key or uuid.uuid4().hex, **(headers or {})}
        return self.backend.handle(op, params, query or {}, body, headers)

    def fails(self, status, code, *args, **kwargs):
        with self.assertRaises(APIError) as caught:
            self.call(*args, **kwargs)
        self.assertEqual((caught.exception.status, caught.exception.code), (status, code), caught.exception.message)
        return caught.exception

    def session(self, bot=None):
        bot = bot or self.bot
        return self.call('post_sessions', {'bot_id': bot['id'], 'workdir': 'm1'})[1]

    def lease(self, s):
        view = self.call('post_session_lease_acquire', {'holder': 'window'}, id=s['id'])[1]
        return {'X-Anpai-Lease': view['lease_id'], 'X-Anpai-Fence': str(view['generation'])}

    def verified(self, max_images=4):
        # both launch modes: a session becomes `resume` for the executor after its first turn
        return {('script', 'test', 'fixture', 'new'): self.entry(max_images),
                ('script', 'test', 'fixture', 'resume'): {**self.entry(max_images), 'launch': 'resume', 'evidence': [self.proof()]}}

    def entry(self, max_images=4):
        return {'cli': 'script', 'version': 'test', 'model': 'fixture', 'launch': 'new', 'max_images': max_images,
                'formats': ['image/png', 'image/jpeg'], 'evidence': [self.proof()]}

    def proof(self):
        path = self.proof_dir / (uuid.uuid4().hex + '.json')
        path.write_text('{"answer": "left red square, right blue circle"}')
        return {'kind': 'isolated_recognition', 'ref': 'image-evidence/' + path.name,
                'sha256': hashlib.sha256(path.read_bytes()).hexdigest(), 'verified_at': '2026-12-15T00:00:00Z'}

    def start(self, s, data, media_type=None, session_id=None):
        media_type = media_type or ('image/png' if data.startswith(PNG_SIG) else 'image/jpeg')
        return self.call('post_session_image_uploads', {'media_type': media_type, 'total_bytes': len(data)},
                         id=session_id or s['id'])[1]

    def put(self, s, upload_id, index, piece, session_id=None):
        return self.call('put_session_image_chunk', {'data': base64.b64encode(piece).decode()}, id=session_id or s['id'],
                         upload_id=upload_id, index=str(index))

    def upload(self, s, data, **kwargs):
        """Drive start/chunks/complete; returns (status, body)."""
        started = self.start(s, data, kwargs.get('media_type'), kwargs.get('session_id'))
        pieces = [data[i:i + CHUNK] for i in range(0, len(data), CHUNK)]
        for index, piece in enumerate(pieces):
            self.put(s, started['upload_id'], index, piece, kwargs.get('session_id'))
        try:
            return self.call('post_session_image_complete', {'sha256': kwargs.get('digest') or hashlib.sha256(data).hexdigest()},
                             id=kwargs.get('session_id') or s['id'], upload_id=started['upload_id'])
        except APIError as exc:
            return exc.status, {'error': {'code': exc.code, 'message': exc.message}}

    def refs(self, s, *pictures):
        return [{'id': done[1]['image']['id'], 'sha256': done[1]['image']['sha256']} for done in pictures]

    def send(self, s, fence, images, text=None, mid=None, key=None, headers=None):
        body = {'mid': mid or uuid.uuid4().hex, 'thread': s['id'], 'to': s['bot_id'], 'kind': 'question'}
        if text is not None:
            body['body_ref'] = self.call('post_v1_content', {'text': text, 'media_type': 'text/plain'})[1]
        if images is not None:
            body['images'] = images
        return self.call('post_sessions_id_messages', body, {**fence, **(headers or {})}, key=key, id=s['id'])

    def history(self, s, features=False):
        return self.call('get_v1_sessions_id_messages', id=s['id'], headers=FEATURE if features else {})[1]['items']

    def turn(self, s, turn_id):
        return self.call('get_session_turn', id=s['id'], turn_id=turn_id, headers=FEATURE)[1]

    def count(self, table):
        return self.store._conn.execute(f'SELECT count(*) FROM {table}').fetchone()[0]

    # --- upload protocol ---------------------------------------------------

    def test_chunk_bounds_order_replay_and_digest(self):
        self.open()
        s = self.session()
        data = os.urandom(CHUNK * 2 + 1000)
        started = self.start(s, data)
        self.assertEqual((started['state'], started['chunk_max_bytes'], started['chunks']), ('open', CHUNK, 3))
        self.assertLess(len(json.dumps({'data': base64.b64encode(b'\x00' * CHUNK).decode()}).encode()), 1024 * 1024)
        self.fails(400, 'INVALID_REQUEST', 'put_session_image_chunk', {'data': base64.b64encode(b'\x00' * (CHUNK + 1)).decode()},
                   id=s['id'], upload_id=started['upload_id'], index='0')  # one byte over the chunk limit
        self.fails(400, 'INVALID_REQUEST', 'put_session_image_chunk', {'data': base64.b64encode(b'\x00' * (CHUNK - 1)).decode()},
                   id=s['id'], upload_id=started['upload_id'], index='0')  # every chunk but the last has the full size
        self.fails(400, 'INVALID_REQUEST', 'put_session_image_chunk', {'data': 'A?=='}, id=s['id'], upload_id=started['upload_id'], index='0')
        key = uuid.uuid4().hex
        first = self.put(s, started['upload_id'], 1, data[CHUNK:2 * CHUNK])
        self.assertEqual(first, (200, {'upload_id': started['upload_id'], 'index': 1, 'received': 1}))  # out of order is fine
        replay = self.call('put_session_image_chunk', {'data': base64.b64encode(data[CHUNK:2 * CHUNK]).decode()}, key=key,
                           id=s['id'], upload_id=started['upload_id'], index='1')
        self.assertEqual(replay, first)
        self.put(s, started['upload_id'], 1, data[CHUNK:2 * CHUNK])  # another key, same bytes: still one chunk
        self.fails(409, 'CONFLICT', 'put_session_image_chunk', {'data': base64.b64encode(b'x' * CHUNK).decode()},
                   id=s['id'], upload_id=started['upload_id'], index='1')  # other bytes for the same position
        self.put(s, started['upload_id'], 2, data[2 * CHUNK:])
        self.fails(400, 'INVALID_REQUEST', 'put_session_image_chunk', {'data': base64.b64encode(b'x' * CHUNK).decode()},
                   id=s['id'], upload_id=started['upload_id'], index='3')
        self.fails(409, 'CONFLICT', 'post_session_image_complete', {'sha256': hashlib.sha256(data).hexdigest()},
                   id=s['id'], upload_id=started['upload_id'])  # chunk 0 has not arrived
        self.put(s, started['upload_id'], 0, data[:CHUNK])
        self.fails(400, 'IMAGE_REJECTED', 'post_session_image_complete', {'sha256': 'f' * 64}, id=s['id'], upload_id=started['upload_id'])
        self.fails(400, 'IMAGE_REJECTED', 'post_session_image_complete', {'sha256': hashlib.sha256(data).hexdigest()},
                   id=s['id'], upload_id=started['upload_id'])  # random bytes are not a picture
        self.fails(400, 'INVALID_REQUEST', 'post_session_image_uploads', {'media_type': 'image/png', 'total_bytes': 4 * 1024 * 1024 + 1}, id=s['id'])
        self.fails(400, 'INVALID_REQUEST', 'post_session_image_uploads', {'media_type': 'image/png', 'total_bytes': 10, 'name': 'a.png'}, id=s['id'])
        self.fails(403, 'FORBIDDEN', 'post_session_image_uploads', {'media_type': 'image/png', 'total_bytes': 10}, id=s['id'],
                   headers={'X-Anpai-Session': 'anything'})  # a bot session never uploads
        self.assertEqual(self.count('image_chunks'), 3)

    def test_reassembled_bytes_must_match_the_declared_digest(self):
        self.open()
        s = self.session()
        status, body = self.upload(s, png(9, 7), digest='e' * 64)
        self.assertEqual((status, body['error']['code']), (400, 'IMAGE_REJECTED'))
        self.assertEqual(self.count('images'), 0)

    # --- verification and normalization ------------------------------------

    def test_png_is_verified_and_metadata_is_stripped(self):
        self.open()
        s = self.session()
        notes = (chunk(b'tEXt', b'Comment\x00GPS 31.2,121.4'), chunk(b'eXIf', b'MM\x00\x2a\x00\x00\x00\x08home/user'),
                 chunk(b'tIME', b'\x07\xea\x0c\x0f\x0a\x1e\x00'), chunk(b'iTXt', b'x\x00\x00en\x00key\x00value'))
        first, plain = self.upload(s, png(9, 7, extra=notes))[1]['image'], self.upload(s, png(9, 7))[1]['image']
        self.assertEqual((first['media_type'], first['width'], first['height']), ('image/png', 9, 7))
        self.assertEqual(first['sha256'], plain['sha256'])  # deterministic, and every note is gone
        read = self.call('get_session_image', id=s['id'], image_id=first['id'])[1]
        self.assertEqual(hashlib.sha256(base64.b64decode(read['data'])).hexdigest(), first['sha256'])
        self.assertNotIn(b'GPS', base64.b64decode(read['data']))
        for colour, depth in ((0, 16), (4, 8), (6, 16)):
            self.assertEqual(self.upload(self.session(), png(5, 4, colour=colour, depth=depth))[0], 200, (colour, depth))
        self.assertEqual(self.upload(self.session(), png(5, 4, colour=3, depth=1, extra=(chunk(b'PLTE', bytes((1, 2, 3, 4, 5, 6))), chunk(b'tRNS', b'\x00\x80'))))[0], 200)
        self.assertEqual(self.upload(self.session(), png(5, 4, extra=(chunk(b'sRGB', b'\x00'), chunk(b'gAMA', b'\x00\x00\xb1\x8f'))))[0], 200)
        self.assertEqual(self.upload(self.session(), png(1, 4096))[0], 200)
        self.assertEqual(self.upload(self.session(), png(4096, 1))[0], 200)

    def test_defective_png_jpeg_and_fake_extensions_refuse_the_whole_image(self):
        self.open()
        good = png(9, 7)
        cases = {
            'not a picture': (b'GIF89a' + bytes(40), None),
            'fake extension': (good, 'image/jpeg'),
            'jpeg declared png': (jpeg(16, 16), 'image/png'),
            'truncated': (good[:-5], None),
            'bad crc': (good[:-17] + b'\x00\x00\x00\x00' + good[-13:], None),
            'data after iend': (good + b'\x00', None),
            'animated': (png(9, 7, extra=(chunk(b'acTL', b'\x00\x00\x00\x01\x00\x00\x00\x00'),)), None),
            'interlaced': (png(9, 7, interlace=1), None),
            'zero dimension': (good[:16] + b'\x00\x00\x00\x00' + good[20:], None),
            'edge over 4096': (png(4097, 1), None),
            'unknown critical chunk': (png(9, 7, extra=(chunk(b'KRIT', b'\x00'),)), None),
            'short pixels': (png(9, 7, rows=3), None),
            'extra pixels': (png(9, 7, rows=9), None),
            'jpeg trailing data': (jpeg(16, 16, trailing=b'\x00'), None),
            'jpeg no eoi': (jpeg(16, 16, eoi=False), None),
            'jpeg cut': (jpeg(16, 16, cut=1), None),
            'jpeg corrupt entropy': (jpeg(32, 32, swap=0), None),
            'jpeg missing restart': (jpeg(32, 32, restart=1)[:-2], None),
        }
        for name, (data, media_type) in cases.items():
            with self.subTest(name=name):
                status, body = self.upload(self.session(), data, media_type=media_type)
                self.assertEqual((status, body['error']['code']), (400, 'IMAGE_REJECTED'), body)
                self.assertNotIn('data', body['error']['message'])
        self.assertEqual(self.count('images'), 0)
        self.assertFalse((self.dir / 'images' / 'orig').exists() and any((self.dir / 'images' / 'orig').rglob('*.*')))
        status, body = self.upload(self.session(), png(4096, 4096))  # 16,777,216 pixels
        self.assertEqual((status, body['error']['code']), (400, 'IMAGE_REJECTED'))
        self.assertIn('1600 万', body['error']['message'])

    def test_jpeg_variants_pass_and_only_the_orientation_tag_survives(self):
        self.open()
        s = self.session()
        variants = {'gray': jpeg(20, 12), '420': jpeg(20, 12, sampling=((2, 2), (1, 1), (1, 1))),
                    'progressive': jpeg(20, 12, sampling=((2, 2), (1, 1), (1, 1)), progressive=True),
                    'restart': jpeg(20, 12, sampling=((2, 2), (1, 1), (1, 1)), restart=1),
                    'restart progressive': jpeg(20, 12, sampling=((2, 2), (1, 1), (1, 1)), progressive=True, restart=1)}
        for name, data in variants.items():
            with self.subTest(name=name):
                done = self.upload(self.session(), data)
                self.assertEqual((done[0], done[1]['image']['media_type'], done[1]['image']['width']), (200, 'image/jpeg', 20), done)
        notes = (exif_app('31.2,121.4 serial 123'), b'http://xmp.test/p <x:xmpmeta/>')
        bare = self.upload(s, jpeg(16, 16))[1]['image']
        noted = self.upload(s, jpeg(16, 16, app=notes))[1]['image']
        turned = self.upload(s, jpeg(16, 16, app=notes, orientation=6))[1]['image']
        again = self.upload(s, jpeg(16, 16, app=notes, orientation=6))[1]['image']
        self.assertEqual(turned['sha256'], again['sha256'])
        self.assertEqual(bare['sha256'], noted['sha256'])  # notes removed, the pixels are the same picture
        stored = base64.b64decode(self.call('get_session_image', id=s['id'], image_id=noted['id'])[1]['data'])
        rotated = base64.b64decode(self.call('get_session_image', id=s['id'], image_id=turned['id'])[1]['data'])
        for text in (b'GPS', b'serial', b'xmp', b'Adobe', b'Exif'):
            self.assertNotIn(text, stored)
        for text in (b'GPS', b'serial', b'xmp'):
            self.assertNotIn(text, rotated)
        self.assertIn(b'Exif\x00\x00II\x2a\x00', rotated)  # ...but a minimal orientation tag keeps the picture upright

    # --- storage, authorization and reclaim --------------------------------

    def test_files_are_private_content_addressed_and_reads_are_authorized(self):
        self.open()
        s, other = self.session(), self.session()
        image = self.upload(s, png(9, 7, extra=(chunk(b'tEXt', b'k\x00v'),)))[1]['image']
        root = self.dir / 'images'
        stored = next((root / 'orig').rglob(image['sha256'] + '.*'))
        self.assertEqual(stored.parent.name, image['sha256'][:2])
        self.assertEqual(stat.S_IMODE(stored.stat().st_mode), 0o600)
        self.assertEqual({stat.S_IMODE(path.stat().st_mode) for path in (root, root / 'orig', stored.parent)}, {0o700})
        self.assertEqual(hashlib.sha256(stored.read_bytes()).hexdigest(), image['sha256'])
        self.assertFalse(list((root / 'stage').iterdir()))  # staged chunks are gone once the image exists
        self.fails(404, 'NOT_FOUND', 'get_session_image', id=other['id'], image_id=image['id'])  # another session's path
        self.fails(404, 'NOT_FOUND', 'get_session_image', id=s['id'], image_id='f' * 32)  # forged reference
        self.fails(403, 'FORBIDDEN', 'get_session_image', id=s['id'], image_id=image['id'], headers={'X-Anpai-Session': 'forged'})
        token, foreign = (self.backend.environment(sid)['ANPAI_SESSION'] for sid in (s['id'], other['id']))
        for session_id, identity in ((other['id'], foreign), (s['id'], token)):  # a bot session has no image route at all
            self.fails(403, 'FORBIDDEN', 'get_session_image', id=session_id, image_id=image['id'], headers={'X-Anpai-Session': identity})
        stored.write_bytes(stored.read_bytes()[:-1])  # tampering is detected before anything is returned
        self.fails(409, 'CONFLICT', 'get_session_image', id=s['id'], image_id=image['id'])

    def test_expiry_reclaims_unbound_uploads_and_keeps_bound_images(self):
        self.open(driver(takes_images=True), self.verified())
        s = self.session()
        fence = self.lease(s)
        stamps = ['2026-11-09T00:00:00Z']
        self.backend.image_now = lambda: stamps[0]
        keep = self.upload(s, png(9, 7))[1]['image']
        self.assertEqual(self.send(s, fence, [{'id': keep['id'], 'sha256': keep['sha256']}], 'look')[0], 201)
        self.connector.sent[0][0].finish('succeeded')
        loose = self.upload(s, png(9, 8, extra=(chunk(b'tEXt', b'a\x00b'),)))[1]['image']
        stale = self.start(s, png(9, 7) + bytes(CHUNK * 2))  # declared, one chunk sent, never completed
        self.put(s, stale['upload_id'], 0, b'\x00' * CHUNK)
        self.fails(409, 'CONFLICT', 'post_session_image_complete', {'sha256': 'a' * 64}, id=s['id'], upload_id=stale['upload_id'])
        stage = self.dir / 'images' / 'stage'
        self.assertTrue(any(stage.iterdir()))
        stamps[0] = '2026-11-10T00:30:00Z'
        service.startup(self.backend)
        self.assertFalse(list(stage.iterdir()))
        self.assertFalse(list((self.dir / 'images' / 'orig' / loose['sha256'][:2]).glob(loose['sha256'] + '.*')))
        self.assertTrue((self.dir / 'images' / 'orig' / keep['sha256'][:2] / (keep['sha256'] + '.png')).exists())
        self.assertEqual(self.call('get_session_image', id=s['id'], image_id=keep['id'])[0], 200)
        self.fails(404, 'NOT_FOUND', 'get_session_image', id=s['id'], image_id=loose['id'])
        self.fails(400, 'IMAGE_REJECTED', 'post_sessions_id_messages',
                   {'mid': uuid.uuid4().hex, 'thread': s['id'], 'to': s['bot_id'], 'kind': 'question', 'images': [{'id': loose['id'], 'sha256': loose['sha256']}]},
                   fence, id=s['id'])  # an expired reference cannot be bound any more
        self.fails(404, 'NOT_FOUND', 'put_session_image_chunk', {'data': base64.b64encode(b'\x00' * 10).decode()},
                   id=s['id'], upload_id=stale['upload_id'], index='1')  # a reclaimed upload reads like a forged one
        self.assertEqual(len(self.history(s, features=True)), 1)  # the bound message is untouched
        self.assertEqual(self.count('images'), 1)

    def test_unbound_uploads_are_capped_per_session_and_principal(self):
        self.open()
        s, other = self.session(), self.session()
        with mock.patch.object(service, 'SESSION_UNBOUND_BYTES', 100), mock.patch.object(service, 'PRINCIPAL_UNBOUND_BYTES', 150):
            self.call('post_session_image_uploads', {'media_type': 'image/png', 'total_bytes': 60}, id=s['id'])
            self.call('post_session_image_uploads', {'media_type': 'image/png', 'total_bytes': 40}, id=s['id'])
            self.fails(429, 'RATE_LIMITED', 'post_session_image_uploads', {'media_type': 'image/png', 'total_bytes': 1}, id=s['id'])
            self.call('post_session_image_uploads', {'media_type': 'image/png', 'total_bytes': 50}, id=other['id'])
            self.fails(429, 'RATE_LIMITED', 'post_session_image_uploads', {'media_type': 'image/png', 'total_bytes': 1}, id=other['id'])

    # --- capability ------------------------------------------------------------

    def test_capability_is_unverified_by_default_and_bound_to_the_session(self):
        self.open(driver(takes_images=True))
        s = self.session()
        status, view = self.call('get_session_image_capability', id=s['id'])
        self.assertEqual((status, view['state'], view['max_images']), (200, 'unverified', 0))
        self.assertEqual(view['binding'], {'cli': 'script', 'version': 'test', 'model': 'fixture', 'launch': 'new'})
        self.assertTrue(view['reason'] and view['batch'] == 'all_or_nothing')
        self.fails(403, 'FORBIDDEN', 'get_session_image_capability', id=s['id'], headers={'X-Anpai-Session': 'x'})
        row = self.verified(2)
        self.backend.image_support = {}
        self.assertEqual(self.call('get_session_image_capability', id=s['id'])[1]['state'], 'unverified')
        for broken in ('missing evidence', 'altered evidence', 'no recognition', 'too many', 'outside format', 'extra field'):
            entry = json.loads(json.dumps(row[('script', 'test', 'fixture', 'new')]))
            if broken == 'missing evidence':
                entry['evidence'] = []
            elif broken == 'altered evidence':
                entry['evidence'][0]['sha256'] = 'b' * 64
            elif broken == 'no recognition':
                entry['evidence'][0]['kind'] = 'help_text'
            elif broken == 'too many':
                entry['max_images'] = 5
            elif broken == 'outside format':
                entry['formats'] = ['image/gif']
            else:
                entry['note'] = 'trust me'
            self.backend.image_support = {('script', 'test', 'fixture', 'new'): entry}
            with self.subTest(broken=broken):
                self.assertEqual(self.call('get_session_image_capability', id=s['id'])[1]['state'], 'unverified')
        self.backend.image_support = row
        self.assertEqual(self.call('get_session_image_capability', id=s['id'])[1]['max_images'], 2)
        self.backend.image_support = {('script', 'test', 'fixture', 'resume'): {**row[('script', 'test', 'fixture', 'new')], 'launch': 'resume'}}
        self.assertEqual(self.call('get_session_image_capability', id=s['id'])[1]['state'], 'unverified')  # launch is part of the binding
        self.open(driver(), row)  # a connector build that cannot pass pictures on stays unavailable
        s = self.session()
        self.assertEqual(self.call('get_session_image_capability', id=s['id'])[1]['state'], 'unavailable')
        self.open(driver(takes_images=True), {key: {**value, 'max_images': 0} for key, value in row.items()})
        s = self.session()
        self.assertEqual(self.call('get_session_image_capability', id=s['id'])[1]['state'], 'text_only')

    def test_file_table_requires_evidence_files_with_matching_digests(self):
        self.open(driver(takes_images=True))
        s = self.session()
        entry = {'cli': 'script', 'version': 'test', 'model': 'fixture', 'launch': 'new', 'max_images': 3, 'formats': ['image/png'],
                 'evidence': [{'kind': 'isolated_recognition', 'ref': 'image-evidence/a.json', 'sha256': 'a' * 64, 'verified_at': '2026-12-15T00:00:00Z'}]}
        table = self.work / 'image_support.json'
        evidence = self.work / 'image-evidence'
        evidence.mkdir()
        with mock.patch.object(service, 'SUPPORT_TABLE', table):
            table.write_text(json.dumps({'version': 1, 'combinations': [entry]}))
            self.assertEqual(service.support_table(), {})  # the evidence file does not exist
            (evidence / 'a.json').write_text('{"answer": "left red square, right blue circle"}')
            entry['evidence'][0]['sha256'] = hashlib.sha256((evidence / 'a.json').read_bytes()).hexdigest()
            table.write_text(json.dumps({'version': 1, 'combinations': [entry]}))
            self.assertEqual(len(service.support_table()), 1)
            self.assertEqual(self.call('get_session_image_capability', id=s['id'])[1]['max_images'], 3)
            (evidence / 'a.json').write_text('changed')
            self.assertEqual(service.support_table(), {})  # altered evidence disables the row
            entry['evidence'][0]['ref'] = '../../etc/hosts'
            table.write_text(json.dumps({'version': 1, 'combinations': [entry]}))
            self.assertEqual(service.support_table(), {})
        shipped = Path(service.__file__).parents[1] / 'connectors' / 'image_support.json'
        combinations = json.loads(shipped.read_text(encoding='utf-8'))['combinations']
        with mock.patch.object(service, 'SUPPORT_TABLE', shipped):
            # The loader drops rows with missing evidence, digest mismatches or duplicate bindings.
            self.assertCountEqual(service.support_table().values(), combinations)

    # --- send, binding, delivery and history --------------------------------

    def test_image_failures_keep_payloads_out_of_diagnostics_and_errors(self):
        import io
        import logging
        from contextlib import redirect_stderr, redirect_stdout

        metadata = 'fixture-private-image-metadata'
        original = '/synthetic/private/original-image.png'
        data = png(9, 7, extra=(chunk(b'tEXt', b'note\0' + metadata.encode()),))
        encoded = base64.b64encode(data).decode()
        detail = f'{original} {metadata} {encoded} {data!r}'
        self.open(driver(takes_images=True, outcome=('rejected', detail)), self.verified())
        s = self.session()
        fence = self.lease(s)

        printed, logged = io.StringIO(), io.StringIO()
        handler = logging.StreamHandler(logged)
        root = logging.getLogger()
        root.addHandler(handler)
        try:
            with redirect_stdout(printed), redirect_stderr(printed):
                status, error = self.upload(s, data, digest='e' * 64)
                self.assertEqual((status, error['error']['code']), (400, 'IMAGE_REJECTED'))
                image = self.upload(s, data)
                status, receipt = self.send(s, fence, self.refs(s, image), 'fixture text')
                self.assertEqual(status, 201)
                turn = self.turn(s, receipt['turn']['id'])
                self.assertEqual(turn['delivery'], {'state': 'rejected', 'reason': '这个执行器现在不能接收图片'})
                with mock.patch.object(service, 'sweep', side_effect=OSError(detail)):
                    service.startup(self.backend)
                events = self.backend.events.page(limit=100)
                diagnostics = self.call('get_status')[1]
        finally:
            root.removeHandler(handler)
            handler.close()

        self.assertIn('Image cleanup could not finish', logged.getvalue())
        self.assertIn('IMAGES_NOT_DELIVERED', json.dumps(events))
        outputs = (logged.getvalue(), printed.getvalue(), json.dumps(error, ensure_ascii=False),
                   json.dumps(turn, ensure_ascii=False), json.dumps(events, ensure_ascii=False),
                   json.dumps(diagnostics, ensure_ascii=False))
        for output in outputs:
            for marker in (encoded, data.hex(), repr(data), original, metadata):
                self.assertNotIn(marker, output)

    def test_send_with_images_is_refused_before_anything_is_written_until_verified(self):
        self.open()
        s = self.session()
        fence = self.lease(s)
        image = self.upload(s, png(9, 7))[1]['image']
        ref = {'id': image['id'], 'sha256': image['sha256']}
        error = self.fails(409, 'IMAGE_CAPABILITY_CHANGED', 'post_sessions_id_messages',
                           {'mid': 'm1', 'thread': s['id'], 'to': s['bot_id'], 'kind': 'question', 'images': [ref]}, fence, id=s['id'])
        self.assertTrue(error.message)
        self.assertEqual(self.history(s, features=True), [])
        self.assertEqual(self.count('session_turns'), 0)
        self.assertEqual(self.connector.sent, [])
        self.assertEqual(self.store._conn.execute('SELECT state FROM images').fetchone()[0], 'ready')  # free for a later send
        self.assertEqual(self.store._conn.execute('SELECT state FROM sessions WHERE id=?', (s['id'],)).fetchone()[0], 'idle')

    def test_verified_send_binds_in_order_replays_once_and_reports_delivery(self):
        self.open(driver(takes_images=True, outcome=('rejected', '模型拒绝看图')), self.verified(2))
        s, other = self.session(), self.session()
        fence = self.lease(s)
        first, second = self.upload(s, png(9, 7, extra=(chunk(b'tEXt', b'a\x00b'),))), self.upload(s, jpeg(16, 16))
        refs = self.refs(s, first, second)
        body = {'mid': 'm1', 'thread': s['id'], 'to': s['bot_id'], 'kind': 'question', 'images': refs}
        self.fails(403, 'FORBIDDEN', 'post_sessions_id_messages', {**body, 'mid': 'x1'}, self.lease(other), id=other['id'])  # another session
        self.fails(400, 'IMAGE_REJECTED', 'post_sessions_id_messages', {**body, 'images': [{'id': 'f' * 32, 'sha256': refs[0]['sha256']}]}, fence, id=s['id'])
        self.fails(400, 'IMAGE_REJECTED', 'post_sessions_id_messages', {**body, 'images': [{**refs[0], 'sha256': 'e' * 64}]}, fence, id=s['id'])
        self.fails(400, 'INVALID_REQUEST', 'post_sessions_id_messages', {**body, 'images': refs + refs + refs}, fence, id=s['id'])
        self.fails(400, 'INVALID_REQUEST', 'post_sessions_id_messages', {k: v for k, v in body.items() if k != 'images'}, fence, id=s['id'])
        third = self.upload(s, png(9, 7))[1]['image']
        over = self.fails(409, 'IMAGE_CAPABILITY_CHANGED', 'post_sessions_id_messages',
                          {**body, 'images': refs + [{'id': third['id'], 'sha256': third['sha256']}]}, fence, id=s['id'])
        self.assertIn('2 张', over.message)
        self.assertEqual(self.history(s, features=True), [])
        key = uuid.uuid4().hex
        status, receipt = self.send(s, fence, refs, 'look', mid='m1', key=key)
        self.assertEqual(status, 201, receipt)
        self.assertEqual(receipt['message']['images'], refs)  # the order and digests that were sent
        self.assertEqual(receipt['turn']['delivery'], {'state': 'pending'})
        turn = self.turn(s, receipt['turn']['id'])
        self.assertEqual((turn['state'], turn['delivery']), ('failed', {'state': 'rejected', 'reason': '模型拒绝看图'}))
        self.assertNotIn('delivery', self.call('get_session_turn', id=s['id'], turn_id=turn['id'])[1])  # an older client never sees it
        self.assertEqual(self.send(s, fence, refs, 'look', mid='m1', key=key), (status, receipt))  # replay: same receipt
        self.assertEqual(len(self.connector.sent), 1)  # ...and the connector was called once
        self.assertEqual([image['id'] for image in self.connector.sent[0][0].images], [r['id'] for r in refs])
        self.assertTrue(self.connector.sent[0][1].endswith('look'))  # the brief prefix of a first turn, then the text
        self.fails(409, 'IDEMPOTENCY_CONFLICT', 'post_sessions_id_messages', {**body, 'images': refs[::-1]}, fence, id=s['id'], key=key)
        self.fails(409, 'IDEMPOTENCY_CONFLICT', 'post_sessions_id_messages',
                   {**body, 'images': [refs[0], {'id': third['id'], 'sha256': third['sha256']}]}, fence, id=s['id'], key=key)
        self.fails(400, 'IMAGE_REJECTED', 'post_sessions_id_messages', {**body, 'mid': 'm2'}, fence, id=s['id'])  # one image, one message
        with_features, without = self.history(s, features=True), self.history(s)
        self.assertEqual([item['message']['images'] for item in with_features], [refs])
        self.assertNotIn('images', without[0]['message'])
        self.assertEqual(self.connector.sent, self.connector.sent[:1])
        self.fails(409, 'CONFLICT', 'post_messages_mid_forward',
                   {'mid': 'f1', 'thread': s['id'], 'to': s['bot_id'], 'kind': 'notice', 'images': refs}, mid='m1')  # forwarding carries no pictures

    def test_picture_only_and_text_and_picture_sends_and_delivery_states(self):
        self.open(driver(takes_images=True), self.verified())
        s = self.session()
        fence = self.lease(s)
        status, receipt = self.send(s, fence, self.refs(s, self.upload(s, png(9, 7))), text=None, mid='p1')
        self.assertEqual(status, 201, receipt)
        self.assertEqual(len(self.connector.sent), 1)  # picture only: the brief-prefixed empty text, nothing invented
        self.assertNotIn('look', self.connector.sent[0][1])
        self.connector.sent[0][0].finish('succeeded')
        item = self.history(s, features=True)[0]['message']
        self.assertEqual(item['body_ref']['sha256'], hashlib.sha256(b'').hexdigest())  # the canonical empty body
        picture = self.upload(s, jpeg(16, 16))[1]['image']
        status, both = self.send(s, fence, [{'id': picture['id'], 'sha256': picture['sha256']}], text='one picture', mid='p2')
        self.assertEqual((status, self.connector.sent[1][1]), (201, 'one picture'))
        self.connector.sent[1][0].finish('succeeded')
        self.connector.outcome = None
        status, plain = self.send(s, fence, None, 'plain text', mid='p3')
        self.assertEqual(status, 201)
        self.assertNotIn('delivery', plain['turn'])  # a text turn has no delivery record at all
        self.connector.sent[2][0].finish('succeeded')
        self.assertEqual(self.call('get_session_turn', id=s['id'], turn_id=plain['turn']['id'], headers=FEATURE)[1].get('delivery'), None)
        fourth = self.upload(s, png(4, 4))[1]['image']
        self.connector.outcome = ('unconfirmed', '连接器断线')
        status, pending = self.send(s, fence, [{'id': fourth['id'], 'sha256': fourth['sha256']}], 'again', mid='p4')
        turn = self.turn(s, pending['turn']['id'])
        self.assertEqual((turn['state'], turn['delivery']), ('running', {'state': 'unconfirmed', 'reason': '连接器断线'}))
        live = self.backend.__dict__['_turns'][turn['id']]
        live.image_delivery('delivered')
        self.assertEqual(self.turn(s, turn['id'])['delivery'], {'state': 'delivered'})
        with self.assertRaises(StoreError):
            live.image_delivery('rejected', 'late')  # delivered is final
        events = self.backend.events.page(0, 100)['items']
        self.assertEqual([e['data']['payload']['code'] for e in events if e['type'] == 'session.turn_event' and e['data']['turn_id'] == turn['id']],
                         ['IMAGES_DELIVERY_UNCONFIRMED'])

    def test_successful_turn_requires_an_explicit_image_delivery_confirmation(self):
        self.open(driver(takes_images=True), self.verified())
        s = self.session()
        fence = self.lease(s)
        cases = (
            (('unconfirmed', '连接器断线'), {'state': 'unconfirmed', 'reason': '连接器断线'}),
            (None, {'state': 'unconfirmed', 'reason': '图片送达未确认'}),
            (('delivered',), {'state': 'delivered'}),
        )
        for outcome, expected in cases:
            with self.subTest(outcome=outcome):
                self.connector.outcome = outcome
                refs = self.refs(s, self.upload(s, png(7, 5)))
                status, receipt = self.send(s, fence, refs)
                self.assertEqual(status, 201)
                live, _ = self.connector.sent[-1]
                self.assertEqual(self.turn(s, live.id)['delivery']['state'], outcome[0] if outcome else 'pending')
                self.assertTrue(live.finish('succeeded'))
                turn = self.turn(s, receipt['turn']['id'])
                self.assertEqual((turn['state'], turn['delivery']), ('succeeded', expected))

    def test_a_connector_that_cannot_take_pictures_never_gets_a_text_only_turn(self):
        self.open(driver(takes_images=True), self.verified())
        s = self.session()
        fence = self.lease(s)
        image = self.upload(s, png(9, 7))[1]['image']
        store = self.store
        store.create_turn('t1', s['id'])
        turn = Turn(self.backend, store.get_session(s['id']), 't1', (fence['X-Anpai-Lease'], int(fence['X-Anpai-Fence'])), None,
                    principal='local', images=[{'id': image['id'], 'sha256': image['sha256'], 'media_type': 'image/png'}])
        store.images.set_delivery('t1', 'pending', now='2026-11-09T00:00:00Z')
        del type(self.connector).image_input  # the capability was true a moment ago; the dispatch guard still holds
        dispatch(self.backend, turn, 'send', 'look')
        self.assertEqual(self.connector.sent, [])
        self.assertEqual((store.get_turn('t1')['state'], store.images.delivery('t1')), ('failed', {'state': 'rejected', 'reason': '这个执行器现在不能接收图片'}))

    def test_http_keeps_global_body_limit_and_image_read_window_only(self):
        self.open()
        s = self.session()
        local = LocalService(self.dir, self.backend, allowed_origins=[])
        local.authority, local.token = '127.0.0.1:18761', uuid.uuid4().hex
        server = SimpleNamespace(service=local)

        def request(method, path, data=None, *, length=None, bearer=None, identity=None):
            connection = http.client.HTTPConnection('127.0.0.1', 18761, timeout=5)
            connection.sock, peer = socket.socketpair()
            thread = threading.Thread(target=Handler, args=(peer, ('127.0.0.1', 0), server))
            with peer:
                thread.start()
                try:
                    headers = {'Authorization': 'Bearer ' + (bearer or local.token), 'Idempotency-Key': uuid.uuid4().hex}
                    if identity is not None:
                        headers['X-Anpai-Session'] = identity
                    if length is not None:
                        headers['Content-Length'] = str(length)
                    connection.request(method, path, data, headers)
                    response = connection.getresponse()
                    return response.status, json.loads(response.read())
                finally:
                    connection.close()
                    thread.join(timeout=5)

        start = self.start(s, b'\x00' * CHUNK)
        path = f"/v1/sessions/{s['id']}/images/{start['upload_id']}/chunks/0"
        block = json.dumps({'data': base64.b64encode(b'\x00' * CHUNK).decode()}).encode()
        self.assertLess(len(block), MAX_BODY)
        self.assertEqual(request('PUT', path, block.ljust(MAX_BODY, b' '))[0], 200)
        self.assertEqual(request('PUT', path, length=MAX_BODY + 1)[0], 400)
        self.assertEqual(self.count('image_chunks'), 1)

        image = self.upload(s, png(5, 5))[1]['image']
        read_path = f"/v1/sessions/{s['id']}/images/{image['id']}"
        status, read = request('GET', read_path)
        self.assertEqual(status, 200)
        self.assertEqual(hashlib.sha256(base64.b64decode(read['data'])).hexdigest(), image['sha256'])
        session_token = self.backend.environment(s['id'])['ANPAI_SESSION']
        self.assertEqual(request('GET', read_path, bearer=session_token, identity=session_token)[0], 403)
        self.assertEqual(request('GET', read_path, bearer=session_token)[0], 401)

    def test_interrupted_completion_retains_chunks_for_a_retry(self):
        self.open()
        s = self.session()
        data = jpeg(16, 16)
        start = self.start(s, data)
        upload_id = start['upload_id']
        self.put(s, upload_id, 0, data)
        body = {'sha256': hashlib.sha256(data).hexdigest()}
        with mock.patch.object(self.store.images, 'finish_upload', side_effect=StoreError('CONFLICT')):
            self.fails(409, 'CONFLICT', 'post_session_image_complete', body, id=s['id'], upload_id=upload_id, key='interrupted')
        self.assertEqual(self.count('images'), 0)
        self.assertTrue((self.dir / 'images' / 'stage' / upload_id / '00').is_file())
        status, receipt = self.call('post_session_image_complete', body, id=s['id'], upload_id=upload_id, key='interrupted')
        self.assertEqual((status, receipt['state']), (200, 'completed'))
        self.assertFalse((self.dir / 'images' / 'stage' / upload_id).exists())

    def test_read_refuses_hardlinks_symlinks_and_public_modes(self):
        self.open()
        s = self.session()
        image = self.upload(s, png(7, 5))[1]['image']
        path = self.dir / 'images' / 'orig' / image['sha256'][:2] / (image['sha256'] + '.png')
        alias = self.work / 'alias'
        os.link(path, alias)
        self.fails(409, 'CONFLICT', 'get_session_image', id=s['id'], image_id=image['id'])
        alias.unlink()
        path.chmod(0o644)
        self.fails(409, 'CONFLICT', 'get_session_image', id=s['id'], image_id=image['id'])
        path.chmod(0o600)
        path.rename(alias)
        path.symlink_to(alias)
        self.fails(409, 'CONFLICT', 'get_session_image', id=s['id'], image_id=image['id'])

    def test_empty_text_ref_without_pictures_cannot_start_a_turn(self):
        self.open()
        s = self.session()
        fence = self.lease(s)
        for text in ('', '  '):
            ref = self.call('post_v1_content', {'text': text, 'media_type': 'text/plain'})[1]
            self.fails(400, 'INVALID_REQUEST', 'post_sessions_id_messages',
                       {'mid': 'empty', 'thread': s['id'], 'to': s['bot_id'], 'kind': 'question', 'body_ref': ref},
                       fence, id=s['id'])
        self.assertEqual(self.count('messages'), 0)
        self.assertEqual(self.count('session_turns'), 0)

    def test_upload_start_and_complete_replay_and_conflict(self):
        self.open()
        s = self.session()
        data = png(7, 5)
        request = {'media_type': 'image/png', 'total_bytes': len(data)}
        start = self.call('post_session_image_uploads', request, id=s['id'], key='start')
        self.assertEqual(self.call('post_session_image_uploads', request, id=s['id'], key='start'), start)
        self.fails(409, 'IDEMPOTENCY_CONFLICT', 'post_session_image_uploads',
                   {**request, 'total_bytes': len(data) + 1}, id=s['id'], key='start')
        upload_id = start[1]['upload_id']
        self.put(s, upload_id, 0, data)
        complete = {'sha256': hashlib.sha256(data).hexdigest()}
        result = self.call('post_session_image_complete', complete, id=s['id'], upload_id=upload_id, key='complete')
        self.assertEqual(self.call('post_session_image_complete', complete, id=s['id'], upload_id=upload_id), result)
        self.fails(409, 'CONFLICT', 'post_session_image_complete', {'sha256': '1' * 64},
                   id=s['id'], upload_id=upload_id)
        self.assertEqual(self.count('image_uploads'), 1)
        self.assertEqual(self.count('images'), 1)

    def test_retry_reuploads_but_already_committed_message_is_dispatched_once(self):
        self.open(driver(takes_images=True), self.verified())
        s, pictures = self.session(), (png(7, 5), jpeg(16, 16))
        fence = self.lease(s)
        def uploaded():
            return self.refs(s, *(self.upload(s, data) for data in pictures))
        original = uploaded()
        receipt = self.send(s, fence, original, mid='same', key='same')
        refreshed = uploaded()
        self.assertNotEqual(original, refreshed)
        self.assertEqual(self.send(s, fence, refreshed, mid='same', key='same'), receipt)
        self.assertEqual(len(self.connector.sent), 1)
        self.assertEqual(self.history(s, features=True)[0]['message']['images'], original)
        self.fails(409, 'IDEMPOTENCY_CONFLICT', 'post_sessions_id_messages',
                   {'mid': 'same', 'thread': s['id'], 'to': s['bot_id'], 'kind': 'question', 'images': refreshed[::-1]},
                   fence, id=s['id'], key='same')

    def test_bad_second_image_rejects_whole_batch_before_writing(self):
        rows = {key: {**row, 'formats': ['image/png']} for key, row in self.verified().items()}
        self.open(driver(takes_images=True), rows)
        s = self.session()
        first, second = self.upload(s, png(7, 5)), self.upload(s, jpeg(16, 16))
        fence = self.lease(s)
        self.fails(409, 'IMAGE_CAPABILITY_CHANGED', 'post_sessions_id_messages',
                   {'mid': 'bad-batch', 'thread': s['id'], 'to': s['bot_id'], 'kind': 'question',
                    'images': self.refs(s, first, second)}, fence, id=s['id'])
        self.assertEqual(self.history(s, features=True), [])
        self.assertEqual(self.count('session_turns'), 0)
        self.assertEqual(self.connector.sent, [])
        self.assertEqual(self.count('images'), 2)

    def test_png_adam7_and_invalid_compression(self):
        header = struct.pack('>IIBBBBB', 1, 1, 8, 2, 0, 0, 1)
        begin, end = PNG_SIG + chunk(b'IHDR', header), chunk(b'IEND', b'')
        picture = begin + chunk(b'IDAT', zlib.compress(b'\x00\x11\x22\x33')) + end
        self.assertEqual(service.process_image(picture)['data'], picture)
        # Cross an inflate buffer boundary in the middle of a scanline.
        large = png(501, 53)
        self.assertEqual(service.process_image(large)['data'], large)
        damaged = begin + chunk(b'IDAT', b'wrong zlib') + end
        with self.assertRaises(service.ImageError):
            service.process_image(damaged)

    def test_indexed_png_rejects_out_of_range_palette_references(self):
        def indexed(width, height, depth, scanlines, *, colours=2, interlace=0):
            header = struct.pack('>IIBBBBB', width, height, depth, 3, 0, 0, interlace)
            palette = bytes(range(3 * colours))
            return (PNG_SIG + chunk(b'IHDR', header) + chunk(b'PLTE', palette)
                    + chunk(b'IDAT', zlib.compress(scanlines)) + chunk(b'IEND', b''))

        cases = {
            'unfiltered': indexed(1, 1, 1, bytes([0, 128]), colours=1),
            'sub': indexed(5, 1, 2, bytes([1, 64, 64])),
            'up': indexed(1, 2, 4, bytes([0, 16, 2, 16])),
            'average': indexed(2, 2, 8, bytes([0, 1, 1, 3, 1, 1])),
            'paeth': indexed(2, 2, 8, bytes([0, 1, 1, 4, 0, 1])),
            'adam7': indexed(2, 2, 8, bytes([0, 1, 2, 1, 0, 0, 2]), interlace=1),
        }
        for name, picture in cases.items():
            with self.subTest(name=name), self.assertRaisesRegex(service.ImageError, '调色板'):
                service.process_image(picture)
        # Ignore padding after the final sample and reset the previous row at each pass.
        for valid in (indexed(1, 1, 1, bytes([0, 127]), colours=1),
                      indexed(2, 2, 8, bytes([0, 1, 2, 1, 0, 0, 1]), interlace=1)):
            self.assertEqual(service.process_image(valid)['data'], valid)

        self.open()
        status, result = self.upload(self.session(), cases['unfiltered'])
        self.assertEqual(status, 400)
        self.assertEqual(result['error']['code'], 'IMAGE_REJECTED')
        self.assertEqual(self.count('images'), 0)

    def test_reopening_history_keeps_refs_and_marks_pending_delivery_unconfirmed(self):
        self.open(driver(takes_images=True), self.verified())
        s = self.session()
        images = self.refs(s, self.upload(s, png(9, 7)), self.upload(s, jpeg(16, 16)))
        status, receipt = self.send(s, self.lease(s), images)
        self.assertEqual(status, 201)
        turn_id = receipt['turn']['id']
        self.backend.close()
        reopened = ledger(self.dir)
        backend = Backend(reopened, self.dir).start()
        try:
            self.assertEqual(backend.handle('get_session_turn', {'id': s['id'], 'turn_id': turn_id},
                                            {}, None, FEATURE)[1]['delivery']['state'], 'unconfirmed')
            history = backend.handle('get_v1_sessions_id_messages', {'id': s['id']}, {}, None, FEATURE)[1]
            self.assertEqual(history['items'][0]['message']['images'], images)
            for image in images:
                result = backend.handle('get_session_image', {'id': s['id'], 'image_id': image['id']}, {}, None, {})
                self.assertEqual(hashlib.sha256(base64.b64decode(result[1]['data'])).hexdigest(), image['sha256'])
        finally:
            backend.close()
            reopened.close()

    # --- ledger ---------------------------------------------------------------

    def test_image_tables_are_additive_and_a_ledger_without_them_upgrades(self):
        path = self.work / 'ledger.db'
        with Store(path) as store:
            self.assertEqual(store._conn.execute('PRAGMA user_version').fetchone()[0], 4)
            self.assertTrue(store._conn.execute("SELECT 1 FROM sqlite_master WHERE name='image_bound_kept'").fetchone())
            for name in ('images', 'image_uploads', 'image_chunks', 'turn_image_delivery'):  # their triggers go with them
                store._conn.execute(f'DROP TABLE {name}')
            self.assertFalse(store._conn.execute("SELECT 1 FROM sqlite_master WHERE name='images'").fetchone())
        with Store(path) as reopened:
            self.assertEqual(reopened._conn.execute('PRAGMA user_version').fetchone()[0], 4)
            self.assertTrue(reopened._conn.execute("SELECT 1 FROM sqlite_master WHERE name='images'").fetchone())
            self.assertTrue(reopened._conn.execute("SELECT 1 FROM sqlite_master WHERE name='image_bound_kept'").fetchone())
            self.assertEqual(list(reopened._conn.execute('PRAGMA foreign_key_check')), [])
            with self.assertRaises(StoreError):
                reopened.images.get_image('f' * 32)
