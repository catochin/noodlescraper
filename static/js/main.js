(() => {
  'use strict';

  const prefersReducedMotion = () =>
    window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;

  const isMobileDrawerViewport = () => window.innerWidth <= 960;

  const isControlDisabled = (el) =>
    !(el instanceof HTMLElement) ||
    el.hasAttribute('disabled') ||
    el.getAttribute('aria-disabled') === 'true';

  function initToastRegion() {
    let region = document.getElementById('toast-region');
    if (!region) {
      region = document.createElement('div');
      region.id = 'toast-region';
      region.className = 'toast-region';
      region.setAttribute('aria-live', 'polite');
      region.setAttribute('aria-atomic', 'false');
      document.body.appendChild(region);
    }

    function dismissToast(toastEl) {
      if (!toastEl || !toastEl.parentNode) return;
      if (prefersReducedMotion()) {
        toastEl.remove();
        return;
      }
      toastEl.classList.add('is-leaving');
      window.setTimeout(() => {
        if (toastEl.parentNode) toastEl.remove();
      }, 160);
    }

    return function showToast(options) {
      const {
        title = '',
        message = '',
        variant = 'info',
        duration = 5000,
        actionLabel = '',
        onAction = null,
      } = options || {};

      const toast = document.createElement('div');
      toast.className = `toast toast-${variant}`;
      toast.setAttribute('role', variant === 'error' ? 'alert' : 'status');

      const body = document.createElement('div');
      body.className = 'toast-body';

      if (title) {
        const titleEl = document.createElement('div');
        titleEl.className = 'toast-title';
        titleEl.textContent = title;
        body.appendChild(titleEl);
      }

      if (message) {
        const msgEl = document.createElement('div');
        msgEl.className = 'toast-msg';
        msgEl.textContent = message;
        body.appendChild(msgEl);
      }

      toast.appendChild(body);

      const actions = document.createElement('div');
      actions.className = 'toast-actions';

      if (actionLabel && typeof onAction === 'function') {
        const actionBtn = document.createElement('button');
        actionBtn.type = 'button';
        actionBtn.className = 'toast-btn';
        actionBtn.textContent = actionLabel;
        actionBtn.addEventListener('click', () => {
          dismissToast(toast);
          onAction();
        });
        actions.appendChild(actionBtn);
      }

      const closeBtn = document.createElement('button');
      closeBtn.type = 'button';
      closeBtn.className = 'toast-dismiss';
      closeBtn.setAttribute('aria-label', 'Dismiss notification');
      closeBtn.textContent = '\u00d7';
      closeBtn.addEventListener('click', () => dismissToast(toast));
      actions.appendChild(closeBtn);

      toast.appendChild(actions);
      region.appendChild(toast);

      const isPersistent = variant === 'error' || Boolean(actionLabel && typeof onAction === 'function');
      if (!isPersistent && duration > 0) {
        window.setTimeout(() => dismissToast(toast), duration);
      }

      return toast;
    };
  }

  function initDrawer() {
    const menuBtn = document.getElementById('menu-toggle');
    const sidebar = document.getElementById('sidebar');
    const backdrop = document.getElementById('sidebar-backdrop');
    const mainEl = document.getElementById('main-content');
    const footerEl = document.querySelector('footer');

    if (!menuBtn || !sidebar || !backdrop) return;

    const syncInert = (open) => {
      const mobile = isMobileDrawerViewport();
      sidebar.inert = mobile && !open;
      if (mainEl) mainEl.inert = mobile && open;
      if (footerEl) footerEl.inert = mobile && open;
    };

    const setOpen = (open, restoreFocus = false) => {
      const mobile = isMobileDrawerViewport();
      const nextOpen = mobile ? Boolean(open) : false;

      sidebar.classList.toggle('open', nextOpen);
      backdrop.classList.toggle('open', nextOpen);
      menuBtn.setAttribute('aria-expanded', nextOpen ? 'true' : 'false');
      syncInert(nextOpen);

      if (nextOpen) {
        const firstFocusable = sidebar.querySelector('a, button, [tabindex]:not([tabindex="-1"])');
        if (firstFocusable instanceof HTMLElement) {
          firstFocusable.focus();
        }
      } else if (restoreFocus) {
        menuBtn.focus();
      }
    };

    // Ensure closed mobile sidebar is inert on initial load
    syncInert(false);

    menuBtn.addEventListener('click', () => {
      const currentlyOpen = sidebar.classList.contains('open');
      setOpen(!currentlyOpen, currentlyOpen);
    });

    backdrop.addEventListener('click', () => setOpen(false, true));

    document.addEventListener('keydown', (event) => {
      if (event.key === 'Escape' && sidebar.classList.contains('open')) {
        event.preventDefault();
        setOpen(false, true);
      }
    });

    window.addEventListener('resize', () => {
      const isOpen = sidebar.classList.contains('open');
      if (!isMobileDrawerViewport() && isOpen) {
        setOpen(false, false);
      } else {
        syncInert(isOpen);
      }
    });
  }

  function initSourceSync() {
    const heroRadios = document.querySelectorAll('.hero input[name="source"]');
    const topSelect = document.getElementById('top-source-select');

    if (!heroRadios.length || !topSelect) return;

    heroRadios.forEach((radio) => {
      radio.addEventListener('change', () => {
        if (radio.checked) {
          topSelect.value = radio.value;
        }
      });
    });

    topSelect.addEventListener('change', () => {
      const targetVal = topSelect.value;
      heroRadios.forEach((radio) => {
        radio.checked = radio.value === targetVal;
      });
    });
  }

  function isSafeMediaUrl(rawUrl) {
    try {
      const parsed = new URL(rawUrl, window.location.origin);
      return parsed.protocol === 'http:' || parsed.protocol === 'https:';
    } catch {
      return false;
    }
  }

  function initPlayerControls(showToast) {
    const videoEl =
      document.getElementById('video-player') || document.getElementById('html5-player');
    if (!videoEl) return;

    document.querySelectorAll('.timecode-btn[data-time]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const sec = Number.parseFloat(btn.dataset.time || '0');
        if (Number.isNaN(sec) || sec < 0) return;
        videoEl.currentTime = sec;
        videoEl.play().catch(() => {});
        videoEl.scrollIntoView({
          behavior: prefersReducedMotion() ? 'auto' : 'smooth',
          block: 'center',
        });
      });
    });

    const qualityBtns = Array.from(document.querySelectorAll('.quality-switch[data-src]'));
    let qualityAbort = null;

    qualityBtns.forEach((btn) => {
      btn.addEventListener('click', () => {
        const nextSrc = btn.dataset.src || '';
        if (!nextSrc || !isSafeMediaUrl(nextSrc)) {
          showToast({
            title: 'Invalid stream URL',
            message: 'The selected video quality link is not supported.',
            variant: 'error',
          });
          return;
        }

        if (qualityAbort) {
          qualityAbort.abort();
        }
        qualityAbort = new AbortController();

        const prevTime = videoEl.currentTime || 0;
        const wasPaused = videoEl.paused;

        videoEl.src = nextSrc;
        videoEl.load();

        videoEl.addEventListener(
          'loadedmetadata',
          () => {
            if (prevTime > 0 && Number.isFinite(videoEl.duration)) {
              videoEl.currentTime = Math.min(prevTime, Math.max(0, videoEl.duration - 0.5));
            }
            if (!wasPaused) {
              videoEl.play().catch(() => {});
            }
          },
          { once: true, signal: qualityAbort.signal }
        );

        qualityBtns.forEach((b) => {
          const isSelected = b === btn;
          b.classList.toggle('active', isSelected);
          b.setAttribute('aria-pressed', isSelected ? 'true' : 'false');
        });
      });
    });

    videoEl.addEventListener('error', () => {
      showToast({
        title: 'Playback error',
        message: 'The video stream could not be loaded. Try another quality or switch mirrors.',
        variant: 'error',
      });
    });
  }

  function startButtonLoading(btn, loadingText) {
    const labelEl = btn.querySelector('[data-btn-label]');
    const originalText = labelEl ? labelEl.textContent : null;

    btn.setAttribute('aria-disabled', 'true');
    btn.setAttribute('aria-busy', 'true');

    if (labelEl && loadingText) {
      labelEl.textContent = loadingText;
    }

    const spinnerTimer = window.setTimeout(() => {
      if (btn.getAttribute('aria-busy') === 'true') {
        btn.classList.add('is-loading');
      }
    }, 300);

    return () => {
      window.clearTimeout(spinnerTimer);
      btn.classList.remove('is-loading');
      btn.removeAttribute('aria-disabled');
      btn.removeAttribute('aria-busy');
      if (labelEl && originalText !== null) {
        labelEl.textContent = originalText;
      }
    };
  }

  function setRovingTabindex(radiogroup, activeEl) {
    const radios = Array.from(radiogroup.querySelectorAll('[role="radio"]'));
    radios.forEach((el) => {
      el.setAttribute('tabindex', el === activeEl ? '0' : '-1');
    });
  }

  function updatePopoverGroupState(source, snapshot) {
    const group = document.querySelector(`[data-mirror-group="${CSS.escape(source)}"]`);
    if (!group || !snapshot) return;

    const isAuto = snapshot.selection_mode === 'auto';
    const activeUrl = snapshot.active_url || snapshot.best_origin || '';
    const selectedUrl = snapshot.selected_url || '';

    if (typeof snapshot.alive_count === 'number' && typeof snapshot.total_count === 'number') {
      group.dataset.mirrorAlive = String(snapshot.alive_count);
      group.dataset.mirrorTotal = String(snapshot.total_count);
      const groupMeta = group.querySelector('.mirror-group-meta');
      if (groupMeta) {
        groupMeta.textContent = `${snapshot.alive_count}/${snapshot.total_count} alive`;
      }
    }

    const radiogroup = group.querySelector('[role="radiogroup"]');
    const autoBtn = group.querySelector('[data-auto-source]');
    let focusTarget = null;

    if (autoBtn) {
      autoBtn.classList.toggle('is-active', isAuto);
      autoBtn.setAttribute('aria-checked', isAuto ? 'true' : 'false');
      if (isAuto) focusTarget = autoBtn;
      const meta = autoBtn.querySelector('.mirror-option-meta');
      if (meta) {
        meta.textContent = '';
        if (isAuto) {
          const badge = document.createElement('span');
          badge.className = 'mirror-badge auto';
          badge.textContent = 'Active';
          meta.appendChild(badge);
        }
      }
    }

    group.querySelectorAll('[data-select-url]').forEach((opt) => {
      const url = opt.getAttribute('data-select-url') || '';
      const isPinned = !isAuto && url === selectedUrl;
      const isActive = url === activeUrl;
      const isDead = opt.classList.contains('is-dead') || isControlDisabled(opt);

      opt.classList.toggle('is-active', isActive && !isDead);
      opt.classList.toggle('is-pinned', isPinned);
      opt.setAttribute('aria-checked', isPinned ? 'true' : 'false');
      if (isPinned && !isDead) focusTarget = opt;

      const meta = opt.querySelector('.mirror-option-meta');
      if (meta) {
        const latencyEl = meta.querySelector('.mirror-option-latency');
        const latencyText = latencyEl ? latencyEl.textContent : '';
        const deadBadgeEl = meta.querySelector('.mirror-badge.offline');
        const deadReason = deadBadgeEl ? deadBadgeEl.textContent : 'Unavailable';
        meta.textContent = '';

        if (latencyText) {
          const latSpan = document.createElement('span');
          latSpan.className = 'mirror-option-latency';
          latSpan.textContent = latencyText;
          meta.appendChild(latSpan);
        }

        if (isPinned) {
          const badge = document.createElement('span');
          badge.className = 'mirror-badge pinned';
          badge.textContent = 'Pinned';
          meta.appendChild(badge);
        } else if (isActive && !isDead) {
          const badge = document.createElement('span');
          badge.className = 'mirror-badge online';
          badge.textContent = 'Active';
          meta.appendChild(badge);
        } else if (isDead) {
          const badge = document.createElement('span');
          badge.className = 'mirror-badge offline';
          badge.textContent = deadReason || 'Unavailable';
          meta.appendChild(badge);
        }
      }
    });

    if (radiogroup) {
      setRovingTabindex(radiogroup, focusTarget || autoBtn);
    }

    const summaryEl = document.querySelector('[data-mirror-summary]');
    if (summaryEl) {
      let totalAlive = 0;
      let totalMirrors = 0;
      document.querySelectorAll('[data-mirror-group]').forEach((g) => {
        totalAlive += Number.parseInt(g.dataset.mirrorAlive || '0', 10) || 0;
        totalMirrors += Number.parseInt(g.dataset.mirrorTotal || '0', 10) || 0;
      });
      if (totalMirrors > 0) {
        summaryEl.textContent = `Mirrors (${totalAlive}/${totalMirrors})`;
      }
    }
  }

  async function extractErrorMessage(res, fallback) {
    try {
      const data = await res.json();
      if (data && typeof data.detail === 'string' && data.detail.trim()) {
        return data.detail.trim();
      }
      if (data && typeof data.error === 'string' && data.error.trim()) {
        return data.error.trim();
      }
    } catch {
      // Ignore non-JSON bodies
    }
    return fallback;
  }

  function initMirrorControls(showToast) {
    const triggerBtn = document.getElementById('mirror-switcher-btn');
    const popover = document.getElementById('mirror-switcher-popover');
    const popoverBackdrop = document.getElementById('mirror-popover-backdrop');
    const closeBtn = document.getElementById('mirror-popover-close');

    const closePopover = (restoreFocus = false) => {
      if (!popover || !triggerBtn || popover.hidden) return;
      popover.classList.remove('open');
      if (popoverBackdrop) popoverBackdrop.classList.remove('open');
      popover.hidden = true;
      triggerBtn.setAttribute('aria-expanded', 'false');
      if (restoreFocus) {
        triggerBtn.focus();
      }
    };

    const openPopover = () => {
      if (!popover || !triggerBtn) return;
      popover.hidden = false;
      triggerBtn.setAttribute('aria-expanded', 'true');
      window.requestAnimationFrame(() => {
        popover.classList.add('open');
        if (popoverBackdrop) popoverBackdrop.classList.add('open');
      });
      const firstFocusable = popover.querySelector(
        '.mirror-option[tabindex="0"]:not([aria-disabled="true"]), #mirror-popover-close'
      );
      if (firstFocusable instanceof HTMLElement) {
        firstFocusable.focus();
      }
    };

    if (triggerBtn && popover) {
      triggerBtn.addEventListener('click', () => {
        if (popover.hidden) {
          openPopover();
        } else {
          closePopover(true);
        }
      });

      if (closeBtn) {
        closeBtn.addEventListener('click', () => closePopover(true));
      }

      if (popoverBackdrop) {
        popoverBackdrop.addEventListener('click', () => closePopover(true));
      }

      // WAI-ARIA radiogroup roving tabindex keyboard navigation
      popover.addEventListener('keydown', (event) => {
        const key = event.key;
        if (!['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(key)) return;

        const target = event.target;
        if (!(target instanceof HTMLElement)) return;
        const radiogroup = target.closest('[role="radiogroup"]');
        if (!radiogroup) return;

        const enabledRadios = Array.from(radiogroup.querySelectorAll('[role="radio"]')).filter(
          (el) => !isControlDisabled(el)
        );
        if (!enabledRadios.length) return;

        event.preventDefault();
        const currentIndex = enabledRadios.indexOf(target);
        let nextIndex = 0;

        if (key === 'ArrowDown') {
          nextIndex = currentIndex >= 0 ? (currentIndex + 1) % enabledRadios.length : 0;
        } else if (key === 'ArrowUp') {
          nextIndex =
            currentIndex >= 0
              ? (currentIndex - 1 + enabledRadios.length) % enabledRadios.length
              : enabledRadios.length - 1;
        } else if (key === 'Home') {
          nextIndex = 0;
        } else if (key === 'End') {
          nextIndex = enabledRadios.length - 1;
        }

        const nextRadio = enabledRadios[nextIndex];
        setRovingTabindex(radiogroup, nextRadio);
        nextRadio.focus();
      });

      document.addEventListener('keydown', (event) => {
        if (event.key === 'Escape' && !popover.hidden) {
          event.preventDefault();
          closePopover(true);
        }
      });

      document.addEventListener('click', (event) => {
        if (popover.hidden) return;
        const target = event.target;
        if (!(target instanceof Node)) return;
        if (!popover.contains(target) && !triggerBtn.contains(target)) {
          closePopover(false);
        }
      });
    }

    const handleMirrorMutation = async (btn, endpoint, payload, successTitle) => {
      if (btn.getAttribute('aria-busy') === 'true' || isControlDisabled(btn)) return;
      const stopLoading = startButtonLoading(btn, '');

      try {
        const res = await fetch(endpoint, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
        });

        if (!res.ok) {
          const errMsg = await extractErrorMessage(
            res,
            `Mirror update failed (HTTP ${res.status}).`
          );
          showToast({
            title: 'Mirror switch failed',
            message: errMsg,
            variant: 'error',
            actionLabel: 'Retry',
            onAction: () => handleMirrorMutation(btn, endpoint, payload, successTitle),
          });
          return;
        }

        const data = await res.json().catch(() => ({}));
        const snapshot = data.snapshot || data;
        updatePopoverGroupState(payload.source, snapshot);

        const activeDomain =
          snapshot.active_url || snapshot.best_origin || payload.url || 'fastest available mirror';
        const path = window.location.pathname;

        if (path === '/mirrors') {
          showToast({
            title: successTitle,
            message: `Active origin: ${activeDomain}`,
            variant: 'success',
          });
          window.location.reload();
          return;
        }

        closePopover(false);

        if (path.startsWith('/video/')) {
          showToast({
            title: successTitle,
            message: `Now using ${activeDomain}. Current playback will continue uninterrupted.`,
            variant: 'success',
          });
        } else if (path === '/browse' || path === '/search') {
          showToast({
            title: successTitle,
            message: `Active origin set to ${activeDomain}.`,
            variant: 'success',
            actionLabel: 'Reload results',
            onAction: () => window.location.reload(),
          });
        } else {
          showToast({
            title: successTitle,
            message: `Active origin set to ${activeDomain}.`,
            variant: 'success',
          });
        }
      } catch {
        showToast({
          title: 'Network error',
          message: 'Could not reach the mirror API. Check your connection and try again.',
          variant: 'error',
          actionLabel: 'Retry',
          onAction: () => handleMirrorMutation(btn, endpoint, payload, successTitle),
        });
      } finally {
        stopLoading();
      }
    };

    const runRefresh = async (btn) => {
      if (btn.getAttribute('aria-busy') === 'true' || isControlDisabled(btn)) return;
      const stopLoading = startButtonLoading(btn, 'Scanning\u2026');

      try {
        const res = await fetch('/api/mirrors/refresh', { method: 'POST' });
        if (!res.ok) {
          const errMsg = await extractErrorMessage(
            res,
            `Mirror scan failed (HTTP ${res.status}).`
          );
          stopLoading();
          showToast({
            title: 'Mirror scan failed',
            message: errMsg,
            variant: 'error',
            actionLabel: 'Retry',
            onAction: () => runRefresh(btn),
          });
          return;
        }
        window.location.reload();
      } catch {
        stopLoading();
        showToast({
          title: 'Mirror scan failed',
          message: 'Network error while scanning mirrors.',
          variant: 'error',
          actionLabel: 'Retry',
          onAction: () => runRefresh(btn),
        });
      }
    };

    document.addEventListener('click', (event) => {
      const target = event.target;
      if (!(target instanceof Element)) return;

      const selectBtn = target.closest('[data-select-source][data-select-url]');
      if (selectBtn instanceof HTMLElement) {
        if (isControlDisabled(selectBtn)) return;
        const source = selectBtn.getAttribute('data-select-source');
        const url = selectBtn.getAttribute('data-select-url');
        if (source && url) {
          handleMirrorMutation(selectBtn, '/api/mirrors/select', { source, url }, 'Mirror pinned');
        }
        return;
      }

      const autoBtn = target.closest('[data-auto-source]');
      if (autoBtn instanceof HTMLElement) {
        if (isControlDisabled(autoBtn)) return;
        const source = autoBtn.getAttribute('data-auto-source');
        if (source) {
          handleMirrorMutation(autoBtn, '/api/mirrors/auto', { source }, 'Switched to Auto');
        }
        return;
      }

      const refreshBtn = target.closest('#refresh-mirrors-btn, [data-refresh-mirrors]');
      if (refreshBtn instanceof HTMLElement && !isControlDisabled(refreshBtn)) {
        runRefresh(refreshBtn);
      }
    });
  }

  function initSearchShortcut() {
    const kbd = document.getElementById('search-shortcut-kbd');
    const isApple = /Mac|iPhone|iPad|iPod/i.test(navigator.platform || navigator.userAgent || '');
    if (kbd && isApple) {
      kbd.textContent = '\u2318 K';
    }

    document.addEventListener('keydown', (event) => {
      const isShortcut = (event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k';
      if (!isShortcut) return;
      event.preventDefault();
      const input =
        document.getElementById('top-search-input') ||
        document.getElementById('hero-search-input');
      if (input instanceof HTMLInputElement) {
        input.focus();
        input.select();
      }
    });
  }

  document.addEventListener('DOMContentLoaded', () => {
    if (window.lucide && typeof window.lucide.createIcons === 'function') {
      window.lucide.createIcons();
    }

    const showToast = initToastRegion();
    initDrawer();
    initSourceSync();
    initPlayerControls(showToast);
    initMirrorControls(showToast);
    initSearchShortcut();
  });
})();
