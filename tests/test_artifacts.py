"""Large downloads retain per-chat allowlists and bounded server writes."""
import hashlib
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mac.runtime import activate_bridge
activate_bridge()
from mac.artifacts import artifact_paths
from mac.file_transfers import FILE_BYTES
import test_link as support


class ArtifactPathsTests(unittest.TestCase):
    def test_large_reference_is_available_but_outside_paths_and_links_are_not(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            workspace = root / 'workspace'; workspace.mkdir()
            large = workspace / 'large file.bin'
            with large.open('wb') as stream: stream.truncate(128 * 1024 * 1024)
            secret = root / 'outside.txt'; secret.write_text('private')
            (workspace / 'escape.txt').symlink_to(secret)
            text = '\n'.join('[file](<' + str(path) + '>)' for path in
                             (large, secret, workspace / 'escape.txt', workspace / 'missing'))
            state = {'cwd': str(workspace), 'turns': [{'items': [{'type': 'agentMessage', 'text': text}]}]}
            files = artifact_paths(state, root / 'codex')
            self.assertEqual([row['path'] for row in files.values()], [large])
            self.assertEqual(next(iter(files)), hashlib.sha256(str(large).encode()).hexdigest())


class DownloadHTTPTests(unittest.TestCase):
    setUpClass = classmethod(support.HTTPTests.setUpClass.__func__)
    tearDownClass = classmethod(support.HTTPTests.tearDownClass.__func__)
    setUp, tearDown = support.HTTPTests.setUp, support.HTTPTests.tearDown
    request, login = support.HTTPTests.request, support.HTTPTests.login

    def test_64_mib_download_auth_and_complete_bytes_without_read_bytes(self):
        path = Path(self.temp.name) / 'large.bin'
        with path.open('wb') as stream:
            stream.write(b'prefix'); stream.seek(64 * 1024 * 1024); stream.write(b'suffix')
        self.server.bridge.artifact = Mock(return_value={'path': path, 'name': '大文件.bin', 'image': False})
        route = '/api/sessions/00000000-0000-0000-0000-000000000001/files/' + 'a' * 64
        self.assertEqual(self.request(route)[0], 401)
        self.server.bridge.artifact.assert_not_called()
        self.login()
        with patch.object(Path, 'read_bytes', side_effect=AssertionError('Whole-file buffering')):
            code, data, headers = self.request(route, headers={'Cookie': self.cookie})
        self.assertEqual(code, 200)
        self.assertEqual(len(data), 64 * 1024 * 1024 + 6)
        self.assertEqual(data[:6], b'prefix'); self.assertEqual(data[-6:], b'suffix')
        self.assertEqual(int(headers['Content-Length']), len(data))
        self.assertIn('filename*=UTF-8', headers['Content-Disposition'])
        with path.open('wb') as stream: stream.truncate(FILE_BYTES + 1)
        code, error, _ = self.request(route, headers={'Cookie': self.cookie})
        self.assertEqual(code, 413); self.assertIn('100 MiB', error['error'])
        self.server.bridge.artifact.side_effect = KeyError('missing')
        code, error, _ = self.request(route, headers={'Cookie': self.cookie})
        self.assertEqual(code, 404)
        self.assertEqual(error['error'], '文件不存在或不属于此会话')
