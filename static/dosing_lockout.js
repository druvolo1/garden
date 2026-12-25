// Shows / removes the dosing-guard banner on a zone card.
//   cardEl   - the .data-container element for the zone
//   guard    - dosing_guard from the zone's status: { lockout, reversal_block }
//              (missing/null = nothing to show)
//   host     - hostname of the zone for remote zones, null for this device
//   zoneName - name shown in the confirmation prompt
//
// Lockout  -> red card, stays until someone presses the resume button.
// Reversal -> amber card, a temporary pause that lifts by itself.
function renderDosingGuard(cardEl, guard, host, zoneName) {
  if (!cardEl) return;
  const lockout = guard && guard.lockout;
  const pause = !lockout && guard && guard.reversal_block;
  let banner = cardEl.querySelector(':scope > .lockout-banner');

  cardEl.classList.toggle('dosing-lockout', !!lockout);
  cardEl.classList.toggle('dosing-paused', !!pause);

  if (!lockout && !pause) {
    if (banner) banner.remove();
    return;
  }

  const key = lockout ? 'lockout:' + lockout.time : 'pause:' + pause.blocked_type + ':' + pause.until;
  if (banner && banner.dataset.guardKey === key) return;  // already showing this one
  if (banner) banner.remove();

  const name = zoneName || 'this zone';
  const add = (tag, cls, text) => {
    const el = document.createElement(tag);
    if (cls) el.className = cls;
    el.textContent = text;
    banner.appendChild(el);
    return el;
  };
  const fmt = (iso) => {
    const t = new Date(iso);
    return isNaN(t.getTime()) ? '' : t.toLocaleString();
  };
  const label = (type) => (type === 'up' ? 'pH Up' : 'pH Down');

  banner = document.createElement('div');
  banner.className = 'lockout-banner' + (pause ? ' paused' : '');
  banner.dataset.guardKey = key;

  if (pause) {
    add('div', 'lockout-heading', '\u23F8 AUTO DOSING IS PAUSED');
    add('div', 'lockout-title', label(pause.blocked_type) + ' is on hold until ' + fmt(pause.until));
    add('div', 'lockout-action',
      'What to do: nothing \u2013 it will start again by itself. If the pH is still out of range ' +
      'after that time, test the pH by hand.');
    add('div', 'lockout-detail',
      label(pause.last_type) + ' was added ' + fmt(pause.last_time) + '. The system waits before ' +
      'dosing the opposite way so it cannot fight itself.');
    cardEl.insertBefore(banner, cardEl.firstChild);
    return;
  }

  add('div', 'lockout-heading', '\u26A0 AUTO DOSING IS STOPPED');
  add('div', 'lockout-title', lockout.title || 'A safety check stopped auto dosing.');
  add('div', 'lockout-action', 'What to do: ' + (lockout.action || 'Check the reservoir, probe and pumps.'));
  const when = fmt(lockout.time);
  add('div', 'lockout-detail', (lockout.message || '') + (when ? ' Stopped ' + when + '.' : ''));
  add('div', 'lockout-detail', 'No pH Up or pH Down will be added automatically until this is resumed.');

  const btn = add('button', 'lockout-resume-btn', 'I have checked it \u2013 resume auto dosing');
  btn.addEventListener('click', () => {
    const ok = confirm(
      'Resume auto dosing on ' + name + '?\n\n' +
      'It was stopped because: ' + (lockout.title || lockout.reason) + '\n\n' +
      'Only press OK if you have actually done this:\n' + (lockout.action || '') + '\n\n' +
      'If you have not checked, press Cancel.'
    );
    if (!ok) return;

    btn.disabled = true;
    const base = host ? `http://${host}:8000` : '';
    fetch(`${base}/api/dosage/guard/reset`, { method: 'POST' })
      .then(r => r.json().then(data => ({ ok: r.ok, data })))
      .then(({ ok, data }) => {
        if (ok && data.status === 'success') {
          renderDosingGuard(cardEl, null, host, zoneName);
        } else {
          btn.disabled = false;
          alert('Could not resume auto dosing: ' + (data.message || 'unknown error'));
        }
      })
      .catch(() => {
        btn.disabled = false;
        alert('Could not resume auto dosing: ' + name + ' did not answer.');
      });
  });

  cardEl.insertBefore(banner, cardEl.firstChild);
}
