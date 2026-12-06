"""Tests for multi-batch session uploads and configurable upload limits.

Run with:  python -m unittest discover -s tests
"""

import io
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import uuid
import zipfile
from unittest import mock

from PIL import Image

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import app as app_module  # noqa: E402


def make_test_image_bytes(fmt='JPEG', size=(320, 240), color=(60, 120, 200)):
    """Create valid encoded image bytes in memory."""
    mode = 'RGBA' if fmt == 'PNG' else 'RGB'
    img = Image.new(mode, size, color)
    for x in range(0, size[0], 8):
        for y in range(0, size[1], 8):
            img.putpixel((x, y), ((x * 7) % 256, (y * 13) % 256, ((x + y) * 5) % 256))
    buf = io.BytesIO()
    if fmt == 'JPEG':
        img.save(buf, format='JPEG', quality=92)
    else:
        img.save(buf, format='PNG')
    return buf.getvalue()


class EnvConfigTests(unittest.TestCase):

    def test_defaults_are_5gb_session_and_500mb_request(self):
        self.assertEqual(app_module.DEFAULT_MAX_SESSION_MB, 5120)
        self.assertEqual(app_module.DEFAULT_MAX_REQUEST_MB, 500)

    def test_parse_positive_int_env(self):
        with mock.patch.dict(os.environ, {'TEST_LIMIT_MB': '10240'}):
            self.assertEqual(app_module._parse_positive_int_env('TEST_LIMIT_MB', 5120), 10240)

        with mock.patch.dict(os.environ, {'TEST_LIMIT_MB': ''}):
            self.assertEqual(app_module._parse_positive_int_env('TEST_LIMIT_MB', 5120), 5120)

        for invalid in ('0', '-50', 'abc'):
            with self.subTest(invalid=invalid):
                with mock.patch.dict(os.environ, {'TEST_LIMIT_MB': invalid}):
                    self.assertEqual(app_module._parse_positive_int_env('TEST_LIMIT_MB', 5120), 5120)

    def test_format_bytes_limit(self):
        self.assertEqual(app_module._format_bytes_limit(5 * 1024 ** 3), '5 GB')
        self.assertEqual(app_module._format_bytes_limit(500 * 1024 ** 2), '500 MB')
        self.assertEqual(app_module._format_bytes_limit(250 * 1024), '250 KB')


class MultiBatchUploadTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.jpg_bytes = make_test_image_bytes('JPEG')
        cls.png_bytes = make_test_image_bytes('PNG')

    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix='pycompress-limit-test-')
        self.upload_dir = os.path.join(self.tmp_dir, 'uploads')
        self.output_dir = os.path.join(self.tmp_dir, 'output')
        os.makedirs(self.upload_dir, exist_ok=True)
        os.makedirs(self.output_dir, exist_ok=True)

        self.orig_upload = app_module.app.config['UPLOAD_FOLDER']
        self.orig_output = app_module.app.config['OUTPUT_FOLDER']
        self.orig_max_session = app_module.app.config['MAX_SESSION_BYTES']
        self.orig_max_content = app_module.app.config['MAX_CONTENT_LENGTH']

        app_module.app.config['UPLOAD_FOLDER'] = self.upload_dir
        app_module.app.config['OUTPUT_FOLDER'] = self.output_dir
        app_module.app.config['MAX_SESSION_BYTES'] = 5 * 1024 * 1024 * 1024
        app_module.app.config['MAX_CONTENT_LENGTH'] = 500 * 1024 * 1024

        self.client = app_module.app.test_client()

    def tearDown(self):
        app_module.app.config['UPLOAD_FOLDER'] = self.orig_upload
        app_module.app.config['OUTPUT_FOLDER'] = self.orig_output
        app_module.app.config['MAX_SESSION_BYTES'] = self.orig_max_session
        app_module.app.config['MAX_CONTENT_LENGTH'] = self.orig_max_content
        app_module.sessions.clear()
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_index_injects_configured_limits(self):
        app_module.app.config['MAX_SESSION_BYTES'] = 8 * 1024 * 1024 * 1024
        app_module.app.config['MAX_CONTENT_LENGTH'] = 250 * 1024 * 1024
        resp = self.client.get('/')
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn(f'const MAX_SESSION_BYTES = {8 * 1024 * 1024 * 1024};', html)
        self.assertIn(f'const MAX_REQUEST_BYTES = {250 * 1024 * 1024};', html)

    def test_multi_batch_appends_to_same_session_and_zips_all_files(self):
        # Batch 1 creates the session
        r1 = self.client.post(
            '/upload',
            data={
                'target_kb': '100',
                'output_format': 'webp',
                'files[]': [(io.BytesIO(self.jpg_bytes), 'first.jpg')],
            },
            content_type='multipart/form-data',
        )
        self.assertEqual(r1.status_code, 200)
        d1 = r1.get_json()
        session_id = d1['session_id']
        self.assertEqual(d1['processed_count'], 1)

        # Simulate Batch 2 landing on a different Gunicorn worker (empty in-memory sessions)
        app_module.sessions.clear()

        # Batch 2 appends to the existing session
        r2 = self.client.post(
            '/upload',
            data={
                'target_kb': '100',
                'output_format': 'webp',
                'session_id': session_id,
                'files[]': [
                    (io.BytesIO(self.png_bytes), 'second.png'),
                    (io.BytesIO(self.jpg_bytes), 'third.jpg'),
                ],
            },
            content_type='multipart/form-data',
        )
        self.assertEqual(r2.status_code, 200)
        d2 = r2.get_json()
        self.assertEqual(d2['session_id'], session_id)
        self.assertEqual(d2['processed_count'], 2)

        # Single file downloads work across both batches
        for fname in ('first.webp', 'second.webp', 'third.webp'):
            dl = self.client.get(f'/download/{session_id}/{fname}')
            self.assertEqual(dl.status_code, 200)
            dl.close()

        # ZIP download includes all 3 compressed images and leaves no temp archive on disk
        zip_resp = self.client.get(f'/download/{session_id}')
        self.assertEqual(zip_resp.status_code, 200)
        zip_bytes = zip_resp.get_data()
        zip_resp.close()

        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            self.assertEqual(sorted(zf.namelist()), ['first.webp', 'second.webp', 'third.webp'])

        upload_entries = os.listdir(os.path.join(self.upload_dir, session_id))
        self.assertFalse(any(name.endswith('.zip') for name in upload_entries))

    def test_cross_batch_and_cross_extension_filename_collisions_resolved(self):
        # Batch 1 converts photo.png -> photo.jpg
        r1 = self.client.post(
            '/upload',
            data={
                'target_kb': '100',
                'output_format': 'jpeg',
                'files[]': [(io.BytesIO(self.png_bytes), 'photo.png')],
            },
            content_type='multipart/form-data',
        )
        self.assertEqual(r1.status_code, 200)
        d1 = r1.get_json()
        session_id = d1['session_id']
        self.assertEqual(d1['results'][0]['filename'], 'photo.jpg')

        # Batch 2 uploads photo.jpg and another photo.png -> photo_1.jpg and photo_2.jpg
        r2 = self.client.post(
            '/upload',
            data={
                'target_kb': '100',
                'output_format': 'jpeg',
                'session_id': session_id,
                'files[]': [
                    (io.BytesIO(self.jpg_bytes), 'photo.jpg'),
                    (io.BytesIO(self.png_bytes), 'photo.png'),
                ],
            },
            content_type='multipart/form-data',
        )
        self.assertEqual(r2.status_code, 200)
        d2 = r2.get_json()
        self.assertEqual([r['filename'] for r in d2['results']], ['photo_1.jpg', 'photo_2.jpg'])

        output_files = sorted(os.listdir(os.path.join(self.output_dir, session_id)))
        self.assertEqual(output_files, ['photo.jpg', 'photo_1.jpg', 'photo_2.jpg'])

    def test_session_size_limit_enforced_across_batches(self):
        img_size = len(self.jpg_bytes)
        # Allow up to 2 images total in a session, reject the 3rd
        app_module.app.config['MAX_SESSION_BYTES'] = int(img_size * 2.5)

        r1 = self.client.post(
            '/upload',
            data={
                'target_kb': '100',
                'files[]': [
                    (io.BytesIO(self.jpg_bytes), 'a.jpg'),
                    (io.BytesIO(self.jpg_bytes), 'b.jpg'),
                ],
            },
            content_type='multipart/form-data',
        )
        self.assertEqual(r1.status_code, 200)
        session_id = r1.get_json()['session_id']

        # Batch 2 pushes cumulative session upload size past MAX_SESSION_BYTES
        r2 = self.client.post(
            '/upload',
            data={
                'target_kb': '100',
                'session_id': session_id,
                'files[]': [(io.BytesIO(self.jpg_bytes), 'c.jpg')],
            },
            content_type='multipart/form-data',
        )
        self.assertEqual(r2.status_code, 413)
        self.assertIn('limit', r2.get_json()['error'].lower())

        # Batch 1 outputs are preserved intact
        output_files = sorted(os.listdir(os.path.join(self.output_dir, session_id)))
        self.assertEqual(output_files, ['a.webp', 'b.webp'])

    def test_new_session_exceeding_limit_leaves_no_orphan_folders(self):
        app_module.app.config['MAX_SESSION_BYTES'] = len(self.jpg_bytes) - 1

        resp = self.client.post(
            '/upload',
            data={
                'target_kb': '100',
                'files[]': [(io.BytesIO(self.jpg_bytes), 'too_big.jpg')],
            },
            content_type='multipart/form-data',
        )
        self.assertEqual(resp.status_code, 413)
        self.assertEqual(os.listdir(self.upload_dir), [])
        self.assertEqual(os.listdir(self.output_dir), [])

    def test_single_request_content_length_limit_returns_413(self):
        app_module.app.config['MAX_CONTENT_LENGTH'] = 1024  # 1 KB
        resp = self.client.post(
            '/upload',
            data={
                'target_kb': '100',
                'files[]': [(io.BytesIO(self.jpg_bytes), 'oversized_req.jpg')],
            },
            content_type='multipart/form-data',
        )
        self.assertEqual(resp.status_code, 413)
        self.assertIn('single-request', resp.get_json()['error'])

    def test_invalid_or_missing_session_id_rejected(self):
        bad_resp = self.client.post(
            '/upload',
            data={
                'target_kb': '100',
                'session_id': '../evil',
                'files[]': [(io.BytesIO(self.jpg_bytes), 'a.jpg')],
            },
            content_type='multipart/form-data',
        )
        self.assertEqual(bad_resp.status_code, 400)

        missing_uuid = str(uuid.uuid4())
        missing_resp = self.client.post(
            '/upload',
            data={
                'target_kb': '100',
                'session_id': missing_uuid,
                'files[]': [(io.BytesIO(self.jpg_bytes), 'a.jpg')],
            },
            content_type='multipart/form-data',
        )
        self.assertEqual(missing_resp.status_code, 404)

    def test_concurrent_overlapping_appends_do_not_overwrite_outputs(self):
        # Create session first with a seed image
        init_resp = self.client.post(
            '/upload',
            data={
                'target_kb': '100',
                'output_format': 'jpeg',
                'files[]': [(io.BytesIO(self.jpg_bytes), 'seed.jpg')],
            },
            content_type='multipart/form-data',
        )
        self.assertEqual(init_resp.status_code, 200)
        session_id = init_resp.get_json()['session_id']

        entered_first = threading.Event()
        release_first = threading.Event()
        real_compress = app_module.compress_to_target_size
        call_lock = threading.Lock()
        first_call = [True]

        def synchronized_compress(*args, **kwargs):
            is_first = False
            with call_lock:
                if first_call[0]:
                    first_call[0] = False
                    is_first = True
            if is_first:
                entered_first.set()
                release_first.wait(timeout=5)
            return real_compress(*args, **kwargs)

        responses = []

        def upload_in_thread(img_bytes, filename):
            client = app_module.app.test_client()
            resp = client.post(
                '/upload',
                data={
                    'target_kb': '100',
                    'output_format': 'jpeg',
                    'session_id': session_id,
                    'files[]': [(io.BytesIO(img_bytes), filename)],
                },
                content_type='multipart/form-data',
            )
            responses.append((resp.status_code, resp.get_json()))

        with mock.patch.object(app_module, 'compress_to_target_size', side_effect=synchronized_compress):
            t1 = threading.Thread(target=upload_in_thread, args=(self.png_bytes, 'photo.png'))
            t2 = threading.Thread(target=upload_in_thread, args=(self.jpg_bytes, 'photo.jpg'))
            t1.start()
            self.assertTrue(entered_first.wait(timeout=5))

            # While t1 is mid-compression (after releasing _session_lock), start t2
            t2.start()
            t2.join(timeout=5)
            release_first.set()
            t1.join(timeout=5)

        self.assertEqual(len(responses), 2)
        for status, payload in responses:
            self.assertEqual(status, 200)
            self.assertEqual(payload['processed_count'], 1)

        assigned_names = sorted(payload['results'][0]['filename'] for _, payload in responses)
        self.assertEqual(assigned_names, ['photo.jpg', 'photo_1.jpg'])

        out_dir = os.path.join(self.output_dir, session_id)
        self.assertEqual(sorted(os.listdir(out_dir)), ['photo.jpg', 'photo_1.jpg', 'seed.jpg'])
        for name in ('photo.jpg', 'photo_1.jpg', 'seed.jpg'):
            self.assertGreater(os.path.getsize(os.path.join(out_dir, name)), 0)

    def test_batch_mode_keeps_session_on_initial_decode_failures_while_legacy_returns_400(self):
        # Legacy mode (no batch_mode): initial decode failure returns 400 and cleans up session
        legacy_resp = self.client.post(
            '/upload',
            data={
                'target_kb': '100',
                'files[]': [(io.BytesIO(b'not-an-image'), 'broken.jpg')],
            },
            content_type='multipart/form-data',
        )
        self.assertEqual(legacy_resp.status_code, 400)
        self.assertEqual(os.listdir(self.upload_dir), [])
        self.assertEqual(os.listdir(self.output_dir), [])

        # Multi-batch mode (batch_mode=1): Batch 1 with only decode failures returns 200 + session_id
        b1 = self.client.post(
            '/upload',
            data={
                'target_kb': '100',
                'batch_mode': '1',
                'files[]': [(io.BytesIO(b'not-an-image'), 'broken.jpg')],
            },
            content_type='multipart/form-data',
        )
        self.assertEqual(b1.status_code, 200)
        d1 = b1.get_json()
        session_id = d1['session_id']
        self.assertEqual(d1['processed_count'], 0)
        self.assertFalse(d1['results'][0]['success'])
        # Ensure failed placeholder was removed from output_dir
        self.assertEqual(os.listdir(os.path.join(self.output_dir, session_id)), [])

        # Batch 2 succeeds using that session_id
        b2 = self.client.post(
            '/upload',
            data={
                'target_kb': '100',
                'batch_mode': '1',
                'session_id': session_id,
                'files[]': [(io.BytesIO(self.jpg_bytes), 'valid.jpg')],
            },
            content_type='multipart/form-data',
        )
        self.assertEqual(b2.status_code, 200)
        self.assertEqual(b2.get_json()['processed_count'], 1)

        zip_resp = self.client.get(f'/download/{session_id}')
        self.assertEqual(zip_resp.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(zip_resp.get_data())) as zf:
            self.assertEqual(zf.namelist(), ['valid.webp'])
        zip_resp.close()

    def test_cleanup_skips_locked_active_session_and_deletes_when_unlocked(self):
        r1 = self.client.post(
            '/upload',
            data={
                'target_kb': '100',
                'files[]': [(io.BytesIO(self.jpg_bytes), 'active.jpg')],
            },
            content_type='multipart/form-data',
        )
        self.assertEqual(r1.status_code, 200)
        session_id = r1.get_json()['session_id']

        upload_path = os.path.join(self.upload_dir, session_id)
        output_path = os.path.join(self.output_dir, session_id)
        two_hours_ago = time.time() - 7200
        os.utime(upload_path, (two_hours_ago, two_hours_ago))
        os.utime(output_path, (two_hours_ago, two_hours_ago))

        # While an append holds _session_lock, cleanup_old_sessions must not delete it
        with app_module._session_lock(self.upload_dir, session_id):
            app_module._last_cleanup_time = -app_module._CLEANUP_INTERVAL_SECONDS
            app_module.cleanup_old_sessions(max_age_hours=1)
            self.assertTrue(os.path.isdir(upload_path))
            self.assertTrue(os.path.isdir(output_path))

        # Once unlocked, cleanup_old_sessions removes both directories cleanly
        app_module._last_cleanup_time = -app_module._CLEANUP_INTERVAL_SECONDS
        app_module.cleanup_old_sessions(max_age_hours=1)
        self.assertFalse(os.path.exists(upload_path))
        self.assertFalse(os.path.exists(output_path))

        # Appending to the now-expired session returns 404 cleanly
        late_append = self.client.post(
            '/upload',
            data={
                'target_kb': '100',
                'session_id': session_id,
                'files[]': [(io.BytesIO(self.jpg_bytes), 'late.jpg')],
            },
            content_type='multipart/form-data',
        )
        self.assertEqual(late_append.status_code, 404)

    def test_session_used_bytes_excludes_skipped_extensions_and_failed_decodes(self):
        resp = self.client.post(
            '/upload',
            data={
                'target_kb': '100',
                'batch_mode': '1',
                'files[]': [
                    (io.BytesIO(b'x' * 5000), 'ignored.jfif'),
                    (io.BytesIO(b'corrupt-data'), 'corrupt.jpg'),
                    (io.BytesIO(self.jpg_bytes), 'valid.jpg'),
                ],
            },
            content_type='multipart/form-data',
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data['processed_count'], 1)
        self.assertEqual(data['session_used_bytes'], len(self.jpg_bytes))

    def test_retrying_committed_batch_id_replays_without_duplicating_or_exceeding_quota(self):
        # Set quota to fit exactly 2 images so a duplicate upload of Batch 2 would fail with 413
        app_module.app.config['MAX_SESSION_BYTES'] = len(self.jpg_bytes) * 2

        r1 = self.client.post(
            '/upload',
            data={
                'target_kb': '100',
                'batch_mode': '1',
                'batch_id': str(uuid.uuid4()),
                'files[]': [(io.BytesIO(self.jpg_bytes), 'a.jpg')],
            },
            content_type='multipart/form-data',
        )
        self.assertEqual(r1.status_code, 200)
        session_id = r1.get_json()['session_id']

        batch2_id = str(uuid.uuid4())
        r2 = self.client.post(
            '/upload',
            data={
                'target_kb': '100',
                'batch_mode': '1',
                'session_id': session_id,
                'batch_id': batch2_id,
                'files[]': [(io.BytesIO(self.jpg_bytes), 'b.jpg')],
            },
            content_type='multipart/form-data',
        )
        self.assertEqual(r2.status_code, 200)
        d2 = r2.get_json()
        self.assertEqual(d2['session_used_bytes'], len(self.jpg_bytes) * 2)

        # Simulate network drop after commit: retry exact same batch_id at 100% session quota
        retry = self.client.post(
            '/upload',
            data={
                'target_kb': '100',
                'batch_mode': '1',
                'session_id': session_id,
                'batch_id': batch2_id,
                'files[]': [(io.BytesIO(self.jpg_bytes), 'b.jpg')],
            },
            content_type='multipart/form-data',
        )
        self.assertEqual(retry.status_code, 200)
        d_retry = retry.get_json()
        self.assertEqual(d_retry['results'], d2['results'])
        self.assertEqual(d_retry['session_used_bytes'], len(self.jpg_bytes) * 2)

        # No duplicate b_1.webp created
        output_files = sorted(os.listdir(os.path.join(self.output_dir, session_id)))
        self.assertEqual(output_files, ['a.webp', 'b.webp'])

        # Invalid batch_id is rejected with 400
        bad_batch = self.client.post(
            '/upload',
            data={
                'target_kb': '100',
                'session_id': session_id,
                'batch_id': '../bad',
                'files[]': [(io.BytesIO(self.jpg_bytes), 'c.jpg')],
            },
            content_type='multipart/form-data',
        )
        self.assertEqual(bad_batch.status_code, 400)

    def test_activity_lease_protects_session_from_expiry_and_manual_cleanup_during_compression(self):
        init_resp = self.client.post(
            '/upload',
            data={
                'target_kb': '100',
                'files[]': [(io.BytesIO(self.jpg_bytes), 'seed.jpg')],
            },
            content_type='multipart/form-data',
        )
        self.assertEqual(init_resp.status_code, 200)
        session_id = init_resp.get_json()['session_id']
        upload_path = os.path.join(self.upload_dir, session_id)
        output_path = os.path.join(self.output_dir, session_id)

        entered_compress = threading.Event()
        release_compress = threading.Event()
        real_compress = app_module.compress_to_target_size

        def paused_compress(*args, **kwargs):
            entered_compress.set()
            release_compress.wait(timeout=5)
            return real_compress(*args, **kwargs)

        append_result = []
        cleanup_done = threading.Event()
        cleanup_status = []

        def run_append():
            client = app_module.app.test_client()
            resp = client.post(
                '/upload',
                data={
                    'target_kb': '100',
                    'session_id': session_id,
                    'files[]': [(io.BytesIO(self.jpg_bytes), 'second.jpg')],
                },
                content_type='multipart/form-data',
            )
            append_result.append((resp.status_code, resp.get_json()))

        def run_manual_cleanup():
            client = app_module.app.test_client()
            resp = client.post(f'/cleanup/{session_id}')
            cleanup_status.append(resp.status_code)
            cleanup_done.set()

        with mock.patch.object(app_module, 'compress_to_target_size', side_effect=paused_compress):
            t_append = threading.Thread(target=run_append)
            t_append.start()
            self.assertTrue(entered_compress.wait(timeout=5))

            # Even if folder mtimes are expired, cleanup_old_sessions must honor the active lease
            two_hours_ago = time.time() - 7200
            os.utime(upload_path, (two_hours_ago, two_hours_ago))
            os.utime(output_path, (two_hours_ago, two_hours_ago))
            app_module._last_cleanup_time = -app_module._CLEANUP_INTERVAL_SECONDS
            app_module.cleanup_old_sessions(max_age_hours=1)
            self.assertTrue(os.path.isdir(upload_path))
            self.assertTrue(os.path.isdir(output_path))

            # Manual /cleanup/<session_id> must wait until compression finishes
            t_cleanup = threading.Thread(target=run_manual_cleanup)
            t_cleanup.start()
            self.assertFalse(cleanup_done.wait(timeout=0.15))

            # Release compression: append commits cleanly, then manual cleanup completes
            release_compress.set()
            t_append.join(timeout=5)
            t_cleanup.join(timeout=5)

        self.assertEqual(len(append_result), 1)
        self.assertEqual(append_result[0][0], 200)
        self.assertEqual(append_result[0][1]['processed_count'], 1)
        self.assertEqual(cleanup_status, [200])
        self.assertFalse(os.path.exists(upload_path))
        self.assertFalse(os.path.exists(output_path))

    def test_first_batch_retry_without_session_id_recovers_committed_session(self):
        first_batch_id = str(uuid.uuid4())
        r1 = self.client.post(
            '/upload',
            data={
                'target_kb': '100',
                'batch_mode': '1',
                'batch_id': first_batch_id,
                'files[]': [(io.BytesIO(self.jpg_bytes), 'first.jpg')],
            },
            content_type='multipart/form-data',
        )
        self.assertEqual(r1.status_code, 200)
        d1 = r1.get_json()
        session_id = d1['session_id']

        # Retry exact same first batch WITHOUT session_id (response was lost)
        retry = self.client.post(
            '/upload',
            data={
                'target_kb': '100',
                'batch_mode': '1',
                'batch_id': first_batch_id,
                'files[]': [(io.BytesIO(self.jpg_bytes), 'first.jpg')],
            },
            content_type='multipart/form-data',
        )
        self.assertEqual(retry.status_code, 200)
        d_retry = retry.get_json()
        self.assertEqual(d_retry['session_id'], session_id)
        self.assertEqual(d_retry['results'], d1['results'])
        # Only a single session directory was created
        self.assertEqual(os.listdir(self.upload_dir), [session_id])

        # Reconciliation endpoint GET /batch/<batch_id> works both without and with session_id
        status_no_sid = self.client.get(f'/batch/{first_batch_id}')
        self.assertEqual(status_no_sid.status_code, 200)
        self.assertEqual(status_no_sid.get_json()['session_id'], session_id)

        status_with_sid = self.client.get(f'/batch/{first_batch_id}?session_id={session_id}')
        self.assertEqual(status_with_sid.status_code, 200)
        self.assertEqual(status_with_sid.get_json()['results'], d1['results'])

        unknown = self.client.get(f'/batch/{uuid.uuid4()}')
        self.assertEqual(unknown.status_code, 404)

    def test_all_skipped_batch_continues_in_batch_mode_and_returns_400_in_legacy(self):
        legacy = self.client.post(
            '/upload',
            data={
                'target_kb': '100',
                'files[]': [(io.BytesIO(b'jfif-bytes'), 'photo.jfif')],
            },
            content_type='multipart/form-data',
        )
        self.assertEqual(legacy.status_code, 400)

        b1 = self.client.post(
            '/upload',
            data={
                'target_kb': '100',
                'batch_mode': '1',
                'batch_id': str(uuid.uuid4()),
                'files[]': [(io.BytesIO(b'jfif-bytes'), 'photo.jfif')],
            },
            content_type='multipart/form-data',
        )
        self.assertEqual(b1.status_code, 200)
        d1 = b1.get_json()
        session_id = d1['session_id']
        self.assertEqual(d1['processed_count'], 0)
        self.assertEqual(len(d1['results']), 1)
        self.assertFalse(d1['results'][0]['success'])
        self.assertEqual(d1['session_used_bytes'], 0)

        b2 = self.client.post(
            '/upload',
            data={
                'target_kb': '100',
                'batch_mode': '1',
                'session_id': session_id,
                'batch_id': str(uuid.uuid4()),
                'files[]': [(io.BytesIO(self.jpg_bytes), 'valid.jpg')],
            },
            content_type='multipart/form-data',
        )
        self.assertEqual(b2.status_code, 200)
        self.assertEqual(b2.get_json()['processed_count'], 1)

    def test_file_lock_mutual_exclusion_without_fcntl(self):
        lock_path = os.path.join(self.tmp_dir, 'no_fcntl.lock')
        with mock.patch.object(app_module, 'fcntl', None):
            with app_module._file_lock(lock_path, blocking=True) as outer:
                self.assertTrue(outer)
                with app_module._file_lock(lock_path, blocking=False) as inner:
                    self.assertFalse(inner)

    def test_cleanup_does_not_delete_other_sessions_first_batch_mapping(self):
        shared_batch_id = str(uuid.uuid4())
        # Session A owns first-batch mapping for shared_batch_id
        ra = self.client.post(
            '/upload',
            data={
                'target_kb': '100',
                'batch_mode': '1',
                'batch_id': shared_batch_id,
                'files[]': [(io.BytesIO(self.jpg_bytes), 'a.jpg')],
            },
            content_type='multipart/form-data',
        )
        self.assertEqual(ra.status_code, 200)
        session_a = ra.get_json()['session_id']

        # Session B is created independently, then appends reusing shared_batch_id
        rb1 = self.client.post(
            '/upload',
            data={
                'target_kb': '100',
                'batch_mode': '1',
                'batch_id': str(uuid.uuid4()),
                'files[]': [(io.BytesIO(self.jpg_bytes), 'b1.jpg')],
            },
            content_type='multipart/form-data',
        )
        self.assertEqual(rb1.status_code, 200)
        session_b = rb1.get_json()['session_id']

        rb2 = self.client.post(
            '/upload',
            data={
                'target_kb': '100',
                'batch_mode': '1',
                'session_id': session_b,
                'batch_id': shared_batch_id,
                'files[]': [(io.BytesIO(self.jpg_bytes), 'b2.jpg')],
            },
            content_type='multipart/form-data',
        )
        self.assertEqual(rb2.status_code, 200)

        # Cleaning Session B must NOT remove Session A's global first-batch mapping
        clean_b = self.client.post(f'/cleanup/{session_b}')
        self.assertEqual(clean_b.status_code, 200)

        # Retrying shared_batch_id without session_id still recovers Session A
        retry_a = self.client.post(
            '/upload',
            data={
                'target_kb': '100',
                'batch_mode': '1',
                'batch_id': shared_batch_id,
                'files[]': [(io.BytesIO(self.jpg_bytes), 'a.jpg')],
            },
            content_type='multipart/form-data',
        )
        self.assertEqual(retry_a.status_code, 200)
        self.assertEqual(retry_a.get_json()['session_id'], session_a)
        self.assertEqual(os.listdir(self.upload_dir), [session_a])

    def test_long_255_byte_jpg_name_converted_to_webp_fits_filesystem_limit(self):
        long_name = ('a' * 251) + '.jpg'  # 255 bytes as .jpg, would be 256 bytes as .webp
        self.assertEqual(len(long_name.encode('utf-8')), 255)

        resp = self.client.post(
            '/upload',
            data={
                'target_kb': '100',
                'output_format': 'webp',
                'files[]': [
                    (io.BytesIO(self.jpg_bytes), long_name),
                    (io.BytesIO(self.jpg_bytes), long_name),
                ],
            },
            content_type='multipart/form-data',
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data['processed_count'], 2)
        names = [r['filename'] for r in data['results']]
        self.assertEqual(len(set(names)), 2)
        for name in names:
            self.assertTrue(name.endswith('.webp'))
            self.assertLessEqual(len(name.encode('utf-8')), 255)

    def test_mkstemp_failure_is_handled_per_file_and_cleans_up_staged_files(self):
        real_mkstemp = tempfile.mkstemp

        def failing_tmp_out(*args, **kwargs):
            if kwargs.get('prefix') == '.tmp_out_':
                raise OSError('No space left on device')
            return real_mkstemp(*args, **kwargs)

        with mock.patch.object(app_module.tempfile, 'mkstemp', side_effect=failing_tmp_out):
            resp = self.client.post(
                '/upload',
                data={
                    'target_kb': '100',
                    'batch_mode': '1',
                    'batch_id': str(uuid.uuid4()),
                    'files[]': [(io.BytesIO(self.jpg_bytes), 'a.jpg')],
                },
                content_type='multipart/form-data',
            )

        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        session_id = data['session_id']
        self.assertEqual(data['processed_count'], 0)
        self.assertFalse(data['results'][0]['success'])
        self.assertIn('No space left on device', data['results'][0]['error'])
        self.assertEqual(data['session_used_bytes'], 0)
        # Source file and reserved output placeholder were both removed
        self.assertEqual(os.listdir(os.path.join(self.output_dir, session_id)), [])
        non_hidden_uploads = [
            f for f in os.listdir(os.path.join(self.upload_dir, session_id)) if not f.startswith('.')
        ]
        self.assertEqual(non_hidden_uploads, [])

    def test_cleanup_preserves_stable_striped_lock_inodes(self):
        first_batch_id = str(uuid.uuid4())
        resp = self.client.post(
            '/upload',
            data={
                'target_kb': '100',
                'batch_mode': '1',
                'batch_id': first_batch_id,
                'files[]': [(io.BytesIO(self.jpg_bytes), 'a.jpg')],
            },
            content_type='multipart/form-data',
        )
        self.assertEqual(resp.status_code, 200)
        session_id = resp.get_json()['session_id']

        first_lock = app_module._stripe_lock_path(self.upload_dir, 'first', first_batch_id)
        batch_lock = app_module._stripe_lock_path(self.upload_dir, 'batch', f'{session_id}:{first_batch_id}')
        session_lock = app_module._stripe_lock_path(self.upload_dir, 'session', session_id)
        inodes_before = {p: os.stat(p).st_ino for p in (first_lock, batch_lock, session_lock)}

        clean = self.client.post(f'/cleanup/{session_id}')
        self.assertEqual(clean.status_code, 200)

        # All striped lock files still exist with identical inodes (never unlinked)
        inodes_after = {p: os.stat(p).st_ino for p in (first_lock, batch_lock, session_lock)}
        self.assertEqual(inodes_before, inodes_after)


if __name__ == '__main__':
    unittest.main()
