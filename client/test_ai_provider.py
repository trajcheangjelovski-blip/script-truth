import unittest
from unittest.mock import patch, Mock
import ai_provider


class ProviderTests(unittest.TestCase):
    def test_saved_paid_key_does_not_enable_paid_provider(self):
        with patch('ai_provider.requests.post') as post:
            with self.assertRaises(ValueError): ai_provider.responses({'api_key':'old-paid-key'}, {'input':'hello'})
            post.assert_not_called()

    def test_invalid_provider_or_public_gateway_fails_closed(self):
        for cfg in [{'provider':'typo'}, {'gateway_url':'https://api.openai.com','gateway_token':'x'*32}]:
            with self.assertRaises(ValueError): ai_provider.responses(cfg, {'input':'hello'})

    def test_local_job_result_is_compatible_with_existing_consumers(self):
        session=Mock()
        session.__enter__=Mock(return_value=session); session.__exit__=Mock(return_value=False)
        session.post.return_value=Mock(json=lambda:{'id':'a'*64})
        session.get.return_value=Mock(json=lambda:{'state':'done','result':{'output_text':'Local draft'}})
        with patch('ai_provider.requests.Session',return_value=session), patch('ai_provider.requests.post') as paid:
            result=ai_provider.responses({'gateway_token':'x'*32}, {'model':'old-paid-model','input':'Facts only'})
            self.assertEqual('Local draft',result.json()['output_text'])
            paid.assert_not_called()
            self.assertEqual('qwen3.5:9b',session.post.call_args.kwargs['json']['payload']['model'])

    def test_platform_access_token_is_not_authorization(self):
        self.assertFalse(ai_provider.authorized({'access_token':'existing'},'publish'))
        self.assertTrue(ai_provider.authorized({'platform_authorization':{'allowed':True,'reference':'written permission reference','actions':['publish']}},'publish'))


if __name__=='__main__': unittest.main()
