import { test, expect } from '@playwright/test';
import { execFileSync } from 'node:child_process';
import { signIn, checkPrivateResult } from './journeys';

test('official CLI submits a private file and the same participant downloads the score in the browser', async ({
  page,
}) => {
  test.setTimeout(85000);
  const project = process.env.COMPOSE_PROJECT_NAME;
  if (!project || !/^evalai-next-qa(?:-[a-f0-9]{16})?$/.test(project))
    throw Error('QA Docker project required.');
  await signIn(page, 'participant_4', '/web/challenges/challenge-page/3/submission');
  await page.getByRole('combobox', { name: 'Submission type' }).selectOption('cli');
  await expect(page).toHaveURL(/method=cli/);
  await page.reload();
  const local = page.getByRole('region', { name: 'Submit from this computer' });
  const sample = await local.locator('pre').innerText();
  const match = /^sh local\/submit\.sh 3 ([1-9][0-9]*) public\/examples\/predictions\.json$/.exec(
    sample,
  );
  if (!match) throw Error('Expected a local prediction command.');
  const phase = match[1];
  const name = 'CLI validation ' + Date.now();
  // No command from page content is executed. Pass validated numbers to a fixed program.
  const output = execFileSync(
    'sh',
    ['local/submit.sh', '3', phase, 'public/examples/predictions.json'],
    {
      input: ['participant_4', 'password', 'y', name, '', '', '', 'n', ''].join('\n'),
      env: { ...process.env, EVALAI_CLI_QA_PROJECT: project },
      encoding: 'utf8',
      timeout: 40000,
      stdio: ['pipe', 'pipe', 'pipe'],
    },
  );
  expect(output).toContain('successfully submitted');
  await page.getByRole('link', { name: 'My submissions', exact: true }).first().click();
  await checkPrivateResult(page, name, 87.5);
});
