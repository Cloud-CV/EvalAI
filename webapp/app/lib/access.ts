import { httpLink } from './api';
import type { Challenge } from './model';
export const labels = {
  overview: 'Overview',
  evaluation: 'Evaluation',
  phases: 'Phases',
  participate: 'Participate',
  submission: 'Submit',
  'my-submission': 'My submissions',
  leaderboard: 'Leaderboard',
  prizes: 'Prizes',
  sponsors: 'Sponsors',
  forum: 'External forum',
  'my-challenge-all-submission': 'All submissions',
  approval_team: 'Team approval',
  manage: 'Manage',
  discussions: 'Discussions',
} as const;
export type Tab = keyof typeof labels;
export type Role = { guest: boolean; host: boolean; joined: boolean; featured?: boolean };
type Options = Pick<
  Challenge,
  | 'is_registration_open'
  | 'manual_participant_approval'
  | 'has_prize'
  | 'has_sponsors'
  | 'enable_forum'
  | 'forum_url'
>;
export const hostTabs: Tab[] = ['my-challenge-all-submission', 'approval_team', 'manage'];
export const publicChallengeTabs: Tab[] = [
  'overview',
  'evaluation',
  'phases',
  'participate',
  'leaderboard',
  'prizes',
  'sponsors',
];
export function challengeTabs({ host, guest, joined, featured }: Role, c: Options) {
  const tabs: Tab[] = ['overview', 'evaluation', 'phases'];
  if (guest || !joined) tabs.push('participate');
  else tabs.push('submission', 'my-submission');
  tabs.push('leaderboard');
  if (featured) return tabs;
  if (c.has_prize) tabs.push('prizes');
  if (c.has_sponsors) tabs.push('sponsors');
  if (guest) return tabs;
  if (c.enable_forum) tabs.push('discussions');
  if (c.enable_forum && httpLink(c.forum_url)) tabs.push('forum');
  if (host) {
    tabs.push('my-challenge-all-submission');
    if (c.manual_participant_approval) tabs.push('approval_team');
    tabs.push('manage');
  }
  return tabs;
}
