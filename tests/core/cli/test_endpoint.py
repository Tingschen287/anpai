import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core.cli.command import base_endpoint, load_token, token_path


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

    def populate_run(self, run_dir, port, token):
        run_dir.mkdir(parents=True, exist_ok=True)
        port_file = run_dir / 'port'
        port_file.write_text(f'{port}\n')
        port_file.chmod(0o600)
        token_file = run_dir / 'token'
        token_file.write_text(token + '\n')
        token_file.chmod(0o600)

    def test_coexisting_default_directories_never_mix_port_and_token(self):
        mac_run = self.home / 'Library' / 'Application Support' / 'Anpai' / 'run'
        dot_run = self.home / '.anpai' / 'run'
        self.populate_run(mac_run, 23129, 'mac-fixture-token')
        self.populate_run(dot_run, 23130, 'dot-fixture-token')

        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch('core.cli.command.sys.platform', 'darwin'):
            self.assertEqual(base_endpoint(None), ('127.0.0.1', 23129))
            self.assertEqual(token_path(None), mac_run / 'token')
            self.assertEqual(load_token(token_path(None)), 'mac-fixture-token')

        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch('core.cli.command.sys.platform', 'linux'):
            self.assertEqual(base_endpoint(None), ('127.0.0.1', 23130))
            self.assertEqual(token_path(None), dot_run / 'token')
            self.assertEqual(load_token(token_path(None)), 'dot-fixture-token')

    def test_runtime_dir_and_explicit_overrides_keep_priority(self):
        custom_run = self.home / 'custom-run'
        self.populate_run(custom_run, 23131, 'custom-runtime-token')
        explicit_token = self.home / 'explicit-token'
        explicit_token.write_text('explicit-token\n')
        explicit_token.chmod(0o600)
        env = {'ANPAI_RUNTIME_DIR': str(custom_run)}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(base_endpoint(None), ('127.0.0.1', 23131))
            self.assertEqual(token_path(None), custom_run / 'token')
            self.assertEqual(load_token(token_path(None)), 'custom-runtime-token')
        env.update({'ANPAI_DATA_DIR': str(self.data), 'ANPAI_TOKEN_FILE': str(explicit_token)})
        self.write_port('23132\n')
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(token_path(None), explicit_token)
            self.assertEqual(base_endpoint(None), ('127.0.0.1', 23132))


if __name__ == '__main__':
    unittest.main()
