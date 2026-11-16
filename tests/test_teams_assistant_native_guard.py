"""Native guard golden vectors plus property-style edge cases for protected delivery."""
import copy
import hashlib
import itertools
import json
from pathlib import Path
import random
import re
import sys
import unittest
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.native_guard import (PROTECTED_FLOOR,GuardRefusal,attribution,commit_deletion_findings,destructive_command,
    is_protected_branch,normalize_branch,parse_push_refspec,protected_patterns,validate_delivery)

CONTRACT=ROOT/'apps/teams-assistant/native-guard.contract.json'
CONTRACT_SHA256='fc5bdea520d1655be39114b7ef20f393c51f1afb6568fc39b3435a0590f7e2b9'

def expand(value):
    if isinstance(value,str):
        return re.sub(r'<<(\d+) (.)>>',lambda match:match[2]*int(match[1]),value)
    if isinstance(value,list):return [expand(item) for item in value]
    if isinstance(value,dict):return {key:expand(item) for key,item in value.items()}
    return value

class NativeGuardContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        raw=CONTRACT.read_bytes()
        cls.digest=hashlib.sha256(raw).hexdigest();cls.v=expand(json.loads(raw))
    def check(self,item,call):
        if 'refusal' in item:
            with self.assertRaises(GuardRefusal) as caught:call()
            self.assertEqual(caught.exception.reason,item['refusal']);self.assertEqual(str(caught.exception),item['refusal'])
        else:self.assertEqual(call(),item['expected'])
    def test_contract_is_pinned(self):
        self.assertEqual(self.digest,CONTRACT_SHA256)
        self.assertEqual(self.v['version'],4)
    def test_protected_patterns_vectors(self):
        for item in self.v['protected_patterns']:
            with self.subTest(item=item):self.check(item,lambda:list(protected_patterns(item['preferences'])))
    def test_normalize_branch_vectors(self):
        for item in self.v['normalize_branch']:
            with self.subTest(item=item):self.check(item,lambda:normalize_branch(item['name']))
    def test_is_protected_branch_vectors(self):
        for item in self.v['is_protected_branch']:
            with self.subTest(item=item):self.assertIs(is_protected_branch(item['name'],tuple(item['patterns'])),item['expected'])
    def test_parse_push_refspec_vectors(self):
        for item in self.v['parse_push_refspec']:
            with self.subTest(item=item):self.check(item,lambda:parse_push_refspec(item['spec']))
    def test_push_targets_block_protected_and_allow_feature_branches(self):
        targets=self.v['push_targets'];patterns=protected_patterns(targets['preferences'])
        def blocked(spec):
            try:return is_protected_branch(parse_push_refspec(spec)['dst'],patterns)
            except GuardRefusal:return True
        for spec in targets['blocked']:
            with self.subTest(spec=spec):self.assertTrue(blocked(spec))
        for spec in targets['allowed']:
            with self.subTest(spec=spec):self.assertFalse(blocked(spec))
    def test_commit_deletion_findings_vectors(self):
        for item in self.v['commit_deletion_findings']:
            with self.subTest(name=item['name']):
                self.check(item,lambda:commit_deletion_findings(item['name_status'],item['numstat'],shrink_ratio=item.get('shrink_ratio',0.9)))
    def test_destructive_command_vectors(self):
        for item in self.v['destructive_command']['flagged']:
            with self.subTest(command=item['command']):self.assertEqual(destructive_command(item['command']),item['signal'])
        for command in self.v['destructive_command']['passed']:
            with self.subTest(command=command):self.assertIsNone(destructive_command(command))
    def test_validate_delivery_vectors(self):
        for item in self.v['validate_delivery']:
            with self.subTest(name=item['name']):
                request=copy.deepcopy(item['request'])
                self.check(item,lambda:validate_delivery(request,item['preferences']))
                self.assertEqual(request,item['request'])
    def test_attribution_vectors(self):
        for item in self.v['attribution']:
            with self.subTest(item=item):self.check(item,lambda:attribution(item['sender_name'],item['message_url']))
    def test_every_public_function_has_vectors(self):
        for key in ('protected_patterns','normalize_branch','is_protected_branch','parse_push_refspec','push_targets',
                    'commit_deletion_findings','destructive_command','validate_delivery','attribution'):
            self.assertTrue(self.v[key],key)
        kinds={item['request'].get('kind') for item in self.v['validate_delivery'] if isinstance(item['request'],dict) and 'expected' in item}
        self.assertEqual(kinds,{'git_push','pr_create','pr_merge','jira_comment','jenkins_build'})

class NativeGuardPropertyTests(unittest.TestCase):
    def test_refusal_is_value_error_with_fixed_reason(self):
        with self.assertRaises(ValueError) as caught:normalize_branch('a..b')
        self.assertIsInstance(caught.exception,GuardRefusal);self.assertEqual(caught.exception.reason,str(caught.exception))
    def test_every_casing_of_floor_is_protected_and_preferences_cannot_remove_floor(self):
        for name in PROTECTED_FLOOR:
            for casing in itertools.product(*((letter.lower(),letter.upper()) for letter in name)):
                spelled=''.join(casing)
                self.assertTrue(is_protected_branch(spelled));self.assertTrue(is_protected_branch('refs/heads/'+spelled))
        self.assertEqual(protected_patterns({'native_protected_branches':[]})[:2],PROTECTED_FLOOR)
        self.assertTrue(is_protected_branch('main',patterns=('release/*',)))
    def test_random_affixes_around_floor_are_not_protected(self):
        rng=random.Random(20261103);alphabet='abcxyz019-_./'
        for _ in range(500):
            name=rng.choice(PROTECTED_FLOOR);prefix=''.join(rng.choice(alphabet) for _ in range(rng.randint(0,3)))
            suffix=''.join(rng.choice(alphabet) for _ in range(rng.randint(0,3)))
            candidate=prefix+name+suffix
            try:protected=is_protected_branch(candidate)
            except GuardRefusal:continue
            self.assertEqual(protected,candidate.lower() in PROTECTED_FLOOR,candidate)
    def test_random_text_never_escapes_guard_refusal(self):
        rng=random.Random(42);alphabet='ab/:+-.*~^@{}[]\\ \t\nHEADrefsmaster'
        for _ in range(1500):
            text=''.join(rng.choice(alphabet) for _ in range(rng.randint(0,24)))
            for call in (normalize_branch,parse_push_refspec,is_protected_branch):
                try:call(text)
                except GuardRefusal:pass
            result=destructive_command(text);self.assertTrue(result is None or isinstance(result,str))
            try:commit_deletion_findings(text,text)
            except GuardRefusal:pass
    def test_force_and_delete_refspecs_always_refused(self):
        for branch in ('x','ENG-1-fix','feature/a'):
            for spec in ('+'+branch,'+HEAD:'+branch,':'+branch,'+'+branch+':'+branch):
                with self.subTest(spec=spec),self.assertRaises(GuardRefusal):parse_push_refspec(spec)
    def test_shrink_boundary_is_inclusive(self):
        found=commit_deletion_findings('M\tf\n','0\t9\t100\t10\tf\n')
        self.assertEqual(found,[{'path':'f','kind':'shrunk','before_bytes':100,'after_bytes':10}])
        self.assertEqual(commit_deletion_findings('M\tf\n','0\t9\t100\t11\tf\n'),[])
        with self.assertRaises(GuardRefusal):commit_deletion_findings('','',shrink_ratio=True)
        with self.assertRaises(GuardRefusal):commit_deletion_findings('',None)
    def test_oversize_inputs_fail_closed(self):
        self.assertEqual(destructive_command('x'*100_001),'oversize_command')
        with self.assertRaises(GuardRefusal):commit_deletion_findings('A\tx\n'*1_000_001,'')
        with self.assertRaises(GuardRefusal):destructive_command(None)
    def test_structured_delivery_preferences_must_be_an_object(self):
        request = {'kind': 'jira_comment', 'issue_key': 'ENG-1', 'body': 'x'}
        for preferences in (['jira_comment'], 'jira_comment', {'jira_comment'}, 1):
            with self.subTest(preferences=preferences), self.assertRaises(GuardRefusal):
                validate_delivery(request, preferences)
        self.assertEqual(validate_delivery(request, None)['issue_key'], 'ENG-1')
    def test_validated_pushes_never_target_protected_branches(self):
        rng=random.Random(7);names=['master','Main','release/9','feature/master','ENG-9','release-candidate','refs/heads/MAIN']
        preferences={'native_protected_branches':['release/*']}
        for _ in range(200):
            branch=rng.choice(names)
            try:result=validate_delivery({'kind':'git_push','repository':'web-api','branch':branch,'base':'master'},preferences)
            except GuardRefusal:
                self.assertTrue(is_protected_branch(branch,protected_patterns(preferences)));continue
            self.assertFalse(is_protected_branch(result['branch'],protected_patterns(preferences)))
    def test_attribution_names_are_single_safe_lines(self):
        rng=random.Random(99);alphabet='Ab @*_`#[]()<>|\\\n\r\t​‮é!=:/'
        for _ in range(500):
            name=''.join(rng.choice(alphabet) for _ in range(rng.randint(0,200)))
            line=attribution(name,None)
            self.assertTrue(line.startswith('Requested by ') and line.endswith(' via Teams'),line)
            sender=line[len('Requested by '):-len(' via Teams')]
            self.assertLessEqual(len(sender),80);self.assertEqual(sender,sender.strip())
            self.assertFalse(re.search(r'[@*_`#\[\]()<>|\\\n\r\t​‮!=]',sender),sender)
    def test_attribution_url_is_kept_inside_parentheses(self):
        line=attribution('Bob','https://teams.microsoft.com/l/message/1?a=(b)&c=\'d\'')
        self.assertEqual(line.count('('),1);self.assertEqual(line.count(')'),1);self.assertTrue(line.endswith(')'))

if __name__=='__main__':unittest.main()
