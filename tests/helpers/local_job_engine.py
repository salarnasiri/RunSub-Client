"""Process-isolated fake engine used by the local job namespace regression."""
import base64
import io
import json
from pathlib import Path
import socketserver
import subprocess
import sys
import tarfile
import time

root = Path(__file__).parent
containers = {}
(root / 'engine-locks').mkdir(exist_ok=True)


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        request = json.loads(self.rfile.readline())
        args = request['args']
        command = args[0]
        output, code = b'', 0
        if command == 'create':
            name = args[args.index('--name') + 1]
            source = args[-1]
            lock_mount = next(arg for arg in args if arg.endswith(',dst=/runsub-job.lock,readonly'))
            lock_source = lock_mount.removeprefix('type=bind,src=').removesuffix(',dst=/runsub-job.lock,readonly')
            for original, replacement in [('/runsub-request.json', str(root / 'request.json')),
                                          ('/runsub-job.lock', lock_source),
                                          ('/runsub-locks/', str(root / 'engine-locks') + '/'),
                                          ('/runsub-docker', str(root / 'docker'))]:
                source = source.replace(original, replacement)
            containers[name] = {'source': source, 'process': None}
        elif command == 'cp':
            with tarfile.open(fileobj=io.BytesIO(base64.b64decode(request['input']))) as tar:
                (root / 'request.json').write_bytes(tar.extractfile('runsub-request.json').read())
        elif command == 'start':
            container = containers[args[1]]
            container['log'] = open(root / 'guardian.log', 'wb')
            container['process'] = subprocess.Popen([sys.executable, '-c', container['source']],
                                                     stdin=subprocess.DEVNULL, stdout=container['log'],
                                                     stderr=subprocess.DEVNULL, start_new_session=True)
            (root / 'guardian.pid').write_text(str(container['process'].pid))
        elif command == 'run':
            # Work remains alive independently of every worker-side process.
            child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'],
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, start_new_session=True)
            containers['workload'] = child
            (root / 'running').write_text(str(child.pid))
        elif command == 'wait':
            if args[1] in containers and args[1] != 'workload':
                if args[1] == 'a' * 12:
                    (root / 'recovery-waiting').touch()
                containers[args[1]]['process'].wait(timeout=20)
            else:
                (root / 'ready').touch()
                while not (root / 'release').exists():
                    time.sleep(0.01)
            output = b'0\n'
        elif command == 'inspect':
            container = containers.get(args[-1])
            if container is None:
                code = 1
            elif container['process'] is None:
                output = b'created'
            else:
                output = b'running' if container['process'].poll() is None else b'exited'
        elif command == 'logs':
            output = (root / 'guardian.log').read_bytes()
        elif command == 'rm':
            name = args[-1]
            if name in containers:
                container = containers[name]
                assert container['process'] is None or container['process'].poll() is not None
                del containers[name]
            elif (root / 'running').exists():
                (root / 'removal-attempted').touch()
                if (root / 'allow-removal').exists():
                    child = containers.pop('workload')
                    child.terminate()
                    child.wait(timeout=5)
                    (root / 'running').unlink()
                else:
                    code = 1
        elif command == 'ps':
            if 'label=runsub.workload=job-guardian' in args:
                # Real discovery returns ids. Use a fixed valid fake identity.
                names = [name for name in containers if name != 'workload']
                if names:
                    name = names[0]
                    containers['a' * 12] = containers.pop(name)
                    output = b'a' * 12
            elif (root / 'running').exists():
                output = b'fake-workload'
        else:
            raise AssertionError(args)
        self.wfile.write(json.dumps({'code': code, 'output': base64.b64encode(output).decode()}).encode() + b'\n')


class Server(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True


with Server(str(root / 'engine.sock'), Handler) as server:
    server.serve_forever()
