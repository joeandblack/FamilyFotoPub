"""A restored library scans for duplicates on its new disk; another disk change still stops."""
import json

import pytest
from psycopg.types.json import Jsonb

from app import database
from app.photos import duplicates as photos
from test_uploads import env  # noqa: F401
from test_unexamined_photos import disposable_migrations  # noqa: F401
from test_photo_duplicates import seed, jpeg, configure_worker

OLD = {'destination': {'drive': 'E', 'root': 'E:/FamilyFoto/media', 'serial': 'old-disk'},
       'library_id': 'old-library-marker'}
MOVED = 'Photo scan destination identity changed'


def restored(config):
    config['recovery'] = {'state': 'activated', 'media_verified': True,
                          'media_root': config['destination']['root']}


def record(job, **status):
    with database.connection() as db:
        db.execute('UPDATE jobs SET duplicates_status=%s WHERE id=%s', (Jsonb(status), job))


def status_of(job):
    with database.connection() as db:
        return db.execute('SELECT duplicates_status FROM jobs WHERE id=%s', (job,)).fetchone()['duplicates_status']


def test_a_restored_library_scans_again_on_its_new_disk(env, monkeypatch):  # noqa: F811
    config, data = configure_worker(env, monkeypatch)
    restored(config)
    job, _, _ = seed(config, jpeg(), 'restored')
    record(job, state='completed-review-required', **OLD)
    photos.run(job)
    status = status_of(job)
    assert status['state'] == 'completed-review-required' and status['error'] is None
    assert status['destination'] == config['destination']


@pytest.mark.parametrize('recovery', [
    None,
    {'state': 'activated', 'media_verified': True, 'media_root': '/elsewhere/media'},
    {'state': 'activated', 'media_verified': False},
])
def test_any_other_disk_change_still_stops_and_stays_recorded(env, monkeypatch, recovery):  # noqa: F811
    config, data = configure_worker(env, monkeypatch)
    if recovery:
        config['recovery'] = {**recovery, 'media_root': recovery.get('media_root', config['destination']['root'])}
    job, _, _ = seed(config, jpeg(), 'moved')
    record(job, state='completed-review-required', **OLD)
    with pytest.raises(RuntimeError, match=MOVED):
        photos.run(job)
    status = status_of(job)
    # The fault keeps the disk it was found against, so the next run is refused too.
    assert status['state'] == 'paused-error' and status['destination'] == OLD['destination']
    with database.connection() as db, pytest.raises(RuntimeError, match='requires review'):
        photos.ready(db, job)


def test_a_scan_stopped_by_the_restore_before_this_fix_can_resume(env, monkeypatch):  # noqa: F811
    config, data = configure_worker(env, monkeypatch)
    restored(config)
    job, _, _ = seed(config, jpeg(), 'stuck')
    # What the earlier code left: the error, with this disk already written over the old one.
    stuck = {'state': 'paused-error', 'error': MOVED, 'job_id': job, 'destination': config['destination']}
    record(job, **stuck)
    (data / 'photo-duplicate-status.json').write_text(json.dumps(stuck))
    with database.connection() as db:
        photos.ready(db, job)
    assert status_of(job)['state'] == 'paused' and status_of(job)['error'] is None
    last = json.loads((data / 'photo-duplicate-status.json').read_text())
    assert last['state'] == 'paused' and last['error'] is None


def test_another_job_status_file_is_left_alone(env, monkeypatch):  # noqa: F811
    config, data = configure_worker(env, monkeypatch)
    restored(config)
    job, _, _ = seed(config, jpeg(), 'mine')
    record(job, state='paused-error', error=MOVED, job_id=job)
    other = {'state': 'paused-error', 'error': MOVED, 'job_id': job + 1000}
    (data / 'photo-duplicate-status.json').write_text(json.dumps(other))
    with database.connection() as db:
        photos.ready(db, job)
    assert json.loads((data / 'photo-duplicate-status.json').read_text()) == other


def test_other_faults_on_a_restored_library_still_need_review(env, monkeypatch):  # noqa: F811
    config, data = configure_worker(env, monkeypatch)
    restored(config)
    job, _, _ = seed(config, jpeg(), 'faulty')
    record(job, state='paused-error', error='DiskError: destination disk offline', job_id=job)
    with database.connection() as db, pytest.raises(RuntimeError, match='requires review'):
        photos.ready(db, job)
    assert status_of(job)['state'] == 'paused-error'
