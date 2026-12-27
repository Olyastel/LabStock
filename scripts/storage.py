"""Export an atomic JSON snapshot; restore only into an empty store."""
import argparse
import io
import json
from pathlib import Path
import subprocess
import tarfile

ROOT = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser()
parser.add_argument('action', choices=['export', 'import'])
parser.add_argument('file', type=Path)
args = parser.parse_args()
compose = ['docker', 'compose']

def run(command, **kwargs):
    return subprocess.run(command, cwd=ROOT, check=True, **kwargs)

if args.action == 'export':
    container = run(compose + ['ps', '-a', '-q', 'api'], capture_output=True, text=True).stdout.strip()
    if not container:
        raise SystemExit('Сначала создайте контейнер API через docker compose up.')
    result = run(['docker', 'cp', container + ':/data/labstock.json', '-'], capture_output=True)
    with tarfile.open(fileobj=io.BytesIO(result.stdout)) as archive:
        members = [m for m in archive.getmembers() if m.isfile()]
        if len(members) != 1:
            raise SystemExit('Неожиданный формат выгрузки')
        data = archive.extractfile(members[0]).read()
    json.loads(data)
    args.file.parent.mkdir(parents=True, exist_ok=True)
    with args.file.open('xb') as stream:
        stream.write(data)
    print('Снимок сохранён:', args.file)
else:
    data = args.file.read_bytes()
    json.loads(data)
    run(compose + ['stop', 'web', 'api'])
    code = '''
import sys, tempfile
from pathlib import Path
import main
payload = sys.stdin.buffer.read()
original = main.DATA_FILE
with tempfile.TemporaryDirectory() as directory:
    source = Path(directory) / 'import.json'
    source.write_bytes(payload)
    main.DATA_FILE = source
    incoming = main.load()
main.DATA_FILE = original
with main.storage(write=True) as current:
    if current['items'] or current['operations']:
        raise SystemExit('Хранилище не пустое: импорт отменён без перезаписи.')
    current.clear()
    current.update(incoming)
print('Импорт выполнен в пустое хранилище.')
'''
    try:
        run(compose + ['run', '--rm', '--no-deps', '-T', 'api', 'python', '-c', code], input=data)
    finally:
        run(compose + ['up', '-d', '--wait', '--wait-timeout', '120'])
