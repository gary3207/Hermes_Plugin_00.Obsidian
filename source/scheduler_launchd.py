"""macOS launchd scheduler for the archive collector (per-user LaunchAgent).

Mirrors register-task.ps1: Register / Pause / Remove / Status with ownership checks
and readback. Never touches a LaunchAgent that is not owned by this archive.
"""
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import time

LABEL = 'com.hermes.obsidian-archive'
OWNER_KEY = 'HERMES_ARCHIVE_OWNER'
OWNER = 'Hermes local read-only Obsidian archive v1'
INTERVAL = 300  # seconds; same 5-minute cadence as the Windows task


def agent_path(agents_dir=None):
    return Path(agents_dir or Path.home() / 'Library/LaunchAgents') / f'{LABEL}.plist'


def domain():
    return f'gui/{os.getuid()}'


def _launchctl(*args, check=False):
    result = subprocess.run(['launchctl', *args], capture_output=True, text=True,
                            encoding='utf-8', errors='replace', timeout=60)
    if check and result.returncode:
        raise RuntimeError(f'launchctl {args[0]} failed (exit {result.returncode}); no raw output logged')
    return result


def job_state(runner=_launchctl):
    """Return (loaded, running) for the owned label."""
    result = runner('print', f'{domain()}/{LABEL}')
    if result.returncode:
        return False, False
    running = any(line.strip() == 'state = running' for line in result.stdout.splitlines())
    return True, running


def build(config, source, python, run_at_load=True):
    config = Path(config).resolve()
    source = Path(source).resolve()
    cfg = json.loads(config.read_text(encoding='utf-8-sig'))
    runtime = Path(cfg.get('runtime') or config.parent)
    return {
        'Label': LABEL,
        'ProgramArguments': [str(python), str(source / 'run-archive.py'), '--config', str(config)],
        'WorkingDirectory': str(source),
        'EnvironmentVariables': {OWNER_KEY: OWNER, 'PYTHONIOENCODING': 'utf-8', 'PYTHONUTF8': '1'},
        'StartInterval': INTERVAL,
        'RunAtLoad': bool(run_at_load),
        'ProcessType': 'Background',
        'LowPriorityIO': True,
        # The runner keeps last-task.json/stderr itself; these catch only launcher failures.
        'StandardOutPath': str(runtime / 'launchd.stdout.log'),
        'StandardErrorPath': str(runtime / 'launchd.stderr.log'),
    }


def _owned(path):
    if not path.exists():
        return None
    if path.is_symlink() or not path.is_file():
        raise RuntimeError('A LaunchAgent with this name is not owned by this archive.')
    try:
        data = plistlib.loads(path.read_bytes())
    except Exception as exc:  # malformed plist: never overwrite
        raise RuntimeError('A LaunchAgent with this name is not owned by this archive.') from exc
    if data.get('Label') != LABEL or data.get('EnvironmentVariables', {}).get(OWNER_KEY) != OWNER:
        raise RuntimeError('A LaunchAgent with this name is not owned by this archive.')
    return data


def _quiesce(runner, timeout=60.0, sleep=time.sleep):
    deadline = time.monotonic() + timeout
    while job_state(runner)[1]:
        if time.monotonic() >= deadline:
            raise RuntimeError('Collector still running after 60 seconds; no payload updated.')
        sleep(0.25)


def scheduled(mode, source, config, *, no_start=False, python=None,
              agents_dir=None, runner=_launchctl, sleep=time.sleep):
    path = agent_path(agents_dir)
    existing = _owned(path)
    if mode == 'Status':
        loaded, running = job_state(runner)
        return {'Exists': existing is not None, 'Loaded': loaded,
                'State': 'Running' if running else 'Ready' if loaded else 'Unloaded' if existing else 'Missing',
                'Label': LABEL, 'Path': str(path)}
    if mode in ('Pause', 'Remove'):
        loaded = False
        if existing is not None:
            loaded = job_state(runner)[0]
            if loaded:
                _quiesce(runner, sleep=sleep)
                runner('bootout', f'{domain()}/{LABEL}')
                if job_state(runner)[0]:
                    raise RuntimeError('LaunchAgent unload readback failed.')
            if mode == 'Remove':
                path.unlink()
                if path.exists():
                    raise RuntimeError('LaunchAgent removal readback failed.')
        return {'Exists': existing is not None, 'Enabled': loaded}
    if mode != 'Register':
        raise ValueError(f'Unknown scheduler mode: {mode}')
    if python is None:
        cfg = json.loads(Path(config).read_text(encoding='utf-8-sig'))
        python = cfg.get('python_executable') or sys.executable
    if not Path(python).is_file():
        raise RuntimeError('Python executable was not found.')
    if not (Path(source) / 'run-archive.py').is_file():
        raise RuntimeError('Archive runner was not found.')
    # no_start: no immediate run now or at login; the 5-minute interval still applies.
    desired = build(config, source, python, run_at_load=not no_start)
    if job_state(runner)[0]:
        _quiesce(runner, sleep=sleep)
        runner('bootout', f'{domain()}/{LABEL}')
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.setup-tmp')
    temp.write_bytes(plistlib.dumps(desired))
    os.replace(temp, path)
    if plistlib.loads(path.read_bytes()) != desired:
        raise RuntimeError('LaunchAgent plist readback mismatch.')
    runner('bootstrap', domain(), str(path), check=True)
    loaded, running = job_state(runner)
    if not loaded:
        raise RuntimeError('LaunchAgent load readback failed.')
    return {'Label': LABEL, 'State': 'Running' if running else 'Ready', 'Interval': INTERVAL,
            'Program': desired['ProgramArguments'][0], 'Arguments': desired['ProgramArguments'][1:],
            'Path': str(path)}
