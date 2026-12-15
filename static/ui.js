/* FinAxis Obsidian-Sapphire & Frosted-Glass UI Engine */
(function() {
  'use strict';

  function prefersReducedMotion() {
    return Boolean(globalThis.matchMedia && globalThis.matchMedia('(prefers-reduced-motion: reduce)').matches);
  }

  function isFormInputFocused() {
    var active = document.activeElement;
    if (!active || !active.tagName) return false;
    var tag = active.tagName.toUpperCase();
    return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || active.isContentEditable;
  }

  function syncSidebarToggleAria() {
    var collapsed = document.documentElement.classList.contains('sidebar-collapsed');
    var btns = document.querySelectorAll('[data-sidebar-toggle]');
    for (var btn of btns) {
      btn.setAttribute('aria-expanded', collapsed ? 'false' : 'true');
      btn.setAttribute('title', collapsed ? 'Expand sidebar (Ctrl+B)' : 'Collapse sidebar (Ctrl+B)');
    }
  }

  function resizeChartsSoon() {
    if (typeof Chart === 'undefined' || !Chart.instances) return;
    setTimeout(function() {
      var list = Object.values(Chart.instances);
      for (var inst of list) {
        if (inst && typeof inst.resize === 'function') {
          inst.resize();
        }
      }
    }, 320);
  }

  function toggleSidebarCollapse() {
    if (globalThis.innerWidth < 1024) {
      if (typeof globalThis.openMobileSidebar === 'function') {
        var sb = document.getElementById('app-sidebar');
        if (sb && sb.classList.contains('mobile-open') && typeof globalThis.closeMobileSidebar === 'function') {
          globalThis.closeMobileSidebar();
        } else {
          globalThis.openMobileSidebar();
        }
      }
      return;
    }
    var root = document.documentElement;
    var isCollapsed = root.classList.toggle('sidebar-collapsed');
    try {
      localStorage.setItem('finaxis_sidebar_collapsed', isCollapsed ? '1' : '0');
    } catch (e) {}
    hideRailTooltip();
    syncSidebarToggleAria();
    resizeChartsSoon();
  }

  function ensureRailTooltip() {
    var tip = document.getElementById('sidebar-rail-tooltip');
    if (tip) return tip;
    tip = document.createElement('div');
    tip.id = 'sidebar-rail-tooltip';
    tip.className = 'sidebar-rail-tooltip';
    tip.setAttribute('role', 'tooltip');
    document.body.appendChild(tip);
    return tip;
  }

  function hideRailTooltip() {
    var tip = document.getElementById('sidebar-rail-tooltip');
    if (tip) tip.classList.remove('visible');
  }

  function showRailTooltipFor(el) {
    if (globalThis.innerWidth < 1024) return;
    if (!document.documentElement.classList.contains('sidebar-collapsed')) return;
    var label = el.dataset.tooltip || el.textContent.trim();
    if (!label) return;
    var rect = el.getBoundingClientRect();
    var tip = ensureRailTooltip();
    tip.textContent = label;
    tip.style.top = Math.round(rect.top + rect.height / 2) + 'px';
    tip.style.left = Math.round(rect.right + 12) + 'px';
    tip.classList.add('visible');
  }

  function initSidebarTooltips() {
    var items = document.querySelectorAll('.app-sidebar .nav-item, .app-sidebar .btn-sidebar-add');
    for (var item of items) {
      item.addEventListener('mouseenter', function() { showRailTooltipFor(this); });
      item.addEventListener('focus', function() { showRailTooltipFor(this); });
      item.addEventListener('mouseleave', hideRailTooltip);
      item.addEventListener('blur', hideRailTooltip);
    }
    var sb = document.getElementById('app-sidebar');
    if (sb) {
      sb.addEventListener('scroll', hideRailTooltip, { passive: true });
    }
  }

  function toggleProfileDropdown() {
    var menu = document.getElementById('profile-dropdown-menu');
    var notif = document.getElementById('notification-dropdown');
    if (notif) notif.classList.remove('active');
    if (menu) menu.classList.toggle('active');
  }

  function openSignoutModal() {
    var menu = document.getElementById('profile-dropdown-menu');
    if (menu) menu.classList.remove('active');
    var modal = document.getElementById('modal-signout');
    if (modal) modal.classList.add('active');
  }

  function triggerThemeFlash(nextTheme) {
    if (prefersReducedMotion()) return;
    var root = document.documentElement;
    var flash = document.getElementById('theme-flash-overlay');
    root.classList.add('theme-transitioning');
    if (flash) {
      flash.dataset.nextTheme = nextTheme;
      flash.classList.remove('active');
      void flash.offsetWidth;
      flash.classList.add('active');
    }
    setTimeout(function() {
      root.classList.remove('theme-transitioning');
      if (flash) flash.classList.remove('active');
    }, 440);
  }

  function syncChartColorsForTheme(isDark) {
    if (typeof Chart === 'undefined') return;
    var gridColor = isDark ? 'rgba(96, 165, 250, 0.12)' : 'rgba(15, 23, 62, 0.07)';
    var textColor = isDark ? '#94a3c8' : '#64748b';
    var tipBg = isDark ? 'rgba(7, 13, 35, 0.94)' : 'rgba(12, 18, 40, 0.92)';
    var tipBorder = isDark ? 'rgba(96, 165, 250, 0.35)' : 'rgba(148, 163, 224, 0.25)';

    Chart.defaults.color = textColor;
    if (Chart.defaults.plugins && Chart.defaults.plugins.tooltip) {
      Chart.defaults.plugins.tooltip.backgroundColor = tipBg;
      Chart.defaults.plugins.tooltip.borderColor = tipBorder;
      Chart.defaults.plugins.tooltip.borderWidth = 1;
      Chart.defaults.plugins.tooltip.titleColor = '#f8fafc';
      Chart.defaults.plugins.tooltip.bodyColor = '#e2e8f0';
      Chart.defaults.plugins.tooltip.cornerRadius = 12;
      Chart.defaults.plugins.tooltip.padding = 12;
    }

    if (!Chart.instances) return;
    var instances = Object.values(Chart.instances);
    for (var chart of instances) {
      if (!chart || !chart.options) continue;
      if (chart.canvas && chart.canvas.dataset && chart.canvas.dataset.onDarkSurface === '1') {
        continue;
      }
      if (chart.options.scales) {
        var scaleKeys = Object.keys(chart.options.scales);
        for (var sk of scaleKeys) {
          var axis = chart.options.scales[sk];
          if (axis && axis.grid) axis.grid.color = gridColor;
          if (axis && axis.ticks) axis.ticks.color = textColor;
        }
      }
      if (chart.options.plugins && chart.options.plugins.legend && chart.options.plugins.legend.labels) {
        chart.options.plugins.legend.labels.color = textColor;
      }
      if (typeof chart.update === 'function') {
        chart.update('none');
      }
    }
  }

  function syncPublicThemeButtons() {
    var isDark = document.documentElement.dataset.theme === 'dark';
    var btns = document.querySelectorAll('[data-public-theme-toggle]');
    for (var btn of btns) {
      btn.setAttribute('aria-pressed', isDark ? 'true' : 'false');
      var sun = btn.querySelector('.icon-sun');
      var moon = btn.querySelector('.icon-moon');
      var label = btn.querySelector('.theme-toggle-text');
      if (sun) sun.style.display = isDark ? 'inline-flex' : 'none';
      if (moon) moon.style.display = isDark ? 'none' : 'inline-flex';
      if (label) label.textContent = isDark ? 'Light' : 'Midnight';
    }
  }

  function togglePublicTheme() {
    var root = document.documentElement;
    var nextTheme = root.dataset.theme === 'dark' ? 'light' : 'dark';
    triggerThemeFlash(nextTheme);
    root.dataset.theme = nextTheme;
    try {
      localStorage.setItem('finaxis_public_theme', nextTheme);
    } catch (e) {}
    syncPublicThemeButtons();
    syncChartColorsForTheme(nextTheme === 'dark');
  }

  function initAuthenticatedThemeToggle() {
    var forms = document.querySelectorAll('.theme-toggle-form');
    for (var form of forms) {
      form.addEventListener('submit', function(e) {
        if (form.dataset.themeReady === '1') return;
        e.preventDefault();
        var root = document.documentElement;
        var nextTheme = root.dataset.theme === 'dark' ? 'light' : 'dark';
        triggerThemeFlash(nextTheme);
        root.dataset.theme = nextTheme;
        syncChartColorsForTheme(nextTheme === 'dark');
        form.dataset.themeReady = '1';
        setTimeout(function() {
          form.submit();
        }, prefersReducedMotion() ? 0 : 160);
      });
    }
  }

  function initBrandPreloader() {
    var loader = document.getElementById('finaxis-preloader');
    if (!loader) return;
    var shouldShow = document.body.classList.contains('auth-body') || document.body.classList.contains('landing-body');
    if (!shouldShow || prefersReducedMotion()) {
      loader.remove();
      return;
    }
    var seenKey = 'finaxis_preloader_' + globalThis.location.pathname;
    var alreadySeen = false;
    try {
      alreadySeen = sessionStorage.getItem(seenKey) === '1';
      sessionStorage.setItem(seenKey, '1');
    } catch (e) {}
    if (alreadySeen) {
      loader.remove();
      return;
    }
    loader.classList.add('active');
    setTimeout(function() {
      loader.classList.add('fade-out');
      setTimeout(function() {
        loader.remove();
      }, 320);
    }, 360);
  }

  function initWelcomeReveal() {
    var overlay = document.getElementById('welcome-reveal-overlay');
    if (!overlay) return;
    if (prefersReducedMotion()) {
      overlay.remove();
      return;
    }
    var ref = document.referrer || '';
    var cameFromAuth = ref.indexOf('/login') !== -1 || ref.indexOf('/register') !== -1;
    var shown = false;
    try {
      shown = sessionStorage.getItem('finaxis_welcome_shown') === '1';
    } catch (e) {}
    if (!cameFromAuth || shown) {
      overlay.remove();
      return;
    }
    try {
      sessionStorage.setItem('finaxis_welcome_shown', '1');
    } catch (e) {}
    overlay.classList.add('active');
    function dismissWelcome() {
      overlay.classList.add('fade-out');
      setTimeout(function() { overlay.remove(); }, 300);
    }
    overlay.addEventListener('click', dismissWelcome);
    setTimeout(dismissWelcome, 680);
  }

  function initScrollReveal() {
    var targets = document.querySelectorAll(
      '.kpi-card, .chart-card, .hero-sapphire-card, .finaxis-scores-strip, .insights-widget-card, ' +
      '.recent-transactions-card, .health-card, .budget-compare-card, .budget-card, .account-card, ' +
      '.easy-report-card, .landing-bento-card, .landing-step-card, .goal-card'
    );
    if (!targets.length) return;
    if (prefersReducedMotion() || typeof IntersectionObserver === 'undefined') return;

    var observer = new IntersectionObserver(function(entries) {
      for (var entry of entries) {
        if (entry.isIntersecting) {
          entry.target.classList.add('fx-revealed');
          observer.unobserve(entry.target);
        }
      }
    }, { threshold: 0.06, rootMargin: '0px 0px -24px 0px' });

    var idx = 0;
    for (var el of targets) {
      var rect = el.getBoundingClientRect();
      if (rect.top < globalThis.innerHeight * 0.92) {
        el.style.setProperty('--fx-delay', Math.min(idx * 38, 220) + 'ms');
        el.classList.add('fx-reveal-ready', 'fx-revealed');
      } else {
        el.style.setProperty('--fx-delay', Math.min((idx % 4) * 45, 180) + 'ms');
        el.classList.add('fx-reveal-ready');
        observer.observe(el);
      }
      idx += 1;
    }
  }

  function togglePw(fieldId, btn) {
    var input = document.getElementById(fieldId);
    if (!input) return;
    if (input.type === 'password') {
      input.type = 'text';
      if (btn) btn.classList.add('pw-visible');
    } else {
      input.type = 'password';
      if (btn) btn.classList.remove('pw-visible');
    }
  }

  function fillDemoLogin(email, password, role) {
    var emailEl = document.getElementById('email');
    var pwEl = document.getElementById('password');
    if (emailEl) emailEl.value = email || '';
    if (pwEl) pwEl.value = password || '';
    var radios = document.querySelectorAll('input[name="role"]');
    for (var r of radios) {
      r.checked = r.value === role;
    }
    if (emailEl) emailEl.focus();
  }

  document.addEventListener('keydown', function(e) {
    if ((e.ctrlKey || e.metaKey) && e.key && e.key.toLowerCase() === 'b' && !isFormInputFocused()) {
      if (document.getElementById('app-sidebar')) {
        e.preventDefault();
        toggleSidebarCollapse();
      }
    }
    if (e.key === 'Escape') {
      var menu = document.getElementById('profile-dropdown-menu');
      if (menu) menu.classList.remove('active');
    }
  });

  document.addEventListener('click', function(e) {
    var wrap = document.querySelector('.profile-menu-wrap');
    if (wrap && !wrap.contains(e.target)) {
      var menu = document.getElementById('profile-dropdown-menu');
      if (menu) menu.classList.remove('active');
    }
  });

  document.addEventListener('DOMContentLoaded', function() {
    syncSidebarToggleAria();
    initSidebarTooltips();
    syncPublicThemeButtons();
    initAuthenticatedThemeToggle();
    initBrandPreloader();
    initWelcomeReveal();
    initScrollReveal();
    setTimeout(function() {
      syncChartColorsForTheme(document.documentElement.dataset.theme === 'dark');
    }, 60);
  });

  globalThis.toggleSidebarCollapse = toggleSidebarCollapse;
  globalThis.toggleProfileDropdown = toggleProfileDropdown;
  globalThis.openSignoutModal = openSignoutModal;
  globalThis.togglePublicTheme = togglePublicTheme;
  globalThis.togglePw = togglePw;
  globalThis.fillDemoLogin = fillDemoLogin;
  globalThis.syncFinAxisChartThemes = syncChartColorsForTheme;
})();
