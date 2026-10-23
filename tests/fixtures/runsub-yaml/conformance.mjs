import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { loadProjectConfig } from './loader.mjs';

const FIXTURES = path.dirname(fileURLToPath(import.meta.url));
const COMPARE_KEYS = ['version', 'project', 'agents', 'workflows', 'services', 'findings'];

function listCaseDirs(kind) {
  const base = path.join(FIXTURES, kind);
  return fs.readdirSync(base, { withFileTypes: true })
    .filter((ent) => ent.isDirectory())
    .map((ent) => ent.name)
    .sort();
}

function deepEqual(a, b) {
  if (a === b) return true;
  if (typeof a !== typeof b) return false;
  if (a == null || b == null) return a === b;
  if (Array.isArray(a)) {
    if (!Array.isArray(b) || a.length !== b.length) return false;
    return a.every((item, index) => deepEqual(item, b[index]));
  }
  if (typeof a === 'object') {
    const keysA = Object.keys(a).sort();
    const keysB = Object.keys(b).sort();
    if (keysA.length !== keysB.length) return false;
    return keysA.every((key, index) => keysB[index] === key && deepEqual(a[key], b[key]));
  }
  return false;
}

let validPass = 0;
let validFail = 0;
let invalidPass = 0;
let invalidFail = 0;
const mismatches = [];

const validCases = listCaseDirs('valid');
const invalidCases = listCaseDirs('invalid');

if (validCases.length < 16) {
  console.error(`valid corpus too small: ${validCases.length} (need >= 16)`);
  process.exit(1);
}
if (invalidCases.length < 22) {
  console.error(`invalid corpus too small: ${invalidCases.length} (need >= 22)`);
  process.exit(1);
}

for (const name of validCases) {
  const caseDir = path.join(FIXTURES, 'valid', name);
  try {
    const result = loadProjectConfig(caseDir);
    const expected = JSON.parse(fs.readFileSync(path.join(caseDir, 'expected.json'), 'utf8'));
    if (result.manifestSha !== expected.manifestSha) {
      validFail++;
      mismatches.push(`valid/${name}: manifestSha expected ${expected.manifestSha}, got ${result.manifestSha}`);
      continue;
    }
    let ok = true;
    for (const key of COMPARE_KEYS) {
      if (!deepEqual(result[key], expected[key])) {
        ok = false;
        mismatches.push(`valid/${name}: field ${key} mismatch`);
      }
    }
    if (ok) validPass++;
    else validFail++;
  } catch (err) {
    validFail++;
    mismatches.push(`valid/${name}: threw ${err.code ?? err.message}`);
  }
}

for (const name of invalidCases) {
  const caseDir = path.join(FIXTURES, 'invalid', name);
  const expectedCode = fs.readFileSync(path.join(caseDir, 'error.txt'), 'utf8').trim();
  try {
    loadProjectConfig(caseDir);
    invalidFail++;
    mismatches.push(`invalid/${name}: expected ${expectedCode}, but load succeeded`);
  } catch (err) {
    if (err.code === expectedCode) invalidPass++;
    else {
      invalidFail++;
      mismatches.push(`invalid/${name}: expected ${expectedCode}, got ${err.code ?? err.message}`);
    }
  }
}

const totalPass = validPass + invalidPass;
const totalFail = validFail + invalidFail;

console.log(`Y1 conformance: ${totalPass} passed, ${totalFail} failed`);
console.log(`  valid:   ${validPass}/${validCases.length}`);
console.log(`  invalid: ${invalidPass}/${invalidCases.length}`);
if (mismatches.length) {
  console.log('Mismatches:');
  for (const line of mismatches) console.log(`  - ${line}`);
}

process.exit(totalFail === 0 ? 0 : 1);
