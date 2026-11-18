"""Bots: POST creates version 1; PUT with If-Match adds a version, history is never rewritten."""
import uuid

from .events import rows
from .registry import caller, if_match, listing, validate
from .sessions import require_executor


def view(row):
    return {**row['definition'], 'id': row['id'], 'version': row['version']}


def load(store, bot_id):
    return view(store.get_bot(bot_id))


def create(backend, params, query, body, headers):
    validate('BotInput', body)
    caller(headers)

    def run():
        for executor in body['executors']:
            require_executor(backend, executor)
        return 201, view(backend.store.create_bot(uuid.uuid4().hex, body['name'], body))

    return backend.once('post_bots', params, headers, body, run)[:2]


def replace(backend, params, query, body, headers):
    validate('BotInput', body)
    caller(headers)
    version = if_match(headers)

    def run():
        for executor in body['executors']:
            require_executor(backend, executor)
        return 200, view(backend.store.update_bot(params['id'], body, version, name=body['name']))

    return backend.once('put_bots_id', params, headers, {'body': body, 'if_match': version}, run)[:2]


def read(backend, params, query, body, headers):
    caller(headers)
    return 200, load(backend.store, params['id'])


def index(backend, params, query, body, headers):
    caller(headers)
    return listing(backend.store, 'bots', query, load)


OPERATIONS = {'post_bots': create, 'put_bots_id': replace, 'get_bots_id': read, 'get_bots': index}
SNAPSHOT = {'bots': lambda store: [load(store, row['id'])
                                   for row in rows(store, 'SELECT id FROM bots ORDER BY rowid')]}
