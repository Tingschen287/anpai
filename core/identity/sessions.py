"""ANPAI_SESSION values: issued by this service process for the sessions it starts or resumes.
A restart forgets every value, so a stray child of an old process is refused."""
import hashlib
import secrets
import threading


def _key(token):
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


class SessionIdentities:
    def __init__(self):
        self._lock = threading.Lock()
        self._tokens, self._identities = {}, {}

    def issue(self, session_id, bot_id, role):
        """One value per session; a bot principal never carries a human identity."""
        if role not in ('owner', 'external'):
            raise ValueError('role must be owner or external')
        with self._lock:
            token = self._tokens.get(session_id)
            if token is None:
                token = self._tokens[session_id] = secrets.token_urlsafe(32)
                self._identities[_key(token)] = {'principal': 'session:' + session_id, 'role': role,
                                                 'session_id': session_id, 'bot_id': bot_id}
            return token

    def token(self, session_id):
        with self._lock:
            return self._tokens.get(session_id)

    def authenticate(self, token):
        if not isinstance(token, str) or not token:
            return None
        with self._lock:
            identity = self._identities.get(_key(token))
        return dict(identity) if identity else None
