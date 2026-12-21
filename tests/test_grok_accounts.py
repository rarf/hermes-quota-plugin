"""Offline inventory, alias dedupe, error isolation and cache-contract acceptance."""
import base64
import importlib
import json
import sys
import tempfile
import types
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from quota_providers import xai_oauth as x
from quota_providers.base import Deadline


def jwt(sub, exp=100, team='team', **extra):
    claims={'iss':'https://fixture.x.ai','sub':sub,'principal_type':'user','principal_id':sub,'team_id':team,'exp':exp,**extra}
    return 'fixture.'+base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip('=')+'.fixture'


def body(percent=1):
    cfg={'currentPeriod':{'type':'USAGE_PERIOD_TYPE_WEEKLY','end':'2026-11-11T20:06:04+00:00'}}
    if percent is not None:cfg['creditUsagePercent']=percent
    return BytesIO(json.dumps({'config':cfg}).encode())


class MultiAccount(unittest.TestCase):
    def test_aliases_collapse_freshest_but_keep_pool_priority_order(self):
        a,b=jwt('primary'),jwt('secondary')
        fresh=jwt('secondary',200)
        with patch.object(x,'_saved_rows',return_value=[{'access_token':a},{'access_token':b},{'access_token':fresh},{'access_token':fresh}]):
            creds=x._credentials()
        self.assertEqual(len(creds),2)
        self.assertEqual([c[1] for c in creds],[a,fresh])
        with patch.object(x,'_saved_rows',return_value=[{'access_token':b}]):
            self.assertEqual(x._credentials()[0][0],creds[1][0])

    def test_alias_email_survives_token_selection_but_mismatched_id_token_is_ignored(self):
        older = jwt("primary", 100)
        fresh = jwt("primary", 200)
        second = jwt("secondary", 100)
        rows = [
            {"access_token": fresh},
            {"access_token": older, "id_token": jwt("primary", email="saved@example.invalid")},
            {"access_token": second, "id_token": jwt("other", email="wrong@example.invalid")},
        ]
        with patch.object(x, "_saved_rows", return_value=rows):
            credentials = x._credentials()
        self.assertEqual([(token, email) for _, token, email in credentials],
                         [(fresh, "saved@example.invalid"), (second, "")])

    def test_opaque_tokens_and_distinct_teams_not_merged(self):
        tokens=['opaque-a','opaque-a','opaque-b',jwt('same',team='a'),jwt('same',team='b')]
        with patch.object(x,'_saved_rows',return_value=[{'access_token':t} for t in tokens]):
            self.assertEqual(len(x._credentials()),4)

    def test_malformed_identity_hints_do_not_raise_or_leak(self):
        with patch.object(x,'_saved_rows',return_value=[{'access_token':jwt('x',team={'odd':[]})}]):
            self.assertEqual(len(x._credentials()),1)

    def test_local_and_root_pool_plus_singleton_read_without_writes(self):
        with tempfile.TemporaryDirectory() as td:
            local,root=Path(td)/'local',Path(td)/'root';local.mkdir();root.mkdir()
            for p,data in [(local,{'credential_pool':{'xai-oauth':[{'priority':5,'access_token':'local'}]}}),(root,{'credential_pool':{'xai-oauth':[{'priority':1,'access_token':'second'},{'priority':0,'access_token':'first'}]},'providers':{'xai-oauth':{'tokens':{'access_token':'singleton'}}}})]:
                (p/'auth.json').write_text(json.dumps(data))
            constants=types.ModuleType('hermes_constants');constants.get_hermes_home=lambda:local;constants.get_default_hermes_root=lambda:root
            before={p:p.read_bytes() for p in Path(td).rglob('*') if p.is_file()}
            with patch.dict(sys.modules,{'hermes_constants':constants}):
                self.assertEqual([r['access_token'] for r in x._saved_rows()],['local','first','second','singleton'])
            self.assertEqual(before,{p:p.read_bytes() for p in Path(td).rglob('*') if p.is_file()})

    def test_corrupt_snapshot_no_backup_and_no_browser_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            p=Path(td);(p/'auth.json').write_text('{bad')
            constants=types.ModuleType('hermes_constants');constants.get_hermes_home=lambda:p;constants.get_default_hermes_root=lambda:p
            with patch.dict(sys.modules,{'hermes_constants':constants}),patch.object(x,'urlopen_no_redirect',side_effect=AssertionError('network forbidden')):
                self.assertEqual(x.fetch_xai_oauth_quota().unavailable_reason,'auth-read-error')
            self.assertEqual([f.name for f in p.iterdir()],['auth.json'])

    def collect(self,fail_first=False):
        tokens=[jwt('primary'),jwt('secondary')]
        def http(req,**kw):
            if req.get_header('Authorization')=='Bearer '+tokens[0]:
                if fail_first:raise OSError('sensitive-body')
                return body(1)
            return body(None)
        with patch.object(x,'_saved_rows',return_value=[{'access_token':t} for t in tokens]),patch.object(x,'urlopen_no_redirect',side_effect=http) as http_mock:
            result=x.fetch_xai_oauth_quota()
        self.assertEqual(http_mock.call_count,2)
        return result

    def test_main_percent_secondary_unknown_no_aggregation(self):
        result=self.collect()
        self.assertEqual(result.windows[0].used_percent,1)
        self.assertIsNone(result.accounts[0].windows[0].used_percent)
        self.assertNotIn('fixture.',repr(result))

    def test_primary_failure_preserves_secondary_cache_row(self):
        result=self.collect(True)
        self.assertEqual(result.unavailable_reason,'fetch-error:OSError')
        self.assertIsNone(result.accounts[0].unavailable_reason)
        constants=types.ModuleType('hermes_constants');constants.get_hermes_home=lambda:Path('/fixture-unused')
        pkg=types.ModuleType('quota_multitest');pkg.__path__=[str(ROOT)]
        with patch.dict(sys.modules,{'hermes_constants':constants,'quota_multitest':pkg,'quota_multitest.quota_providers':sys.modules['quota_providers'],'quota_multitest.quota_providers.base':sys.modules['quota_providers.base']}):
            cache=importlib.import_module('quota_multitest.quota_cache')
            rows=cache._expand_accounts('grok',cache._result_to_record(result))
        self.assertEqual(len(rows),2)
        self.assertEqual(rows['grok']['unavailable_reason'],'fetch-error:OSError')
        self.assertEqual(rows['grok']['account_id'], result.account_id)
        self.assertEqual(rows['grok']['account_label'], 'Account 1')
        secondary=next(v for k,v in rows.items() if k!='grok')
        self.assertIsNone(secondary['unavailable_reason'])
        self.assertTrue(secondary['windows'])

    def test_expired_deadline_never_starts_http(self):
        with patch.object(x,'urlopen_no_redirect',side_effect=AssertionError('network forbidden')):
            self.assertEqual(x._fetch_token('fixture',Deadline(0)).unavailable_reason,'timeout')


if __name__=='__main__':unittest.main()
