// Installs the workspace plugin (hermes-workspace-plugin/) into Hermes homes, one profile at a time, and takes it out
// again. It copies the plugin directory and asks Hermes itself to enable or disable it; it never writes config.yaml or
// .env. It asks for no credential and installs nothing of the hermesQ platform plugin.
//
//   node --experimental-strip-types scripts/install-workspace-plugin.ts install  <home>... [--all-in <profiles dir>] [--dry-run]
//   node --experimental-strip-types scripts/install-workspace-plugin.ts rollback <home>... [--all-in <profiles dir>] [--dry-run]
//   node --experimental-strip-types scripts/install-workspace-plugin.ts status   <home>... [--all-in <profiles dir>]
//
// <home> is a profile's Hermes home (the directory with its config.yaml). Exit 0: every profile fine. Exit 1: at least
// one failed (the others were still done). Exit 2: wrong usage. Run it again as often as you like; see
// hermes-workspace-plugin/README.md.
import { spawnSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import {
  cpSync,
  existsSync,
  lstatSync,
  mkdirSync,
  readFileSync,
  readdirSync,
  realpathSync,
  renameSync,
  rmSync,
  rmdirSync,
  statSync,
} from 'node:fs';
import { basename, join, resolve, sep } from 'node:path';
import { fileURLToPath } from 'node:url';
import { parseArgs } from 'node:util';

export const PLUGIN_NAME = 'hermesq-workspace';
const STAGE_DIR = '.hermesq-workspace-install'; // next to plugins/, never inside it: Hermes scans plugins/

export interface Hermes {
  enable(home: string): void;
  disable(home: string): void;
}
export interface Options {
  dryRun?: boolean;
}
export interface Result {
  home: string;
  status: string;
  error?: string;
  detail?: string;
}

const message = (e: unknown) => (e instanceof Error ? e.message : String(e));
const fail = (home: string, error: string): Result => ({ home, status: 'failed', error });

/** `hermes plugins enable|disable <name>` with HERMES_HOME pointing at the profile. No shell is involved. */
export function hermesCli(bin: string): Hermes {
  const run = (verb: 'enable' | 'disable', home: string) => {
    const r = spawnSync(bin, ['plugins', verb, PLUGIN_NAME], {
      env: { ...process.env, HERMES_HOME: home },
      encoding: 'utf8',
      timeout: 120_000,
    });
    if (r.error) throw new Error(`${bin}: ${r.error.message}`);
    if (r.status !== 0) {
      const said = `${r.stderr ?? ''}${r.stdout ?? ''}`.trim().slice(0, 300);
      throw new Error(`hermes plugins ${verb} exited ${r.status}${said ? `: ${said}` : ''}`);
    }
  };
  return { enable: (home) => run('enable', home), disable: (home) => run('disable', home) };
}

const isCache = (name: string) => name === '__pycache__' || name.endsWith('.pyc');

/** One digest of what is in a plugin directory: every path and every file's bytes; caches (and, for the source, tests) left out. */
function digest(dir: string, skipTests: boolean): string {
  const lines: string[] = [];
  const walk = (rel: string) => {
    for (const name of readdirSync(join(dir, rel)).sort()) {
      if (isCache(name) || (skipTests && rel === '' && name === 'tests')) continue;
      const path = join(dir, rel, name);
      const here = rel ? `${rel}/${name}` : name;
      const st = lstatSync(path);
      if (st.isSymbolicLink()) lines.push(`link ${here}`);
      else if (st.isDirectory()) {
        lines.push(`dir ${here}`);
        walk(here);
      } else lines.push(`file ${here} ${createHash('sha256').update(readFileSync(path)).digest('hex')}`);
    }
  };
  walk('');
  return createHash('sha256').update(lines.join('\n')).digest('hex');
}

function checkHome(home: string): string | null {
  try {
    if (statSync(home).isDirectory() && statSync(join(home, 'config.yaml')).isFile()) return null;
  } catch {
    /* fall through */
  }
  return `not a Hermes home (no config.yaml): ${home}`;
}

function checkSource(source: string): string | null {
  return existsSync(join(source, 'plugin.yaml')) ? null : `not the plugin (no plugin.yaml): ${source}`;
}

/** 'absent' | 'present', or an error text when the path is a symlink (never followed: it could lead anywhere). */
function targetState(home: string): 'absent' | 'present' | { error: string } {
  for (const path of [join(home, 'plugins'), join(home, 'plugins', PLUGIN_NAME)]) {
    let st;
    try {
      st = lstatSync(path);
    } catch {
      return 'absent';
    }
    if (st.isSymbolicLink()) return { error: `${path} is a symlink; not touching it` };
  }
  return 'present';
}

export function installOne(home: string, rawSource: string, hermes: Hermes, opts: Options): Result {
  const source = resolve(rawSource);
  const bad = checkHome(home) ?? checkSource(source);
  if (bad) return fail(home, bad);
  const state = targetState(home);
  if (typeof state === 'object') return fail(home, state.error);
  const target = join(home, 'plugins', PLUGIN_NAME);
  const same = state === 'present' && digest(target, false) === digest(source, true);
  if (opts.dryRun) return { home, status: same ? 'would-keep' : state === 'present' ? 'would-update' : 'would-install' };

  const stage = join(home, STAGE_DIR);
  rmSync(stage, { recursive: true, force: true }); // whatever a run that died left behind

  if (same) {
    try {
      hermes.enable(home); // already in place; asking again heals a copied-but-not-enabled plugin
    } catch (e) {
      return fail(home, message(e));
    }
    return { home, status: 'unchanged' };
  }

  const createdPlugins = !existsSync(join(home, 'plugins'));
  const hadPrevious = state === 'present';
  let swapped = false;
  try {
    mkdirSync(stage);
    const tests = join(source, 'tests');
    cpSync(source, join(stage, 'new'), {
      recursive: true,
      filter: (path) => !isCache(basename(path)) && path !== tests && !path.startsWith(`${tests}${sep}`),
    });
    mkdirSync(join(home, 'plugins'), { recursive: true });
    if (hadPrevious) renameSync(target, join(stage, 'prev'));
    swapped = true;
    renameSync(join(stage, 'new'), target);
    hermes.enable(home);
  } catch (e) {
    try {
      if (swapped) {
        rmSync(target, { recursive: true, force: true });
        if (hadPrevious) renameSync(join(stage, 'prev'), target);
      }
      if (createdPlugins) rmdirSync(join(home, 'plugins'));
    } catch {
      /* best effort: the error below is the one that matters */
    }
    rmSync(stage, { recursive: true, force: true });
    return fail(home, message(e));
  }
  rmSync(stage, { recursive: true, force: true });
  return { home, status: hadPrevious ? 'updated' : 'installed' };
}

export function rollbackOne(home: string, hermes: Hermes, opts: Options): Result {
  const bad = checkHome(home);
  if (bad) return fail(home, bad);
  const state = targetState(home);
  if (typeof state === 'object') return fail(home, state.error);
  if (opts.dryRun) return { home, status: state === 'present' ? 'would-remove' : 'absent' };
  try {
    hermes.disable(home);
  } catch (e) {
    // With the files still there, a plugin Hermes still has enabled must keep them: stop here.
    if (state === 'present') return fail(home, message(e));
    return { home, status: 'absent', detail: `disable: ${message(e)}` };
  }
  if (state === 'absent') return { home, status: 'absent' };
  rmSync(join(home, 'plugins', PLUGIN_NAME), { recursive: true, force: true });
  return { home, status: 'removed' };
}

export function statusOne(home: string, rawSource: string): Result {
  const source = resolve(rawSource);
  const bad = checkHome(home) ?? checkSource(source);
  if (bad) return fail(home, bad);
  const state = targetState(home);
  if (typeof state === 'object') return fail(home, state.error);
  if (state === 'absent') return { home, status: 'not-installed' };
  const same = digest(join(home, 'plugins', PLUGIN_NAME), false) === digest(source, true);
  return { home, status: same ? 'current' : 'outdated' };
}

/** The explicit homes plus, with `allIn`, every direct child directory of it that holds a config.yaml. Sorted, no duplicates. */
export function expandHomes(explicit: string[], allIn?: string): string[] {
  const homes = explicit.map((h) => resolve(h));
  if (allIn) {
    const found = readdirSync(allIn, { withFileTypes: true })
      .filter((e) => e.isDirectory() && existsSync(join(allIn, e.name, 'config.yaml')))
      .map((e) => resolve(allIn, e.name))
      .sort();
    homes.push(...found);
  }
  return [...new Set(homes)];
}

export interface Io {
  out: (line: string) => void;
  err: (line: string) => void;
  hermes: (bin: string) => Hermes;
  source: string;
}

const USAGE =
  'usage: install-workspace-plugin.ts <install|rollback|status> <hermes home>... [--all-in <profiles dir>] [--dry-run] [--hermes <binary>]';

export function main(argv: string[], io: Io): number {
  let parsed;
  try {
    parsed = parseArgs({
      args: argv,
      allowPositionals: true,
      options: { 'all-in': { type: 'string' }, 'dry-run': { type: 'boolean' }, hermes: { type: 'string' } },
    });
  } catch (e) {
    io.err(`${message(e)}\n${USAGE}`);
    return 2;
  }
  const [command, ...given] = parsed.positionals;
  let homes: string[] = [];
  try {
    homes = expandHomes(given, parsed.values['all-in']);
  } catch (e) {
    io.err(`${message(e)}\n${USAGE}`);
    return 2;
  }
  if (!command || !['install', 'rollback', 'status'].includes(command) || homes.length === 0) {
    io.err(USAGE);
    return 2;
  }
  const opts = { dryRun: parsed.values['dry-run'] === true };
  const hermes = io.hermes(parsed.values.hermes ?? 'hermes');
  let failed = false;
  for (const home of homes) {
    const r =
      command === 'install'
        ? installOne(home, io.source, hermes, opts)
        : command === 'rollback'
          ? rollbackOne(home, hermes, opts)
          : statusOne(home, io.source);
    if (r.status === 'failed') failed = true;
    io.out(`${home}: ${r.status === 'failed' ? `FAILED ${r.error}` : r.status}${r.detail ? ` (${r.detail})` : ''}`);
  }
  return failed ? 1 : 0;
}

const here = fileURLToPath(import.meta.url);
if (process.argv[1] && realpathSync(process.argv[1]) === realpathSync(here)) {
  process.exitCode = main(process.argv.slice(2), {
    out: (l) => console.log(l),
    err: (l) => console.error(l),
    hermes: hermesCli,
    source: resolve(here, '..', '..', 'hermes-workspace-plugin'),
  });
}
