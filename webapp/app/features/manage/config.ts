import type { Challenge } from '../../lib/model';
import type { Phase, Split } from '../../lib/challenge';
import type { LocalEvaluator } from '../../lib/evaluator';

export type Basics = Pick<
  Challenge,
  | 'title'
  | 'description'
  | 'short_description'
  | 'start_date'
  | 'end_date'
  | 'evaluation_details'
  | 'terms_and_conditions'
  | 'submission_guidelines'
  | 'leaderboard_description'
  | 'list_tags'
  | 'domain'
  | 'is_registration_open'
  | 'is_submission_paused'
  | 'manual_participant_approval'
  | 'max_team_members'
  | 'require_complete_profile'
  | 'anonymous_leaderboard'
  | 'allow_host_cancel_submissions'
  | 'allow_cancel_running_submissions'
  | 'allow_resuming_submissions'
  | 'allow_participants_resubmissions'
  | 'remote_evaluation'
  | 'is_docker_based'
  | 'is_static_dataset_code_upload'
  | 'forum_url'
  | 'enable_forum'
  | 'has_prize'
  | 'has_sponsors'
  | 'published'
> & {
  allowed_email_domains: string[];
  blocked_email_domains: string[];
  banned_email_ids: string[];
  submission_time_limit: number;
  cli_version: string | null;
  max_docker_image_size: number | null;
  inform_hosts: boolean;
};
export type ManagedPhase = Omit<Phase, 'slug' | 'is_active'> & {
  annotation: boolean;
  annotations_uploaded_using_cli: boolean;
  environment_image: string | null;
};
export interface Schema {
  labels: string[];
  default_order_by: string;
  metadata?: Record<string, { sort_ascending: boolean; description?: string }>;
}
export type ManagedSplit = Pick<
  Split,
  | 'id'
  | 'visibility'
  | 'show_leaderboard_by_latest_submission'
  | 'show_execution_time'
  | 'show_scores_on_leaderboard'
  | 'is_multi_metric_leaderboard'
> & {
  leaderboard_decimal_precision: number;
  is_leaderboard_order_descending: boolean;
  phase: number;
  name: string;
  metrics_locked: boolean;
  schema: Schema;
};
export type Configuration = {
  revision: string;
  challenge: Basics;
  phases: ManagedPhase[];
  splits: ManagedSplit[];
  platform: Record<string, boolean | string | number | null>;
  local: boolean;
  queue: string | null;
  evaluator: boolean;
  local_evaluator?: LocalEvaluator | null;
  prizes: { rank: number; amount: string; description: string }[];
  sponsors: { name: string; website: string }[];
  activity: { event: string; actor: string; created: string }[];
};
export interface Patch {
  challenge?: Partial<Basics>;
  phase?: Partial<ManagedPhase> & { id: number };
  split?: Partial<ManagedSplit> & { id: number };
  prizes?: Configuration['prizes'];
  sponsors?: Configuration['sponsors'];
}
export type Action =
  | { patch: Patch }
  | { file: FormData }
  | { approve: true }
  | { remove: string }
  | { invite: string };
export type SaveProps = { save: (action: Action) => void; busy: boolean; error: unknown };
export const texts = {
  description: 'overview',
  evaluation_details: 'evaluation criteria',
  terms_and_conditions: 'terms and conditions',
  submission_guidelines: 'submission guidelines',
} as const;
export type DialogName =
  | keyof typeof texts
  | 'is_registration_open'
  | 'is_submission_paused'
  | 'published'
  | 'title'
  | 'schedule'
  | 'domain'
  | 'image'
  | 'evaluation_script'
  | 'test_annotation'
  | 'delete'
  | 'approval'
  | 'invitations'
  | 'preview';
export type Open = (key: DialogName) => void;

export function inputTime(value: string) {
  if (!value) return '';
  const date = new Date(value);
  return new Date(date.getTime() - date.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
}
export const zone = () => new Intl.DateTimeFormat().resolvedOptions().timeZone;
export const splitList = (v: string) =>
  v
    .split(/[,\n]/)
    .map((s) => s.trim())
    .filter(Boolean);
export function delta<T extends object>(base: T, draft: T): Partial<T> {
  const out: Partial<T> = {};
  for (const k of Object.keys(draft) as (keyof T)[])
    if (JSON.stringify(base[k]) !== JSON.stringify(draft[k])) out[k] = draft[k];
  return out;
}
