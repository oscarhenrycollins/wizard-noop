'use strict';
const el = id => document.getElementById(id);
const NAMES = {
  dailyMetric: 'Days', sleepSession: 'Sleeps', workout: 'Workouts', journal: 'Journal answers',
  hrSample: 'Heart rate samples', rrInterval: 'Beat-to-beat intervals', spo2Sample: 'Blood oxygen samples',
  skinTempSample: 'Skin temperature samples', respSample: 'Breathing samples', gravitySample: 'Motion samples',
  battery: 'Strap battery readings', event: 'Strap events',
};

// Errors are shown; confirmations are announced to screen readers only.
function say(text, kind = '') {
  const s = el('status');
  s.classList.toggle('wz-sr', !kind);
  s.classList.toggle('note', kind === 'note');
  s.textContent = text;
}

async function request(path, data) {
  const init = data === undefined ? {} : { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data) };
  const response = await fetch(path, init);
  let body = {};
  try { body = await response.json(); } catch (e) {}
  if (!response.ok) throw new Error(body.error || 'The app could not do that. Try again.');
  return body;
}

function ago(iso) {
  if (!iso) return 'never';
  const s = Math.max(0, (Date.now() - Date.parse(iso)) / 1000);
  if (s < 90) return 'just now';
  if (s < 5400) return Math.round(s / 60) + ' min ago';
  if (s < 129600) return Math.round(s / 3600) + ' h ago';
  return new Date(iso).toLocaleString(undefined, { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });
}

function renderStatus(s) {
  const p = s.push || {};
  const on = s.status === 'connected';
  el('conn-pill').textContent = on ? 'Receiving' : 'Waiting';
  el('conn-pill').className = 'wz-pill ' + (on ? 'on' : 'off');
  el('conn-line').textContent = on ? 'Last push ' + ago(p.last_push) : 'No push from NOOP yet';
  el('conn-sub').textContent = s.latest_date ? 'Data from ' + s.history_from + ' to ' + s.latest_date : 'Follow the steps below on your phone.';
  renderBattery(p.battery);
  const list = el('rows'); list.replaceChildren();
  const rows = p.rows || {}, seen = p.last_received || {}, keep = p.retention_days || {};
  for (const k of (p.streams || Object.keys(rows))) {
    const n = rows[k] || 0;
    const li = document.createElement('li'); li.className = 'wz-row';
    const main = document.createElement('span'); main.className = 'wz-main';
    const b = document.createElement('b'); b.textContent = NAMES[k] || k;
    const sm = document.createElement('small');
    sm.textContent = n.toLocaleString() + (n === 1 ? ' record' : ' records') +
      (seen[k] ? ' · ' + ago(seen[k]) : '') + (keep[k] ? ' · last ' + keep[k] + ' days kept' : '');
    main.append(b, sm); li.append(main); list.append(li);
  }
  const err = p.last_error;
  el('last-error').hidden = !err;
  if (err) el('last-error').textContent = 'Last error ' + ago(err.at) + ': ' + String(err.code).replace(/_/g, ' ') + (err.http ? ' (HTTP ' + err.http + ')' : '');
}

function renderBattery(bt) {
  const box = el('battery');
  box.hidden = !bt || bt.soc_pct == null;
  if (box.hidden) return;
  el('battery-line').textContent = Math.round(bt.soc_pct) + '%' + (bt.charging ? ', charging' : '');
  el('battery-sub').textContent = 'Strap battery, ' + ago(bt.at);
  el('battery-pill').textContent = bt.charging ? 'Charging' : (bt.soc_pct < 20 ? 'Low' : 'OK');
  el('battery-pill').className = 'wz-pill ' + (bt.soc_pct < 20 && !bt.charging ? 'off' : 'on');
}

function renderSetup(s) {
  el('f-url').value = s.endpoint_url || '';
  el('f-token').value = s.token || '';
  el('token-note').textContent = s.token_visible ? 'Paste it into NOOP. Keep it private.' : 'Open this app through your Wizard to see the token.';
}

async function copyFrom(input, btn) {
  let ok = false;
  try { await navigator.clipboard.writeText(input.value); ok = true; } catch (_) {}
  if (!ok) {
    const t = input.type; input.type = 'text'; input.select();
    try { ok = document.execCommand('copy'); } catch (_) {}
    input.type = t;
  }
  if (ok) { const old = btn.textContent; btn.textContent = 'Copied'; setTimeout(() => { btn.textContent = old; }, 1500); say('Copied.'); }
  else say('Select it and use your device\u2019s copy.', 'note');
}
document.addEventListener('click', e => {
  const b = e.target.closest('[data-copy]');
  if (b) copyFrom(el(b.dataset.copy), b);
});

async function refresh() {
  try { renderStatus(await request('api/status')); } catch (e) { say(e.message, 'error'); }
}

el('regen').onclick = () => WzSheet.open(el('sheet-regen'));
el('regen-go').onclick = async () => {
  const old = el('f-token').value;
  el('f-token').value = ''; el('sheet-regen').close();
  try { await request('api/token/regenerate', {}); renderSetup(await request('api/setup')); say('New token ready. Paste it into NOOP.', 'note'); }
  catch (e) { el('f-token').value = old; say(e.message, 'error'); }
};
el('open-reset').onclick = () => { el('settings').close(); WzSheet.open(el('sheet-reset')); };
el('reset-go').onclick = async () => {
  el('sheet-reset').close();
  el('rows').replaceChildren();
  try { renderStatus(await request('api/reset', {})); say('Deleted. NOOP sends the last 14 days on its next export.', 'note'); }
  catch (e) { say(e.message, 'error'); refresh(); }
};

// Domain-only Back callbacks: this one-screen app is already at root.
if (!window.WizardApp || WizardApp.version !== 1) {
  say('Wizard system functions are unavailable. Open this app through Wizard.', 'error');
} else {
  WizardApp.ready({ name: 'wizard-noop', version: '0.3.0' });
  WizardApp.back.register({ canGoBack: () => false, back: () => false });
}

function renderProfile(p) {
  el('f-maxhr').value = p.max_hr_from === 'owner' ? p.max_hr : '';
  el('maxhr-note').textContent = p.max_hr
    ? 'Using ' + p.max_hr + ' bpm' + (p.max_hr_from === 'owner' ? '' : ' (from your age)') + '. Moderate activity starts at 40% and vigorous at 60% of your heart-rate reserve.'
    : 'Set it to count active minutes. Moderate activity starts at 40% and vigorous at 60% of your heart-rate reserve.';
}
el('save-maxhr').onclick = async () => {
  const v = el('f-maxhr').value.trim(), btn = el('save-maxhr');
  btn.disabled = true;
  try { renderProfile(await request('api/profile', { max_hr: v === '' ? null : Number(v) })); say('Saved. Health updates in a few minutes.', 'note'); }
  catch (e) { say(e.message, 'error'); }
  finally { btn.disabled = false; }
};

let tryFeatures = null;
el('open-settings').onclick = () => {
  if (!tryFeatures && window.WzTryFeatures) tryFeatures = WzTryFeatures.mount(el('try-features'), { path: 'api/switches' });
  else if (tryFeatures) tryFeatures.reload();
  request('api/profile').then(renderProfile).catch(() => {});
  WzSheet.open(el('settings'));
};
fetch('healthz').then(r => r.json()).then(h => { if (h.version) el('about-version').textContent = 'Self-hosted push 1.0 · v' + h.version; }).catch(() => {});

request('api/setup').then(renderSetup).catch(e => say(e.message, 'error'));
refresh();
setInterval(() => { if (!document.hidden) refresh(); }, 30000);
document.addEventListener('visibilitychange', () => { if (!document.hidden) refresh(); });
