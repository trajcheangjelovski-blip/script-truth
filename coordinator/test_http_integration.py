"""Real HTTP contract tests; Ollama is an explicit fixture, never a real model."""
import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import requests
from local_ai import Handler, Store, Worker

class FakeOllama(BaseHTTPRequestHandler):
    calls = []
    def log_message(self, *_): pass
    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.calls.append(payload)
        raw = json.dumps({'model': payload['model'], 'done': True, 'done_reason': 'stop',
                          'message': {'content': '{"verified":true}'}, 'eval_count': 5, 'eval_duration': 1000000000}).encode()
        self.send_response(200); self.send_header('Content-Length', str(len(raw))); self.end_headers(); self.wfile.write(raw)

class HTTPIntegrationTests(unittest.TestCase):
    def test_authenticated_durable_submit_poll_and_native_ollama_contract(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory)/'jobs.db')
            ollama = ThreadingHTTPServer(('127.0.0.1',0), FakeOllama)
            gateway = ThreadingHTTPServer(('127.0.0.1',0), Handler)
            gateway.token, gateway.store, gateway.model, gateway.context = 'x'*32, store, 'qwen3.5:9b', 16384
            for server in (ollama,gateway): threading.Thread(target=server.serve_forever,daemon=True).start()
            try:
                with requests.Session() as session:
                    session.trust_env = False
                    url = f'http://127.0.0.1:{gateway.server_port}'
                    self.assertEqual(401, session.get(url+'/health',timeout=5).status_code)
                    headers={'Authorization':'Bearer '+'x'*32,'Idempotency-Key':'contract-test'}
                    schema={'type':'object','properties':{'verified':{'type':'boolean'}},'required':['verified'],'additionalProperties':False}
                    request={'mode':'chat','lane':'urgent','payload':{'model':'qwen3.5:9b','messages':[{'role':'user','content':'Use only the supplied test facts.'}],
                        'response_format':{'type':'json_schema','json_schema':{'schema':schema}}}}
                    one=session.post(url+'/v1/jobs',headers=headers,json=request,timeout=5)
                    self.assertEqual(202,one.status_code)
                    two=session.post(url+'/v1/jobs',headers=headers,json=request,timeout=5)
                    self.assertEqual(one.json(),two.json())
                    job_id=one.json()['id']
                    self.assertEqual('queued', session.get(url+'/v1/jobs/'+job_id,headers=headers,timeout=5).json()['state'])
                    worker=Worker(store,f'http://127.0.0.1:{ollama.server_port}','qwen3.5:9b')
                    self.assertTrue(worker.step())
                    done=session.get(url+'/v1/jobs/'+job_id,headers=headers,timeout=5).json()
                    self.assertEqual('done',done['state'])
                    self.assertEqual({'verified':True},json.loads(done['result']['choices'][0]['message']['content']))
                    self.assertEqual(schema,FakeOllama.calls[-1]['format'])
                    self.assertFalse(FakeOllama.calls[-1]['think'])
                    worker.session.close()
            finally:
                for server in (gateway,ollama): server.shutdown(); server.server_close()
