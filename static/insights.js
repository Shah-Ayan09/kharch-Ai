// The ring and timeline use the same server-side spending snapshot as Home.
function renderInsights(report, pool) {
  const ring = document.getElementById('categoryRing');
  const legend = document.getElementById('legend');
  const palette = pool === 'personal'
    ? ['#ffd05d','#87b9ed','#db907e','#87c9b0','#b1a2db','#d5af86','#83c7d2']
    : ['#a1d7d7','#8caee3','#c4b0db','#d4ba85','#7bb599','#ce9390','#a4b1be'];
  const ns = 'http://www.w3.org/2000/svg';
  const segments = [];
  const buttons = [];
  let selected = -1;
  function select(index) {
    selected = selected === index ? -1 : index;
    buttons.forEach((button, i) => {
      button.setAttribute('aria-pressed', selected === i);
      segments[i].classList.toggle('dim', selected >= 0 && selected !== i);
      segments[i].classList.toggle('highlight', selected === i);
    });
  }
  const total = document.getElementById('ringTotal');
  total.textContent = fmtRs(report.exact_total);
  total.style.setProperty('--characters', total.textContent.length);
  ring.replaceChildren();
  legend.replaceChildren();
  if (!report.total) {
    legend.innerHTML = '<div class="empty">No spending in this period.</div>';
  }
  let offset = 0;
  const point = angle => [110 + 91 * Math.sin(angle), 110 - 91 * Math.cos(angle)].join(' ');
  report.labels.forEach((label, i) => {
    const share = report.values[i] / report.total;
    const color = palette[i % palette.length];
    const sweep = share * 2 * Math.PI;
    // Keep gaps smaller than the slice, even for a very small expense.
    const gap = Math.min(0.023, sweep * 0.14);
    const single = report.labels.length === 1;
    const segment = document.createElementNS(ns, single ? 'circle' : 'path');
    if (single) {
      segment.setAttribute('cx', 110);
      segment.setAttribute('cy', 110);
      segment.setAttribute('r', 91);
    } else {
      const from = point(offset + gap / 2);
      const to = point(offset + sweep - gap / 2);
      segment.setAttribute('d', `M ${from} A 91 91 0 ${sweep-gap > Math.PI ? 1 : 0} 1 ${to}`);
    }
    offset += sweep;
    segment.setAttribute('stroke', color);
    segment.onclick = () => select(i);
    segments.push(segment);
    ring.append(segment);

    // Legend buttons are also keyboard and small-slice alternatives to the SVG.
    const row = document.createElement('button');
    row.className = 'legend-row';
    row.setAttribute('aria-pressed', 'false');
    row.style.setProperty('--slice', color);
    row.innerHTML = '<span></span><strong></strong><small></small>';
    row.firstElementChild.textContent = label;
    row.children[1].textContent = fmtRs(report.exact_values[i]);
    row.lastElementChild.textContent = shareLabel(share * 100);
    row.onclick = () => select(i);
    buttons.push(row);
    legend.append(row);
  });
  renderPattern(report);
}

function comparisonText({comparison, days}) {
  if (!comparison) return 'Full history · monthly spending';
  const period = 'previous ' + days + ' days';
  if (comparison.status === 'incomplete') return 'Not enough history for a ' + days + '-day comparison.';
  const difference = Number(comparison.difference);
  if (!Number(comparison.prior)) return 'No spending recorded in the ' + period + '.';
  if (!difference) return 'Same spending as the ' + period + '.';
  return fmtRs(comparison.difference.replace(/^-/, '')) +
    (difference > 0 ? ' more' : ' less') + ' than the ' + period + '.';
}

function renderPattern(report) {
  const timeline = document.getElementById('timeline');
  const detail = document.getElementById('intervalDetail');
  const pattern = report.pattern;
  const monthly = report.days === 0;
  document.getElementById('comparison').textContent = comparisonText(report);
  document.getElementById('undated').textContent = Number(report.undated)
    ? fmtRs(report.undated) + ' without a valid date excluded from this timeline.' : '';
  timeline.classList.toggle('months', monthly);
  timeline.classList.toggle('compact', !monthly && pattern.length > 7);
  timeline.replaceChildren();
  detail.textContent = '';
  if (!pattern.length) {
    timeline.innerHTML = '<div class="empty">No dated expenses yet.</div>';
    return;
  }
  const peak = pattern.reduce((max, b) => Math.max(max, Number(b.amount)), 0);
  const format = (value, options) => new Date(value + 'T12:00:00').toLocaleDateString('en-GB', options);
  let active;
  pattern.forEach((bin, i) => {
    const button = document.createElement('button');
    button.className = 'interval';
    button.innerHTML = '<span><i></i></span><small></small>';
    const amount = Number(bin.amount);
    const bar = button.querySelector('i');
    bar.style.height = amount && peak ? 'max(3px, ' + (100 * amount / peak) + '%)' : '0';
    const options = {day:'numeric', month:'short'};
    if (monthly || bin.start.slice(0,4) !== bin.end.slice(0,4)) options.year = 'numeric';
    let range = format(bin.start, options);
    if (bin.end !== bin.start) range += ' – ' + format(bin.end, options);
    const text = range + ' · ' + fmtRs(bin.amount);
    button.setAttribute('aria-label', text);
    button.setAttribute('aria-pressed', 'false');
    const tick = i === pattern.length - 1 || (i % 3 === 0 && i < pattern.length - 2);
    if (monthly || pattern.length <= 7 || tick) {
      button.lastElementChild.textContent = format(bin.start, monthly
        ? {month:'short',year:'2-digit'} : pattern.length === 7 ? {weekday:'short'} : {day:'numeric',month:'short'});
    }
    const show = () => {
      active?.setAttribute('aria-pressed', 'false');
      active = button;
      button.setAttribute('aria-pressed', 'true');
      detail.textContent = text;
    };
    button.onclick = button.onfocus = show;
    button.onkeydown = event => {
      if (event.key === 'ArrowLeft') button.previousElementSibling?.focus();
      if (event.key === 'ArrowRight') button.nextElementSibling?.focus();
    };
    timeline.append(button);
    if (i === pattern.length - 1) show();
  });
  if (monthly) timeline.scrollLeft = timeline.scrollWidth;
  else timeline.scrollLeft = 0;
}
