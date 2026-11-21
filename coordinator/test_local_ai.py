import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
import requests
from local_ai import Store, Worker, completion, normalize, private_url


class GatewayTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name)/'jobs.db', capacity=2)
        self.payload = {'messages':[{'role':'user','content':'Summarize supplied evidence'}]}

    def tearDown(self):
        import gc
        gc.collect()
        self.temp.cleanup()

    def test_idempotent_submission_conflict_and_backpressure(self):
        one = self.store.submit('one', self.payload, 'chat', 'news')
        self.assertEqual(one, self.store.submit('one',self.payload,'chat','news'))
        with self.assertRaises(ValueError): self.store.submit('one', {'messages':[]},'chat','news')
        self.store.submit('two',self.payload,'chat','social')
        with self.assertRaises(OverflowError): self.store.submit('three',self.payload,'chat','news')

    def test_restart_recovers_claim_and_priority_is_deterministic(self):
        news = self.store.submit('news',self.payload,'chat','news')
        urgent = self.store.submit('urgent',self.payload,'chat','urgent')
        self.assertEqual(urgent,self.store.claim()['id'])
        self.store.recover()
        self.assertEqual('queued',self.store.get(urgent)['state'])
        self.assertEqual(news,self.store.claim('news')['id'])

    def test_failed_job_requires_explicit_retry_and_model_selection_must_match(self):
        job=self.store.submit('bad',self.payload,'chat','news')
        self.store.claim()
        self.store.finish(job,error='invalid schema')
        self.assertIsNone(self.store.claim())
        self.assertTrue(self.store.retry_failed(job))
        self.assertFalse(self.store.retry_failed(job))
        self.assertEqual(job,self.store.claim()['id'])
        with self.assertRaises(ValueError):
            normalize(self.payload | {'model':'qwen3:14b'},'chat','qwen3.5:9b',16384)

    def test_offline_never_loses_job_or_calls_a_cloud_endpoint(self):
        job=self.store.submit('offline',self.payload,'chat','news')
        worker=Worker(self.store,'http://127.0.0.1:11434','qwen3.5:9b')
        worker.session.post=Mock(side_effect=requests.ConnectionError())
        worker.step()
        self.assertEqual('queued',self.store.get(job)['state'])
        self.assertEqual('http://127.0.0.1:11434/api/chat',worker.session.post.call_args.args[0])

    def test_worker_stores_validated_result_and_metrics(self):
        job=self.store.submit('valid',self.payload,'chat','news')
        worker=Worker(self.store,'http://127.0.0.1:11434','qwen3.5:9b')
        worker.session.post=Mock(return_value=Mock(status_code=200,json=lambda:{'done':True,'done_reason':'stop','message':{'content':'Verified draft'},'eval_count':20,'model':'qwen3.5:9b'}))
        worker.step()
        self.assertEqual('done',self.store.get(job)['state'])
        self.assertEqual(20,self.store.get(job)['result']['metrics']['eval_count'])
        self.assertFalse(worker.session.post.call_args.kwargs['json']['think'])

    def test_schema_reasoning_and_truncation_fail_closed(self):
        data={'done':True,'done_reason':'stop','message':{'content':'{"ready":"yes"}'}}
        schema={'type':'object','properties':{'ready':{'type':'boolean'}},'required':['ready'],'additionalProperties':False}
        with self.assertRaises(Exception): completion(data,schema,'chat')
        for content,reason in [('<think>secret</think>draft','stop'),('partial','length'),('','stop')]:
            with self.assertRaises(ValueError): completion({'done':True,'done_reason':reason,'message':{'content':content}},None,'chat')

    def test_context_overflow_and_external_schema_references_are_rejected(self):
        with self.assertRaises(ValueError): normalize({'messages':[{'role':'user','content':'a'*50000}]},'chat','qwen3.5:9b',8192)
        with self.assertRaises(ValueError): normalize({'messages':self.payload['messages'],'response_format':{'type':'json_schema','json_schema':{'schema':{'$ref':'https://example.com/schema'}}}},'chat','qwen3.5:9b',8192)
        with self.assertRaises(ValueError): private_url('https://8.8.8.8')

    def test_fairness_gives_social_a_turn_without_starving_news(self):
        store=Store(Path(self.temp.name)/'fair.db',capacity=20)
        for i in range(8): store.submit(str(i),self.payload,'chat','urgent')
        social=store.submit('social',self.payload,'chat','social')
        news=store.submit('news',self.payload,'chat','news')
        worker=Worker(store,'http://127.0.0.1:11434','qwen3.5:9b')
        worker.session.post=Mock(return_value=Mock(status_code=200,json=lambda:{'done':True,'done_reason':'stop','message':{'content':'ok'}}))
        for _ in range(6): worker.step()
        self.assertEqual('done',store.get(social)['state'])
        self.assertEqual('done',store.get(news)['state'])


if __name__=='__main__': unittest.main()
