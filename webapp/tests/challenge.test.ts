import { test, expect } from 'vitest';
import { challengeTabs } from '../app/lib/access';
test('joining changes personal tools independently of host privileges, registration and optional tabs', () => {
  for (let mask = 0; mask < 256; mask++) {
    const toggle = (bit: number) => !!(mask & (1 << bit));
    const host = toggle(0),
      joined = toggle(1);
    const tabs = challengeTabs(
      { host, joined, guest: false },
      {
        is_registration_open: toggle(2),
        manual_participant_approval: toggle(3),
        has_prize: toggle(4),
        has_sponsors: toggle(5),
        enable_forum: toggle(6),
        forum_url: toggle(7) ? 'https://example.org' : null,
      },
    );
    expect(tabs.includes('participate')).toBe(!joined);
    expect(tabs.includes('submission')).toBe(joined);
    expect(tabs.includes('my-submission')).toBe(joined);
    expect(tabs.includes('manage')).toBe(host);
    expect(tabs.includes('my-challenge-all-submission')).toBe(host);
    expect(tabs.includes('approval_team')).toBe(host && toggle(3));
    expect(tabs.includes('prizes')).toBe(toggle(4));
    expect(tabs.includes('sponsors')).toBe(toggle(5));
    expect(tabs.includes('discussions')).toBe(toggle(6));
    expect(tabs.includes('forum')).toBe(toggle(6) && toggle(7));
  }
});
