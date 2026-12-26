import { useQuery } from '@tanstack/react-query';
import { request, cache } from './api';
import type { Challenge } from './model';
import type { Role } from './access';
export interface Member {
  profile?: { affiliation?: string; university?: string };
  user?: string;
  permissions?: string;
  member_name: string;
  first_name: string;
  last_name: string;
  email: string;
  status: string;
}
export interface Team {
  id: number;
  team_name: string;
  created_by: string;
  members: Member[];
  team_url?: string;
  approved?: boolean;
}
export type MetadataField = {
  name: string;
  type: string;
  description?: string;
  required?: boolean;
  options?: string[];
  key?: string;
  value?: string | boolean | null;
  values?: string[];
};
export interface Phase {
  id: number;
  name: string;
  start_date: string;
  end_date: string;
  description: string;
  codename: string;
  slug: string;
  is_active: boolean;
  is_public: boolean;
  is_submission_public: boolean;
  leaderboard_public: boolean;
  is_submission_paused: boolean;
  is_restricted_to_select_one_submission: boolean;
  is_partial_submission_evaluation_enabled: boolean;
  allowed_submission_file_types: string;
  allowed_email_ids: string[];
  eligible?: boolean;
  disable_logs: boolean;
  submission_meta_attributes: MetadataField[] | null;
  default_submission_meta_attributes: { name: string; is_visible: boolean }[] | null;
  max_submissions_per_day: number;
  max_submissions_per_month: number;
  max_submissions: number;
  max_concurrent_submissions_allowed: number;
  submission_artifact_retention_policy: string;
}
export type Split = {
  id: number;
  challenge_phase: number;
  challenge_phase_name: string;
  dataset_split_name: string;
  visibility: number;
  show_leaderboard_by_latest_submission: boolean;
  show_execution_time: boolean;
  show_scores_on_leaderboard: boolean;
  leaderboard_schema: {
    labels: string[];
    default_order_by: string;
    metadata?: Record<string, { description?: string; sort_ascending?: boolean }>;
  };
  is_multi_metric_leaderboard: boolean;
};
export type ChallengeView = {
  challenge: Challenge;
  phases: Phase[];
  splits: Split[];
  canReview: boolean;
  role: Role;
  team?: Team;
  approved: boolean;
  now: number;
};
type Schedule = {
  datetime_now: string;
  phases: Phase[];
  splits: Split[];
  can_review: boolean;
  is_challenge_host: boolean;
  participant_team: Team | null;
  approved: boolean;
};
export const challengeKey = (id: number, anonymous: boolean, featured: boolean) => [
  'challenge',
  id,
  anonymous,
  featured,
];
export async function loadChallenge(
  id: number,
  { anonymous, featured }: { anonymous: boolean; featured: boolean },
  read: <T>(path: string) => Promise<T>,
): Promise<ChallengeView> {
  const [challenge, schedule] = await Promise.all([
    read<Challenge>('challenges/challenge/' + id + '/'),
    read<Schedule>('next/challenges/' + id + '/schedule/'),
  ]);
  const host = schedule.is_challenge_host && schedule.can_review;
  const team = schedule.participant_team ?? undefined;
  return {
    challenge,
    phases: schedule.phases,
    splits: schedule.splits,
    canReview: schedule.can_review,
    role: { host, joined: !!team, guest: anonymous, featured },
    team,
    approved: schedule.approved,
    now: Date.parse(schedule.datetime_now),
  };
}
export function useChallenge(
  id: number,
  { anonymous, featured, enabled }: { anonymous: boolean; featured: boolean; enabled: boolean },
) {
  return useQuery({
    queryKey: challengeKey(id, anonymous, featured),
    enabled,
    staleTime: 5000,
    queryFn: ({ signal }) =>
      loadChallenge(id, { anonymous, featured }, (path) => request(path, 'GET', undefined, signal)),
  });
}
export async function refresh() {
  await cache.invalidateQueries();
}
export const phaseOpen = (p: Phase, now = Date.now()) =>
  Date.parse(p.start_date) <= now && now < Date.parse(p.end_date);
export const phaseQuery = (id: number) => '?phase=' + id;
export function canManageTeam(
  members: Pick<Member, 'user' | 'status' | 'permissions'>[],
  username: string | undefined,
) {
  return (
    !!username &&
    members.some(
      (m) =>
        m.user === username &&
        ['Self', 'Accepted'].includes(m.status) &&
        ['Admin', 'Write'].includes(m.permissions ?? ''),
    )
  );
}
