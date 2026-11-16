"""Native audit chain integrity, refusal of sensitive values, run budgets and delivery caps."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.native_audit import (AUDIT_NAME,DELIVERY_CAP_DEFAULTS,GENESIS,HEAD_NAME,MAX_RECORD_BYTES,MAX_STRING_CHARS,REASONS,
    NativeAudit,NativeAuditError,NativeBudget,budget_limits,delivery_caps,text_digest)

class Clock:
    def __init__(self,now=1_800_000_000.0):self.now=now
    def __call__(self):return self.now

def run_record(index=0,**extra):
    return {'event':'native_run','question_sha256':text_digest(f'question {index}'),'conversation_sha256':text_digest('conversation'),
            'sender_id':'sender-a','provider':'codex','isolation':'a3','args':['exec','--json'],'tools':{'shell':2,'edit':1},
            'deliveries':[{'kind':'git_push','target':'feature/x','sha':'a'*40,'refused':None}],'integrity':'ok','return_code':0,
            'duration_seconds':12.5,'index':index,**extra}

class AuditCase(unittest.TestCase):
    def setUp(self):
        self.temporary=tempfile.TemporaryDirectory();self.addCleanup(self.temporary.cleanup)
        self.root=Path(self.temporary.name)/'private';self.clock=Clock()
        self.audit=NativeAudit(self.root,clock=self.clock)
    def fill(self,count,audit=None,**extra):
        return [(audit or self.audit).append(run_record(index,**extra)) for index in range(count)]
    def lines(self,path=None):return (path or self.root/AUDIT_NAME).read_bytes().splitlines(keepends=True)
    def write_lines(self,lines,path=None):(path or self.root/AUDIT_NAME).write_bytes(b''.join(lines))

class NativeAuditChainTests(AuditCase):
    def test_chain_links_and_verifies(self):
        entries=self.fill(5)
        self.assertEqual([entry['seq'] for entry in entries],[1,2,3,4,5])
        self.assertEqual(entries[0]['prev_sha256'],GENESIS)
        for previous,current in zip(entries,entries[1:]):self.assertEqual(current['prev_sha256'],previous['sha256'])
        body={key:value for key,value in entries[2].items() if key!='sha256'}
        self.assertEqual(entries[2]['sha256'],hashlib.sha256(json.dumps(body,sort_keys=True,separators=(',',':')).encode()).hexdigest())
        self.assertEqual(entries[0]['at'],self.clock.now)
        self.assertEqual(self.audit.verify(),{'ok':True,'records':5,'first_bad':None})
        head=json.loads((self.root/HEAD_NAME).read_text())
        self.assertEqual((head['seq'],head['sha256']),(5,entries[-1]['sha256']))
    def test_empty_log_verifies(self):
        self.assertEqual(self.audit.verify(),{'ok':True,'records':0,'first_bad':None})
    def test_durable_across_instances(self):
        self.fill(3)
        again=NativeAudit(self.root,clock=self.clock)
        self.assertEqual(again.append(run_record(9))['seq'],4)
        self.assertEqual(again.verify(),{'ok':True,'records':4,'first_bad':None})
    def test_edited_byte_is_detected(self):
        self.fill(5);lines=self.lines()
        lines[2]=lines[2].replace(b'"return_code":0',b'"return_code":1')
        self.write_lines(lines)
        self.assertEqual(self.audit.verify(),{'ok':False,'records':2,'first_bad':3})
    def test_append_refuses_after_tail_damage(self):
        self.fill(3);lines=self.lines();lines[-1]=lines[-1].replace(b'"provider":"codex"',b'"provider":"claude"');self.write_lines(lines)
        with self.assertRaises(NativeAuditError):self.audit.append(run_record())
        self.assertEqual(len(self.lines()),3)
    def test_whitespace_only_edit_is_detected(self):
        self.fill(3);lines=self.lines();lines[1]=lines[1].replace(b'{',b'{ ',1);self.write_lines(lines)
        self.assertEqual(self.audit.verify()['first_bad'],2)
    def test_deleted_line_is_detected(self):
        self.fill(5);lines=self.lines();del lines[2];self.write_lines(lines)
        self.assertEqual(self.audit.verify(),{'ok':False,'records':2,'first_bad':3})
    def test_swapped_lines_are_detected(self):
        self.fill(5);lines=self.lines();lines[1],lines[2]=lines[2],lines[1];self.write_lines(lines)
        self.assertEqual(self.audit.verify(),{'ok':False,'records':1,'first_bad':2})
    def test_truncation_in_the_middle_is_detected(self):
        self.fill(5);raw=(self.root/AUDIT_NAME).read_bytes();lines=self.lines()
        cut=sum(len(line) for line in lines[:2])+len(lines[2])//2
        (self.root/AUDIT_NAME).write_bytes(raw[:cut])
        self.assertEqual(self.audit.verify(),{'ok':False,'records':2,'first_bad':3})
        with self.assertRaises(NativeAuditError):self.audit.append(run_record())
    def test_tail_truncation_at_record_boundary_is_detected_through_head(self):
        self.fill(5);self.write_lines(self.lines()[:3])
        self.assertEqual(self.audit.verify(),{'ok':False,'records':3,'first_bad':4})
        with self.assertRaises(NativeAuditError):self.audit.append(run_record())
    def test_recomputed_suffix_without_head_is_detected(self):
        self.fill(3);lines=self.lines();last=json.loads(lines[-1]);last['return_code']=7
        last['sha256']=hashlib.sha256(json.dumps({k:v for k,v in last.items() if k!='sha256'},sort_keys=True,separators=(',',':')).encode()).hexdigest()
        lines[-1]=(json.dumps(last,sort_keys=True,separators=(',',':'))+'\n').encode();self.write_lines(lines)
        self.assertEqual(self.audit.verify(),{'ok':False,'records':2,'first_bad':3})
    def test_head_trailing_by_one_crash_is_tolerated(self):
        self.fill(3);head=json.loads((self.root/HEAD_NAME).read_text());self.audit.append(run_record(3))
        (self.root/HEAD_NAME).write_text(json.dumps(head))
        self.assertTrue(self.audit.verify()['ok'])
        self.assertEqual(self.audit.append(run_record(4))['seq'],5)
        self.assertEqual(self.audit.verify(),{'ok':True,'records':5,'first_bad':None})
    def test_damaged_head_holds_work(self):
        self.fill(2);(self.root/HEAD_NAME).write_text('{}')
        self.assertFalse(self.audit.verify()['ok'])
        with self.assertRaises(NativeAuditError):self.audit.append(run_record())
    def test_file_is_append_only_and_lines_are_canonical(self):
        self.fill(2);first=self.lines()[0];self.fill(2)
        self.assertEqual(self.lines()[0],first)
        for line in self.lines():self.assertEqual(json.dumps(json.loads(line),sort_keys=True,separators=(',',':')).encode()+b'\n',line)

class NativeAuditRotationTests(AuditCase):
    def setUp(self):
        super().setUp();self.audit=NativeAudit(self.root,clock=self.clock,max_bytes=MAX_RECORD_BYTES,backups=2)
    def test_chain_survives_rotation_and_dropping_oldest(self):
        entries=self.fill(150,note='n'*400)
        self.assertTrue((self.root/'native-audit.1.jsonl').exists());self.assertTrue((self.root/'native-audit.2.jsonl').exists())
        self.assertFalse((self.root/'native-audit.3.jsonl').exists())
        result=self.audit.verify()
        self.assertTrue(result['ok'],result);self.assertLess(result['records'],150)
        head=json.loads((self.root/HEAD_NAME).read_text())
        self.assertGreater(head['anchor_seq'],0);self.assertEqual(head['seq'],entries[-1]['seq'])
        first=json.loads(self.lines(self.root/'native-audit.2.jsonl')[0])
        self.assertEqual((first['seq'],first['prev_sha256']),(head['anchor_seq']+1,head['anchor_sha256']))
        total=sum(path.stat().st_size for path in self.root.glob('native-audit*.jsonl'))
        self.assertLessEqual(total,3*MAX_RECORD_BYTES)
    def test_deleted_backup_segment_is_detected(self):
        self.fill(150,note='n'*400)
        for name in ('native-audit.2.jsonl','native-audit.1.jsonl'):
            with self.subTest(name=name):
                path=self.root/name;saved=path.read_bytes();path.unlink()
                self.assertFalse(self.audit.verify()['ok'])
                path.write_bytes(saved);self.assertTrue(self.audit.verify()['ok'])
    def test_edit_inside_backup_segment_is_detected(self):
        self.fill(100,note='n'*400);path=self.root/'native-audit.1.jsonl'
        lines=self.lines(path);seq=json.loads(lines[3])['seq'];lines[3]=lines[3].replace(b'"integrity":"ok"',b'"integrity":"no"')
        self.write_lines(lines,path)
        self.assertEqual(self.audit.verify()['first_bad'],seq)

class NativeAuditRefusalTests(AuditCase):
    def test_sensitive_values_are_refused(self):
        token='sk-'+'Q'*24
        key_block='-----BEGIN '+'PRIVATE KEY-----\nabc'
        bearer='Bearer '+'Z'*24
        for record in ({'args':[token]},{'note':key_block},{'deliveries':[{'refused':bearer}]},{'api_key':'plainvalue'},
                       {'nested':{'config':'password='+'hunter2'}}):
            with self.subTest(record=sorted(record)):
                with self.assertRaises(NativeAuditError) as caught:self.audit.append(record)
                self.assertNotIn('Q'*24,str(caught.exception));self.assertNotIn('hunter2',str(caught.exception))
        self.assertFalse((self.root/AUDIT_NAME).exists())
    def test_raw_text_reserved_and_malformed_fields_are_refused(self):
        for record in ({'question':'what is up'},{'deliveries':[{'body':'hello'}]},{'seq':4},{'sha256':GENESIS},{'Bad Key':1},
                       {'value':float('nan')},{'value':object()},{'a':{'b':{'c':{'d':{'e':{'f':1}}}}}},{'items':list(range(65))},
                       {'text_surrogate':'\ud800'},[1]):
            with self.subTest(record=repr(record)[:40]):
                with self.assertRaises(NativeAuditError):self.audit.append(record)
    def test_strings_are_capped(self):
        entry=self.audit.append({'note':'x'*5000,'deliveries':[{'target':'y'*900}]})
        self.assertEqual(len(entry['note']),MAX_STRING_CHARS);self.assertEqual(len(entry['deliveries'][0]['target']),MAX_STRING_CHARS)
        self.assertTrue(self.audit.verify()['ok'])
    def test_oversize_record_is_refused(self):
        with self.assertRaises(NativeAuditError):self.audit.append({f'field_{index}':'v'*MAX_STRING_CHARS for index in range(40)})
    def test_relative_directory_is_refused(self):
        with self.assertRaises(NativeAuditError):NativeAudit('relative/private')
    def test_digest_helper(self):
        self.assertEqual(text_digest('hello'),hashlib.sha256(b'hello').hexdigest())
        with self.assertRaises(NativeAuditError):text_digest(None)

WORKER='''
import sys
sys.path.insert(0,sys.argv[1])
from teams_assistant.native_audit import NativeAudit
audit=NativeAudit(sys.argv[2])
for index in range(int(sys.argv[3])):audit.append({'event':'native_run','worker':sys.argv[4],'index':index})
'''

class NativeAuditConcurrencyTests(AuditCase):
    def test_two_processes_appending_keep_a_valid_chain(self):
        processes=[subprocess.Popen([sys.executable,'-c',WORKER,str(ROOT/'scripts'),str(self.root),'40',name]) for name in ('a','b')]
        for process in processes:self.assertEqual(process.wait(timeout=120),0)
        self.assertEqual(self.audit.verify(),{'ok':True,'records':80,'first_bad':None})
        records=[json.loads(line) for line in self.lines()]
        self.assertEqual([record['seq'] for record in records],list(range(1,81)))
        self.assertEqual({record['worker'] for record in records},{'a','b'})

class NativeBudgetTests(unittest.TestCase):
    def setUp(self):
        self.temporary=tempfile.TemporaryDirectory();self.addCleanup(self.temporary.cleanup)
        self.root=Path(self.temporary.name)/'private';self.root.mkdir();self.clock=Clock()
        # The window mechanics are exercised with small explicit limits; the shipped defaults are asserted separately.
        self.preferences={'owner_id':'owner-1','native_runs_per_sender_hour':3,'native_runs_per_sender_day':10,'native_runs_per_day':30}
    def budget(self,**preferences):return NativeBudget(self.root,{**self.preferences,**preferences},self.clock)
    def attempt(self,budget,sender):
        result=budget.reserve(sender)
        if result['allowed']:self.assertTrue(budget.release(result['token']))
        return result
    def test_per_sender_hourly_window(self):
        budget=self.budget()
        for _ in range(3):self.assertTrue(self.attempt(budget,'sender-a')['allowed']);self.clock.now+=60
        refused=budget.reserve('sender-a')
        self.assertEqual((refused['allowed'],refused['reason'],refused['token']),(False,REASONS['sender_hour'],None))
        self.assertEqual(refused['retry_after'],3600-180)
        self.assertTrue(self.attempt(budget,'sender-b')['allowed'])
        self.clock.now+=refused['retry_after']+1
        self.assertTrue(self.attempt(budget,'sender-a')['allowed'])
    def test_per_sender_daily_window(self):
        budget=self.budget()
        for _ in range(10):self.assertTrue(self.attempt(budget,'sender-a')['allowed']);self.clock.now+=3601
        refused=budget.reserve('sender-a')
        self.assertEqual(refused['reason'],REASONS['sender_day'])
        self.assertEqual(refused['retry_after'],86400-10*3601)
        self.clock.now+=refused['retry_after']+1
        self.assertTrue(self.attempt(budget,'sender-a')['allowed'])
    def test_global_daily_window(self):
        budget=self.budget()
        for index in range(30):self.assertTrue(self.attempt(budget,f'sender-{index}')['allowed'])
        refused=budget.reserve('sender-new')
        self.assertEqual((refused['allowed'],refused['reason']),(False,REASONS['global_day']))
        self.assertEqual(budget.reserve('owner-1')['reason'],REASONS['global_day'])
    def test_queue_depth_and_release(self):
        budget=self.budget()
        tokens=[budget.reserve(f'sender-{index}')['token'] for index in range(5)]
        refused=budget.reserve('sender-6')
        self.assertEqual((refused['allowed'],refused['reason'],refused['retry_after']),(False,REASONS['queue'],60))
        self.assertTrue(budget.release(tokens[0]));self.assertFalse(budget.release(tokens[0]))
        self.assertTrue(budget.reserve('sender-6')['allowed'])
    def test_abandoned_reservation_stops_occupying_queue(self):
        budget=self.budget(native_queue_depth=1)
        self.assertTrue(budget.reserve('sender-a')['allowed'])
        self.assertEqual(budget.reserve('sender-b')['reason'],REASONS['queue'])
        self.clock.now+=1801
        self.assertTrue(budget.reserve('sender-b')['allowed'])
    def test_owner_is_exempt_from_sender_limits_but_counts_globally(self):
        budget=self.budget(native_runs_per_day=15)
        for _ in range(12):self.assertTrue(self.attempt(budget,'owner-1')['allowed'])
        for index in range(3):self.assertTrue(self.attempt(budget,'sender-a')['allowed'])
        self.assertEqual(budget.reserve('sender-b')['reason'],REASONS['global_day'])
        self.assertEqual(budget.reserve('owner-1')['reason'],REASONS['global_day'])
    def test_owner_runs_do_not_consume_a_coworker_quota(self):
        budget=NativeBudget(self.root,{'native_runs_per_sender_hour':3},self.clock)
        for _ in range(3):self.assertTrue(self.attempt(budget,'owner-1')['allowed'])
        self.assertEqual(budget.reserve('owner-1')['reason'],REASONS['sender_hour'])
    def test_durable_across_instances(self):
        first=self.budget()
        for _ in range(3):self.attempt(first,'sender-a')
        second=NativeBudget(self.root/'native-budget.sqlite3',self.preferences,self.clock)
        self.assertEqual(second.reserve('sender-a')['reason'],REASONS['sender_hour'])
        self.assertEqual(self.root.joinpath('native-budget.sqlite3').read_bytes()[:16],b'SQLite format 3\x00')
        self.assertNotIn(b'sender-a',b''.join(path.read_bytes() for path in self.root.glob('native-budget.sqlite3*')))
    def test_zero_limit_disables_coworker_runs(self):
        budget=self.budget(native_runs_per_sender_hour=0)
        refused=budget.reserve('sender-a')
        self.assertEqual((refused['allowed'],refused['reason'],refused['retry_after']),(False,REASONS['sender_hour'],3600))
        self.assertTrue(self.attempt(budget,'owner-1')['allowed'])
    def test_invalid_sender_and_tokens(self):
        budget=self.budget()
        for sender in ('',None,'x'*513,'bad\nsender'):
            self.assertEqual(budget.reserve(sender),{'allowed':False,'reason':REASONS['sender'],'retry_after':0,'token':None})
        for token in (None,'abc','0'*32):self.assertFalse(budget.release(token))
    def test_limits_clamp_and_ignore_invalid(self):
        self.assertEqual(budget_limits({}),{'native_runs_per_sender_hour':20,'native_runs_per_sender_day':100,'native_runs_per_day':300,'native_queue_depth':5})
        self.assertEqual(budget_limits({'native_runs_per_sender_hour':True,'native_runs_per_sender_day':-1,'native_runs_per_day':10**6,
                                        'native_queue_depth':'9'}),
                         {'native_runs_per_sender_hour':20,'native_runs_per_sender_day':100,'native_runs_per_day':500,'native_queue_depth':5})
        self.assertEqual(budget_limits(None)['native_runs_per_day'],300)

class DeliveryCapTests(unittest.TestCase):
    def test_defaults(self):
        self.assertEqual(delivery_caps({}),{'git_push':1,'pr_create':1,'pr_merge':1,'jira_comment':3,'jenkins_build':2})
        self.assertEqual(delivery_caps(None),DELIVERY_CAP_DEFAULTS)
    def test_overrides_within_hard_maxima(self):
        caps=delivery_caps({'native_delivery_caps':{'jira_comment':5,'pr_merge':4,'jenkins_build':0,'git_push':99,'pr_create':False,'unknown':7}})
        self.assertEqual(caps,{'git_push':3,'pr_create':1,'pr_merge':1,'jira_comment':5,'jenkins_build':0})
        self.assertEqual(delivery_caps({'native_delivery_caps':['git_push']}),DELIVERY_CAP_DEFAULTS)

if __name__=='__main__':unittest.main()
