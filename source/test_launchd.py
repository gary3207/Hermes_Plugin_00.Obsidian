"""launchd scheduler and runner checks; fake launchctl, temporary LaunchAgents dir only."""
import importlib.util
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile
import unittest

SOURCE = Path(__file__).resolve().parent


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, SOURCE / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeLaunchctl:
    def __init__(self, label, running_polls=0):
        self.label = label
        self.loaded = False
        self.running_polls = running_polls
        self.calls = []

    def __call__(self, *args, check=False):
        self.calls.append(args[0])
        if args[0] == 'print':
            if not self.loaded:
                return subprocess.CompletedProcess(args, 113, '', 'not found')
            state = 'running' if self.running_polls > 0 else 'not running'
            self.running_polls = max(0, self.running_polls - 1)
            return subprocess.CompletedProcess(args, 0, f'{self.label} = {{\n\tstate = {state}\n}}\n', '')
        if args[0] == 'bootstrap':
            self.loaded = True
        elif args[0] == 'bootout':
            self.loaded = False
        return subprocess.CompletedProcess(args, 0, '', '')


class LaunchdTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.agents = self.root / 'LaunchAgents'
        self.source = self.root / 'payload dir'
        self.source.mkdir()
        (self.source / 'run-archive.py').write_text('# runner\n')
        self.runtime = self.root / 'runtime'
        self.config = self.root / 'config.json'
        self.config.write_text(json.dumps({'runtime': str(self.runtime), 'python_executable': sys.executable}))
        self.mod = load('scheduler_launchd', 'scheduler_launchd.py')
        self.fake = FakeLaunchctl(self.mod.LABEL)

    def call(self, mode, **kwargs):
        return self.mod.scheduled(mode, self.source, self.config, agents_dir=self.agents,
                                  runner=self.fake, sleep=lambda _: None, **kwargs)

    def test_register_writes_owned_plist_loads_and_reads_back(self):
        result = self.call('Register')
        plist = plistlib.loads((self.agents / f'{self.mod.LABEL}.plist').read_bytes())
        self.assertEqual(plist['StartInterval'], 300)
        self.assertTrue(plist['RunAtLoad'])
        self.assertEqual(plist['ProgramArguments'],
                         [sys.executable, str(self.source / 'run-archive.py'), '--config', str(self.config)])
        self.assertEqual(plist['EnvironmentVariables'][self.mod.OWNER_KEY], self.mod.OWNER)
        self.assertTrue(self.fake.loaded)
        self.assertEqual(result['Interval'], 300)
        self.assertEqual(self.call('Status')['State'], 'Ready')

    def test_no_start_keeps_interval_without_run_at_load(self):
        self.call('Register', no_start=True)
        plist = plistlib.loads((self.agents / f'{self.mod.LABEL}.plist').read_bytes())
        self.assertFalse(plist['RunAtLoad'])
        self.assertEqual(plist['StartInterval'], 300)

    def test_pause_waits_for_running_collector_then_unloads_and_remove_deletes(self):
        self.call('Register')
        self.fake.running_polls = 3
        self.assertEqual(self.call('Pause'), {'Exists': True, 'Enabled': True})
        self.assertFalse(self.fake.loaded)
        self.assertTrue((self.agents / f'{self.mod.LABEL}.plist').exists())
        self.call('Register')
        self.call('Remove')
        self.assertFalse((self.agents / f'{self.mod.LABEL}.plist').exists())
        self.assertEqual(self.call('Status')['State'], 'Missing')

    def test_pause_times_out_without_unloading(self):
        self.call('Register')
        self.fake.running_polls = 10 ** 9
        clock = iter(range(0, 10 ** 6, 30))
        original = self.mod.time.monotonic
        self.mod.time.monotonic = lambda: next(clock)
        try:
            with self.assertRaises(RuntimeError):
                self.call('Pause')
        finally:
            self.mod.time.monotonic = original
        self.assertTrue(self.fake.loaded)

    def test_foreign_or_malformed_agent_is_never_touched(self):
        self.agents.mkdir()
        path = self.agents / f'{self.mod.LABEL}.plist'
        for data in (plistlib.dumps({'Label': self.mod.LABEL, 'ProgramArguments': ['/bin/true']}), b'not a plist'):
            path.write_bytes(data)
            for mode in ('Register', 'Pause', 'Remove', 'Status'):
                with self.assertRaises(RuntimeError):
                    self.call(mode)
            self.assertEqual(path.read_bytes(), data)
        self.assertEqual(self.fake.calls, [])

    def test_missing_runner_or_python_fails_before_writing(self):
        (self.source / 'run-archive.py').unlink()
        with self.assertRaises(RuntimeError):
            self.call('Register')
        self.assertFalse(self.agents.exists())
        (self.source / 'run-archive.py').write_text('#\n')
        with self.assertRaises(RuntimeError):
            self.call('Register', python=str(self.root / 'missing-python'))
        self.assertFalse(self.agents.exists())

    def test_installer_dispatches_launchd_from_config(self):
        installer = load('setup_archive_dispatch', 'setup_archive.py')
        payload = self.root / 'bundle'
        payload.mkdir()
        payload.joinpath('scheduler_launchd.py').write_text(
            'def scheduled(mode, source, config, *, no_start=False):\n'
            '    return {"mode": mode, "no_start": no_start}\n')
        self.config.write_text(json.dumps({'scheduler': 'launchd'}))
        self.assertEqual(installer.scheduled('Status', payload, self.config), {'mode': 'Status', 'no_start': False})
        self.assertEqual(installer.scheduled('Register', payload, self.config, no_start=True, kind='launchd'),
                         {'mode': 'Register', 'no_start': True})


class RunnerTests(unittest.TestCase):
    def test_runner_uses_config_home_keeps_output_and_propagates_exit(self):
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp).resolve()
            payload = work / 'fake payload'
            payload.mkdir()
            runtime = work / 'runtime'
            config = work / 'config.json'
            config.write_text(json.dumps({'base_home': str(work / 'fake home'), 'runtime': str(runtime),
                                          'source': str(payload), 'python_executable': sys.executable}))
            payload.joinpath('archive.py').write_text(
                'import json, os, sys\nprint(json.dumps({"home": os.environ["HERMES_HOME"], "args": sys.argv[1:]}))\n'
                'print("diag", file=sys.stderr)\nsys.exit(23)\n')
            result = subprocess.run([sys.executable, str(SOURCE / 'run-archive.py'), '--config', str(config)],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 23, result.stderr)
            output = json.loads(runtime.joinpath('last-task.json').read_text())
            self.assertEqual(output['home'], str(work / 'fake home'))
            self.assertEqual(output['args'], ['--config', str(config)])
            self.assertEqual(runtime.joinpath('last-task.stderr.log').read_text().strip(), 'diag')
            self.assertFalse(runtime.joinpath('last-task.json.running').exists())


if __name__ == '__main__':
    unittest.main()
