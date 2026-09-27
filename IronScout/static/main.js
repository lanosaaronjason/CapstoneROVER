// IronScout — Main JS

// Sidebar mobile close on outside click
document.addEventListener('click', (e) => {
  const sidebar = document.getElementById('sidebar');
  const toggle = document.querySelector('.sidebar-toggle');
  if (sidebar && sidebar.classList.contains('open') && !sidebar.contains(e.target) && e.target !== toggle) {
    sidebar.classList.remove('open');
  }
});

// Close modals on overlay click
document.addEventListener('click', (e) => {
  if (e.target.classList.contains('modal-overlay')) {
    e.target.style.display = 'none';
  }
});

// Auto-dismiss alerts after 5s
document.querySelectorAll('.alert').forEach(el => {
  setTimeout(() => el.style.opacity = '0', 5000);
});

// ─── Theme Toggle ────────────────────────────────────────────────────────────
// The theme itself is applied by a small inline script in the <head> of
// base.html and login.html, BEFORE the page paints. Applying it only from
// here meant every load rendered dark first and then flipped to light,
// which reads as a broken toggle. This file owns the rest: the icon, the
// button state, and the click handler.
const THEME_KEY = 'ironscout-theme';

function readStoredTheme() {
  try {
    return localStorage.getItem(THEME_KEY);
  } catch (e) {
    // Private browsing can make localStorage throw on read as well as write.
    return null;
  }
}

function applyTheme(theme) {
  // Single place that decides what "light" and "dark" look like, so the
  // page-load path and the click path cannot drift apart. The button's own
  // styling used to be set only on click, so a reload while in light mode
  // left a dark-styled button sitting on a light page.
  const isLight = theme === 'light';
  const themeToggle = document.getElementById('themeToggle');

  document.body.classList.toggle('light-mode', isLight);
  if (themeToggle) themeToggle.classList.toggle('light-mode-btn', isLight);
  updateThemeIcon(isLight);
}

function currentTheme() {
  return document.body.classList.contains('light-mode') ? 'light' : 'dark';
}

function initTheme() {
  // Re-apply whatever the pre-paint script already chose, rather than
  // deriving it a second time — one source of truth for the decision.
  applyTheme(readStoredTheme() === 'light' ? 'light' : currentTheme());
}

function updateThemeIcon(isLightMode) {
  const moonIcon = document.getElementById('moonIcon');
  const sunIcon = document.getElementById('sunIcon');
  const sunLines = document.querySelectorAll('[id^="sunLine"]');

  if (isLightMode) {
    if (moonIcon) moonIcon.style.display = 'none';
    if (sunIcon) sunIcon.style.display = 'block';
    sunLines.forEach(line => line.style.display = 'block');
  } else {
    if (moonIcon) moonIcon.style.display = 'block';
    if (sunIcon) sunIcon.style.display = 'none';
    sunLines.forEach(line => line.style.display = 'none');
  }
}

function toggleTheme() {
  const next = currentTheme() === 'light' ? 'dark' : 'light';
  applyTheme(next);
  try {
    localStorage.setItem(THEME_KEY, next);
  } catch (e) {
    // Storage disabled or full: the theme still applies to this page, it
    // just will not be remembered on the next load.
  }
}

// Initialize theme on page load
document.addEventListener('DOMContentLoaded', initTheme);