"""Code-only whole-statement redaction retains unrelated source investigation."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.source_code import sanitize_work_code
from teams_assistant.privacy import contains_sensitive_material


class WorkCodeTests(unittest.TestCase):
    def test_python_runtime_credentials_mask_complete_statements_keep_recovery_and_line_count(self):
        text='token = request.headers.get("Authorization")\npassword = (\n    request.get_password()\n)\n\ndef recover():\n    return "DURABLE_WORK_LOGIC_CANARY"\n'
        clean=sanitize_work_code(text,'.py')
        self.assertNotIn('request.',clean)
        self.assertIn('DURABLE_WORK_LOGIC_CANARY',clean)
        self.assertEqual(len(clean.splitlines()),len(text.splitlines()))
        self.assertEqual(clean.splitlines()[5:],["def recover():",'    return "DURABLE_WORK_LOGIC_CANARY"'])
        self.assertFalse(contains_sensitive_material(clean))

    def test_python_actual_literals_nested_dict_and_encoded_json_are_fully_masked(self):
        statements=('password = "SYNTHETIC_SECRET_LITERAL"',
                    'settings = {"nested": {"apiKey": (\n    "SYNTHETIC_SECRET_LITERAL"\n)}}',
                    'blob = \'{"nested":{"clientSecret":"SYNTHETIC_SECRET_LITERAL"}}\'',
                    'self.accessToken = """\nSYNTHETIC_SECRET_LITERAL\nSECOND_SECRET_FRAGMENT\n"""',
                    'settings["refreshToken"] = "SYNTHETIC_SECRET_LITERAL"')
        for statement in statements:
            text=statement+'\n\ndef recover():\n    return "SAFE_RECOVERY_CANARY"\n'
            clean=sanitize_work_code(text,'.py')
            self.assertNotIn('SYNTHETIC_SECRET_LITERAL',clean)
            self.assertNotIn('SECOND_SECRET_FRAGMENT',clean)
            self.assertIn('SAFE_RECOVERY_CANARY',clean)
            self.assertEqual(len(clean.splitlines()),len(text.splitlines()))
            self.assertFalse(contains_sensitive_material(clean))

    def test_complete_java_and_js_runtime_statements_preserve_unrelated_logic(self):
        for suffix,assignment in (('.java','String token = request.getHeader("Authorization");'),
                                  ('.js','const accessToken = request.headers.get("Authorization");'),
                                  ('.ts','this.apiKey = lookupCredential();')):
            text=assignment+'\nfunction recover() { return "SAFE_RECOVERY_CANARY"; }\n'
            clean=sanitize_work_code(text,suffix)
            self.assertNotIn(assignment,clean)
            self.assertIn('SAFE_RECOVERY_CANARY',clean)
            self.assertEqual(len(clean.splitlines()),2)
            self.assertFalse(contains_sensitive_material(clean))

    def test_ambiguous_or_malformed_source_and_all_configuration_formats_keep_strict_guard(self):
        malformed='password = (\n    "SYNTHETIC_SECRET_LITERAL"\n'
        self.assertEqual(sanitize_work_code(malformed,'.py'),malformed)
        multiline='const token = `\nSYNTHETIC_SECRET_LITERAL\n`;\n'
        self.assertEqual(sanitize_work_code(multiline,'.js'),multiline)
        for suffix,text in (('.json','{"password":"SYNTHETIC_SECRET_LITERAL"}'),
                            ('.yaml','password: |\n  SYNTHETIC_SECRET_LITERAL\n'),
                            ('.xml','<password>SYNTHETIC_SECRET_LITERAL</password>'),
                            ('.properties','password=SYNTHETIC_SECRET_LITERAL'),
                            ('.toml','password="SYNTHETIC_SECRET_LITERAL"')):
            self.assertEqual(sanitize_work_code(text,suffix),text)
            self.assertTrue(contains_sensitive_material(text))

    def test_crlf_and_unterminated_last_line_positions_survive_masking(self):
        text='sessionToken = lookup();\r\nrecover();'
        clean=sanitize_work_code(text,'.js')
        self.assertEqual(clean,'// [Work source statement withheld]\r\nrecover();')

    def test_java_js_multiline_literals_and_comments_never_receive_partial_masking(self):
        for suffix in ('.js','.java'):
            text='const blob = `\npassword = "FIRST_SECRET_FRAGMENT";\nSECOND_SECRET_FRAGMENT\n`;\n'
            self.assertEqual(sanitize_work_code(text,suffix),text)
            self.assertTrue(contains_sensitive_material(text))
            comment='/*\npassword = "FIRST_SECRET_FRAGMENT";\nSECOND_SECRET_FRAGMENT\n*/\n'
            self.assertEqual(sanitize_work_code(comment,suffix),comment)
            self.assertTrue(contains_sensitive_material(comment))

    def test_ordinary_tokenization_budget_and_password_policy_logic_remain_visible(self):
        text='tokenizer = make_tokenizer()\ntokenCount = 24\ntokenBudget = 100\npasswordPolicy = "strict"\nsettings = {"tokenBudget": 100, "passwordPolicy": "strict"}\n'
        self.assertEqual(sanitize_work_code(text,'.py'),text)
        javascript='const tokenizer = makeTokenizer();\nconst tokenCount = 24;\nconst tokenBudget = 100;\nconst passwordPolicy = "strict";\n'
        self.assertEqual(sanitize_work_code(javascript,'.js'),javascript)

    def test_python_credential_parameters_and_call_keywords_mask_enclosing_statements(self):
        text='def auth(token: str, password="SYNTHETIC_SECRET_LITERAL"):\n    return verify(token, password)\n\nclient = Client(api_key=env.get("KEY"))\n\ndef recover():\n    return "SAFE_RECOVERY_CANARY"\n'
        clean=sanitize_work_code(text,'.py')
        self.assertNotIn('SYNTHETIC_SECRET_LITERAL',clean)
        self.assertNotIn('def auth',clean)
        self.assertNotIn('Client(',clean)
        self.assertIn('SAFE_RECOVERY_CANARY',clean)
        self.assertEqual(len(clean.splitlines()),len(text.splitlines()))
        self.assertFalse(contains_sensitive_material(clean))


if __name__=='__main__':unittest.main()
