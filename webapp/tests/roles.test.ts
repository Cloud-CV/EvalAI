import { describe, expect, it } from 'vitest';
import { canManageTeam } from '../app/lib/challenge';
describe('host permissions', () => {
  it('only shows editing actions to the signed-in user with active write access', () => {
    for (const [status, permissions, write] of [
      ['Self', 'Admin', true],
      ['Accepted', 'Write', true],
      ['Accepted', 'Read', false],
      ['Denied', 'Admin', false],
      ['Pending', 'Write', false],
      ['Accepted', 'Restricted', false],
    ] as const) {
      const members = [
        { user: 'owner', status: 'Self', permissions: 'Admin' },
        { user: 'alice', status, permissions },
      ];
      expect(canManageTeam(members, 'alice')).toBe(write);
      expect(canManageTeam(members, 'outsider')).toBe(false);
    }
  });
});
