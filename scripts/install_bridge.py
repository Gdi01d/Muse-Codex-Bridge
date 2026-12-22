# muse-codex-bridge | Author: Gdi01d
"""Per-user Windows installer; no elevation, PowerShell or policy changes."""
import argparse
import hashlib
import http.client
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import time

APP = "MuseCodexBridgeCommunity"
HERE = Path(__file__).resolve().parent
MODULES = ("chief_cat_doorbell", "doorbell_appserver", "doorbell_appserver_probe",
           "doorbell_context", "doorbell_desktop", "doorbell_queue_server", "doorbell_reports",
           "doorbell_rotation", "doorbell_scheduler", "doorbell_toast", "doorbell_window",
           "chief_cat_receiver", "install_bridge")


def startup_line(executable, script):
    args = [str(executable), '-B', str(script), 'run']
    if any(any(c in x for c in '%"\r\n') for x in args):
        raise ValueError('Unsupported character in Python or installation path')
    return '@echo off\r\nsetlocal DisableDelayedExpansion\r\nstart "" ' + ' '.join('"' + x + '"' for x in args) + '\r\n'


def health(port, key=None):
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=1)
    try:
        conn.request('GET', '/status', headers={'Authorization': 'Bearer ' + key} if key else {})
        response = conn.getresponse()
        return response.status, response.read()
    finally:
        conn.close()


def wait_for(probe, seconds=20):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            if probe():
                return True
        except OSError:
            pass
        time.sleep(.2)
    return False


def supervise(root):
    from chief_cat_doorbell import claim
    config = json.loads((root / 'installation.json').read_text(encoding='utf-8'))
    stop = root / 'uninstall.request'
    with claim(root / 'supervisor.lock'):
        if stop.exists():
            return
        argv = [sys.executable, '-B', str(HERE / 'doorbell_queue_server.py'), '--state-dir',
                str(root / 'state'), '--workspace', config['workspace'], '--host', '127.0.0.1',
                '--port', str(config['port']), '--console-port', str(config.get('console_port', 18766)), '--auth-verifier-file', str(root / 'verifier.sha256')]
        with (root / 'resident.log').open('ab') as log:
            child = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                     creationflags=subprocess.CREATE_NO_WINDOW)
            try:
                while child.poll() is None and not stop.exists():
                    time.sleep(.25)
            finally:
                if child.poll() is None:
                    child.terminate()
                    child.wait(timeout=10)


def install(root, startup, port, workspace, desktop_tools=None, console_port=18766):
    if root.exists() or startup.exists():
        raise ValueError('Installation or startup entry already exists; not overwritten')
    if not workspace.is_dir() or not shutil.which('codex.cmd'):
        raise ValueError('Select an existing workspace and install Codex CLI on PATH first')
    if port == console_port:
        raise ValueError('API and console ports must differ')
    for local_port in (port, console_port):
        with socket.socket() as test:
            test.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            test.bind(('127.0.0.1', local_port))
    executable = Path(sys.executable).with_name('pythonw.exe')
    if not executable.is_file():
        raise ValueError('pythonw.exe not found; install Python for Windows')
    startup_text = startup_line(executable, root / 'app' / 'install_bridge.py')
    startup_bytes = startup_text.encode('ascii')
    key = secrets.token_urlsafe(32)
    supervisor = None
    wrote_startup = False
    root.mkdir()
    try:
        app = root / 'app'
        app.mkdir()
        for module in MODULES:
            shutil.copyfile(HERE / (module + '.py'), app / (module + '.py'))
        (root / 'verifier.sha256').write_text(hashlib.sha256(key.encode()).hexdigest(), encoding='ascii')
        (root / 'client-key.txt').write_text(key, encoding='ascii')
        (root / 'installation.json').write_text(json.dumps({'port': port, 'console_port': console_port, 'workspace': str(workspace),
            'startup': str(startup), 'startup_sha256': hashlib.sha256(startup_bytes).hexdigest()}), encoding='utf-8')
        if desktop_tools is not None:
            state = root / 'state'
            state.mkdir()
            (state / 'desktop-tools.json').write_text(json.dumps({'server': str(desktop_tools)}), encoding='utf-8')
        supervisor = subprocess.Popen([str(executable), '-B', str(app / 'install_bridge.py'), 'run'],
                                      creationflags=subprocess.CREATE_NO_WINDOW)
        def ready():
            status, body = health(port, key)
            return health(console_port)[0] == 401 and status == 200 and (json.loads(body).get('heartbeat') or {}).get('scheduler_alive') is True
        if not wait_for(ready) or health(port)[0] != 401:
            raise RuntimeError('Resident health/authentication check failed')
        with startup.open('xb') as file:
            wrote_startup = True
            file.write(startup_bytes)
        print(f'Installed: loopback port {port}, scheduler alive, auth 401/200, startup registered.')
        print('Windows startup restores the bridge only. It does not restore Codex Desktop authorization.')
        print('To dispatch now, open the target conversation in Codex Desktop. Bridge new-chat and correction require a desktop-authorized launch.')
        print(f'Local client key file (value not printed): {root / "client-key.txt"}')
    except BaseException:
        if supervisor is not None:
            (root / 'uninstall.request').touch()
            supervisor.wait(timeout=15)
        if wrote_startup:
            startup.unlink()
        shutil.rmtree(root)
        raise


def uninstall(root, startup):
    from chief_cat_doorbell import claim
    if root.is_symlink() or root.is_junction() or not (root / 'installation.json').is_file():
        raise ValueError('No owned Community installation found')
    config = json.loads((root / 'installation.json').read_text(encoding='utf-8'))
    if str(startup) != config['startup']:
        raise ValueError('Startup location differs from installation receipt; stopped')
    if startup.exists() and hashlib.sha256(startup.read_bytes()).hexdigest() != config['startup_sha256']:
        raise ValueError('Startup entry was changed; not removed')
    if startup.exists():
        startup.unlink()
    (root / 'uninstall.request').touch()
    def stopped():
        try:
            with claim(root / 'supervisor.lock'):
                return not (root / 'state' / 'listener.lock').exists() or listener_released()
        except RuntimeError:
            return False
    def listener_released():
        with claim(root / 'state' / 'listener.lock'):
            return True
    if not wait_for(stopped):
        raise RuntimeError('Owned process did not release its locks; files retained')
    shutil.rmtree(root)
    print('Uninstalled: startup removed, owned resident stopped, installation and data removed.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('install', 'uninstall', 'run'))
    parser.add_argument('--local-parent', type=Path, default=Path(os.environ['LOCALAPPDATA']))
    parser.add_argument('--startup-dir', type=Path, default=Path(os.environ['APPDATA']) / 'Microsoft/Windows/Start Menu/Programs/Startup')
    parser.add_argument('--workspace', type=Path, default=Path.cwd())
    parser.add_argument('--port', type=int, choices=range(1024, 65536), metavar='1024..65535', default=8766)
    parser.add_argument('--console-port', type=int, choices=range(1024,65536), metavar='1024..65535', default=18766)
    parser.add_argument('--desktop-tools', type=Path, help='Optional official desktop tools server.mjs path')
    parser.add_argument('--purge', action='store_true')
    args = parser.parse_args()
    if sys.platform != 'win32' or sys.version_info < (3, 12):
        parser.error('Windows with Python 3.12+ is required')
    try:
        if args.action == 'run':
            supervise(HERE.parent)
        else:
            root = args.local_parent.resolve(strict=True) / APP
            startup = args.startup_dir.resolve(strict=True) / (APP + '.cmd')
            if args.action == 'install':
                desktop = args.desktop_tools.resolve(strict=True) if args.desktop_tools else None
                if desktop is not None and (desktop.name != 'server.mjs' or not desktop.is_file()):
                    raise ValueError('Select the official desktop tools server.mjs file')
                install(root, startup, args.port, args.workspace.resolve(strict=True), desktop, args.console_port)
            elif args.purge or input('Delete bridge data and key permanently? Type DELETE: ') == 'DELETE':
                uninstall(root, startup)
            else:
                print('Uninstall cancelled; no changes made.')
    except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        print('Bridge setup failed:', str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
