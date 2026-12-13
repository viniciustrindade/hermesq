import test from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { readFileSync } from 'node:fs';

// hermesQ is a Hermes plugin that polls GitHub and Linear. It has no server side: nothing here may bring the
// Cloudflare Worker (or its deploy workflow) back by accident.
const tracked = execFileSync('git', ['ls-files', '-z'], { encoding: 'utf8' }).split('\0').filter(Boolean);
const pkg = JSON.parse(readFileSync('package.json', 'utf8'));

test('no Worker source or config is tracked', () => {
  const worker = tracked.filter((p) => /^(src|test\/unit|test\/integration)\//.test(p) || /(^|\/)wrangler\.(jsonc?|toml)$/.test(p));
  assert.deepEqual(worker, []);
});

test('no workflow deploys to Cloudflare', () => {
  const offenders = tracked
    .filter((p) => p.startsWith('.github/workflows/'))
    .filter((p) => /wrangler|cloudflare/i.test(readFileSync(p, 'utf8')));
  assert.deepEqual(offenders, []);
});

test('package.json carries no Worker dependency or script', () => {
  const deps = Object.keys({ ...pkg.dependencies, ...pkg.devDependencies });
  assert.deepEqual(deps.filter((d) => /^(wrangler|hono|@cloudflare\/)/.test(d)), []);
  assert.deepEqual(Object.keys(pkg.scripts).filter((s) => /deploy|wrangler|cf-typegen/.test(s) || /wrangler/.test(pkg.scripts[s])), []);
  assert.equal(pkg.cloudflare, undefined);
});
