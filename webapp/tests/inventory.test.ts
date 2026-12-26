import { readFileSync, existsSync, readdirSync } from 'node:fs';
import { resolve, relative } from 'node:path';
import { expect, it } from 'vitest';
import { inventory } from '../app/review/evidence';

const root = resolve('..');
const files = new Map<string, string[]>();
function source(path: string) {
  if (!files.has(path)) files.set(path, readFileSync(resolve(root, path), 'utf8').split('\n'));
  return files.get(path)!;
}

it('tracks the original route states, dialog source locations and runnable tests', () => {
  const { routes, dialogs, features } = inventory;
  expect(routes).toHaveLength(56);
  expect(dialogs).toHaveLength(27);
  expect(features).toHaveLength(6);
  const routeSource = source(routes[0].source).join('\n');
  const registered = [...routeSource.matchAll(/^\s*name:\s*["']([\w.-]+)["']/gm)].map((m) => m[1]);
  expect(new Set(registered)).toEqual(new Set(routes.map((r) => r.state)));
  for (const r of routes) {
    expect(
      source(r.source)
        .slice(r.line - 1, r.line + 3)
        .join(' '),
    ).toContain(r.state);
    expect(existsSync(resolve(root, r.template))).toBe(true);
  }
  for (const d of dialogs) expect(source(d.source)[d.line - 1].trim()).toBeTruthy();
  for (const entry of [...routes, ...dialogs, ...features]) {
    expect(entry.summary.length).toBeGreaterThan(10);
    for (const path of entry.tests) expect(existsSync(path), path).toBe(true);
    if (entry.to) expect(entry.to).toMatch(/^\/(?!\/)/);
  }
});

it('verifies each model field and original template directive against its source line', () => {
  const { models, staff, templates, messages } = inventory;
  expect(models).toHaveLength(332);
  expect(staff).toHaveLength(27);
  for (const field of models) expect(source(field.source)[field.line - 1]).toContain(field.field);
  for (const m of staff) expect(source(m.source)[m.line - 1].trim()).toBeTruthy();
  const web = resolve(root, 'frontend/src/views/web');
  const actual = readdirSync(web, { recursive: true, encoding: 'utf8' })
    .filter((f) => f.endsWith('.html'))
    .sort();
  expect(templates.map((t) => relative(web, resolve(root, t.source))).sort()).toEqual(actual);
  for (const template of templates) {
    for (const rule of template.rules)
      expect(source(template.source)[rule.line - 1]).toContain(rule.directive);
  }
  for (const page of messages) expect(existsSync(resolve(root, page))).toBe(true);
});
