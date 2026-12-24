(() => {
  'use strict';

  const STORAGE_KEY = 'vintage-rolodex.contacts.v1';
  const SOUND_KEY = 'vintage-rolodex.sound';
  const LETTERS = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ#'.split('');
  const SHOW_BEHIND = 7;   // cards visible behind the open one
  const SHOW_FLIPPED = 1;  // the card mid-flip as it drops away toward you

  const $ = (sel) => document.querySelector(sel);
  const drum = $('#drum');
  const stage = $('#stage');
  const knob = $('#knob');
  const knobHub = knob.querySelector('.hub');
  const counter = $('#counter');
  const tabsEl = $('#tabs');
  const searchEl = $('#search');
  const dialog = $('#editor');
  const form = $('#editor-form');
  const formError = $('#form-error');

  // ---------- Storage ----------
  // Example cards are only written when the viewer asks for them (empty-state button).
  const SAMPLE = [
    { first: 'Ada', last: 'Lovelace', company: 'Analytical Engines Ltd.', title: 'Chief Mathematician', phone: '(555) 018-1815', email: 'ada@engines.example', address: '12 St James Sq, London', notes: 'Example. ' + 'Prefers letters to telegrams.', starred: true },
    { first: 'Desi', last: 'Arnaz', company: 'Desilu Productions', title: 'Producer', phone: '(555) 195-1951', email: 'desi@desilu.example', address: 'Culver City, CA', notes: 'Example card.' },
    { first: 'Ella', last: 'Fitzgerald', company: 'Verve Records', title: 'Vocalist', phone: '(555) 019-1917', email: 'ella@verve.example', address: 'Beverly Hills, CA', notes: 'Example. ' + 'Send flowers on opening night.' },
    { first: 'Grace', last: 'Hopper', company: 'U.S. Navy', title: 'Rear Admiral', phone: '(555) 190-6012', email: 'grace@navy.example', address: 'Arlington, VA', notes: 'Example. ' + 'Bring a nanosecond wire.', starred: true },
    { first: 'Jack', last: 'Kirby', company: 'Timely Comics', title: 'Illustrator', phone: '(555) 191-7082', email: '', address: 'Thousand Oaks, CA', notes: 'Example card.' },
    { first: 'Hedy', last: 'Lamarr', company: 'MGM', title: 'Actress & Inventor', phone: '(555) 191-4110', email: 'hedy@mgm.example', address: 'Hollywood, CA', notes: 'Example. ' + 'Ask about frequency hopping.' },
    { first: 'Thelonious', last: 'Monk', company: 'Blue Note', title: 'Pianist', phone: '(555) 194-7111', email: '', address: '243 W 63rd St, New York', notes: 'Example card.' },
    { first: 'Rosa', last: 'Parks', company: '', title: '', phone: '(555) 195-5120', email: '', address: 'Montgomery, AL', notes: 'Example card.' },
    { first: 'Nikola', last: 'Tesla', company: 'Tesla Electric Co.', title: 'Inventor', phone: '(555) 185-6071', email: 'nikola@tesla.example', address: 'Hotel New Yorker, Rm 3327', notes: 'Example. ' + 'Pigeons. Do not ask.' },
    { first: 'Orson', last: 'Welles', company: 'Mercury Theatre', title: 'Director', phone: '(555) 193-8103', email: '', address: 'New York, NY', notes: 'Example card.' },
    { first: 'Chuck', last: 'Yeager', company: 'USAF', title: 'Test Pilot', phone: '(555) 194-7101', email: '', address: 'Edwards AFB, CA', notes: 'Example card.' },
  ];

  const uid = () => Date.now().toString(36) + Math.random().toString(36).slice(2, 8);

  function loadLocal() {
    try {
      const parsed = JSON.parse(localStorage.getItem(STORAGE_KEY) || '[]');
      if (Array.isArray(parsed)) return parsed.map(normalize).filter(Boolean);
    } catch { /* storage unavailable or corrupt */ }
    return [];
  }

  function saveLocal() {
    try { localStorage.setItem(STORAGE_KEY, JSON.stringify(contacts)); } catch { /* best effort */ }
  }

  // Three backends: the Flask API when served from it (/vintage/), the viewer's private
  // claude.ai store when the page runs as an artifact, otherwise this browser's localStorage.
  const API = '/api/v1/contacts';

  async function api(method, path, body) {
    const res = await fetch(path, {
      method,
      headers: body ? { 'Content-Type': 'application/json' } : {},
      body: body ? JSON.stringify(body) : undefined,
    });
    if (res.status === 401) showSignIn('');
    if (!res.ok) {
      const err = new Error(`${method} ${path} failed: ${res.status}`);
      err.status = res.status;
      throw err;
    }
    return res.json();
  }

  // The API keeps a single `name`; split it so the last word is the filing surname.
  // A company-only card is stored with its company as the name.
  function fromServer(r) {
    const company = r.company || '';
    const name = (r.name || '').trim();
    let first = '', last = '';
    if (name && name !== company) {
      const parts = name.split(/\s+/);
      last = parts.length > 1 ? parts.pop() : '';
      first = parts.join(' ');
    }
    return normalize({ ...r, first, last, company, title: r.title || '' });
  }

  function toServer(c) {
    return {
      name: [c.first, c.last].filter(Boolean).join(' ') || c.company,
      company: c.company, title: c.title, phone: c.phone, email: c.email,
      address: c.address, notes: c.notes, starred: c.starred, tags: c.tags,
    };
  }

  // Apply one edit's tag changes (before -> after) to the tags the server holds now.
  function applyTagEdit(current, before, after) {
    const kept = current.filter((t) => after.includes(t) || !before.includes(t));
    return [...new Set([...kept, ...after.filter((t) => !before.includes(t))])];
  }

  const store = {
    mode: 'local',
    async put(list, isNew = false, tagsBefore = []) {
      if (this.mode === 'signedout') return;
      if (this.mode === 'local') return saveLocal();
      for (const c of list) {
        const body = toServer(c);
        if (!isNew) {
          // Existing card: update it. A 404 means the server doesn't have it yet, so create it below.
          // Tags go second, as changes to what the server returns: another device or an import may
          // have tagged this card since the page loaded, and sending our list would drop those tags.
          try {
            const path = `${API}/${encodeURIComponent(c.id)}`;
            const { tags, ...rest } = body;
            const current = (await api('PUT', path, rest)).contact.tags;
            const merged = applyTagEdit(current, tagsBefore, tags);
            if (!sameTags(merged, current)) await api('PUT', path, { tags: merged });
            if (!sameTags(merged, c.tags)) {
              c.tags = merged;
              rebuild(currentId());
            }
            continue;
          } catch (err) {
            if (err.status !== 404) throw err;
          }
        }
        await api('POST', API, { id: c.id, ...body });
      }
    },
    async remove(id) {
      if (this.mode === 'signedout') return;
      if (this.mode === 'local') return saveLocal();
      return api('DELETE', `${API}/${encodeURIComponent(id)}`);
    },
  };

  // Mutations update the screen first, then persist; a failed write is reported, not hidden.
  function persist(promise) {
    Promise.resolve(promise).catch((err) => {
      toast(err && err.code === 'quota_exceeded'
        ? 'Your rolodex is full. Tear up a few cards to make room.'
        : 'That change didn’t save. Check your connection and try again.');
    });
  }

  const inArtifact = !!(window.claude && window.claude.use);
  const onServer = !inArtifact && /^https?:$/.test(location.protocol);
  let loading = inArtifact || onServer;

  function setStatus(text) { $('#status').textContent = text; }

  function useLocal() {
    store.mode = 'local';
    contacts = loadLocal();
    loading = false;
    setStatus('Saved in this browser');
    $('#btn-duplicates').hidden = true;
    rebuild();
  }

  // Signed-out visitors see no cards. The sign-in dialog is the only thing they can use.
  function showSignIn(message) {
    store.mode = 'signedout';
    if (dialog.open) dialog.close(); // a session can end while a card's reminders are open
    contacts = [];
    overdue = new Map();
    loading = false;
    rebuild();
    setStatus('Sign in to see your cards');
    $('#btn-signout').hidden = true;
    $('#btn-duplicates').hidden = true;
    $('#auth-error').textContent = message;
    if (!$('#auth').open) $('#auth').showModal();
  }

  async function connectServer() {
    setStatus('Opening…');
    let me;
    try {
      me = await api('GET', '/api/v1/auth/me');
    } catch {
      useLocal();
      setStatus('Server unreachable · saved in this browser');
      return;
    }
    if (!me.email) return showSignIn('');
    try {
      const rows = await api('GET', API);
      store.mode = 'server';
      contacts = rows.map(fromServer).filter(Boolean);
      loading = false;
      setStatus('Saved to your account · ' + me.email);
      $('#btn-signout').hidden = false;
      $('#btn-duplicates').hidden = false;
      rebuild();
      void loadOverdue();
    } catch (err) {
      if (err.status === 401) return;
      useLocal();
      setStatus('Server unreachable · saved in this browser');
    }
  }

  let authMode = 'signin';
  function setAuthMode(mode) {
    authMode = mode;
    const signup = mode === 'signup';
    $('#auth-title').textContent = signup ? 'Create account' : 'Sign in';
    $('#auth-submit').textContent = signup ? 'Create account' : 'Sign in';
    $('#auth-switch').textContent = signup ? 'I have an account' : 'Create an account';
    $('#auth-error').textContent = '';
  }
  $('#auth-switch').addEventListener('click', () => setAuthMode(authMode === 'signin' ? 'signup' : 'signin'));
  // Escape must not dismiss the dialog: without signing in there is nothing to show
  $('#auth').addEventListener('cancel', (e) => e.preventDefault());
  $('#auth-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const form = e.target;
    const path = authMode === 'signup' ? '/api/v1/auth/signup' : '/api/v1/auth/login';
    const res = await fetch(path, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ email: form.email.value.trim(), password: form.password.value }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      $('#auth-error').textContent = data.error || 'Could not sign in.';
      return;
    }
    form.password.value = '';
    $('#auth').close();
    await connectServer();
  });
  $('#btn-signout').addEventListener('click', async () => {
    await fetch('/api/v1/auth/logout', { method: 'POST' });
    showSignIn('');
  });

  async function connect() {
    if (onServer) return connectServer();
    return useLocal();
  }

  const FIELDS = ['first', 'last', 'company', 'title', 'phone', 'email', 'address', 'notes'];
  function normalize(c) {
    if (!c || typeof c !== 'object') return null;
    const okId = typeof c.id === 'string' && /^[A-Za-z0-9_~:@+-]{1,64}$/.test(c.id);
    const out = { id: okId ? c.id : uid(), starred: !!c.starred };
    for (const f of FIELDS) out[f] = typeof c[f] === 'string' ? c[f].trim() : '';
    if (!out.first && !out.last && !out.company) return null;
    const tags = Array.isArray(c.tags) ? c.tags.filter((t) => typeof t === 'string') : [];
    out.tags = [...new Set(tags.map((t) => t.trim()).filter(Boolean))];
    return out;
  }

  // ---------- Sorting / filtering ----------
  const sortKey = (c) => (c.last || c.first || c.company).toLowerCase() + ' ' + c.first.toLowerCase();
  const letterOf = (c) => {
    const ch = (c.last || c.first || c.company).charAt(0).toUpperCase();
    return ch >= 'A' && ch <= 'Z' ? ch : '#';
  };

  let contacts = [];
  let view = [];           // filtered + sorted contacts currently on the drum
  let cardEls = [];
  let pos = 0;             // fractional position on the drum (index of the open card)
  let target = 0;
  let animating = false;
  let lastTick = 0;

  // Tags match in any case, like the API's ?tag= filter; the filter holds the lowercased tag.
  const tagKey = (t) => t.toLowerCase();
  const sameTags = (a, b) => a.length === b.length && a.every((t, i) => t === b[i]);
  const tagFilterEl = $('#tag-filter');
  let tagFilter = '';

  const matchesTag = (c) => !tagFilter || c.tags.some((t) => tagKey(t) === tagFilter);
  function matchesSearch(c) {
    const q = searchEl.value.trim().toLowerCase();
    return !q || [...FIELDS.map((f) => c[f]), ...c.tags].some((v) => v.toLowerCase().includes(q));
  }

  // Counted from the loaded cards rather than GET /api/v1/tags, so it also works without a
  // server and never trails a save that is still on its way.
  function tagCounts() {
    const counts = new Map();
    for (const c of contacts) {
      const seen = new Map(c.tags.map((t) => [tagKey(t), t]));
      for (const [key, name] of seen) {
        const entry = counts.get(key);
        if (entry) entry.count += 1; else counts.set(key, { key, name, count: 1 });
      }
    }
    return [...counts.values()].sort((a, b) => b.count - a.count || a.name.localeCompare(b.name));
  }

  function renderTagFilter() {
    const tags = tagCounts();
    if (!tags.some((t) => t.key === tagFilter)) tagFilter = ''; // its last card is gone
    const option = (value, text) => {
      const o = el('option', '', text);
      o.value = value;
      return o;
    };
    tagFilterEl.replaceChildren(option('', 'All tags'), ...tags.map((t) => option(t.key, `${t.name} (${t.count})`)));
    tagFilterEl.value = tagFilter;
    tagFilterEl.classList.toggle('active', !!tagFilter);
    $('#tag-filter-field').hidden = !tags.length;
  }

  tagFilterEl.addEventListener('change', () => {
    const keep = currentId();
    tagFilter = tagFilterEl.value;
    target = 0;
    rebuild(keep);
  });

  // Overdue reminders per card id (server only), and whether only those cards are shown
  let overdue = new Map();
  let overdueOnly = false;
  const overdueBtn = $('#btn-overdue');
  const matchesOverdue = (c) => !overdueOnly || overdue.has(c.id);
  const countOverdue = (rows) => rows.filter((r) => !r.completed && readDue(r.due_date).overdue).length;

  async function loadOverdue() {
    let rows;
    try {
      rows = (await api('GET', '/api/v1/reminders')).reminders;
    } catch (err) {
      if (err.status !== 401) toast('Couldn’t check for overdue reminders.');
      return;
    }
    if (store.mode !== 'server') return; // signed out meanwhile
    overdue = new Map();
    for (const r of rows) {
      const late = countOverdue([r]);
      if (late) overdue.set(r.contact_id, (overdue.get(r.contact_id) || 0) + late);
    }
    rebuild(currentId());
  }

  function renderOverdueFilter() {
    const count = contacts.filter((c) => overdue.has(c.id)).length;
    if (!count) overdueOnly = false;
    overdueBtn.hidden = !count;
    overdueBtn.textContent = `Overdue (${count})`;
    overdueBtn.setAttribute('aria-pressed', String(overdueOnly));
  }

  overdueBtn.addEventListener('click', () => {
    const keep = currentId();
    overdueOnly = !overdueOnly;
    target = 0;
    rebuild(keep);
  });

  function rebuild(keepId) {
    const q = searchEl.value.trim().toLowerCase();
    renderTagFilter();
    renderOverdueFilter();
    view = contacts
      .filter((c) => matchesTag(c) && matchesOverdue(c) && matchesSearch(c))
      .sort((a, b) => sortKey(a).localeCompare(sortKey(b)));

    drum.textContent = '';
    cardEls = view.map((c, i) => {
      const el = renderCard(c, i === 0 || letterOf(view[i - 1]) !== letterOf(c));
      el.dataset.index = i;
      drum.appendChild(el);
      return el;
    });
    if (!view.length) {
      const el = renderEmpty(q);
      drum.appendChild(el);
      cardEls = [el];
    }
    $('#empty-actions').hidden = loading || contacts.length > 0;

    let idx = keepId ? view.findIndex((c) => c.id === keepId) : -1;
    if (idx < 0) idx = Math.min(Math.round(target), Math.max(view.length - 1, 0));
    pos = target = idx;
    renderTabs();
    layout();
  }

  // ---------- Card rendering ----------
  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  }

  function line(label, content) {
    const li = el('li');
    li.appendChild(el('span', 'lbl', label));
    if (typeof content === 'string') li.appendChild(document.createTextNode(content));
    else li.appendChild(content);
    return li;
  }

  function copyable(text, what) {
    const s = el('span', 'copy', text);
    s.dataset.what = what;
    s.title = 'Click to copy';
    return s;
  }

  async function copyText(node) {
    const text = node.textContent;
    const done = () => toast(`Copied ${node.dataset.what}: ${text}`);
    const fallback = () => {
      const r = document.createRange();
      r.selectNodeContents(node);
      const sel = getSelection();
      sel.removeAllRanges();
      sel.addRange(r);
      toast('Selected. Press Ctrl+C to copy.');
    };
    try {
      await navigator.clipboard.writeText(text);
    } catch {
      fallback();
      return;
    }
    done();
  }

  function renderCard(c, isFirstOfLetter) {
    const card = el('div', 'card');
    const face = el('div', 'index-card');
    const letter = letterOf(c);

    face.appendChild(el('div', 'card-letter', letter));

    const name = el('div', 'card-name');
    if (c.last) {
      name.appendChild(el('span', 'last', c.last));
      if (c.first) name.appendChild(document.createTextNode(', ' + c.first));
    } else {
      name.textContent = c.first || c.company;
    }
    if (c.starred) name.appendChild(el('span', 'star', '★'));
    face.appendChild(name);
    if (overdue.has(c.id)) {
      face.classList.add('has-overdue');
      face.appendChild(el('span', 'review-badge card-overdue', `${overdue.get(c.id)} overdue`));
    }

    // Pointer presses reach it through clickCard(); this listener serves the keyboard and screen readers
    const editBtn = el('button', 'btn card-edit', 'Edit');
    editBtn.type = 'button';
    editBtn.setAttribute('aria-label', `Edit ${[c.first, c.last].filter(Boolean).join(' ') || c.company}`);
    editBtn.addEventListener('click', () => openEditor(c));
    face.appendChild(editBtn);

    const ul = el('ul', 'card-lines');
    const role = [c.title, c.company].filter(Boolean).join(' — ');
    if (role && (c.first || c.last)) ul.appendChild(line('', role));
    if (c.phone) ul.appendChild(line('TEL', copyable(c.phone, 'phone number')));
    if (c.email) ul.appendChild(line('MAIL', copyable(c.email, 'email')));
    if (c.address) ul.appendChild(line('ADDR', c.address));
    if (c.notes) {
      const li = line('NOTE', c.notes);
      li.classList.add('note');
      ul.appendChild(li);
    }
    if (c.tags.length) {
      const tags = el('span');
      for (const t of c.tags) tags.append(el('span', 'tag', t), ' ');
      const li = line('TAGS', tags);
      li.title = c.tags.join(', ');
      ul.appendChild(li);
    }
    face.appendChild(ul);

    card.appendChild(face);
    card.appendChild(el('div', 'back'));
    card.appendChild(el('div', 'shade'));

    if (isFirstOfLetter) {
      const tab = el('div', 'tab', letter);
      const slot = LETTERS.indexOf(letter) / (LETTERS.length - 1);
      tab.style.left = `calc(${(slot * 100).toFixed(2)}% - ${(slot * 44).toFixed(1)}px)`;
      card.insertBefore(tab, face);
    }
    return card;
  }

  function renderEmpty(q) {
    const card = el('div', 'card empty');
    const face = el('div', 'index-card');
    face.appendChild(el('div', 'card-name', loading ? 'Opening your rolodex…' : q ? 'No match.' : 'No cards yet.'));
    const ul = el('ul', 'card-lines');
    if (!loading) ul.appendChild(line('', q ? `Nothing filed under “${q}”${tagFilter ? ' with this tag' : ''}.` : 'Click “+ New Card” to file one.'));
    face.appendChild(ul);
    card.appendChild(face);
    card.appendChild(el('div', 'back'));
    card.appendChild(el('div', 'shade'));
    return card;
  }

  function renderTabs() {
    const present = new Set(view.map(letterOf));
    const current = view[Math.round(pos)];
    const curLetter = current ? letterOf(current) : null;
    if (!tabsEl.children.length) {
      for (const L of LETTERS) {
        const b = el('button', '', L);
        b.type = 'button';
        b.addEventListener('click', () => jumpToLetter(L));
        tabsEl.appendChild(b);
      }
    }
    LETTERS.forEach((L, i) => {
      const b = tabsEl.children[i];
      b.disabled = !present.has(L);
      b.classList.toggle('active', L === curLetter);
    });
  }

  // ---------- 3D layout ----------
  // Tilt (degrees, positive = top leans away from you) for a card `d` positions from the open one.
  function tiltFor(d) {
    if (d >= 1) return Math.min(22 + (d - 1) * 6.5, 80);
    if (d >= 0) return 6 + d * 16;
    if (d >= -1) return 6 + d * 186;               // the flip: swings over and down behind the base
    return -180;
  }

  function layout() {
    const empty = !view.length;
    cardEls.forEach((card, i) => {
      const d = empty ? 0 : i - pos;
      const visible = d <= SHOW_BEHIND + 1 && d >= -SHOW_FLIPPED - 1;
      if (!visible) { card.hidden = true; return; }
      card.hidden = false;
      card.style.transform = `rotateX(${tiltFor(d).toFixed(2)}deg)`;
      const shade = card.lastElementChild;
      const darkness = d > 0 ? Math.min(d * 0.07, 0.5) : Math.min(-d * 0.18, 0.55);
      shade.style.opacity = darkness.toFixed(3);
      const fade = d > SHOW_BEHIND ? SHOW_BEHIND + 1 - d : d < -SHOW_FLIPPED ? SHOW_FLIPPED + 1 + d : 1;
      card.style.opacity = Math.max(fade, 0).toFixed(3);
      card.classList.toggle('front', Math.abs(d) < 0.5);
      card.style.pointerEvents = Math.abs(d) < 0.5 || (d > 0 && d < SHOW_BEHIND) ? '' : 'none';
    });
    const n = view.length;
    counter.textContent = n ? `${Math.round(pos) + 1} / ${n}` : '0 / 0';
    knobHub.style.transform = `rotate(${(pos * 24).toFixed(1)}deg)`;
  }

  // ---------- Motion ----------
  const clampIdx = (v) => Math.max(0, Math.min(v, Math.max(view.length - 1, 0)));

  function goTo(idx) {
    target = clampIdx(Math.round(idx));
    animate();
  }

  function animate() {
    if (animating) return;
    animating = true;
    const step = () => {
      const diff = target - pos;
      if (Math.abs(diff) < 0.002) {
        pos = target;
        animating = false;
        afterMove();
        return;
      }
      // ease toward target, faster when far so long jumps don't drag on
      pos += diff * (Math.abs(diff) > 4 ? 0.22 : 0.18);
      afterMove();
      requestAnimationFrame(step);
    };
    requestAnimationFrame(step);
  }

  let lastLetter = null;
  function afterMove() {
    layout();
    const r = Math.round(pos);
    if (r !== lastTick) { lastTick = r; tick(); }
    const cur = view[r];
    const L = cur ? letterOf(cur) : null;
    if (L !== lastLetter) { lastLetter = L; renderTabs(); }
  }

  function jumpToLetter(L) {
    let idx = view.findIndex((c) => letterOf(c) === L);
    if (idx < 0) {
      // first card at or after this letter
      const li = LETTERS.indexOf(L);
      idx = view.findIndex((c) => LETTERS.indexOf(letterOf(c)) >= li);
      if (idx < 0) idx = view.length - 1;
    }
    goTo(idx);
  }

  // ---------- Sound ----------
  let soundOn = true;
  try { soundOn = localStorage.getItem(SOUND_KEY) !== 'off'; } catch { /* default on */ }
  let audio = null;
  let lastTickAt = 0;
  function tick() {
    if (!soundOn) return;
    const now = performance.now();
    if (now - lastTickAt < 35) return;
    lastTickAt = now;
    try {
      audio = audio || new (window.AudioContext || window.webkitAudioContext)();
      if (audio.state === 'suspended') audio.resume();
      const t = audio.currentTime;
      const len = Math.floor(audio.sampleRate * 0.025);
      const buf = audio.createBuffer(1, len, audio.sampleRate);
      const data = buf.getChannelData(0);
      for (let i = 0; i < len; i++) data[i] = (Math.random() * 2 - 1) * Math.pow(1 - i / len, 4);
      const src = audio.createBufferSource();
      src.buffer = buf;
      const filter = audio.createBiquadFilter();
      filter.type = 'bandpass';
      filter.frequency.value = 2400 + Math.random() * 600;
      filter.Q.value = 1.2;
      const gain = audio.createGain();
      gain.gain.value = 0.35;
      src.connect(filter).connect(gain).connect(audio.destination);
      src.start(t);
    } catch { /* audio unsupported */ }
  }
  const soundBtn = $('#btn-sound');
  function renderSound() {
    soundBtn.textContent = soundOn ? '🔊' : '🔇';
    soundBtn.setAttribute('aria-pressed', String(soundOn));
  }
  soundBtn.addEventListener('click', () => {
    soundOn = !soundOn;
    try { localStorage.setItem(SOUND_KEY, soundOn ? 'on' : 'off'); } catch { /* ignore */ }
    renderSound();
  });
  renderSound();

  // ---------- Input: wheel, drag, knob, keys ----------
  let wheelAccum = 0;
  stage.addEventListener('wheel', (e) => {
    e.preventDefault();
    wheelAccum += e.deltaY;
    const steps = Math.trunc(wheelAccum / 60);
    if (steps) {
      wheelAccum -= steps * 60;
      goTo(target + steps);
    }
  }, { passive: false });

  function dragSpinner(elm, pxPerCard, axis) {
    let start = null;
    elm.addEventListener('pointerdown', (e) => {
      if (e.button !== 0) return;
      start = { x: e.clientX, y: e.clientY, pos, moved: false };
      elm.setPointerCapture(e.pointerId);
      stage.classList.add('dragging');
    });
    elm.addEventListener('pointermove', (e) => {
      if (!start) return;
      const delta = axis === 'y' ? start.y - e.clientY : (start.y - e.clientY) + (e.clientX - start.x);
      if (Math.abs(delta) > 4) start.moved = true;
      if (!start.moved) return;
      const next = Math.max(-0.4, Math.min(start.pos + delta / pxPerCard, view.length - 0.6));
      pos = target = next;
      afterMove();
    });
    const end = (e) => {
      if (!start) return;
      const moved = start.moved;
      start = null;
      stage.classList.remove('dragging');
      if (moved) goTo(pos);
      else if (elm === stage) clickCard(e);
      else if (elm === knob) goTo(target + 1);
    };
    elm.addEventListener('pointerup', end);
    elm.addEventListener('pointercancel', end);
  }
  dragSpinner(stage, 46, 'y');
  dragSpinner(knob, 30, 'xy');
  knob.addEventListener('keydown', (e) => {
    if (e.key !== 'Enter' && e.key !== ' ') return;
    e.preventDefault();
    e.stopPropagation(); // the global handler would open the editor on Enter
    goTo(target + 1);
  });

  // Browser hit-testing is unreliable inside the 3D drum (it reports the drum itself),
  // so test the projected card rects directly: open card first, then those behind it.
  function cardIndexAt(e) {
    if (!view.length) return -1;
    const open = Math.round(pos);
    for (let i = open; i < Math.min(view.length, open + SHOW_BEHIND); i++) {
      const r = cardEls[i].querySelector('.index-card').getBoundingClientRect();
      const tabRoom = i === open ? 0 : 22; // divider tabs stick up above the card
      if (e.clientX >= r.left && e.clientX <= r.right && e.clientY >= r.top - tabRoom && e.clientY <= r.bottom) return i;
    }
    return -1;
  }

  const inside = (e, r) => e.clientX >= r.left && e.clientX <= r.right && e.clientY >= r.top && e.clientY <= r.bottom;

  function clickCard(e) {
    const idx = cardIndexAt(e);
    if (idx < 0) return;
    if (idx !== Math.round(pos)) return goTo(idx);
    if (inside(e, cardEls[idx].querySelector('.card-edit').getBoundingClientRect())) return openEditor(view[idx]);
    const hit = [...cardEls[idx].querySelectorAll('.copy')].find((n) => inside(e, n.getBoundingClientRect()));
    if (hit) void copyText(hit);
  }

  stage.addEventListener('dblclick', (e) => {
    const idx = cardIndexAt(e);
    if (idx >= 0 && idx === Math.round(pos)) openEditor(view[idx]);
  });

  document.addEventListener('keydown', (e) => {
    if (document.querySelector('dialog[open]')) return;
    const typing = e.target.matches('input, textarea, select');
    if (e.key === 'Escape' && e.target === searchEl) { searchEl.value = ''; rebuild(currentId()); stage.focus(); return; }
    if (typing || e.metaKey || e.ctrlKey || e.altKey) return;
    switch (e.key) {
      case 'ArrowDown': case 'ArrowRight': goTo(target + 1); break;
      case 'ArrowUp': case 'ArrowLeft': goTo(target - 1); break;
      case 'PageDown': goTo(target + 10); break;
      case 'PageUp': goTo(target - 10); break;
      case 'Home': goTo(0); break;
      case 'End': goTo(view.length - 1); break;
      case 'Enter': if (view[Math.round(pos)]) openEditor(view[Math.round(pos)]); break;
      case '/': searchEl.focus(); break;
      case '+': openEditor(null); break;
      default:
        if (/^[a-z]$/i.test(e.key)) jumpToLetter(e.key.toUpperCase());
        else return;
    }
    e.preventDefault();
  });

  const currentId = () => (view[Math.round(pos)] || {}).id;

  // ---------- Search ----------
  let searchTimer;
  searchEl.addEventListener('input', () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => { target = 0; rebuild(); }, 120);
  });

  // ---------- Editor ----------
  let editingId = null;
  let editorTags = [];  // tags shown in the editor
  let tagsBefore = [];  // the card's tags when the editor opened
  const tagInput = $('#tag-input');

  function renderEditorTags() {
    $('#tag-list').replaceChildren(...editorTags.map((t, i) => {
      const item = el('li', 'tag', t);
      const removeBtn = el('button', '', '×');
      removeBtn.type = 'button';
      removeBtn.setAttribute('aria-label', `Remove tag ${t}`);
      removeBtn.addEventListener('click', () => {
        editorTags.splice(i, 1);
        renderEditorTags();
        ($('#tag-list').querySelectorAll('button')[i] || tagInput).focus();
      });
      item.append(removeBtn);
      return item;
    }));
  }

  // Commas separate tags, unless the text is a tag already in use (the API allows commas in one).
  function addTypedTags() {
    const text = tagInput.value.trim();
    const inUse = contacts.some((c) => c.tags.includes(text));
    for (const t of inUse ? [text] : text.split(',').map((s) => s.trim())) {
      if (t && !editorTags.some((x) => tagKey(x) === tagKey(t))) editorTags.push(t);
    }
    tagInput.value = '';
    renderEditorTags();
  }

  tagInput.addEventListener('keydown', (e) => {
    if (e.key !== 'Enter' || e.isComposing || !tagInput.value.trim()) return;
    e.preventDefault(); // add the tag instead of filing the card
    addTypedTags();
  });
  $('#btn-tag-add').addEventListener('click', () => { addTypedTags(); tagInput.focus(); });

  function openEditor(c) {
    if (dialog.open) return; // one press can arrive both as a pointer press and as a click
    editingId = c ? c.id : null;
    $('#editor-title').textContent = c ? 'Edit Card' : 'New Card';
    $('#btn-delete').hidden = !c;
    for (const f of FIELDS) form.elements[f].value = c ? c[f] : '';
    form.elements.starred.checked = !!(c && c.starred);
    tagsBefore = c ? c.tags : [];
    editorTags = [...tagsBefore];
    tagInput.value = '';
    renderEditorTags();
    $('#tag-options').replaceChildren(...tagCounts().map((t) => {
      const o = el('option');
      o.value = t.name;
      return o;
    }));
    formError.textContent = '';
    disarmDelete();
    openReminders(c);
    dialog.showModal();
    dialog.scrollTop = 0;
    form.elements.first.focus();
  }

  form.addEventListener('submit', (e) => {
    if (!reminderForm.hidden && reminderForm.elements.reminder_title.value.trim()) {
      e.preventDefault();
      reminderError.textContent = 'Add this reminder or clear it before filing the card.';
      reminderForm.elements.reminder_title.focus();
      return;
    }
    addTypedTags();
    const data = { id: editingId || uid(), starred: form.elements.starred.checked, tags: editorTags };
    for (const f of FIELDS) data[f] = form.elements[f].value;
    const c = normalize(data);
    if (!c) {
      e.preventDefault();
      formError.textContent = 'A card needs at least a name or a company.';
      form.elements.first.focus();
      return;
    }
    if (c.email && !form.elements.email.checkValidity()) {
      e.preventDefault();
      formError.textContent = 'That email address doesn’t look right.';
      form.elements.email.focus();
      return;
    }
    e.preventDefault();
    const i = contacts.findIndex((x) => x.id === c.id);
    if (i >= 0) contacts[i] = c; else contacts.push(c);
    persist(store.put([c], i < 0, tagsBefore));
    dialog.close();
    if (!matchesSearch(c)) searchEl.value = '';
    if (!matchesTag(c)) tagFilter = '';
    if (!matchesOverdue(c)) overdueOnly = false;
    rebuild(c.id);
    stage.focus();
  });

  $('#btn-cancel').addEventListener('click', () => { dialog.close(); stage.focus(); });

  // Tearing up takes two clicks: the first arms the button, the second deletes.
  const deleteBtn = $('#btn-delete');
  function disarmDelete() {
    deleteBtn.classList.remove('armed');
    deleteBtn.textContent = 'Tear Up';
  }
  deleteBtn.addEventListener('click', () => {
    const c = contacts.find((x) => x.id === editingId);
    if (!c) return;
    if (!deleteBtn.classList.contains('armed')) {
      deleteBtn.classList.add('armed');
      deleteBtn.textContent = 'Click again to tear up';
      return;
    }
    const label = [c.first, c.last].filter(Boolean).join(' ') || c.company;
    const idx = view.findIndex((x) => x.id === editingId);
    contacts = contacts.filter((x) => x.id !== editingId);
    persist(store.remove(c.id));
    dialog.close();
    toast(`Tore up the card for ${label}.`);
    target = Math.max(idx, 0);
    rebuild();
    stage.focus();
  });

  $('#btn-new').addEventListener('click', () => openEditor(null));

  // ---------- Reminders (server only, saved cards only) ----------
  // Each change is saved at once, apart from the card's own File It / Cancel. Messages stay in
  // the dialog because the toast sits behind an open one.
  const reminderForm = $('#reminder-form');
  const reminderError = $('#reminder-error');
  let reminderBusy = false;

  function openReminders(c) {
    reminderForm.reset();
    reminderForm.hidden = !c || store.mode !== 'server';
    reminderError.textContent = '';
    reminderBusy = false;
    $('#reminder-rows').textContent = '';
    if (reminderForm.hidden) return;
    $('#reminders-summary').textContent = 'Loading…';
    void loadReminders(c.id);
  }

  async function loadReminders(id) {
    let rows = null;
    try { rows = (await api('GET', `${API}/${encodeURIComponent(id)}/reminders`)).reminders; } catch { /* reported below */ }
    if (editingId !== id) return; // another card was opened meanwhile
    if (rows) return renderReminders(rows);
    $('#reminders-summary').textContent = '';
    reminderError.textContent = 'Couldn’t load the reminders. Close the card and try again.';
  }

  // The API stores due dates as text. The editor writes YYYY-MM-DD, due through the end of that
  // day; other clients may add a time, or text that isn't a date (shown as is, never overdue).
  function readDue(text) {
    const day = /^\d{4}-\d{2}-\d{2}$/.test(text);
    const date = new Date(day ? `${text}T00:00` : text);
    if (isNaN(date) || !/^\d{4}-\d{2}-\d{2}/.test(text)) return { label: text, overdue: false };
    const label = date.toLocaleString(undefined, day ? { dateStyle: 'medium' } : { dateStyle: 'medium', timeStyle: 'short' });
    return { label, overdue: date < (day ? new Date().setHours(0, 0, 0, 0) : Date.now()) };
  }

  function renderReminders(rows) {
    const open = rows.filter((r) => !r.completed);
    const late = countOverdue(rows);
    if (late !== (overdue.get(editingId) || 0)) { // keep the card on the desk in step
      if (late) overdue.set(editingId, late); else overdue.delete(editingId);
      rebuild(currentId());
    }
    $('#reminders-summary').textContent = !rows.length ? 'None yet.'
      : `${open.length} to do${late ? `, ${late} overdue` : ''}${rows.length > open.length ? `, ${rows.length - open.length} done` : ''}.`;
    $('#reminder-rows').replaceChildren(...rows.map((r) => {
      const due = readDue(r.due_date);
      const late = !r.completed && due.overdue;
      const item = el('li', `review-item reminder${late ? ' overdue' : ''}${r.completed ? ' done' : ''}`);
      const main = el('div', 'review-main');
      main.append(el('strong', '', r.title), el('div', 'review-note', `Due ${due.label}`));
      if (r.description) main.append(el('div', 'review-note', r.description));
      item.append(main);
      if (late || r.completed) item.append(el('span', 'review-badge', late ? 'Overdue' : 'Done'));

      const path = `/api/v1/reminders/${encodeURIComponent(r.id)}`;
      const button = (cls, text, onClick) => {
        const b = el('button', cls, text);
        b.type = 'button';
        b.setAttribute('aria-label', `${text}: ${r.title}`);
        b.addEventListener('click', () => onClick(b));
        return b;
      };
      const actions = el('div', 'reminder-actions');
      if (!r.completed) actions.append(button('btn', 'Mark done', () => changeReminder('POST', `${path}/complete`)));
      // Two clicks, like tearing up a card: there is no undo
      actions.append(button('btn danger', 'Delete', (b) => {
        if (b.classList.contains('armed')) return changeReminder('DELETE', path);
        b.classList.add('armed');
        b.textContent = 'Click again';
        b.setAttribute('aria-label', `Click again to delete: ${r.title}`);
      }));
      item.append(actions);
      return item;
    }));
  }

  // Returns whether the change was saved to the card that is still open.
  async function changeReminder(method, path, body) {
    if (reminderBusy) return false;
    const id = editingId;
    reminderBusy = true;
    reminderError.textContent = '';
    let failed = null;
    try { await api(method, path, body); } catch (err) { failed = err; }
    if (editingId !== id) return false;
    // After a 404 the list is out of date (deleted elsewhere), so reload that too
    if (!failed || failed.status === 404) await loadReminders(id);
    if (editingId !== id) return false;
    reminderBusy = false;
    if (failed) reminderError.textContent = 'That change didn’t save. Check your connection and try again.';
    // The pressed button is gone from the list; keep keyboard focus in the reminders
    if (!body && dialog.open && !reminderForm.contains(document.activeElement)) $('#reminders-title').focus();
    return !failed;
  }

  reminderForm.addEventListener('submit', async (e) => {
    e.preventDefault();
    const { reminder_title: title, reminder_due: due } = reminderForm.elements;
    if (!title.value.trim()) {
      reminderError.textContent = 'What should the reminder say?';
      title.focus();
      return;
    }
    const saved = await changeReminder('POST', `${API}/${encodeURIComponent(editingId)}/reminders`,
      { title: title.value.trim(), due_date: due.value });
    if (!saved) return;
    reminderForm.reset();
    title.focus();
  });

  // ---------- Import / export ----------
  let downloads = null;
  $('#btn-export').addEventListener('click', async () => {
    const data = JSON.stringify(contacts, null, 2);
    const filename = `rolodex-${new Date().toISOString().slice(0, 10)}.json`;
    if (downloads) {
      try {
        await downloads.save({ filename, data });
        toast(`Saved ${filename}.`);
      } catch (err) {
        if (err.code !== 'declined') toast('Couldn’t save the file here.');
      }
      return;
    }
    const blob = new Blob([data], { type: 'application/json' });
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(a.href), 1000);
  });

  $('#file-import').addEventListener('change', async (e) => {
    const file = e.target.files[0];
    e.target.value = '';
    if (!file) return;
    if (store.mode === 'server') return previewImport(file);
    if (!/\.json$/i.test(file.name)) return toast('CSV and vCard import needs the rolodex server.');
    try {
      const parsed = JSON.parse(await file.text());
      if (!Array.isArray(parsed)) throw new Error('Expected a list of contacts.');
      const incoming = parsed.map(normalize).filter(Boolean);
      const byId = new Map(contacts.map((c) => [c.id, c]));
      for (const c of incoming) byId.set(c.id, c);
      const added = byId.size - contacts.length;
      contacts = [...byId.values()];
      rebuild(currentId());
      persist(store.put(incoming));
      toast(`Imported ${incoming.length} card(s): ${added} new, ${incoming.length - added} updated.`);
    } catch (err) {
      toast('Couldn’t import that file. It must be a rolodex JSON export. ' + err.message);
    }
  });

  $('#btn-examples').addEventListener('click', () => {
    const examples = SAMPLE.map((c) => normalize({ ...c }));
    contacts = contacts.concat(examples);
    target = 0;
    rebuild();
    persist(store.put(examples, true));
  });
  $('#btn-first').addEventListener('click', () => openEditor(null));

  // ---------- Review import, duplicates and merge (server only) ----------
  // The server does the matching: preview, skip rules and merge rules live in app.py.
  // These dialogs show what it reports and send the user's choice back.
  const MERGE_FIELDS = ['name', 'phone', 'email', 'address', 'tags', 'notes', 'avatar', 'birthday', 'social', 'company', 'title'];
  let pendingImport = null; // file previewed in the import dialog; written only on confirm
  let mergePair = null;     // [a, b] server cards chosen for a merge

  const uploadOf = (file) => {
    const form = new FormData();
    form.append('file', file);
    return form;
  };

  // The JSON export uses the card shape (first/last), which the server reads as a name it doesn't have.
  // Convert those cards to the server's shape so they dedupe like any other import.
  async function shapeImportFile(file) {
    if (!/\.json$/i.test(file.name)) return file;
    const parsed = JSON.parse(await file.text());
    if (!Array.isArray(parsed)) throw new Error('Expected a list of cards.');
    const items = parsed.map((item) => {
      if (!item || typeof item !== 'object') return null;
      if ('first' in item || 'last' in item) {
        const c = normalize(item);
        return c ? { id: c.id, ...toServer(c) } : null;
      }
      return item;
    }).filter(Boolean);
    return new File([JSON.stringify(items)], file.name, { type: 'application/json' });
  }

  async function previewImport(file) {
    try {
      pendingImport = await shapeImportFile(file);
      const res = await fetch('/api/v1/import/preview', { method: 'POST', body: uploadOf(pendingImport) });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.error || 'Couldn’t read that file.');
      renderImportReview(data);
      $('#import-review').showModal();
    } catch (err) {
      pendingImport = null;
      toast(err instanceof SyntaxError ? 'That file isn’t valid JSON.' : err.message);
    }
  }

  function renderImportReview({ rows, counts }) {
    const willFile = counts.new + counts.possible;
    $('#import-summary').textContent = `${counts.total} in the file: ${counts.new} new, ${counts.possible} possibly on a card you have (filed), ${counts.skipped} already on your rolodex (skipped).`;
    const confirmBtn = $('#btn-import-confirm');
    confirmBtn.textContent = `File ${willFile}`;
    confirmBtn.disabled = willFile === 0;
    const labels = { new: 'New', possible: 'Check', skipped: 'Skipped' };
    const list = $('#import-rows');
    list.textContent = '';
    for (const row of rows) {
      const item = el('li', `review-item ${row.status}`);
      const main = el('div', 'review-main');
      main.append(el('strong', '', row.name || 'Unnamed'));
      const note = [row.phone, row.email, row.reason].filter(Boolean).join(' · ');
      if (note) main.append(el('div', 'review-note', note));
      item.append(main, el('span', 'review-badge', labels[row.status]));
      list.append(item);
    }
  }

  async function confirmImport() {
    if (!pendingImport) return;
    const btn = $('#btn-import-confirm');
    btn.disabled = true;
    try {
      const res = await fetch('/api/v1/import', { method: 'POST', body: uploadOf(pendingImport) });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.error || 'Import failed.');
      $('#import-review').close();
      await refreshServerCards();
      const skipped = data.skipped_duplicates ? `, skipped ${data.skipped_duplicates} already on your rolodex` : '';
      toast(`Filed ${data.new} new card(s)${skipped}.`);
    } catch (err) {
      toast(err.message);
    } finally {
      btn.disabled = false;
    }
  }

  async function refreshServerCards() {
    const rows = await api('GET', API);
    contacts = rows.map(fromServer).filter(Boolean);
    rebuild(currentId());
    void loadOverdue(); // a merge moves reminders between cards
  }

  async function openDuplicates() {
    try {
      renderDuplicates(await api('GET', '/api/v1/duplicates'));
      $('#duplicates-review').showModal();
    } catch {
      toast('Duplicate check failed.');
    }
  }

  function renderDuplicates(pairs, afterMerge = false) {
    $('#duplicates-summary').textContent = pairs.length
      ? `${pairs.length} ${pairs.length === 1 ? 'pair' : 'pairs'} may be the same person. Merging keeps the card you choose and fills its blanks from the other.`
      : afterMerge ? 'No possible duplicates left.' : 'No possible duplicates found.';
    const list = $('#duplicates-rows');
    list.textContent = '';
    for (const pair of pairs) {
      const [a, b] = pair.contacts;
      const item = el('li', 'review-item');
      const main = el('div', 'review-main');
      main.append(el('strong', '', `${a.name || 'Unnamed'} and ${b.name || 'Unnamed'}`));
      main.append(el('div', 'review-note', `${pair.reasons.join(', ') || 'similar'} · ${Math.round(pair.score * 100)}%`));
      const review = el('button', 'btn', 'Review merge');
      review.type = 'button';
      review.addEventListener('click', () => openMerge(a, b));
      item.append(main, review);
      list.append(item);
    }
  }

  function openMerge(a, b) {
    mergePair = [a, b];
    $('#merge-info').textContent = 'Choose the card to keep. Its details stay, blank fields are filled from the other, tags are combined and notes are appended.';
    const choices = $('#merge-choices');
    choices.textContent = '';
    [a, b].forEach((c, i) => {
      const option = el('label', 'merge-option');
      const radio = el('input');
      radio.type = 'radio';
      radio.name = 'keep';
      radio.value = String(i);
      radio.checked = i === 0;
      option.append(radio,
        el('strong', '', c.name || 'Unnamed'),
        el('div', 'review-note', [c.phone, c.email].filter(Boolean).join(' · ')),
        el('div', 'review-note', (c.tags || []).join(', ')));
      choices.append(option);
    });
    $('#merge-review').showModal();
  }

  async function confirmMerge() {
    if (!mergePair) return;
    const keep = Number($('#merge-choices input:checked')?.value ?? 0);
    const [primary, secondary] = keep === 0 ? mergePair : [mergePair[1], mergePair[0]];
    try {
      await api('POST', '/api/v1/merge', {
        primary_id: primary.id,
        secondary_id: secondary.id,
        keep_existing: true,
        fields: MERGE_FIELDS,
      });
      $('#merge-review').close();
      await refreshServerCards();
      if ($('#duplicates-review').open) renderDuplicates(await api('GET', '/api/v1/duplicates'), true);
      toast(`Merged into ${primary.name || 'a card'}.`);
    } catch {
      toast('Merge failed.');
    }
  }

  $('#btn-duplicates').addEventListener('click', openDuplicates);
  $('#btn-duplicates-close').addEventListener('click', () => $('#duplicates-review').close());
  $('#btn-import-confirm').addEventListener('click', confirmImport);
  $('#btn-import-cancel').addEventListener('click', () => $('#import-review').close());
  $('#btn-merge-confirm').addEventListener('click', confirmMerge);
  $('#btn-merge-cancel').addEventListener('click', () => $('#merge-review').close());
  // Every close path (buttons, X, Escape) clears the pending state and returns focus to the desk
  $('#import-review').addEventListener('close', () => {
    pendingImport = null;
    $('#file-import').value = '';
    stage.focus();
  });
  $('#duplicates-review').addEventListener('close', () => stage.focus());
  $('#merge-review').addEventListener('close', () => {
    mergePair = null;
    stage.focus();
  });

  // ---------- Toast ----------
  let toastTimer;
  function toast(msg) {
    const t = $('#toast');
    t.textContent = msg;
    t.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { t.hidden = true; }, 3200);
  }

  // ---------- Go ----------
  rebuild();
  lastTick = Math.round(pos);
  stage.focus({ preventScroll: true });
  connect().catch(useLocal);
  if (window.claude && window.claude.use) {
    window.claude.use('downloads').then((d) => {
      downloads = d;
      $('#btn-export').hidden = !d;
    });
  }
})();
