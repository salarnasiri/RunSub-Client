"""Loopback project-scoped HTTP deploy API (Phase 3).

Binds 127.0.0.1 only. Requires a strong shared secret (fail-closed). POST
reserves the project deploy lock before returning 202, or reports 409 busy.
Pre-deploy argument errors are synchronous 4xx (including refusal of app runtime
names web/db/nginx and non-owned services). Wraps Supervisor.deploy_project for
owned side agents only - no Docker socket for workloads, no agent access to the
secret or listen address.
"""
from __future__ import annotations

import fcntl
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
MIN_SECRET_LENGTH = 16
MIN_SECRET_UNIQUE_CHARS = 6
MAX_BODY_BYTES = 64 * 1024


class DeployApiConfigError(ValueError):
    """Secret / bind configuration refused (fail-closed)."""


def require_secret(secret):
    """Return the stripped secret or raise DeployApiConfigError (fail-closed).

    Rejects unset/placeholder values, short strings, digit-only values, and
    low-alphabet secrets (e.g. ``x``, ``1``, ``123456``, ``aaaaaaaaaaaaaaaa``).
    """
    value = '' if secret is None else str(secret).strip()
    if not value or value.lower() in WEAK_SECRETS:
        raise DeployApiConfigError(
            'RUNSUB_DEPLOY_API_SECRET is unset or weak; refusing to listen (fail closed)'
        )
    if len(value) < MIN_SECRET_LENGTH:
        raise DeployApiConfigError(
            'RUNSUB_DEPLOY_API_SECRET is too short; refusing to listen (fail closed)'
        )
    if value.isdigit():
        raise DeployApiConfigError(
            'RUNSUB_DEPLOY_API_SECRET must not be digit-only; refusing to listen (fail closed)'
        )
    if len(set(value)) < MIN_SECRET_UNIQUE_CHARS:
        raise DeployApiConfigError(
            'RUNSUB_DEPLOY_API_SECRET has insufficient entropy; refusing to listen (fail closed)'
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

    def validate_options(self, options):
        """Raise ValueError for wrap/empty/unknown allowlists before accepting work."""
        options = dict(options or {})
        self.supervisor.validate_deploy_args(
            names=options.get('names'),
            skip=options.get('skip'),
        )
        if 'pull' in options and options['pull'] is not None and not isinstance(options['pull'], bool):
            raise ValueError('invalid_pull')
        return options

    def _record_worker_failure(self, detail):
        text = (detail or 'deploy_failed')[:200]
        self._last_error = text
        try:
            self.supervisor._set_deploy_status('failed', text)
        except Exception:
            pass

    def try_accept_deploy(self, options=None):
        """Reserve the deploy lock then start deploy_project in a daemon thread.

        Returns ``'accepted'`` or ``'busy'``. Raises ValueError for pre-deploy
        argument errors (caller should map to HTTP 400). Never returns accepted
        then silently no-ops under lock contention.
        """
        options = self.validate_options(options)
        if not self._accept.acquire(blocking=False):
            return 'busy'

        lock_handle = None
        try:
            lock_handle = open(self.supervisor.deploy_lock_path(), 'w')
            try:
                fcntl.flock(lock_handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                lock_handle.close()
                self._accept.release()
                return 'busy'
        except OSError:
            if lock_handle is not None:
                lock_handle.close()
            self._accept.release()
            return 'busy'

        def run():
            try:
                try:
                    result = self.supervisor.deploy_project(**options, lock_handle=lock_handle)
                    # Clear sticky in-memory error so GET after success matches SQLite idle.
                    if result and result.get('status') == 'idle' and result.get('ok', True):
                        self._last_error = ''
                    elif result and result.get('status') == 'failed':
                        self._record_worker_failure(result.get('detail') or 'deploy_failed')
                except DeployBusy:
                    # Should not happen with a held lock; never leave idle/ok.
                    self._record_worker_failure('deploy_already_running')
                except Exception as error:
                    self._record_worker_failure(str(error))
            finally:
                try:
                    fcntl.flock(lock_handle, fcntl.LOCK_UN)
                except OSError:
                    pass
                try:
                    lock_handle.close()
                except OSError:
                    pass
                self._accept.release()

        threading.Thread(target=run, name='runsub-deploy-api', daemon=True).start()
        return 'accepted'

    def status_payload(self):
        payload = dict(self.supervisor.deploy_status())
        status = payload.get('status')
        detail = payload.get('detail') or ''
        if status == 'idle' and self._last_error:
            # SQLite idle means the last finished deploy succeeded or was cleared.
            self._last_error = ''
        if self._last_error and status == 'failed':
            if not detail:
                payload['detail'] = self._last_error
        elif self._last_error and status not in ('busy', 'idle'):
            payload['status'] = 'failed'
            payload['detail'] = detail or self._last_error
            status = 'failed'
        if status == 'busy':
            payload['ok'] = True  # in-flight accept is healthy
        elif status == 'idle' and not self._last_error:
            payload['ok'] = True
        else:
            payload['ok'] = False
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
                    # Sync validation before accept so empty/unknown names never 202.
                    api.validate_options(options)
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
