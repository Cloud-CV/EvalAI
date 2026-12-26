import { readFile } from 'node:fs/promises';
import { expect, test, type Page } from '@playwright/test';
import { signIn } from './journeys';
import { signInStaff } from './staff';

async function inDraft(
  page: Page,
  work: (title: string, root: string, id: string) => Promise<void>,
  evaluator: 'binary' | 'lines' = 'binary',
) {
  const title = 'Review workflow ' + Date.now();
  await signIn(page, 'host', '/web/challenge-host-teams');
  await page.getByRole('link', { name: 'Create challenge', exact: true }).first().click();
  await page.getByRole('button', { name: 'Create a draft' }).click();
  const dialog = page.getByRole('dialog');
  await dialog.getByLabel('Challenge title').fill(title);
  await dialog.getByLabel('Local evaluator').selectOption(evaluator);
  await dialog.getByRole('button', { name: 'Create private draft' }).click();
  await expect(page.locator('main h1')).toHaveText(title);
  const url = new URL(page.url());
  const id = url.pathname.match(/^\/web\/challenges\/challenge-page\/(\d+)\/manage$/)?.[1];
  if (!id || Number(id) <= 10) throw Error('Expected a fresh QA draft.');
  const root = '/web/challenges/challenge-page/' + id + '/';
  try {
    await work(title, root, id);
  } finally {
    const removed = await page.request.delete(
      url.origin + '/api/next/challenges/' + id + '/settings/',
      {
        headers: { Origin: url.origin, 'x-evalai-request': 'web' },
        data: { confirmation: title },
      },
    );
    expect(removed.status()).toBe(204);
  }
}
function ui(page: Page) {
  const dialog = page.getByRole('dialog');
  const button = (name: string) => page.getByRole('button', { name, exact: true });
  const confirm = async (name = 'Save changes') => {
    await dialog.getByRole('button', { name, exact: true }).click();
    await expect(dialog).toHaveCount(0);
  };
  return { dialog, button, confirm };
}

test('finish both host baselines, request review, approve in Django and explicitly publish', async ({
  page,
  browser,
}) => {
  test.setTimeout(105000);
  await inDraft(page, async (title, root, id) => {
    const { dialog, button, confirm } = ui(page);
    await button('Request approval').click();
    await dialog.getByRole('button', { name: 'Request approval' }).click();
    await expect(dialog).toContainText(/Development, Final/);
    await dialog.getByRole('button', { name: 'Cancel' }).click();
    await page.goto('/web/host-analytics?challenge=' + id);
    await expect(page.getByText('No submissions', { exact: true })).toHaveCount(2);
    for (const phase of ['Development', 'Final']) {
      await page.goto(root + 'submission');
      await page
        .getByRole('combobox', { name: 'Phase', exact: true })
        .selectOption({ label: phase });
      const form = page.getByRole('form', { name: phase + ' submission', exact: true });
      await form.locator('input[type=file]').setInputFiles('public/examples/predictions.json');
      await expect(form.getByText('predictions.json', { exact: true })).toBeVisible();
      const method = phase + ' baseline';
      await page.getByLabel('Method name', { exact: true }).fill(method);
      const submitted = page.waitForResponse(
        (r) => r.url().includes('/submit/') && r.request().method() === 'POST',
      );
      await button('Submit predictions').click();
      expect((await submitted).status()).toBe(201);
      await expect(page).toHaveURL(/my-submission/);
      const row = page.locator('tbody tr').filter({ hasText: method });
      await expect(async () => {
        await button('Refresh submissions').click();
        await expect(row).toContainText('finished', { timeout: 1300 });
      }).toPass({ timeout: 22000, intervals: [1000, 2300] });
      if (phase === 'Development') {
        await page.goto('/web/host-analytics?challenge=' + id);
        const results = page.getByRole('table');
        await expect(results.getByRole('row').filter({ hasText: 'Development' })).toContainText(
          'UTC',
        );
        await expect(results.getByRole('row').filter({ hasText: 'Final' })).toContainText(
          'No submissions',
        );
      }
    }
    await page.goto(root + 'manage');
    await button('Request approval').click();
    await confirm('Request approval');
    await expect(page.getByText('Awaiting review.', { exact: true })).toBeVisible();
    const staff = await browser.newPage();
    try {
      const base = await signInStaff(staff);
      await staff.goto(base + '/api/admin/challenges/challenge/?q=' + encodeURIComponent(title));
      const row = staff.locator('#result_list tbody tr').filter({ hasText: title });
      await row.locator('input[name="_selected_action"][value="' + id + '"]').check();
      await staff.locator('select[name=action]').first().selectOption('approve_local_requests');
      await staff.locator('button[name=index]').first().click();
      await expect(staff.locator('.messagelist')).toContainText('Approved 1 local request');
      await staff.locator('#logout-form button').click();
    } finally {
      await staff.close();
    }
    await page.reload();
    await expect(page.getByText('Approved by EvalAI.', { exact: true })).toBeVisible();
    const guest = await browser.newPage({ baseURL: new URL(page.url()).origin });
    try {
      const catalog = async () => {
        const result = await guest.request.get('/api/challenges/challenge/all/approved/public', {
          headers: { 'x-evalai-request': 'web' },
        });
        expect(result.status()).toBe(200);
        return (await result.json()).results.map((r: { title: string }) => r.title);
      };
      expect(await catalog()).not.toContain(title);
      await button('Private').click();
      await confirm('Make public');
      await expect(button('Public')).toBeVisible();
      expect(await catalog()).toContain(title);
      await guest.goto('/featured-challenges/' + id + '/overview');
      await expect(guest.locator('main h1')).toHaveText(title);
      await button('Public').click();
      await confirm('Make private');
      expect(await catalog()).not.toContain(title);
    } finally {
      await guest.close();
    }
  });
});

test('persist rich text, tags, schedule, annotations and a validated script in a private draft', async ({
  page,
}) => {
  test.setTimeout(60000);
  await inDraft(page, async (_title, root) => {
    const { dialog, button, confirm } = ui(page);
    await button('Edit tags and domain').click();
    await dialog.locator('[name=domain]').selectOption('NLP');
    await dialog.locator('[name=tags]').fill('language, evaluation');
    await confirm();
    await button('Edit schedule').click();
    const end = dialog.locator('[name=end]');
    const later = new Date(await end.inputValue());
    later.setDate(later.getDate() + 3);
    const formatted = new Date(later.getTime() - later.getTimezoneOffset() * 60000)
      .toISOString()
      .slice(0, 16);
    await end.fill(formatted);
    await confirm();
    await page.reload();
    await button('Edit schedule').click();
    await expect(end).toHaveValue(formatted);
    await dialog.getByRole('button', { name: 'Cancel' }).click();
    await button('Edit tags and domain').click();
    await expect(dialog.locator('[name=domain]')).toHaveValue('NLP');
    await expect(dialog.locator('[name=tags]')).toHaveValue('language, evaluation');
    await dialog.getByRole('button', { name: 'Cancel' }).click();
    await button('Page content').click();
    for (const field of [
      'overview',
      'evaluation criteria',
      'terms and conditions',
      'submission guidelines',
    ]) {
      const sample = 'Public ' + field;
      await button('Edit ' + field).click();
      const input = dialog.locator('textarea');
      await input.fill(sample);
      await input.selectText();
      await dialog.getByRole('button', { name: 'Bold', exact: true }).click();
      await expect(dialog.locator('.live-preview strong')).toHaveText(sample);
      await confirm();
      await button('Edit ' + field).click();
      await expect(input).toHaveValue('<strong>' + sample + '</strong>');
      await dialog.getByRole('button', { name: 'Cancel' }).click();
    }
    await button('Phases & limits').click();
    await button('Replace annotations').click();
    await dialog
      .locator('input[type=file]')
      .setInputFiles('../examples/example4/test_zip_file/test_annotation.txt');
    await expect(dialog.getByRole('button', { name: 'Upload file' })).toBeDisabled();
    await dialog.locator('[name=confirmation]').fill('Development');
    await confirm('Upload file');
    await expect(page.getByText('A file is attached.', { exact: true })).toBeVisible();
    await button('Evaluation').click();
    await button('Replace script').click();
    await dialog
      .locator('input[type=file]')
      .setInputFiles('../examples/example4/test_zip_file/evaluation_script.zip');
    await confirm('Upload file');
    await expect(page.getByText('Script uploaded', { exact: true })).toBeVisible();
    await page.goto(root + 'overview');
    await expect(page.locator('main strong').filter({ hasText: 'Public overview' })).toBeVisible();
  });
});

test('check an original EvalAI configuration ZIP before importing', async ({ page }) => {
  await signIn(page, 'host', '/web/challenge-host-teams');
  await page.getByRole('link', { name: 'Create challenge', exact: true }).first().click();
  const { button, dialog } = ui(page);
  await button('Import ZIP').click();
  await dialog.locator('input[type=file]').setInputFiles('../examples/example4/test_zip_file.zip');
  await button('Validate configuration').click();
  await expect(dialog).toContainText(/\d+ phases · \d+ split mappings/);
  await expect(button('Create private draft')).toBeEnabled();
  await dialog.getByRole('button', { name: 'Cancel' }).click();
});
test('score the original EvalAI line example and rehearse against changed annotations', async ({
  page,
}) => {
  test.setTimeout(70000);
  await inDraft(
    page,
    async (_title, root) => {
      const { dialog, button, confirm } = ui(page);
      await page.goto(root + 'submission');
      await expect(page.getByText(/Each distinct line/)).toBeVisible();
      const sample = page.getByRole('link', { name: 'Download the sample file' });
      await expect(sample).toHaveAttribute('href', '/examples/matching-lines.txt');
      const file = page.waitForEvent('download');
      await sample.click();
      const downloaded = await file;
      const path = await downloaded.path();
      await page.locator('input[type=file]').setInputFiles({
        name: 'sample.txt',
        mimeType: 'text/plain',
        buffer: await readFile(path),
      });
      await page.getByRole('combobox', { name: 'Submission visibility' }).selectOption('true');
      await page.getByLabel('Method name', { exact: true }).fill('Matching lines');
      await button('Submit predictions').click();
      await expect(page).toHaveURL(/my-submission/);
      const row = page.locator('tbody tr').filter({ hasText: 'Matching lines' });
      await expect(async () => {
        await button('Refresh submissions').click();
        await expect(row).toContainText('finished', { timeout: 1100 });
      }).toPass({ timeout: 22000, intervals: [900, 2000] });
      await row.getByRole('button', { name: /Inspect/ }).click();
      const output = page.waitForEvent('download');
      await button('Results').click();
      const stream = await (await output).createReadStream();
      let text = '';
      for await (const chunk of stream) text += chunk;
      expect(JSON.parse(text)).toMatchObject({ score: 3, evaluator: 'evalai-example1-lines-v1' });
      await page.goto(root + 'manage?panel=phases');
      await button('Replace annotations').click();
      await expect(dialog).toContainText('New submissions will use these annotations.');
      await dialog.locator('input[type=file]').setInputFiles({
        name: 'annotations.txt',
        mimeType: 'text/plain',
        buffer: Buffer.from('1\n0\n'),
      });
      await dialog.locator('[name=confirmation]').fill('Development');
      await confirm('Upload file');
      await page.goto(root + 'manage?panel=runs&tool=rehearsal');
      await page.getByLabel('Expected score').fill('1');
      await button('Preview run').click();
      await button('Start rehearsal').click();
      await expect(page.getByText('Reference passed', { exact: true }).first()).toBeVisible({
        timeout: 15000,
      });
      await expect(page.getByText('Actual · 1', { exact: true })).toBeVisible();

      // Changing only Development leaves the original annotations in Final.
      for (const [tool, expected] of [
        ['rerun', '1'],
        ['final', '3'],
      ]) {
        await page.goto(root + 'manage?panel=runs&tool=' + tool);
        if (tool === 'rerun') await page.locator('select[name=status]').selectOption('finished');
        await button('Preview run').click();
        await button('Start run').click();
        await expect(button('Release results')).toBeEnabled({ timeout: 12000 });
        const score = page
          .locator('tr')
          .filter({ has: page.locator('td', { hasText: /^ready$/ }) });
        await expect(score.locator('td').nth(2)).toHaveText(expected);
        await button('Release results').click();
        await expect(dialog).toContainText(
          tool === 'final' ? 'private submissions in Final' : 'replace scores',
        );
        await confirm('Confirm release');
        await expect(page.getByText('Released', { exact: true }).first()).toBeVisible();
        await expect(page.locator('td.run-detail')).toContainText(/Saved to #/);
      }
      await page.goto(root + 'my-submission');
      const phase = page.getByRole('combobox', { name: 'Phase', exact: true });
      for (const [name, visibility] of [
        ['Development', 'Public'],
        ['Final', 'Private'],
      ]) {
        await phase.selectOption({ label: name });
        const item = page.locator('tbody tr').filter({ hasText: 'Matching lines' });
        await expect(item).toHaveCount(1);
        await expect(item).toContainText(visibility);
        await expect(item).toContainText('finished');
      }
    },
    'lines',
  );
});
