'use strict';

// The chart and accessible daily table follow the reference Monthly Report.
const metrics = {
  sleep: {label: 'Sleep', unit: 'hours', color: 'sleep', factor: 1 / 3600, digits: 1, description: 'Asleep · ending this morning'},
  steps: {label: 'Steps', unit: 'steps', color: 'steps', factor: 1, digits: 0, description: 'Daily total · estimates where sources overlap'},
  'resting-heart-rate': {label: 'Resting heart rate', unit: 'bpm', color: 'heart', factor: 1, digits: 0, description: 'Daily mean'},
  'heart-rate-variability': {label: 'Heart rate variability', unit: 'ms', color: 'hrv', factor: 1, digits: 0, description: 'Daily mean · SDNN'},
  'walking-running-distance': {label: 'Walking & running', unit: 'km', color: 'distance', factor: 0.001, digits: 1, description: 'Daily distance · estimates where sources overlap'},
  'heart-rate': {label: 'Heart rate', unit: 'bpm', color: 'heart', factor: 1, digits: 0, description: 'Daily mean'},
  'blood-oxygen': {label: 'Blood oxygen', unit: '%', color: 'oxygen', factor: 100, digits: 0, description: 'Latest reading each day'},
  'mindful-session': {label: 'Mindfulness', unit: 'min', color: 'mindful', factor: 1 / 60, digits: 0, description: 'Recorded session time'},
  workout: {label: 'Workout time', unit: 'min', color: 'workout', factor: 1 / 60, digits: 0, description: 'Recorded duration'},
};
const overviewKeys = ['sleep', 'steps', 'resting-heart-rate', 'heart-rate-variability'];
const $ = id => document.getElementById(id);
const el = (tag, cls, text) => {const node = document.createElement(tag); if (cls) node.className = cls; if (text !== undefined) node.textContent = text; return node;};
const svgNS = 'http://www.w3.org/2000/svg';
function svgElement(tag, attributes = {}, text) {
  const node = document.createElementNS(svgNS, tag);
  for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, value);
  if (text !== undefined) node.textContent = text;
  return node;
}
const num = (value, digits) => (value === null || value === undefined) ? '—' : value.toLocaleString(undefined, {maximumFractionDigits: digits, minimumFractionDigits: digits});
const dateValue = value => new Date(value + 'T12:00:00Z');
const dateLabel = value => dateValue(value).toLocaleDateString(undefined, {month: 'short', day: 'numeric', timeZone: 'UTC'});
const display = (value, meta) => num(value === null || value === undefined ? null : value * meta.factor, meta.digits);
let selected = 30;
let data;
let requestID = 0;

function overviewCard(key) {
  const meta = metrics[key], today = data.series[key][data.today], baseline = data.baseline[key];
  const card = el('article', `metric ${meta.color}`);
  card.append(el('h3', 'metric-label', meta.label));
  const value = el('div', 'value-line');
  value.append(el('strong', 'value', display(today.value, meta)), el('span', 'unit', meta.unit));
  card.append(value);
  let context = today.status === 'recorded' ? '' : today.status === 'no data' ? 'No data today' : today.status;
  if (baseline.value !== null) context += `${context ? ' · ' : ''}${baseline.estimated ? 'Est. ' : ''}${display(baseline.value, meta)} ${meta.unit} ${baseline.current_is_partial ? 'per full day' : '30-day avg'}`;
  else context += `${context ? ' · ' : ''}Baseline: ${baseline.recorded_days}/30 days`;
  card.append(el('div', 'delta', context));
  return card;
}

function dataTable(key, days, points) {
  const meta = metrics[key], recorded = days.filter(day => points[day].value !== null).length;
  const details = el('details', 'chartdetails');
  details.append(el('summary', '', `${recorded} of ${days.length} ${key === 'workout' ? 'days with workouts' : 'days recorded'} · Daily values`));
  const wrap = el('div', 'tablewrap'), table = el('table');
  table.append(el('caption', '', `${meta.label} · ${meta.unit}`));
  const thead = el('thead'), header = el('tr');
  for (const title of ['Date', meta.unit]) {const th = el('th', '', title); th.scope = 'col'; header.append(th);}
  thead.append(header); table.append(thead);
  const body = el('tbody');
  for (const day of days) {
    const row = el('tr'), point = points[day];
    row.append(el('td', '', dateLabel(day)), el('td', '', point.value === null ? point.status : display(point.value, meta) + (point.status === 'estimated' ? ' (estimated)' : '')));
    body.append(row);
  }
  table.append(body); wrap.append(table); details.append(wrap);
  return details;
}

function timeChart(key, days, points) {
  const meta = metrics[key], values = days.map(day => points[day].value === null ? null : points[day].value * meta.factor);
  const known = values.filter(value => value !== null), plot = el('div', 'chart');
  if (!known.length) {plot.append(el('div', 'empty', 'No recorded data in this range')); return plot;}
  const W = 400, H = 145, L = 38, R = 10, T = 12, B = 24, IW = W - L - R, IH = H - T - B;
  const svg = svgElement('svg', {viewBox: `0 0 ${W} ${H}`, role: 'img', 'aria-label': `${meta.label}: ${known.length} recorded days. Exact values in the daily table.`});
  const bar = ['steps', 'sleep', 'walking-running-distance', 'mindful-session', 'workout'].includes(key);
  const min = Math.min(...known), max = Math.max(...known);
  const low = bar ? 0 : Math.max(0, Math.floor(min - (max - min) * .18 - 1));
  const high = bar ? Math.max(1, Math.ceil(max * 1.1)) : Math.max(low + 2, Math.ceil(max + (max - min) * .18 + 1));
  const x = i => L + (i + .5) * IW / days.length, y = v => T + IH - (v - low) / (high - low) * IH;
  for (let i = 0; i <= 3; i++) {
    const value = low + (high - low) * i / 3, yy = y(value);
    svg.append(svgElement('line', {x1: L, x2: W - R, y1: yy, y2: yy, class: 'gridline'}));
    svg.append(svgElement('text', {x: L - 8, y: yy + 3, 'text-anchor': 'end', class: 'axis'}, value >= 1000 ? `${num(value / 1000, 1)}k` : num(value, key === 'sleep' ? 1 : 0)));
  }
  if (bar) {
    values.forEach((value, i) => {
      if (value === null) return;
      const mark = svgElement('rect', {x: x(i) - IW / days.length * .34, y: y(value), width: Math.max(1, IW / days.length * .68), height: Math.max(.8, T + IH - y(value)), rx: 1.5, fill: 'var(--accent)'});
      mark.append(svgElement('title', {}, `${days[i]}: ${num(value, meta.digits)} ${meta.unit}`)); svg.append(mark);
    });
  } else {
    let segments = [], segment = [];
    values.forEach((value, i) => {if (value === null) {if (segment.length) segments.push(segment); segment = []; return;} segment.push([x(i), y(value)]);});
    if (segment.length) segments.push(segment);
    for (const points of segments) svg.append(svgElement('path', {d: 'M' + points.map(point => point.join(' ')).join(' L'), fill: 'none', stroke: 'var(--accent)', 'stroke-width': 2}));
    values.forEach((value, i) => {if (value === null) return; const circle = svgElement('circle', {cx: x(i), cy: y(value), r: 2.5, fill: 'var(--accent)'}); circle.append(svgElement('title', {}, `${days[i]}: ${num(value, meta.digits)} ${meta.unit}`)); svg.append(circle);});
  }
  for (const i of [0, Math.floor((days.length - 1) / 2), days.length - 1]) svg.append(svgElement('text', {x: x(i), y: H - 5, 'text-anchor': i === 0 ? 'start' : i === days.length - 1 ? 'end' : 'middle', class: 'axis'}, dateLabel(days[i])));
  plot.append(svg); return plot;
}

function chartCard(key) {
  const meta = metrics[key], points = data.series[key], days = Object.keys(points);
  const card = el('article', `chart-card ${meta.color}`), head = el('div', 'charthead');
  const heading = el('div'); heading.append(el('h3', '', meta.label), el('p', 'chart-subtitle', meta.description));
  head.append(heading, el('span', 'unit', meta.unit)); card.append(head, timeChart(key, days, points), dataTable(key, days, points));
  const status = data.metric_status[key];
  card.append(el('p', 'coverage', status.last_import ? `Last data import: ${new Date(status.last_import).toLocaleString()}` : 'Last data import: unknown'));
  if (status.reconciliation_incomplete) card.append(el('p', 'coverage', 'Some past deletions may be missing.'));
  return card;
}

function render() {
  $('status').textContent = '';
  $('today').textContent = dateValue(data.today).toLocaleDateString(undefined, {month: 'long', day: 'numeric', timeZone: 'UTC'});
  $('freshness').textContent = data.last_import ? `Last import ${new Date(data.last_import).toLocaleString()}` : 'No imports yet';
  $('trend-period').textContent = `${dateLabel(Object.keys(data.series.sleep)[0])} – ${dateLabel(data.today)} · ${selected} days`;
  $('overview').replaceChildren(...overviewKeys.map(overviewCard));
  $('charts').replaceChildren(...Object.keys(metrics).map(chartCard));
  const recent = [...data.workouts].sort((a, b) => b.start.localeCompare(a.start));
  $('workout-count').textContent = `${recent.length} recorded`;
  const names = {13: 'Cycling', 24: 'Hiking', 37: 'Running', 46: 'Swimming', 50: 'Strength training', 52: 'Walking', 57: 'Yoga'};
  $('workouts').replaceChildren(...(recent.length ? recent.slice(0, 5).map(workout => {
    const row = el('div', 'session');
    row.append(el('span', 'session-date', new Date(workout.start).toLocaleDateString(undefined, {month: 'short', day: 'numeric'})), el('strong', '', names[workout.activity_type] || `Workout · type ${workout.activity_type}`), el('span', '', `${num(workout.duration_seconds / 60, 0)} min`));
    return row;
  }) : [el('p', 'coverage', 'No workouts recorded in this range.')]));
}

async function load() {
  const request = ++requestID;
  try {
    const response = await fetch(`/api/health?days=${selected}`, {cache: 'no-store'});
    if (!response.ok) throw new Error('unavailable');
    const result = await response.json();
    if (request === requestID) {data = result; render();}
  } catch (_) {if (request === requestID) $('status').textContent = 'Health data is unavailable. Try again later.';}
}
for (const button of document.querySelectorAll('[data-days]')) button.addEventListener('click', () => {
  selected = Number(button.dataset.days);
  for (const item of document.querySelectorAll('[data-days]')) item.setAttribute('aria-pressed', String(item === button));
  load();
});
load();
setInterval(() => {
  if (!document.hidden && !$('charts').contains(document.activeElement) && !$('charts').querySelector('details[open]')) load();
}, 60000);
document.addEventListener('visibilitychange', () => {if (!document.hidden) load();});
