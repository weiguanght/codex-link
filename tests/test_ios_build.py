"""Exercise native build ABI selection with isolated fake tools, not user state."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'scripts/build-ios-latex.sh'
FAKE_TOOL = r'''
import json, os
from pathlib import Path
import sys
name = Path(sys.argv[0]).name
args = sys.argv[1:]
with open(os.environ['MOCK_TOOL_LOG'], 'a') as stream:
    stream.write(json.dumps({'tool': name, 'args': args,
                             'bootstrap': os.environ.get('RUSTC_BOOTSTRAP')}) + '\n')
if name == 'cargo':
    sys.exit(int(os.environ.get('MOCK_CARGO_STATUS', '0')))
if args[:2] == ['lipo', '-archs']:
    target = Path(args[-1]).parts[-3]
    arch = {'aarch64-apple-ios': 'arm64', 'aarch64-apple-ios-sim': 'arm64',
            'x86_64-apple-ios': 'x86_64'}[target]
    print(os.environ.get('MOCK_LIBRARY_ARCHS', arch))
elif args[:2] == ['lipo', '-create']:
    Path(args[args.index('-output') + 1]).write_bytes(b'mock native archive')
else:
    sys.exit('Unexpected mock command: ' + repr(args))
'''


class IOSNativeBuildTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.folder = Path(self.temporary.name)
        self.bin = self.folder / 'bin'
        self.bin.mkdir()
        self.output = self.folder / 'derived'
        self.output.mkdir()
        self.log = self.folder / 'tools.jsonl'
        for name in ('cargo', 'xcrun'):
            tool = self.bin / name
            tool.write_text('#!' + sys.executable + '\n' + FAKE_TOOL)
            tool.chmod(0o755)

    def build(self, platform, archs, **overrides):
        environment = dict(os.environ, PATH=str(self.bin) + ':/usr/bin:/bin',
                           PLATFORM_NAME=platform, ARCHS=archs,
                           DERIVED_FILE_DIR=str(self.output), MOCK_TOOL_LOG=str(self.log))
        environment.pop('RUSTC_BOOTSTRAP', None)
        environment.update(overrides)
        return subprocess.run(['/bin/bash', str(SCRIPT)], env=environment,
                              cwd=self.folder, text=True, capture_output=True, timeout=10)

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def test_supported_device_and_simulator_targets(self):
        for platform, arch, target in (
            ('iphoneos', 'arm64', 'aarch64-apple-ios'),
            ('iphonesimulator', 'arm64', 'aarch64-apple-ios-sim'),
            ('iphonesimulator', 'x86_64', 'x86_64-apple-ios'),
        ):
            with self.subTest(platform=platform, arch=arch):
                self.log.unlink(missing_ok=True)
                result = self.build(platform, arch)
                self.assertEqual(result.returncode, 0, result.stderr)
                cargo = next(call for call in self.calls() if call['tool'] == 'cargo')
                args = cargo['args']
                self.assertEqual(args[args.index('--target') + 1], target)
                for flag in ('--locked', '--release', '--no-default-features'):
                    self.assertIn(flag, args)
                self.assertIsNone(cargo['bootstrap'])
                self.assertFalse(any('build-std' in arg for arg in args))
                self.assertEqual((self.output / 'libios_latex.a').read_bytes(), b'mock native archive')

    def test_fat_simulator_validates_each_slice(self):
        result = self.build('iphonesimulator', 'arm64 x86_64')
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        self.assertEqual(sum(call['tool'] == 'cargo' for call in calls), 2)
        self.assertEqual(sum(call['args'][:2] == ['lipo', '-archs'] for call in calls), 2)
        self.assertEqual(calls[-1]['args'][:2], ['lipo', '-create'])

    def test_experimental_arm64e_is_rejected_before_tool_invocation(self):
        result = self.build('iphoneos', 'arm64e')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('ARCHS=arm64', result.stderr)
        self.assertEqual(self.calls(), [])
        self.assertFalse((self.output / 'libios_latex.a').exists())

    def test_mixed_device_abis_are_rejected_before_any_slice_build(self):
        result = self.build('iphoneos', 'arm64 arm64e')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('ARCHS=arm64', result.stderr)
        self.assertEqual(self.calls(), [])

    def test_unsupported_architecture_is_rejected(self):
        result = self.build('iphoneos', 'x86_64')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('does not support', result.stderr)
        self.assertEqual(self.calls(), [])

    def test_mismatched_library_is_not_published(self):
        previous = self.output / 'libios_latex.a'
        previous.write_bytes(b'previous build')
        result = self.build('iphoneos', 'arm64', MOCK_LIBRARY_ARCHS='arm64e')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Expected an arm64', result.stderr)
        self.assertEqual(previous.read_bytes(), b'previous build')
        self.assertFalse(any(call['args'][:2] == ['lipo', '-create'] for call in self.calls()))

    def test_cargo_failure_does_not_publish_stale_library(self):
        previous = self.output / 'libios_latex.a'
        previous.write_bytes(b'previous build')
        result = self.build('iphoneos', 'arm64', MOCK_CARGO_STATUS='42')
        self.assertEqual(result.returncode, 42)
        self.assertEqual(previous.read_bytes(), b'previous build')
        self.assertEqual([call['tool'] for call in self.calls()], ['cargo'])


if __name__ == '__main__':
    unittest.main()
