#!/usr/bin/env python3
"""Install the native menu and configure clients for an existing private hub."""
import argparse
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parent


def started(app):
    """Whether the app that was just put in place is running within 20 seconds."""
    # Launch Services can refuse the first open of a freshly replaced bundle; open it once more halfway.
    for attempt in range(2):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if subprocess.run(['pgrep', '-f', str(app / 'Contents/MacOS/PoolPilot')], capture_output=True).returncode == 0:
                return True
            time.sleep(0.25)
        if attempt == 0:
            subprocess.run(['/usr/bin/open', str(app)], capture_output=True)
    return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--hub', required=True, help='Private HTTPS dashboard URL, including its port')
    parser.add_argument('--key-file', type=Path, help='Existing inference client key file, required for CLI configuration')
    parser.add_argument('--menu-only', action='store_true')
    parser.add_argument('--chatgpt-login', choices=('use', 'skip'),
                        help="Passed to install-clients.py: rely on this Mac's ChatGPT sign-in, or skip it")
    parser.add_argument('--allow-desktop-standard', action='store_true',
                        help='Passed to install-clients.py: allow skip even though Codex desktop then runs at Standard')
    args = parser.parse_args()
    hub = args.hub.rstrip('/')
    parsed = urlsplit(hub)
    if parsed.scheme != 'https' or not parsed.hostname or parsed.path or parsed.username or parsed.password or parsed.query or parsed.fragment:
        parser.error('--hub must be an HTTPS origin without credentials or a path')
    if sys.platform != 'darwin':
        parser.error('The native client installer requires macOS')
    if shutil.which('swiftc') is None:
        parser.error('Install the Apple Command Line Tools with xcode-select --install first')
    with urlopen(hub + '/api/status', timeout=15) as response:
        status = json.load(response)
    inference = status['inference_url'].rstrip('/')
    endpoint = urlsplit(inference)
    if endpoint.scheme != 'https' or endpoint.hostname != parsed.hostname or endpoint.username or endpoint.password:
        parser.error('The hub returned an invalid inference URL')
    if not args.menu_only and args.key_file is None:
        parser.error('--key-file is required unless --menu-only is selected')
    if args.key_file is not None and not args.key_file.is_file():
        parser.error('The inference key file does not exist')
    home = Path.home()
    destination = home / 'Applications' / 'PoolPilot.app'
    destination.parent.mkdir(exist_ok=True)
    # Build beside the final app so replacing it stays on the same filesystem.
    staging = Path(tempfile.mkdtemp(prefix='.poolpilot-', dir=destination.parent))
    try:
        candidate = staging / 'PoolPilot.app'
        subprocess.run([str(ROOT / 'menu/build.sh'), str(candidate), hub], check=True,
                       env={**os.environ, 'POOLPILOT_PYTHON': sys.executable})
        # Configure clients before stopping the running menu, so a config error leaves it running.
        if not args.menu_only:
            subprocess.run([sys.executable, str(ROOT / 'install-clients.py'), str(args.key_file.resolve()),
                            '--defaults', '--catalog', hub + '/codex/models', '--inference', inference,
                            *(['--chatgpt-login', args.chatgpt_login] if args.chatgpt_login else []),
                            *(['--allow-desktop-standard'] if args.allow_desktop_standard else [])], check=True)
        subprocess.run(['launchctl', 'bootout', f'gui/{os.getuid()}/local.poolpilot.menu'], capture_output=True)
        subprocess.run(['pkill', '-TERM', '-f', str(destination / 'Contents/MacOS/PoolPilot')], capture_output=True)
        deadline = time.monotonic() + 5
        while subprocess.run(['pgrep', '-f', str(destination / 'Contents/MacOS/PoolPilot')], capture_output=True).returncode == 0:
            if time.monotonic() >= deadline:
                raise RuntimeError('PoolPilot is still closing. Retry the installer after it exits.')
            time.sleep(0.1)
        previous = staging / 'previous.app'
        if destination.exists():
            destination.rename(previous)
        try:
            candidate.rename(destination)
        except OSError:
            if previous.exists():
                previous.rename(destination)
            raise
        agents = home / 'Library/LaunchAgents'
        agents.mkdir(parents=True, exist_ok=True)
        agent = agents / 'local.poolpilot.menu.plist'
        agent.write_bytes(plistlib.dumps({'Label': 'local.poolpilot.menu',
            'ProgramArguments': ['/usr/bin/open', str(destination)], 'RunAtLoad': True}))
        subprocess.run(['launchctl', 'bootstrap', f'gui/{os.getuid()}', str(agent)], check=True)
        if not started(destination):
            if not previous.exists():
                raise RuntimeError(f'PoolPilot was installed but did not start. Open {destination} to start it.')
            destination.rename(staging / 'failed.app')
            previous.rename(destination)
            subprocess.run(['/usr/bin/open', str(destination)], capture_output=True)
            raise RuntimeError('The new PoolPilot did not start, so the previous version was put back and '
                               + ('is running.' if started(destination) else f'needs opening: {destination}'))
        print('PoolPilot installed and configured to start at login.')
    finally:
        shutil.rmtree(staging)


if __name__ == '__main__':
    main()
