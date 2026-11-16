"""Clean payload packaging and traversal defense, offline in Docker."""
import importlib.util
import hashlib
import json
import re
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
import example_organization  # noqa: F401  Installs the neutral example organization profile.
import zipfile

ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('package_teams',ROOT/'scripts/package_teams_desktop.py')
package=importlib.util.module_from_spec(spec);spec.loader.exec_module(package)


class PackagingTests(unittest.TestCase):
    def setUp(self):
        self.scratch=tempfile.TemporaryDirectory();self.addCleanup(self.scratch.cleanup)
        self.root=Path(self.scratch.name)

    def write(self,path,data=b'fixture'):
        path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(data);return path

    def test_actual_source_manifest_has_required_app_and_no_private_or_development_files(self):
        files=package.source_files(ROOT)
        self.assertIn('scripts/teams_desktop.py',files)
        self.assertIn('scripts/teams_assistant/onboarding.py',files)
        self.assertIn('scripts/agent_world_activity.py',files)
        self.assertIn('apps/teams-assistant/assets/logo.ico',files)
        self.assertIn('scripts/teams_assistant/characters.py',files)
        for name, module_name, constant in (
                ('work_browser_driver.mjs', 'work_browser_transport.py', 'ENTRY_SHA256'),
                ('work_browser_consent_native.ps1', 'work_browser_consent.py', 'NATIVE_SHA256')):
            relative='scripts/teams_assistant/'+name
            self.assertIn(relative,files)
            pinned=re.search(constant+r" = '([a-f0-9]{64})'",(ROOT/'scripts/teams_assistant'/module_name).read_text()).group(1)
            self.assertEqual(hashlib.sha256(files[relative]).hexdigest(),pinned)
        for character in ('nova','mochi'):
            self.assertIn('apps/teams-assistant/assets/chibi-'+character+'-sheet.png',files)
        self.assertFalse(any('/tests/' in name or '.env' in name or '.codex' in name or 'site-packages' in name for name in files))
        output=self.root/'source.zip';package.write_package(output,files,kind='source')
        decoded,manifest=package.read_package(output)
        self.assertEqual(decoded,files);self.assertEqual(manifest['kind'],'source')
        first=output.read_bytes();package.write_package(output,files,kind='source');self.assertEqual(output.read_bytes(),first)

    def test_only_the_two_fixed_browser_resources_are_bundled_and_both_are_required(self):
        fixture=self.root/'source'
        for name in ('teams_desktop.py','teams_reply.py','agent_world_providers.py','agent_world_activity.py'):
            self.write(fixture/'scripts'/name)
        self.write(fixture/'scripts/teams_assistant/onboarding.py')
        self.write(fixture/'apps/teams-assistant/assets/logo.ico')
        for name in ('work_browser_driver.mjs','work_browser_consent_native.ps1','private.mjs','private.ps1'):
            self.write(fixture/'scripts/teams_assistant'/name)
        files=package.source_files(fixture)
        self.assertNotIn('scripts/teams_assistant/private.mjs',files)
        self.assertNotIn('scripts/teams_assistant/private.ps1',files)
        for name in ('work_browser_driver.mjs','work_browser_consent_native.ps1'):
            resource=fixture/'scripts/teams_assistant'/name
            resource.unlink()
            with self.assertRaises(FileNotFoundError):package.source_files(fixture)
            self.write(resource)
        resource=fixture/'scripts/teams_assistant/work_browser_driver.mjs'
        resource.unlink();resource.symlink_to(self.write(self.root/'outside-driver.mjs'))
        with self.assertRaises(ValueError):package.source_files(fixture)

    def test_manifest_tampering_missing_file_and_collision_are_rejected(self):
        output=self.root/'payload.zip';package.write_package(output,{'app.py':b'safe'},kind='source')
        with zipfile.ZipFile(output,'a') as archive:archive.writestr('extra.py',b'not in manifest')
        with self.assertRaises(ValueError):package.read_package(output)
        with self.assertRaises(ValueError):package.write_package(output,{'App.py':b'one','app.py':b'two'},kind='source')
        output=self.root/'modified.zip'
        with zipfile.ZipFile(output,'w') as archive:
            archive.writestr('app.py',b'changed')
            archive.writestr('manifest.json',json.dumps({'format':1,'files':{'app.py':'0'*64}}))
        with self.assertRaises(ValueError):package.read_package(output)

    def test_zip_paths_symlinks_and_windows_aliases_are_rejected(self):
        for name in ('../outside','/outside','C:/outside','a\\outside','a/../outside','a//b','CON.txt','a. /b','x:stream'):
            with self.subTest(name=name),self.assertRaises(ValueError):package.safe_name(name)
        output=self.root/'symlink.zip'
        with zipfile.ZipFile(output,'w') as archive:
            entry=zipfile.ZipInfo('link');entry.external_attr=(stat.S_IFLNK|0o777)<<16
            archive.writestr(entry,b'outside')
        with self.assertRaises(ValueError):package.read_package(output)

    def test_runtime_selection_excludes_installed_packages_and_caches(self):
        runtime=self.root/'runtime'
        for name in ('python.exe','pythonw.exe','python3.dll','python313.dll','LICENSE.txt',
                     'DLLs/_tkinter.pyd','DLLs/tcl86t.dll','Lib/os.py','Lib/encodings/__init__.py','tcl/tcl8.6/init.tcl',
                     'Lib/site-packages/private.py','Lib/test/test_private.py','Lib/__pycache__/old.pyc'):
            self.write(runtime/name)
        files=package.runtime_files(runtime)
        self.assertIn('runtime/Lib/os.py',files);self.assertIn('runtime/DLLs/_tkinter.pyd',files)
        self.assertFalse(any(part in name for name in files for part in ('site-packages','__pycache__','/test/')))
        outside=self.write(self.root/'outside.py')
        link=runtime/'Lib/link.py'
        try:link.symlink_to(outside)
        except OSError:return
        with self.assertRaises(ValueError):package.runtime_files(runtime)

    def test_wrapper_is_hidden_and_keeps_only_explicit_payload_entries(self):
        sed=package.sed_text(self.root/'stage',self.root/'Setup.exe')
        self.assertIn('ShowInstallProgramWindow=0',sed)
        self.assertIn('-WindowStyle Hidden -File Install.ps1',sed)
        self.assertNotIn('cmd /c',sed)
        self.assertIn('%FILE0%=',sed)
        for template in ('Install.ps1','Uninstall.ps1'):
            text=(ROOT/'apps/teams-assistant/installer'/template).read_text()
            self.assertIn('Assert-',text)
            self.assertIn('-LiteralPath',text)
            self.assertNotIn('Stop-Process',text)

    def test_installer_file_probe_checks_tk_and_app_imports_without_services(self):
        template=(ROOT/'apps/teams-assistant/installer/Install.ps1').read_text()
        probe=re.search(r"\$probeSource=@'\n(.*?)\n'@",template,re.S).group(1)
        self.assertNotIn('$python -I -c ',template)
        self.assertIn('RedirectStandardError=$true',template)
        self.assertIn('CreateNoWindow=$true',template)
        scripts=self.root/'app/scripts';scripts.mkdir(parents=True)
        package_root=scripts/'teams_assistant';package_root.mkdir()
        (package_root/'__init__.py').write_text('')
        (package_root/'fixture.py').write_text("import sys\nassert sys._utopia_tk_destroyed\n")
        for name in ('teams_desktop','teams_reply','agent_world_providers','agent_world_activity'):
            (scripts/(name+'.py')).write_text("import sys\nsys._utopia_imports.append(__name__)\n")
        # Simulate the native window only; execute the actual embedded probe and imports.
        harness='''import sys, types
sys._utopia_tk_destroyed = False
sys._utopia_imports = []
class HiddenTk:
    def withdraw(self): pass
    def update_idletasks(self): pass
    def destroy(self): sys._utopia_tk_destroyed = True
sys.modules['tkinter'] = types.SimpleNamespace(Tk=HiddenTk)
'''
        harness+=f'\nsys.argv=["probe",{str(self.root/"app")!r}]\n'
        harness+=probe
        harness+='\nassert sys._utopia_tk_destroyed\nassert len(sys._utopia_imports)==4\n'
        process=subprocess.run([sys.executable,'-I','-'],input=harness,text=True,capture_output=True,timeout=10)
        self.assertEqual(process.returncode,0,process.stderr)
        self.assertEqual(process.stdout.strip(),'runtime-ok')
        # The same probe fails closed if an imported module tries to start a service.
        (package_root/'fixture.py').write_text("import subprocess\nsubprocess.Popen(['never-execute'])\n")
        process=subprocess.run([sys.executable,'-I','-'],input=harness,text=True,capture_output=True,timeout=10)
        self.assertNotEqual(process.returncode,0)
        self.assertIn('cannot start application services',process.stderr)
