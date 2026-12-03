import { spawn } from 'node:child_process';
import type { Page } from '@playwright/test';
import { expect, test } from './fixtures/test-fixtures';

const safety = 'READ_ONLY_NO_ORDER_NO_CANCEL_NO_TRADE';
const csv = 'symbol,side,quantity,price\nTOY,BUY,1,10\nTOY,SELL,1,12\n';
const bullets = ['识别到 2 笔成交和 1 个闭仓周期。', '胜率使用实际费用明确的闭仓样本。', '缺少行情与净值，部分归因无法评估。'];
const episode = {
  stock_picking: { status: 'insufficient_market_data' },
  entry_timing: { status: 'insufficient_market_data' },
  initial_sizing: { status: 'insufficient_nav', initial_notional: 10 },
  scaling_in: { status: 'not_applicable' },
  size_adjusting: { status: 'ok', rebalance_count: 0 },
  scaling_out: { status: 'not_applicable' },
  exit_timing: { status: 'insufficient_market_data', realized_net_pnl: 2 },
};
const checkup = {
  safety, schema_version: 'workbench_checkup.v2', source: 'upload', filename: 'toy.csv',
  summary: {
    fill_count: 2, episode_count: 1, closed_episodes: 1, open_right_censored: 0,
    win_rate: 1, net_pnl: 2, fees_known_ratio: 1, blocking_errors: [],
    warnings: [{ code: 'toy_note', severity: 'warning', row: 2, detail: '样例数据质量提示' }],
  },
  attribution: {
    episodes: { 'toy-episode': episode },
    capability_matrix: Object.fromEntries(Object.entries(episode).map(([key, dimension]) => [
      key, { mature_samples: Number(dimension.status === 'ok'), not_applicable: Number(dimension.status === 'not_applicable') },
    ])),
    realized_by_currency: {},
  },
  behavioral_biases: {
    disposition_effect: { mode: 'closed_descriptive_only', holding_days: { winners: { n: 1 } } },
    post_loss_sizing_tilt: { n: 0 }, overtrading_burst: { window_seconds: 86400 }, profit_giveback: { mature_samples: 0 },
  },
  style_profile: {
    status: 'insufficient_samples', descriptive_episodes: 1, sample_count: 0,
    profiles: { holding_days: { thresholds: [1], buckets: [{ n: 1 }, { n: 0 }], data_missing: 0 } },
  },
  plain_summary_bullets: bullets,
};
const shadow = {
  session_id: 'toy-shadow', status: 'shadow_active',
  spec: { session_id: 'toy-shadow', window: { min_trading_days: 10, min_aligned_events: 50 } },
  trading_days: 4, aligned_events: 23, drift_count: 2, hard_violations: 1,
};

async function openView(page: Page, name: string) {
  await page.locator('nav.sidebar').getByRole('button', { name, exact: true }).click();
}

async function expectNoOverflow(page: Page) {
  expect(await page.evaluate(() => {
    const root = document.documentElement;
    const panel = document.querySelector('.page');
    const overflow = (element: Element) => element.scrollWidth - element.clientWidth;
    return Math.max(overflow(root), panel ? overflow(panel) : 0);
  })).toBeLessThanOrEqual(1);
}

test.describe('v2 checkup and governance', () => {
  let errors: string[];
  test.beforeEach(async ({ page, mockWorkbenchApis }) => {
    errors = [];
    page.on('console', message => {
      if (message.type() === 'error') errors.push(message.text());
    });
    page.on('pageerror', error => errors.push(error.message));
    await page.setViewportSize({ width: 1200, height: 950 });
    await mockWorkbenchApis(page);
    await page.route('**/api/rules', route => route.fulfill({ json: { rules: [], safety } }));
  });

  test('upload reports all seven capabilities, samples, behavior, and safety', async ({ page, waitForAppReady }) => {
    const requests: unknown[] = [];
    await page.route('**/api/v2/blotter-checkup', route => {
      if (route.request().method() === 'GET') {
        return route.fulfill({ json: { ...checkup, source: 'workspace', filename: null } });
      }
      const payload = route.request().postDataJSON();
      requests.push(payload);
      return route.fulfill({ json: payload.use_workspace ? { ...checkup, source: 'workspace', filename: null } : checkup });
    });
    await page.goto('/');
    await waitForAppReady(page);
    const card = page.getByTestId('blotter-checkup');
    await expect(page.getByRole('heading', { name: '30 秒交割单极速体检' })).toBeVisible();
    await card.getByTestId('blotter-file').setInputFiles({ name: 'toy.csv', mimeType: 'text/csv', buffer: Buffer.from(csv) });
    for (const bullet of bullets) await expect(card.getByText(bullet, { exact: true })).toBeVisible();
    expect(requests).toEqual([{ filename: 'toy.csv', content_base64: Buffer.from(csv).toString('base64'), market: 'CN-A' }]);
    await expect(card.locator('[data-attribution]')).toHaveCount(7);
    await expect(card.locator('[data-attribution="stock_picking"] .badge')).toContainText('市场数据不足');
    await expect(card.locator('[data-attribution="initial_sizing"] .badge')).toContainText('缺少账户净值');
    await expect(card.locator('[data-attribution="scaling_in"] .badge')).toContainText('不适用');
    const exit = card.locator('[data-attribution="exit_timing"]');
    await exit.getByText('逐周期指标', { exact: true }).click();
    await expect(exit.getByText('已实现净盈亏')).toBeVisible();
    await expect(card.getByText('闭仓描述统计', { exact: true })).toBeVisible();
    await expect(card.getByText('亏损加仓 Tilt', { exact: true })).toBeVisible();
    await expect(card.getByText('样例数据质量提示')).toBeVisible();
    await expect(card.getByText(safety, { exact: true })).toBeVisible();
    await expect(card.getByText('本体验不修改工作区账本，不下单不荐股。')).toBeVisible();
    await expectNoOverflow(page);

    await card.getByRole('button', { name: '体检工作区成交' }).click();
    await expect(card.getByText(bullets[0], { exact: true })).toBeVisible();
    expect(requests[1]).toEqual({ use_workspace: true });

    await openView(page, '洞察');
    await page.getByText('机构归因与风格画像', { exact: true }).click();
    await expect(page.locator('[data-attribution]')).toHaveCount(7);
    await expect(page.getByRole('heading', { name: '交易风格画像' })).toBeVisible();
    await page.getByText('持仓天数', { exact: true }).click();
    await expect(page.getByText('分桶阈值')).toBeVisible();
    await expectNoOverflow(page);
    expect(errors).toEqual([]);
  });

  test('shows governance and aborts only after a nonblank confirmation', async ({ page, waitForAppReady }) => {
    const requests: unknown[] = [];
    let status = shadow.status;
    await page.route('**/api/v2/governance-status', route => route.fulfill({ json: {
      safety, schema_version: 'workbench_governance.v2',
      authority: {
        champions: [{ scope: 'toy-scope', family: 'rsi', candidate_hash: 'toy-champion', version: 2, status: 'promoted' }],
        candidates: [{ candidate_hash: 'toy-candidate', payload: { scope: 'toy-scope', family: 'rsi' } }],
        recent_events: [], pending_outbox: 0,
      },
      shadow: { sessions: [{ ...shadow, status }] },
      holdout: {
        reservations: [{ reservation_id: 'toy-holdout', status: 'consumed', isolation_mode: 'exploration_only' }],
        isolation_mode: 'exploration_only',
      },
      recent_tasks: [],
    } }));
    await page.route('**/api/v2/shadow/abort', route => {
      requests.push(route.request().postDataJSON());
      status = 'shadow_aborted';
      return route.fulfill({ json: { ...shadow, safety, status, champion_mutated: false } });
    });
    await page.goto('/');
    await waitForAppReady(page);
    await openView(page, '策略实验室');
    await page.getByRole('tab', { name: /规则库/ }).click();
    const panel = page.getByTestId('v2-governance');
    await expect(panel.getByRole('heading', { name: /PromotionAuthority/ })).toBeVisible();
    await expect(panel.getByText('toy-champion', { exact: true })).toBeVisible();
    await expect(panel.getByText('toy-candidate', { exact: true })).toBeVisible();
    await expect(panel.getByText('exploration_only', { exact: true })).toBeVisible();
    await expect(panel.getByText('已消费', { exact: true })).toBeVisible();
    const window = panel.getByTestId('shadow-session');
    await expect(window.getByText('4 / 10', { exact: true })).toBeVisible();
    await expect(window.getByText('23 / 50', { exact: true })).toBeVisible();
    await expect(window.getByText('硬违规数', { exact: true })).toBeVisible();
    await window.getByRole('button', { name: '中止 Shadow', exact: true }).click();
    const note = window.getByRole('textbox', { name: /中止备注/ });
    await note.fill('   ');
    await window.getByRole('button', { name: '确认中止' }).click();
    await expect(window.getByRole('alert')).toHaveText('请填写中止备注。');
    await expect(note).toBeFocused();
    expect(requests).toEqual([]);
    await expectNoOverflow(page);
    await note.fill('  样例漂移超出阈值  ');
    await window.getByRole('button', { name: '确认中止' }).click();
    await expect(panel.getByText('已中止 Shadow。', { exact: true })).toBeVisible();
    await expect(window.getByText('已中止', { exact: true })).toBeVisible();
    await expect(window.getByRole('button', { name: '中止 Shadow', exact: true })).toHaveCount(0);
    expect(requests).toEqual([{ session_id: 'toy-shadow', actor: 'workbench-user', note: '样例漂移超出阈值' }]);
    await expectNoOverflow(page);
    expect(errors).toEqual([]);
  });

  test('missing v2 reads preserve the original insight and rules views', async ({ page, waitForAppReady }) => {
    await page.route('**/api/v2/**', route => route.fulfill({ status: 404, contentType: 'text/html', body: 'Unavailable' }));
    await page.goto('/');
    await waitForAppReady(page);
    await openView(page, '洞察');
    await page.getByText('机构归因与风格画像', { exact: true }).click();
    await expect(page.getByText(/暂无体检结果/)).toBeVisible();
    await expect(page.getByRole('tab', { name: '模式画像' })).toBeVisible();
    await openView(page, '策略实验室');
    await page.getByRole('tab', { name: /规则库/ }).click();
    await expect(page.getByTestId('v2-governance').getByText('暂无 v2 治理记录。')).toBeVisible();
    await expect(page.getByRole('heading', { name: /Champion 规则/ })).toBeVisible();
    await expectNoOverflow(page);
    // Chromium logs the intentionally mocked HTTP 404s as resource errors.
    expect(errors.filter(message => !/^Failed to load resource: .*404/.test(message))).toEqual([]);
  });
});

test('built workbench reads checkup and governance from the local server', async ({ page }, testInfo) => {
  const server = spawn(process.env.PYTHON_BIN || 'python3', [
    '-m', 'smartmoney_cub_harness.cli', 'trader', 'serve', '--mode', 'local',
    '--host', '127.0.0.1', '--port', '0', '--no-browser', '--state-dir', testInfo.outputPath('workspace'),
  ], { stdio: ['ignore', 'ignore', 'pipe'] });
  const closed = new Promise<void>(resolve => server.once('close', () => resolve()));
  let startupLog = '';
  server.stderr.setEncoding('utf8').on('data', chunk => { startupLog += chunk; });
  server.on('error', error => { startupLog += error.message; });

  try {
    const address = () => startupLog.match(/smartmoney-cub trader: (http:\/\/127\.0\.0\.1:\d+\/)/)?.[1];
    await expect.poll(address, { timeout: 10_000 }).toBeTruthy();
    await page.goto(address()!);
    const card = page.getByTestId('blotter-checkup');
    const checkupResponse = page.waitForResponse(response =>
      new URL(response.url()).pathname === '/api/v2/blotter-checkup' && response.request().method() === 'POST',
    );
    const fills = [
      'date,time,symbol,side,price,quantity,fee',
      '2025-01-02,09:35,000001,BUY,10,100,0',
      '2025-01-03,10:05,000001,SELL,11,100,1',
    ].join('\n');
    await card.getByTestId('blotter-file').setInputFiles({ name: 'toy.csv', mimeType: 'text/csv', buffer: Buffer.from(fills) });
    const upload = await checkupResponse;
    expect(upload.status()).toBe(200);
    expect(await upload.json()).toMatchObject({
      safety, schema_version: 'workbench_checkup.v2', source: 'upload',
      summary: { fill_count: 2, closed_episodes: 1, net_pnl: 99 },
    });
    await expect(card.locator('[data-attribution]')).toHaveCount(7);

    const governanceResponse = page.waitForResponse(response =>
      new URL(response.url()).pathname === '/api/v2/governance-status',
    );
    await openView(page, '策略实验室');
    await page.getByRole('tab', { name: /规则库/ }).click();
    const governance = await governanceResponse;
    expect(governance.status()).toBe(200);
    expect(await governance.json()).toMatchObject({
      safety, schema_version: 'workbench_governance.v2',
      authority: { champions: [], candidates: [] }, shadow: { sessions: [] },
    });
    await expect(page.getByTestId('v2-governance').getByText(safety, { exact: true })).toBeVisible();
  } finally {
    server.kill();
    await closed;
  }
});
