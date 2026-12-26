import type { LocalEvaluator } from './evaluator';
import type { MetadataField, Phase } from './challenge';
import { ApiError } from './api';
import { download } from './files';

export const challengeApiPath = (id: number) => 'next/challenges/' + id + '/';
export interface Registration {
  local_sample?: boolean;
  local_cli_available?: boolean;
  local_evaluator?: LocalEvaluator | null;
  count: number;
  public: Record<number, number>;
}
export type SubmissionScore = {
  split: string;
  split_id: number;
  metric: string;
  value: unknown;
  error: unknown;
  precision: number;
};
export type Entry = {
  scores: SubmissionScore[];
  id: number;
  participant_team: number | string;
  participant_team_name?: string;
  status: string;
  is_public: boolean;
  submitted_at: string;
  execution_time: number | 'None' | null;
  method_name: string;
  method_description: string;
  publication_url: string;
  project_url: string;
  is_flagged: boolean;
  is_verified_by_host: boolean;
  is_baseline?: boolean;
  submission_metadata: MetadataField[] | null;
  created_by: string | number;
  rerun_resumed_at?: string | null;
  participant_team_members?: string[];
  participant_team_members_email_ids?: string[];
  participant_team_members_affiliations?: string[];
} & Partial<Record<FileKind, boolean>>;
export const fileTypes = {
  input_file: 'Input file',
  submission_input_file: 'Submission input',
  submission_result_file: 'Results',
  stdout_file: 'Output log',
  stderr_file: 'Error log',
  environment_log_file: 'Environment log',
  submission_metadata_file: 'Metadata file',
};
export type FileKind = keyof typeof fileTypes;
export function teamName(entry: Entry) {
  return entry.participant_team_name || String(entry.participant_team);
}
export const inProgress = (s: string) =>
  ['submitted', 'submitting', 'running', 'resuming', 'queued'].includes(s);
export const evaluated = (s: string) => ['finished', 'partially_evaluated'].includes(s);
export function refreshPeriod(entries: Entry[] | undefined) {
  return entries?.some((e) => inProgress(e.status)) ? 10000 : 60000;
}
export function displayed(phase: Phase, key: string) {
  return phase.default_submission_meta_attributes?.find((a) => a.name === key)?.is_visible ?? true;
}
export const textFields = {
  method_name: 'Method name',
  method_description: 'Method description',
  project_url: 'Project URL',
  publication_url: 'Publication URL',
} as const;
export function methodFields(data: FormData, phase: Phase) {
  const fields = Object.fromEntries(
    Object.keys(textFields)
      .filter((key) => data.has(key))
      .map((k) => [k, String(data.get(k)).trim()]),
  );
  const submission_metadata =
    phase.submission_meta_attributes?.map((field, i) => {
      const values = data
        .getAll('custom-' + i)
        .map((v) => String(v).trim())
        .filter(Boolean);
      if (field.required && !values.length)
        throw new ApiError(400, 'Enter a value for ' + field.name + '.');
      if (field.type === 'checkbox') return { ...field, values };
      return {
        ...field,
        value:
          field.type === 'boolean' && values.length ? values[0] === 'true' : (values[0] ?? null),
      };
    }) ?? null;
  return { ...fields, submission_metadata };
}
export async function getFile(challenge: number, entry: number, kind: FileKind) {
  const path = challengeApiPath(challenge) + 'entries/' + entry + '/files/' + kind + '/';
  const r = await fetch('/api/' + path, {
    headers: { 'X-EvalAI-Request': 'web' },
    credentials: 'same-origin',
    redirect: 'error',
  });
  if (!r.ok)
    throw new ApiError(
      r.status,
      r.status === 410
        ? 'This file has been removed from EvalAI’s storage. The submission and its scores are not affected.'
        : 'This file is unavailable. Check your access or the phase retention policy.',
    );
  const name =
    r.headers.get('content-disposition')?.match(/filename="([a-z0-9_.-]+)"/)?.[1] ??
    'submission-' + entry + '-' + kind + '.bin';
  download(name, await r.blob());
}
