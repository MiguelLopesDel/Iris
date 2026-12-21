/* ── When the user stopped typing ───────────────────────────────────────────
   A search goes out once the user pauses, not at every key. How long a pause
   is depends on the person: the wait follows this user's own rhythm in the
   search box, learned from the gaps between their keys the way TCP learns a
   round trip (RFC 6298): a smoothed mean plus four times the smoothed
   deviation, so a gap that long is rarely one inside a word. */

// Until the rhythm is known (fewer than MIN_SAMPLES gaps seen): the fixed
// delay the box used before it learned.
export const FALLBACK_WAIT_MS = 350;
// Product tolerances, not tuning: under MIN the search would go out in the
// middle of a word for anyone; over MAX the box feels like it ignored the user.
// A gap longer than MAX_WAIT_MS is a pause, not part of the rhythm.
export const MIN_WAIT_MS = 150;
export const MAX_WAIT_MS = 1000;
export const MIN_SAMPLES = 3;
// RFC 6298's gains for the mean and the deviation.
const MEAN_GAIN = 1 / 8;
const DEVIATION_GAIN = 1 / 4;
const DEVIATIONS = 4;

const clamp = (value, low, high) => Math.min(high, Math.max(low, value));

/** The typing rhythm of one person: feed it the time of each key, ask how long to wait. */
export class TypingRhythm {
  constructor(saved = null) {
    this.mean = Number(saved?.mean) || 0;
    this.deviation = Number(saved?.deviation) || 0;
    this.samples = Number(saved?.samples) || 0;
    this.last = null;
  }

  /** A key at ``at`` milliseconds (any monotonic clock). */
  keystroke(at) {
    const gap = this.last === null ? null : at - this.last;
    this.last = at;
    if (gap === null || gap <= 0 || gap > MAX_WAIT_MS) return;
    if (!this.samples) {
      this.mean = gap;
      this.deviation = gap / 2;
    } else {
      this.deviation += DEVIATION_GAIN * (Math.abs(gap - this.mean) - this.deviation);
      this.mean += MEAN_GAIN * (gap - this.mean);
    }
    this.samples += 1;
  }

  /** Milliseconds of quiet that mean the user stopped typing. */
  wait() {
    if (this.samples < MIN_SAMPLES) return FALLBACK_WAIT_MS;
    return Math.round(clamp(this.mean + DEVIATIONS * this.deviation, MIN_WAIT_MS, MAX_WAIT_MS));
  }

  saved() {
    return { mean: this.mean, deviation: this.deviation, samples: this.samples };
  }
}

const STORAGE_KEY = 'iris.typingRhythm';

function load(storage) {
  try { return JSON.parse(storage?.getItem(STORAGE_KEY) || 'null'); } catch { return null; }
}

/**
 * Call ``run(value)`` when the user pauses typing in ``input``, or at once on
 * Enter or on an input event a script raised (a query handed over from
 * elsewhere). The rhythm learned is kept for the next visit.
 */
export function onTypingPause(input, run, {
  now = () => performance.now(),
  setTimer = (fn, ms) => setTimeout(fn, ms),
  clearTimer = (id) => clearTimeout(id),
  storage = globalThis.localStorage,
} = {}) {
  const rhythm = new TypingRhythm(load(storage));
  let timer = null;
  const fire = () => {
    timer = null;
    try { storage?.setItem(STORAGE_KEY, JSON.stringify(rhythm.saved())); } catch { /* private mode */ }
    run(input.value);
  };
  input.addEventListener('input', (event) => {
    if (timer !== null) clearTimer(timer);
    if (event.isTrusted === false) { fire(); return; }
    rhythm.keystroke(now());
    timer = setTimer(fire, rhythm.wait());
  });
  input.addEventListener('keydown', (event) => {
    if (event.key !== 'Enter' || event.isComposing) return;
    event.preventDefault();
    if (timer !== null) clearTimer(timer);
    fire();
  });
  return rhythm;
}
