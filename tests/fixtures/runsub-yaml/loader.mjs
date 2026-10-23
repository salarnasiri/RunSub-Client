import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';

const CONFIG_NAME = 'runsub.yaml';
const PROMPT_DIR = 'runsub.d';
const SCHEMA_VERSION = 1;
const PROMPT_MAX_CHARS = 2000;
const YAML_MAX_BYTES = 64 * 1024;
const PROMPT_DIR_MAX_FILES = 50;
const MAX_AGENTS = 50;
const MAX_WORKFLOWS = 20;
const MAX_STEPS = 20;
const MAX_SERVICES = 100;
const INLINE_PROMPT_LINE_HINT = 10;

const TOP_KEYS = new Set(['version', 'project', 'agents', 'workflows', 'services']);
const PROJECT_KEYS = new Set(['name', 'slug', 'description']);
const AGENT_KEYS = new Set(['id', 'kind', 'prompt', 'prompt_file']);
const WORKFLOW_KEYS = new Set(['id', 'steps', 'schedule']);
const STEP_KEYS = new Set(['agent']);
const SCHEDULE_KEYS = new Set(['cron', 'interval_seconds', 'timezone', 'missed', 'concurrency', 'enabled']);
const SERVICE_KEYS = new Set(['id', 'role', 'description']);

const EXEC_KEYS = new Set([
  'image', 'command', 'entrypoint', 'env', 'environment', 'env_files', 'volumes',
  'ports', 'docker_socket', 'cap_add', 'token',
]);
const SECRET_SHAPED_KEY = /^(api[_-]?key|credential|token|password.*|passwd|secret.*)$/i;

const AGENT_ID = /^[a-zA-Z0-9_-]{1,60}$/;
const WORKFLOW_ID = AGENT_ID;
const SERVICE_ID = /^[a-z0-9][a-z0-9_.-]{0,62}$/;
const SLUG = /^[a-z0-9][a-z0-9-]{0,62}$/;
const MISSED_YAML = new Set(['skip', 'once', 'catch-up']);
const CONCURRENCY = new Set(['forbid', 'allow']);
const AGENT_KINDS = new Set(['maintenance', 'content']);

const BOOL = {
  true: true, false: false, True: true, False: false, TRUE: true, FALSE: false,
};
const NULL = { null: null, Null: null, NULL: null, '~': null };

function yamlProfileError(code, message) {
  const err = new Error(`${code}: ${message}`);
  err.code = code;
  return err;
}

function projectConfigError(code, message) {
  const err = new Error(`${code}: ${message}`);
  err.code = code;
  return err;
}

function blankOrComment(line) {
  const stripped = line.trim();
  return !stripped || stripped.startsWith('#');
}

function indent(line) {
  if (!line.trim() || line.trim().startsWith('#')) return -1;
  return line.length - line.replace(/^ */, '').length;
}

function stripComment(text) {
  let inSingle = false;
  let inDouble = false;
  for (let i = 0; i < text.length; i++) {
    const ch = text[i];
    if (ch === "'" && !inDouble) inSingle = !inSingle;
    else if (ch === '"' && !inSingle) inDouble = !inDouble;
    else if (ch === '#' && !inSingle && !inDouble) {
      if (i === 0 || /\s/.test(text[i - 1])) return text.slice(0, i).trimEnd();
    }
  }
  return text.trimEnd();
}

// Must stay identical to _decode_double_quoted in runsub_client/yaml_profile.py (manifestSha parity).
function decodeDoubleQuoted(token) {
  const body = token.slice(1, -1);
  let out = '';
  for (let i = 0; i < body.length; i++) {
    if (body[i] !== '\\') {
      out += body[i];
      continue;
    }
    i++;
    if (i >= body.length) {
      out += '\\';
      break;
    }
    const ch = body[i];
    if (ch === 'n') out += '\n';
    else if (ch === 'r') out += '\r';
    else if (ch === 't') out += '\t';
    else if (ch === 'b') out += '\b';
    else if (ch === 'f') out += '\f';
    else if (ch === '\\' || ch === "'" || ch === '"') out += ch;
    else if (ch === 'x' || ch === 'u' || ch === 'U') {
      const width = ch === 'x' ? 2 : ch === 'u' ? 4 : 8;
      const digits = body.slice(i + 1, i + 1 + width);
      if (digits.length !== width || !/^[0-9a-fA-F]+$/.test(digits)) {
        throw yamlProfileError('E_YAML_PARSE', `invalid \\${ch} escape`);
      }
      const point = parseInt(digits, 16);
      if (point > 0x10ffff || (point >= 0xd800 && point <= 0xdfff)) {
        throw yamlProfileError('E_YAML_PARSE', `invalid \\${ch} escape`);
      }
      out += String.fromCodePoint(point);
      i += width;
    } else out += ch;
  }
  return out;
}

// Anchors, aliases, and tags can only open a node; mid-text `*`, `&`, `!` are plain text.
function checkNodeProperties(token) {
  if (/^[&*]\S/.test(token)) throw yamlProfileError('E_YAML_ANCHOR', 'anchors and aliases are not allowed');
  if (token.startsWith('!')) throw yamlProfileError('E_YAML_TAG', 'YAML tags are not allowed');
}

function parseScalarToken(token) {
  if (token.startsWith('{') || token.startsWith('[')) {
    throw yamlProfileError('E_YAML_FLOW', 'flow collections are not allowed');
  }
  checkNodeProperties(token);
  if (token.length >= 2 && token[0] === '"' && token[token.length - 1] === '"') {
    return decodeDoubleQuoted(token);
  }
  if (token.length >= 2 && token[0] === "'" && token[token.length - 1] === "'") {
    return token.slice(1, -1).replace(/''/g, "'");
  }
  if (Object.hasOwn(BOOL, token)) return BOOL[token];
  if (Object.hasOwn(NULL, token)) return NULL[token];
  if (/^-?[0-9]+$/.test(token)) return Number.parseInt(token, 10);
  return token;
}

function parseBlockScalar(lines, index, minIndent, style, chomp = '') {
  const collected = [];
  let blockIndent = null;
  while (index < lines.length) {
    const line = lines[index];
    if (!line.trim()) {
      collected.push('');
      index++;
      continue;
    }
    const lineIndent = line.length - line.replace(/^ */, '').length;
    if (lineIndent < minIndent && line.trim()) break;
    if (blockIndent === null) blockIndent = lineIndent;
    collected.push(line.slice(blockIndent));
    index++;
  }
  let trailing = 0;
  while (collected.length && collected[collected.length - 1] === '') {
    collected.pop();
    trailing++;
  }
  let text;
  if (style === '|') {
    text = collected.join('\n');
  } else {
    // Folded `>`: single breaks become spaces; each blank line is one kept newline.
    text = '';
    let breaks = 0;
    for (const row of collected) {
      if (!row.trim()) {
        breaks++;
        continue;
      }
      if (text) text += breaks ? '\n'.repeat(breaks) : ' ';
      else text += '\n'.repeat(breaks);
      text += row.trim();
      breaks = 0;
    }
  }
  if (collected.length && chomp !== '-') text += '\n'.repeat(chomp === '+' ? 1 + trailing : 1);
  return { value: text, index };
}

function parseScalarLine(lines, index) {
  const stripped = stripComment(lines[index].trim());
  index++;
  return { value: parseScalarToken(stripped), index };
}

function parseMapping(lines, index, mapIndent) {
  const result = {};
  while (index < lines.length) {
    while (index < lines.length && blankOrComment(lines[index])) index++;
    if (index >= lines.length) break;
    const current = indent(lines[index]);
    if (current < mapIndent) break;
    if (current > mapIndent) {
      throw yamlProfileError('E_YAML_PARSE', `unexpected indent at line ${index + 1}`);
    }
    const stripped = stripComment(lines[index].trim());
    if (stripped.startsWith('{')) {
      throw yamlProfileError('E_YAML_FLOW', 'flow mappings are not allowed');
    }
    if (stripped.startsWith('-')) break;
    if (!stripped.includes(':') && !stripped.endsWith(':')) break;
    const colon = stripped.indexOf(':');
    const key = stripped.slice(0, colon).trim();
    if (!key) throw yamlProfileError('E_YAML_PARSE', `empty key at line ${index + 1}`);
    checkNodeProperties(key);
    if (key === '<<') throw yamlProfileError('E_YAML_MERGE', 'merge keys are not allowed');
    if (Object.hasOwn(result, key)) {
      throw yamlProfileError('E_YAML_DUP_KEY', `duplicate key '${key}'`);
    }
    let rest = stripped.slice(colon + 1).trim();
    index++;
    let value;
    if (['|', '>', '|-', '>-', '|+', '>+'].includes(rest)) {
      const chomp = rest.length > 1 ? rest.slice(1) : '';
      ({ value, index } = parseBlockScalar(lines, index, mapIndent + 1, rest[0], chomp));
    } else if (rest === '') {
      const nested = parseBlock(lines, index, mapIndent + 1);
      index = nested.index;
      value = nested.value === null ? null : (nested.value ?? {});
    } else value = parseScalarToken(rest);
    result[key] = value;
  }
  return { value: result, index };
}

function parseSequence(lines, index, seqIndent) {
  const result = [];
  while (index < lines.length) {
    while (index < lines.length && blankOrComment(lines[index])) index++;
    if (index >= lines.length) break;
    const current = indent(lines[index]);
    if (current < seqIndent) break;
    if (current > seqIndent) {
      throw yamlProfileError('E_YAML_PARSE', `unexpected indent at line ${index + 1}`);
    }
    const stripped = stripComment(lines[index].trim());
    if (stripped.startsWith('[')) {
      throw yamlProfileError('E_YAML_FLOW', 'flow sequences are not allowed in this profile');
    }
    if (!(stripped.startsWith('- ') || stripped === '-')) break;
    const item = stripped.slice(1).trimStart();
    index++;
    let value;
    if (['|', '>', '|-', '>-', '|+', '>+'].includes(item)) {
      const chomp = item.length > 1 ? item.slice(1) : '';
      ({ value, index } = parseBlockScalar(lines, index, seqIndent + 2, item[0], chomp));
    } else if (item === '') {
      const nested = parseBlock(lines, index, seqIndent + 1);
      index = nested.index;
      value = nested.value;
    } else if (item.startsWith('{')) {
      throw yamlProfileError('E_YAML_FLOW', 'flow mappings are not allowed');
    } else if (item.includes(':') && !item.startsWith("'") && !item.startsWith('"')) {
      const fake = [' '.repeat(seqIndent + 2) + item];
      // Blank and comment-looking lines stay: they may be block-scalar content.
      while (index < lines.length) {
        const nxt = indent(lines[index]);
        if (nxt > seqIndent || nxt === -1) {
          fake.push(lines[index]);
          index++;
        } else break;
      }
      ({ value } = parseMapping(fake, 0, seqIndent + 2));
    } else value = parseScalarToken(item);
    result.push(value);
  }
  return { value: result, index };
}

function parseBlock(lines, index, minIndent) {
  while (index < lines.length && blankOrComment(lines[index])) index++;
  if (index >= lines.length) return { value: null, index };
  const lineIndent = indent(lines[index]);
  if (lineIndent < minIndent) return { value: null, index };
  const stripped = lines[index].trim();
  if (stripped.startsWith('- ') || stripped === '-') {
    return parseSequence(lines, index, lineIndent);
  }
  if (stripped.includes(':') || stripped.endsWith(':')) {
    return parseMapping(lines, index, lineIndent);
  }
  return parseScalarLine(lines, index);
}

// Only LF / CRLF break lines (YAML 1.2). Must match _split_lines in yaml_profile.py;
// a final newline does not start an extra empty line.
function splitLines(text) {
  const lines = text.split('\n');
  if (lines.length && lines[lines.length - 1] === '') lines.pop();
  return lines.map((line) => (line.endsWith('\r') ? line.slice(0, -1) : line));
}

export function parseYaml(text) {
  if (text.startsWith('\ufeff')) text = text.slice(1);
  const lines = splitLines(text);
  // Strip a single leading --- document start; any later column-0 marker is multi-doc.
  // Indented `---` is block-scalar text (for example a markdown rule in a prompt).
  let start = 0;
  if (lines.length && lines[0].trimEnd() === '---') start = 1;
  const filtered = [];
  for (const line of lines.slice(start)) {
    if (line.trimEnd() === '---' || line.trimEnd() === '...' || line.startsWith('--- ')) {
      throw yamlProfileError('E_YAML_MULTI_DOC', 'multi-document YAML is not allowed');
    }
    filtered.push(line);
  }
  const parsed = parseBlock(filtered, 0, 0);
  let index = parsed.index;
  while (index < filtered.length && blankOrComment(filtered[index])) index++;
  if (index < filtered.length) {
    throw yamlProfileError('E_YAML_PARSE', `unexpected trailing content at line ${index + 1}`);
  }
  return parsed.value;
}

function cronField(source, low, high) {
  const found = new Set();
  for (const part of source.split(',')) {
    let value;
    let increment = 1;
    const slash = part.indexOf('/');
    if (slash >= 0) {
      value = part.slice(0, slash);
      increment = Number.parseInt(part.slice(slash + 1), 10);
    } else value = part;
    if (increment < 1) throw new Error('Invalid cron step');
    let start;
    let end;
    if (value === '*') {
      start = low;
      end = high;
    } else if (value.includes('-')) {
      const [a, b] = value.split('-', 2);
      start = Number.parseInt(a, 10);
      end = Number.parseInt(b, 10);
    } else {
      start = end = Number.parseInt(value, 10);
    }
    if (start < low || end > high || start > end) throw new Error('Cron field out of range');
    for (let n = start; n <= end; n += increment) found.add(n);
  }
  return found;
}

class Cron {
  constructor(expression, zone = 'UTC') {
    const parts = expression.split(/\s+/);
    if (parts.length !== 5) throw new Error('Cron requires five fields');
    this.parts = parts;
    const bounds = [[0, 59], [0, 23], [1, 31], [1, 12], [0, 7]];
    this.fields = parts.map((p, i) => cronField(p, bounds[i][0], bounds[i][1]));
    if (zone === 'UTC') this.zone = 'UTC';
    else {
      try {
        Intl.DateTimeFormat(undefined, { timeZone: zone });
      } catch {
        throw new Error(`Unknown timezone: ${zone}`);
      }
      this.zone = zone;
    }
  }
}

function warn(findings, warnPath, message, severity = 'warning') {
  findings.push({ severity, path: warnPath, message });
}

function scanForbiddenKeys(node, nodePath) {
  if (node && typeof node === 'object' && !Array.isArray(node)) {
    for (const [key, value] of Object.entries(node)) {
      const lowered = typeof key === 'string' ? key.toLowerCase() : '';
      const here = nodePath ? `${nodePath}.${key}` : key;
      if (EXEC_KEYS.has(key) || EXEC_KEYS.has(lowered)) {
        throw projectConfigError('E_EXEC_FIELD', `${here}: execution fields belong in host services.json`);
      }
      if (SECRET_SHAPED_KEY.test(lowered)) {
        throw projectConfigError('E_SECRET', `${here}: secret-shaped keys are forbidden in yaml`);
      }
      scanForbiddenKeys(value, here);
    }
  } else if (Array.isArray(node)) {
    node.forEach((item, index) => scanForbiddenKeys(item, `${nodePath}[${index}]`));
  }
}

// Must match _prompt_lines in project_config.py: a final newline ends the last line.
function promptLines(text) {
  const lines = text.split('\n');
  if (lines[lines.length - 1] === '') lines.pop();
  return lines.length;
}

function isRelativeTo(child, parent) {
  const rel = path.relative(parent, child);
  return rel === '' || (!rel.startsWith('..') && !path.isAbsolute(rel));
}

function findConfigPath(root) {
  const candidate = path.join(root, CONFIG_NAME);
  try {
    if (fs.statSync(candidate).isFile()) return candidate;
  } catch {
    /* missing */
  }
  return null;
}

function loadYamlMapping(configPath) {
  const raw = fs.readFileSync(configPath);
  if (raw.length > YAML_MAX_BYTES) {
    throw projectConfigError('E_CAP', 'runsub.yaml exceeds 64 KiB');
  }
  let data;
  try {
    data = parseYaml(raw.toString('utf-8'));
  } catch (err) {
    if (err.code && err.code.startsWith('E_YAML')) {
      const message = String(err.message).split(': ').slice(1).join(': ');
      throw projectConfigError(err.code, message);
    }
    throw err;
  }
  if (data === null) return {};
  if (!data || typeof data !== 'object' || Array.isArray(data)) {
    throw projectConfigError('E_YAML_PARSE', `${path.basename(configPath)} must be a mapping`);
  }
  return data;
}

function resolvePrompt(agent, root, findings) {
  const hasPrompt = agent.prompt != null;
  const hasFile = agent.prompt_file != null;
  if (hasPrompt === hasFile) {
    throw projectConfigError('E_PROMPT_PATH', `agent ${agent.id} needs exactly one of prompt or prompt_file`);
  }
  if (hasPrompt) {
    const text = agent.prompt;
    if (typeof text !== 'string' || !text.trim()) {
      throw projectConfigError('E_PROMPT_PATH', `agent ${agent.id} prompt must be a non-empty string`);
    }
    if (text.length > PROMPT_MAX_CHARS) {
      throw projectConfigError('E_PROMPT_SIZE', `agent ${agent.id} prompt exceeds ${PROMPT_MAX_CHARS} characters`);
    }
    if (promptLines(text) > INLINE_PROMPT_LINE_HINT) {
      warn(
        findings,
        `agents.${agent.id}.prompt`,
        `inline prompt is longer than ${INLINE_PROMPT_LINE_HINT} lines; prefer runsub.d/`,
        'note',
      );
    }
    return text;
  }
  const relative = agent.prompt_file;
  if (
    typeof relative !== 'string' || !relative || relative.startsWith('/') || relative.includes('\\')
    || relative.split('/').includes('..')
  ) {
    throw projectConfigError('E_PROMPT_PATH', `agent ${agent.id} prompt_file must be a relative path under runsub.d/`);
  }
  const candidate = path.join(root, relative);
  let lstat;
  try {
    lstat = fs.lstatSync(candidate);
  } catch {
    throw projectConfigError('E_PROMPT_PATH', `agent ${agent.id} prompt_file missing: ${relative}`);
  }
  if (lstat.isSymbolicLink()) {
    throw projectConfigError('E_PROMPT_PATH', `agent ${agent.id} prompt_file must not be a symlink`);
  }
  const resolved = path.resolve(candidate);
  const promptRoot = path.resolve(root, PROMPT_DIR);
  if (!isRelativeTo(promptRoot, root) || !isRelativeTo(resolved, promptRoot)) {
    throw projectConfigError('E_PROMPT_PATH', `agent ${agent.id} prompt_file must stay under ${PROMPT_DIR}/`);
  }
  if (path.extname(resolved).toLowerCase() !== '.md') {
    throw projectConfigError('E_PROMPT_PATH', `agent ${agent.id} prompt_file must be a .md file under ${PROMPT_DIR}/`);
  }
  if (!lstat.isFile()) {
    throw projectConfigError('E_PROMPT_PATH', `agent ${agent.id} prompt_file missing: ${relative}`);
  }
  const text = fs.readFileSync(resolved, 'utf-8');
  if (!text.trim()) {
    throw projectConfigError('E_PROMPT_PATH', `agent ${agent.id} prompt_file is empty`);
  }
  if (text.length > PROMPT_MAX_CHARS) {
    throw projectConfigError('E_PROMPT_SIZE', `agent ${agent.id} prompt_file exceeds ${PROMPT_MAX_CHARS} characters`);
  }
  return text;
}

function normalizeProject(raw, findings) {
  if (raw == null) return null;
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
    throw projectConfigError('E_YAML_PARSE', 'project must be a mapping');
  }
  for (const key of [...Object.keys(raw)].sort().filter((k) => !PROJECT_KEYS.has(k))) {
    warn(findings, `project.${key}`, 'unknown project key ignored');
  }
  const name = raw.name;
  if (name != null && (typeof name !== 'string' || name.length < 1 || name.length > 120)) {
    throw projectConfigError('E_ID', 'invalid project.name');
  }
  const slug = raw.slug;
  if (slug != null && (typeof slug !== 'string' || !SLUG.test(slug))) {
    throw projectConfigError('E_ID', 'invalid project.slug');
  }
  const description = raw.description;
  if (description != null && (typeof description !== 'string' || description.length > 4000)) {
    throw projectConfigError('E_ID', 'invalid project.description');
  }
  const result = {};
  if (name != null) result.name = name;
  if (slug != null) {
    result.slug = slug;
    warn(findings, 'project.slug', 'slug is a label only; project identity is the cloud UUID', 'note');
  }
  if (description != null) result.description = description;
  return result;
}

function normalizeAgents(raw, root, findings) {
  if (raw == null) return [];
  if (!Array.isArray(raw) || raw.length > MAX_AGENTS) {
    throw projectConfigError('E_CAP', `agents must be a list of at most ${MAX_AGENTS} entries`);
  }
  const agents = [];
  const seen = new Set();
  for (const [index, item] of raw.entries()) {
    if (!item || typeof item !== 'object' || Array.isArray(item)) {
      throw projectConfigError('E_YAML_PARSE', `agents[${index}] must be a mapping`);
    }
    for (const key of [...Object.keys(item)].sort().filter((k) => !AGENT_KEYS.has(k))) {
      warn(findings, `agents[${index}].${key}`, 'unknown agent key ignored');
    }
    const identity = item.id;
    if (typeof identity !== 'string' || !AGENT_ID.test(identity)) {
      throw projectConfigError('E_ID', 'invalid agent id');
    }
    if (seen.has(identity)) throw projectConfigError('E_DUP_ID', `duplicate agent id ${identity}`);
    const kind = item.kind;
    if (!AGENT_KINDS.has(kind)) {
      throw projectConfigError('E_ID', `agent ${identity} kind must be maintenance or content`);
    }
    const prompt = resolvePrompt(item, root, findings);
    if (kind === 'maintenance') {
      warn(findings, `agents.${identity}.prompt`, 'maintenance agent prompt is display-only in v1', 'warning');
    }
    seen.add(identity);
    const entry = { id: identity, kind, prompt };
    if (item.prompt_file != null) entry.prompt_file = item.prompt_file;
    agents.push(entry);
  }
  return agents;
}

function normalizeSchedule(raw, workflowId, findings) {
  if (raw == null) return null;
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
    throw projectConfigError('E_SCHEDULE', `workflow ${workflowId} schedule must be a mapping`);
  }
  for (const key of [...Object.keys(raw)].sort().filter((k) => !SCHEDULE_KEYS.has(k))) {
    warn(findings, `workflows.${workflowId}.schedule.${key}`, 'unknown schedule key ignored');
  }
  const enabled = raw.enabled ?? true;
  if (typeof enabled !== 'boolean') {
    throw projectConfigError('E_SCHEDULE', `workflow ${workflowId} schedule.enabled must be a boolean`);
  }
  const hasInterval = raw.interval_seconds != null;
  const hasCron = raw.cron != null;
  if (hasInterval === hasCron) {
    throw projectConfigError('E_SCHEDULE', `workflow ${workflowId} schedule needs exactly one of cron or interval_seconds`);
  }
  const entry = { enabled };
  if (hasInterval) {
    const interval = raw.interval_seconds;
    if (!Number.isInteger(interval) || interval < 60 || interval > 31_536_000) {
      throw projectConfigError('E_SCHEDULE', `workflow ${workflowId} interval_seconds out of range`);
    }
    entry.interval_seconds = interval;
    return entry;
  }
  const expression = raw.cron;
  const zone = raw.timezone ?? 'UTC';
  const missed = raw.missed ?? 'once';
  const concurrency = raw.concurrency ?? 'forbid';
  if (typeof expression !== 'string' || typeof zone !== 'string') {
    throw projectConfigError('E_SCHEDULE', `workflow ${workflowId} cron/timezone invalid`);
  }
  if (missed === 'all') {
    throw projectConfigError('E_SCHEDULE', `workflow ${workflowId} missed must be skip, once, or catch-up (not all)`);
  }
  if (typeof missed !== 'string' || !MISSED_YAML.has(missed)) {
    throw projectConfigError('E_SCHEDULE', `workflow ${workflowId} missed must be skip, once, or catch-up`);
  }
  if (!CONCURRENCY.has(concurrency)) {
    throw projectConfigError('E_SCHEDULE', `workflow ${workflowId} concurrency must be forbid or allow`);
  }
  new Cron(expression, zone);
  entry.cron = expression;
  entry.timezone = zone;
  entry.missed = missed === 'catch-up' ? 'all' : missed;
  entry.concurrency = concurrency;
  return entry;
}

function normalizeWorkflows(raw, agentIds, findings) {
  if (raw == null) return [];
  if (!Array.isArray(raw) || raw.length > MAX_WORKFLOWS) {
    throw projectConfigError('E_CAP', `workflows must be a list of at most ${MAX_WORKFLOWS} entries`);
  }
  const workflows = [];
  const seen = new Set();
  for (const [index, item] of raw.entries()) {
    if (!item || typeof item !== 'object' || Array.isArray(item)) {
      throw projectConfigError('E_YAML_PARSE', `workflows[${index}] must be a mapping`);
    }
    for (const key of [...Object.keys(item)].sort().filter((k) => !WORKFLOW_KEYS.has(k))) {
      warn(findings, `workflows[${index}].${key}`, 'unknown workflow key ignored');
    }
    const identity = item.id;
    if (typeof identity !== 'string' || !WORKFLOW_ID.test(identity)) {
      throw projectConfigError('E_ID', 'invalid workflow id');
    }
    if (identity.startsWith('cloud/') || identity.startsWith('repo/')) {
      throw projectConfigError('E_ID', `workflow id '${identity}' is reserved`);
    }
    if (seen.has(identity)) throw projectConfigError('E_DUP_ID', `duplicate workflow id ${identity}`);
    const steps = item.steps;
    if (!Array.isArray(steps) || steps.length < 1 || steps.length > MAX_STEPS) {
      throw projectConfigError('E_CAP', `workflow ${identity} must have 1 to ${MAX_STEPS} steps`);
    }
    const normalizedSteps = [];
    for (const [stepIndex, step] of steps.entries()) {
      if (!step || typeof step !== 'object' || Array.isArray(step)) {
        throw projectConfigError('E_YAML_PARSE', `workflow ${identity} steps[${stepIndex}] must be a mapping`);
      }
      for (const key of [...Object.keys(step)].sort().filter((k) => !STEP_KEYS.has(k))) {
        warn(findings, `workflows.${identity}.steps[${stepIndex}].${key}`, 'unknown step key ignored');
      }
      const agent = step.agent;
      if (typeof agent !== 'string' || !agentIds.has(agent)) {
        throw projectConfigError('E_REF', `workflow ${identity} steps[${stepIndex}] references unknown agent`);
      }
      normalizedSteps.push({ agent });
    }
    const schedule = normalizeSchedule(item.schedule, identity, findings);
    seen.add(identity);
    workflows.push({ id: identity, steps: normalizedSteps, schedule });
  }
  return workflows;
}

function normalizeServices(raw, findings) {
  if (raw == null) return [];
  if (!Array.isArray(raw) || raw.length > MAX_SERVICES) {
    throw projectConfigError('E_CAP', `services must be a list of at most ${MAX_SERVICES} entries`);
  }
  const services = [];
  const seen = new Set();
  for (const [index, item] of raw.entries()) {
    if (!item || typeof item !== 'object' || Array.isArray(item)) {
      throw projectConfigError('E_YAML_PARSE', `services[${index}] must be a mapping`);
    }
    for (const key of [...Object.keys(item)].sort().filter((k) => !SERVICE_KEYS.has(k))) {
      const lower = key.toLowerCase();
      if (EXEC_KEYS.has(key) || lower.startsWith('secret') || lower.startsWith('password')) continue;
      warn(findings, `services[${index}].${key}`, 'unknown service key ignored');
    }
    const identity = item.id;
    if (typeof identity !== 'string' || !SERVICE_ID.test(identity)) {
      throw projectConfigError('E_ID', 'invalid service id');
    }
    if (seen.has(identity)) throw projectConfigError('E_DUP_ID', `duplicate service id ${identity}`);
    const role = item.role;
    if (role != null && (typeof role !== 'string' || role.length < 1 || role.length > 64)) {
      throw projectConfigError('E_ID', `service ${identity} role invalid`);
    }
    const description = item.description;
    if (description != null && (typeof description !== 'string' || description.length > 500)) {
      throw projectConfigError('E_ID', `service ${identity} description invalid`);
    }
    seen.add(identity);
    const entry = { id: identity };
    if (role != null) entry.role = role;
    if (description != null) entry.description = description;
    services.push(entry);
  }
  return services;
}

function countPromptDirFiles(dir) {
  let count = 0;
  for (const ent of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, ent.name);
    if (ent.isFile()) count++;
    else if (ent.isDirectory()) count += countPromptDirFiles(full);
  }
  return count;
}

function checkPromptDirCap(root) {
  const promptDir = path.join(root, PROMPT_DIR);
  let st;
  try {
    st = fs.lstatSync(promptDir);
  } catch {
    return;
  }
  if (st.isSymbolicLink()) return;
  if (!st.isDirectory()) return;
  const count = countPromptDirFiles(promptDir);
  if (count > PROMPT_DIR_MAX_FILES) {
    throw projectConfigError('E_CAP', `runsub.d exceeds ${PROMPT_DIR_MAX_FILES} files`);
  }
}

function sortKeysDeep(value) {
  if (Array.isArray(value)) return value.map(sortKeysDeep);
  if (value && typeof value === 'object') {
    return Object.fromEntries(
      Object.keys(value).sort().map((k) => [k, sortKeysDeep(value[k])]),
    );
  }
  return value;
}

function canonicalManifest(manifest) {
  return JSON.stringify(sortKeysDeep(manifest));
}

function manifestSha(manifest) {
  return crypto.createHash('sha256').update(canonicalManifest(manifest), 'utf8').digest('hex');
}

export function parseProjectConfig(data, rootPath) {
  const root = fs.realpathSync(path.resolve(rootPath));
  if (!data || typeof data !== 'object' || Array.isArray(data)) {
    throw projectConfigError('E_YAML_PARSE', 'runsub.yaml must be a mapping');
  }
  scanForbiddenKeys(data, '');
  checkPromptDirCap(root);
  const findings = [];
  for (const key of [...Object.keys(data)].sort().filter((k) => !TOP_KEYS.has(k))) {
    warn(findings, key, 'unknown top-level key ignored');
  }
  if (!Object.hasOwn(data, 'version')) throw projectConfigError('E_VERSION', 'version is required');
  const version = data.version;
  if (version !== SCHEMA_VERSION) {
    throw projectConfigError('E_VERSION', `unsupported runsub.yaml version ${JSON.stringify(version)}; upgrade client/website`);
  }
  const project = normalizeProject(data.project, findings);
  const agents = normalizeAgents(data.agents, root, findings);
  const agentIds = new Set(agents.map((a) => a.id));
  const workflows = normalizeWorkflows(data.workflows, agentIds, findings);
  const services = normalizeServices(data.services, findings);
  const normalized = {
    agents,
    findings,
    project,
    services,
    version: SCHEMA_VERSION,
    workflows,
  };
  return {
    ...normalized,
    blockers: findings.filter((item) => item.severity === 'blocker').length,
    manifestSha: manifestSha(normalized),
    schema: 'runsub-yaml-contract-v1',
  };
}

export function loadProjectConfig(rootPath, configPathOption = null) {
  const root = fs.realpathSync(path.resolve(rootPath));
  let configPath = configPathOption ? path.resolve(configPathOption) : findConfigPath(root);
  if (!configPath) throw projectConfigError('E_PATH', `no runsub.yaml in ${root}`);
  configPath = fs.realpathSync(configPath);
  if (path.basename(configPath) !== CONFIG_NAME) {
    throw projectConfigError('E_PATH', `refusing to load ${path.basename(configPath)}; only runsub.yaml is accepted`);
  }
  if (!isRelativeTo(configPath, root)) {
    throw projectConfigError('E_PATH', 'config path escapes repository root');
  }
  const data = loadYamlMapping(configPath);
  const result = parseProjectConfig(data, root);
  result.path = path.relative(root, configPath);
  return result;
}
