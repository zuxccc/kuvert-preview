"""Fixed size-only reporter; mirrored in helpers.ts and hash-locked by tests."""

MEASURER = """(() => {
  'use strict';
  const id = document.querySelector('meta[name="kuvert-measurement"]')?.content;
  const root = document.getElementById('kuvert-mail-content');
  if (!/^[a-f0-9-]{36}$/.test(id || '') || !root || !window.ResizeObserver || window.parent === window) return;
  let queued = false, previous = '', reports = 0, previousWidth = 0, lastReport = 0, stopped = false;
  const observer = new ResizeObserver(schedule);
  function schedule() {
    if (!queued && !stopped) { queued = true; requestAnimationFrame(measure); }
  }
  function measure() {
    queued = false;
    if (stopped) return;
    let height = Math.max(1, Math.min(1000000, Math.ceil(Math.max(root.scrollHeight, root.getBoundingClientRect().height)) + 24));
    const width = Math.max(1, Math.min(100000, Math.ceil(root.scrollWidth) + 24));
    const next = height + ':' + width;
    if (next === previous) return;
    previous = next;
    const now = performance.now();
    if (width !== previousWidth || now - lastReport > 1000) reports = 0;
    previousWidth = width; lastReport = now;
    if (++reports > 128) { height = 1000000; stopped = true; observer.disconnect(); }
    window.parent.postMessage({id, height, width}, '*');
  }
  observer.observe(root);
  root.addEventListener('load', schedule, true);
  schedule();
})();
"""
MEASURER_HASH = 'sha256-MOIri8Ncgo/SWnmRqEIL75IFdI9vBc3lB99nVrPG8Ww='
