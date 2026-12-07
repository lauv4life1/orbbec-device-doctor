import copy
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import py_compile
import re
import stat
import struct
import sys
import zipfile


VERSION = '0.4.19'
ASSET_ROOT = 'assets/upgrade_pkg/'
RELEASE_ROOT = 'OrbbecCap/'
TARBALL = f'Releases/orbbeccap-{VERSION}-armhf.tar.gz'
KEEP_RELEASES = {TARBALL, 'Releases/hand_bigin2.img', f'Releases/RELEASE_NOTES_{VERSION}.md'}
KEEP_SCRIPTS = ('scripts/host/', 'scripts/device/', 'scripts/config/')
WORK = Path(__file__).resolve().parent


def replace_once(text, old, new):
    if text.count(old) != 1:
        raise ValueError(f'Expected one occurrence of {old!r}')
    return text.replace(old, new, 1)


def port_android_integration(files, original):
    def script(name):
        return f'scripts/host/{name}.py'

    def read(name):
        return files[script(name)].decode('utf-8').replace('\r\n', '\n')

    def prior(name):
        return original.read(ASSET_ROOT + script(name)).decode('utf-8').replace('\r\n', '\n')

    def save(name, source):
        compile(source, script(name), 'exec')
        files[script(name)] = source.encode('utf-8')

    binary = read('binary_deploy')
    binary = replace_once(binary, 'import re\n', 'import re\nimport time\n')
    binary = replace_once(binary, 'is no longer the discovered wrist', 'no longer matches the confirmed device')
    binary = replace_once(binary, '        with device_lease(args.host):\n', '''        with device_lease(args.host):
            if getattr(args, 'expected_wrists', None) is not None and role != ROLE_NAMES[0]:
                raise ValueError('Device is no longer the confirmed headset; installation did not start')
''')
    binary = replace_once(binary, '''            linked = None
            if role == ROLE_NAMES[0]:
                from linked_wrists import start_linked
                linked = start_linked(args, serial, progress, run)
''', '''            linked = None
            if role == ROLE_NAMES[0]:
                if getattr(args, 'expected_wrists', None) is not None:
                    with _open_ssh_client(args.host) as client:
                        _wait_for_idle(lambda: _read_busy_markers(client), progress)
                    from linked_wrists import deploy_wrists_first
                    deploy_wrists_first(args, serial, progress, run)
                else:
                    from linked_wrists import start_linked
                    linked = start_linked(args, serial, progress, run)
''')
    old_binary = prior('binary_deploy')
    busy_checks = old_binary[old_binary.index('BUSY_MARKERS = ('):old_binary.index('def install_device(')]
    binary = replace_once(binary, 'def install_device(', busy_checks + 'def install_device(')
    binary = replace_once(binary, '        from deployment_network import read_ap_baseline, require_install_capabilities', '''        if getattr(args, 'installation_event', None):
            _wait_for_idle(lambda: _read_busy_markers(client), progress)
        from deployment_network import read_ap_baseline, require_install_capabilities''')
    event = old_binary[old_binary.index('def _installation_event('):old_binary.index('def _run_managed_install(')]
    binary = replace_once(binary, 'def _run_managed_install(', event + 'def _run_managed_install(')
    binary = replace_once(binary, '''        return resume_cold_boot(args.host, known, target, verified, installed, progress)''', '''        _installation_event(args, 'apply_started', serial, role, verified.version)
        result = resume_cold_boot(args.host, known, target, verified, installed, progress)
        _installation_event(args, 'install_verified', serial, role, verified.version)
        return result''')
    binary = replace_once(binary, '    result = deploy_ssh_once(verified, target, transport, progress)\n', '''    result = deploy_ssh_once(
        verified, target, transport, progress,
        on_apply=lambda: _installation_event(args, 'apply_started', serial, role, verified.version))
    _installation_event(args, 'install_verified', serial, role, verified.version)
''')
    binary = replace_once(binary, '''                                         role=role, serial=serial, host=args.host, known_hosts=known),''', '''                                         role=role, serial=serial, host=args.host, known_hosts=known,
                                         on_apply=lambda: _installation_event(
                                             args, 'apply_started', serial, role, verified.version)),''')
    binary = replace_once(binary, '''        if result.get('installed') is not True:
            raise RuntimeError('Installation verification failed')
''', '''        if result.get('installed') is not True:
            raise RuntimeError('Installation verification failed')
        _installation_event(args, 'install_verified', serial, role, verified.version)
''')
    binary = replace_once(binary, "    parser.add_argument('--host', required=True)\n", '''    parser.add_argument('--host', required=True)
    parser.add_argument('--expected-serial', help=argparse.SUPPRESS)
    parser.add_argument('--expected-wrists', help=argparse.SUPPRESS)
''')
    binary = replace_once(binary, '        with ConsoleProgress() as progress:\n', '''        with ConsoleProgress() as progress:
            args.installation_event = progress.installation_event if progress.protocol else None
''')
    save('binary_deploy', binary)

    progress = read('deploy_progress')
    old_progress = prior('deploy_progress')
    event = old_progress[old_progress.index('    def installation_event('):old_progress.index('    def _draw(')]
    save('deploy_progress', replace_once(progress, '    def _draw(', event + '    def _draw('))

    wrists = replace_once(read('linked_wrists'), '                             expected_serial=wrist.serial, expected_role=wrist.role,\n', '''                             expected_serial=wrist.serial, expected_role=wrist.role,
                             installation_event=getattr(args, 'installation_event', None),
''')
    old_wrists = prior('linked_wrists')
    ordered = old_wrists[old_wrists.index('def deploy_wrists_first('):old_wrists.index('def deploy_linked(')]
    ordered = replace_once(ordered, '    wrists = discover(args.host, head_serial, progress)\n', '''    wrists, failures = discover(args.host, head_serial, progress)
    if failures:
        raise RuntimeError('Could not verify all connected devices; installation did not start: ' + '; '.join(failures))
''')
    save('linked_wrists', replace_once(wrists, 'def deploy_linked(', ordered + 'def deploy_linked('))

    factory = read('ssh_factory_install')
    factory = replace_once(factory, "        emit('Staging program files')\n", '''        emit('Staging program files')
        on_apply = getattr(args, 'on_apply', None)
        if on_apply:
            on_apply()
''')
    save('ssh_factory_install', factory)

    transport = read('orbbec_engineering_ssh')
    transport = replace_once(transport, '''connect.install_once = lambda request, package, progress: _stream_install(
            host, known_hosts, helper_path, helper_sha256, request, package, progress)''', '''connect.install_once = lambda request, package, progress, **hooks: _stream_install(
            host, known_hosts, helper_path, helper_sha256, request, package, progress, **hooks)''')
    transport = replace_once(transport, 'def _stream_install(host, known_hosts, helper, helper_sha, request, package, progress):',
                             'def _stream_install(host, known_hosts, helper, helper_sha, request, package, progress, *, on_apply=None):')
    transport = replace_once(transport, '        stdin.flush()\n        stdin.channel.shutdown_write()\n        raw = out.read()\n', '''        stdin.flush()
        if on_apply:
            on_apply()
        stdin.channel.shutdown_write()
        raw = out.read()
''')
    transport = replace_once(transport, 'def deploy_ssh_once(package, target, transport, progress):',
                             'def deploy_ssh_once(package, target, transport, progress, *, on_apply=None):')
    transport = replace_once(transport, '    result = transport.install_once(request, package, progress)\n', '''    hooks = {'on_apply': on_apply} if on_apply else {}
    result = transport.install_once(request, package, progress, **hooks)
''')
    save('orbbec_engineering_ssh', transport)


def collect_release(release):
    files = {}
    for entry in release.infolist():
        if entry.is_dir() or not entry.filename.startswith(RELEASE_ROOT):
            continue
        name = entry.filename.removeprefix(RELEASE_ROOT)
        if name not in KEEP_RELEASES and not name.startswith(KEEP_SCRIPTS):
            continue
        parts = PurePosixPath(name).parts
        if any(part.startswith('.') for part in parts):
            continue
        if any('\\' in part or ':' in part for part in parts) or name != '/'.join(parts):
            raise ValueError(f'Unsafe release path: {name!r}')
        if name in files or stat.S_ISLNK(entry.external_attr >> 16):
            raise ValueError(f'Unexpected release entry: {name!r}')
        files[name] = release.read(entry)
    required = KEEP_RELEASES | {'scripts/host/deploy_launcher.py', 'scripts/config/ssh-release.pub'}
    if missing := required - files.keys():
        raise ValueError(f'Incomplete release: {sorted(missing)}')
    files['VERSION'] = f'{VERSION}\r\n'.encode('ascii')
    return files


def write_entry(apk, entry, contents):
    if entry.compress_type == zipfile.ZIP_STORED:
        align = 16384 if entry.filename.endswith('.so') else 4
        entry.extra = b''
        offset = apk.fp.tell() + 30 + len(entry.filename.encode('utf-8'))
        pad = (-offset) % align
        if pad:
            if pad < 4:
                pad += align
            entry.extra = struct.pack('<HH', 0xD935, pad - 4) + bytes(pad - 4)
    apk.writestr(entry, contents)


def app_overrides(original, app_dir):
    entries = {
        f'assets/web/{name}': (app_dir / name).read_bytes()
        for name in ('index.html', 'app.css', 'app.js')
    }
    compiled = {}
    for name in ('device_versions', 'upgrade', 'server'):
        path = WORK / f'{name}.pyc'
        py_compile.compile(str(app_dir / f'{name}.py'), cfile=str(path), dfile=f'{name}.py', doraise=True)
        compiled[f'{name}.pyc'] = path.read_bytes()

    archive_name = 'assets/chaquopy/app.imy'
    buffer = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(original.read(archive_name))) as source, zipfile.ZipFile(buffer, 'w') as dest:
        for entry in source.infolist():
            contents = source.read(entry)
            if entry.filename in compiled:
                updated = compiled[entry.filename]
                if contents[:4] != updated[:4]:
                    raise ValueError('APK and build interpreter use different Python bytecode versions')
                contents = updated
            dest.writestr(copy.copy(entry), contents)
    entries[archive_name] = buffer.getvalue()

    metadata_name = 'assets/chaquopy/build.json'
    metadata = json.loads(original.read(metadata_name))
    metadata['assets']['app.imy'] = hashlib.sha1(entries[archive_name]).hexdigest()
    entries[metadata_name] = json.dumps(metadata, indent=2).encode('utf-8')
    return entries


def package(original_path, release_path, app_dir=None):
    with zipfile.ZipFile(original_path) as original, zipfile.ZipFile(release_path) as release:
        if original.read(ASSET_ROOT + 'VERSION').strip() != b'0.4.7':
            raise ValueError('Expected an APK bundling release 0.4.7')
        files = collect_release(release)
        port_android_integration(files, original)
        overrides = app_overrides(original, app_dir) if app_dir else {}
        prepared = WORK / 'android-payload'
        for name, contents in files.items():
            dest = prepared / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(contents)

        with zipfile.ZipFile(WORK / 'doctor-unsigned.apk', 'w') as apk:
            for entry in original.infolist():
                if entry.filename.startswith(ASSET_ROOT):
                    continue
                if re.fullmatch(r'META-INF/(?:MANIFEST\.MF|[^/]+\.(?:SF|RSA|DSA|EC))', entry.filename):
                    continue
                if entry.filename in overrides:
                    contents = overrides[entry.filename]
                else:
                    contents = original.read(entry)
                if not app_dir and entry.filename == 'assets/web/index.html':
                    if contents.count(b'0.4.7') != 5:
                        raise ValueError('Unexpected firmware labels in the app UI')
                    contents = contents.replace(b'0.4.7', VERSION.encode('ascii'))
                write_entry(apk, copy.copy(entry), contents)
            for name, contents in sorted(files.items()):
                packaged_name = name + '.bin' if name.endswith('.gz') else name
                apk.writestr(ASSET_ROOT + packaged_name, contents, zipfile.ZIP_DEFLATED)
        print(f'Bundled {len(files)} files. Firmware SHA-256 {hashlib.sha256(files[TARBALL]).hexdigest()}')


if __name__ == '__main__':
    package(Path(sys.argv[1]), Path(sys.argv[2]), WORK / 'app' if '--polished' in sys.argv[3:] else None)
