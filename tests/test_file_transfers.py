"""100 MiB boundaries, bounded streaming, safe cleanup and authenticated upload."""
import hashlib
import http.client
import io
import json
from pathlib import Path
import ssl
import sys
import tempfile
import unittest
from unittest.mock import Mock
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mac.runtime import activate_bridge
activate_bridge()
from mac.file_transfers import FileUploads, FILE_BYTES, CHUNK_BYTES
from mac.workspace_reader import WorkspaceReader
import test_link as support

THREAD = '00000000-0000-0000-0000-000000000001'
ATTACHMENT = '00000000-0000-0000-0000-000000000002'


class FileTransferTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(); self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name).resolve()
        self.uploads = FileUploads(self.root)

    def test_exact_100_mib_upload_uses_bounded_reads(self):
        source = self.root / 'large.bin'
        with source.open('wb') as stream: stream.truncate(FILE_BYTES)
        with source.open('rb') as stream:
            reader = Mock()
            def read(size):
                self.assertLessEqual(size, CHUNK_BYTES)
                return stream.read(size)
            reader.read.side_effect = read
            result = self.uploads.put_stream(THREAD, ATTACHMENT, source.name, reader, FILE_BYTES)
        self.assertEqual(result['size'], FILE_BYTES)
        self.assertEqual(Path(self.uploads.get(THREAD, ATTACHMENT)['localPath']).stat().st_size, FILE_BYTES)

    def test_over_limit_rejects_before_read_and_incomplete_upload_is_removed(self):
        reader = Mock()
        with self.assertRaises(ValueError): self.uploads.put_stream(THREAD, ATTACHMENT, 'large.bin', reader, FILE_BYTES + 1)
        reader.read.assert_not_called()
        with self.assertRaisesRegex(ValueError, '不完整'):
            self.uploads.put_stream(THREAD, ATTACHMENT, 'short.bin', io.BytesIO(b'part'), 10)
        self.assertEqual(list(self.uploads.root.glob('*/*.json')), [])
        self.assertEqual(list(self.uploads.root.rglob('*.part')), [])

    def test_retries_are_immutable_and_duplicate_content_is_reused(self):
        row = self.uploads.put(THREAD, ATTACHMENT, 'file.bin', b'original')
        self.assertEqual(self.uploads.put(THREAD, ATTACHMENT, 'file.bin', b'original'), row)
        with self.assertRaises(ValueError): self.uploads.put(THREAD, ATTACHMENT, 'file.bin', b'different')
        stored = self.uploads.get(THREAD, ATTACHMENT)
        self.assertEqual(Path(stored['localPath']).read_bytes(), b'original')

    def test_workspace_100_mib_import_and_short_transfer_cleanup(self):
        workspace = self.root / 'workspace'; workspace.mkdir()
        reader = WorkspaceReader(str(workspace))
        source = self.root / 'large.bin'
        with source.open('wb') as stream: stream.truncate(FILE_BYTES)
        with source.open('rb') as stream:
            self.assertEqual(reader.import_stream('', 'large.bin', stream, FILE_BYTES)['bytes'], FILE_BYTES)
        with self.assertRaises(ValueError): reader.import_stream('', 'too-large.bin', Mock(), FILE_BYTES + 1)
        with self.assertRaisesRegex(ValueError, '不完整'): reader.import_stream('', 'partial.bin', io.BytesIO(b'part'), 10)
        self.assertFalse((workspace / 'partial.bin').exists())


class UploadHTTPTests(unittest.TestCase):
    setUpClass = classmethod(support.HTTPTests.setUpClass.__func__)
    tearDownClass = classmethod(support.HTTPTests.tearDownClass.__func__)
    setUp, tearDown = support.HTTPTests.setUp, support.HTTPTests.tearDown
    request, login = support.HTTPTests.request, support.HTTPTests.login

    def test_file_backed_upload_larger_than_20_mib_and_csrf(self):
        uploads = FileUploads(Path(self.temp.name) / 'private')
        self.server.bridge.uploads = uploads
        self.server.bridge.store = Mock()
        self.login()
        _, auth, _ = self.request('/api/auth', headers={'Cookie': self.cookie})
        source = Path(self.temp.name) / 'input.bin'
        size = 32 * 1024 * 1024
        with source.open('wb') as stream: stream.truncate(size)
        route = '/api/sessions/' + THREAD + '/uploads?' + urlencode({'id': ATTACHMENT, 'name': 'input.bin'})
        context = ssl._create_unverified_context()
        def upload(csrf):
            connection = http.client.HTTPSConnection('127.0.0.1', self.server.server_port, context=context, timeout=10)
            try:
                connection.connect()
                self.assertEqual(hashlib.sha256(connection.sock.getpeercert(binary_form=True)).hexdigest(), self.server.pin)
                headers = {'Cookie': self.cookie, 'Origin': self.base, 'X-CSRF-Token': csrf,
                           'Content-Type': 'application/octet-stream', 'Content-Length': str(size)}
                with source.open('rb') as stream:
                    # Rejected requests need no body; the fixture uses one short
                    # connection to verify CSRF before any file is stored.
                    if not csrf:
                        connection.putrequest('POST', route)
                        for key, value in headers.items(): connection.putheader(key, value)
                        connection.endheaders()
                    else: connection.request('POST', route, body=stream, headers=headers)
                    response = connection.getresponse()
                    return response.status, json.loads(response.read())
            finally: connection.close()
        self.assertEqual(upload('')[0], 403)
        code, result = upload(auth['csrf'])
        self.assertEqual(code, 200); self.assertEqual(result['size'], size)
        self.assertEqual(Path(uploads.get(THREAD, ATTACHMENT)['localPath']).stat().st_size, size)
        self.server.bridge.store.get.assert_called_once_with(THREAD)
