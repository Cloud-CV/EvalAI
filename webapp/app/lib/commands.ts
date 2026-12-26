import type { Challenge } from './model';
import type { Phase } from './challenge';
import { localExample, type LocalEvaluator } from './evaluator';

type Target = Pick<
  Challenge,
  'id' | 'cli_version' | 'is_docker_based' | 'is_static_dataset_code_upload'
>;
type Round = Pick<
  Phase,
  'id' | 'slug' | 'is_submission_public' | 'leaderboard_public' | 'allowed_submission_file_types'
>;

// Hosts configure the version and phase slug. Allow only their defined
// formats in copyable examples. Never interpolate a token or arbitrary path.
function versionRequirement(raw?: string | null) {
  const version = raw?.trim();
  if (!version) return 'evalai';
  const groups = /^(>=|==|~=)?(\d+(?:\.\d+){1,3})$/.exec(version);
  return groups ? 'evalai' + (groups[1] || '>=') + groups[2] : null;
}
export function submissionCommands(challenge: Target, phase: Round, scorer: LocalEvaluator | null) {
  const requirement = versionRequirement(challenge.cli_version);
  let local: string | null = null,
    remote: string | null = null;
  const ids = [challenge.id, phase.id].every((x) => Number.isSafeInteger(x) && x > 0);
  if (challenge.is_docker_based) {
    if (phase.slug && /^[a-zA-Z0-9_][a-zA-Z0-9_-]{0,199}$/.test(phase.slug))
      remote = 'evalai push my-image:latest --phase ' + phase.slug + ' --private';
  } else if (ids) {
    const filename = scorer === 'lines' ? 'matching-lines.txt' : 'predictions.json';
    const commandFile = challenge.is_static_dataset_code_upload ? 'submission.zip' : filename;
    remote =
      'evalai challenge ' +
      challenge.id +
      ' phase ' +
      phase.id +
      ' submit --file ' +
      commandFile +
      ' --private';
    const extensions = (phase.allowed_submission_file_types || '')
      .split(',')
      .map((x) => x.toLowerCase().trim())
      .filter(Boolean);
    if (
      scorer &&
      !challenge.is_static_dataset_code_upload &&
      (phase.leaderboard_public || !phase.is_submission_public) &&
      (!extensions.length || extensions.some((x) => filename.endsWith(x)))
    ) {
      local =
        'sh local/submit.sh ' +
        challenge.id +
        ' ' +
        phase.id +
        ' public' +
        localExample(scorer).sample;
    }
  }
  return { requirement, local, remote };
}
