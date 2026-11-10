"""Authenticate the actual Unix-socket peer using its kernel audit token."""
import ctypes
import ctypes.util
import os
import re
import sys


class _AuditToken(ctypes.Structure):
    _fields_ = [('value', ctypes.c_uint32 * 8)]


class MacSignedPeer:
    def __init__(self, bundle_id, *, team_id=None, test_anchor_sha1=None):
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.-]{0,254}', bundle_id):
            raise ValueError('invalid bundle ID')
        if bool(team_id) == bool(test_anchor_sha1):
            raise ValueError('configure exactly one signing authority')
        if team_id:
            if not re.fullmatch(r'[A-Z0-9]{10}', team_id):
                raise ValueError('invalid Team ID')
            anchor = 'anchor apple generic and certificate leaf[subject.OU] = "' + team_id + '"'
        elif test_anchor_sha1.startswith('adhoc:'):
            cdhash = test_anchor_sha1.removeprefix('adhoc:')
            if not re.fullmatch(r'[A-Fa-f0-9]{40}', cdhash):
                raise ValueError('invalid ad-hoc cdhash')
            # Explicit development mode: bind the signing identifier and the
            # exact code directory, in addition to the kernel-verified euid.
            anchor = 'cdhash H"' + cdhash + '"'
        else:
            if not re.fullmatch(r'[A-Fa-f0-9]{40}', test_anchor_sha1):
                raise ValueError('invalid test certificate fingerprint')
            anchor = 'anchor H"' + test_anchor_sha1 + '"'
        self.requirement = 'identifier "' + bundle_id + '" and ' + anchor

    @staticmethod
    def _log(reason):
        print('human-proof peer rejected: ' + reason, file=sys.stderr)

    def __call__(self, connection):
        if sys.platform != 'darwin':
            return None
        try:
            # SOL_LOCAL=0, LOCAL_PEERTOKEN=6. The token is supplied by the kernel,
            # includes a PID version, and is passed intact to Security.framework.
            token = connection.getsockopt(0, 6, ctypes.sizeof(_AuditToken))
            if len(token) != ctypes.sizeof(_AuditToken):
                self._log('invalid audit token length')
                return None
            audit = _AuditToken.from_buffer_copy(token)
            bsm = ctypes.CDLL(ctypes.util.find_library('bsm'))
            bsm.audit_token_to_euid.argtypes = [_AuditToken]
            bsm.audit_token_to_euid.restype = ctypes.c_uint32
            if bsm.audit_token_to_euid(audit) != os.geteuid():
                self._log('effective user mismatch')
                return None
            return token if self._check_signature(token) else None
        except (OSError, ValueError, AttributeError, TypeError) as exc:
            self._log('peer lookup failed: ' + type(exc).__name__)
            return None

    def _check_signature(self, token):
        cf = ctypes.CDLL(ctypes.util.find_library('CoreFoundation'))
        sec = ctypes.CDLL(ctypes.util.find_library('Security'))
        ptr = ctypes.c_void_p
        cf.CFDataCreate.argtypes = [ptr, ptr, ctypes.c_long]
        cf.CFDataCreate.restype = ptr
        cf.CFDictionaryCreate.argtypes = [ptr, ptr, ptr, ctypes.c_long, ptr, ptr]
        cf.CFDictionaryCreate.restype = ptr
        cf.CFStringCreateWithCString.argtypes = [ptr, ctypes.c_char_p, ctypes.c_uint32]
        cf.CFStringCreateWithCString.restype = ptr
        cf.CFRelease.argtypes = [ptr]
        sec.SecCodeCopyGuestWithAttributes.argtypes = [ptr, ptr, ctypes.c_uint32, ctypes.POINTER(ptr)]
        sec.SecRequirementCreateWithString.argtypes = [ptr, ctypes.c_uint32, ctypes.POINTER(ptr)]
        sec.SecCodeCheckValidity.argtypes = [ptr, ctypes.c_uint32, ptr]
        data = attrs = text = code = requirement = None
        try:
            raw = ctypes.create_string_buffer(token)
            data = cf.CFDataCreate(None, raw, len(token))
            key = ptr.in_dll(sec, 'kSecGuestAttributeAudit')
            keys, values = (ptr * 1)(key), (ptr * 1)(data)
            attrs = cf.CFDictionaryCreate(None, keys, values, 1, None, None)
            text = cf.CFStringCreateWithCString(None, self.requirement.encode(), 0x08000100)
            code, requirement = ptr(), ptr()
            if not data or not attrs or not text:
                self._log('Security.framework allocation failed')
                return False
            status = sec.SecCodeCopyGuestWithAttributes(None, attrs, 0, ctypes.byref(code))
            if status != 0:
                self._log(f'SecCodeCopyGuestWithAttributes={status}')
                return False
            status = sec.SecRequirementCreateWithString(text, 0, ctypes.byref(requirement))
            if status != 0:
                self._log(f'SecRequirementCreateWithString={status}')
                return False
            status = sec.SecCodeCheckValidity(code, 0, requirement)
            if status != 0:
                self._log(f'SecCodeCheckValidity={status}')
            return status == 0
        finally:
            for item in (requirement, code, text, attrs, data):
                if item:
                    cf.CFRelease(item)
