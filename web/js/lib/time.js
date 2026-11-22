// Time formatting helpers. All inputs are ISO-8601 strings (or anything Date can parse).

function toDate(v) {
  if (!v) return null;
  const d = v instanceof Date ? v : new Date(v);
  return isNaN(d.getTime()) ? null : d;
}

const pad = (n) => String(n).padStart(2, '0');
const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

/** "just now", "4m", "3h", "Yesterday", "Nov 3", "Nov 3, 2025" */
export function relTime(v, now = Date.now()) {
  const d = toDate(v);
  if (!d) return '';
  const diff = Math.round((now - d.getTime()) / 1000);
  if (diff < 45) return 'now'; // includes small negative values from clock skew
  if (diff < 3600) return Math.max(1, Math.round(diff / 60)) + 'm';
  if (diff < 86400) return Math.round(diff / 3600) + 'h';
  const today = new Date(now);
  const startToday = new Date(today.getFullYear(), today.getMonth(), today.getDate()).getTime();
  if (d.getTime() >= startToday - 86400000) return 'Yesterday';
  if (diff < 7 * 86400) return Math.round(diff / 86400) + 'd';
  if (d.getFullYear() === today.getFullYear()) return `${MONTHS[d.getMonth()]} ${d.getDate()}`;
  return `${MONTHS[d.getMonth()]} ${d.getDate()}, ${d.getFullYear()}`;
}

/** Same as relTime but reads as a sentence fragment: "4m ago". */
export function ago(v, now = Date.now()) {
  const r = relTime(v, now);
  if (!r) return '';
  if (r === 'now') return 'just now';
  return /^\d+[mhd]$/.test(r) ? r + ' ago' : r;
}

/** Future-facing: "in 5m", "in 3h", "in 2d". */
export function inTime(v, now = Date.now()) {
  const d = toDate(v);
  if (!d) return '';
  const diff = Math.round((d.getTime() - now) / 1000);
  if (diff <= 0) return 'due now';
  if (diff < 60) return 'in under a minute';
  if (diff < 3600) return `in ${Math.round(diff / 60)}m`;
  if (diff < 86400) return `in ${Math.round(diff / 3600)}h`;
  return `in ${Math.round(diff / 86400)}d`;
}

/** "14:02" */
export function clock(v) {
  const d = toDate(v);
  return d ? `${pad(d.getHours())}:${pad(d.getMinutes())}` : '';
}

/** "14:02:07" */
export function clockSec(v) {
  const d = toDate(v);
  return d ? `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}` : '';
}

/** "Nov 15, 2026, 14:02" — used for tooltips and detail views. */
export function fullTime(v) {
  const d = toDate(v);
  if (!d) return '';
  return `${MONTHS[d.getMonth()]} ${d.getDate()}, ${d.getFullYear()}, ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

/** "Today", "Yesterday", "Monday, Nov 3" — conversation day separators. */
export function dayLabel(v, now = Date.now()) {
  const d = toDate(v);
  if (!d) return '';
  const t = new Date(now);
  const start = new Date(t.getFullYear(), t.getMonth(), t.getDate()).getTime();
  if (d.getTime() >= start) return 'Today';
  if (d.getTime() >= start - 86400000) return 'Yesterday';
  const DAYS = ['Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday'];
  const base = `${DAYS[d.getDay()]}, ${MONTHS[d.getMonth()]} ${d.getDate()}`;
  return d.getFullYear() === t.getFullYear() ? base : `${base}, ${d.getFullYear()}`;
}

export function dayKey(v) {
  const d = toDate(v);
  return d ? `${d.getFullYear()}-${d.getMonth()}-${d.getDate()}` : '';
}

/** Seconds → "45s", "12m", "3h 20m", "2d 4h". */
export function duration(seconds) {
  if (seconds == null || isNaN(seconds)) return '';
  let s = Math.max(0, Math.round(seconds));
  if (s < 60) return s + 's';
  const m = Math.floor(s / 60);
  if (m < 60) return m + 'm';
  const hh = Math.floor(m / 60);
  if (hh < 24) return (m % 60) ? `${hh}h ${m % 60}m` : `${hh}h`;
  const d = Math.floor(hh / 24);
  return (hh % 24) ? `${d}d ${hh % 24}h` : `${d}d`;
}

/** Elapsed between two ISO stamps (end defaults to now). */
export function elapsed(start, end, now = Date.now()) {
  const a = toDate(start);
  if (!a) return '';
  const b = toDate(end);
  return duration(((b ? b.getTime() : now) - a.getTime()) / 1000);
}
