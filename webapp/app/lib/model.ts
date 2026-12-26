export interface Challenge {
  id: number;
  title: string;
  creator: { id: number; team_name: string };
  list_tags: string[] | null;
  domain: string | null;
  domain_name: string | null;
  image: string | null;
  short_description: string | null;
  description: string;
  start_date: string;
  end_date: string;
  evaluation_details: string;
  leaderboard_description: string | null;
  terms_and_conditions: string;
  submission_guidelines: string;
  is_active: boolean;
  is_approval_requested: boolean;
  is_registration_open: boolean;
  published: boolean;
  approved_by_admin: boolean;
  is_frozen: boolean;
  has_prize: boolean;
  has_sponsors: boolean;
  is_submission_paused: boolean;
  cli_version?: string | null;
  is_docker_based: boolean;
  is_static_dataset_code_upload: boolean;
  manual_participant_approval: boolean;
  require_complete_profile: boolean;
  max_team_members: number | null;
  anonymous_leaderboard: boolean;
  enable_forum: boolean;
  forum_url: string | null;
  allow_resuming_submissions: boolean;
  allow_host_cancel_submissions: boolean;
  allow_cancel_running_submissions: boolean;
  allow_participants_resubmissions: boolean;
  remote_evaluation: boolean;
  slug: string;
  github_repository?: string;
  github_branch?: string;
  team_count?: number;
  submission_count?: number;
  phase_count?: number;
}
export type ChallengeSummary = Pick<
  Challenge,
  | 'id'
  | 'title'
  | 'creator'
  | 'list_tags'
  | 'domain'
  | 'domain_name'
  | 'image'
  | 'short_description'
  | 'start_date'
  | 'end_date'
  | 'published'
  | 'approved_by_admin'
  | 'has_prize'
  | 'phase_count'
  | 'team_count'
  | 'submission_count'
> & { is_approval_requested?: boolean };
const utcDay = new Intl.DateTimeFormat('en-US', {
  month: 'short',
  day: 'numeric',
  year: 'numeric',
  timeZone: 'UTC',
});

// The original analytics endpoint may return explanatory text instead of a timestamp.
function formatDate(value: string | null | undefined, includeTime: boolean) {
  if (!value) return '—';
  const parsed = new Date(value);
  if (!Number.isFinite(parsed.getTime())) return '—';
  return (
    utcDay.format(parsed) + (includeTime ? ' · ' + parsed.toISOString().slice(11, 16) + ' UTC' : '')
  );
}
export const day = (value: string) => formatDate(value, false);
export const instant = (value: string | null | undefined) => formatDate(value, true);

export const domains = {
  CV: 'Computer Vision',
  TAB: 'Tabular data',
  AUD: 'Audio',
  MM: 'Multimodal',
  NLP: 'Natural Language Processing',
  RL: 'Reinforcement Learning',
};
export type Domain = keyof typeof domains;
export const domainLabel = (c: Pick<Challenge, 'domain' | 'domain_name'>) =>
  domains[c.domain as Domain] || c.domain_name || 'General';
