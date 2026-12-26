import { existsSync, readdirSync, readFileSync } from 'node:fs';
import { expect, test } from 'vitest';
import organizations from '../app/features/organizations.json';
import stories from '../app/features/community.json';

test('every organization has a logo and a listed source', () => {
  const files = readdirSync('public/organizations').map((f) => f.replace('.webp', ''));
  expect(files.sort()).toEqual(organizations.map((o) => o.logo).sort());
  const listed = readFileSync('ORGANIZATIONS.md', 'utf8').matchAll(/^\| (.+?) +\| \[\d+\]/gm);
  expect(Array.from(listed, (m) => m[1]).sort()).toEqual(organizations.map((o) => o.name).sort());
});
test('every community story has a picture and a secure source', () => {
  for (const s of stories) {
    expect(existsSync('public/' + s.image), s.image).toBe(true);
    expect(s.source).toMatch(/^https:\/\//);
  }
  expect(new Set(stories.map((s) => s.event)).size).toBe(stories.length);
});
