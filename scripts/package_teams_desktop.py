"""Build a clean Docker source ZIP, then wrap a Windows Python/Tk installer.

No installation, application launch, account lookup or network access occurs here.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import stat
import subprocess
import tempfile
import zipfile

ROOT=Path(__file__).resolve().parents[1]
VERSION='1.0.0'
MANIFEST='manifest.json'
MAX_FILES=6000
MAX_FILE_BYTES=32*1024*1024
MAX_PAYLOAD_BYTES=220*1024*1024
TEMPLATES=ROOT/'apps/teams-assistant/installer'
CONNECTOR=ROOT/'apps/teams-assistant/connector'
CONNECTOR_BUNDLE='Utopia-Teams-Claude-Connector.mcpb'
EVALUATION_ONLY=frozenset({'replay_runtime.py','replay_world.py'})


def safe_name(name):
    if (not isinstance(name,str) or not name or len(name)>240 or '\\' in name or ':' in name
            or name.startswith('/') or any(ord(char)<32 for char in name)):
        raise ValueError('Unsafe package path.')
    path=PurePosixPath(name)
    if any(part in ('','.','..') for part in name.split('/')):raise ValueError('Unsafe package path.')
    for part in path.parts:
        if (part.rstrip(' .')!=part or any(char in part for char in '<>"|?*')
                or part.split('.')[0].upper() in ('CON','PRN','AUX','NUL',*(f'COM{i}' for i in range(1,10)),*(f'LPT{i}' for i in range(1,10)))):
            raise ValueError('Unsafe Windows package path.')
    return path.as_posix()


def regular_bytes(path):
    path=Path(path)
    for component in (path.absolute(),*path.absolute().parents):
        info=component.lstat()
        if component.is_symlink() or getattr(info,'st_file_attributes',0)&0x400:
            raise ValueError('Package inputs cannot use linked paths.')
    info=path.lstat()
    if (not stat.S_ISREG(info.st_mode) or path.is_symlink() or getattr(info,'st_file_attributes',0)&0x400
            or info.st_size>MAX_FILE_BYTES):
        raise ValueError('Package files must be bounded regular files.')
    with path.open('rb') as stream:
        opened=os.fstat(stream.fileno())
        if (opened.st_dev,opened.st_ino)!=(info.st_dev,info.st_ino):raise ValueError('Package input changed.')
        data=stream.read(MAX_FILE_BYTES+1)
    if len(data)>MAX_FILE_BYTES:raise ValueError('Package file is too large.')
    return data


def source_files(root=ROOT):
    root=Path(root)
    paths=[root/'scripts'/name for name in ('teams_desktop.py','teams_reply.py','agent_world_providers.py','agent_world_activity.py')]
    # Replay modules are evaluation-only (scripts/replay_eval.py); the installed app never imports them.
    paths+=sorted(path for path in (root/'scripts/teams_assistant').glob('*.py') if path.name not in EVALUATION_ONLY)
    # These reviewed fixed parent resources are required by the owned browser.
    # Do not include arbitrary scripts, profiles or private directory contents.
    paths+=[root/'scripts/teams_assistant'/name for name in ('work_browser_driver.mjs','work_browser_consent_native.ps1')]
    paths+=sorted((root/'apps/teams-assistant/assets').glob('*.png'))
    paths+=[root/'apps/teams-assistant/assets/logo.ico']
    for name in ('LICENSE','LICENSE.md','LICENSE.txt'):
        if (root/name).is_file():paths.append(root/name);break
    result={}
    for path in paths:
        relative=safe_name(path.relative_to(root).as_posix())
        result[relative]=regular_bytes(path)
    if not any(name.startswith('scripts/teams_assistant/onboarding') for name in result):
        raise ValueError('The first-run setup module is required.')
    return result


def write_package(path,files,*,kind):
    if not files or len(files)>MAX_FILES or sum(map(len,files.values()))>MAX_PAYLOAD_BYTES:
        raise ValueError('Package limits exceeded.')
    if len({safe_name(name).casefold() for name in files})!=len(files):raise ValueError('Package paths collide on Windows.')
    hashes={safe_name(name):hashlib.sha256(data).hexdigest() for name,data in sorted(files.items())}
    manifest={'format':1,'product':'Utopia Teams Assistant','version':VERSION,'kind':kind,'files':hashes}
    write_zip(path,[*sorted(files.items()),(MANIFEST,(json.dumps(manifest,sort_keys=True,indent=2)+'\n').encode())])
    return manifest


def write_zip(path,entries):
    """Safe names, fixed dates and regular-file modes; the archive appears only when complete."""
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    temporary=path.with_name(path.name+'.building')
    try:
        with zipfile.ZipFile(temporary,'w',compression=zipfile.ZIP_DEFLATED,compresslevel=9) as archive:
            for name,data in entries:
                entry=zipfile.ZipInfo(safe_name(name),date_time=(2026,1,1,0,0,0));entry.compress_type=zipfile.ZIP_DEFLATED
                entry.external_attr=(stat.S_IFREG|0o644)<<16
                archive.writestr(entry,data)
        temporary.replace(path)
    finally:temporary.unlink(missing_ok=True)


def connector_manifest():
    """MCPB 0.3 manifest: the installed assistant's own runtime runs the bundled launcher (no LOCALAPPDATA variable
    exists in MCPB, so the runtime path is built from the user's home folder)."""
    return {'manifest_version':'0.3','name':'utopia-teams-assistant','display_name':'Utopia Teams Assistant',
        'version':VERSION,'description':'Save short facts about your own work for your Utopia Teams Assistant. '
        'Saved notes are not used until you choose Use in its Learning window.',
        'author':{'name':'Utopia'},'icon':'icon.png',
        'server':{'type':'python','entry_point':'server/launch.py','mcp_config':{
            'command':'${HOME}\\AppData\\Local\\Programs\\UtopiaTeamsAssistant\\runtime\\python.exe',
            'args':['-I','-B','${__dirname}\\server\\launch.py']}},
        'tools':[{'name':'save_work_context','description':'Save short facts about your own work for review in the '
                  'Utopia Teams Assistant Learning window.'}],
        'compatibility':{'platforms':['win32']}}


def write_connector(output):
    """The Claude Desktop extension (manifest, launcher, icon) and its checksum, next to the installer."""
    target=Path(output)/CONNECTOR_BUNDLE
    write_zip(target,[('manifest.json',(json.dumps(connector_manifest(),indent=2)+'\n').encode()),
        ('server/launch.py',regular_bytes(CONNECTOR/'launch.py')),
        ('icon.png',regular_bytes(ROOT/'apps/teams-assistant/assets/logo.png'))])
    digest=hashlib.sha256(target.read_bytes()).hexdigest()
    (target.parent/(target.name+'.sha256')).write_text(digest+'  '+target.name+'\n',encoding='ascii')
    return digest


def read_package(path):
    result={}
    with zipfile.ZipFile(path) as archive:
        entries=archive.infolist()
        if len(entries)>MAX_FILES+1:raise ValueError('Package contains too many files.')
        total=0;seen=set()
        for entry in entries:
            name=safe_name(entry.filename)
            if name.casefold() in seen or entry.is_dir() or stat.S_ISLNK(entry.external_attr>>16):raise ValueError('Invalid package entry.')
            seen.add(name.casefold())
            if entry.file_size>MAX_FILE_BYTES:raise ValueError('Package entry is too large.')
            total+=entry.file_size
            if total>MAX_PAYLOAD_BYTES:raise ValueError('Package is too large.')
            result[name]=archive.read(entry)
    try:manifest=json.loads(result.pop(MANIFEST))
    except (KeyError,ValueError,TypeError):raise ValueError('Package manifest is missing or invalid.') from None
    if (not isinstance(manifest,dict) or manifest.get('format')!=1 or not isinstance(manifest.get('files'),dict)
            or set(result)!=set(manifest['files'])
            or any(hashlib.sha256(data).hexdigest()!=manifest['files'][name] for name,data in result.items())):
        raise ValueError('Package manifest verification failed.')
    return result,manifest


def runtime_files(runtime):
    runtime=Path(runtime)
    if not runtime.is_dir() or runtime.is_symlink() or getattr(runtime,'is_junction',lambda:False)():
        raise ValueError('Choose an ordinary Windows Python installation directory.')
    runtime=runtime.resolve()
    names=('python.exe','pythonw.exe','python3.dll','LICENSE.txt')
    paths=[runtime/name for name in names]
    paths+=sorted(runtime.glob('python3[0-9]*.dll'))+sorted(runtime.glob('vcruntime*.dll'))
    excluded={'site-packages','__pycache__','test','tests','idlelib','turtledemo','ensurepip'}
    for folder in ('Lib','DLLs','tcl'):
        base=runtime/folder
        if not base.is_dir():raise ValueError('The Python runtime must include standard library, DLLs and Tcl/Tk.')
        for current,dirs,files in os.walk(base,followlinks=False):
            directory=Path(current)
            dirs[:]=[name for name in sorted(dirs) if name not in excluded and not (directory/name).is_symlink()
                      and not getattr(directory/name,'is_junction',lambda:False)()]
            for name in sorted(files):
                file=directory/name
                if folder=='Lib' and file.suffix!='.py':continue
                if folder=='DLLs' and file.suffix.lower() not in ('.dll','.pyd'):continue
                paths.append(file)
                if len(paths)>MAX_FILES:raise ValueError('Runtime contains too many files.')
    result={}
    for file in paths:
        name=safe_name(file.relative_to(runtime).as_posix())
        result['runtime/'+name]=regular_bytes(file)
    if not any(name.endswith('/_tkinter.pyd') for name in result):raise ValueError('The runtime must include Tk.')
    if not any(name.startswith('runtime/Lib/encodings/') for name in result):raise ValueError('The runtime must include encodings.')
    return result


def build_payload(source,runtime,output):
    application,manifest=read_package(source)
    if manifest.get('kind')!='source':raise ValueError('Use the verified Docker source package.')
    files={'app/'+name:data for name,data in application.items()}
    files.update(runtime_files(runtime))
    files['Uninstall.ps1']=regular_bytes(TEMPLATES/'Uninstall.ps1')
    return write_package(output,files,kind='windows-runtime')


def sed_text(staging,target):
    staging,target=Path(staging).resolve(),Path(target).resolve()
    for value in (str(staging),str(target)):
        if any(char in value for char in ('\n','\r','"','%')):raise ValueError('Installer build path contains unsupported characters.')
    options={'PackagePurpose':'InstallApp','ShowInstallProgramWindow':'0','HideExtractAnimation':'1','UseLongFileName':'1',
        'InsideCompressed':'0','CAB_FixedSize':'0','CAB_ResvCodeSigning':'0','RebootMode':'N','InstallPrompt':'%InstallPrompt%',
        'DisplayLicense':'%DisplayLicense%','FinishMessage':'%FinishMessage%','TargetName':'%TargetName%',
        'FriendlyName':'%FriendlyName%','AppLaunched':'%AppLaunched%','PostInstallCmd':'%PostInstallCmd%',
        'AdminQuietInstCmd':'%AdminQuietInstCmd%','UserQuietInstCmd':'%UserQuietInstCmd%','SourceFiles':'SourceFiles'}
    strings={'InstallPrompt':'','DisplayLicense':'','FinishMessage':'','TargetName':str(target),
        'FriendlyName':'Utopia Teams Assistant','AppLaunched':'powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File Install.ps1','PostInstallCmd':'<None>',
        'AdminQuietInstCmd':'','UserQuietInstCmd':'','FILE0':'payload.zip','FILE1':'Install.ps1'}
    return ('[Version]\nClass=IEXPRESS\nSEDVersion=3\n[Options]\n'+''.join(k+'='+v+'\n' for k,v in options.items())
        +'[Strings]\n'+''.join(k+'='+v+'\n' for k,v in strings.items())+'[SourceFiles]\nSourceFiles0='+str(staging)+'\\\n'
        +'[SourceFiles0]\n%FILE0%=\n%FILE1%=\n')


def wrap_windows(source,runtime,output):
    if os.name!='nt':raise ValueError('The self-extracting Windows wrapper requires Windows.')
    output=Path(output).resolve();output.mkdir(parents=True,exist_ok=True)
    target=output/'Utopia-Teams-Setup.exe'
    iexpress=Path(os.environ.get('WINDIR',r'C:\Windows'))/'System32/iexpress.exe'
    if not iexpress.is_file():raise ValueError('Windows IExpress is unavailable.')
    with tempfile.TemporaryDirectory(prefix='utopia-installer-build-') as temporary:
        staging=Path(temporary)
        print('Building the bounded Python and application payload...',flush=True)
        manifest=build_payload(source,runtime,staging/'payload.zip')
        checksum=hashlib.sha256((staging/'payload.zip').read_bytes()).hexdigest()
        install=regular_bytes(TEMPLATES/'Install.ps1').decode('utf-8').replace('@@PAYLOAD_SHA256@@',checksum)
        (staging/'Install.ps1').write_text(install,encoding='utf-8-sig',newline='\r\n')
        sed=staging/'package.sed';sed.write_text(sed_text(staging,target),encoding='utf-16',newline='\r\n')
        print('Wrapping the Windows installer...',flush=True)
        process=subprocess.run([str(iexpress),'/N','/Q','/M',str(sed)],cwd=staging,
            stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=240,creationflags=0x08000000)
        if process.returncode or not target.is_file() or target.stat().st_size<100000:
            raise ValueError('Windows could not create the installer wrapper.')
        with target.open('rb') as stream:
            if stream.read(2)!=b'MZ':raise ValueError('The installer is not a Windows executable.')
        shutil.copyfile(staging/'payload.zip',output/'Utopia-Teams-Payload.zip')
        shutil.copyfile(staging/'Install.ps1',output/'Install.ps1')
    (output/'manifest.json').write_text(json.dumps(manifest,indent=2)+'\n',encoding='utf-8')
    digest=hashlib.sha256(target.read_bytes()).hexdigest()
    (output/'Utopia-Teams-Setup.exe.sha256').write_text(digest+'  '+target.name+'\n',encoding='ascii')
    shutil.copyfile(TEMPLATES/'README.txt',output/'README.txt')
    connector=write_connector(output)
    return {'installer':str(target),'sha256':digest,'files':len(manifest['files']),'bytes':target.stat().st_size,
            'connector':str(output/CONNECTOR_BUNDLE),'connector_sha256':connector}


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-output',type=Path)
    parser.add_argument('--source-payload',type=Path)
    parser.add_argument('--runtime',type=Path)
    parser.add_argument('--output',type=Path,default=ROOT/'dist/teams-assistant')
    args=parser.parse_args(argv)
    try:
        if args.source_output:
            manifest=write_package(args.source_output,source_files(),kind='source')
            print(json.dumps({'source':str(args.source_output),'files':len(manifest['files'])}));return 0
        if not args.runtime or not args.source_payload:parser.error('Use --source-output, or --runtime and --source-payload.')
        print(json.dumps(wrap_windows(args.source_payload,args.runtime,args.output)));return 0
    except (OSError,ValueError,zipfile.BadZipFile,subprocess.SubprocessError) as error:
        print('Installer packaging failed: '+str(error));return 1


if __name__=='__main__':raise SystemExit(main())
