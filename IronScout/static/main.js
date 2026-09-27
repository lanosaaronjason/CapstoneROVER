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
function initTheme() {
  // Check localStorage for saved theme preference
  const savedTheme = localStorage.getItem('ironscout-theme');
  
  if (savedTheme === 'light') {
    document.body.classList.add('light-mode');
    updateThemeIcon(true);
  } else {
    // Default to dark mode
    document.body.classList.remove('light-mode');
    updateThemeIcon(false);
  }
}

function updateThemeIcon(isLightMode) {
  const moonIcon = document.getElementById('moonIcon');
  const sunIcon = document.getElementById('sunIcon');
  const sunLines = document.querySelectorAll('[id^="sunLine"]');
  const sunCircle = document.getElementById('sunIcon');
  
  if (isLightMode) {
    // Show sun icon
    if (moonIcon) moonIcon.style.display = 'none';
    if (sunIcon) sunIcon.style.display = 'block';
    sunLines.forEach(line => line.style.display = 'block');
  } else {
    // Show moon icon
    if (moonIcon) moonIcon.style.display = 'block';
    if (sunIcon) sunIcon.style.display = 'none';
    sunLines.forEach(line => line.style.display = 'none');
  }
}

function toggleTheme() {
  const isCurrentlyLight = document.body.classList.contains('light-mode');
  const themeToggle = document.getElementById('themeToggle');
  
  if (isCurrentlyLight) {
    // Switch to dark mode
    document.body.classList.remove('light-mode');
    localStorage.setItem('ironscout-theme', 'dark');
    updateThemeIcon(false);
    if (themeToggle) themeToggle.classList.remove('light-mode-btn');
  } else {
    // Switch to light mode
    document.body.classList.add('light-mode');
    localStorage.setItem('ironscout-theme', 'light');
    updateThemeIcon(true);
    if (themeToggle) themeToggle.classList.add('light-mode-btn');
  }
}

// Initialize theme on page load
document.addEventListener('DOMContentLoaded', initTheme);