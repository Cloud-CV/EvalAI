import { expect, test } from '@playwright/test';
import { signIn } from './journeys';

test('changing phase keeps the upload type, updates the CLI target and clears phase-specific inputs', async ({
  page,
}) => {
  await signIn(page, 'participant_4', '/web/challenges/challenge-page/3/submission?method=cli');
  const picker = page.getByRole('combobox', { name: 'Phase', exact: true });
  const type = page.getByRole('combobox', { name: 'Submission type' });
  const command = page.getByRole('region', { name: 'Submit from this computer' }).locator('pre');
  const phaseId = async (name: string) => {
    const id = await picker.locator('option').filter({ hasText: name }).getAttribute('value');
    if (!id || !/^[1-9][0-9]*$/.test(id)) throw Error('Expected a numeric phase ID');
    return id;
  };
  const development = await phaseId('Development');
  const final = await phaseId('Final');
  await expect(command).toContainText('submit.sh 3 ' + development + ' ');
  await picker.selectOption(final);
  await expect(page).toHaveURL((url) => url.searchParams.get('phase') === final);
  await expect(type).toHaveValue('cli');
  await expect(command).toContainText('submit.sh 3 ' + final + ' ');
  await page.reload();
  await expect(command).toContainText('submit.sh 3 ' + final + ' ');
  await type.selectOption('url');
  const url = page.getByLabel('Submission file URL');
  await url.fill('https://example.test/final.json');
  // The page cannot read this site, so EvalAI would. This installation has no internet.
  await expect(page.getByText('EvalAI downloads this file after you submit.')).toBeVisible();
  await expect(page.getByLabel('Submission visibility')).toHaveCount(0);
  await page.getByRole('button', { name: 'Submit predictions' }).click();
  await expect(page.getByRole('alert')).toContainText('internet');
  await expect(url).toHaveValue('https://example.test/final.json');
  await url.fill('https://raw.githubusercontent.com/Cloud-CV/EvalAI/master/final.json');
  await expect(page.getByRole('alert')).toHaveCount(0);
  await expect(page.getByLabel('Submission visibility')).toBeVisible();
  await picker.selectOption(development);
  await expect(page).toHaveURL((u) => u.searchParams.get('phase') === development);
  await expect(type).toHaveValue('url');
  await expect(url).toHaveValue('');
  await type.selectOption('file');
  const file = page.locator('input[type=file]');
  await file.setInputFiles('public/examples/predictions.json');
  await expect(page.getByText('predictions.json', { exact: true })).toBeVisible();
  await picker.selectOption(final);
  await expect(page).toHaveURL((u) => u.searchParams.get('phase') === final);
  await expect(type).toHaveValue('file');
  await expect(file).toHaveValue('');
});
