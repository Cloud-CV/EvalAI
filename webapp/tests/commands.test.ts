import { it, expect } from 'vitest';
import { submissionCommands } from '../app/lib/commands';

const challenge = {
  id: 3,
  is_docker_based: false,
  is_static_dataset_code_upload: false,
  cli_version: null,
};
const phase = {
  id: 12,
  slug: 'dev-phase-2026',
  leaderboard_public: true,
  is_submission_public: true,
  allowed_submission_file_types: '.json, .txt',
};

it('distinguishes private local file submissions, remote files, and Docker images', () => {
  const simple = submissionCommands(challenge, phase, 'binary');
  expect(simple.local).toBe('sh local/submit.sh 3 12 public/examples/predictions.json');
  expect(simple.remote).toBe(
    'evalai challenge 3 phase 12 submit --file predictions.json --private',
  );
  expect(submissionCommands(challenge, phase, 'lines').local).toContain('matching-lines.txt');
  expect(submissionCommands(challenge, phase, null).local).toBeNull();
  const docker = submissionCommands({ ...challenge, is_docker_based: true }, phase, 'binary');
  expect(docker.local).toBeNull();
  expect(docker.remote).toBe('evalai push my-image:latest --phase dev-phase-2026 --private');
  expect(
    submissionCommands(challenge, { ...phase, leaderboard_public: false }, 'binary').local,
  ).toBeNull();
  expect(
    submissionCommands(challenge, { ...phase, allowed_submission_file_types: '.csv' }, 'binary')
      .local,
  ).toBeNull();
});

it('shows supported CLI versions, refusing to build commands from malformed identifiers', () => {
  const needs = submissionCommands({ ...challenge, cli_version: '>=1.3.1' }, phase, 'binary');
  expect(needs.requirement).toBe('evalai>=1.3.1');
  expect(
    submissionCommands({ ...challenge, cli_version: '1.3.0' }, phase, 'binary').requirement,
  ).toBe('evalai>=1.3.0');
  expect(
    submissionCommands({ ...challenge, cli_version: 'invalid version' }, phase, 'binary')
      .requirement,
  ).toBeNull();
  expect(
    submissionCommands(
      { ...challenge, is_docker_based: true },
      { ...phase, slug: 'not a slug' },
      null,
    ).remote,
  ).toBeNull();
  expect(submissionCommands(challenge, { ...phase, id: NaN }, 'binary').local).toBeNull();
});
