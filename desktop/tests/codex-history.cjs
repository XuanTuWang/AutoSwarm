// Exercise the built renderer with a synthetic Desk bridge, without opening a native chat.
const assert = require('node:assert/strict');
const path = require('node:path');
const { pathToFileURL } = require('node:url');
const { chromium } = require('playwright');

(async () => {
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_EXECUTABLE });
  try {
    const page = await browser.newPage({ viewport: { width: 1024, height: 780 } });
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.addInitScript(() => {
      window.searches = []; window.sent = [];
      const row = id => ({ id, title: 'Weekly <notes>', workspace: '/fixture', updated_at: 1796100000 });
      window.desk = {
        initial: async () => ({ event: 'snapshot', language: 'en', data: {
          home: '/fixture-records', calls: {}, agents: {}, requests: {}, messages: {}, warnings: []
        } }),
        subscribe() {},
        chooseCodexProject: async () => '/fixture',
        findCodexThreads: async (cwd, title, cursor) => {
          window.searches.push([cwd, title, cursor]);
          if (title === 'missing') return { threads: [], next_cursor: null };
          if (title === 'fail') throw Error('History unavailable');
          return cursor ? { threads: [row('same-B')], next_cursor: null } :
            { threads: [row('same-A')], next_cursor: 'page2' };
        },
        continueCodexThread: async (cwd, id, text) => {
          window.sent.push([cwd, id, text]);
          if (text === 'broken') throw Error('Continuation unavailable');
          if (text === 'locked') return { call_id: 'call_locked', state: 'running' };
          if (text === 'mismatch') return { message_id: 'msg_bad', error_code: 'native_session_mismatch' };
          if (text === 'attempt') return { message_id: 'msg_fixture', state: 'attempted', delivery: { state: 'submitted' } };
          if (text === 'run') return { call_id: 'call_fixture', state: 'running' };
          return { message_id: 'msg_fixture', delivery: { state: 'queued' } };
        },
        codexReceipt: async id => id === 'call_locked' ? { call_id: id, state: 'returned', outcome: 'failed', error_code: 'native_session_busy' } :
          id === 'msg_fixture' ? { message_id: id, delivery: { state: 'submitted' } } :
          { call_id: id, state: 'returned', outcome: 'completed' }
      };
    });
    await page.goto(pathToFileURL(path.join(__dirname, '../renderer/index.html')).href);
    await page.getByRole('button', { name: 'Find a Codex conversation' }).click();
    const dialog = page.getByRole('dialog'), title = dialog.getByLabel('Conversation title');
    const find = dialog.getByRole('button', { name: 'Find', exact: true });
    const send = dialog.getByRole('button', { name: 'Send to selected conversation' });
    const status = dialog.getByRole('status');
    assert.equal(await find.isEnabled(), false);
    await dialog.getByRole('button', { name: 'Choose project folder' }).click();
    await title.fill('Weekly'); await find.click();
    await dialog.getByRole('button', { name: 'Load more' }).click();
    assert.equal(await dialog.getByRole('radio').count(), 2);
    assert.equal(await dialog.locator('input:checked').count(), 0);
    assert.deepEqual(await page.evaluate(() => window.sent), []);
    assert.deepEqual(await page.evaluate(() => window.searches), [['/fixture', 'Weekly', null], ['/fixture', 'Weekly', 'page2']]);
    await dialog.getByRole('radio', { name: /Weekly <notes>.*same-B/ }).check();
    const draft = dialog.getByLabel('Follow-up message');
    await draft.fill('hello'); await send.click();
    await status.getByText('Queued locally for delivery.').waitFor();
    assert.deepEqual(await page.evaluate(() => window.sent), [['/fixture', 'same-B', 'hello']]);
    assert.equal(await send.isEnabled(), false);
    await dialog.getByRole('button', { name: 'Check status' }).click();
    await status.getByText('The native client accepted the message.').waitFor();
    await draft.fill('attempt'); await send.click();
    await status.getByText('Delivery attempted. The native client has not confirmed it.').waitFor();
    await draft.fill('run'); await send.click();
    await status.getByText('Continuation started in the background. Awaiting the result.').waitFor();
    await dialog.getByRole('button', { name: 'Check status' }).click();
    await status.getByText('The continuation completed.').waitFor();
    await draft.fill('locked'); await send.click();
    await dialog.getByRole('button', { name: 'Check status' }).click();
    await status.getByText('Another Codex window still owns this conversation. Your message was not sent.').waitFor();
    assert.equal(await draft.inputValue(), 'locked');
    await draft.fill('mismatch'); await send.click();
    await status.getByText('Codex returned a different conversation. Your message was not sent.').waitFor();
    assert.equal(await draft.inputValue(), 'mismatch');
    await draft.fill('broken'); await send.click();
    await status.getByText('Continuation unavailable').waitFor();
    assert.equal(await draft.inputValue(), 'broken');
    await title.fill('missing'); await find.click();
    assert.equal(await dialog.getByRole('radio').count(), 0);
    assert.equal(await send.isVisible(), false);
    await status.getByText('No matching sessions').waitFor();
    await title.fill('fail'); await find.click();
    await status.getByText('History unavailable').waitFor();
    await page.setViewportSize({ width: 560, height: 540 });
    assert.equal(await dialog.evaluate(el => el.scrollWidth > el.clientWidth), false);
    await dialog.getByRole('button', { name: 'Close', exact: true }).click();
    await page.locator('[data-action=sidebar]').click();
    await page.getByRole('button', { name: 'Find a Codex conversation' }).click();
    assert.equal(await title.inputValue(), '');
    assert.deepEqual(errors, []);
    console.log('PASS: project selection, title search, pagination, duplicate titles, exact target, receipts, errors and narrow layout');
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
