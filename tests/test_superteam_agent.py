import tempfile, unittest
from pathlib import Path
from unittest import mock
import superteam_agent as s

class T(unittest.TestCase):
    def setUp(self):
        self.t=tempfile.TemporaryDirectory(); self.p=Path(self.t.name)/'state.json'
        self.patch=mock.patch.object(s,'STATE_FILE',self.p); self.patch.start()
        s.save_state({'apiKey':'sk','claimCode':'C','username':'zdx','submissionEvents':[],'processed':{},'drafts':{},'lastAction':None,'version':2})
    def tearDown(self): self.patch.stop(); self.t.cleanup()
    def listing(self): return {'id':'L1','title':'security audit','agentAccess':'AGENT_ONLY','type':'bounty','compensationType':'fixed'}
    def findings(self): return {'authorized':True,'scope_checked':True,'destructive':False,'evidence':[{'ok':1}]}
    def poc(self): return {'destructive':False,'steps':['reproduce safely']}
    def review(self): return {'decision':'submit','outcome':'SUPPORTED','scope_ok':True}
    def content(self): return {'link':'https://example.invalid/report','otherInfo':'report'}
    def test_auto_no_prompt(self):
        posts=[]
        def h(method,path,key=None,payload=None,retries=3):
            if method=='POST': posts.append(payload); return {'submissionId':'S1'}
            raise AssertionError(path)
        with mock.patch.object(s,'find_bounties',return_value=[self.listing()]), mock.patch.object(s,'http',side_effect=h), mock.patch('builtins.input',side_effect=AssertionError('prompted')):
            r=s.pipeline(True,stage_adapters=(lambda l:self.findings(),lambda l,f:self.poc(),lambda l,f,p:self.review(),lambda l,f,p,rv:self.content()))
        self.assertEqual(r['submitted'],1); self.assertEqual(len(posts),1)
    def test_destructive_poc_rejected(self):
        with self.assertRaises(s.ScopeError): s.validate_poc({'destructive':True,'steps':['x']})
    def test_scope_required(self):
        with self.assertRaises(s.ScopeError): s.validate_findings({'authorized':False,'scope_checked':True,'evidence':[1]})
    def test_review_gate(self):
        with self.assertRaises(s.ScopeError): s.validate_review({'decision':'submit','outcome':'INCONCLUSIVE','scope_ok':True})
    def test_duplicate(self):
        st=s.load_state(); st['processed']['L1']={'status':'submitted'}; s.save_state(st)
        with mock.patch.object(s,'find_bounties',return_value=[self.listing()]):
            r=s.pipeline(True,stage_adapters=(lambda l:self.findings(),lambda l,f:self.poc(),lambda l,f,p:self.review(),lambda l,f,p,rv:self.content()))
        self.assertEqual(r['skipped'],1)
    def test_project_telegram(self):
        l=self.listing(); l['type']='project'
        with self.assertRaises(s.SuperteamError): s.validate_submission(l,self.content())
    def test_variable_ask(self):
        l=self.listing(); l['compensationType']='variable'
        with self.assertRaises(s.SuperteamError): s.validate_submission(l,self.content())
    def test_rate(self):
        st=s.load_state(); st['submissionEvents']=[s.now()]*60; s.save_state(st)
        with self.assertRaises(s.RateLimitError): s.reserve_slot()
    def test_private_state(self): self.assertEqual(self.p.stat().st_mode & 0o777,0o600)

if __name__=='__main__': unittest.main()
