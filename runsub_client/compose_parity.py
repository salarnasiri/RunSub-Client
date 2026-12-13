"""Full Compose → services.json parity translator (offline, optional PyYAML).

Re-homes the ecosystem-phase1 `tools/compose_parity.py` logic onto the public client
path, adapted to the current `profiles.validate_service` schema:

- network ∈ {internal, egress}
- never emit docker_socket / allow_docker_socket (Phase 3); socket mounts are blockers
- binds must stay under the project directory (operator ``--bind-map`` remaps
  host paths such as SSH keys or Docker config into the install root; unmapped
  outside binds are blockers and are never emitted)
- depends_on is translated (runtime enforces health waits)
- environment values stay as Compose `${NAME}` refs - secret file values never
  appear in the gap report or emitted config

Not project discovery. Source of truth remains runsub.yaml. PyYAML is a dev-only
optional dependency (same as compose_import).
"""
from __future__ import annotations

import json
import os
import posixpath
import re
import shlex
from pathlib import Path

from . import envfile, profiles
from .bind_rewrite import load_bind_map, normalize_bind_map, rewrite_bind_source
from .compose_import import ComposeImportError, apply_digest, load_compose_yaml

HANDLED = {
    'image', 'build', 'container_name', 'cpus', 'mem_limit', 'memswap_limit', 'env_file',
    'environment', 'volumes', 'networks', 'depends_on', 'healthcheck', 'restart', 'ports',
    'command', 'entrypoint', 'user', 'working_dir', 'profiles', 'stop_grace_period',
    'read_only', 'pids_limit', 'cap_add',
}
SIMPLE_DURATION = re.compile(r'^[1-9][0-9]{0,3}[sm]$')
VAR_NAME = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*')
# Flat REFERENCE kept only for env_parity operator tracking on already-sanitized names-only text.
REFERENCE = re.compile(r'\$\{([A-Za-z_][A-Za-z0-9_]*)(?::?([-?])([^}]*))?\}')
DEFAULT_PROJECT_ID = '00000000-0000-4000-8000-000000000001'


class Report:
    def __init__(self, secret_values=None):
        self.items = []
        self.secret_values = {value for value in (secret_values or set()) if value}

    def add(self, service, severity, message):
        # Always sanitize findings text so blocker messages never echo :- literals.
        cleaned, _stripped, literals = strip_defaults_nested(text(message))
        self.secret_values |= {item for item in literals if item}
        cleaned = scrub_secrets(cleaned, self.secret_values)
        self.items.append({
            'service': service,
            'severity': severity,
            'message': cleaned,
        })

    def blockers(self):
        return [item for item in self.items if item['severity'] == 'blocker']


def text(value):
    return value if isinstance(value, str) else str(value)


def scrub_secrets(value, secret_values):
    """Replace known secret substrings so findings/config never echo env file values.

    Also replaces the repr-escaped form of each secret (e.g. ``SECRET\\\\suffix``)
    so a late ``%r`` / ``repr`` cannot defeat exact-substring scrubbing.
    """
    result = text(value)
    for secret in sorted(secret_values, key=len, reverse=True):
        if not secret:
            continue
        if secret in result:
            result = result.replace(secret, '${REDACTED}')
        # repr(secret)[1:-1] is the escaped body (quotes stripped), e.g. a\\b for a\b.
        escaped = repr(secret)[1:-1]
        if escaped != secret and escaped in result:
            result = result.replace(escaped, '${REDACTED}')
    return result


# Always-preserved generated / structural fields (never substring-scrubbed).
SCRUB_SKIP_KEYS = frozenset({
    'project_id', 'cap_add', 'cap_drop',
})
# Enum fields: preserve only when the value is a valid schema token.
# Invalid values (e.g. restart holding a late-registered secret) still scrub.
SCHEMA_ENUM_ALLOW = {
    'severity': frozenset({'blocker', 'deviation', 'note'}),
    'network': frozenset({'internal', 'egress'}),
    'profile': frozenset({'agent', 'deploy', 'service'}),
    'restart': frozenset({'no', 'unless-stopped', 'on-failure'}),
    'type': frozenset({'bind', 'volume'}),
}


def scrub_tree(obj, secret_values, *, skip_keys=None, enum_allow=None):
    """Recursively scrub decoded string leaves (avoids missing JSON-escaped secrets).

    - Keys in ``skip_keys`` are copied through unchanged (capabilities, ids).
    - Keys in ``enum_allow`` keep their value only when it is a valid enum token
      (so a secret equal to ``blocker`` / ``internal`` cannot rewrite severity/network,
      while an invalid ``restart`` secret still redacts).
    """
    protected = SCRUB_SKIP_KEYS if skip_keys is None else skip_keys
    enums = SCHEMA_ENUM_ALLOW if enum_allow is None else enum_allow
    if isinstance(obj, str):
        return scrub_secrets(obj, secret_values)
    if isinstance(obj, list):
        return [
            scrub_tree(item, secret_values, skip_keys=protected, enum_allow=enums)
            for item in obj
        ]
    if isinstance(obj, dict):
        out = {}
        for key, value in obj.items():
            if key in protected:
                out[key] = value
            elif (
                key in enums
                and isinstance(value, str)
                and value in enums[key]
            ):
                out[key] = value
            else:
                out[key] = scrub_tree(
                    value, secret_values, skip_keys=protected, enum_allow=enums,
                )
        return out
    return obj


def scrub_gap_value(value, secret_values):
    """Recursively redact secrets before any gap formatting / ``repr``."""
    if isinstance(value, str):
        return scrub_secrets(value, secret_values)
    if isinstance(value, list):
        return [scrub_gap_value(item, secret_values) for item in value]
    if isinstance(value, dict):
        return {key: scrub_gap_value(val, secret_values) for key, val in value.items()}
    return value


def gap_repr(value, secret_values):
    """Safe ``%r`` for gap/blocker text: redact first so ``\\\\`` escapes cannot leak."""
    return repr(scrub_gap_value(value, secret_values))


# Compose YAML loader keeps yes/on/true as strings; treat those tokens as invalid
# typed scalars when a field expects a list/mapping/path (e.g. env_file: true).
BOOLISH_SCALARS = frozenset({'true', 'false', 'yes', 'no', 'on', 'off'})
# Compose network definition options that are real booleans (not e.g. priority).
NETWORK_BOOL_OPTIONS = frozenset({
    'internal', 'attachable', 'enable_ipv6', 'external', 'ingress',
})


def coerce_sequence(value, report, service, label):
    """Normalize Compose sequence fields to a list; scalars that are not str/dict → blocker."""
    if value is None:
        return []
    if isinstance(value, bool) or isinstance(value, (int, float)):
        report.add(
            service,
            'blocker',
            '%s must be a string, mapping, or list (got %s)'
            % (label, gap_repr(value, report.secret_values)),
        )
        return []
    if isinstance(value, str) and value.lower() in BOOLISH_SCALARS:
        report.add(
            service,
            'blocker',
            '%s must be a string, mapping, or list (got boolean-like %s)'
            % (label, gap_repr(value, report.secret_values)),
        )
        return []
    if isinstance(value, (str, dict)):
        return [value]
    if isinstance(value, (list, tuple)):
        return list(value)
    report.add(
        service,
        'blocker',
        '%s must be a string, mapping, or list (got %s)'
        % (label, gap_repr(type(value).__name__, report.secret_values)),
    )
    return []


def is_secret_env_path(path) -> bool:
    name = Path(path).name.lower()
    return 'secret' in name


def _scan_ref_end(value: str, start: int) -> int | None:
    """Return index past closing `}` for `${` at start, respecting nested `${...}`."""
    if not value.startswith('${', start):
        return None
    depth = 1
    index = start + 2
    length = len(value)
    while index < length and depth:
        if value.startswith('${', index):
            depth += 1
            index += 2
            continue
        if value[index] == '{':
            depth += 1
        elif value[index] == '}':
            depth -= 1
        index += 1
    return index if depth == 0 else None


def iter_dollar_refs(value: str):
    """Yield (start, end, inner) for each top-level `${...}` (nested-brace aware)."""
    index = 0
    length = len(value)
    while index < length:
        if value.startswith('$$', index):
            index += 2
            continue
        if value.startswith('${', index):
            end = _scan_ref_end(value, index)
            if end is None:
                index += 1
                continue
            yield index, end, value[index + 2:end - 1]
            index = end
            continue
        index += 1


def parse_ref_inner(inner: str):
    """Return (name, operator, argument). operator is None, '-', '+', or '?'."""
    match = VAR_NAME.match(inner)
    if not match:
        return None, None, None
    name = match.group(0)
    rest = inner[match.end():]
    if not rest:
        return name, None, None
    if rest.startswith(':?') or (rest.startswith('?') and not rest.startswith('?-')):
        return name, '?', rest[2:] if rest.startswith(':') else rest[1:]
    if rest.startswith(':+') or rest.startswith('+'):
        return name, '+', rest[2:] if rest.startswith(':') else rest[1:]
    if rest.startswith(':-') or rest.startswith('-'):
        return name, '-', rest[2:] if rest.startswith(':') else rest[1:]
    return name, None, None


def _scan_brace_end(value: str, start: int) -> int | None:
    """Return index past closing `}` for `{` at start (nested `{` / `${` aware)."""
    if start >= len(value) or value[start] != '{':
        return None
    depth = 1
    index = start + 1
    length = len(value)
    while index < length and depth:
        if value.startswith('${', index):
            depth += 1
            index += 2
            continue
        if value[index] == '{':
            depth += 1
        elif value[index] == '}':
            depth -= 1
        index += 1
    return index if depth == 0 else None


def _literal_payloads(argument: str) -> set[str]:
    """Collect literal default/alternate payloads (including nested) for redaction sets."""
    if not argument:
        return set()
    payloads = set()
    if '${' not in argument:
        payloads.add(argument)
        return payloads
    last = 0
    for start, end, inner in iter_dollar_refs(argument):
        between = argument[last:start]
        if between:
            payloads.add(between)
        _name, operator, nested = parse_ref_inner(inner)
        if operator in {'-', '+'} and nested is not None:
            payloads |= _literal_payloads(nested)
        last = end
    tail = argument[last:]
    if tail:
        payloads.add(tail)
    return {item for item in payloads if item}


def _strip_one_ref(inner: str) -> tuple[str | None, bool, set[str]]:
    """Return (name_if_stripped, changed, literals)."""
    name, operator, argument = parse_ref_inner(inner)
    literals: set[str] = set()
    if name and operator in {'-', '+'}:
        literals |= _literal_payloads(argument or '')
        return name, True, literals
    if name and (':-' in inner or ':+' in inner):
        for sep in (':-', ':+'):
            if sep in inner:
                literals |= _literal_payloads(inner.split(sep, 1)[1])
                break
        return name, True, literals
    return None, False, literals


def strip_defaults_nested(value: str) -> tuple[str, bool, set[str]]:
    """Rewrite `${NAME:-…}` / `${NAME:+…}` (and `$${}` escapes) to names-only. Keep `:?`.

    Returns (cleaned, changed, literal_payloads) - payloads are for scrub sets only.
    """
    changed = False
    literals: set[str] = set()
    chunks = []
    index = 0
    length = len(value)
    while index < length:
        # Escaped Compose form $${NAME:-lit} → $${NAME} ($$ becomes literal $).
        if value.startswith('$$', index) and index + 2 < length and value[index + 2] == '{':
            end = _scan_brace_end(value, index + 2)
            if end is not None:
                inner = value[index + 3:end - 1]
                name, did, more = _strip_one_ref(inner)
                literals |= more
                if did and name:
                    chunks.append('$${%s}' % name)
                    changed = True
                else:
                    chunks.append(value[index:end])
                index = end
                continue
        if value.startswith('${', index):
            end = _scan_ref_end(value, index)
            if end is not None:
                inner = value[index + 2:end - 1]
                name, did, more = _strip_one_ref(inner)
                literals |= more
                if did and name:
                    chunks.append('${%s}' % name)
                    changed = True
                else:
                    chunks.append(value[index:end])
                index = end
                continue
        if value.startswith('$$', index):
            chunks.append('$$')
            index += 2
            continue
        chunks.append(value[index])
        index += 1
    return ''.join(chunks), changed, literals


def is_reference_expression(value: str) -> bool:
    """True when value is only ${...} / $$ pieces (no bare literal outside braces)."""
    index = 0
    length = len(value)
    while index < length:
        if value[index].isspace():
            index += 1
            continue
        if value.startswith('$$', index):
            index += 2
            continue
        if value.startswith('${', index):
            end = _scan_ref_end(value, index)
            if end is None:
                return False
            index = end
            continue
        return False
    return True


def _register_secret_literal(value, *buckets) -> None:
    """Add a non-empty string literal to every secret scrub bucket."""
    if not value or not isinstance(value, str):
        return
    for bucket in buckets:
        bucket.add(value)


def collect_compose_literal_secrets(compose) -> set[str]:
    """Pre-scan Compose for discarded environment literals (and :- / :+ payloads).

    Literal ``environment: {TOKEN: 'SECRET…'}`` values must enter the scrub set
    *before* volumes/ports/command are translated, or gap ``%r`` / emit can leak them.
    """
    found: set[str] = set()
    services = compose.get('services') if isinstance(compose, dict) else None
    if not isinstance(services, dict):
        return found
    for spec in services.values():
        if not isinstance(spec, dict):
            continue
        environment = spec.get('environment')
        if environment is None:
            continue
        values = []
        if isinstance(environment, dict):
            values = list(environment.values())
        elif isinstance(environment, list):
            for item in environment:
                if isinstance(item, str) and '=' in item:
                    values.append(item.split('=', 1)[1])
                elif isinstance(item, str):
                    continue
                else:
                    values.append(item)
        for value in values:
            if value is None:
                continue
            raw = text(value)
            cleaned, _changed, literals = strip_defaults_nested(raw)
            for item in literals:
                _register_secret_literal(item, found)
            if cleaned and not is_reference_expression(cleaned):
                _register_secret_literal(cleaned, found)
                if raw != cleaned:
                    _register_secret_literal(raw, found)
    return found


def iter_compose_env_file_paths(compose, project_dir):
    """Yield resolved paths from service ``env_file`` entries (string or {path: …})."""
    services = compose.get('services') if isinstance(compose, dict) else None
    if not isinstance(services, dict):
        return
    for spec in services.values():
        if not isinstance(spec, dict):
            continue
        env_file = spec.get('env_file')
        if env_file is None:
            continue
        if isinstance(env_file, (str, dict)):
            entries = [env_file]
        elif isinstance(env_file, (list, tuple)):
            entries = list(env_file)
        else:
            continue
        for item in entries:
            if isinstance(item, dict):
                path = item.get('path')
            else:
                path = item
            if not isinstance(path, str) or not path:
                continue
            full = Path(path) if Path(path).is_absolute() else (Path(project_dir) / path)
            yield full


def _leading_env_quote(text: str):
    """Return opening ``"`` / ``'`` if ``text`` starts with one; else None.

    Important: do not use ``text[:1] in "\\"'"`` - the empty string is a substring
    of every string in Python, so ``TOKEN=`` / whitespace-only values would look
    quoted and then ``text[0]`` raises IndexError.
    """
    if text.startswith('"') or text.startswith("'"):
        return text[0]
    return None


def _quote_is_closed(text: str, quote: str) -> bool:
    """True when ``text`` starts with ``quote`` and contains a matching closer.

    Both double- and single-quoted Compose env values treat ``\\X`` as an escape
    (so ``TOKEN='first\\'value\\n…\\nlast'`` stays open across lines).
    """
    if not quote or not text.startswith(quote):
        return False
    index = 1
    length = len(text)
    while index < length:
        char = text[index]
        if char == '\\' and index + 1 < length:
            index += 2
            continue
        if char == quote:
            return True
        index += 1
    return False


def _register_secret_value_fragments(value: str, values: set[str]) -> None:
    """Register a secret value plus each line so interior canaries still scrub."""
    if not value:
        return
    values.add(value)
    for line in value.splitlines():
        piece = line.strip().strip('"\'')
        if piece:
            values.add(piece)


def _decode_env_escapes(body: str, quote: str):
    """Decode Compose/godotenv escapes inside a quoted env value body.

    Returns ``(decoded, extra_fragments)``. Extra fragments include prefixes before
    escaped quotes (so ``CANARY\\'suffix`` also registers ``CANARY`` for scrub) and
    segments around decoded newlines. Unknown escapes (``\\q``) keep the backslash  - 
    Compose resolves ``'CANARY\\q\\'suffix'`` to ``CANARY\\q'suffix``.
    """
    out: list[str] = []
    extras: list[str] = []
    index = 0
    length = len(body)
    while index < length:
        char = body[index]
        if char == '\\' and index + 1 < length:
            nxt = body[index + 1]
            if quote == '"':
                # Compose double-quoted env escapes (godotenv / Compose interpolation).
                if nxt == 'n':
                    prefix = ''.join(out)
                    if prefix:
                        extras.append(prefix)
                    out.append('\n')
                elif nxt == 'r':
                    out.append('\r')
                elif nxt == 't':
                    out.append('\t')
                elif nxt == 'a':
                    out.append('\a')
                elif nxt == 'b':
                    out.append('\b')
                elif nxt == 'f':
                    out.append('\f')
                elif nxt == 'v':
                    out.append('\v')
                elif nxt == '"':
                    prefix = ''.join(out)
                    if prefix:
                        extras.append(prefix)
                    out.append('"')
                elif nxt == '\\':
                    out.append('\\')
                else:
                    # Unknown escape (e.g. \q): preserve backslash as Compose does.
                    out.append('\\')
                    out.append(nxt)
            else:
                # Single-quoted: \\' → ', \\ → \; unknown \\X keeps the backslash.
                if nxt == "'":
                    prefix = ''.join(out)
                    if prefix:
                        extras.append(prefix)
                    out.append("'")
                elif nxt == '\\':
                    out.append('\\')
                else:
                    out.append('\\')
                    out.append(nxt)
            index += 2
            continue
        out.append(char)
        index += 1
    return ''.join(out), extras


def _unquote_secret_value(raw: str):
    """Strip quotes and decode escapes for secret scrub registration.

    Trailing ``# comment`` after a closing quote is ignored (Compose env syntax).
    Returns ``(decoded_value, undecoded_body_or_None, extra_fragments)``. Undecoded
    body is set when escapes were present so both forms can scrub (Compose resolves
    the decoded form).
    """
    stripped = raw.strip()
    quote = _leading_env_quote(stripped)
    if quote:
        index = 1
        length = len(stripped)
        while index < length:
            char = stripped[index]
            if char == '\\' and index + 1 < length:
                index += 2
                continue
            if char == quote:
                body = stripped[1:index]
                decoded, extras = _decode_env_escapes(body, quote)
                return decoded, (body if body != decoded else None), extras
            index += 1
        # Unclosed on this fragment alone - still register a best-effort body.
        body = stripped[1:]
        decoded, extras = _decode_env_escapes(body, quote)
        return decoded, (body if body != decoded else None), extras
    return stripped.split(' #', 1)[0].rstrip(), None, []


def _parse_secret_env_text_fail_closed(raw_text: str, path_label: str):
    """Secret env parse: keep prior secrets even when a later line fails.

    Supports Compose multiline quoted values (``TOKEN="first\\n…\\nlast"``) so interior
    lines register for scrub instead of being misread as bare keys. Quoted escapes
    (``TOKEN='CANARY\\'suffix'``, ``TOKEN="a\\nb"``) register in Compose-decoded form.
    Returns ``(names, values, errors)``. Errors never include file contents. Bare keys
    (``TOKEN`` with no ``=``) are recorded as blockers for secret files.
    """
    names: set[str] = set()
    values: set[str] = set()
    errors: list[str] = []
    lines = raw_text.splitlines()
    index = 0
    while index < len(lines):
        number = index + 1
        stripped = lines[index].strip()
        if not stripped or stripped.startswith('#'):
            index += 1
            continue
        if stripped.startswith('export '):
            stripped = stripped[7:].lstrip()
        name, separator, rest = stripped.partition('=')
        name = name.strip()
        if not envfile.NAME.fullmatch(name):
            errors.append(
                'secret env file %s could not be parsed (invalid env syntax at line %d)'
                % (path_label, number),
            )
            index += 1
            continue
        if not separator:
            # Bare KEY - Compose allows empty, but secret files must not silently pass.
            names.add(name)
            errors.append(
                'secret env file %s has bare key %s without a value (line %d)'
                % (path_label, name, number),
            )
            index += 1
            continue

        merged = rest
        probe = rest.lstrip()
        quote = _leading_env_quote(probe)
        if quote and not _quote_is_closed(probe, quote):
            start_number = number
            closed = False
            while index + 1 < len(lines):
                index += 1
                merged = merged + '\n' + lines[index]
                if _quote_is_closed(merged.lstrip(), quote):
                    closed = True
                    break
            if not closed:
                # Unclosed quote: register seen fragments for scrub; never echo interiors.
                _register_secret_value_fragments(merged, values)
                # Also strip a leading opener so interior lines still register.
                _register_secret_value_fragments(merged.lstrip()[1:] if merged.lstrip()[:1] == quote else merged, values)
                # Harvest KEY=value lines absorbed into the broken multiline (e.g. after
                # a UTF-8 skip removed a closing quote) so later TOKEN=canary still scrubs.
                for absorbed in merged.splitlines():
                    _harvest_assignment_line_for_scrub(absorbed, names, values)
                names.add(name)
                errors.append(
                    'secret env file %s could not be parsed (invalid env syntax at line %d)'
                    % (path_label, start_number),
                )
                index += 1
                continue

        value, undecoded_body, escape_fragments = _unquote_secret_value(
            merged.lstrip() if quote else merged,
        )
        names.add(name)
        if value:
            _register_secret_value_fragments(value, values)
            _cleaned, _stripped, literals = strip_defaults_nested(value)
            values |= {item for item in literals if item}
        if undecoded_body:
            _register_secret_value_fragments(undecoded_body, values)
        for fragment in escape_fragments:
            _register_secret_value_fragments(fragment, values)
        index += 1
    return names, values, errors


def _harvest_assignment_line_for_scrub(line: str, names: set[str], values: set[str]) -> None:
    """Register NAME=value from one line for scrub (ignore multiline quote context)."""
    stripped = line.strip()
    if not stripped or stripped.startswith('#'):
        return
    if stripped.startswith('export '):
        stripped = stripped[7:].lstrip()
    name, separator, rest = stripped.partition('=')
    name = name.strip()
    if not separator or not envfile.NAME.fullmatch(name):
        return
    names.add(name)
    value, undecoded_body, escape_fragments = _unquote_secret_value(rest)
    if value:
        _register_secret_value_fragments(value, values)
    if undecoded_body:
        _register_secret_value_fragments(undecoded_body, values)
    for fragment in escape_fragments:
        _register_secret_value_fragments(fragment, values)


def _assignment_line_open_quote(line: str):
    """Return the unclosed quote char started by a KEY=value line, or None."""
    stripped = line.strip()
    if stripped.startswith('export '):
        stripped = stripped[7:].lstrip()
    _name, separator, rest = stripped.partition('=')
    if not separator:
        return None
    probe = rest.lstrip()
    quote = _leading_env_quote(probe)
    if quote and not _quote_is_closed(probe, quote):
        return quote
    return None


def _continuation_closes_quote(line: str, quote: str) -> bool:
    """True when a multiline continuation line contains an unescaped closer."""
    index = 0
    length = len(line)
    while index < length:
        char = line[index]
        if char == '\\' and index + 1 < length:
            index += 2
            continue
        if char == quote:
            return True
        index += 1
    return False


def _split_env_file_raw_lines(data: bytes) -> list[bytes]:
    """Split env file bytes on ``\\n``, ``\\r\\n``, or lone ``\\r``."""
    normalized = data.replace(b'\r\n', b'\n').replace(b'\r', b'\n')
    return normalized.split(b'\n')


def _decode_secret_env_bytes(data: bytes, label: str):
    """Decode secret env bytes; on UTF-8 errors keep valid lines for scrub.

    Returns ``(text, errors)``. Corrupt lines are skipped; if a skip happens while a
    quoted value is still open, a synthetic closer is inserted so later
    ``TOKEN=canary`` assignments are not absorbed into the unfinished quote.
    """
    try:
        return data.decode('utf-8'), []
    except UnicodeDecodeError:
        lines: list[str] = []
        open_quote = None
        for raw_line in _split_env_file_raw_lines(data):
            try:
                line = raw_line.decode('utf-8')
            except UnicodeDecodeError:
                # Skip the bad line; close any open quote so subsequent assignments parse.
                if open_quote:
                    lines.append(open_quote)
                    open_quote = None
                continue
            if open_quote:
                lines.append(line)
                if _continuation_closes_quote(line, open_quote):
                    open_quote = None
                continue
            lines.append(line)
            open_quote = _assignment_line_open_quote(line)
        return '\n'.join(lines), [
            'secret env file %s could not be read (invalid UTF-8)' % label,
        ]


def _collect_secret_material_fail_closed(secret_paths):
    """Names + values from secret env files; never discard earlier lines on parse error."""
    names: set[str] = set()
    values: set[str] = set()
    errors: list[str] = []
    for path in secret_paths:
        label = Path(path).name
        try:
            data = Path(path).read_bytes()
        except OSError:
            errors.append('secret env file %s could not be read' % label)
            continue
        raw_text, decode_errors = _decode_secret_env_bytes(data, label)
        errors.extend(decode_errors)
        file_names, file_values, file_errors = _parse_secret_env_text_fail_closed(raw_text, label)
        names |= file_names
        values |= file_values
        errors.extend(file_errors)
    return names, values, errors


def collect_compose_declared_secret_files(compose, project_dir):
    """Load secret names/values from Compose-declared env_file paths (e.g. .env.secrets).

    Operators may list secret files on the service without also passing ``--env-file``;
    those values must still seed redaction so command/volume literals cannot leak.

    Returns ``(names, values, errors)`` where ``errors`` are sanitized parse/read messages
    (never include file contents). Fail-closed: valid lines before a bad line still scrub.
    """
    names: set[str] = set()
    values: set[str] = set()
    errors: list[str] = []
    seen = set()
    for path in iter_compose_env_file_paths(compose, project_dir):
        key = str(path)
        if key in seen:
            continue
        seen.add(key)
        if not is_secret_env_path(path) or not path.is_file():
            continue
        file_names, file_values, file_errors = _collect_secret_material_fail_closed([path])
        names |= file_names
        values |= file_values
        errors.extend(file_errors)
    return names, values, errors


def dependency_graph_errors(services):
    """Return (service, message) blockers for unknown depends_on targets and cycles."""
    graph = {
        item['name']: list(item.get('depends_on') or [])
        for item in services
        if isinstance(item.get('name'), str)
    }
    errors = []
    for name, deps in graph.items():
        for dep in deps:
            if dep not in graph:
                errors.append((name, 'Unknown dependency'))
    visited = set()
    stack = set()

    def visit(name):
        if name not in graph:
            return
        if name in stack:
            errors.append((name, 'Dependency cycle'))
            return
        if name in visited:
            return
        stack.add(name)
        for dep in graph[name]:
            visit(dep)
        stack.remove(name)
        visited.add(name)

    for name in graph:
        visit(name)
    return errors


def expand_public_nested(raw: str, lookup) -> str:
    """Expand resolved public values; keep unresolved refs as `${NAME}` (never insert :- defaults)."""
    chunks = []
    index = 0
    length = len(raw)
    while index < length:
        if raw.startswith('$$', index):
            chunks.append('$')
            index += 2
            continue
        if raw.startswith('${', index):
            end = _scan_ref_end(raw, index)
            if end is None:
                chunks.append(raw[index])
                index += 1
                continue
            inner = raw[index + 2:end - 1]
            name, operator, _argument = parse_ref_inner(inner)
            if not name:
                chunks.append(raw[index:end])
                index = end
                continue
            found = lookup(name)
            if operator == '?':
                if not found:
                    raise ValueError('Required variable %s is not set' % name)
                chunks.append(found)
            elif found:
                chunks.append(found)
            else:
                chunks.append('${%s}' % name)
            index = end
            continue
        chunks.append(raw[index])
        index += 1
    return ''.join(chunks)


def ref_names(value: str) -> list[str]:
    names = []
    for _start, _end, inner in iter_dollar_refs(value):
        name, _operator, _argument = parse_ref_inner(inner)
        if name:
            names.append(name)
    return names


def sanitize_compose_string(value, report, service, label, ctx, *, do_expand=True, strict=True) -> str:
    """Single path for every Compose string that may hold `${…}`.

    - Strips `${NAME:-literal}` / nested defaults to `${NAME}` (+ blocker; never echoes literal)
    - Optionally expands public env values; keeps unresolved as `${NAME}`
    - Never expands secret-backed / default-bearing public vars; scrubs secret values from results
    """
    cleaned, stripped, literals = strip_defaults_nested(text(value))
    if literals:
        ctx['secret_values'] |= {item for item in literals if item}
        report.secret_values |= {item for item in literals if item}
    if stripped:
        report.add(
            service,
            'blocker',
            '%s had literal ${:-} default(s) redacted to names-only; keep secret defaults out of compose'
            % label,
        )
    if not do_expand:
        return cleaned
    secret_refs = sorted({name for name in ref_names(cleaned) if name in ctx['secret_names']})
    blocked = ctx.get('blocked_expand_names') or set()
    blocked_refs = sorted({name for name in ref_names(cleaned) if name in blocked})
    if secret_refs or blocked_refs:
        report.add(
            service,
            'blocker',
            '%s references secret-backed variable(s) %s; resolve with a non-secret digest map or public env file'
            % (label, ', '.join(secret_refs or blocked_refs)),
        )
        return cleaned
    try:
        expanded = expand_public_nested(cleaned, ctx['lookup'])
    except ValueError as error:
        if strict:
            report.add(service, 'blocker', '%s: %s' % (label, error))
        return cleaned
    # Re-strip in case expansion reintroduced a default-bearing string.
    expanded, again, more_literals = strip_defaults_nested(expanded)
    if more_literals:
        ctx['secret_values'] |= {item for item in more_literals if item}
        report.secret_values |= {item for item in more_literals if item}
    if again:
        report.add(
            service,
            'blocker',
            '%s expanded to a value with literal ${:-} default(s); redacted' % label,
        )
    scrubbed = scrub_secrets(expanded, ctx['secret_values'] | report.secret_values)
    if scrubbed != expanded:
        # Valid restart enum tokens must survive even when a secret value collides
        # (TOKEN=unless-stopped with restart: unless-stopped / on-failure).
        if expanded in profiles.RESTART:
            return expanded
        report.add(
            service,
            'blocker',
            '%s expands to a value present in secret env files; redacted' % label,
        )
    return scrubbed


def normalize_mount_path(path) -> str:
    """Normalize mount paths so trailing `/` or `/.` still match socket checks."""
    text_path = text(path)
    if not text_path:
        return text_path
    return posixpath.normpath(text_path)


def is_docker_socket_path(path) -> bool:
    """True when a bind source or target is a Docker engine socket path."""
    if not path:
        return False
    text_path = normalize_mount_path(path)
    return text_path in profiles.SOCKETS or text_path.endswith('/docker.sock') or text_path == 'docker.sock'


def resolve_bind_source(source, project_dir):
    """Return (normalized, fully_resolved) following symlinks even when dangling.

    Unknown ``~user`` home expansion becomes ``ComposeImportError`` (CLI exit 2),
    matching bind-map key/target handling - never an uncaught RuntimeError.
    """
    try:
        path = Path(source).expanduser()
    except RuntimeError as error:
        raise ComposeImportError(
            'bind source could not expand home directory (%r)' % (source,),
        ) from error
    if not path.is_absolute():
        path = Path(project_dir) / path
    normalized = Path(os.path.normpath(str(path)))
    try:
        fully = normalized.resolve(strict=False)
    except (OSError, RuntimeError):
        fully = normalized
    return normalized, fully


def bind_source_is_docker_socket(normalized, fully_resolved) -> bool:
    """True when a bind source (or any symlink hop) names the engine socket."""
    candidates = [normalized, fully_resolved, Path(fully_resolved).name, Path(normalized).name]
    try:
        current = normalized
        seen = set()
        while current.is_symlink():
            key = str(current)
            if key in seen:
                break
            seen.add(key)
            target = current.readlink()
            candidates.append(target)
            candidates.append(target.name if hasattr(target, 'name') else Path(text(target)).name)
            nxt = target if Path(target).is_absolute() else (current.parent / target)
            current = Path(os.path.normpath(str(nxt)))
            candidates.append(current)
    except OSError:
        pass
    return any(is_docker_socket_path(item) for item in candidates)


def duration(value, report, service, label):
    """Compose durations like 30s / 5m pass through; compound values such as 1m30s become seconds."""
    value = text(value)
    if SIMPLE_DURATION.fullmatch(value):
        return value
    match = re.fullmatch(r'(?:(\d+)m)?(?:(\d+)s)?', value)
    if match and (match.group(1) or match.group(2)):
        seconds = int(match.group(1) or 0) * 60 + int(match.group(2) or 0)
        if 0 < seconds <= 9999:
            return '%ds' % seconds
    report.add(
        service,
        'blocker',
        '%s %s cannot be expressed' % (label, gap_repr(value, report.secret_values)),
    )
    return None


def split_outside_references(value):
    """Split on ':' but not inside ${...}, whose ':-' / ':?' operators would otherwise be cut."""
    parts, current, depth = [], '', 0
    for index, char in enumerate(value):
        if value.startswith('${', index):
            depth += 1
        elif char == '}' and depth:
            depth -= 1
        if char == ':' and not depth:
            parts.append(current)
            current = ''
        else:
            current += char
    return parts + [current]


def _depends_names(spec, report=None, service=None):
    depends = spec.get('depends_on')
    if depends is None or depends == []:
        return []
    if isinstance(depends, dict):
        return [text(key) if not isinstance(key, str) else key for key in depends]
    if isinstance(depends, list):
        names = []
        for item in depends:
            if isinstance(item, str):
                names.append(item)
            elif isinstance(item, dict):
                names.extend(text(key) if not isinstance(key, str) else key for key in item)
            elif report is not None and service is not None:
                report.add(
                    service,
                    'blocker',
                    'depends_on entry must be a string (got %s)'
                    % gap_repr(item, report.secret_values),
                )
        return names
    # Scalars including false/true/numbers are invalid (Compose rejects them).
    if report is not None and service is not None:
        report.add(
            service,
            'blocker',
            'depends_on must be a list or mapping (got %s)'
            % gap_repr(depends, report.secret_values),
        )
    return []


def _map_network(compose_key, compose_networks, report, service):
    """Map a Compose network key onto RunSub {internal, egress}."""
    if not isinstance(compose_key, str):
        report.add(
            service,
            'blocker',
            'network entry must be a string (got %s)' % gap_repr(compose_key, report.secret_values),
        )
        return 'internal'
    declared = {}
    if isinstance(compose_networks, dict):
        raw = compose_networks.get(compose_key)
        if isinstance(raw, dict):
            declared = raw
    explicit = declared.get('name')
    if explicit is not None and not isinstance(explicit, str):
        report.add(
            service,
            'blocker',
            'network name must be a string (got %s)' % gap_repr(explicit, report.secret_values),
        )
        explicit = None
    candidates = [compose_key, explicit]
    for candidate in candidates:
        if isinstance(candidate, str) and candidate in {'internal', 'egress'}:
            return candidate
    if compose_key in (None, 'default') or compose_key == 'default':
        return 'internal'
    report.add(
        service,
        'note',
        'compose network %s mapped to project network internal (RunSub only supports internal|egress)'
        % gap_repr(compose_key, report.secret_values),
    )
    return 'internal'


def translate_health(name, health, entry, report, ctx):
    if health.get('disable'):
        return
    test = health.get('test')
    if isinstance(test, str):
        command = ['sh', '-c', sanitize_compose_string(test, report, name, 'healthcheck', ctx)]
    elif isinstance(test, list) and test and test[0] == 'CMD':
        if len(test) < 2:
            report.add(
                name,
                'blocker',
                'unsupported healthcheck test %s' % gap_repr(test, report.secret_values),
            )
            return
        command = [
            sanitize_compose_string(item, report, name, 'healthcheck', ctx) for item in test[1:]
        ]
    elif isinstance(test, list) and test and test[0] == 'CMD-SHELL':
        if len(test) < 2:
            report.add(
                name,
                'blocker',
                'unsupported healthcheck test %s' % gap_repr(test, report.secret_values),
            )
            return
        command = ['sh', '-c', sanitize_compose_string(test[1], report, name, 'healthcheck', ctx)]
    else:
        report.add(
            name,
            'blocker',
            'unsupported healthcheck test %s' % gap_repr(test, report.secret_values),
        )
        return
    result = {'command': command}
    for key in ('interval', 'timeout', 'start_period'):
        if key in health:
            raw = sanitize_compose_string(health[key], report, name, 'healthcheck ' + key, ctx)
            value = duration(raw, report, name, 'healthcheck ' + key)
            if value:
                result[key] = value
    if 'retries' in health:
        raw = sanitize_compose_string(health['retries'], report, name, 'healthcheck retries', ctx)
        try:
            result['retries'] = int(raw)
        except (TypeError, ValueError):
            report.add(
                name,
                'blocker',
                'healthcheck retries %s is not an integer' % gap_repr(raw, report.secret_values),
            )
    if 'start_interval' in health:
        report.add(name, 'blocker', 'healthcheck start_interval is not supported')
    entry['healthcheck'] = result


def translate_volume(name, item, entry, ctx, report, expand):
    if isinstance(item, dict):
        kind = item.get('type')
        source = item.get('source')
        target = item.get('target')
        readonly = bool(item.get('read_only'))
        if source is not None:
            source = expand(source, 'volume source')
        if target is not None:
            target = expand(target, 'volume target')
        if kind is None:
            kind = 'bind' if text(source or '').startswith(('.', '/', '~')) else 'volume'
    else:
        parts = [expand(part, 'volume') for part in split_outside_references(text(item))]
        source, target = parts[0], parts[1] if len(parts) > 1 else None
        readonly = len(parts) > 2 and 'ro' in parts[2].split(',')
        kind = 'bind' if source.startswith(('.', '/', '~')) else 'volume'
    if not source or not target:
        report.add(
            name,
            'blocker',
            'anonymous or malformed volume %s' % gap_repr(item, report.secret_values),
        )
        return
    # Phase 3: socket if source OR target is the engine socket (e.g. ./engine.sock:/var/run/docker.sock).
    if is_docker_socket_path(source) or is_docker_socket_path(target):
        entry['_socket'] = True
        report.add(
            name,
            'blocker',
            'Docker socket mounts are rejected (Phase 3 deploy primitive; not emitted)',
        )
        return
    if kind == 'bind':
        normalized, fully_resolved = resolve_bind_source(source, ctx['project_dir'])
        # Classify sockets before containment so out-of-tree / dangling symlinks still omit.
        if bind_source_is_docker_socket(normalized, fully_resolved):
            entry['_socket'] = True
            report.add(
                name,
                'blocker',
                'Docker socket mounts are rejected (Phase 3 deploy primitive; not emitted)',
            )
            return
        src, reason = rewrite_bind_source(
            source,
            ctx['project_dir'],
            ctx.get('bind_map'),
        )
        if reason == 'unmapped':
            report.add(
                name,
                'blocker',
                'bind source %s is outside the project root; remap under the install root '
                'or supply an operator bind map (--bind-map)'
                % gap_repr(source, report.secret_values),
            )
            return
        if reason == 'expand_error':
            report.add(
                name,
                'blocker',
                'bind source %s could not expand home directory'
                % gap_repr(source, report.secret_values),
            )
            return
        if reason == 'map_escape' or not src:
            report.add(
                name,
                'blocker',
                'bind map for %s resolves outside the project root'
                % gap_repr(source, report.secret_values),
            )
            return
        # P1: remapped project paths (and symlink hops) that name docker.sock must omit  - 
        # never emit a socket bind just because the Compose source itself was not sock-named.
        remapped_norm, remapped_full = resolve_bind_source(src, ctx['project_dir'])
        if (
            is_docker_socket_path(src)
            or bind_source_is_docker_socket(remapped_norm, remapped_full)
        ):
            entry['_socket'] = True
            report.add(
                name,
                'blocker',
                'Docker socket mounts are rejected (Phase 3 deploy primitive; not emitted)',
            )
            return
        entry['volumes'].append({
            'type': 'bind',
            'src': src,
            'dst': target,
            'readonly': readonly,
        })
        return
    # YAML ``store: null`` is a declared empty volume map - distinct from absent keys.
    if source not in ctx['volumes']:
        report.add(
            name,
            'blocker',
            'volume %s is not declared at the top level' % gap_repr(source, report.secret_values),
        )
        # Fail-closed: do not emit undeclared named volumes.
        return
    declared = ctx['volumes'].get(source)
    volume = source
    if isinstance(declared, dict) and declared.get('name') is not None:
        volume = expand(declared['name'], 'volume name')
    entry['volumes'].append({'type': 'volume', 'name': volume, 'dst': target, 'readonly': readonly})


def _emit_command_list(name, label, value, report, ctx):
    """Return a command/entrypoint list, or None when the Compose value is unusable.

    Full string forms are sanitized **before** shlex.split so `${:-…}` defaults with
    spaces cannot leak across tokens.
    """
    if value is None:
        report.add(name, 'blocker', '%s is null' % label)
        return None
    if isinstance(value, str):
        sanitized = sanitize_compose_string(value, report, name, label, ctx)
        try:
            return shlex.split(sanitized)
        except ValueError:
            report.add(name, 'blocker', '%s has invalid shell quoting' % label)
            return None
    if isinstance(value, list):
        return [sanitize_compose_string(item, report, name, label, ctx) for item in value]
    report.add(name, 'blocker', '%s must be a string or list' % label)
    return None


def translate_service(name, spec, ctx, report):
    if not isinstance(name, str):
        report.add(
            'project',
            'blocker',
            'service name must be a string (got %s)' % gap_repr(name, report.secret_values),
        )
        return None
    if not isinstance(spec, dict):
        report.add(name, 'blocker', 'service must be a mapping')
        return None
    unknown = sorted(set(spec) - HANDLED, key=lambda item: text(item))
    for key in unknown:
        report.add(
            name,
            'blocker',
            'compose key not supported by RunSub: %s' % text(key),
        )
    if spec.get('profiles') is not None:
        profs = spec.get('profiles')
        if not isinstance(profs, (list, tuple)):
            report.add(
                name,
                'blocker',
                'profiles must be a list (got %s)' % gap_repr(profs, report.secret_values),
            )
            return None
        # Compose keeps services with profiles: []; only non-empty profiles gate startup.
        if profs:
            if not all(isinstance(item, str) for item in profs):
                report.add(
                    name,
                    'blocker',
                    'profiles entries must be strings (got %s)'
                    % gap_repr(profs, report.secret_values),
                )
            report.add(
                name,
                'note',
                'skipped: only starts under compose profile(s) %s'
                % ', '.join(text(item) for item in profs),
            )
            return None

    def expand(value, label, strict=True):
        return sanitize_compose_string(value, report, name, label, ctx, do_expand=True, strict=strict)

    entry = {'name': name}
    image = spec.get('image')
    if not image:
        report.add(name, 'blocker', 'no image (build-only services need a published digest-pinned image)')
        image = ''
    else:
        image = expand(image, 'image')
    if spec.get('build'):
        report.add(name, 'note', 'build block ignored: RunSub runs published images (CI builds them)')
    if image and '${' in image:
        report.add(
            name,
            'blocker',
            'image contains an unevaluated ${} reference; resolve tags locally then pass --digests',
        )
        entry['image'] = image
    elif image:
        pinned, blocker = apply_digest(image, ctx['digests'])
        if blocker:
            report.add(name, 'blocker', blocker)
            entry['image'] = image
        else:
            entry['image'] = pinned
    else:
        entry['image'] = ''

    entry['profile'] = 'service'
    if 'container_name' in spec:
        ctx['renamed'].append(name)
    if 'cpus' in spec:
        cpus_raw = expand(spec['cpus'], 'cpus')
        try:
            entry['cpus'] = float(cpus_raw)
        except (TypeError, ValueError):
            report.add(
                name,
                'blocker',
                'cpus %s is not a number' % gap_repr(cpus_raw, report.secret_values),
            )
    if 'mem_limit' in spec:
        entry['memory'] = expand(spec['mem_limit'], 'mem_limit').lower().replace('b', '')
        if 'memswap_limit' in spec:
            swap = expand(spec['memswap_limit'], 'memswap_limit').lower().replace('b', '')
            if swap != entry['memory']:
                report.add(name, 'blocker', 'memswap_limit differs from mem_limit; RunSub always sets them equal')
    elif 'memswap_limit' in spec:
        report.add(name, 'blocker', 'memswap_limit without mem_limit')
    if 'pids_limit' in spec:
        raw = expand(spec['pids_limit'], 'pids_limit')
        try:
            entry['pids_limit'] = int(raw)
        except (TypeError, ValueError):
            report.add(
                name,
                'blocker',
                'pids_limit %s is not an integer' % gap_repr(raw, report.secret_values),
            )

    if 'command' in spec:
        command = _emit_command_list(name, 'command', spec['command'], report, ctx)
        if command is not None:
            entry['command'] = command
    if 'entrypoint' in spec:
        entrypoint = _emit_command_list(name, 'entrypoint', spec['entrypoint'], report, ctx)
        if entrypoint is not None:
            entry['entrypoint'] = entrypoint
    if 'user' in spec:
        entry['user'] = expand(spec['user'], 'user')
    if 'working_dir' in spec:
        entry['workdir'] = expand(spec['working_dir'], 'working_dir')
    if 'read_only' in spec:
        raw_readonly = spec['read_only']
        if isinstance(raw_readonly, bool):
            # Emit explicitly - runtime defaults missing read_only to True.
            entry['read_only'] = raw_readonly
        else:
            report.add(
                name,
                'blocker',
                'read_only must be a boolean (got %s)'
                % gap_repr(raw_readonly, report.secret_values),
            )
    if 'cap_add' in spec:
        report.add(name, 'note', 'compose cap_add ignored; RunSub keeps Docker defaults minus NET_RAW')

    restart = spec.get('restart', 'no')
    if restart in (False, 'no'):
        restart = 'no'
    elif restart == 'always':
        report.add(name, 'deviation', "restart 'always' becomes 'unless-stopped'")
        restart = 'unless-stopped'
    elif isinstance(restart, str) and restart in profiles.RESTART:
        # Keep validated enum tokens even when a secret value collides (e.g.
        # TOKEN=unless-stopped with restart: unless-stopped).
        pass
    elif isinstance(restart, bool):
        report.add(
            name,
            'blocker',
            'restart policy %s is not supported' % gap_repr(restart, report.secret_values),
        )
        restart = text(restart)
    else:
        restart = expand(restart, 'restart')
        if restart == 'always':
            report.add(name, 'deviation', "restart 'always' becomes 'unless-stopped'")
            restart = 'unless-stopped'
        elif restart in profiles.RESTART:
            # Expansion landed on a valid policy - keep it despite secret collision scrub.
            pass
    if restart not in profiles.RESTART:
        report.add(
            name,
            'blocker',
            'restart policy %s is not supported' % gap_repr(restart, report.secret_values),
        )
    entry['restart'] = restart
    if 'stop_grace_period' in spec:
        grace = expand(spec['stop_grace_period'], 'stop_grace_period')
        seconds = duration(grace, report, name, 'stop_grace_period')
        if seconds:
            entry['stop_timeout'] = int(seconds[:-1]) * (60 if seconds.endswith('m') else 1)

    env_files = coerce_sequence(spec.get('env_file'), report, name, 'env_file')
    entry['env_files'] = []
    for item in env_files:
        if isinstance(item, dict):
            path = item.get('path')
            if path is None:
                report.add(name, 'blocker', 'env_file entry is missing path')
                continue
        elif isinstance(item, str):
            path = item
        else:
            report.add(
                name,
                'blocker',
                'unsupported env_file entry %s' % gap_repr(item, report.secret_values),
            )
            continue
        if not isinstance(path, str):
            report.add(
                name,
                'blocker',
                'env_file path must be a string (got %s)' % gap_repr(path, report.secret_values),
            )
            continue
        if path.lower() in BOOLISH_SCALARS:
            report.add(
                name,
                'blocker',
                'env_file path must be a filesystem path (got boolean-like %s)'
                % gap_repr(path, report.secret_values),
            )
            continue
        # Prefer project-relative paths; still run through the shared sanitizer.
        entry['env_files'].append(sanitize_compose_string(path, report, name, 'env_file', ctx, do_expand=False))

    environment = spec.get('environment', {})
    if isinstance(environment, list):
        parsed = {}
        for item in environment:
            if not isinstance(item, str):
                report.add(
                    name,
                    'blocker',
                    'unsupported environment entry %s' % gap_repr(item, report.secret_values),
                )
                continue
            if '=' in item:
                key, value = item.split('=', 1)
            else:
                key, value = item, None
            parsed[key] = value
        environment = parsed
    elif environment is None:
        environment = {}
    elif not isinstance(environment, dict):
        report.add(name, 'blocker', 'environment must be a mapping or list')
        environment = {}
    # Never copy literal Compose environment values or ${NAME:-/:+literal} (may be secrets).
    entry['env'] = {}
    for key, value in (environment or {}).items():
        if isinstance(key, bool):
            # Loader should keep ON/YES as strings; still guard if a bool key slips through.
            key = 'true' if key else 'false'
        elif isinstance(key, (int, float)):
            key = text(key)
        elif not isinstance(key, str):
            report.add(
                name,
                'blocker',
                'environment key must be a string (got %s)' % gap_repr(key, report.secret_values),
            )
            continue
        if not envfile.NAME.fullmatch(key):
            report.add(
                name,
                'blocker',
                'environment key %s is not a valid name' % gap_repr(key, report.secret_values),
            )
            continue
        if value is None:
            entry['env'][key] = '${%s}' % key
        else:
            original = text(value)
            # Always strip :- / :+ / $${} first, then keep names-only refs or ${KEY}.
            raw = sanitize_compose_string(
                original, report, name, 'environment %s' % key, ctx, do_expand=False,
            )
            if not is_reference_expression(raw):
                # Discarded literals must join the scrub set for later volume/port/command gaps.
                _register_secret_literal(original, ctx['secret_values'], report.secret_values)
                if raw and raw != original:
                    _register_secret_literal(raw, ctx['secret_values'], report.secret_values)
                entry['env'][key] = '${%s}' % key
                report.add(
                    name,
                    'note',
                    'literal environment value for %s redacted to ${%s}; keep values in host env files'
                    % (key, key),
                )
            else:
                entry['env'][key] = raw
        for match in REFERENCE.finditer(entry['env'][key]):
            ctx['referenced'].setdefault(match.group(1), set()).add((name, match.group(2)))

    entry['volumes'] = []
    for item in coerce_sequence(spec.get('volumes'), report, name, 'volumes'):
        translate_volume(name, item, entry, ctx, report, expand)

    raw_networks = spec.get('networks')
    if raw_networks is None:
        networks = ['default']
    elif isinstance(raw_networks, dict):
        networks = []
        for net_key, net_opts in raw_networks.items():
            if isinstance(net_key, bool):
                net_key = 'true' if net_key else 'false'
            elif isinstance(net_key, (int, float)):
                net_key = text(net_key)
            if not isinstance(net_key, str):
                report.add(
                    name,
                    'blocker',
                    'network entry must be a string (got %s)'
                    % gap_repr(net_key, report.secret_values),
                )
                continue
            # Compose rejects boolean/scalar network options (e.g. default: true).
            if net_opts is not None and not isinstance(net_opts, dict):
                report.add(
                    name,
                    'blocker',
                    'network %s options must be a mapping (got %s)'
                    % (net_key, gap_repr(net_opts, report.secret_values)),
                )
                continue
            if isinstance(net_opts, dict):
                # Service-attachment options: Compose rejects network-definition bools
                # (internal/external/…) here - those belong only on top-level networks.
                for opt_key, opt_val in net_opts.items():
                    if isinstance(opt_val, bool) or (
                        isinstance(opt_val, str) and opt_val.lower() in BOOLISH_SCALARS
                    ):
                        report.add(
                            name,
                            'blocker',
                            'network %s option %s must not be a bare boolean'
                            % (net_key, gap_repr(opt_key, report.secret_values)),
                        )
                    elif isinstance(opt_val, (list, dict)) or (
                        opt_val is not None and not isinstance(opt_val, (str, int, float))
                    ):
                        report.add(
                            name,
                            'blocker',
                            'network %s option %s has an unsupported value'
                            % (net_key, gap_repr(opt_key, report.secret_values)),
                        )
            networks.append(net_key)
    else:
        networks = coerce_sequence(raw_networks, report, name, 'networks') or ['default']
    cleaned_networks = []
    for item in networks:
        if isinstance(item, str):
            cleaned_networks.append(item)
        else:
            report.add(
                name,
                'blocker',
                'network entry must be a string (got %s)' % gap_repr(item, report.secret_values),
            )
    networks = cleaned_networks or ['default']
    if len(networks) > 1:
        report.add(name, 'blocker', 'multiple networks (%s) are not supported' % ', '.join(map(str, networks)))
    entry['network'] = _map_network(networks[0] if networks else 'default', ctx['compose_networks'], report, name)

    raw_ports = coerce_sequence(spec.get('ports'), report, name, 'ports')
    entry['ports'] = []
    for item in raw_ports:
        if isinstance(item, bool) or item is None:
            report.add(
                name,
                'blocker',
                'unsupported port mapping %s' % gap_repr(item, report.secret_values),
            )
            continue
        if isinstance(item, (int, float)):
            port = text(item)
        elif isinstance(item, str):
            port = expand(item, 'port')
        elif isinstance(item, dict):
            target = item.get('target')
            published = item.get('published')
            host_ip = item.get('host_ip') or '127.0.0.1'
            if published is not None and target is not None:
                host_ip = expand(host_ip, 'port host_ip')
                published = expand(published, 'port published')
                target = expand(target, 'port target')
                port = '%s:%s:%s' % (host_ip, published, target)
            else:
                report.add(
                    name,
                    'blocker',
                    'unsupported port mapping %s' % gap_repr(item, report.secret_values),
                )
                continue
        else:
            report.add(
                name,
                'blocker',
                'unsupported port mapping %s' % gap_repr(item, report.secret_values),
            )
            continue
        entry['ports'].append(text(port))
    for port in entry['ports']:
        if not profiles.LOOPBACK_PORT.fullmatch(port):
            report.add(
                name,
                'blocker',
                'port %s is not a 127.0.0.1 binding' % gap_repr(port, report.secret_values),
            )

    depends = _depends_names(spec, report, name)
    if depends:
        cleaned_deps = [
            sanitize_compose_string(dep, report, name, 'depends_on', ctx, do_expand=False)
            for dep in depends
        ]
        entry['depends_on'] = cleaned_deps
        report.add(
            name,
            'note',
            'depends_on (%s) translated; RunSub supervisor waits for dependency health'
            % ', '.join(cleaned_deps),
        )
    if 'healthcheck' in spec:
        if isinstance(spec['healthcheck'], dict):
            translate_health(name, spec['healthcheck'], entry, report, ctx)
        else:
            report.add(
                name,
                'blocker',
                'healthcheck must be a mapping (got %s)'
                % gap_repr(spec['healthcheck'], report.secret_values),
            )

    # Unknown keys like labels already blocked above; if present as strings in future HANDLED
    # set, they must also go through sanitize_compose_string - no field-by-field exceptions.

    if entry.pop('_socket', False):
        # Do not emit deploy-socket services (Phase 3).
        return None

    if name in ctx['agent_services']:
        entry['profile'] = 'agent'
        if entry['ports']:
            report.add(name, 'blocker', 'agent services cannot publish ports')
        if 'cpus' not in entry or 'memory' not in entry:
            report.add(name, 'blocker', 'agent services must set cpus and mem_limit')

    entry['cap_add'] = sorted(profiles.CAPABILITIES)
    # Soft-validate shape against current schema when image is pinned and no prior blockers.
    if entry.get('image') and '@sha256:' in entry['image']:
        try:
            profiles.validate_service(
                {**entry, 'docker_socket': False},
                ctx['project_id'],
                str(ctx['project_dir']),
            )
        except ValueError as error:
            if not any(item['service'] == name and item['severity'] == 'blocker' for item in report.items):
                report.add(name, 'blocker', 'does not validate: %s' % error)
    return entry


def _env_names_safe(path, report):
    """Names-only read that never raises; parse failures become sanitized blockers."""
    try:
        return envfile.names([path])
    except (ValueError, OSError, UnicodeError):
        report.add(
            'env',
            'blocker',
            'env file %s could not be parsed (invalid env syntax)' % Path(path).name,
        )
        # Fall back to fail-closed line scan for names only (no values into report).
        try:
            names, _values, _errors = _parse_secret_env_text_fail_closed(
                Path(path).read_text(encoding='utf-8'), Path(path).name,
            )
            return names
        except (OSError, UnicodeError):
            return set()


def env_parity(files, ctx, report, example_files):
    """Names-only env parity. Never loads or reports secret values."""
    defined = set()
    for path in files:
        defined |= _env_names_safe(path, report)
    for name, uses in sorted(ctx['referenced'].items()):
        # operator may be None (${NAME}) or '-' / '?' - never compare None with str in sort.
        for service, operator in sorted(uses, key=lambda pair: (pair[0], pair[1] or '')):
            if name not in defined and name not in os.environ and operator is None:
                report.add(service, 'blocker', '${%s} has no default and is not defined in the env files' % name)
            if name not in defined and name not in os.environ and operator == '?':
                report.add(service, 'blocker', 'required ${%s:?} is not defined in the env files' % name)
    undefined = sorted(set(ctx['referenced']) - defined)
    summary = {
        'defined': len(defined),
        'referenced_by_compose': len(ctx['referenced']),
        'referenced_but_not_in_files': undefined,
    }
    for path in example_files:
        missing = sorted(_env_names_safe(path, report) - defined)
        summary['missing_from_files_vs_' + Path(path).name] = missing
        for name in missing:
            report.add('env', 'blocker', '%s lists %s but the env files do not define it' % (Path(path).name, name))
    return summary


def _collect_secret_material(secret_paths):
    """Names + values from secret env files. Values are for redaction only - never for lookup."""
    names, values, errors = _collect_secret_material_fail_closed(secret_paths)
    if errors:
        raise ValueError(errors[0])
    return names, values


def load_public_lookup(public_paths, process_env, secret_values):
    """Build a public interpolation lookup that never exposes :- default literals.

    Vars whose raw values contained `${NAME:-literal}` are blocked from expansion
    (treated like secret-backed) so `TAG=${TOKEN:-SECRET}` cannot become SECRET in images.

    Returns ``(lookup, blocked_names, secret_values, errors)``. Read/parse failures
    become sanitized blocker messages (never raise ValueError/UnicodeDecodeError).
    """
    blocked = set()
    raw_map = {}
    errors: list[str] = []
    for path in public_paths:
        label = Path(path).name
        try:
            raw_text = Path(path).read_text(encoding='utf-8')
        except UnicodeDecodeError:
            errors.append('public env file %s could not be read (invalid UTF-8)' % label)
            continue
        except OSError:
            errors.append('public env file %s could not be read' % label)
            continue
        try:
            parsed = envfile.parse(raw_text)
        except ValueError:
            errors.append(
                'public env file %s could not be parsed (invalid env syntax)' % label,
            )
            continue
        for name, (raw, literal) in parsed.items():
            if literal:
                raw_map[name] = raw
                continue
            cleaned, stripped, literals = strip_defaults_nested(raw)
            secret_values |= {item for item in literals if item}
            if stripped:
                blocked.add(name)
                continue
            raw_map[name] = cleaned

    values = {}

    def resolve(name, chain=frozenset()):
        if name in process_env:
            candidate = process_env[name]
            if not isinstance(candidate, str):
                return text(candidate)
            cleaned, stripped, literals = strip_defaults_nested(candidate)
            secret_values |= {item for item in literals if item}
            if stripped:
                blocked.add(name)
                return None
            return cleaned
        if name in blocked or name not in raw_map:
            return None
        if name in chain:
            raise ValueError('Circular env reference: ' + name)
        return expand_public_nested(raw_map[name], lambda other: resolve(other, chain | {name}))

    for name in raw_map:
        if name in blocked:
            continue
        try:
            resolved = resolve(name)
        except ValueError:
            continue
        if resolved is not None:
            values[name] = resolved

    def lookup(name):
        if name in process_env:
            return resolve(name)
        if name in blocked:
            return None
        return values.get(name)

    return lookup, blocked, secret_values, errors


def run_parity(
    compose_path,
    *,
    project_dir=None,
    env_files=None,
    env_examples=None,
    digests=None,
    bind_map=None,
    agent_services=None,
    project_id=DEFAULT_PROJECT_ID,
    process_env=None,
):
    """Translate a Compose file into services.json candidates + gap findings.

    Returns dict with keys: project, services (list), config (emit doc), findings,
    blockers (int), env (summary), services_translated.
    Never includes env secret values in findings or config.

    ``bind_map`` is an optional operator map of host bind sources → project-scoped
    paths (see ``bind_rewrite``). Outside-project binds without a map entry are
    blockers and are never emitted.
    """
    compose_path = Path(compose_path).resolve()
    compose = load_compose_yaml(compose_path)
    project_dir = Path(project_dir).resolve() if project_dir else compose_path.parent
    env_paths = []
    for item in env_files or []:
        path = Path(item)
        env_paths.append(path if path.is_absolute() else (project_dir / path))

    public_paths = [path for path in env_paths if not is_secret_env_path(path)]
    secret_paths = [path for path in env_paths if is_secret_env_path(path)]
    secret_names, secret_values, secret_file_errors = _collect_secret_material_fail_closed(secret_paths)
    # Also seed from Compose-declared env_file: .env.secrets (no CLI --env-file required).
    declared_names, declared_values, declared_errors = collect_compose_declared_secret_files(
        compose, project_dir,
    )
    secret_names |= declared_names
    secret_values |= declared_values
    secret_file_errors.extend(declared_errors)
    # Register discarded Compose environment literals before any field translation.
    secret_values |= collect_compose_literal_secrets(compose)

    process_env = {} if process_env is None else process_env
    lookup, blocked_expand_names, secret_values, public_file_errors = load_public_lookup(
        public_paths, process_env, secret_values,
    )
    digest_map = digests or {}
    if isinstance(digest_map, (str, Path)):
        digest_map = json.loads(Path(digest_map).read_text(encoding='utf-8'))
        if not isinstance(digest_map, dict):
            raise ComposeImportError('digests file must be a JSON object')

    bind_lookup = {}
    bind_map_errors = []
    if bind_map:
        try:
            if isinstance(bind_map, (str, Path)):
                bind_lookup = normalize_bind_map(load_bind_map(bind_map), project_dir)
            else:
                bind_lookup = normalize_bind_map(bind_map, project_dir)
        except (OSError, ValueError, RuntimeError, json.JSONDecodeError) as error:
            bind_map_errors.append('bind map could not be loaded: %s' % error)

    report = Report(secret_values)
    for message in bind_map_errors:
        report.add('project', 'blocker', message)
    for message in secret_file_errors:
        report.add('env', 'blocker', message)
    for message in public_file_errors:
        report.add('env', 'blocker', message)
    raw_top_networks = compose.get('networks')
    if raw_top_networks is not None and not isinstance(raw_top_networks, dict):
        report.add(
            'project',
            'blocker',
            'top-level networks must be a mapping (got %s)'
            % gap_repr(raw_top_networks, report.secret_values),
        )
        compose_networks = {}
    else:
        compose_networks = raw_top_networks or {}
    for net_key, net_opts in compose_networks.items():
        if net_opts is not None and not isinstance(net_opts, dict):
            report.add(
                'project',
                'blocker',
                'top-level network %s options must be a mapping (got %s)'
                % (text(net_key), gap_repr(net_opts, report.secret_values)),
            )
        elif isinstance(net_opts, dict):
            for opt_key, opt_val in net_opts.items():
                opt_name = opt_key if isinstance(opt_key, str) else text(opt_key)
                if opt_name in NETWORK_BOOL_OPTIONS and (
                    isinstance(opt_val, bool)
                    or (
                        isinstance(opt_val, str)
                        and opt_val.lower() in BOOLISH_SCALARS
                    )
                ):
                    continue
                if isinstance(opt_val, bool) or (
                    isinstance(opt_val, str) and opt_val.lower() in BOOLISH_SCALARS
                ):
                    report.add(
                        'project',
                        'blocker',
                        'top-level network %s option %s must not be a bare boolean'
                        % (text(net_key), gap_repr(opt_key, report.secret_values)),
                    )
                elif isinstance(opt_val, (list, dict)):
                    report.add(
                        'project',
                        'blocker',
                        'top-level network %s option %s has an unsupported value'
                        % (text(net_key), gap_repr(opt_key, report.secret_values)),
                    )
    ctx = {
        'project': project_dir.name,
        'project_dir': project_dir,
        'project_id': project_id,
        'lookup': lookup,
        'volumes': compose.get('volumes') if isinstance(compose.get('volumes'), dict) else {},
        'compose_networks': compose_networks if isinstance(compose_networks, dict) else {},
        'digests': digest_map,
        'bind_map': bind_lookup,
        'referenced': {},
        'agent_services': set(agent_services or ()),
        'renamed': [],
        'secret_names': secret_names | blocked_expand_names,
        'secret_values': secret_values,
        'blocked_expand_names': blocked_expand_names,
    }
    if compose.get('name') is not None:
        project = sanitize_compose_string(compose['name'], report, 'project', 'project name', ctx)
    else:
        project = project_dir.name
    ctx['project'] = project
    services = []
    services_raw = compose.get('services') or {}
    if not isinstance(services_raw, dict):
        report.add('project', 'blocker', 'compose services must be a mapping')
        services_raw = {}
    for name, spec in services_raw.items():
        if not isinstance(name, str):
            report.add(
                'project',
                'blocker',
                'service name must be a string (got %s)' % gap_repr(name, report.secret_values),
            )
            continue
        entry = translate_service(name, spec, ctx, report)
        if entry:
            services.append(entry)

    env_summary = env_parity(env_paths, ctx, report, [Path(p) for p in (env_examples or [])])
    if ctx['renamed']:
        report.add(
            'runner',
            'deviation',
            'container_name changes to runsub-<project>-<service> for %d services; '
            'service-name DNS is kept with a network alias'
            % len(ctx['renamed']),
        )
    report.add(
        'runner',
        'deviation',
        'every service gains no-new-privileges and loses NET_RAW (other Docker default capabilities are kept)',
    )
    report.add(
        'runner',
        'note',
        'images are never pulled by the supervisor (--pull=never); pull/pin them before it runs',
    )

    config = {
        'project_id': project_id,
        'project_root': str(project_dir),
        'allow_egress': any(item.get('network') == 'egress' for item in services),
        'services': services,
    }
    # Scrub with the full set (env files + discarded Compose literals collected during translate).
    all_secrets = secret_values | ctx['secret_values'] | report.secret_values
    # Count blockers before scrub so a secret equal to ``blocker`` cannot zero the exit code.
    blocker_count = len([item for item in report.items if item['severity'] == 'blocker'])
    config = scrub_tree(config, all_secrets)
    services = config['services']
    findings = scrub_tree(report.items, all_secrets)
    # Late-registered secrets (e.g. command ${:-defaults}) must also scrub project metadata.
    project = scrub_secrets(text(project), all_secrets)
    env_summary = scrub_tree(env_summary, all_secrets)
    # Re-validate after scrub so corrupted schema fields cannot exit 0 quietly.
    for service in services:
        if not service.get('image') or '@sha256:' not in service.get('image', ''):
            continue
        try:
            profiles.validate_service(
                {**service, 'docker_socket': False},
                project_id,
                str(project_dir),
            )
        except ValueError as error:
            message = scrub_secrets('post-scrub schema invalid: %s' % error, all_secrets)
            findings.append({
                'service': service.get('name') or 'project',
                'severity': 'blocker',
                'message': message,
            })
            blocker_count += 1
    # Dependency graph (missing targets / cycles) - same checks as profiles.validate_services.
    for service_name, message in dependency_graph_errors(services):
        findings.append({
            'service': service_name,
            'severity': 'blocker',
            'message': scrub_secrets(message, all_secrets),
        })
        blocker_count += 1
    # Full-list caps that validate_services enforces (e.g. >100 services).
    if len(services) > 100:
        findings.append({
            'service': 'project',
            'severity': 'blocker',
            'message': 'Invalid service list',
        })
        blocker_count += 1
    return {
        'project': project,
        'services_translated': [item['name'] for item in services],
        'services': services,
        'config': config,
        'env': env_summary,
        'findings': findings,
        'blockers': blocker_count,
        'discovery': False,
        'note': 'Compose parity is offline assistance only; project SoT is runsub.yaml',
    }



def load_parity(
    compose_path,
    *,
    digests_path=None,
    bind_map_path=None,
    project_dir=None,
    env_files=None,
    env_examples=None,
    agent_services=None,
    project_id=DEFAULT_PROJECT_ID,
):
    digests = None
    if digests_path:
        digests = json.loads(Path(digests_path).read_text(encoding='utf-8'))
        if not isinstance(digests, dict):
            raise ComposeImportError('digests file must be a JSON object')
    bind_map = None
    if bind_map_path:
        try:
            bind_map = load_bind_map(bind_map_path)
            # Normalize early so unknown ~user keys fail as ComposeImportError (CLI exit 2),
            # not an uncaught RuntimeError traceback during translate.
            project = Path(project_dir).resolve() if project_dir else Path(compose_path).resolve().parent
            bind_map = normalize_bind_map(bind_map, project)
        except (OSError, ValueError, RuntimeError, json.JSONDecodeError) as error:
            raise ComposeImportError('bind map could not be loaded: %s' % error) from error
    return run_parity(
        compose_path,
        project_dir=project_dir,
        env_files=env_files,
        env_examples=env_examples,
        digests=digests,
        bind_map=bind_map,
        agent_services=agent_services,
        project_id=project_id,
    )


def gap_dict(result):
    """Public gap document: findings without any env values."""
    return {
        'project': result['project'],
        'services_translated': result['services_translated'],
        'env': result['env'],
        'findings': result['findings'],
        'blockers': result['blockers'],
        'discovery': False,
        'note': result.get('note'),
    }
