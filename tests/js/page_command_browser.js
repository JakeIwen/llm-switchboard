// browser_clean run-code driver. From the worktree, start a static-only fixture:
// python3 -m http.server --bind 127.0.0.1 --directory llm_switchboard/desk/static 0
// Navigate the isolated browser to the printed loopback port, then run this
// file with browser_run_code_unsafe. All API responses are intercepted.
async (page) => {
  const origin = page.url().split('/').slice(0, 3).join('/');
  if (!/^http:\/\/127\.0\.0\.1:\d+$/.test(origin)) throw new Error('Use the isolated static-only loopback fixture');
  const command = '/desk/api/command', op = command + '/op';
  const long = 'x'.repeat(400);
  const target = { host: 'pi', session_id: 's1', label: 'Fixture target', cwd: '/w', enrolled: true,
    registration: 'replied', generation: 3, lock: null };
  const snap = { version: 1, epoch: 'e1', run_id: 'run1', sends_enabled: true, commands_enabled: true,
    lock_store_error: null, targets: [target], requests: [] };
  const json = (route, data, status = 200) => route.fulfill({ status, json: data });
  const check = (ok, name) => { if (!ok) throw new Error(name); };
  const submitted = [], lookedUp = [];
  let mode = '503', held, tickets = 0;
  await page.unrouteAll({ behavior: 'ignoreErrors' });
  page.setDefaultTimeout(4500);
  await page.setViewportSize({ width: 360, height: 740 });
  await page.addInitScript(() => localStorage.setItem('desk.token', 'browser-fixture-token'));
  await page.route(origin + '/desk/**', (r) => r.continue({ url: origin + r.request().url().slice(origin.length + '/desk'.length) }));
  await page.route(origin + '/desk/api/**', async (r) => {
    const [path, query] = r.request().url().slice(origin.length).split('?');
    if (path === '/desk/api/state') {
      // Hold the long poll open, as a hub would until state changes.
      if (!query) return json(r, snap);
      return;
    }
    if (path === '/desk/api/activation') return json(r, { prior: 'p' });
    if (path === '/desk/api/activate') return json(r, { activation: 'a' });
    if (path === '/desk/api/ticket') return json(r, { ticket: 't' + ++tickets });
    if (path === command) {
      const { op_id } = r.request().postDataJSON();
      submitted.push(op_id);
      if (mode === 'hold') { held = { r, id: op_id }; return; }
      if (mode === '503') return json(r, { error: 'try again' }, 503);
      if (mode === 'duplicate') return json(r, { error: 'command already seen' }, 409);
      if (mode === 'rename') return json(r, { error: 'name already taken' }, 409);
      return json(r, { state: 'ran', op_id, output: ['shortid', 'label', '/w'], note: 'status line not visible right now' });
    }
    if (path === op) {
      const { op_id } = r.request().postDataJSON();
      lookedUp.push(op_id);
      return json(r, { state: 'ran', run_id: 'run1', op_id,
        steps: [{ command: 'compact', args: long, status: 'finished' }], diagnostic: long });
    }
    return json(r, {});
  });
  await page.goto(origin + '/desk/');
  const draft = page.getByTestId('draft'), review = page.getByTestId('review-btn'), send = page.getByTestId('send-btn');
  const start = async (text) => { await draft.fill(text); await review.click(); await send.click(); };
  const panel = () => page.getByTestId('command-op').last();
  const expectHeadline = (hasText) => panel().getByTestId('command-headline').filter({ hasText }).waitFor();
  await start('/compact ' + long);
  await expectHeadline('Finished running.');
  check(lookedUp[0] === submitted[0] && submitted.length === 1, '503 did not recover the original op');
  for (const id of ['command-steps', 'command-diagnostic']) {
    const wrapped = await panel().getByTestId(id).evaluate((el) =>
      getComputedStyle(el).overflowWrap === 'anywhere' && el.scrollWidth <= el.clientWidth + 1);
    check(wrapped, id + ' overflowed at 360 px');
  }
  mode = 'duplicate';
  await start('/clear');
  await expectHeadline('Finished running.');
  check(lookedUp[1] === submitted[1] && submitted.length === 2, '409 did not recover the original op');
  mode = 'rename';
  await start('/rename Taken');
  await expectHeadline('Not run: name already taken.');
  check(lookedUp.length === 2, 'duplicate title was not a refusal');
  mode = 'status';
  await start('/status');
  await panel().getByTestId('command-note').filter({ hasText: 'status line not visible right now' }).waitFor();
  check(await panel().getByTestId('command-after-clear').count() === 0, 'status note had a clear link');
  mode = 'hold';
  await start('/clear');
  await expectHeadline('Running…');
  await draft.fill('/clear x');
  await draft.fill('/clear');
  await review.click();
  check(!!held, 'missing original POST');
  await json(held.r, { state: 'ran', op_id: held.id });
  await expectHeadline('Finished running.');
  check(await draft.inputValue() === '/clear', 'late ran cleared the newer draft');
  return 'PASS: tablet at 360 px; 503 and duplicate-ID lookup, duplicate rename refusal, long step and diagnostic wrapping, status note, and late ran preserving a new draft.';
}
