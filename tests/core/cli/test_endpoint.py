import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core.cli.command import base_endpoint


class BaseEndpointTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.data = self.home / 'data'
        self.run = self.data / 'run'
        self.run.mkdir(parents=True)
        env_patch = mock.patch.dict(os.environ, {'ANPAI_DATA_DIR': str(self.data)}, clear=True)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        home_patch = mock.patch.object(Path, 'home', return_value=self.home)
        home_patch.start()
        self.addCleanup(home_patch.stop)

    def write_port(self, content='18762\n', mode=0o600):
        path = self.run / 'port'
        path.write_text(content)
        path.chmod(mode)
        return path

    def test_reads_valid_port_file(self):
        self.write_port('23123\n')
        self.assertEqual(base_endpoint(None), ('127.0.0.1', 23123))

    def test_missing_or_untrusted_port_file_falls_back(self):
        self.assertEqual(base_endpoint(None), ('127.0.0.1', 18761))
        path = self.write_port('23124\n', mode=0o644)
        self.assertEqual(base_endpoint(None), ('127.0.0.1', 18761))
        path.chmod(0o600)
        for content in ('0\n', '65536\n', 'abc\n', '23124 5\n', ' 23124\n', '23124\n23125\n'):
            self.write_port(content)
            with self.subTest(content=content):
                self.assertEqual(base_endpoint(None), ('127.0.0.1', 18761))

    def test_symlink_port_file_is_rejected(self):
        target = self.home / 'real-port'
        target.write_text('23125\n')
        target.chmod(0o600)
        os.symlink(target, self.run / 'port')
        self.assertEqual(base_endpoint(None), ('127.0.0.1', 18761))

    def test_explicit_and_environment_url_take_precedence(self):
        self.write_port('23126\n')
        self.assertEqual(base_endpoint('http://127.0.0.1:23127'), ('127.0.0.1', 23127))
        with mock.patch.dict(os.environ, {'ANPAI_BASE_URL': 'http://127.0.0.1:23128'}):
            self.assertEqual(base_endpoint(None), ('127.0.0.1', 23128))

    def test_default_data_directories_are_checked_without_explicit_data_dir(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            mac_run = self.home / 'Library' / 'Application Support' / 'Anpai' / 'run'
            mac_run.mkdir(parents=True)
            port_file = mac_run / 'port'
            port_file.write_text('23129\n')
            port_file.chmod(0o600)
            self.assertEqual(base_endpoint(None), ('127.0.0.1', 23129))
            port_file.unlink()
            dot_run = self.home / '.anpai' / 'run'
            dot_run.mkdir(parents=True)
            port_file = dot_run / 'port'
            port_file.write_text('23130\n')
            port_file.chmod(0o600)
            self.assertEqual(base_endpoint(None), ('127.0.0.1', 23130))


if __name__ == '__main__':
    unittest.main()
