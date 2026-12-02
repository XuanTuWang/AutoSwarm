// Exercise a real built renderer with an isolated Desk bridge and successive watcher frames.
const assert = require('node:assert/strict');
const path = require('node:path');
const { pathToFileURL } = require('node:url');
const { chromium } = require('playwright');

(async () => {
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_EXECUTABLE });
  try {
    const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.addInitScript(() => {
      const main = 'call_01', owner = 'main_01', workspace = '/fixture/project', other = '/fixture/other';
      const topic = { topic_id: 'topic_01', title: 'Review <script>', workspace,
        bindings: [{provider: 'codex', title: 'Review <script>', thread_id: 'native-id'}], routes: [] };
      const data = { home: '/fixture/records', calls: {}, agents: {}, requests: {}, messages: {}, warnings: [],
        topics: { topic_02: {...topic, topic_id: 'topic_02', workspace: other} }, desk: { controller_id: owner } };
      data.agents[owner] = { agent_id: owner, desk_controller: true };
      data.agents[main] = { agent_id: main, owner_id: owner, call_id: main };
      data.calls[main] = { id: main, agent_id: main, task: { call_id: main, agent_id: main, provider: 'codex',
        prompt: 'Review <script>', workspace, created_at: '2026-01-01T00:00:00Z', controller_id: owner },
        state: 'completed', result: { outcome: 'completed', content: 'Finished', native_session_id: 'native-id' }, stream: {} };
      const frame = () => ({ event: 'snapshot', language: 'en', data: structuredClone(data) });
      let emit;
      window.desk = {
        initial: async () => frame(), subscribe: cb => { emit = cb; },
        beginTopic: async (agent, title, cwd) => {
          window.chosen = [agent, title, cwd];
          return { topic_id: topic.topic_id };
        }
      };
      window.addTopic = () => { data.topics[topic.topic_id] = topic; emit(frame()); };
      window.localizedExample = () => {
        const place = '/example/产品学习';
        delete data.topics.topic_02;
        topic.workspace = place;
        topic.title = '个人网站的键盘导航';
        data.calls[main].task.workspace = place;
        data.calls[main].task.prompt = '个人网站的键盘导航';
        topic.bindings = [{ provider: 'codex', title: '个人网站的键盘导航', thread_id: 'codex-example-108' },
          { provider: 'dsh', title: '键盘导航复核', thread_id: 'dsh-example-207' }];
        data.calls[main].result.native_session_id = 'codex-example-108';
        topic.routes = [{ action: 'create_topic_thread', source_provider: 'codex', provider: 'dsh',
          request_id: 'review-navigation-01', state: 'completed',
          reply: '已检查首页、项目列表和联系表单。键盘可以依次聚焦导航和项目链接，按 Esc 可以关闭详情。' }];
        emit({ ...frame(), language: 'zh' });
      };
      window.finish = () => {
        topic.bindings.push({provider:'dsh', title:'Review <script>', thread_id:'dsh-thread'});
        topic.routes.push({ source_provider:'codex', provider:'dsh', request_id:'handoff-1',
          state:'completed', reply:'Result <img src=x onerror=alert(1)>' });
        emit(frame());
      };
    });
    await page.goto(pathToFileURL(path.join(__dirname, '../renderer/index.html')).href);
    await page.locator('[data-session="topic_02"]').click();
    assert.equal(await page.getByRole('button', { name: 'View conversation' }).count(), 0);
    await page.locator('aside [data-session="call_01"]').click();
    await page.getByRole('button', { name: 'Use as project topic' }).click();
    assert.deepEqual(await page.evaluate(() => window.chosen), ['call_01', 'Review <script>', '/fixture/project']);
    await page.evaluate(() => window.addTopic());
    await page.getByRole('heading', { name: 'Linked conversations' }).waitFor();
    assert.equal(await page.locator('aside [aria-current="page"]').getAttribute('data-session'), 'topic_01');
    await page.evaluate(() => window.finish());
    assert.equal(await page.locator('.topic-reply').innerText(), 'Result <img src=x onerror=alert(1)>');
    assert.equal(await page.locator('.topic-reply img').count(), 0);
    assert.equal(await page.getByText('dsh-thread', { exact: true }).count(), 1);
    await page.getByRole('button', { name: 'View conversation' }).click();
    await page.getByRole('button', { name: 'View project topic' }).click();
    assert.equal(await page.locator('aside [aria-current="page"]').getAttribute('data-session'), 'topic_01');
    if (process.env.DESK_TOPIC_SCREENSHOT) {
      await page.evaluate(() => window.localizedExample());
      await page.getByRole('heading', { name: '派发记录' }).waitFor();
      await page.screenshot({ path: process.env.DESK_TOPIC_SCREENSHOT });
    }
    assert.deepEqual(errors, []);
    console.log('Passed: Desk topic creation, exact project/thread, navigation and live receipt rendering');
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
