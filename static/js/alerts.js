(function () {
  const EXIT_FALLBACK_MS = 320;
  const controllers = new WeakMap();

  function removeAlertNode(alert) {
    const container = alert.closest('[data-messages-container]');
    alert.remove();
    if (container && !container.querySelector('.alert')) {
      container.remove();
    }
  }

  function dismissAlert(alert) {
    if (!alert || alert.dataset.alertDismissed === '1') return;
    alert.dataset.alertDismissed = '1';

    const ctrl = controllers.get(alert);
    if (ctrl) {
      ctrl.cancel();
    }

    const prefersReducedMotion =
      window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    if (prefersReducedMotion) {
      removeAlertNode(alert);
      return;
    }

    alert.classList.add('is-dismissing');
    let removed = false;
    const finish = function () {
      if (removed) return;
      removed = true;
      removeAlertNode(alert);
    };

    alert.addEventListener('transitionend', finish, { once: true });
    window.setTimeout(finish, EXIT_FALLBACK_MS);
  }

  function attachAutoDismiss(alert) {
    if (!alert || alert.dataset.alertInit === '1') return;
    alert.dataset.alertInit = '1';

    const raw = alert.getAttribute('data-auto-dismiss');
    const duration = parseInt(raw, 10);
    if (!duration || duration <= 0) return;

    let remaining = duration;
    let startedAt = 0;
    let timerId = null;

    alert.style.setProperty('--alert-duration', duration + 'ms');
    alert.classList.add('has-auto-dismiss');

    const isHeld = function () {
      return alert.matches(':hover') || alert.contains(document.activeElement);
    };

    const startTimer = function () {
      if (alert.dataset.alertDismissed === '1' || timerId !== null) return;
      if (remaining <= 0) {
        dismissAlert(alert);
        return;
      }
      startedAt = Date.now();
      alert.classList.remove('is-paused');
      timerId = window.setTimeout(function () {
        timerId = null;
        dismissAlert(alert);
      }, remaining);
    };

    const pauseTimer = function () {
      if (timerId === null) return;
      window.clearTimeout(timerId);
      timerId = null;
      remaining = Math.max(0, remaining - (Date.now() - startedAt));
      alert.classList.add('is-paused');
    };

    const resumeTimer = function () {
      if (isHeld()) return;
      startTimer();
    };

    controllers.set(alert, {
      cancel: function () {
        if (timerId !== null) {
          window.clearTimeout(timerId);
          timerId = null;
        }
      },
    });

    alert.addEventListener('mouseenter', pauseTimer);
    alert.addEventListener('mouseleave', resumeTimer);
    alert.addEventListener('focusin', pauseTimer);
    alert.addEventListener('focusout', function () {
      // Wait one microtask so document.activeElement updates to the newly focused element
      window.setTimeout(resumeTimer, 0);
    });

    startTimer();
  }

  function initAlerts() {
    document.querySelectorAll('.alert[data-auto-dismiss]').forEach(attachAutoDismiss);
  }

  document.addEventListener('click', function (event) {
    const closeBtn = event.target.closest('[data-dismiss="alert"]');
    if (!closeBtn) return;
    const alert = closeBtn.closest('.alert');
    if (alert) {
      dismissAlert(alert);
    }
  });

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', initAlerts);
  } else {
    initAlerts();
  }
})();
