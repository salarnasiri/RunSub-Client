"""RunSub YAML profile — zero-dependency strict subset (phases D1).

Allowed: block maps/sequences, plain/quoted scalars, `|` / `>` blocks, comments,
ints/bools/null. Rejected: anchors/aliases, tags, merge keys, multi-document,
duplicate keys, flow maps `{…}`, complex flow.
"""
from __future__ import annotations

import re

class YamlProfileError(ValueError):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__('%s: %s' % (code, message))


_BOOL = {'true': True, 'false': False, 'True': True, 'False': False, 'TRUE': True, 'FALSE': False}
_NULL = {'null': None, 'Null': None, 'NULL': None, '~': None}


def parse(text: str):
    if text.startswith('\ufeff'):
        text = text[1:]
    lines = _split_lines(text)
    # Strip a single leading --- document start; any later column-0 marker is multi-doc.
    # Indented `---` is block-scalar text (for example a markdown rule in a prompt).
    start = 0
    if lines and lines[0].rstrip() == '---':
        start = 1
    filtered = []
    for line in lines[start:]:
        if line.rstrip() in {'---', '...'} or line.startswith('--- '):
            raise YamlProfileError('E_YAML_MULTI_DOC', 'multi-document YAML is not allowed')
        filtered.append(line)
    value, index = _parse_block(filtered, 0, 0)
    while index < len(filtered) and _blank_or_comment(filtered[index]):
        index += 1
    if index < len(filtered):
        raise YamlProfileError('E_YAML_PARSE', 'unexpected trailing content at line %d' % (index + 1))
    return value


def _split_lines(text: str) -> list:
    # Only LF / CRLF break lines (YAML 1.2). Must match splitLines in loader.mjs:
    # str.splitlines() would also break on U+2028, U+0085, form feed, and lone CR.
    lines = text.split('\n')
    if lines and lines[-1] == '':
        lines.pop()
    return [line[:-1] if line.endswith('\r') else line for line in lines]


def _blank_or_comment(line: str) -> bool:
    stripped = line.strip()
    return not stripped or stripped.startswith('#')


def _indent(line: str) -> int:
    if not line.strip() or line.strip().startswith('#'):
        return -1
    return len(line) - len(line.lstrip(' '))


def _parse_block(lines, index, min_indent):
    while index < len(lines) and _blank_or_comment(lines[index]):
        index += 1
    if index >= len(lines):
        return None, index
    indent = _indent(lines[index])
    if indent < min_indent:
        return None, index
    line = lines[index]
    stripped = line.strip()
    if stripped.startswith('- ') or stripped == '-':
        return _parse_sequence(lines, index, indent)
    if ':' in _strip_comment(stripped) or stripped.endswith(':'):
        return _parse_mapping(lines, index, indent)
    # Bare scalar at this indent.
    value, index = _parse_scalar_line(lines, index)
    return value, index


def _strip_comment(text: str) -> str:
    in_single = in_double = False
    for i, ch in enumerate(text):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == '#' and not in_single and not in_double:
            if i == 0 or text[i - 1].isspace():
                return text[:i].rstrip()
    return text.rstrip()


def _parse_mapping(lines, index, indent):
    result = {}
    while index < len(lines):
        while index < len(lines) and _blank_or_comment(lines[index]):
            index += 1
        if index >= len(lines):
            break
        current = _indent(lines[index])
        if current < indent:
            break
        if current > indent:
            raise YamlProfileError('E_YAML_PARSE', 'unexpected indent at line %d' % (index + 1))
        stripped = _strip_comment(lines[index].strip())
        if stripped.startswith('{'):
            raise YamlProfileError('E_YAML_FLOW', 'flow mappings are not allowed')
        if stripped.startswith('-'):
            break
        if ':' not in stripped and not stripped.endswith(':'):
            break
        key, _, rest = stripped.partition(':')
        key = key.strip()
        if not key:
            raise YamlProfileError('E_YAML_PARSE', 'empty key at line %d' % (index + 1))
        _check_node_properties(key)
        if key == '<<':
            raise YamlProfileError('E_YAML_MERGE', 'merge keys are not allowed')
        if key in result:
            raise YamlProfileError('E_YAML_DUP_KEY', 'duplicate key %r' % key)
        rest = rest.strip()
        index += 1
        if rest in ('|', '>', '|-', '>-', '|+', '>+'):
            value, index = _parse_block_scalar(lines, index, indent + 1, rest[0], chomp=rest[1:] if len(rest) > 1 else '')
        elif rest == '':
            # Nested value or empty.
            nested, index = _parse_block(lines, index, indent + 1)
            value = {} if nested is None else nested
            # Distinguish empty key with no nested content → null
            if nested is None:
                value = None
        else:
            value = _parse_scalar_token(rest)
        result[key] = value
    return result, index


def _parse_sequence(lines, index, indent):
    result = []
    while index < len(lines):
        while index < len(lines) and _blank_or_comment(lines[index]):
            index += 1
        if index >= len(lines):
            break
        current = _indent(lines[index])
        if current < indent:
            break
        if current > indent:
            raise YamlProfileError('E_YAML_PARSE', 'unexpected indent at line %d' % (index + 1))
        stripped = _strip_comment(lines[index].strip())
        if stripped.startswith('['):
            raise YamlProfileError('E_YAML_FLOW', 'flow sequences are not allowed in this profile')
        if not (stripped.startswith('- ') or stripped == '-'):
            break
        item = stripped[1:].lstrip()
        index += 1
        if item in ('|', '>', '|-', '>-', '|+', '>+'):
            value, index = _parse_block_scalar(lines, index, indent + 2, item[0], chomp=item[1:] if len(item) > 1 else '')
        elif item == '':
            nested, index = _parse_block(lines, index, indent + 1)
            value = nested
        elif item.startswith('{'):
            raise YamlProfileError('E_YAML_FLOW', 'flow mappings are not allowed')
        elif ':' in item and not (item.startswith("'") or item.startswith('"')):
            # Inline map start on the same line as `- key: value`
            # Re-parse as a mapping by synthesizing a virtual line.
            fake = [' ' * (indent + 2) + item]
            # Continue consuming following lines at deeper indent into fake buffer.
            # Blank and comment-looking lines stay: they may be block-scalar content.
            while index < len(lines):
                nxt = _indent(lines[index])
                if nxt > indent or nxt == -1:
                    fake.append(lines[index])
                    index += 1
                else:
                    break
            value, _ = _parse_mapping(fake, 0, indent + 2)
        else:
            value = _parse_scalar_token(item)
        result.append(value)
    return result, index


def _parse_block_scalar(lines, index, min_indent, style, chomp=''):
    collected = []
    block_indent = None
    while index < len(lines):
        line = lines[index]
        if not line.strip():
            collected.append('')
            index += 1
            continue
        indent = len(line) - len(line.lstrip(' '))
        if indent < min_indent and line.strip():
            break
        if block_indent is None:
            block_indent = indent
        collected.append(line[block_indent:])
        index += 1
    trailing = 0
    while collected and collected[-1] == '':
        collected.pop()
        trailing += 1
    if style == '|':
        text = '\n'.join(collected)
    else:
        # Folded `>`: single breaks become spaces; each blank line is one kept newline.
        text = ''
        breaks = 0
        for row in collected:
            if not row.strip():
                breaks += 1
                continue
            if text:
                text += '\n' * breaks if breaks else ' '
            else:
                text += '\n' * breaks
            text += row.strip()
            breaks = 0
    if collected and chomp != '-':
        text += '\n' * (1 + trailing if chomp == '+' else 1)
    return text, index


def _parse_scalar_line(lines, index):
    stripped = _strip_comment(lines[index].strip())
    index += 1
    return _parse_scalar_token(stripped), index


_SIMPLE_ESCAPES = {'n': '\n', 'r': '\r', 't': '\t', 'b': '\b', 'f': '\f', '\\': '\\', "'": "'", '"': '"'}
_HEX_ESCAPE_WIDTH = {'x': 2, 'u': 4, 'U': 8}
_HEX = re.compile(r'[0-9a-fA-F]+')


def _decode_double_quoted(token: str) -> str:
    # Must stay byte-for-byte identical to decodeDoubleQuoted in loader.mjs (manifestSha parity).
    body = token[1:-1]
    out = []
    i = 0
    while i < len(body):
        ch = body[i]
        if ch != '\\':
            out.append(ch)
            i += 1
            continue
        i += 1
        if i >= len(body):
            out.append('\\')
            break
        ch = body[i]
        if ch in _SIMPLE_ESCAPES:
            out.append(_SIMPLE_ESCAPES[ch])
            i += 1
        elif ch in _HEX_ESCAPE_WIDTH:
            width = _HEX_ESCAPE_WIDTH[ch]
            digits = body[i + 1:i + 1 + width]
            if len(digits) != width or not _HEX.fullmatch(digits):
                raise YamlProfileError('E_YAML_PARSE', 'invalid \\%s escape' % ch)
            point = int(digits, 16)
            if point > 0x10FFFF or 0xD800 <= point <= 0xDFFF:
                raise YamlProfileError('E_YAML_PARSE', 'invalid \\%s escape' % ch)
            out.append(chr(point))
            i += 1 + width
        else:
            out.append(ch)
            i += 1
    return ''.join(out)


def _check_node_properties(token: str):
    # Anchors, aliases, and tags can only open a node; mid-text `*`, `&`, `!` are plain text.
    if re.match(r'[&*][^\s]', token):
        raise YamlProfileError('E_YAML_ANCHOR', 'anchors and aliases are not allowed')
    if token.startswith('!'):
        raise YamlProfileError('E_YAML_TAG', 'YAML tags are not allowed')


def _parse_scalar_token(token: str):
    if token.startswith('{') or token.startswith('['):
        raise YamlProfileError('E_YAML_FLOW', 'flow collections are not allowed')
    _check_node_properties(token)
    if len(token) >= 2 and token[0] == token[-1] == '"':
        return _decode_double_quoted(token)
    if len(token) >= 2 and token[0] == token[-1] == "'":
        return token[1:-1].replace("''", "'")
    if token in _BOOL:
        return _BOOL[token]
    if token in _NULL:
        return _NULL[token]
    if re.fullmatch(r'-?[0-9]+', token):
        return int(token)
    return token
