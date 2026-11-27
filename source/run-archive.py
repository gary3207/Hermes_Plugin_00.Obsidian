"""Cross-platform scheduled entry point (used by launchd on macOS).

Equivalent of run-archive.ps1: read the runtime config, run archive.py with the
configured Python and Hermes home, keep last-task.json / stderr log, propagate exit code.
"""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', type=Path, required=True)
    args = parser.parse_args(argv)
    config_path = args.config.resolve()
    cfg = json.loads(config_path.read_text(encoding='utf-8-sig'))
    python = cfg.get('python_executable') or sys.executable
    if not Path(python).is_file():
        print('Python executable was not found.', file=sys.stderr)
        return 2
    runtime = Path(cfg['runtime'])
    runtime.mkdir(parents=True, exist_ok=True)
    source = Path(cfg.get('source') or Path(__file__).resolve().parent)
    env = {**os.environ, 'PYTHONIOENCODING': 'utf-8', 'PYTHONUTF8': '1', 'HERMES_HOME': cfg['base_home']}
    # Write to a side file and publish atomically so readers never see a partial result.
    pending = runtime / 'last-task.json.running'
    with pending.open('w', encoding='utf-8') as out, \
            (runtime / 'last-task.stderr.log').open('w', encoding='utf-8') as err:
        code = subprocess.call([python, str(source / 'archive.py'), '--config', str(config_path)],
                               cwd=source, env=env, stdout=out, stderr=err)
    os.replace(pending, runtime / 'last-task.json')
    return code


if __name__ == '__main__':
    sys.exit(main())
