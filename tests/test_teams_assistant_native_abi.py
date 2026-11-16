"""Package-wide guard against immortal per-call ctypes types and ABI drift."""
import ast
import ctypes
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import win32_types as abi


def native_type_violations(source, owner=False):
    tree = ast.parse(source)
    aliases = {'ctypes'}
    roots = set()
    factories = set()
    caches = set()
    imported = set(abi.LAYOUTS)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            aliases.update(item.asname or item.name for item in node.names if item.name == 'ctypes')
        elif isinstance(node, ast.ImportFrom) and node.module == 'ctypes':
            roots.update(item.asname or item.name for item in node.names if item.name in ('Structure', 'Union'))
            factories.update(item.asname or item.name for item in node.names if item.name in ('WINFUNCTYPE', 'CFUNCTYPE'))
        elif isinstance(node, ast.ImportFrom) and (node.module or '').endswith('win32_types'):
            imported.update(item.asname or item.name for item in node.names if item.name in abi.LAYOUTS)

    def native(expr):
        return (isinstance(expr, ast.Name) and expr.id in roots | imported
                or isinstance(expr, ast.Attribute) and expr.attr in ('Structure', 'Union')
                and isinstance(expr.value, ast.Name) and expr.value.id in aliases)

    # Resolve aliases and derived ctypes layouts before checking nested scopes.
    for _ in range(4):
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and any(native(base) for base in node.bases):
                roots.add(node.name)
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    if not isinstance(target, ast.Name):
                        continue
                    value = node.value
                    if isinstance(value, ast.Name) and value.id in aliases:
                        aliases.add(target.id)
                    if native(value):
                        roots.add(target.id)
                    if (isinstance(value, ast.Attribute) and value.attr in ('WINFUNCTYPE', 'CFUNCTYPE')
                            or isinstance(value, ast.Name) and value.id in factories):
                        factories.add(target.id)
                    if (isinstance(value, ast.Attribute) and value.attr.endswith('_type_cache')
                            or isinstance(value, ast.Name) and value.id in caches):
                        caches.add(target.id)

    problems = []
    class Check(ast.NodeVisitor):
        depth = 0
        def visit_FunctionDef(self, node):
            self.depth += 1
            self.generic_visit(node)
            self.depth -= 1
        visit_AsyncFunctionDef = visit_FunctionDef
        def visit_ClassDef(self, node):
            if any(native(base) for base in node.bases) and (self.depth or not owner):
                problems.append('native layout outside module-scoped ABI owner: ' + node.name)
            self.generic_visit(node)
        def visit_Assign(self, node):
            for target in node.targets:
                if ((isinstance(target, ast.Attribute) and target.attr == '_fields_')
                        or isinstance(target, ast.Name) and target.id == '_fields_' and (self.depth or not owner)):
                    problems.append('native fields mutated outside declaration')
            self.generic_visit(node)
        def visit_AugAssign(self, node):
            target = node.target
            if ((isinstance(target, ast.Attribute) and target.attr == '_fields_')
                    or isinstance(target, ast.Name) and target.id == '_fields_' and (self.depth or not owner)):
                problems.append('native fields mutated outside declaration')
            self.generic_visit(node)
        def visit_Call(self, node):
            function = node.func
            if (isinstance(function, ast.Name) and function.id == 'type' and len(node.args) >= 2
                    and isinstance(node.args[1], (ast.Tuple, ast.List))
                    and any(native(base) for base in node.args[1].elts)):
                problems.append('dynamic native type construction')
            factory = (isinstance(function, ast.Name) and function.id in factories
                       or isinstance(function, ast.Attribute) and function.attr in ('WINFUNCTYPE', 'CFUNCTYPE')
                       and isinstance(function.value, ast.Name) and function.value.id in aliases)
            if factory and (self.depth or not owner):
                problems.append('native callback prototype outside ABI owner')
            if isinstance(function, ast.Attribute):
                value = function.value
                if (isinstance(value, ast.Attribute) and value.attr == '_fields_'
                        and function.attr in ('append', 'extend', 'clear', 'pop', 'remove', 'insert')):
                    problems.append('native fields mutated outside declaration')
                if (function.attr == '_reset_cache' or function.attr == 'clear'
                        and (isinstance(value, ast.Name) and value.id in caches
                             or isinstance(value, ast.Attribute) and value.attr.endswith('_type_cache'))):
                    problems.append('global ctypes cache clearing')
            self.generic_visit(node)
    Check().visit(tree)
    return problems


class NativeABIContractTests(unittest.TestCase):
    def test_complete_catalog_preserves_recorded_windows_binary_layouts(self):
        expected = json.loads((ROOT / 'apps/teams-assistant/native-abi.contract.json').read_text())
        actual = abi.layout_manifest()
        self.assertEqual(1, expected['version'])
        self.assertEqual(14, len(abi.LAYOUTS))
        self.assertEqual(set(expected['layouts']), set(actual['layouts']))
        self.assertEqual(expected['pointer_bytes'], actual['pointer_bytes'])
        for name in expected['layouts']:
            if name == 'TrayIconData' and actual['wchar_bytes'] != expected['wchar_bytes']:
                # Linux wchar is four bytes; the full Windows layout is checked
                # by the actual Windows native harness, not fabricated here.
                continue
            with self.subTest(layout=name):
                self.assertEqual(expected['layouts'][name], actual['layouts'][name])

    def test_schemas_are_shared_but_operation_instances_are_fresh(self):
        self.assertIs(abi.JOB_TYPES[0], abi.JobExtended)
        self.assertIs(abi.DATA_BLOB_POINTER._type_, abi.DataBlob)
        with self.assertRaises(TypeError):
            abi.LAYOUTS['temporary'] = abi.DataBlob
        for name, kind in abi.LAYOUTS.items():
            with self.subTest(layout=name):
                values = [kind() for _ in range(100)]
                self.assertEqual(100, len({ctypes.addressof(value) for value in values}))
        first, second = abi.DataBlob(), abi.DataBlob()
        first.size = 123
        self.assertEqual(0, second.size)
        callbacks = [abi.WindowProcedure(lambda *_args: 0) for _ in range(10)]
        self.assertEqual(10, len({ctypes.cast(value, ctypes.c_void_p).value for value in callbacks}))

    def test_catalog_never_owns_mutable_native_instances(self):
        for name, value in vars(abi).items():
            with self.subTest(name=name):
                self.assertNotIsInstance(value, (ctypes.Structure, ctypes.Union, ctypes.Array,
                                                ctypes._SimpleCData, ctypes._CFuncPtr))

    def test_all_runtime_bindings_follow_single_owner_rule(self):
        for path in sorted((ROOT / 'scripts/teams_assistant').glob('*.py')):
            with self.subTest(module=path.name):
                self.assertEqual([], native_type_violations(path.read_text(encoding='utf-8'), path.name == 'win32_types.py'))

    def test_guard_catches_aliases_factories_mutation_and_cache_workarounds(self):
        cases = [
            'import ctypes as c\ndef read():\n class Blob(c.Structure): pass',
            'from ctypes import Structure as Base\ndef read():\n class Blob(Base): pass',
            "from ctypes import Structure\ndef read():\n return type('Blob',(Structure,),{})",
            'from .win32_types import DataBlob as Base\ndef read():\n class Copy(Base): pass',
            'import ctypes as c\ndef read():\n return c.WINFUNCTYPE(c.c_int)',
            'from ctypes import CFUNCTYPE as Make\ndef read():\n return Make(int)',
            'from .win32_types import DataBlob\nDataBlob._fields_=[]',
            'from .win32_types import DataBlob\nDataBlob._fields_+=[]',
            'from .win32_types import DataBlob\nDataBlob._fields_.append(("field",int))',
            'import ctypes as c\nc._pointer_type_cache.clear()',
            'import ctypes as c\ncache=c._pointer_type_cache\ncache.clear()',
        ]
        for source in cases:
            with self.subTest(source=source):
                self.assertTrue(native_type_violations(source))
        self.assertEqual([], native_type_violations('import ctypes as c\ndef read(n):\n return (c.c_ubyte*n)()'))


if __name__ == '__main__':
    unittest.main()
