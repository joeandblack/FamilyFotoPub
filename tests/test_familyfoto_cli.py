"""bin/familyfoto against a stand-in installation. Nothing here touches a real one: its
manage.py only prints, and its People processes are sleepers with the real command line."""
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time

import pytest

pytestmark = pytest.mark.skipif(sys.platform != 'darwin', reason='bin/familyfoto is for macOS')
CLI = Path(__file__).resolve().parents[1] / 'bin/familyfoto'

SLEEPER = '''import os, signal, sys, time
from pathlib import Path
root = Path(sys.argv[sys.argv.index('--root') + 1])
mode = os.environ.get('FAKE_MODE', 'polite')
if mode == 'stubborn':
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
(root / 'ready').touch()
for _ in range(600):
    if mode == 'polite' and (root / 'DESKTOP-PREVIEW-STOP').exists():
        break
    time.sleep(.1)
'''


def free_port():
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


class Installation:
    def __init__(self, root, data=None):
        self.root = root
        for folder in ('.venv/bin', 'installer/macos', 'config', 'logs', 'face_detect/jobs', 'face_detect/api', 'media'):
            (root / folder).mkdir(parents=True)
        # FamilyFoto resolves the data folder, so a linked one appears at its target.
        if data:
            data.mkdir()
            (root / 'data').symlink_to(data)
        self.profile = (root / 'data').resolve() / 'face_detect/profiles/abc'
        self.profile.mkdir(parents=True)
        (root / '.venv/bin/python3').symlink_to(sys.executable)
        self.configure(media=root / 'media')
        (root / 'installer/macos/manage.py').write_text("import sys\nprint('stand-in', *sys.argv[1:])\n")
        (root / 'face_detect/api/service.py').write_text('def pause_jobs():\n    pass\n')
        (root / 'face_detect/jobs/automatic_people_local.py').write_text(SLEEPER)
        self.processes = []

    def configure(self, media):
        config = {'port': free_port(), 'database': {'port': free_port()}}
        if media:
            config['destination'] = {'root': str(media)}
        (self.root / 'config/local.json').write_text(json.dumps(config))
        (self.root / 'data/people-preview.json').write_text(json.dumps({'port': free_port()}))

    def people(self, mode='polite'):
        ready = self.profile / 'ready'
        for stale in (ready, self.profile / 'DESKTOP-PREVIEW-STOP'):
            stale.unlink(missing_ok=True)
        process = subprocess.Popen(
            [str(self.root / '.venv/bin/python3'), '-B', '-m', 'face_detect.jobs.automatic_people_local',
             '--root', str(self.profile), '--port', str(free_port())],
            cwd=self.root, env={**os.environ, 'FAKE_MODE': mode})
        self.processes.append(process)
        wait_for(ready.exists)
        return process

    def run(self, *arguments, home=None):
        env = {**os.environ, 'FAMILYFOTO_HOME': str(home or self.root),
               'FAMILYFOTO_NOTIFY': '0', 'FAMILYFOTO_PEOPLE_WAIT': '2'}
        return subprocess.run([str(CLI), *arguments], env=env, capture_output=True, text=True, timeout=60)

    def stop(self, home=None):
        """Run `stop` and wait for its background worker. Returns what it logged."""
        log = self.root / 'logs/familyfoto-cli.log'
        log.write_text('')
        assert self.run('stop', home=home).returncode == 0
        wait_for(lambda: not (self.root / 'logs/familyfoto-cli.lock').exists())
        return log.read_text()


def wait_for(done, seconds=30):
    deadline = time.monotonic() + seconds
    while not done():
        assert time.monotonic() < deadline, 'timed out'
        time.sleep(.05)


@pytest.fixture
def make(tmp_path):
    made = []

    def build(name='Family Foto', **kwargs):  # a space in the path, on purpose
        made.append(Installation(tmp_path.resolve() / name, **kwargs))
        return made[-1]

    yield build
    for installation in made:
        for process in installation.processes:
            if process.poll() is None:
                process.send_signal(signal.SIGKILL)
            process.wait()


@pytest.mark.parametrize('spelling', ['plain', 'trailing slash', 'linked', 'dot dot', 'relative', 'other capitals'])
def test_people_is_found_however_the_installation_path_is_written(make, tmp_path, monkeypatch, spelling):
    installation = make()
    root = str(installation.root)
    if spelling == 'linked':
        (tmp_path / 'link').symlink_to(root)
    monkeypatch.chdir(installation.root.parent)
    home = {'plain': root, 'trailing slash': root + '/', 'linked': str(tmp_path / 'link'),
            'dot dot': f'{root}/../{installation.root.name}', 'relative': installation.root.name,
            'other capitals': str(installation.root.parent / installation.root.name.upper())}[spelling]
    if not os.path.isdir(os.path.join(installation.root.parent, home)):
        pytest.skip('this disk tells capitals apart')
    process = installation.people()
    assert 'a People process is still running' in installation.run('status', home=home).stdout
    log = installation.stop(home=home)
    assert 'People: stopped.' in log and 'stop finished' in log
    process.wait(timeout=5)


def test_people_is_found_when_the_data_folder_is_linked_elsewhere(make, tmp_path):
    installation = make(data=tmp_path.resolve() / 'data elsewhere')
    process = installation.people()
    log = installation.stop()
    assert 'People: stopped.' in log
    process.wait(timeout=5)


def test_a_survivor_fails_the_stop_and_is_not_force_killed(make):
    installation = make()
    process = installation.people(mode='stubborn')
    log = installation.stop(home=f'{installation.root}/')
    assert f'STILL RUNNING, process id(s): {process.pid}' in log and 'stop FAILED' in log
    assert process.poll() is None


def test_another_installations_people_is_left_alone(make):
    installation, other = make(), make('Family Foto 2')
    bystander = other.people()
    assert 'People: not running.' in installation.stop()
    assert bystander.poll() is None and not (other.profile / 'DESKTOP-PREVIEW-STOP').exists()


def test_a_lock_still_being_set_up_is_busy_and_an_old_one_is_not(make):
    installation = make()
    lock = installation.root / 'logs/familyfoto-cli.lock'
    lock.mkdir()
    refused = installation.run('stop')
    assert refused.returncode != 0 and 'still working' in refused.stderr and lock.is_dir()
    old = time.time() - 60
    os.utime(lock, (old, old))
    assert 'stop finished' in installation.stop()


def test_status_tells_a_missing_photo_folder_from_one_not_set_yet(make):
    installation = make()
    installation.configure(media=None)
    assert 'Photo folder:     not set yet' in installation.run('status').stdout
    installation.configure(media=installation.root / 'gone')
    assert "NOT FOUND - connect the library's disk" in installation.run('status').stdout
    refused = installation.run('start')
    assert refused.returncode != 0 and "Connect the library's disk" in refused.stderr
