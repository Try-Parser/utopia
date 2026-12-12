"""Claude Desktop extension bundle (.mcpb) and the installer's refusal while the extension runs the assistant's Python."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import desktop_connector

spec = importlib.util.spec_from_file_location('package_teams_connector', ROOT / 'scripts/package_teams_desktop.py')
package = importlib.util.module_from_spec(spec)
spec.loader.exec_module(package)
INSTALLER = ROOT / 'apps/teams-assistant/installer'
REFUSAL = 'Quit Claude Desktop (or turn off the Utopia extension), then run this again.'


def function(text, name):
    """One top-level PowerShell function definition, verbatim."""
    return re.search(r'^function ' + re.escape(name) + r' \{.*?^\}$', text, re.S | re.M).group(0)


class BundleTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.output = Path(temp.name)

    def test_manifest_runs_the_installed_runtime_on_the_bundled_launcher(self):
        manifest = package.connector_manifest()
        self.assertEqual(manifest['manifest_version'], '0.3')
        self.assertEqual(manifest['server'], {'type': 'python', 'entry_point': 'server/launch.py', 'mcp_config': {
            'command': '${HOME}\\AppData\\Local\\Programs\\UtopiaTeamsAssistant\\runtime\\python.exe',
            'args': ['-I', '-B', '${__dirname}\\server\\launch.py']}})
        self.assertEqual(manifest['compatibility'], {'platforms': ['win32']})
        self.assertEqual([tool['name'] for tool in manifest['tools']], [desktop_connector.NAME])
        self.assertNotIn('runtimes', manifest)
        self.assertNotIn('LOCALAPPDATA', json.dumps(manifest))   # MCPB has no such variable.
        self.assertEqual(manifest['icon'], 'icon.png')

    def test_bundle_holds_exactly_manifest_launcher_and_icon_with_its_checksum(self):
        digest = package.write_connector(self.output)
        bundle = self.output / package.CONNECTOR_BUNDLE
        self.assertEqual(package.CONNECTOR_BUNDLE, 'Utopia-Teams-Claude-Connector.mcpb')
        self.assertEqual((self.output / (bundle.name + '.sha256')).read_text(encoding='ascii'),
                         hashlib.sha256(bundle.read_bytes()).hexdigest() + '  ' + bundle.name + '\n')
        self.assertEqual(digest, hashlib.sha256(bundle.read_bytes()).hexdigest())
        with zipfile.ZipFile(bundle) as archive:
            entries = archive.infolist()
            self.assertEqual(sorted(entry.filename for entry in entries), ['icon.png', 'manifest.json', 'server/launch.py'])
            for entry in entries:
                self.assertEqual(package.safe_name(entry.filename), entry.filename)
                self.assertEqual(entry.date_time, (2026, 1, 1, 0, 0, 0))
                self.assertTrue(stat.S_ISREG(entry.external_attr >> 16))
            self.assertEqual(json.loads(archive.read('manifest.json')), package.connector_manifest())
            self.assertEqual(archive.read('server/launch.py'), (ROOT / 'apps/teams-assistant/connector/launch.py').read_bytes())
            self.assertEqual(archive.read('icon.png'), (ROOT / 'apps/teams-assistant/assets/logo.png').read_bytes())
        package.write_connector(self.output)   # Fixed dates: the same inputs give the same bundle.
        self.assertEqual(hashlib.sha256(bundle.read_bytes()).hexdigest(), digest)

    def test_the_installed_app_carries_the_connector_and_the_readme_explains_it(self):
        self.assertIn('scripts/teams_assistant/desktop_connector.py', package.source_files())
        readme = (INSTALLER / 'README.txt').read_text(encoding='utf-8')
        self.assertIn('Utopia-Teams-Claude-Connector.mcpb', readme)
        self.assertIn('not used in any reply until', readme)


class InstallInUseTests(unittest.TestCase):
    def test_install_and_uninstall_refuse_while_a_program_runs_from_the_install_folder(self):
        install = (INSTALLER / 'Install.ps1').read_text(encoding='utf-8')
        check = function(install, 'Test-InstallInUse')
        self.assertIn("$prefix=$installRoot+'\\'", check)
        self.assertIn('$process.Path', check)
        running = function(install, 'Test-AssistantRunning')
        self.assertIn("if(Test-InstallInUse){throw '" + REFUSAL + "'}\n    return $false\n}", running)
        self.assertLess(install.index('(Test-AssistantRunning)'), install.index('Extract-VerifiedPayload\n    if'))
        uninstall = (INSTALLER / 'Uninstall.ps1').read_text(encoding='utf-8')
        stopped = function(uninstall, 'Assert-Stopped')
        self.assertIn("$path.StartsWith($installRoot+'\\'", stopped)
        self.assertIn("throw '" + REFUSAL + "'", stopped)
        self.assertLess(uninstall.index('Assert-Target;Assert-Stopped'), uninstall.index('Unregister-ScheduledTask'))

    @unittest.skipUnless(os.name == 'nt', 'Windows PowerShell and process paths are needed for the real check.')
    def test_a_real_process_under_the_install_folder_is_detected(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        install_root = base / 'Programs' / 'UtopiaTeamsAssistant'
        (install_root / 'runtime').mkdir(parents=True)
        local = base / 'local'
        local.mkdir()
        program = install_root / 'runtime' / 'ping.exe'
        shutil.copyfile(Path(os.environ.get('WINDIR', r'C:\Windows')) / 'System32' / 'PING.EXE', program)
        functions = {'Install.ps1': ('Test-AssistantRunning', 'Test-InstallInUse'),
                     'Uninstall.ps1': ('Assert-Stopped',)}
        calls = {'Install.ps1': '$r=Test-AssistantRunning;"RESULT:$r"', 'Uninstall.ps1': 'Assert-Stopped;"RESULT:ok"'}

        def run(name):
            text = (INSTALLER / name).read_text(encoding='utf-8')
            script = ("$ErrorActionPreference='Stop'\n$localRoot='%s'\n$installRoot='%s'\n" % (local, install_root)
                      + '\n'.join(function(text, each) for each in functions[name])
                      + '\ntry{' + calls[name] + '}catch{"THROW:"+$_.Exception.Message}\n')
            path = base / ('check-' + name)
            path.write_text(script, encoding='utf-8-sig')
            return subprocess.run(['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', str(path)],
                                  capture_output=True, text=True, timeout=120).stdout.strip()
        self.assertEqual(run('Install.ps1'), 'RESULT:False')
        self.assertEqual(run('Uninstall.ps1'), 'RESULT:ok')
        process = subprocess.Popen([str(program), '-n', '120', '127.0.0.1'], stdout=subprocess.DEVNULL,
                                   creationflags=0x08000000)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        self.assertEqual(run('Install.ps1'), 'THROW:' + REFUSAL)
        self.assertEqual(run('Uninstall.ps1'), 'THROW:' + REFUSAL)


if __name__ == '__main__':
    unittest.main()
