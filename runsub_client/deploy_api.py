"""Loopback project-scoped HTTP deploy API (Phase 3).

Binds 127.0.0.1 only. Requires a non-empty shared secret (fail-closed). POST
accepts a deploy asynchronously (202) or reports busy (409). Wraps
Supervisor.deploy_project — no Docker socket for workloads, no agent access to
the secret or listen address.
"""
from __future__ import annotations

import json
import secrets
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlparse

from .supervisor import DeployBusy

DEFAULT_HOST = '127.0.0.1'
DEFAULT_PORT = 9473
DEPLOY_PATH = '/v1/deploy'
STATUS_PATH = '/v1/deploy/status'
SECRET_HEADER = 'x-deploy-secret'
# Refuse these at serve-time so operators cannot leave a known placeholder live.
WEAK_SECRETS = frozenset({'', 'changeme', 'secret', 'password', 'deploy'})
MAX_BODY_BYTES = 64 * 1024


class DeployApiConfigError(ValueError):
    """Secret / bind configuration refused (fail-closed)."""


def require_secret(secret):
    """Return the stripped secret or raise DeployApiConfigError (fail-closed)."""
    value = '' if secret is None else str(secret).strip()
    if not value or value.lower() in WEAK_SECRETS:
        raise DeployApiConfigError(
            'RUNSUB_DEPLOY_API_SECRET is unset or weak; refusing to listen (fail closed)'
        )
    return value


def secret_matches(provided, expected):
    """Constant-time compare of the shared secret header value."""
    if provided is None:
        provided = ''
    left = provided.encode('utf-8')
    right = expected.encode('utf-8')
    if len(left) != len(right):
        # Still run compare against right so timing does not leak length alone.
        secrets.compare_digest(right, right)
        return False
    return secrets.compare_digest(left, right)


def parse_deploy_body(raw):
    """Parse optional JSON body into deploy_project kwargs. Raises ValueError."""
    text = (raw or b'').decode('utf-8').strip()
    if not text:
        return {}
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as error:
        raise ValueError('invalid_json') from error
    if payload is None:
        return {}
    if not isinstance(payload, dict):
        raise ValueError('invalid_json')
    options = {}
    if 'names' in payload:
        names = payload['names']
        if names is not None and (
            not isinstance(names, list) or not all(isinstance(item, str) for item in names)
        ):
            raise ValueError('invalid_names')
        options['names'] = names
    if 'skip' in payload:
        skip = payload['skip']
        if skip is not None and (
            not isinstance(skip, list) or not all(isinstance(item, str) for item in skip)
        ):
            raise ValueError('invalid_skip')
        options['skip'] = skip
    if 'pull' in payload:
        pull = payload['pull']
        if pull is not None and not isinstance(pull, bool):
            raise ValueError('invalid_pull')
        options['pull'] = pull
    unknown = set(payload) - {'names', 'skip', 'pull'}
    if unknown:
        raise ValueError('unknown_fields')
    return options


class DeployApiServer:
    """Thread-safe accept gate around Supervisor.deploy_project for HTTP callers."""

    def __init__(self, supervisor, secret, *, host=DEFAULT_HOST, port=DEFAULT_PORT):
        if host != DEFAULT_HOST:
            raise DeployApiConfigError('Deploy API must bind 127.0.0.1 only')
        self.supervisor = supervisor
        self.secret = require_secret(secret)
        self.host = host
        self.port = int(port)
        self._accept = threading.Lock()
        self._httpd = None
        self._last_error = ''

    def deploy_lock_held(self):
        """True when another process/thread holds the project deploy file lock."""
        import fcntl

        try:
            with open(self.supervisor.deploy_lock_path(), 'w') as handle:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return True
                fcntl.flock(handle, fcntl.LOCK_UN)
                return False
        except OSError:
            return False

    def try_accept_deploy(self, options=None):
        """Start deploy_project in a daemon thread.

        Returns ('accepted',) or ('busy',). Does not wait for deploy completion.
        """
        options = dict(options or {})
        if not self._accept.acquire(blocking=False):
            return 'busy'
        if self.deploy_lock_held():
            self._accept.release()
            return 'busy'
        status = self.supervisor.deploy_status()
        if status.get('status') == 'busy':
            self._accept.release()
            return 'busy'

        def run():
            try:
                self.supervisor.deploy_project(**options)
            except DeployBusy:
                pass
            except Exception as error:
                self._last_error = str(error)[:200]
            finally:
                self._accept.release()

        threading.Thread(target=run, name='runsub-deploy-api', daemon=True).start()
        return 'accepted'

    def status_payload(self):
        payload = dict(self.supervisor.deploy_status())
        payload['ok'] = payload.get('status') != 'failed'
        if self._last_error and payload.get('status') == 'failed' and not payload.get('detail'):
            payload['detail'] = self._last_error
        return payload

    def make_handler(self):
        api = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, format, *args):
                return  # Keep host logs free of paths/secrets from request lines.

            def _header(self, name):
                return self.headers.get(name)

            def _send(self, code, body):
                payload = json.dumps(body).encode('utf-8')
                self.send_response(code)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(payload)))
                self.send_header('Connection', 'close')
                self.end_headers()
                self.wfile.write(payload)

            def _unauthorized(self):
                self._send(401, {'ok': False, 'error': 'unauthorized'})

            def _read_body(self):
                length = int(self.headers.get('Content-Length') or '0')
                if length < 0 or length > MAX_BODY_BYTES:
                    raise ValueError('body_too_large')
                if length == 0:
                    return b''
                return self.rfile.read(length)

            def do_GET(self):
                path = urlparse(self.path).path
                if path != STATUS_PATH:
                    self._send(404, {'ok': False, 'error': 'not_found'})
                    return
                if not secret_matches(self._header(SECRET_HEADER), api.secret):
                    self._unauthorized()
                    return
                self._send(200, api.status_payload())

            def do_POST(self):
                path = urlparse(self.path).path
                if path != DEPLOY_PATH:
                    self._send(404, {'ok': False, 'error': 'not_found'})
                    return
                if not secret_matches(self._header(SECRET_HEADER), api.secret):
                    self._unauthorized()
                    return
                try:
                    raw = self._read_body()
                    options = parse_deploy_body(raw)
                except ValueError as error:
                    self._send(400, {'ok': False, 'error': str(error) or 'invalid_json'})
                    return
                outcome = api.try_accept_deploy(options)
                if outcome == 'busy':
                    self._send(409, {'ok': False, 'error': 'deploy_already_running', 'status': 'busy'})
                    return
                self._send(202, {'ok': True, 'accepted': True, 'status': 'busy'})

            def do_PUT(self):
                self._send(405, {'ok': False, 'error': 'method_not_allowed'})

            def do_DELETE(self):
                self._send(405, {'ok': False, 'error': 'method_not_allowed'})

        return Handler

    def serve_forever(self):
        """Bind 127.0.0.1 and serve until stopped. Fail-closed before listen."""
        require_secret(self.secret)
        handler = self.make_handler()
        self._httpd = HTTPServer((self.host, self.port), handler)
        # Belt-and-suspenders: never advertise a non-loopback bind.
        if self._httpd.server_address[0] not in ('127.0.0.1', '::1'):
            self._httpd.server_close()
            raise DeployApiConfigError('Deploy API must bind 127.0.0.1 only')
        try:
            self._httpd.serve_forever()
        finally:
            self._httpd.server_close()

    def shutdown(self):
        if self._httpd is not None:
            self._httpd.shutdown()
