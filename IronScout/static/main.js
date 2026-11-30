// IronScout — Main JS (shared by every page; loaded before page scripts)

// Mobile sidebar: the full-screen backdrop (base.html) already closes it on
// any outside tap. A second "click outside" listener used to live here, but
// it ran on the same tap that opened the sidebar — the tap usually lands on
// the hamburger's <svg>, not the button, so it counted as "outside" and shut
// the sidebar at once, leaving only the dark backdrop on screen.

// ─── Modals ──────────────────────────────────────────────────────────────────
// One way to open and one way to close, used by the ✕ buttons, a click on
// the dark overlay and the Escape key alike. Closing also pauses any video
// inside: the report modal used to be hidden with its recording still playing.
function openModal(id) {
  const el = document.getElementById(id);
  if (!el) return;
  el.style.display = 'flex';
  const first = el.querySelector('input, select, textarea');
  if (first) first.focus();
}

function closeModal(el) {
  if (typeof el === 'string') el = document.getElementById(el);
  if (!el) return;
  if (el._cancel) { el._cancel(); return; }   // confirmDialog: resolves "Cancel"
  el.style.display = 'none';
  el.querySelectorAll('video').forEach(v => v.pause());
  if (el._onClose) el._onClose();             // page hook, e.g. the report's URL
}

function topOpenModal() {
  const open = Array.from(document.querySelectorAll('.modal-overlay'))
    .filter(o => getComputedStyle(o).display !== 'none');
  return open[open.length - 1] || null;
}

document.addEventListener('click', (e) => {
  if (e.target.classList.contains('modal-overlay')) closeModal(e.target);
});
document.addEventListener('keydown', (e) => {
  if (e.key !== 'Escape') return;
  const top = topOpenModal();
  if (top) { e.preventDefault(); closeModal(top); }
});
// Tab stays inside the open modal: it used to walk out into the page behind
// it (sidebar links, table buttons) while the modal still covered them.
const FOCUSABLE = 'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), ' +
                  'textarea:not([disabled]), video[controls], [tabindex]:not([tabindex="-1"])';
document.addEventListener('keydown', (e) => {
  if (e.key !== 'Tab') return;
  const top = topOpenModal();
  if (!top) return;
  const items = Array.from(top.querySelectorAll(FOCUSABLE)).filter(el => el.getClientRects().length > 0);
  if (!items.length) return;
  const first = items[0], last = items[items.length - 1];
  if (!top.contains(document.activeElement)) { e.preventDefault(); first.focus(); }
  else if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
  else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
});

// ─── Confirm dialog ──────────────────────────────────────────────────────────
// In-page replacement for confirm(). Returns a Promise<boolean>.
// The native dialog froze every script on the page while it was open — on
// the Monitor page that included the joystick heartbeat — and could not be
// styled to tell a routine question from a destructive one.
function confirmDialog(message, { confirmLabel = 'Confirm', danger = false } = {}) {
  return new Promise(resolve => {
    const overlay = document.createElement('div');
    overlay.className = 'modal-overlay';
    overlay.innerHTML =
      '<div class="modal modal-small" role="alertdialog" aria-modal="true">' +
        '<div class="modal-body"><p class="confirm-message"></p></div>' +
        '<div class="modal-footer">' +
          '<button type="button" class="btn-outline" data-act="cancel">Cancel</button>' +
          `<button type="button" class="${danger ? 'btn-danger' : 'btn-primary'}" data-act="ok"></button>` +
        '</div>' +
      '</div>';
    const msg = overlay.querySelector('.confirm-message');
    const ok  = overlay.querySelector('[data-act="ok"]');
    msg.textContent = message;          // text, never HTML: names go in here
    ok.textContent  = confirmLabel;
    const returnFocus = document.activeElement;

    function finish(value) {
      overlay.remove();
      if (returnFocus && returnFocus.focus) returnFocus.focus();
      resolve(value);
    }
    overlay._cancel = () => finish(false);
    overlay.querySelector('[data-act="cancel"]').addEventListener('click', () => finish(false));
    ok.addEventListener('click', () => finish(true));

    document.body.appendChild(overlay);
    ok.focus();
  });
}

// ─── Toasts ──────────────────────────────────────────────────────────────────
// In-page replacement for alert(): a short message in the corner that goes
// away by itself (or on click) and never blocks the page.
// type: 'info' | 'success' | 'error'.
function showToast(message, type = 'info', ms = 5000) {
  let stack = document.getElementById('toastStack');
  if (!stack) {
    stack = document.createElement('div');
    stack.id = 'toastStack';
    stack.className = 'toast-stack';
    document.body.appendChild(stack);
  }
  const t = document.createElement('div');
  t.className = `toast toast-${type}`;
  // Errors interrupt a screen reader; other messages wait their turn.
  t.setAttribute('role', type === 'error' ? 'alert' : 'status');
  t.textContent = message;
  t.addEventListener('click', () => t.remove());
  stack.appendChild(t);
  setTimeout(() => t.remove(), ms);
}

// For a message that must survive the location.reload() right after it
// (e.g. "deleted, but some files could not be removed"): stored for this tab
// only and shown once the page has loaded again.
const PENDING_TOAST_KEY = 'ironscout-pending-toast';
function showToastAfterReload(message, type = 'info') {
  try {
    sessionStorage.setItem(PENDING_TOAST_KEY, JSON.stringify({ message, type }));
  } catch (e) {
    showToast(message, type);   // storage blocked: show it now instead
  }
}
document.addEventListener('DOMContentLoaded', () => {
  try {
    const raw = sessionStorage.getItem(PENDING_TOAST_KEY);
    if (!raw) return;
    sessionStorage.removeItem(PENDING_TOAST_KEY);
    const { message, type } = JSON.parse(raw);
    showToast(message, type, 9000);
  } catch (e) {
    // Storage unavailable or bad value: nothing to show.
  }
});

// ─── List filters (Missions / Reports) ───────────────────────────────────────
// Leave empty fields and the default sort out of the URL, so a search for
// "panabo" reads ?q=panabo instead of ?q=panabo&status=&from=&to=&sort=newest.
// Disabled controls are not submitted.
document.addEventListener('submit', (e) => {
  const form = e.target;
  if (!form.classList || !form.classList.contains('list-filters')) return;
  Array.from(form.elements).forEach(el => {
    if (!el.name) return;
    if (el.value === '' || (el.name === 'sort' && el.value === 'newest')) el.disabled = true;
  });
});
// Back/forward can restore this page from the browser's cache exactly as it
// was left — with those controls still disabled. Turn them back on.
window.addEventListener('pageshow', () => {
  document.querySelectorAll('.list-filters [disabled]').forEach(el => { el.disabled = false; });
});

// ─── Dates ───────────────────────────────────────────────────────────────────
// One display format for stored timestamps. SensorData/Missions store
// "2026-11-16 19:46:06" and VideoFeed "2026-11-16T19:45:57.022704", and the
// raw values used to show up side by side. → "2026-11-16 19:46:06"
// (or "2026-11-16 19:46" with withSeconds = false).
function fmtTimestamp(ts, withSeconds = true) {
  if (!ts) return '—';
  return String(ts).replace('T', ' ').slice(0, withSeconds ? 19 : 16);
}

// ─── Detection colours ───────────────────────────────────────────────────────
// Colour per detection category (server/part_grouping.py): a person, a single
// body part seen on its own, or an animal. Shared by the Monitor page and the
// mission report so a category looks the same everywhere.
const DETECTION_COLORS = { person:'#22c55e', part:'#eab308', animal:'#f97316' };
function detectionColor(category) { return DETECTION_COLORS[category] || '#3b82f6'; }
// Inline style for a category badge. Safe in a style attribute: the colour
// only ever comes from the fixed table above, never from the data.
function detectionBadgeStyle(category) {
  const c = detectionColor(category);
  return `background:${c}22;color:${c};border:1px solid ${c};`;
}

// (Alerts used to fade out after 5 s. The only one is the login error, which
// then vanished before it was read and left an empty box behind; it now
// stays until the next login attempt.)

// ─── HTML escaping ───────────────────────────────────────────────────────────
// For any value placed into innerHTML. Location in particular is free-form
// text an operator typed at mission creation with no server-side
// sanitization, so without this a Location like
// '<img src=x onerror=alert(document.cookie)>' would run in the browser of
// anyone who later opens that mission's report — a stored XSS that could
// hijack an Admin's session. One copy here; it used to be pasted into three
// templates.
// The apostrophe must be in the map itself: the character class matches it,
// so a missing entry turned every ' into the text "undefined".
function escapeHtml(value) {
  return String(value ?? '')
    .replace(/[&<>"']/g, function (ch) {
      return ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'})[ch];
    });
}

// ─── JSON API calls ──────────────────────────────────────────────────────────
// fetch + res.json() with every failure turned into an object the caller can
// show: { success:false, error:"..." }. Bare `await res.json()` threw on a
// network drop or an HTML error page, and the click then did nothing visible.
// Successful JSON is returned as-is, so callers keep checking d.success or
// d.error exactly as the API defines them.
async function apiJson(url, options) {
  let res;
  try {
    res = await fetch(url, options);
  } catch (e) {
    return { success: false, error: 'Could not reach the server. Check the connection and try again.' };
  }
  let data = null;
  try {
    data = await res.json();
  } catch (e) {
    // Not JSON (e.g. an HTML error page) — reported below.
  }
  if (data && typeof data === 'object') {
    if (!res.ok && !data.error) data.error = `Server error (${res.status}).`;
    return data;
  }
  return { success: false, error: `Server error (${res.status}).` };
}

// ─── Theme Toggle ────────────────────────────────────────────────────────────
// The saved theme is applied before first paint by _theme_init.html (included
// right after <body> opens), so a reload in light mode never flashes dark.
// The sun/moon icon and the button colour follow body.light-mode in CSS, so
// switching only has to flip that one class — there is no icon state here
// that could drift out of step with the page.
const THEME_KEY = 'ironscout-theme';

function toggleTheme() {
  const isLight = document.body.classList.toggle('light-mode');
  try {
    localStorage.setItem(THEME_KEY, isLight ? 'light' : 'dark');
  } catch (e) {
    // Storage disabled or full: the theme still applies to this page, it
    // just will not be remembered on the next load.
  }
}
