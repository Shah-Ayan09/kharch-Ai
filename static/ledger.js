// The same Flask category definitions drive all three expense pickers.
function expensePicker(container, pool, category, description) {
  container.replaceChildren();
  if (!pool) return;
  container.innerHTML = `<label>Category<select required name="category">
    <option value="">Choose a category</option></select></label>
    <label>What was it for?<input name="description" placeholder="e.g. Birthday gift"></label>`;
  const select = container.querySelector('select');
  const input = container.querySelector('input');
  for (const name of CATEGORIES[pool]) select.append(new Option(name, name));
  select.value = category === 'Other' ? 'Others' : category || '';
  if (!select.value) select.selectedIndex = 0;
  input.value = description || '';
  select.onchange = () => {
    input.parentElement.hidden = input.disabled = select.value !== 'Others';
    input.required = !input.disabled;
  };
  select.onchange();
}

function readExpense(container) {
  const select = container.querySelector('select');
  if (!select) return {};
  const category = select.value;
  const input = container.querySelector('input');
  const description = category === 'Others' ? input.value.trim() : null;
  if (!category || (category === 'Others' && !description)) {
    (category ? input : select).focus();
    throw Error(category ? 'Please describe the expense.' : 'Choose a category.');
  }
  return {category, description};
}

function setTheme(pool) {
  document.body.dataset.pool = pool;
  document.querySelector('meta[name=theme-color]').content = pool === 'household' ? '#101315' : '#041424';
}

async function requestJSON(url, data) {
  const response = await fetch(url, data === undefined ? {} : {
    method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(data)
  });
  const result = await response.json();
  if (!response.ok) throw Error(result.error || 'Could not save changes.');
  return result;
}

function fmtRs(amount) {
  const raw = String(amount ?? 0);
  const [units, fraction] = raw.replace(/^-/, '').split('.');
  return (raw.startsWith('-') ? '− Rs ' : 'Rs ') + BigInt(units).toLocaleString('en-US') +
    (fraction && Number(fraction) ? '.' + fraction.padEnd(2,'0') : '');
}

function txName(t) {
  if (t.direction === 'credit') return 'Credit';
  if (['Other','Others'].includes(t.category)) return t.description || 'Others';
  return t.category || 'Needs category';
}
