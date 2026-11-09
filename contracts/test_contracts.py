import copy
import json
import sqlite3
import threading
import unittest
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from http.server import ThreadingHTTPServer
from jsonschema import Draft202012Validator, ValidationError, FormatChecker
from openapi_spec_validator import validate_spec
from contracts.mock_service import Handler, API, FIXTURES, validate

ROOT = Path(__file__).parent

def read(name):
    return json.loads((ROOT / name).read_text())

def database():
    db = sqlite3.connect(':memory:')
    db.executescript((ROOT / 'store.sql').read_text())
    for sql in read('sql.fixtures.json')['setup']:
        db.execute(sql)
    return db

class SchemaTests(unittest.TestCase):
    def test_openapi_document(self):
        validate_spec(API)

    def test_all_schemas_compile(self):
        for name, schema in API['components']['schemas'].items():
            with self.subTest(name=name):
                Draft202012Validator.check_schema(schema)

    def test_http_fixture_coverage(self):
        expected = {(m, p) for p, ops in API['paths'].items() for m in ops if p != '/v1/stream'}
        self.assertEqual(expected, {(f['method'], f['path']) for f in FIXTURES})

    def test_fixture_semantics(self):
        patch = next(f for f in FIXTURES if f['method']=='patch')
        self.assertEqual(patch['request']['state'],patch['response']['state'])
        rpc = read('plugin.fixtures.json')['positive']
        requests = {v['id']:v['method'] for v in rpc if 'method' in v}
        expected = {'initialize':{'protocol_version','capabilities'},'action.invoke':{'output_ref'},'event.emit':{'accepted'}}
        for value in rpc:
            if 'result' in value:
                self.assertEqual(set(value['result']),expected[requests[value['id']]])
        self.assertNotEqual({'accepted'},expected['initialize'])

    def test_handshake_parameters(self):
        params=API['paths']['/v1/stream']['get']['parameters']
        schema={'type':'object','properties':{p['name']:p['schema'] for p in params},'required':[p['name'] for p in params if p.get('required')],'additionalProperties':False}
        for value in read('handshake.fixtures.json')['positive']:
            validate(schema,value)
        for value in read('handshake.fixtures.json')['negative']:
            with self.assertRaises(ValidationError):validate(schema,value)

    def test_all_six_panels(self):
        for value in read('panel.fixtures.json')['positive']:
            validate({'$ref':'#/components/schemas/Panel'},value)
        for value in read('panel.fixtures.json')['negative']:
            with self.assertRaises(ValidationError):validate({'$ref':'#/components/schemas/Panel'},value)

    def test_error_codes(self):
        for op in [o for p,ops in API['paths'].items() if p != '/v1/stream' for o in ops.values()]:
            for status in ('400','401','403','404','409','410','422','429','501'):
                self.assertEqual(op['responses'][status]['content']['application/json']['schema']['$ref'], '#/components/schemas/Error')

class StoreTests(unittest.TestCase):
    def setUp(self):
        self.db = database()
        self.addCleanup(self.db.close)

    def test_sql_positive(self):
        for sql in read('sql.fixtures.json')['positive']:
            self.db.execute(sql)
        self.assertEqual(self.db.execute("SELECT state FROM tasks").fetchone()[0], 'done')

    def test_restart_unknown_no_replay(self):
        for j, state in enumerate(('starting', 'idle', 'busy', 'ended')):
            self.db.execute('INSERT INTO sessions VALUES(?,?,?,?,?,?,?,?,?)', (str(j),'worker',1,'fake',None,state,'human','fixture','fixture'))
        self.db.execute("INSERT INTO runs VALUES('active','t','worker','fake','high','running',0,0,'fixture','pending')")
        self.db.execute("INSERT INTO messages VALUES('pending','th','worker','worker','notice','owner',0,'{}')")
        self.db.commit()
        self.db.executescript((ROOT / 'recover.sql').read_text())
        self.assertEqual(self.db.execute("SELECT count(*) FROM sessions WHERE state='unknown'").fetchone()[0],3)
        self.assertEqual(self.db.execute("SELECT status FROM runs WHERE id='active'").fetchone()[0],'unknown')
        self.assertEqual(self.db.execute('SELECT count(*) FROM runs').fetchone()[0],1)
        self.assertEqual(self.db.execute('SELECT count(*) FROM messages').fetchone()[0],1)
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("UPDATE sessions SET state='busy' WHERE id='0'")

    def test_stale_pass_does_not_cover_new_evidence(self):
        self.db.execute("INSERT INTO reviews VALUES('r','t',1,'reviewer','pass','{}')")
        self.db.execute("UPDATE tasks SET evidence='[{}]',revision=2 WHERE id='t'")
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'REVIEW_REQUIRED'):
            self.db.execute("UPDATE tasks SET state='done' WHERE id='t'")

    def test_any_executor_cannot_review(self):
        self.db.execute("INSERT INTO runs VALUES('r','t','reviewer','fake','high','done',0,0,'fixture','pending')")
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'FORBIDDEN'):
            self.db.execute("INSERT INTO reviews VALUES('r','t',1,'reviewer','pass','{}')")

    def test_review_then_executor_cannot_complete(self):
        self.db.execute("INSERT INTO reviews VALUES('r','t',1,'reviewer','pass','{}')")
        self.db.execute("INSERT INTO runs VALUES('r','t','reviewer','fake','high','done',0,0,'fixture','pending')")
        with self.assertRaisesRegex(sqlite3.IntegrityError,'REVIEW_REQUIRED'):
            self.db.execute("UPDATE tasks SET state='done' WHERE id='t'")

    def test_latest_review_must_pass(self):
        self.db.execute("INSERT INTO reviews VALUES('r','t',1,'reviewer','pass','{}')")
        self.db.execute("INSERT INTO reviews VALUES('r2','t',1,'reviewer','fail','{}')")
        with self.assertRaisesRegex(sqlite3.IntegrityError,'REVIEW_REQUIRED'):
            self.db.execute("UPDATE tasks SET state='done' WHERE id='t'")

    def test_graph_state_owned(self):
        self.db.execute("UPDATE tasks SET graph_ref='{}' WHERE id='t'")
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'GRAPH_OWNED'):
            self.db.execute("UPDATE tasks SET state='waiting' WHERE id='t'")

    def test_only_verified_human_answers(self):
        self.db.execute("INSERT INTO decisions(id,context,options,recommend) VALUES('d','fixture','[]','yes')")
        self.db.execute("INSERT INTO principals VALUES('bot','bot','session')")
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("UPDATE decisions SET state='answered',answer='yes',answered_by='bot',answered_via='mac_signed' WHERE id='d'")
        self.db.execute("INSERT INTO principals VALUES('human','human','mac_signed')")
        self.db.execute("UPDATE decisions SET state='answered',answer='yes',answered_by='human',answered_via='mac_signed' WHERE id='d'")
        self.assertEqual(self.db.execute('SELECT answered_by FROM decisions').fetchone()[0],'human')

    def test_event_dedupe(self):
        sql = "INSERT INTO events VALUES(?, 'fixture','fixture','{}','k','external',NULL,NULL,'fixture')"
        self.db.execute(sql,('1',))
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute(sql,('2',))

    def test_migration_rollback(self):
        self.assertEqual(self.db.execute('PRAGMA user_version').fetchone()[0],1)
        self.db.commit()
        self.db.execute('BEGIN')
        self.db.execute('CREATE TABLE migration_probe(id)')
        self.db.rollback()
        self.assertFalse(self.db.execute("SELECT name FROM sqlite_master WHERE name='migration_probe'").fetchall())

class HttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        Handler.cache = {}
        cls.server = ThreadingHTTPServer(('127.0.0.1',0),Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever,daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def request(self, path='/v1/status', method='GET', body=None, headers=None):
        h = {'Authorization':'Bearer fixture-only','Idempotency-Key':'test-'+self.id()}
        h.update(headers or {})
        req = Request('http://127.0.0.1:'+str(self.server.server_port)+path,
                      data=json.dumps(body).encode() if body is not None else None,headers=h,method=method)
        try:
            response = urlopen(req)
        except HTTPError as e:
            response = e
        with response:
            return response.status,json.loads(response.read())

    def test_auth_and_origin(self):
        self.assertEqual(self.request(headers={'Authorization':'Bearer wrong'})[0],401)
        self.assertEqual(self.request(headers={'Origin':'https://external.invalid'})[0],403)
        self.assertEqual(self.request()[0],200)

    def test_browser_bootstrap_cookie(self):
        req=Request('http://127.0.0.1:'+str(self.server.server_port)+'/v1/auth/browser',data=b'',method='POST',headers={'Authorization':'Bearer fixture-only','Idempotency-Key':self.id()})
        with urlopen(req) as response:
            self.assertIn('HttpOnly',response.headers['Set-Cookie'])
            self.assertIn('SameSite=Strict',response.headers['Set-Cookie'])
        self.assertEqual(self.request(headers={'Authorization':'','Cookie':'anpai_browser=fixture-ws-only'})[0],401)

    def test_no_human_proof_in_mock(self):
        self.assertEqual(self.request('/v1/decisions/d/answer','POST',{'answer':'yes','proof':'fake'})[0],403)

    def test_trust_injection_rejected(self):
        f=next(f for f in FIXTURES if f['path']=='/v1/events' and f['method']=='post')
        self.assertEqual(self.request('/v1/events','POST',dict(f['request'],trust='owner'))[0],400)

    def test_idempotency_conflict(self):
        f=next(f for f in FIXTURES if f['path']=='/v1/bots' and f['method']=='post')
        first=self.request('/v1/bots','POST',f['request'])
        self.assertEqual(first[0],201)
        self.assertEqual(first,self.request('/v1/bots','POST',f['request']))
        self.assertEqual(self.request('/v1/bots','POST',dict(f['request'],name='other'))[0],409)

    def test_stream_fixture_http(self):
        status,body=self.request('/v1/stream/events?after=0&limit=50')
        self.assertEqual(status,200)
        self.assertEqual(body['items'][0]['seq'],1)
        self.assertEqual(self.request('/v1/stream/events?after=-1')[0],400)

    def test_gap_catchup(self):
        received = [read('ws.fixtures.json')['positive'][0]]
        after = 1
        while True:
            status, page = self.request('/v1/stream/events?after='+str(after)+'&limit=2&epoch=fixture')
            self.assertEqual(status,200)
            received.extend(page['items'])
            if page['next_after'] is None:
                break
            after = page['next_after']
        self.assertEqual([e['seq'] for e in received],list(range(1,11)))
        self.assertEqual(self.request('/v1/stream/events?epoch=old')[0],410)
        self.assertEqual(self.request('/v1/stream/events?after=99')[0],400)

# Each fixture yields a separately counted test, including each HTTP interface.
def http_fixture(f):
    def test(self):
        op=API['paths'][f['path']][f['method']]
        if 'requestBody' in op:
            schema=op['requestBody']['content']['application/json']['schema']
            validate(schema,f['request'])
            with self.assertRaises(ValidationError):validate(schema,f['negative_request'])
        schema=next(iter(op['responses'].values()))['content']['application/json']['schema']
        validate(schema,f['response'])
        with self.assertRaises(ValidationError):validate(schema,f['negative_response'])
    return test
for idx,f in enumerate(FIXTURES):
    setattr(SchemaTests,'test_http_%02d_%s'%(idx,f['method']),http_fixture(f))

def schema_fixture(schema,value,good):
    def test(self):
        validator=Draft202012Validator(read(schema),format_checker=FormatChecker())
        if good:validator.validate(value)
        else:
            with self.assertRaises(ValidationError):validator.validate(value)
    return test
for schema,fixtures in [('ws.schema.json','ws.fixtures.json'),('message.schema.json','message.fixtures.json'),('plugin-rpc.schema.json','plugin.fixtures.json'),('plugin-manifest.schema.json','manifest.fixtures.json')]:
    for group,values in read(fixtures).items():
        for idx,value in enumerate(values):
            setattr(SchemaTests,'test_'+schema.split('.')[0]+'_'+group+'_'+str(idx),schema_fixture(schema,value,group=='positive'))

def sql_negative(sql):
    def test(self):
        with self.assertRaises(sqlite3.IntegrityError):self.db.execute(sql)
    return test
for idx,sql in enumerate(read('sql.fixtures.json')['negative']):
    setattr(StoreTests,'test_sql_negative_'+str(idx),sql_negative(sql))

if __name__=='__main__':unittest.main()
