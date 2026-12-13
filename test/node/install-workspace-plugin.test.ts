// The per-profile installer of the workspace plugin, against throwaway Hermes homes and a double of the `hermes` CLI.
// The double stands in for `hermes plugins enable|disable`; what the real command writes into config.yaml is proven on
// a real profile, not here. Run: npm run test:workspace
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { chmodSync, existsSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, rmSync, statSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, beforeEach, describe, it } from 'node:test';
import {
  PLUGIN_NAME,
  expandHomes,
  hermesCli,
  installOne,
  main,
  rollbackOne,
  statusOne,
  type Hermes,
} from '../../scripts/install-workspace-plugin.ts';

let tmp: string;
let source: string;

const write = (path: string, text: string) => {
  mkdirSync(join(path, '..'), { recursive: true });
  writeFileSync(path, text);
};
const sha = (path: string) => createHash('sha256').update(readFileSync(path)).digest('hex');

/** A Hermes home: has the config.yaml and .env a profile always has, with contents the installer must never touch. */
const makeHome = (name: string) => {
  const home = join(tmp, 'profiles', name);
  write(join(home, 'config.yaml'), 'plugins:\n  enabled: []\n');
  write(join(home, '.env'), 'SOME_KEY=1\n');
  return home;
};
const pluginDir = (home: string) => join(home, 'plugins', PLUGIN_NAME);
const tree = (dir: string): string[] =>
  readdirSync(dir, { recursive: true, withFileTypes: true })
    .filter((e) => e.isFile())
    .map((e) => join(e.parentPath, e.name).slice(dir.length + 1))
    .sort();

class FakeHermes implements Hermes {
  calls: string[] = [];
  failEnable = false;
  failDisable = false;
  enable(home: string) {
    this.calls.push(`enable ${home}`);
    if (this.failEnable) throw new Error('enable refused');
  }
  disable(home: string) {
    this.calls.push(`disable ${home}`);
    if (this.failDisable) throw new Error('disable refused');
  }
}

beforeEach(() => {
  tmp = mkdtempSync(join(tmpdir(), 'ws-installer-'));
  source = join(tmp, 'src', 'hermes-workspace-plugin');
  write(join(source, 'plugin.yaml'), `name: ${PLUGIN_NAME}\nkind: standalone\n`);
  write(join(source, '__init__.py'), 'def register(ctx):\n    pass\n');
  write(join(source, 'workspace.py'), 'X = 1\n');
  write(join(source, 'README.md'), '# readme\n');
  write(join(source, 'tests', 'test_workspace.py'), 'assert False\n');
  write(join(source, '__pycache__', 'workspace.cpython-311.pyc'), 'junk');
  write(join(source, 'tests', '__pycache__', 'x.pyc'), 'junk');
});
afterEach(() => rmSync(tmp, { recursive: true, force: true }));

describe('install', () => {
  it('copies the plugin without its tests or caches and enables it for that home only', () => {
    const home = makeHome('a');
    const hermes = new FakeHermes();
    const r = installOne(home, source, hermes, {});
    assert.deepEqual(r, { home, status: 'installed' });
    assert.deepEqual(tree(pluginDir(home)), ['README.md', '__init__.py', 'plugin.yaml', 'workspace.py']);
    assert.deepEqual(hermes.calls, [`enable ${home}`]);
  });

  it('leaves config.yaml and .env byte for byte as they were (enabling is Hermes own job)', () => {
    const home = makeHome('a');
    const before = [sha(join(home, 'config.yaml')), sha(join(home, '.env'))];
    installOne(home, source, new FakeHermes(), {});
    assert.deepEqual([sha(join(home, 'config.yaml')), sha(join(home, '.env'))], before);
  });

  it('writes nothing outside plugins/ and leaves no staging behind', () => {
    const home = makeHome('a');
    installOne(home, source, new FakeHermes(), {});
    assert.deepEqual(readdirSync(home).sort(), ['.env', 'config.yaml', 'plugins']);
    assert.deepEqual(readdirSync(join(home, 'plugins')), [PLUGIN_NAME]);
  });

  it('is idempotent: the second run changes nothing and still asks Hermes to enable (heals a copied-but-off plugin)', () => {
    const home = makeHome('a');
    const hermes = new FakeHermes();
    installOne(home, source, hermes, {});
    const first = tree(pluginDir(home)).map((f) => sha(join(pluginDir(home), f)));
    const mtime = statSync(join(pluginDir(home), 'workspace.py')).mtimeMs;
    const r = installOne(home, source, hermes, {});
    assert.equal(r.status, 'unchanged');
    assert.deepEqual(tree(pluginDir(home)).map((f) => sha(join(pluginDir(home), f))), first);
    assert.equal(statSync(join(pluginDir(home), 'workspace.py')).mtimeMs, mtime);
    assert.deepEqual(hermes.calls, [`enable ${home}`, `enable ${home}`]);
  });

  it('updates when the source changed and when an installed file was edited or added by hand', () => {
    const home = makeHome('a');
    installOne(home, source, new FakeHermes(), {});
    write(join(source, 'workspace.py'), 'X = 2\n');
    assert.equal(installOne(home, source, new FakeHermes(), {}).status, 'updated');
    assert.equal(readFileSync(join(pluginDir(home), 'workspace.py'), 'utf8'), 'X = 2\n');
    write(join(pluginDir(home), 'stray.py'), 'evil\n');
    assert.equal(installOne(home, source, new FakeHermes(), {}).status, 'updated');
    assert.equal(existsSync(join(pluginDir(home), 'stray.py')), false);
    write(join(pluginDir(home), 'workspace.py'), 'tampered\n');
    assert.equal(installOne(home, source, new FakeHermes(), {}).status, 'updated');
    assert.equal(readFileSync(join(pluginDir(home), 'workspace.py'), 'utf8'), 'X = 2\n');
  });

  it('a failed enable on a fresh home rolls back to a home without the plugin', () => {
    const home = makeHome('a');
    const hermes = new FakeHermes();
    hermes.failEnable = true;
    const r = installOne(home, source, hermes, {});
    assert.equal(r.status, 'failed');
    assert.match(r.error ?? '', /enable refused/);
    assert.deepEqual(readdirSync(home).sort(), ['.env', 'config.yaml']); // not even the plugins/ it had to create
  });

  it('a failed enable on an update puts the previous version back', () => {
    const home = makeHome('a');
    installOne(home, source, new FakeHermes(), {});
    write(join(source, 'workspace.py'), 'X = 2\n');
    const hermes = new FakeHermes();
    hermes.failEnable = true;
    assert.equal(installOne(home, source, hermes, {}).status, 'failed');
    assert.equal(readFileSync(join(pluginDir(home), 'workspace.py'), 'utf8'), 'X = 1\n');
    assert.deepEqual(readdirSync(home).sort(), ['.env', 'config.yaml', 'plugins']);
  });

  it('dry run reports and touches nothing, not even to ask Hermes', () => {
    const home = makeHome('a');
    const hermes = new FakeHermes();
    assert.equal(installOne(home, source, hermes, { dryRun: true }).status, 'would-install');
    assert.equal(existsSync(join(home, 'plugins')), false);
    installOne(home, source, hermes, {});
    hermes.calls.length = 0;
    assert.equal(installOne(home, source, hermes, { dryRun: true }).status, 'would-keep');
    write(join(source, 'workspace.py'), 'X = 2\n');
    assert.equal(installOne(home, source, hermes, { dryRun: true }).status, 'would-update');
    assert.deepEqual(hermes.calls, []);
    assert.equal(readFileSync(join(pluginDir(home), 'workspace.py'), 'utf8'), 'X = 1\n');
  });

  it('refuses a path that is not a Hermes home, and creates nothing there', () => {
    const hermes = new FakeHermes();
    const empty = join(tmp, 'not-a-home');
    mkdirSync(empty);
    for (const bad of [empty, join(tmp, 'missing')]) {
      const r = installOne(bad, source, hermes, {});
      assert.equal(r.status, 'failed');
      assert.match(r.error ?? '', /not a Hermes home/);
    }
    assert.deepEqual(readdirSync(empty), []);
    assert.equal(existsSync(join(tmp, 'missing')), false);
    assert.deepEqual(hermes.calls, []);
  });

  it('refuses a source that is not the plugin', () => {
    const home = makeHome('a');
    const bad = join(tmp, 'empty-src');
    mkdirSync(bad);
    const r = installOne(home, bad, new FakeHermes(), {});
    assert.equal(r.status, 'failed');
    assert.match(r.error ?? '', /plugin\.yaml/);
    assert.equal(existsSync(join(home, 'plugins')), false);
  });

  it('refuses to follow a symlinked plugin directory out of the home', () => {
    const home = makeHome('a');
    const outside = join(tmp, 'outside');
    mkdirSync(outside);
    write(join(outside, 'precious.txt'), 'keep');
    mkdirSync(join(home, 'plugins'));
    symlinkSync(outside, pluginDir(home), 'dir');
    const r = installOne(home, source, new FakeHermes(), {});
    assert.equal(r.status, 'failed');
    assert.match(r.error ?? '', /symlink/);
    assert.equal(readFileSync(join(outside, 'precious.txt'), 'utf8'), 'keep');
    assert.deepEqual(readdirSync(outside), ['precious.txt']);
  });
});

describe('rollback', () => {
  it('disables first, then removes the plugin directory, and nothing else', () => {
    const home = makeHome('a');
    write(join(home, 'plugins', 'other', 'plugin.yaml'), 'name: other\n');
    installOne(home, source, new FakeHermes(), {});
    const before = [sha(join(home, 'config.yaml')), sha(join(home, '.env'))];
    const hermes = new FakeHermes();
    assert.deepEqual(rollbackOne(home, hermes, {}), { home, status: 'removed' });
    assert.deepEqual(hermes.calls, [`disable ${home}`]);
    assert.equal(existsSync(pluginDir(home)), false);
    assert.equal(existsSync(join(home, 'plugins', 'other', 'plugin.yaml')), true);
    assert.deepEqual([sha(join(home, 'config.yaml')), sha(join(home, '.env'))], before);
  });

  it('is idempotent: with no plugin directory it is a no-op that still disables (heals a leftover entry)', () => {
    const home = makeHome('a');
    const hermes = new FakeHermes();
    assert.deepEqual(rollbackOne(home, hermes, {}), { home, status: 'absent' });
    assert.deepEqual(rollbackOne(home, hermes, {}), { home, status: 'absent' });
    assert.deepEqual(hermes.calls, [`disable ${home}`, `disable ${home}`]);
    assert.equal(existsSync(join(home, 'plugins')), false);
  });

  it('keeps the directory when Hermes refuses to disable, so the plugin is never enabled without its files', () => {
    const home = makeHome('a');
    installOne(home, source, new FakeHermes(), {});
    const hermes = new FakeHermes();
    hermes.failDisable = true;
    const r = rollbackOne(home, hermes, {});
    assert.equal(r.status, 'failed');
    assert.match(r.error ?? '', /disable refused/);
    assert.equal(existsSync(pluginDir(home)), true);
  });

  it('dry run touches nothing', () => {
    const home = makeHome('a');
    installOne(home, source, new FakeHermes(), {});
    const hermes = new FakeHermes();
    assert.equal(rollbackOne(home, hermes, { dryRun: true }).status, 'would-remove');
    assert.equal(rollbackOne(makeHome('b'), hermes, { dryRun: true }).status, 'absent');
    assert.deepEqual(hermes.calls, []);
    assert.equal(existsSync(pluginDir(home)), true);
  });

  it('refuses a symlinked plugin directory instead of deleting what it points to', () => {
    const home = makeHome('a');
    const outside = join(tmp, 'outside');
    write(join(outside, 'precious.txt'), 'keep');
    mkdirSync(join(home, 'plugins'));
    symlinkSync(outside, pluginDir(home), 'dir');
    const r = rollbackOne(home, new FakeHermes(), {});
    assert.equal(r.status, 'failed');
    assert.equal(readFileSync(join(outside, 'precious.txt'), 'utf8'), 'keep');
  });

  it('refuses a path that is not a Hermes home', () => {
    const r = rollbackOne(join(tmp, 'missing'), new FakeHermes(), {});
    assert.equal(r.status, 'failed');
    assert.match(r.error ?? '', /not a Hermes home/);
  });
});

describe('status', () => {
  it('tells not installed, current and outdated from the files alone', () => {
    const home = makeHome('a');
    assert.equal(statusOne(home, source).status, 'not-installed');
    installOne(home, source, new FakeHermes(), {});
    assert.equal(statusOne(home, source).status, 'current');
    write(join(source, 'workspace.py'), 'X = 2\n');
    assert.equal(statusOne(home, source).status, 'outdated');
  });
});

describe('profiles', () => {
  it('expands --all-in to the direct children that hold a config.yaml, sorted, skipping files and strangers', () => {
    makeHome('zeta');
    makeHome('alpha');
    mkdirSync(join(tmp, 'profiles', 'no-config'));
    write(join(tmp, 'profiles', 'a-file.txt'), 'x');
    assert.deepEqual(expandHomes([], join(tmp, 'profiles')), [join(tmp, 'profiles', 'alpha'), join(tmp, 'profiles', 'zeta')]);
  });

  it('merges explicit homes with --all-in without duplicates', () => {
    const a = makeHome('alpha');
    assert.deepEqual(expandHomes([a], join(tmp, 'profiles')), [a]);
  });
});

describe('command line', () => {
  const run = (argv: string[], hermes: Hermes) => {
    const out: string[] = [];
    const err: string[] = [];
    const code = main(argv, { out: (l) => out.push(l), err: (l) => err.push(l), hermes: () => hermes, source });
    return { code, out, err };
  };

  it('installs every profile, one line each, exit 0', () => {
    const a = makeHome('a');
    const b = makeHome('b');
    const { code, out } = run(['install', a, b], new FakeHermes());
    assert.equal(code, 0);
    assert.deepEqual(out, [`${a}: installed`, `${b}: installed`]);
  });

  it('one failing profile does not stop the others and makes the exit code 1', () => {
    const a = makeHome('a');
    const b = makeHome('b');
    const hermes = new FakeHermes();
    hermes.enable = (home: string) => {
      if (home === a) throw new Error('enable refused');
    };
    const { code, out } = run(['install', a, b], hermes);
    assert.equal(code, 1);
    assert.deepEqual(out, [`${a}: FAILED enable refused`, `${b}: installed`]);
    assert.equal(existsSync(pluginDir(a)), false);
    assert.equal(existsSync(pluginDir(b)), true);
  });

  it('rolls back every profile named, and --dry-run is honoured', () => {
    const a = makeHome('a');
    run(['install', a], new FakeHermes());
    assert.deepEqual(run(['rollback', '--dry-run', a], new FakeHermes()).out, [`${a}: would-remove`]);
    assert.equal(existsSync(pluginDir(a)), true);
    assert.deepEqual(run(['rollback', a], new FakeHermes()).out, [`${a}: removed`]);
    assert.equal(existsSync(pluginDir(a)), false);
  });

  it('refuses to run without profiles, with an unknown command or with an unknown option', () => {
    for (const argv of [['install'], ['frobnicate', 'x'], ['install', '--nope', 'x'], []]) {
      const { code, err } = run(argv, new FakeHermes());
      assert.equal(code, 2, argv.join(' '));
      assert.match(err.join('\n'), /usage/);
    }
  });

  it('never prints the contents of config.yaml or .env', () => {
    const a = makeHome('a');
    const { out, err } = run(['install', a], new FakeHermes());
    assert.doesNotMatch([...out, ...err].join('\n'), /SOME_KEY|plugins:/);
  });
});

describe('the real CLI wrapper', () => {
  /** A `hermes` stand-in: records its arguments and HERMES_HOME, fails when asked to. */
  const fakeBin = () => {
    const bin = join(tmp, 'bin', 'hermes');
    write(
      bin,
      `#!/usr/bin/env node\nconst fs = require('node:fs');\n` +
        `fs.appendFileSync(process.env.FAKE_LOG, JSON.stringify({ args: process.argv.slice(2), home: process.env.HERMES_HOME }) + '\\n');\n` +
        `if (process.env.FAKE_FAIL === process.argv[3]) { console.error('boom from hermes'); process.exit(3); }\n`,
    );
    chmodSync(bin, 0o755);
    return bin;
  };

  it('runs `hermes plugins enable <name>` with HERMES_HOME set to the profile, no shell', () => {
    const log = join(tmp, 'log');
    const bin = fakeBin();
    const home = makeHome('a');
    const prior = { ...process.env };
    process.env.FAKE_LOG = log;
    try {
      const cli = hermesCli(bin);
      cli.enable(home);
      cli.disable(home);
    } finally {
      for (const k of Object.keys(process.env)) if (!(k in prior)) delete process.env[k];
    }
    const lines = readFileSync(log, 'utf8').trim().split('\n').map((l) => JSON.parse(l));
    assert.deepEqual(lines, [
      { args: ['plugins', 'enable', PLUGIN_NAME], home },
      { args: ['plugins', 'disable', PLUGIN_NAME], home },
    ]);
  });

  it('turns a non-zero exit into an error that carries what Hermes said', () => {
    const bin = fakeBin();
    const home = makeHome('a');
    process.env.FAKE_LOG = join(tmp, 'log');
    process.env.FAKE_FAIL = 'enable';
    try {
      assert.throws(() => hermesCli(bin).enable(home), /boom from hermes/);
    } finally {
      delete process.env.FAKE_LOG;
      delete process.env.FAKE_FAIL;
    }
  });

  it('turns a missing binary into an error, not a crash', () => {
    assert.throws(() => hermesCli(join(tmp, 'no-such-hermes')).enable(makeHome('a')), /no-such-hermes|ENOENT/);
  });
});
