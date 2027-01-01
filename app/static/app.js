'use strict';
const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => [...r.querySelectorAll(s)];
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
const fmtSize = b => { b = b || 0; const u = ['o', 'Ko', 'Mo', 'Go', 'To']; let i = 0; while (b >= 1024 && i < 4) { b /= 1024; i++; } return (i > 2 ? b.toFixed(1) : Math.round(b)) + ' ' + u[i]; };
const fmtDur = s => { if (!s) return ''; const m = Math.round(s / 60); return m < 1 ? '< 1 min' : m < 60 ? m + ' min' : Math.floor(m / 60) + ' h ' + String(m % 60).padStart(2, '0'); };
// libelles des etats de job et des phases de l'agent
const STATUS = { queued: 'en attente', claimed: 'réservé', encoding: 'encodage', uploading: 'envoi', verifying: 'vérification', done: 'terminé', failed: 'échec', canceled: 'annulé', skipped: 'ignoré' };
const PHASE = { download: 'téléchargement', ready: 'prêt, attend le GPU', encode: 'encodage', check: 'contrôle', upload: 'envoi', 'en lecture': 'regardé dans Jellyfin, remplacé à la fin de la lecture' };
const stLabel = st => STATUS[st] || st;
// confirmation dans la boite de dialogue de l'application (au lieu de confirm() du navigateur)
const ask = (title, text, ok = 'Confirmer', danger = false) => dialog(`<h3>${title}</h3><p>${text}</p>`,
  [{ label: 'Annuler', value: false }, { label: ok, value: true, cls: danger ? 'danger' : 'primary' }]);

// Les onglets Séries et Films partagent la même grille : S.kind dit laquelle est affichée, chacune garde
// sa liste, sa sélection, son tri et sa recherche.
const S = { kind: 'movie', libs: { series: newLib('series'), movie: newLib('movie') }, tab: 'movies', hash: {}, settings: null, paused: false, sections: null };
const L = () => S.libs[S.kind];
const MOVIE = () => S.kind === 'movie';
function newLib(kind) { return { list: [], sel: new Set(), sort: loadSort(kind), search: '', arr: false, dirOk: true }; }
const SORT_STORE = { series: 'rr_sort', movie: 'rr_sort_movie' };

function loadSort(kind) {
  try { const v = JSON.parse(localStorage.getItem(SORT_STORE[kind])); if (v && v.key) return v; } catch (e) {}
  return { key: 'name', dir: 1 };
}
const SORTS = {
  name: (a, b) => a.name.localeCompare(b.name, 'fr', { numeric: true, sensitivity: 'base' }),
  size: (a, b) => a.size - b.size,
  episodes: (a, b) => a.episodes - b.episodes,
  avg: (a, b) => (a.size / (a.episodes || 1)) - (b.size / (b.episodes || 1)),
  todo_size: (a, b) => a.todo_size - b.todo_size,
  gain_est: (a, b) => (a.gain_est || 0) - (b.gain_est || 0),
  gain_pct: (a, b) => (a.gain_est || 0) / (a.size || 1) - (b.gain_est || 0) / (b.size || 1),
  todo: (a, b) => a.todo - b.todo,
  hevc_pct: (a, b) => (a.hevc / (a.episodes || 1)) - (b.hevc / (b.episodes || 1)),
  hevc: (a, b) => a.hevc - b.hevc,
  bad: (a, b) => a.bad - b.bad,
  height: (a, b) => (a.height || 0) - (b.height || 0),
  duration: (a, b) => (a.duration || 0) - (b.duration || 0),
  activity: (a, b) => (b.batch.running * 3 + b.batch.active + (b.scan ? 1 : 0)) - (a.batch.running * 3 + a.batch.active + (a.scan ? 1 : 0)),
  selected: (a, b) => (L().sel.has(b.name) ? 1 : 0) - (L().sel.has(a.name) ? 1 : 0),
};
// sens par defaut : alphabetique croissant, le reste du plus grand au plus petit
const DEFAULT_DIR = { name: 1, activity: 1, selected: 1 };
function sortList(list) {
  const so = L().sort, f = SORTS[so.key] || SORTS.name;
  const dirOf = d => (DEFAULT_DIR[so.key] ?? -1) * d;
  return [...list].sort((a, b) => dirOf(so.dir) * f(a, b) || SORTS.name(a, b));
}
function saveSort() { try { localStorage.setItem(SORT_STORE[S.kind], JSON.stringify(L().sort)); } catch (e) {} }

async function api(method, path, body) {
  const r = await fetch(path, { method, credentials: 'same-origin', headers: { 'X-Requested-With': 'reencode', 'Content-Type': 'application/json' }, body: body === undefined ? undefined : JSON.stringify(body) });
  if (r.status === 401 && path !== '/api/login') { showLogin(); throw new Error('non connecté'); }
  let data = {}; try { data = await r.json(); } catch (e) {}
  if (!r.ok) throw new Error(data.detail || ('erreur ' + r.status));
  return data;
}
const fmtEta = s => s == null ? '' : s < 90 ? 'moins de 2 min' : s < 3600 ? Math.round(s / 60) + ' min' : s < 48 * 3600 ? Math.floor(s / 3600) + ' h ' + String(Math.round(s % 3600 / 60)).padStart(2, '0') : Math.round(s / 86400) + ' jours';
function toast(msg, ms = 3500) { const t = $('#toast'); t.textContent = msg; t.hidden = false; clearTimeout(toast.t); toast.t = setTimeout(() => t.hidden = true, ms); }

// navigator.clipboard n'existe qu'en HTTPS ou sur localhost : en http://<ip>, copie par un champ temporaire hors ecran.
// Le champ va dans la fenetre ouverte s'il y en a une (hors d'elle, rien ne peut etre selectionne).
async function copyText(text) {
  if (!text) return false;
  if (window.isSecureContext && navigator.clipboard) {
    try { await navigator.clipboard.writeText(text); return true; } catch (e) {}
  }
  const back = document.activeElement, ta = document.createElement('textarea');
  ta.value = text; ta.readOnly = true; ta.style.cssText = 'position:fixed;top:0;left:-9999px';
  ($('dialog[open]') || document.body).appendChild(ta);
  ta.focus({ preventScroll: true }); ta.select();
  let ok = false;
  try { ok = document.execCommand('copy'); } catch (e) {}
  ta.remove(); back?.focus?.({ preventScroll: true });
  return ok;
}

// bouton avec « run » : agit sans fermer la fenetre
function dialog(html, buttons) {
  return new Promise(res => {
    $('#dlgBody').innerHTML = html;
    const box = $('#dlgActions'); box.innerHTML = '';
    for (const b of buttons) {
      const el = document.createElement('button'); el.className = 'btn ' + (b.cls || ''); el.textContent = b.label;
      el.onclick = () => { if (b.run) return b.run(el); $('#dlg').close(); res(b.value); }; box.appendChild(el);
    }
    $('#dlg').onclose = () => res(null);
    $('#dlg').showModal();
  });
}

// ------------------------------------------------------------------ connexion
function showLogin() { $('#app').hidden = true; $('#setup').hidden = true; $('#login').hidden = false; $('#lUser').focus(); }
$('#loginForm').onsubmit = async e => {
  e.preventDefault(); $('#lErr').textContent = '';
  try { await api('POST', '/api/login', { username: $('#lUser').value, password: $('#lPass').value }); $('#lPass').value = ''; await boot(); }
  catch (err) { $('#lErr').textContent = err.message; }
};
$('#logout').onclick = async () => { await api('POST', '/api/logout'); showLogin(); };

async function boot() {
  let st = null;
  try { st = await (await fetch('/api/setup', { credentials: 'same-origin' })).json(); } catch (e) {}
  if (st && st.version) $('#ver').textContent = 'v' + st.version;
  if (st && st.admin_needed) return openSetup(st);
  try { const me = await api('GET', '/api/me'); $('#who').textContent = me.user; if (me.version) $('#ver').textContent = 'v' + me.version; } catch (e) { return; }
  if (st && !st.done) return openSetup(st);
  $('#login').hidden = true; $('#setup').hidden = true; $('#app').hidden = false;
  show(S.tab); poll();
}

// ------------------------------------------------------------------ export / import de la configuration
async function exportConfig(sections, secrets) {
  const qs = new URLSearchParams({ sections: sections.join(','), secrets: secrets ? '1' : '0' });
  const r = await fetch('/api/settings/export?' + qs, { credentials: 'same-origin' });
  if (r.status === 401) { showLogin(); throw new Error('non connecté'); }
  if (!r.ok) throw new Error('export impossible (erreur ' + r.status + ')');
  const name = (/filename="([^"]+)"/.exec(r.headers.get('content-disposition') || '') || [])[1] || 'reencodearr-config.json';
  const data = await r.json();
  const url = URL.createObjectURL(new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' }));
  const a = document.createElement('a'); a.href = url; a.download = name; document.body.appendChild(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
  return Object.keys(data.sections).length;
}
function pickFile() {
  return new Promise(res => {
    const i = document.createElement('input'); i.type = 'file'; i.accept = '.json,application/json';
    i.onchange = () => res(i.files[0] || null); i.click();
  });
}
// Lit le fichier, montre les categories trouvees, applique celles cochees. Renvoie null si annule.
async function importConfig(file) {
  if (!file) return null;
  let data;
  try { data = JSON.parse(await file.text()); } catch (e) { throw new Error("ce fichier n'est pas un JSON valide"); }
  const info = await api('POST', '/api/settings/import', { data, dry_run: true });
  const when = info.exported_at ? ` le ${esc(info.exported_at.slice(0, 16).replace('T', ' à '))}` : '';
  const go = await dialog(`<h3>Importer la configuration</h3>
    <p class="hint">Fichier exporté${when}${info.hub_version ? ' depuis la version ' + esc(info.hub_version) : ''}. Les catégories cochées remplaceront les réglages actuels.</p>
    <div class="checks">${info.found.map(x => `<label class="row"><input type="checkbox" class="im_sec" value="${esc(x.id)}" checked> ${esc(x.label)}${x.secrets ? ' <small class="muted">(avec clés API)</small>' : ''}</label>`).join('')}</div>
    ${info.secrets_included ? '' : `<p class="hint">Ce fichier ne contient pas les clés API : celles déjà enregistrées sont gardées.</p>`}`,
    [{ label: 'Annuler', value: false }, { label: 'Importer', value: true, cls: 'primary' }]);
  if (!go) return null;
  const chosen = $$('.im_sec:checked').map(x => x.value);   // la boite est fermee mais son contenu est encore la
  if (!chosen.length) return null;
  return api('POST', '/api/settings/import', { data, sections: chosen });
}

// ------------------------------------------------------------------ assistant de premier lancement
// Affiche au premier acces (aucun compte) ou tant qu'il n'a pas ete termine ; l'etat est garde dans hub.db.
const W = { steps: [], i: 0, min: 0, s: null, restored: false };
const val = id => ($('#' + id) ? $('#' + id).value.trim() : '');
const testBtn = (svc, label) => `<div class="presets"><button class="btn small" type="button" data-test="${svc}">${label}</button></div><div class="test-res" id="res_${svc}"></div>`;
const STEPS = {
  admin: {
    label: 'Compte', skip: false,
    html: () => `<h2>Créer le compte administrateur</h2>
      <p class="hint">Bienvenue ! Ce compte protège l'interface. Il est enregistré dans <code>/data/hub.db</code> : l'assistant ne reviendra plus aux prochains démarrages.</p>
      <label>Utilisateur<input id="w_user" value="admin" autocomplete="username" required></label>
      <label>Mot de passe (8 caractères minimum)<input id="w_pw" type="password" autocomplete="new-password" required></label>
      <label>Confirmer le mot de passe<input id="w_pw2" type="password" autocomplete="new-password" required></label>`,
    async save() {
      if ($('#w_pw').value !== $('#w_pw2').value) throw new Error('les deux mots de passe ne correspondent pas');
      await api('POST', '/api/setup/admin', { username: val('w_user'), password: $('#w_pw').value });
      $('#who').textContent = val('w_user');
    },
  },
  restore: {
    label: 'Restaurer', skip: true,
    html: () => `<h2>Restaurer une configuration</h2>
      <p class="hint">Vous avez un fichier exporté depuis un autre hub Reencodearr (Paramètres → Sauvegarde de la configuration) ? Importez-le pour reprendre tous vos réglages d'un coup. Sinon, passez cette étape pour tout configurer à la main.</p>
      <div class="presets"><button class="btn small" type="button" id="w_restore">Choisir un fichier…</button></div><div class="test-res" id="res_restore"></div>`,
    async save() { return W.restored ? 'done' : null; },
  },
  sonarr: {
    label: 'Sonarr', skip: true,
    html: s => `<h2>Sonarr</h2>
      <p class="hint">Sert aux affiches des séries et, après « Supprimer les défectueux », à rescanner la série puis relancer la recherche. Clé API : Sonarr → Settings → General → Security.</p>
      <label>URL<input id="w_sn_url" placeholder="http://sonarr:8989" value="${esc(s.sonarr.url)}"></label>
      <label>Clé API<input id="w_sn_key" type="password" autocomplete="off" value="${esc(s.sonarr.api_key)}"></label>
      ${testBtn('sonarr', 'Tester la connexion')}`,
    body: () => ({ sonarr: { url: val('w_sn_url'), api_key: val('w_sn_key') } }),
    test: async () => { const r = await api('POST', '/api/settings/sonarr-test'); return `Sonarr ${r.version} : ${r.series} séries`; },
  },
  radarr: {
    label: 'Radarr', skip: true,
    html: s => `<h2>Radarr</h2>
      <p class="hint">Facultatif. Sert aux affiches des films (onglet Films) et, après « Supprimer les défectueux », à rescanner le film puis relancer sa recherche. Clé API : Radarr → Settings → General → Security.</p>
      <label>URL<input id="w_ra_url" placeholder="http://radarr:7878" value="${esc(s.radarr.url)}"></label>
      <label>Clé API<input id="w_ra_key" type="password" autocomplete="off" value="${esc(s.radarr.api_key)}"></label>
      ${testBtn('radarr', 'Tester la connexion')}`,
    body: () => ({ radarr: { url: val('w_ra_url'), api_key: val('w_ra_key') } }),
    test: async () => { const r = await api('POST', '/api/settings/radarr-test'); return `Radarr ${r.version} : ${r.movies} films`; },
  },
  posters: {
    label: 'Affiches', skip: true,
    html: s => `<h2>Affiches (TMDB / OMDb)</h2>
      <p class="hint">Utilisées quand Sonarr ou le dossier de la série n'ont pas d'affiche. Clé TMDB : themoviedb.org → Paramètres → API (clé v3 ou jeton de lecture v4).</p>
      <label>Clé TMDB<input id="w_tm_key" type="password" autocomplete="off" value="${esc(s.posters.tmdb_key)}"></label>
      <label>Clé OMDb (facultatif)<input id="w_om_key" type="password" autocomplete="off" value="${esc(s.posters.omdb_key)}" placeholder="omdbapi.com/apikey.aspx"></label>
      <label>Langue<input id="w_po_lang" value="${esc(s.posters.language)}" placeholder="fr-FR"></label>
      ${testBtn('posters', 'Tester les clés')}`,
    body: () => ({ posters: { tmdb_key: val('w_tm_key'), omdb_key: val('w_om_key'), language: val('w_po_lang') || 'fr-FR' } }),
    test: async () => { const r = await api('POST', '/api/settings/posters-test'); return Object.entries(r).map(([k, v]) => k.toUpperCase() + ' ' + v).join(' · '); },
  },
  network: {
    label: 'Réseau', skip: true,
    html: s => `<h2>Adresse du hub</h2>
      <p class="hint">Adresse que les agents d'encodage (GPU) utilisent pour joindre ce hub. Elle est proposée d'après l'adresse de cette page.</p>
      <label>URL publique<input id="w_pub" placeholder="http://adresse-du-hub:8095" value="${esc(s.public_url || location.origin)}"></label>`,
    body: () => ({ public_url: val('w_pub').replace(/\/+$/, '') }),
  },
  done: {
    label: 'Terminé', skip: false,
    html: s => {
      const line = (ok, txt) => `<li>${ok ? '✓' : '—'} ${txt}</li>`;
      return `<h2>C'est prêt</h2>
      <ul class="recap">
        ${line(s.sonarr.url && s.sonarr.api_key, 'Sonarr' + (s.sonarr.url ? ' : ' + esc(s.sonarr.url) : ' non configuré'))}
        ${line(s.radarr.url && s.radarr.api_key, 'Radarr' + (s.radarr.url ? ' : ' + esc(s.radarr.url) : ' non configuré'))}
        ${line(s.posters.tmdb_key || s.posters.omdb_key, 'Affiches : ' + ([s.posters.tmdb_key && 'TMDB', s.posters.omdb_key && 'OMDb'].filter(Boolean).join(' + ') || 'aucune clé'))}
        ${line(s.public_url, 'Adresse du hub : ' + esc(s.public_url || 'non renseignée'))}
      </ul>
      <p class="hint">Tout reste modifiable dans l'onglet Paramètres, qui permet aussi de relancer cet assistant. Prochaine étape : ajouter un host d'encodage dans l'onglet Hosts.</p>`;
    },
    async save() { await api('POST', '/api/setup/finish'); },
  },
};

async function openSetup(st) {
  W.steps = (st.admin_needed ? ['admin'] : []).concat(['restore', 'sonarr', 'radarr', 'posters', 'network', 'done']);
  W.i = 0; W.min = 0; W.restored = false;
  W.s = st.admin_needed ? null : (await api('GET', '/api/settings')).settings;
  $('#login').hidden = true; $('#app').hidden = true; $('#setup').hidden = false;
  renderStep();
}
function renderStep() {
  const key = W.steps[W.i], st = STEPS[key];
  $('#setupSteps').innerHTML = W.steps.map((k, n) => `<li class="${n === W.i ? 'on' : n < W.i ? 'ok' : ''}">${n + 1}. ${STEPS[k].label}</li>`).join('');
  $('#setupBody').innerHTML = st.html(W.s);
  $('#setupErr').textContent = '';
  $('#setupBack').hidden = W.i <= W.min;
  $('#setupSkip').hidden = !st.skip;
  $('#setupNext').textContent = key === 'done' ? 'Ouvrir Reencodearr' : key === 'admin' ? 'Créer le compte' : 'Enregistrer et continuer';
  const first = $('#setupBody input'); if (first) first.focus();
}
async function saveStep() {
  const st = STEPS[W.steps[W.i]];
  let jump = null;
  if (st.save) jump = await st.save();
  else if (st.body) await api('PUT', '/api/settings', st.body());
  W.s = (await api('GET', '/api/settings')).settings;
  return jump;
}
$('#setupForm').onsubmit = async e => {
  e.preventDefault(); $('#setupErr').textContent = '';
  const key = W.steps[W.i];
  try {
    const jump = await saveStep();
    if (key === 'done') { $('#setup').hidden = true; return boot(); }
    if (key === 'admin') W.min = W.i + 1;   // le compte existe : on ne revient plus sur cette etape
    W.i = jump ? W.steps.indexOf(jump) : W.i + 1; renderStep();
  } catch (err) { $('#setupErr').textContent = err.message; }
};
$('#setupSkip').onclick = () => { W.i++; renderStep(); };
$('#setupBack').onclick = () => { if (W.i > W.min) { W.i--; renderStep(); } };
$('#setupBody').onclick = async e => {
  if (e.target.id === 'w_restore') {
    const out = $('#res_restore'); out.className = 'test-res'; out.textContent = '';
    try {
      const r = await importConfig(await pickFile()); if (!r) return;
      W.restored = true; W.s = (await api('GET', '/api/settings')).settings;
      out.textContent = `Importé : ${r.found.filter(x => r.applied.includes(x.id)).map(x => x.label).join(', ')}. « Enregistrer et continuer » mène au récapitulatif.`;
      out.classList.add('ok');
    } catch (err) { out.textContent = err.message; out.classList.add('ko'); }
    return;
  }
  const svc = e.target.dataset.test; if (!svc) return;
  const out = $('#res_' + svc); out.className = 'test-res'; out.textContent = 'Test en cours…';
  try {
    await api('PUT', '/api/settings', STEPS[svc].body());
    out.textContent = await STEPS[svc].test(); out.classList.add('ok');
  } catch (err) { out.textContent = err.message; out.classList.add('ko'); }
};

// ------------------------------------------------------------------ onglets
$$('#tabs button').forEach(b => b.onclick = () => show(b.dataset.tab));
const isLib = tab => tab === 'series' || tab === 'movies';
function show(tab) {
  S.tab = tab;
  $$('#tabs button').forEach(b => b.classList.toggle('on', b.dataset.tab === tab));
  for (const t of ['library', 'queue', 'failures', 'hosts', 'stats', 'logs', 'settings']) $('#tab-' + t).hidden = t !== (isLib(tab) ? 'library' : tab);
  if (isLib(tab)) setKind(tab === 'movies' ? 'movie' : 'series');
  if (tab === 'settings') loadSettings(true);
  if (tab === 'stats') loadStats();
  poll(true);
}
// Bascule la grille entre séries et films : textes de la barre d'outils, tri, recherche.
function setKind(kind) {
  if (S.kind !== kind) { L().search = $('#search').value; S.kind = kind; S.hash.library = ''; }
  const m = MOVIE(), arr = m ? 'Radarr' : 'Sonarr';
  $('#search').value = L().search;
  $('#search').placeholder = m ? 'Rechercher un film…' : 'Rechercher une série…';
  $$('#sortKey option').forEach(o => {
    o.hidden = !!o.dataset.kind && o.dataset.kind !== kind;
    if (o.dataset[kind]) o.textContent = o.dataset[kind];
  });
  if ($(`#sortKey option[value="${L().sort.key}"]`).hidden) L().sort = { key: 'name', dir: 1 };
  $('#sortKey').value = L().sort.key; $('#sortDir').textContent = L().sort.dir === 1 ? '↓' : '↑';
  $('[data-act="unmonitor"]').textContent = 'Arrêter le suivi ' + arr;
  $('[data-act="unmonitor"]').title = m ? 'Désactive le suivi Radarr des films entièrement encodés' : 'Désactive le suivi Sonarr des séries entièrement encodées';
  renderGrid();
}
let timer = null;
function poll(now) {
  clearTimeout(timer);
  const run = async () => {
    if (document.hidden && !now) { timer = setTimeout(run, 4000); return; }
    try {
      if (isLib(S.tab)) await loadLibrary();
      if (S.tab === 'queue') await loadQueue();
      if (S.tab === 'failures') await loadFailures();
      if (S.tab === 'hosts') await loadHosts();
      if (S.tab === 'stats') await loadStats();
      if (S.tab === 'logs' && $('#logLive').checked) await loadLogs();
      await loadBadge();
    } catch (e) {}
    timer = setTimeout(run, 3000);
  };
  run();
}
async function loadBadge() {
  const d = await api('GET', '/api/status'); S.queued = d.queued; S.paused = d.paused; S.failures = d.failures;
  $('#qCount').textContent = S.queued || '';
  $('#fCount').textContent = S.failures || '';
  const al = (d.alerts || []).map(a => `<div>⚠ ${esc(a)}</div>`).join('');
  if ($('#alerts').innerHTML !== al) { $('#alerts').innerHTML = al; $('#alerts').hidden = !al; }
  $('#fCount').title = S.failures ? S.failures + ' échec(s) à traiter' : '';
  $('#qCount').title = S.paused ? 'File en pause' : '';
}

// ------------------------------------------------------------------ séries et films
async function loadSpace() {
  try {
    const v = await api('GET', '/api/space');
    $('#spaceInfo').innerHTML = v.disks.map(d => `<span class="${d.pct >= v.alert_pct ? 'warn-txt' : ''}" title="${esc(d.label)} : ${fmtSize(d.total - d.free)} utilisés sur ${fmtSize(d.total)}">💾 ${esc(d.label)} ${Math.round(d.pct)} % plein (${fmtSize(d.free)} libres)</span>`).join(' · ')
      + ` · ${fmtSize(v.saved)} gagnés · ≈ ${fmtSize(v.left)} encore à gagner` + (v.eta_s ? ` · tout traité dans ${fmtEta(v.eta_s)} au rythme actuel` : '');
  } catch (e) { /* hub ancien ou disque absent : rien a afficher */ }
}
async function loadLibrary() {
  loadSpace();
  const kind = S.kind, m = kind === 'movie';
  const d = await api('GET', m ? '/api/movies' : '/api/series');
  if (kind !== S.kind) return;            // onglet change pendant la requete
  const lib = L(), list = m ? d.movies : d.series;
  S.paused = d.paused; S.queued = d.queued; lib.arr = m ? d.radarr : d.sonarr; lib.dirOk = m ? d.dir_ok : true;
  const h = kind + JSON.stringify(list);
  lib.list = list;
  if (S.hash.library !== h) { S.hash.library = h; renderGrid(); }
}
function tileState(s) {
  const b = s.batch;
  if (b.active > 0) return `<span class="spin"></span>${b.done}/${b.total}${b.failed ? ` <span class="warn">⚠${b.failed}</span>` : ''}`;
  if (s.scan) return `<span class="spin"></span>scan ${s.scan[0]}/${s.scan[1]}`;
  if (s.pending_probe) return `<span class="spin"></span>analyse…`;
  if (b.total > 0) return `<span class="${b.failed ? 'warn' : 'ok'}">${b.failed ? '⚠' : '✓'}</span> ${b.done}/${b.total}${b.failed ? ` (${b.failed} échec)` : ''}`;
  if (s.hevc === s.episodes && s.episodes) return `<span class="ok">✓ ${MOVIE() && s.episodes === 1 ? 'en HEVC' : 'tout en HEVC'}</span>`;
  return '';
}
const filtered = () => { const q = $('#search').value.trim().toLowerCase(); return L().list.filter(s => !q || s.name.toLowerCase().includes(q)); };
function emptyText() {
  if (!MOVIE()) return 'Aucune série trouvée dans le dossier de la bibliothèque.';
  return L().dirOk ? 'Aucun film trouvé dans le dossier des films (un sous-dossier ou un fichier vidéo par film).'
    : 'Le dossier des films n\'est pas monté : ajoutez le volume <code>/movies</code> au conteneur (variable MOVIES_DIR pour un autre chemin).';
}
// Infos d'une tuile : par épisodes pour une série, par fichier (codec, définition, durée) pour un film.
function tileInfo(s) {
  if (!MOVIE()) return `<div class="meta">${s.episodes} épisode${s.episodes > 1 ? 's' : ''} · ${fmtSize(s.size)}</div>
        <div class="bar ${s.batch.running ? 'run' : ''}"><i style="width:${s.episodes ? Math.round(100 * s.hevc / s.episodes) : 0}%"></i></div>
        <div class="meta">${s.hevc}/${s.episodes} en HEVC (H.265)${s.todo ? ` · reste ${fmtSize(s.todo_size)}` : ''}</div>
        ${s.gain_est ? `<div class="meta" title="Estimation d'après les fichiers déjà réencodés ; rien n'est mis en file automatiquement">≈ ${fmtSize(s.gain_est)} à gagner</div>` : ''}
        ${s.mode === 'never' ? '<div class="badge" title="Jamais réencodé : rien n\'est mis en file, l\'original est toujours gardé">🔒 jamais réencoder</div>' : s.mode === 'high' ? '<div class="meta" title="Encodé avec une qualité plus haute">★ qualité haute</div>' : ''}
        ${s.bad ? `<div class="badge">⚠ ${s.bad} épisode${s.bad > 1 ? 's' : ''} défectueux</div>` : ''}
        <button class="more" data-more="${esc(s.name)}">Détails des épisodes</button>`;
  const hevc = s.episodes && s.hevc === s.episodes, tech = [s.codec ? esc(s.codec.toUpperCase()) : '', s.height ? s.height + 'p' : '', fmtDur(s.duration)].filter(Boolean).join(' · ');
  return `<div class="meta">${fmtSize(s.size)}${tech ? ' · ' + tech : ''}</div>
        <div class="bar ${s.batch.running ? 'run' : ''}"><i style="width:${s.episodes ? Math.round(100 * s.hevc / s.episodes) : 0}%"></i></div>
        <div class="meta">${s.pending_probe ? 'analyse en cours' : hevc ? 'En HEVC (H.265)' : s.todo ? `À encoder · ${fmtSize(s.todo_size)}` : 'Déjà dans un codec moderne'}${s.episodes > 1 ? ` · ${s.hevc}/${s.episodes} fichiers en HEVC` : ''}</div>
        ${s.gain_est ? `<div class="meta" title="Estimation d'après les fichiers déjà réencodés ; rien n'est mis en file automatiquement">≈ ${fmtSize(s.gain_est)} à gagner</div>` : ''}
        ${s.mode === 'never' ? '<div class="badge" title="Jamais réencodé : rien n\'est mis en file, l\'original est toujours gardé">🔒 jamais réencoder</div>' : s.mode === 'high' ? '<div class="meta" title="Encodé avec une qualité plus haute">★ qualité haute</div>' : ''}
        ${s.bad ? `<div class="badge">⚠ ${s.episodes > 1 ? s.bad + ' fichier' + (s.bad > 1 ? 's' : '') + ' défectueux' : 'fichier défectueux'}</div>` : ''}
        <button class="more" data-more="${esc(s.name)}">Détails du ${s.episodes > 1 ? 'film (' + s.episodes + ' fichiers)' : 'fichier'}</button>`;
}
function renderGrid() {
  const lib = L(), list = sortList(filtered()), kq = MOVIE() ? '?kind=movie' : '';
  $('#empty').hidden = lib.list.length > 0; $('#empty').innerHTML = emptyText();
  const tot = lib.list.reduce((a, s) => (a.size += s.size, a.todo += s.todo_size, a.gain += s.gain_est || 0, a), { size: 0, todo: 0, gain: 0 });
  $('#libInfo').textContent = lib.list.length ? `${lib.list.length} ${MOVIE() ? 'film' : 'série'}${lib.list.length > 1 ? 's' : ''} · ${fmtSize(tot.size)}${tot.todo ? ' · ' + fmtSize(tot.todo) + ' à encoder' : ''}${tot.gain ? ' · ≈ ' + fmtSize(tot.gain) + ' à gagner' : ''}` : '';
  if (!list.length && lib.list.length) { $('#grid').innerHTML = `<div class="empty wide">Aucun résultat pour « ${esc($('#search').value.trim())} ».</div>`; updateSel(); return; }
  $('#grid').innerHTML = list.map(s => `<div class="tile ${lib.sel.has(s.name) ? 'sel' : ''}" data-n="${esc(s.name)}">
      <div class="poster"><span>${esc(s.name.trim()[0] || '?').toUpperCase()}</span>
        <img loading="lazy" src="/api/poster/${encodeURIComponent(s.name)}${kq}" alt="">
        <div class="state"><span class="chk">${lib.sel.has(s.name) ? '✓' : ''}</span>${tileState(s)}</div></div>
      <div class="info"><div class="name">${esc(s.name)}</div>
        ${tileInfo(s)}</div></div>`).join('');
  updateSel();
}
$('#grid').onclick = e => {
  const more = e.target.closest('[data-more]');
  if (more) { e.stopPropagation(); return openEpisodes(more.dataset.more); }
  const t = e.target.closest('.tile'); if (!t) return;
  const sel = L().sel, n = t.dataset.n; sel.has(n) ? sel.delete(n) : sel.add(n);
  t.classList.toggle('sel'); $('.chk', t).textContent = sel.has(n) ? '✓' : ''; updateSel();
};
// affiche introuvable : l'image est retiree, la lettre reste (ecoute en capture : 'error' ne remonte pas)
$('#grid').addEventListener('error', e => { if (e.target.tagName === 'IMG') e.target.remove(); }, true);
$('#search').oninput = renderGrid;
$('#dupBtn').onclick = () => openDuplicates().catch(e => toast(e.message));
$('#sortKey').onchange = () => { L().sort = { key: $('#sortKey').value, dir: 1 }; $('#sortDir').textContent = '↓'; saveSort(); renderGrid(); };
$('#sortDir').onclick = () => { L().sort.dir *= -1; $('#sortDir').textContent = L().sort.dir === 1 ? '↓' : '↑'; saveSort(); renderGrid(); };
$('#selAll').onclick = () => { filtered().forEach(s => L().sel.add(s.name)); renderGrid(); };
$('#selNone').onclick = $('#selNone2').onclick = () => { L().sel.clear(); renderGrid(); };
function updateSel() {
  const n = L().sel.size;
  const pl = n > 1 ? 's' : '';
  $('#selCount').textContent = MOVIE() ? `${n} film${pl} sélectionné${pl}` : `${n} série${pl} sélectionnée${pl}`;
  $('#selbar').hidden = !n;
}
$$('[data-act]').forEach(b => b.onclick = () => action(b.dataset.act));

async function action(act) {
  const names = [...L().sel]; if (!names.length) return;
  const m = MOVIE(), kind = S.kind, arr = m ? 'Radarr' : 'Sonarr', arrOk = L().arr;
  const what = m ? `${names.length} film(s)` : `${names.length} série(s)`, unit = m ? 'fichier(s)' : 'épisode(s)';
  const send = extra => api('POST', '/api/actions', { action: act, series: names, kind, ...extra });
  const list = `<p class="hint">${names.map(esc).slice(0, 12).join(', ')}${names.length > 12 ? '…' : ''}</p>`;
  try {
    if (act === 'scan') {
      const lv = await dialog(`<h3>Scanner ${what}</h3>${list}
        <p><b>Rapide</b> : relit entièrement chaque fichier sans le décoder. Détecte les zones à zéro, les conteneurs cassés et le contenu manquant. Peu de CPU.</p>
        <p><b>Complet</b> : décode aussi la vidéo. Beaucoup plus long.</p>`,
        [{ label: 'Annuler', value: null }, { label: 'Complet', value: 'full' }, { label: 'Rapide', value: 'quick', cls: 'primary' }]);
      if (!lv) return;
      const r = await send({ level: lv }); toast(r.queued + ` ${unit} en cours de scan`);
    } else if (act === 'encode') {
      const ok = await dialog(`<h3>Encoder ${what} en HEVC</h3>${list}
        <p>Les fichiers déjà en HEVC, défectueux ou déjà en file sont ignorés. Chaque ${m ? 'film' : 'épisode'} validé remplace l'original selon vos paramètres.</p>
        <label class="row"><input type="checkbox" id="rb"> Réessayer aussi les ${m ? 'films' : 'épisodes'} en échec</label>`,
        [{ label: 'Annuler', value: null }, { label: 'Mettre en file', value: true, cls: 'primary' }]);
      if (!ok) return;
      const r = await send({ retry_bad: $('#rb').checked });
      toast(`${r.enqueued} en file · ${r.already_hevc} déjà HEVC · ${r.already_modern} AV1/VP9 ignorés · ${r.skipped_compact} déjà compacts · ${r.skipped_bad} défectueux ignorés · ${r.already_queued} déjà en file${r.never ? ` · ${r.never} marqué(s) « jamais »` : ""}${r.held ? ` · ${r.held} abîmé(s) suivi(s) par Leanarr` : ''}`, 6000);
    } else if (act === 'cancel') {
      if (!await ask(`Annuler les encodages de ${what}`, `Les fichiers en file et en cours d'encodage pour ${m ? 'ces films' : 'ces séries'} sont retirés de la file.`, 'Annuler les encodages', true)) return;
      const r = await send({}); toast(r.canceled + ` ${unit} retiré(s) de la file`);
    } else if (act === 'unmonitor') {
      if (!arrOk) { toast(`${arr} n'est pas configuré (Paramètres)`); return; }
      const ok = await dialog(`<h3>Arrêter le suivi ${arr}</h3>${list}
        <p>Seul${m ? 's les films <b>entièrement encodés</b>' : 'es les séries <b>entièrement encodées</b>'} (plus rien à traiter, aucun fichier défectueux) sont désactivé${m ? 's' : 'es'} dans ${arr} : il ne téléchargera plus de remplacement ni de mise à niveau. Les autres sont laissé${m ? 's' : 'es'} tel${m ? 's' : 'les'} quel${m ? 's' : 'les'}.</p>`,
        [{ label: 'Annuler', value: null }, { label: 'Désactiver le suivi', value: true, cls: 'primary' }]);
      if (!ok) return;
      const r = await send({});
      const inc = Object.entries(r.incomplete), e = m ? '' : 'e';
      toast(`${r.done.length} désactivé${e}(s) · ${r.already.length} déjà non suivi${e}(s)` + (inc.length ? ` · ${inc.length} pas terminé${e}(s) (${inc.slice(0, 2).map(([n, w]) => n + ' : ' + w).join(' ; ')})` : '') + (r.missing.length ? ` · ${r.missing.length} absent${e}(s) de ${arr}` : '') + (Object.keys(r.errors).length ? ` · ${Object.keys(r.errors).length} erreur(s)` : ''), 9000);
    } else if (act === 'hand_over') {
      const ok = await dialog(`<h3>Confier les fichiers défectueux à Leanarr</h3>${list}
        <p>Ils sont ajoutés à la liste que Leanarr consulte : il choisit une autre version et la remplace. Rien n'est retiré d'ici là, et le hub contrôle ensuite le nouveau fichier.</p>`,
        [{ label: 'Annuler', value: null }, { label: 'Confier à Leanarr', value: true, cls: 'primary' }]);
      if (!ok) return;
      const r = await send({});
      toast(r.reported ? `${r.reported} fichier(s) confié(s) à Leanarr (suivi dans l'onglet Échecs)` : 'Aucun fichier défectueux dans cette sélection', 6000);
    }
    loadLibrary();
  } catch (e) { toast('Erreur : ' + e.message, 6000); }
}

async function openDuplicates() {
  const d = await api('GET', '/api/duplicates');
  const why = { 'fichiers identiques (meme taille et meme duree)': 'mêmes taille et durée', 'meme film en plusieurs fichiers ou dossiers': 'même film' };
  const body = d.groups.length ? d.groups.map(g => `<tr class="dup-head"><td colspan="5"><b>${esc(g.group)}</b> · ${esc(why[g.reason] || g.reason.replace('present plusieurs fois', 'en plusieurs fichiers'))} · ${fmtSize(g.wasted)} en trop</td></tr>` +
    g.files.map(f => `<tr><td>${esc(f.name)}</td><td>${fmtSize(f.size)}</td><td>${esc(f.codec || '—')}${f.height ? ' ' + f.height + 'p' : ''}</td><td>${fmtDur(f.duration)}</td><td></td></tr>`).join('')).join('')
    : '<tr><td colspan="5">Aucun doublon trouvé.</td></tr>';
  await dialog(`<h3>Doublons probables</h3><p class="hint">${d.groups.length} groupe(s), ${fmtSize(d.wasted)} occupés par les copies les moins grosses. Liste seulement : rien n'est supprimé ni déplacé, à vous de décider. Un groupe peut être un faux doublon (épisode double, version longue) : chacun dit pourquoi il est là.</p>
    <table class="tbl"><tr><th>Fichier</th><th>Taille</th><th>Codec</th><th>Durée</th><th></th></tr>${body}</table>`, [{ label: 'Fermer', value: true }]);
}
async function openEpisodes(name) {
  const m = MOVIE();
  const d = await api('GET', m ? '/api/movies/' + encodeURIComponent(name) + '/files' : '/api/series/' + encodeURIComponent(name) + '/episodes');
  const rows = (m ? d.files : d.episodes).map(e => `<tr><td>${esc(e.file)}</td><td>${fmtSize(e.size)}</td><td>${e.gain_est ? '≈ ' + fmtSize(e.gain_est) : ''}</td><td>${esc(e.codec || '—')}${e.height ? ' ' + e.height + 'p' : ''}</td><td>${fmtDur(e.duration)}</td>
    <td>${e.job ? `<span class="st ${esc(e.job.status)}">${esc(stLabel(e.job.status))}${e.job.status === 'encoding' ? ' ' + Math.round(e.job.progress) + '%' : ''}</span>` : ''}</td>
    <td>${e.issues.map(i => `<div class="ep-issue">⚠ ${esc(i)}</div>`).join('')}</td></tr>`).join('');
  const modeSel = `<label class="row">Traitement <select id="grpMode">${[['', 'normal'], ['high', 'qualité haute (fichier un peu plus gros)'], ['never', 'jamais réencoder (l\'original est toujours gardé)']].map(([v, l]) => `<option value="${v}" ${(d.mode || '') === v ? 'selected' : ''}>${l}</option>`).join('')}</select></label>`;
  setTimeout(() => { const sel = $('#grpMode'); if (sel) sel.onchange = async () => {
    try { const r = await api('PUT', '/api/groups/mode', { name, movie: m, mode: sel.value }); toast('Enregistré' + (r.removed ? ` · ${r.removed} fichier(s) retiré(s) de la file` : '')); loadLibrary(); } catch (e) { toast('Erreur : ' + e.message, 6000); }
  }; }, 0);
  await dialog(`<h3>${esc(name)}</h3>${modeSel}<table class="tbl"><tr><th>Fichier</th><th>Taille</th><th title="Estimation">À gagner</th><th>Codec</th><th>Durée</th><th>Encodage</th><th>Problèmes</th></tr>${rows}</table>`, [{ label: 'Fermer', value: true }]);
}

// ------------------------------------------------------------------ file d'attente
async function loadQueue() {
  const d = await api('GET', '/api/queue');
  S.paused = d.paused; S.queued = d.queued;
  $('#pauseBtn').textContent = S.paused ? 'Reprendre la file' : 'Mettre en pause';
  const act = d.jobs.filter(j => ['queued', 'claimed', 'encoding', 'uploading', 'verifying'].includes(j.status)).length;
  const busy = d.jobs.filter(j => ['claimed', 'encoding', 'uploading', 'verifying'].includes(j.status)).length;
  $('#queueInfo').classList.toggle('ok-txt', S.paused && !busy);
  $('#queueInfo').textContent = S.paused ? (busy ? `File en pause : ${busy} fichier(s) encore en cours, attendez leur fin avant une maintenance.`
    : 'File en pause et plus rien en cours : maintenance possible (sauvegarde, mise à jour, redémarrage).') : act + ' fichier(s) en cours ou en attente' + (act && d.eta_s ? ` · fin estimée dans ${fmtEta(d.eta_s)} au rythme des 6 dernières heures` : '');
  const hold = d.disks && d.disks.hold;
  if (hold && !S.paused) $('#queueInfo').textContent += ` · File retenue : ${hold}`;
  if (S.paused && d.trials) { $('#queueInfo').textContent = `File en pause, sauf ${d.trials} essai(s) demandé(s) qui attend(ent) un GPU libre.`; $('#queueInfo').classList.remove('ok-txt'); }
  loadRequests().catch(() => {});
  const bs = d.by_series || [];
  $('#queueSeries').innerHTML = bs.length > 1 || (bs.length && bs[0].n > 1) ? `<details><summary>Par série et film : ${fmtSize(d.gain_est)} à gagner environ (−${Math.round(100 * (1 - d.ratio))} % mesuré)</summary><table class="tbl"><tr><th>Série / film</th><th>Fichiers</th><th>Reste</th><th>À gagner (estimé)</th><th>Terminé dans</th></tr>${bs.map(x => `<tr><td>${x.movie ? '🎬 ' : ''}${esc(x.series)}</td><td>${x.n}</td><td>${fmtSize(x.remaining)}</td><td>${fmtSize(x.gain_est)}</td><td>${x.eta_s ? fmtEta(x.eta_s) : '—'}</td></tr>`).join('')}</table></details>` : '';
  const h = JSON.stringify(d.jobs); if (S.hash.queue === h) return; S.hash.queue = h;
  $('#queueTbl').innerHTML = '<tr><th>Série / film</th><th>Fichier</th><th>État</th><th>Progression</th><th>Host / GPU</th><th>Taille</th><th></th></tr>' +
    (d.jobs.length ? '' : '<tr class="empty-row"><td colspan="7">La file est vide. Sélectionnez des séries ou des films, puis « Encoder en HEVC ».</td></tr>') +
    d.jobs.map(j => `<tr><td>${j.kind === 'movie' ? '<span class="kind" title="Film">🎬</span> ' : ''}${esc(j.series)}</td><td>${esc(j.file)}</td>
      <td><span class="st ${esc(j.status)}">${esc(stLabel(j.status))}</span>${j.phase && (['claimed', 'encoding', 'uploading'].includes(j.status) || j.phase === 'en lecture') ? ` <small class="muted">${PHASE[j.phase] !== stLabel(j.status) ? esc(PHASE[j.phase] || j.phase) + ' ' : ''}${esc(j.speed)}</small>` : ''}${j.error ? `<div class="ep-issue">${esc(j.error)}</div>` : ''}</td>
      <td>${['encoding', 'uploading', 'claimed', 'verifying'].includes(j.status) ? `<div class="bar run" title="${Math.round(j.progress)} %"><i style="width:${j.progress}%"></i></div>${j.status === 'encoding' && j.started && j.progress > 3 ? `<small class="muted">reste ~${fmtEta((Date.now() / 1000 - j.started) * (100 - j.progress) / j.progress)}</small>` : ''}` : ''}</td>
      <td>${j.host ? esc(j.host) + ' · ' + (j.gpu === 'cpu' ? 'CPU' : 'GPU ' + esc(j.gpu)) : ''}</td>
      <td>${fmtSize(j.in_size)}${j.out_size ? ' → ' + fmtSize(j.out_size) : ''}</td>
      <td><div class="row-acts">${j.status === 'queued' ? `<button class="btn small" data-prio="${j.id}" title="Passe ce fichier en tête de la file d'attente">Prioriser</button><button class="btn small" data-force="${j.id}" title="Le lance tout de suite : si aucun GPU n'est libre, l'encodage le moins avancé est interrompu et remis en file juste derrière">Forcer</button>${S.paused ? `<button class="btn small" data-try="${j.id}" title="Encode ce seul fichier ; la file reste en pause pour tous les autres">Essayer</button>` : ''}` : ''}${['queued', 'claimed', 'encoding', 'uploading'].includes(j.status) ? `<button class="btn small" data-cancel="${j.id}">Annuler</button>` : ''}${['failed', 'canceled', 'skipped'].includes(j.status) ? `<button class="btn small" data-retry="${j.id}">Relancer</button>` : ''}</div></td></tr>`).join('');
}
// Demandes de réencodage des outils tiers (cle ecriture) : rien ne part en file sans « Accepter »
async function loadRequests() {
  const d = await api('GET', '/api/requests');
  const h = JSON.stringify(d); if (S.hash.requests === h) return; S.hash.requests = h;
  const pend = d.requests.filter(r => r.status === 'pending');
  const done = d.requests.filter(r => r.status !== 'pending').slice(0, 10);
  const when = t => t ? new Date(t).toLocaleString('fr-FR', { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' }) : '';
  const file = p => esc(p.split('/').pop());
  $('#queueRequests').innerHTML = !d.requests.length ? '' : `<div class="card"><h3>Demandes des outils tiers${pend.length ? ` : ${pend.length} en attente` : ''}</h3>
    ${pend.length ? `<table class="tbl"><tr><th>Série / film</th><th>Fichier</th><th>Source</th><th>Reçue</th><th></th></tr>${pend.map(r => `<tr><td>${esc(r.title || '')}</td><td>${file(r.path)}</td><td>${esc(r.source)} ${r.arrId}</td><td>${when(r.createdAt)}</td><td><div class="row-acts"><button class="btn small primary" data-req-ok="${r.id}">Accepter</button><button class="btn small" data-req-no="${r.id}">Refuser</button></div></td></tr>`).join('')}</table>` : '<p class="muted">Aucune demande en attente.</p>'}
    ${done.length ? `<details><summary>Dernières demandes traitées</summary><table class="tbl">${done.map(r => `<tr><td>${esc(r.title || '')}</td><td>${file(r.path)}</td><td>${r.status === 'accepted' ? 'acceptée' + (r.job ? ' · ' + esc(stLabel(r.job.status)) : '') : 'refusée'}${r.note ? ` <small class="muted">${esc(r.note)}</small>` : ''}</td><td>${when(r.decidedAt)}</td></tr>`).join('')}</table></details>` : ''}
    <p class="hint">Un outil tiers (clé d'API écriture) propose de réencoder ces fichiers au lieu de les retélécharger. « Accepter » les met en file comme d'habitude.</p></div>`;
}
$('#queueRequests').onclick = async e => {
  const { reqOk: a, reqNo: n } = e.target.dataset;
  if (!a && !n) return;
  try {
    await api('POST', `/api/requests/${a || n}/${a ? 'accept' : 'reject'}`);
    toast(a ? 'Demande acceptée : fichier mis en file' : 'Demande refusée');
  } catch (err) { toast('Erreur : ' + err.message, 6000); }
  S.hash.requests = ''; S.hash.queue = ''; loadQueue();
};
$('#queueTbl').onclick = async e => {
  const { cancel: c, retry: r, prio: p, force: f, try: t } = e.target.dataset;
  try {
    if (t) { await api('POST', `/api/jobs/${t}/try`); toast('Essai lancé : ce seul fichier sera encodé, la file reste en pause.', 5000); }
    if (c) await api('POST', `/api/jobs/${c}/cancel`);
    if (r) await api('POST', `/api/jobs/${r}/retry`);
    if (p || f) {
      const res = await api('POST', `/api/jobs/${p || f}/prioritize`, { force: !!f });
      toast(res.paused ? 'En tête de file, mais la file est en pause : reprenez-la pour le lancer.'
        : res.preempted ? 'Lancement forcé : un encodage en cours est interrompu et remis en file juste derrière.'
        : f ? 'Lancement forcé : il sera pris par le prochain GPU libre.' : 'Mis en tête de la file d\'attente.', 5000);
    }
    S.hash.queue = ''; loadQueue();
  } catch (err) { toast(err.message); }
};
async function openQuality(id) {
  const d = await api('GET', '/api/quality');
  const j = id ? d.jobs.find(x => x.id === id) : null;
  if (j) {
    const imgs = [1, 2, 3].filter(i => j.captures.includes('o' + i + '.jpg')).map(i => `<div class="cmp"><figure><img src="/api/quality/${j.id}/o${i}.jpg" alt=""><figcaption>Original</figcaption></figure><figure><img src="/api/quality/${j.id}/e${i}.jpg" alt=""><figcaption>Réencodé</figcaption></figure></div>`).join('');
    const back = await dialog(`<h3>${esc(j.series)}</h3><p>${esc(j.file)} · VMAF <b>${j.vmaf.toFixed(1)}</b>${d.min_score && j.vmaf < d.min_score ? ' <span class="warn-txt">(sous le minimum ' + d.min_score + ')</span>' : ''} · ${fmtSize(j.in_size)}${j.out_size ? ' → ' + fmtSize(j.out_size) : ''}</p>${imgs || '<p class="muted">Pas d\'image pour ce fichier (mesuré avant la version 1.40.0).</p>'}`, [{ label: 'Retour', value: true }, { label: 'Fermer', value: false }]);
    if (back) return openQuality();
    return;
  }
  const rows = d.jobs.map(x => `<tr data-q="${x.id}" class="${x.captures.length ? 'click' : ''}"><td>${esc(x.series)}</td><td>${esc(x.file)}</td><td class="${d.min_score && x.vmaf < d.min_score ? 'warn-txt' : ''}">${x.vmaf.toFixed(1)}</td><td>${x.finished ? new Date(x.finished * 1000).toLocaleString('fr-FR', { dateStyle: 'short', timeStyle: 'short' }) : ''}</td><td>${x.captures.length ? '<button class="btn small" data-cmp="' + x.id + '">avant / après</button>' : ''}</td></tr>`).join('') || '<tr><td colspan="5">Aucune mesure pour l\'instant.</td></tr>';
  setTimeout(() => document.querySelectorAll('[data-cmp]').forEach(b => b.onclick = () => { $('#dlg').close(); setTimeout(() => openQuality(+b.dataset.cmp), 0); }), 0);
  await dialog(`<h3>Contrôle de qualité (VMAF)</h3><p class="hint">${d.every === 1 ? 'Chaque fichier' : d.every ? 'Un fichier sur ' + d.every : 'Aucun fichier'} est comparé à son original avant le remplacement (environ 93 et plus : différence invisible). Un fichier mal noté est réencodé une fois en meilleure qualité, puis l'original est gardé. Les images avant / après (un fichier mesuré sur 20 au moins, et tous les mal notés) sont gardées 30 jours.</p><table class="tbl"><tr><th>Série / film</th><th>Fichier</th><th>VMAF</th><th>Date</th><th></th></tr>${rows}</table>`, [{ label: 'Fermer', value: true }]);
}
async function openOriginals() {
  const d = await api('GET', '/api/originals');
  const when = t => new Date(t * 1000).toLocaleString('fr-FR', { dateStyle: 'short', timeStyle: 'short' });
  const rows = d.files.map(x => `<tr><td>${esc(x.group)}</td><td>${esc(x.file)}</td><td>${fmtSize(x.size)}</td><td>${x.stuck ? '<span class="warn-txt">gardé : remplaçant introuvable</span>' : x.until ? when(x.until) : 'jamais'}</td><td><button class="btn small" data-orig="${x.id}">Remettre</button></td></tr>`).join('') || '<tr><td colspan="5">Aucun original gardé.</td></tr>';
  setTimeout(() => document.querySelectorAll('[data-orig]').forEach(b => b.onclick = () => {
    const f = d.files.find(x => x.id === +b.dataset.orig);
    $('#dlg').close();
    setTimeout(async () => {
      try {
        if (!await ask("Remettre l'original", `<b>${esc(f.file)}</b> reprend sa place et la version réencodée est supprimée.`, "Remettre l'original", true)) return;
        await api('POST', `/api/originals/${f.id}/restore`); toast('Original remis en place');
      } catch (e) { toast('Erreur : ' + e.message, 6000); }
    }, 0);
  }), 0);
  await dialog(`<h3>Originaux gardés</h3><p class="hint">${d.n} fichier(s), ${fmtSize(d.size)}.${d.low ? ' <span class="warn-txt">Place insuffisante : les nouveaux originaux ne sont plus gardés.</span>' : ''}${d.n > d.files.length ? ' Les ' + d.files.length + ' plus récents sont affichés.' : ''}</p><table class="tbl"><tr><th>Série / film</th><th>Fichier</th><th>Taille</th><th>Effacé le</th><th></th></tr>${rows}</table>`, [{ label: 'Fermer', value: true }]);
}
$('#qualBtn').onclick = () => openQuality().catch(e => toast(e.message));
$('#pauseBtn').onclick = async () => { await api('PUT', '/api/settings', { paused: !S.paused }); S.hash.queue = ''; loadQueue(); };

// ------------------------------------------------------------------ échecs
async function loadFailures() {
  loadDamaged().catch(() => {});
  const d = await api('GET', '/api/failures');
  S.failGroups = d.groups;
  $('#failRetryAll').hidden = !d.groups.some(g => g.jobs.some(j => j.exists));
  $('#failInfo').textContent = d.total ? `${d.total} fichier${d.total > 1 ? 's' : ''} en échec, regroupé${d.total > 1 ? 's' : ''} par cause.` : '';
  const h = JSON.stringify(d.groups); if (S.hash.failures === h) return; S.hash.failures = h;
  const fd = t => t ? new Date(t * 1000).toLocaleString('fr-FR', { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' }) : '';
  $('#failList').innerHTML = d.total ? d.groups.map(g => `<div class="card fail-group">
      <div class="fail-head"><h3>${esc(g.label)} <span class="pill warn">${g.jobs.length}</span></h3>
        <div class="row-acts">${g.cause === 'damaged' ? (n => n ? `<button class="btn small primary" data-fredl="${esc(g.cause)}" title="Leanarr choisit une autre version et la remplace. Rien n'est retiré d'ici là.">Confier ${n > 1 ? 'les ' + n + ' ' : ''}à Leanarr</button>` : '')(g.jobs.filter(j => j.exists).length) : (n => n ? `<button class="btn small primary" data-fretry="${esc(g.cause)}">Relancer${n > 1 ? ' les ' + n : ''}</button>` : '')(g.jobs.filter(j => j.exists).length)}
        <button class="btn small" data-fdismiss="${esc(g.cause)}" title="Retire ces fichiers de l'onglet Échecs sans les relancer (ils restent marqués défectueux)">Écarter</button></div></div>
      <p class="hint">${esc(g.hint)}</p>
      <table class="tbl"><tr><th>Série / film</th><th>Fichier</th><th>Message</th><th>Host / GPU</th><th>Date</th><th></th></tr>
      ${g.jobs.map(j => `<tr><td>${j.kind === 'movie' ? '<span class="kind" title="Film">🎬</span> ' : ''}${esc(j.series)}</td>
        <td>${esc(j.file)}${j.exists ? '' : ' <small class="muted">(fichier disparu)</small>'}</td>
        <td><div class="ep-issue">${esc(j.error)}</div><small class="muted">${j.attempts} tentative${j.attempts > 1 ? 's' : ''} · <a href="#" data-flog="${j.id}">journal</a></small></td>
        <td>${j.host ? esc(j.host) + (j.gpu ? ' · ' + (j.gpu === 'cpu' ? 'CPU' : 'GPU ' + esc(j.gpu)) : '') : ''}</td>
        <td>${fd(j.finished)}</td>
        <td><div class="row-acts">${j.exists && g.cause === 'damaged' ? `<button class="btn small" data-fredl-one="${j.id}">Confier à Leanarr</button>` : ''}${j.exists ? `<button class="btn small" data-fretry-one="${j.id}" ${g.cause === 'damaged' ? 'title="Encoder quand même cette source abîmée"' : ''}>Relancer</button>` : ''}<button class="btn small" data-fdismiss-one="${j.id}">Écarter</button></div></td></tr>`).join('')}
      </table></div>`).join('') : '<p class="muted empty-row">Aucun échec à traiter.</p>';
}
const DMG = { open: 'à remplacer', replacing: 'Leanarr s\'en occupe', checking: 'contrôle en cours' };
async function loadDamaged() {
  const d = await api('GET', '/api/damaged');
  const h = JSON.stringify(d); if (S.hash.damaged === h) return; S.hash.damaged = h;
  const fd = t => t ? new Date(t).toLocaleString('fr-FR', { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' }) : '';
  const lib = d.library, left = lib.total - lib.checked;
  $('#damagedList').innerHTML = `<div class="card"><h3>Fichiers abîmés suivis par Leanarr <span class="pill${d.items.length ? ' warn' : ''}">${d.items.length}</span></h3>
    <p class="hint">Leanarr consulte cette liste, choisit une autre version et la remplace. Le hub contrôle ensuite le nouveau fichier. ${left > 0 ? `Recherche des fichiers troués : ${lib.checked} sur ${lib.total} vérifiés.` : `Recherche des fichiers troués : les ${lib.total} fichiers sont vérifiés.`}</p>
    ${d.items.length ? `<table class="tbl"><tr><th>Série / film</th><th>Fichier</th><th>Défaut</th><th>État</th><th>Repéré</th><th></th></tr>${d.items.map(x => `<tr><td>${x.type === 'movie' ? '<span class="kind" title="Film">🎬</span> ' : ''}${esc(x.title)}</td><td>${esc(x.path.split('/').pop())}</td><td><div class="ep-issue">${esc(x.detail)}</div></td>
      <td>${esc(DMG[x.status] || x.status)}${x.status === 'replacing' && x.holdUntil ? ` <small class="muted">jusqu'au ${fd(x.holdUntil)}</small>` : ''}${x.lastCheck ? `<br><small class="muted">dernier contrôle : ${esc(x.lastCheck.detail)}</small>` : ''}</td>
      <td>${fd(x.foundAt)}</td><td><button class="btn small" data-dmg-ignore="${x.id}" title="Fausse alerte : le fichier n'est plus signalé à Leanarr tant qu'il ne change pas">Retirer</button></td></tr>`).join('')}</table>` : ''}</div>`
    + (d.holds.length ? `<div class="card"><h3>Titres en réparation <span class="pill">${d.holds.length}</span></h3>
    <p class="hint">Un problème a été signalé sur ces titres et un autre outil s'en occupe. Ils ne sont pas réencodés d'ici là, et le hub contrôle le fichier de remplacement.</p>
    <table class="tbl"><tr><th>Série / film</th><th>Fichier</th><th>Problème</th><th>État</th><th></th></tr>${d.holds.map(x => `<tr><td>${x.type === 'movie' ? '<span class="kind" title="Film">🎬</span> ' : ''}${esc(x.title)}</td><td>${esc(x.path.split('/').pop())}</td><td>${esc(x.reason || '')}</td>
      <td>${x.status === 'checking' ? 'contrôle en cours' : 'réparation en cours'}${x.holdUntil ? ` <small class="muted">jusqu'au ${fd(x.holdUntil)}</small>` : ''}${x.lastCheck ? `<br><small class="muted">dernier contrôle : ${esc(x.lastCheck.detail)}</small>` : ''}</td>
      <td><button class="btn small" data-hold-release="${x.id}" title="Le fichier pourra de nouveau être réencodé">Libérer</button></td></tr>`).join('')}</table></div>` : '');
}
$('#damagedList').onclick = async e => {
  const id = e.target.dataset.dmgIgnore, hold = e.target.dataset.holdRelease;
  if (!id && !hold) return;
  try { await api('POST', hold ? `/api/holds/${hold}/release` : `/api/damaged/${id}/ignore`); toast('Retiré de la liste'); } catch (err) { toast('Erreur : ' + err.message, 6000); }
  S.hash.damaged = ''; loadDamaged().catch(() => {});
};
async function failAct(kind, ids) {
  if (!ids.length) return;
  try {
    if (kind === 'retry') {
      const r = await api('POST', '/api/failures/retry', { ids, front: $('#failFront').checked });
      toast(`${r.retried} fichier${r.retried > 1 ? 's' : ''} remis en file${r.retried < ids.length ? ` (${ids.length - r.retried} impossible${ids.length - r.retried > 1 ? 's' : ''} : fichier disparu, déjà en file ou suivi par Leanarr)` : ''}${r.paused ? '. La file est en pause : reprenez-la pour les lancer.' : '.'}`, 6000);
    } else if (kind === 'hand_over') {
      const r = await api('POST', '/api/failures/hand_over', { ids });
      S.hash.damaged = '';
      toast(`${r.reported} fichier${r.reported > 1 ? 's' : ''} confié${r.reported > 1 ? 's' : ''} à Leanarr.${r.reported < ids.length ? ` ${ids.length - r.reported} non trouvé(s) dans la bibliothèque.` : ''}`, 6000);
    } else {
      const r = await api('POST', '/api/failures/dismiss', { ids });
      toast(`${r.dismissed} échec${r.dismissed > 1 ? 's' : ''} écarté${r.dismissed > 1 ? 's' : ''}.`);
    }
  } catch (err) { toast(err.message); }
  S.hash.failures = ''; await loadFailures(); loadBadge();
}
const failIds = cause => ((S.failGroups || []).find(g => g.cause === cause) || { jobs: [] }).jobs;
$('#failList').onclick = async e => {
  const t = e.target.dataset;
  if (t.flog) { e.preventDefault(); show('logs'); $('#logSearch').value = 'job ' + t.flog + ' '; $('#logSearch').dispatchEvent(new Event('input')); return; }
  if (t.fretryOne) return failAct('retry', [+t.fretryOne]);
  if (t.fredl || t.fredlOne) {
    const ids = t.fredlOne ? [+t.fredlOne] : failIds(t.fredl).filter(j => j.exists).map(j => j.id);
    return failAct('hand_over', ids);
  }
  if (t.fdismissOne) return failAct('dismiss', [+t.fdismissOne]);
  if (t.fretry) return failAct('retry', failIds(t.fretry).filter(j => j.exists).map(j => j.id));
  if (t.fdismiss) {
    const n = failIds(t.fdismiss).length;
    if (n > 1 && !await dialog(`<h3>Écarter ${n} échecs ?</h3><p>Ils disparaissent de cet onglet sans être relancés. Les fichiers restent marqués défectueux dans la bibliothèque, et vous pourrez toujours les encoder de nouveau depuis la bibliothèque.</p>`,
      [{ label: 'Annuler', value: false }, { label: 'Écarter', value: true, cls: 'primary' }])) return;
    return failAct('dismiss', failIds(t.fdismiss).map(j => j.id));
  }
};
$('#failRetryAll').onclick = () => failAct('retry', (S.failGroups || []).flatMap(g => g.jobs.filter(j => j.exists).map(j => j.id)));

// ------------------------------------------------------------------ hosts
async function loadHosts() {
  const d = await api('GET', '/api/hosts'); S.hosts = d.hosts; const h = JSON.stringify(d.hosts);
  if (S.hash.hosts === h) return; S.hash.hosts = h;
  if (document.activeElement && document.activeElement.closest('#hostList') && document.activeElement.type === 'checkbox') return;
  $('#hostList').innerHTML = d.hosts.length ? d.hosts.map(hs => `<div class="host" data-id="${esc(hs.id)}">
    <h3 class="host-head"><span class="dot ${hostState(hs).cls}" title="${esc(hostState(hs).title)}"></span>${esc(hs.name)}<span class="grow"></span>
      <span class="hstate ${hostState(hs).cls}" title="${esc(hostState(hs).title)}">${esc(hostState(hs).label)}</span>
      <label class="sort small-row"><input type="checkbox" data-enabled ${hs.enabled ? 'checked' : ''}> actif</label></h3>
    <div class="muted">${hs.online ? 'en ligne' : '<span class="warn-txt">hors ligne</span>' + (hs.last_seen ? ' (dernier contact ' + esc(agoText(hs.last_seen)) + ')' : '')} · ${esc(hs.platform || '')} · agent ${esc(hs.agent_version || '?')}${hs.update && hs.update.late ? ' <span class="warn-txt" title="Toujours sur une ancienne version depuis plus de 2 h">⚠ en retard (' + esc(hs.update.latest) + ' disponible)</span>' : ''} ${hs.reusable_key ? ' · machine non persistante' : ''} ${hs.nvenc !== null || !(hs.qsv || hs.vaapi || hs.amf) ? ` · NVENC ${hs.nvenc ? 'oui' : '<span class="warn-txt">ne fonctionne pas</span>'}` : ''}${hs.qsv ? ' · Quick Sync oui' : ''}${hs.vaapi ? ' · VAAPI oui' : ''}${hs.amf ? ' · AMD AMF oui' : ''}</div>${hs.nvenc === false && hs.nvenc_error ? `<div class="ep-issue">⚠ ${esc(hs.nvenc_error)} — les GPU NVIDIA de ce host ne reçoivent aucun épisode.</div>` : ''}
    ${hs.gpus.map(g => `<label class="gpu"><input type="checkbox" data-gpu="${esc(g.id)}" ${hs.gpus_enabled.includes(String(g.id)) ? 'checked' : ''}>
      <span><b>${g.id === 'cpu' ? 'CPU' : g.id === 'qsv' ? 'GPU Intel' : g.id === 'vaapi' ? 'GPU VAAPI' : g.id === 'amf' ? 'GPU AMD' : 'GPU ' + esc(g.id)}</b> ${esc(g.name)}${g.mem_total ? `<small>${esc(g.mem_used)}/${esc(g.mem_total)} Mo de VRAM utilisés</small>` : g.id === 'qsv' ? '<small>encodage matériel Intel (HEVC hevc_qsv)</small>' : g.id === 'vaapi' ? '<small>encodage matériel (HEVC hevc_vaapi)</small>' : g.id === 'amf' ? '<small>encodage matériel AMD (HEVC hevc_amf)</small>' : '<small>encodage logiciel : lent, à éviter sauf besoin</small>'}
      ${hs.running.filter(r => String(r.gpu) === String(g.id)).map(r => `<small>▶ ${esc(r.series)} — ${esc(r.file)} (${Math.round(r.progress)} %, ${esc(PHASE[r.phase] || r.phase)})</small>`).join('')}</span></label>`).join('')}
    ${hostUpdate(hs)}
    ${hostPolicy(hs)}
    ${hs.idle_why && !hs.waiting ? `<div class="muted">⏳ Pas de travail pour l'instant (${esc(hs.idle_why)})</div>` : ''}
    ${hostWake(hs)}
    ${hs.token_pending ? `<div class="muted">🔑 Nouveau jeton prêt : l'agent le prendra au prochain signe de vie${hs.agent_version && !/^(1\.(1[1-9]|[2-9]\d)|[2-9])/.test(hs.agent_version) ? ' (agent 1.11.0 ou plus récent nécessaire : mettez-le à jour)' : ''}.</div>` : hs.token_rotated ? `<div class="hint">Jeton renouvelé le ${new Date(hs.token_rotated * 1000).toLocaleDateString('fr-FR')}.</div>` : ''}
    <div class="host-acts"><button class="btn small danger" data-del>Retirer ce host</button><button class="btn small" data-pol>Réglages du host</button><button class="btn small" data-rot title="Donne un nouveau jeton à l'agent ; l'ancien est refusé 10 minutes après qu'il l'a pris">Renouveler le jeton</button>${hs.update.outdated && !hs.update.updating ? `<button class="btn small" data-upd ${hs.online ? '' : 'disabled title="host hors ligne"'}>Mettre à jour l'agent (${esc(hs.agent_version)} → ${esc(hs.update.latest)})</button>` : ''}</div></div>`).join('') : '<div class="empty">Aucun host. Cliquez sur « Ajouter un host ».</div>';
}
const HW = ['cpu', 'qsv', 'vaapi', 'amf'];
function agoText(t) {
  const s = Math.max(0, Date.now() / 1000 - t);
  if (s < 90) return 'il y a ' + Math.round(s) + ' s';
  if (s < 5400) return 'il y a ' + Math.round(s / 60) + ' min';
  if (s < 172800) return 'il y a ' + Math.round(s / 3600) + ' h';
  return 'le ' + new Date(t * 1000).toLocaleDateString('fr-FR');
}
// Etat du host en un mot, comme une pastille de couleur : hors ligne (gris), au travail (bleu), disponible (vert),
// en pause ou sans GPU utilisable (orange)
function hostState(hs) {
  const w = hs.wake;
  if (!hs.online && w && w.etat === 'veille') return { cls: 'off', label: 'En veille', title: 'PC endormi par le service de réveil' + (w.auto ? ' : il est réveillé dès que la file a du travail pour lui' : ' ; case de réveil décochée : la file ne l\'allume pas') };
  if (!hs.online && w && w.waking) return { cls: 'work', label: 'Réveil en cours', title: 'PC tout juste réveillé : l\'agent reprend contact' };
  if (!hs.online && w && w.etat === 'reveil') return { cls: 'work', label: 'Réveil en cours', title: 'le service de réveil allume le PC' + (w.why ? ' (' + w.why + ')' : '') };
  if (!hs.online && w && w.etat === 'echec') return { cls: 'warn', label: 'Réveil en échec', title: 'le PC n\'a pas répondu au réveil après 3 min' };
  if (!hs.online) return { cls: 'off', label: 'Hors ligne', title: 'aucun signe de vie de l\'agent' + (hs.last_seen ? ' depuis ' + new Date(hs.last_seen * 1000).toLocaleString('fr-FR') : '') };
  if (hs.update.updating || hs.update.draining) return { cls: 'work', label: 'Mise à jour', title: hs.update.updating ? 'mise à jour de l\'agent en cours' : 'finit ses fichiers, puis se met à jour (' + hs.update.latest + ')' };
  if (hs.running.length && /^jeu en cours/.test(hs.waiting || '')) return { cls: 'warn', label: 'En pause (jeu)', title: hs.waiting + ' : encodage suspendu, il reprend après le jeu' };
  if (/^carte utilisee/.test(hs.waiting || '')) return { cls: 'warn', label: 'Carte laissée', title: hs.waiting + ' : l\'agent reprend dès qu\'elle est libre' };
  if (hs.running.length) return { cls: 'work', label: 'Au travail', title: hs.running.length + ' encodage(s) en cours' };
  if (!hs.enabled) return { cls: 'warn', label: 'Désactivé', title: 'case « actif » décochée : aucun épisode envoyé' };
  if (hs.waiting) return { cls: 'warn', label: 'En pause', title: hs.waiting };
  const usable = hs.gpus_enabled.filter(g => !(hs.nvenc === false && !HW.includes(String(g))));
  if (!usable.length) return { cls: 'warn', label: hs.nvenc === false ? 'GPU en panne' : 'Aucun GPU coché', title: hs.nvenc === false ? (hs.nvenc_error || 'NVENC ne fonctionne pas') : 'aucun GPU coché pour ce host' };
  return { cls: 'on', label: 'Disponible', title: 'en ligne, prêt à encoder' };
}
function policyText(p) {
  const t = [];
  if (p.hours) t.push('de ' + p.hours.replace('-', ' à ') + (p.weekend_all_day ? ', toute la journée le week-end' : ''));
  if (p.ac_only) t.push('sur secteur');
  if (p.idle_only) t.push(`PC verrouillé ou inutilisé depuis ${p.idle_minutes} min`);
  if (p.max_temp) t.push(`sous ${p.max_temp} °C`);
  if (p.low_priority) t.push('priorité basse');
  if (p.game_pause !== false) t.push('pause pendant les jeux');
  if (p.vmaf_here === false) t.push('qualité contrôlée par le hub');
  return t;
}
function limitsText(p) {
  const t = [];
  if (p.remote) t.push('à distance');
  if (p.gpu_share_mb) t.push(`laisse la carte à un autre programme au-delà de ${p.gpu_share_mb} Mo`);
  if (p.max_source_gb) t.push(`fichiers de ${p.max_source_gb} Go maximum`);
  if (p.max_height) t.push(`définition ${p.max_height}p maximum`);
  return t.length ? `<div class="muted">${esc(t.join(' · '))}</div>` : '';
}
function hostDirect(hs) {
  const p = hs.policy || {}, d = hs.direct || {};
  if (!p.series_root && !p.movies_root) return '';
  return `<div class="muted">Lecture directe des médias${d.used ? ` : ${d.used} fichier${d.used > 1 ? 's' : ''} lu${d.used > 1 ? 's' : ''} sur le partage` : ''}${d.fallback ? `, ${d.fallback} téléchargé${d.fallback > 1 ? 's' : ''} depuis le hub` : ''}</div>`
    + (d.why && d.fallback ? `<div class="hint">Dernier repli : ${esc(d.why)}</div>` : '');
}
function hostPolicy(hs) {
  const p = hs.policy || {}, t = policyText(p), c = hs.conditions || {};
  if (!t.length) return (hs.waiting ? `<div class="warn-txt">⏸ ${esc(hs.waiting)}</div>` : '') + limitsText(p) + hostDirect(hs);
  const unknown = [p.ac_only && c.ac === null && 'secteur', p.idle_only && c.user === null && 'utilisation du PC', p.max_temp && c.temp === null && 'température'].filter(Boolean);
  return `<div class="muted">Travaille seulement ${esc(t.join(' · '))}${p.interrupt ? '' : ' (un encodage commencé va à son terme)'}${c.temp != null ? ` · ${esc(c.temp)} °C` : ''}</div>`
    + (!hs.policy_supported && hs.agent_version ? `<div class="ep-issue">⚠ Agent ${esc(hs.agent_version)} : ces conditions demandent l'agent 1.8.0 ou plus récent. Mettez-le à jour.</div>` : '')
    + (hs.waiting ? `<div class="warn-txt">⏸ En attente : ${esc(hs.waiting)}</div>` : '')
    + (unknown.length ? `<div class="hint">Non détectable sur cette machine, donc ignoré : ${esc(unknown.join(', '))}.</div>` : '')
    + limitsText(p) + hostDirect(hs);
}
async function editPolicy(hs) {
  const p = hs.policy || {};
  const ok = await dialog(`<h3>Réglages du host ${esc(hs.name)}</h3>
    <h4>Conditions de travail</h4>
    <p class="hint">Pour les PC de bureau et les portables : le host ne prend un fichier que si toutes les conditions cochées sont remplies.</p>
    <div class="form">
    <label class="sort"><input type="checkbox" id="p_ac" ${p.ac_only ? 'checked' : ''}> Seulement sur secteur (pas sur batterie)</label>
    <label class="sort"><input type="checkbox" id="p_idle" ${p.idle_only ? 'checked' : ''}> Seulement quand le PC est verrouillé, sans session ouverte, ou inutilisé depuis
      <input id="p_idle_min" type="number" min="1" max="240" value="${esc(p.idle_minutes || 10)}" style="width:5em"> min</label>
    <label>Plage horaire (vide = toute la journée) <input id="p_hours" placeholder="18:00-08:00" value="${esc(p.hours || '')}"></label>
    <label class="sort"><input type="checkbox" id="p_we" ${p.weekend_all_day !== false ? 'checked' : ''}> Toute la journée le samedi et le dimanche</label>
    <label>Température maximale en °C (0 = pas de limite) <input id="p_temp" type="number" min="0" max="110" value="${esc(p.max_temp || 0)}"></label>
    <label class="sort"><input type="checkbox" id="p_int" ${p.interrupt !== false ? 'checked' : ''}> Rendre le fichier en cours dès qu'une condition n'est plus remplie (il repart en file sans tentative perdue)</label>
    <label class="sort"><input type="checkbox" id="p_low" ${p.low_priority ? 'checked' : ''}> ffmpeg en priorité basse (le PC reste fluide pour son utilisateur)</label>
    <label class="sort"><input type="checkbox" id="p_game" ${p.game_pause !== false ? 'checked' : ''}> Pause pendant les jeux : l'encodage en cours est suspendu sur place (carte libérée, rien de perdu) et reprend 1 min 30 après le jeu (agent 1.17.0)</label>
    <label class="sort"><input type="checkbox" id="p_vmaf" ${p.vmaf_here !== false ? 'checked' : ''}> Contrôler la qualité sur ce PC : la note VMAF est mesurée sur son processeur, en priorité basse, pendant que la carte encode le fichier suivant. Décochée, le hub s'en charge (agent 1.20.0)</label>
    <label>Autres programmes à traiter comme des jeux <input id="p_games" placeholder="eldenring.exe, cs2.exe" value="${esc(p.games || '')}" style="max-width:24em"></label>
    <label>Laisser la carte NVIDIA à un autre programme qui y occupe plus de (Mo, 0 = ne pas surveiller) <input id="p_share" type="number" min="0" max="100000" step="100" value="${esc(p.gpu_share_mb || 0)}"></label>
    <p class="hint">L'encodage en cours est arrêté pour libérer la mémoire, puis refait du début quand la carte est libre (agent 1.18.0).</p>
    </div>
    <p class="hint">La température n'interrompt jamais un encodage : elle retarde seulement le suivant, jusqu'à 5 °C sous la limite.</p>
    <h4>Fichiers pris</h4>
    <p class="hint">Pour un PC à distance ou modeste : les fichiers trop gros restent aux autres hosts.</p>
    <div class="form">
    <label>Taille maximale d'une source en Go (0 = pas de limite) <input id="p_maxgb" type="number" min="0" max="1000" step="0.5" value="${esc(p.max_source_gb || 0)}"></label>
    <label>Définition maximale <select id="p_maxh">${[[0, 'pas de limite'], [1080, '1080p (pas de 4K)'], [1440, '1440p'], [720, '720p']].map(([v, l]) => `<option value="${v}" ${(p.max_height || 0) === v ? 'selected' : ''}>${l}</option>`).join('')}</select></label>
    <label class="sort"><input type="checkbox" id="p_auto" ${p.auto_update !== false ? 'checked' : ''}> Mise à jour automatique de l'agent, quand il ne traite aucun fichier</label>
    <label class="sort"><input type="checkbox" id="p_wake" ${p.wake ? 'checked' : ''}> PC géré par le service de réveil (Paramètres) : il dort quand personne n'en a besoin. La case « Réveiller ce PC quand il y a du travail » apparaît alors dans l'onglet Hosts</label>
    <label class="sort"><input type="checkbox" id="p_remote" ${p.remote ? 'checked' : ''}> Host à distance : il joint le hub par l'adresse « hosts à distance » (Paramètres), jamais par l'adresse locale</label>
    </div>
    <h4>Accès direct aux médias (facultatif)</h4>
    <p class="hint">Si cette machine voit le partage des médias, elle lit chaque source directement au lieu de la télécharger depuis le hub (deux fois moins de trafic pour le hub et le NAS). Indiquez le dossier qui correspond, sur cette machine, à la racine des séries et des films du hub. Sans accès (fichier introuvable, taille différente), elle télécharge comme avant. Sous Windows, l'agent tourne en compte SYSTEM : le partage doit accepter le compte de la machine ou l'accès invité.</p>
    <div class="form">
    <label>Séries <input id="p_sroot" placeholder="\\\\nas\\series ou /mnt/series" value="${esc(p.series_root || '')}" style="max-width:24em"></label>
    <label>Films <input id="p_mroot" placeholder="\\\\nas\\films ou /mnt/films" value="${esc(p.movies_root || '')}" style="max-width:24em"></label>
    </div>`,
    [{ label: 'Annuler', value: false }, { label: 'Enregistrer', value: true, cls: 'primary' }]);
  if (!ok) return;
  try {
    await api('PATCH', '/api/hosts/' + hs.id, { policy: {
      ac_only: $('#p_ac').checked, idle_only: $('#p_idle').checked, idle_minutes: parseInt($('#p_idle_min').value, 10) || 10,
      hours: $('#p_hours').value.trim(), weekend_all_day: $('#p_we').checked, max_temp: parseInt($('#p_temp').value, 10) || 0,
      interrupt: $('#p_int').checked, low_priority: $('#p_low').checked, game_pause: $('#p_game').checked, vmaf_here: $('#p_vmaf').checked, games: $('#p_games').value.trim(), gpu_share_mb: parseInt($('#p_share').value, 10) || 0,
      max_source_gb: parseFloat($('#p_maxgb').value) || 0, max_height: parseInt($('#p_maxh').value, 10) || 0, remote: $('#p_remote').checked, wake: $('#p_wake').checked, wake_auto: p.wake_auto !== false, auto_update: $('#p_auto').checked,
      series_root: $('#p_sroot').value.trim(), movies_root: $('#p_mroot').value.trim() } });
    toast('Réglages enregistrés : le host les applique dans les 15 secondes.');
  } catch (err) { toast(err.message, 6000); }
  S.hash.hosts = ''; loadHosts();
}
// Case de reveil, sur les PC geres par le service de reveil (la file peut les allumer, ou non)
function hostWake(hs) {
  const w = hs.wake; if (!w) return '';
  return `<label class="sort small-row" title="Décochée : la file n'allume plus ce PC. S'il est déjà allumé, il travaille quand même et reste allumé jusqu'à la fin de ses fichiers."><input type="checkbox" data-wake ${w.auto ? 'checked' : ''}> Réveiller ce PC quand il y a du travail</label>`
    + (!w.configured ? '<div class="warn-txt">⚠ Aucun service de réveil renseigné (Paramètres → Machines et réseau).</div>' : w.error ? `<div class="warn-txt">⚠ ${esc(w.error)}</div>` : '');
}
function hostUpdate(hs) {
  const u = hs.update || {};
  if (u.updating) return `<div class="muted">⟳ Mise à jour de l'agent vers ${esc(u.latest || '?')} en cours : le host finit ses envois puis redémarre, ses encodages en cours repartent en file.</div>`;
  if (u.error) return `<div class="ep-issue">⚠ Mise à jour : ${esc(u.error)}</div>${u.command ? `<code class="cmd">${esc(u.command)}</code>` : ''}`;
  return '';
}
$('#hostList').onchange = async e => {
  const card = e.target.closest('.host'); if (!card) return; const id = card.dataset.id;
  try {
    if (e.target.dataset.enabled !== undefined) await api('PATCH', '/api/hosts/' + id, { enabled: e.target.checked });
    if (e.target.dataset.wake !== undefined) await api('PATCH', '/api/hosts/' + id, { wake_auto: e.target.checked });
    if (e.target.dataset.gpu !== undefined) await api('PATCH', '/api/hosts/' + id, { gpus_enabled: $$('[data-gpu]:checked', card).map(x => x.dataset.gpu) });
    S.hash.hosts = ''; loadHosts();
  } catch (err) { toast(err.message); }
};
$('#hostList').onclick = async e => {
  const card = e.target.closest('.host');
  if (e.target.dataset.pol !== undefined) return editPolicy(S.hosts.find(x => String(x.id) === card.dataset.id));
  if (e.target.dataset.rot !== undefined) {
    if (!await ask('Renouveler le jeton', 'L\'agent reçoit un nouveau jeton à son prochain signe de vie et l\'enregistre ; l\'ancien est refusé 10 minutes plus tard. Rien n\'est interrompu. Utile si le fichier config.json de la machine a pu être copié.', 'Renouveler')) return;
    try { await api('POST', '/api/hosts/' + card.dataset.id + '/rotate-token'); toast('Nouveau jeton prêt pour l\'agent'); } catch (err) { toast(err.message); }
    S.hash.hosts = ''; return loadHosts();
  }
  if (e.target.dataset.upd !== undefined) {
    if (!await ask('Mettre à jour l\'agent', 'Ses encodages en cours sont interrompus et remis en file (sans tentative perdue) ; un envoi déjà commencé va à son terme.', 'Mettre à jour')) return;
    try { await api('POST', '/api/hosts/' + card.dataset.id + '/update'); toast('Mise à jour demandée'); } catch (err) { toast(err.message); }
    S.hash.hosts = ''; return loadHosts();
  }
  if (e.target.dataset.del === undefined) return;
  if (!await ask('Retirer ce host', 'Ses encodages en cours sont remis en file. Pour le rajouter, il faudra relancer une commande d\'installation.', 'Retirer', true)) return;
  await api('DELETE', '/api/hosts/' + card.dataset.id); S.hash.hosts = ''; loadHosts();
};
$('#addHost').onclick = async () => {
  const kind = await dialog(`<h3>Ajouter un host</h3>
    <p>Sur quelle machine installer l'agent ? Il faut un GPU NVIDIA, Intel (Quick Sync) ou AMD avec son pilote.</p>
    <p class="hint">« Windows non persistant » : VM ou serveur remis à zéro à chaque démarrage. La commande sert à chaque démarrage et retrouve le même host dans cet onglet.</p>
    <label class="sort"><input type="checkbox" id="h_remote" ${S.hostRemote ? 'checked' : ''}> Machine à distance (ami, famille) : elle passera par l'adresse « hosts à distance » des Paramètres</label>`,
    [{ label: 'Linux', value: 'linux', cls: 'primary' }, { label: 'Windows', value: 'windows' },
     { label: 'Windows non persistant', value: 'windows-np' }, { label: 'Annuler', value: null }]);
  const remote = $('#h_remote').checked;
  S.hostRemote = remote;       // garde le choix pour la fenetre suivante (apres une erreur, la case reste cochee)
  if (!kind) return;
  try {
    const r = await api('POST', '/api/hosts/enroll', { os: kind === 'linux' ? 'linux' : 'windows', reusable: kind === 'windows-np', remote });
    const where = r.os === 'windows'
      ? 'Sur la machine Windows, dans un PowerShell ouvert <b>en administrateur</b>, exécutez cette commande. Elle installe Python (version embarquée), ffmpeg et l\'agent dans <code>C:\\ProgramData\\Reencodearr-agent</code>, puis une tâche planifiée qui le lance au démarrage (compte SYSTEM).'
      : 'Sur la machine Linux, exécutez cette commande. Elle installe l\'agent et un service systemd.';
    const once = r.reusable
      ? `<p>Cette commande est <b>réutilisable</b> : la tâche planifiée la relit sur le hub à chaque démarrage (réinstallation, nouvel enregistrement, même host). Si l'image de la VM ne garde pas la tâche, mettez la commande dans son script de démarrage. Première utilisation sous ${Math.round(r.expires_in / 86400)} jours ; ensuite, seul « Retirer ce host » la révoque. Une commande = une machine : n'en partagez pas une entre plusieurs VM.</p>`
      : `<p>Elle ne marche qu'une seule fois pendant ${Math.round(r.expires_in / 60)} minutes.</p>`;
    await dialog(`<h3>Ajouter un host ${r.os === 'windows' ? 'Windows' : 'Linux'}${r.remote ? ' à distance' : ' du réseau local'}</h3>
      <p>${where}</p>${once}
      <code class="cmd">${esc(r.command)}</code>
      <p class="hint">L'agent se connecte à ${esc(r.url)} (il n'ouvre aucun port). ${r.remote ? 'Host à distance : pensez à lui fixer une taille maximale de fichier dans « Réglages du host » une fois installé.' : 'Si cette adresse n\'est pas joignable depuis la machine, renseignez « URL publique du hub » dans Paramètres puis regénérez la commande.'}</p>`,
      [{ label: 'Copier', cls: 'primary', run: async b => {
        if (await copyText(r.command)) { b.textContent = 'Commande copiée'; return; }
        getSelection().selectAllChildren($('#dlgBody .cmd')); b.textContent = 'Copie impossible : faites Ctrl+C';
      } }, { label: 'Fermer', value: null }]);
  } catch (e) { toast(e.message); }
};

// ------------------------------------------------------------------ journal
const fmtTime = ts => { const d = new Date(ts * 1000); const p = n => String(n).padStart(2, '0'); return `${p(d.getDate())}/${p(d.getMonth() + 1)} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`; };
function logQuery(limit) {
  const q = new URLSearchParams({ limit });
  if ($('#logLevel').value) q.set('level', $('#logLevel').value);
  if ($('#logSource').value) q.set('source', $('#logSource').value);
  if ($('#logSearch').value.trim()) q.set('q', $('#logSearch').value.trim());
  return q.toString();
}
async function loadLogs() {
  const d = await api('GET', '/api/logs?' + logQuery(400));
  const cur = $('#logSource').value;
  const opts = '<option value="">Toutes les sources</option>' + d.sources.map(s => `<option ${s === cur ? 'selected' : ''}>${esc(s)}</option>`).join('');
  if ($('#logSource').innerHTML !== opts) $('#logSource').innerHTML = opts;
  const h = JSON.stringify(d.logs); if (S.hash.logs === h) return; S.hash.logs = h;
  $('#logTbl').innerHTML = '<tr><th>Heure</th><th>Niveau</th><th>Source</th><th>Message</th></tr>' +
    d.logs.map(l => `<tr class="lvl-${esc(l.level)}"><td>${fmtTime(l.ts)}</td><td><span class="lv ${esc(l.level)}">${esc(l.level)}</span></td><td>${esc(l.source)}</td><td>${esc(l.message)}</td></tr>`).join('');
  $('#logInfo').textContent = d.logs.length + ' ligne(s) affichée(s), les plus récentes en premier. Le journal garde les 5 000 dernières lignes.';
}
['#logLevel', '#logSource'].forEach(s => $(s).onchange = () => { S.hash.logs = ''; loadLogs(); });
$('#logSearch').oninput = () => { clearTimeout(loadLogs.t); loadLogs.t = setTimeout(() => { S.hash.logs = ''; loadLogs(); }, 300); };
$('#logExport').onclick = async () => {
  const d = await api('GET', '/api/logs?' + logQuery(2000));
  const txt = d.logs.slice().reverse().map(l => `${new Date(l.ts * 1000).toISOString()} ${l.level.toUpperCase().padEnd(5)} ${l.source.padEnd(8)} ${l.message}`).join(String.fromCharCode(10));
  const a = document.createElement('a'); a.href = URL.createObjectURL(new Blob([txt], { type: 'text/plain' })); a.download = 'reencodearr-journal.txt'; a.click();
};
$('#logClear').onclick = async () => {
  if (!await ask('Vider le journal', 'Toutes les lignes du journal sont supprimées.', 'Vider', true)) return;
  const r = await api('DELETE', '/api/logs?confirm=yes'); toast(r.removed + ' ligne(s) supprimée(s)'); S.hash.logs = ''; loadLogs();
};

// ------------------------------------------------------------------ paramètres
const PRESETS = { 'Haute qualité (CQ 24)': 24, 'Équilibré (CQ 28)': 28, 'Compact (CQ 32)': 32 };
function statsCard(st) {
  if (!st || !st.done) return `<div class="card wide"><h3>Espace gagné</h3>
    <p class="hint">Aucun encodage terminé pour l'instant. Dès qu'un épisode ou un film est encodé et validé, le gain apparaît ici.</p></div>`;
  const days = st.daily; let cum = 0; const pts = days.map(d => (cum += d.saved, { day: d.day, v: cum }));
  const W = 560, H = 140, P = 6, max = Math.max(1, cum);
  const x = i => P + (pts.length < 2 ? (W - 2 * P) / 2 : i * (W - 2 * P) / (pts.length - 1));
  const y = v => H - P - v * (H - 2 * P) / max;
  const line = pts.map((p, i) => (i ? 'L' : 'M') + x(i).toFixed(1) + ' ' + y(p.v).toFixed(1)).join('');
  const area = pts.length ? line + `L${x(pts.length - 1).toFixed(1)} ${H - P}L${x(0).toFixed(1)} ${H - P}Z` : '';
  const fd = t => new Date(t * 1000).toLocaleDateString('fr-FR', { day: 'numeric', month: 'short' });
  const chart = pts.length > 1
    ? `<svg class="chart" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" role="img" aria-label="Espace gagné cumulé">
        <path d="${area}" fill="var(--green)" opacity=".18"/><path d="${line}" fill="none" stroke="var(--green)" stroke-width="2.2" vector-effect="non-scaling-stroke"/></svg>
       <div class="chartx"><span>${fd(pts[0].day)}</span><span>cumul : ${fmtSize(cum)}</span><span>${fd(pts[pts.length - 1].day)}</span></div>`
    : `<p class="hint">Le graphique apparaîtra dès que des encodages auront été validés sur au moins deux jours.</p>`;
  const top = st.series.map(r => `<div class="srow"><span class="sname" title="${esc(r.name)}">${r.movie ? '🎬 ' : ''}${esc(r.name)}</span>
      <div class="bar"><i style="width:${Math.max(2, 100 * r.saved / Math.max(1, st.series[0].saved))}%"></i></div>
      <span class="sval">−${fmtSize(r.saved)} <small>(${r.n} fich. · ${Math.round(100 * (1 - r.after / r.before))} %)</small></span></div>`).join('');
  const td = st.todo, hrs = st.busy_s / 3600;
  return `<div class="card wide"><h3>Espace gagné</h3>
    <div class="kpis">
      <div class="kpi"><b class="big">${fmtSize(st.saved)}</b><span>gagnés</span></div>
      <div class="kpi"><b>−${st.percent} %</b><span>${fmtSize(st.before)} → ${fmtSize(st.after)}</span></div>
      <div class="kpi"><b>${st.done}</b><span>fichier${st.done > 1 ? 's' : ''} encodé${st.done > 1 ? 's' : ''}</span></div>
      <div class="kpi"><b>${hrs >= 1 ? hrs.toFixed(1) + ' h' : Math.round(st.busy_s / 60) + ' min'}</b><span>d’encodage cumulées</span></div>
    </div>
    ${chart}
    ${top ? `<h4>Plus gros gains par série ou film</h4>${top}` : ''}
    ${st.hosts.length ? `<h4>Par machine</h4><table class="tbl"><tr><th>Host / carte</th><th>Fichiers</th><th>Gagné</th><th>Gain moyen</th><th>Par fichier</th><th>Débit en encodage</th><th>Échecs</th><th>7 derniers jours</th></tr>${st.hosts.map(h => [hostStatRow(h, false)].concat(h.gpus.length > 1 ? h.gpus.map(g => hostStatRow(g, true)) : []).join('')).join('')}</table>
      <p class="hint">Débit : Go de source traités par heure d'encodage, par carte. Échecs : refus définitifs sur cette machine (les sources abîmées repérées d'avance n'y sont pas).</p>` : ''}
    ${td.files ? `<div class="todo">Il reste <b>${td.files}</b> fichier${td.files > 1 ? 's' : ''} à encoder (${fmtSize(td.size)}). Au rythme mesuré (−${Math.round(100 * (1 - td.ratio_used))} %${td.measured ? '' : ', estimation par défaut'}), cela libérerait environ <b>${fmtSize(td.estimated_saving)}</b> de plus${td.eta_s ? `, en ${fmtEta(td.eta_s)} environ au rythme actuel (${st.rate_gb_per_hour} Go/h)` : ''}.</div>` : ''}
    <p class="hint">Calculé sur les encodages validés par Reencodearr (taille avant / après). Les anciens encodages faits hors de l'application ne sont pas comptés.</p></div>`;
}
function hostStatRow(h, sub) {
  return `<tr${sub ? ' class="muted"' : ''}><td>${sub ? '&nbsp;&nbsp;↳ ' : ''}${esc(h.name)}</td><td>${h.n}</td><td>−${fmtSize(h.saved)}</td>
    <td>${h.gain_pct != null ? '−' + h.gain_pct + ' %' : '—'}</td><td>${h.min_per_file != null ? h.min_per_file + ' min' : '—'}</td>
    <td>${h.gb_per_hour != null ? h.gb_per_hour + ' Go/h' : '—'}</td>
    <td>${h.failed ? `<span class="${h.fail_pct > 10 ? 'warn-txt' : ''}">${h.failed} (${h.fail_pct} %)</span>` : '0'}</td>
    <td>${h.week_n ? `${h.week_n} fich. · −${fmtSize(h.week_saved)}` : '—'}</td></tr>`;
}
async function loadStats() {
  const st = await api('GET', '/api/stats').catch(() => null);
  const h = JSON.stringify(st); if (S.hash.stats === h) return; S.hash.stats = h;
  $('#statsBody').innerHTML = statsCard(st);
}
async function loadSessions() {
  const d = await api('GET', '/api/sessions');
  const fd = t => t ? new Date(t * 1000).toLocaleString('fr-FR', { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' }) : '?';
  const brw = a => (/Firefox\//.test(a) ? 'Firefox' : /Edg\//.test(a) ? 'Edge' : /Chrome\//.test(a) ? 'Chrome' : /Safari\//.test(a) ? 'Safari' : 'Navigateur') + (/Windows/.test(a) ? ' · Windows' : /Android/.test(a) ? ' · Android' : /iPhone|iPad/.test(a) ? ' · iOS' : /Mac OS/.test(a) ? ' · macOS' : /Linux/.test(a) ? ' · Linux' : '');
  $('#sessList').innerHTML = d.sessions.map(x => `<div>${x.current ? '<b>cette session</b> · ' : ''}${esc(x.ip)} · ${esc(brw(x.agent))} · ouverte le ${fd(x.created)}, active le ${fd(x.last_seen)}</div>`).join('') || 'Aucune';
}
function transferForm() {
  return { remote_max_mbs: +$('#tr_max').value || 0, jellyfin_pct: +$('#tr_pct').value || 40, jellyfin_url: $('#jf_url').value.trim(),
           jellyfin_key: $('#jf_key').value, jellyfin2_url: $('#jf2_url').value.trim(), jellyfin2_key: $('#jf2_key').value, jellyfin_refresh_key: $('#jf_rkey').value, jellyfin_paths: $('#jf_paths').value.trim(), jellyfin2_refresh_key: $('#jf2_rkey').value, jellyfin2_paths: $('#jf2_paths').value.trim(), jellyfin_group: $('#jf_group').checked, night_mbs: +$('#tr_night').value || 0, night_from: +$('#tr_nfrom').value || 0, night_to: +$('#tr_nto').value || 0, relay_ips: $('#tr_relay').value.trim() };
}

// Page rangée par rubriques : une seule est affichée, mais toutes restent dans la page. « Enregistrer » envoie donc
// toujours l'ensemble des réglages, quelle que soit la rubrique ouverte.
const PANES = [
  ['encodage', 'Encodage', "La qualité des fichiers produits. S'applique aux prochains fichiers mis en file."],
  ['remplacement', 'Contrôle et remplacement', "Ce qui est vérifié avant et après l'encodage, et ce que devient l'original."],
  ['disques', 'File et disques', "L'ordre de passage des fichiers et le ménagement du disque des médias."],
  ['machines', 'Machines et réseau', 'Les adresses du hub, les agents et le débit vers les hosts à distance.'],
  ['arr', 'Sonarr, Radarr, affiches', 'Les connexions à vos gestionnaires de séries et de films.'],
  ['jellyfin', 'Jellyfin', 'Les serveurs à surveiller et à prévenir après un remplacement.'],
  ['alertes', 'Alertes et suivi', 'Les messages sur le téléphone et les métriques.'],
  ['acces', 'Accès et sécurité', "Le mot de passe, les sessions ouvertes et les clés d'API."],
  ['sauvegardes', 'Sauvegardes', 'La copie de la base et le transfert de la configuration.'],
];
const PANE_STORE = 'rr_settings_pane';
// Une ligne de réglage : libellé et explication à gauche, champ à droite.
const field = (label, control, help = '') => `<label class="field"><span class="ftext"><span>${label}</span>${help ? `<small>${help}</small>` : ''}</span><span class="fctl">${control}</span></label>`;
const numIn = (id, v, min, max, unit = '', step = 1) => `<input id="${id}" type="number" min="${min}" max="${max}" step="${step}" value="${esc(v)}">${unit ? `<span class="unit">${unit}</span>` : ''}`;
const txtIn = (id, v, ph = '') => `<input id="${id}" class="long" autocomplete="off" placeholder="${esc(ph)}" value="${esc(v)}">`;
const keyIn = (id, v, ph = '') => `<input id="${id}" class="long" type="password" autocomplete="new-password" placeholder="${esc(ph)}" value="${esc(v)}">`;
const selIn = (id, cur, opts) => `<select id="${id}" class="long">${opts.map(([v, l]) => `<option value="${v}" ${v === cur ? 'selected' : ''}>${l || v}</option>`).join('')}</select>`;
const check = (id, on, label, help = '') => `<label class="field check"><span class="ftext"><span>${label}</span>${help ? `<small>${help}</small>` : ''}</span><span class="fctl"><input type="checkbox" id="${id}" ${on ? 'checked' : ''}></span></label>`;
const card = (title, body, intro = '', state = null) => `<div class="card"><div class="card-head"><h3>${title}</h3>${state === null ? '' : `<span class="cstate${state ? ' on' : ''}">${state ? 'Renseigné' : 'Non renseigné'}</span>`}</div>${intro ? `<p class="hint">${intro}</p>` : ''}${body}</div>`;

// Champs qui sont des réglages (ni mot de passe à changer, ni clés d'API affichées, ni choix d'export)
const settingFields = () => $$('#settingsForm input[id], #settingsForm select[id]').filter(x => !/^(pw_|api_|bk_)/.test(x.id));
const fieldVal = x => x.type === 'checkbox' ? x.checked : x.value;
const changedFields = () => settingFields().filter(x => S.base && x.id in S.base && S.base[x.id] !== fieldVal(x));
function markChanges() {
  const panes = new Set(changedFields().map(x => x.closest('.pane').dataset.pane));
  $$('#setNav button').forEach(b => b.classList.toggle('changed', panes.has(b.dataset.pane)));
  $('#saveAll').disabled = $('#undoAll').disabled = !panes.size;
  $('#saveInfo').textContent = panes.size
    ? 'Modifications à enregistrer : ' + PANES.filter(p => panes.has(p[0])).map(p => p[1]).join(' · ')
    : 'Aucune modification en attente.';
}
// Un bouton « Enregistrer et tester » n'enregistre que sa carte : ses champs ne sont plus « à enregistrer ».
function markSaved(...prefixes) {
  settingFields().forEach(x => { if (prefixes.some(p => x.id.startsWith(p))) S.base[x.id] = fieldVal(x); });
  markChanges();
}
function openPane(id) {
  if (!PANES.some(p => p[0] === id)) id = PANES[0][0];
  S.pane = id; try { localStorage.setItem(PANE_STORE, id); } catch (e) {}
  $$('#settingsForm .pane').forEach(p => p.hidden = p.dataset.pane !== id);
  $$('#setNav button').forEach(b => { const on = b.dataset.pane === id; b.classList.toggle('on', on); on ? b.setAttribute('aria-current', 'true') : b.removeAttribute('aria-current'); });
}

// keep : garde les modifications pas encore enregistrées (retour sur l'onglet, action sans rapport), sauf les champs de except.
async function loadSettings(keep = false, except = []) {
  const d = await api('GET', '/api/settings');
  if (!S.sections) S.sections = (await api('GET', '/api/settings/sections').catch(() => ({ sections: [] }))).sections;
  const s = d.settings; S.settings = s; const q = s.quality, t = s.transfer, fr = s.fragile, pl = s.pool;
  const pending = keep ? changedFields().filter(x => !except.includes(x.id)).map(x => [x.id, fieldVal(x)]) : [];
  const opened = $$('#settingsForm details[open]').map(x => x.id);
  const plain = list => list.map(v => [v]);
  const CPU = ['ultrafast', 'superfast', 'veryfast', 'faster', 'fast', 'medium', 'slow', 'slower', 'veryslow'];
  const body = {
    encodage:
      card('Qualité', `
        <div class="presets">${Object.entries(PRESETS).map(([l, v]) => `<button class="btn small" type="button" data-preset="${v}">${l}</button>`).join('')}</div>
        ${field('Niveau de qualité (CQ)', numIn('q_cq', q.cq, 0, 51), 'Cartes NVIDIA. Plus bas = meilleure qualité et fichier plus gros. Mesuré sur des sources WEB : CQ 28 ≈ −55 % ; sur du Blu-ray ≈ −40 %.')}
        ${field('« Qualité haute » : abaisser de', numIn('hi_delta', s.high_delta ?? 4, 1, 10, 'crans'), 'Pour les séries et films marqués ainsi, sur tous les types de carte.')}
        ${field('Plafond de débit', numIn('q_cap', q.maxrate_pct, 0, 300, '% de la source'), '0 = aucun plafond.')}`,
        'Les pistes audio, sous-titres, chapitres et pièces jointes d\'origine sont toujours copiés tels quels.')
      + card('Compatibilité des lecteurs', `
        ${check('ac_en', s.audio_compat.enabled, 'Ajouter une piste audio compatible (E-AC3)', "Pour les langues qui n'ont que du DTS ou du TrueHD, que beaucoup de TV ne lisent pas : Jellyfin transcode alors tout le fichier. La piste ajoutée (5.1 au plus) n'est pas celle par défaut. Agents 1.16.0 ou plus récents.")}
        ${field('Débit de cette piste', numIn('ac_kbps', s.audio_compat.bitrate_kbps ?? 384, 192, 1024, 'kbit/s', 64))}
        ${check('av1_en', s.av1.reencode, 'Réencoder aussi les sources AV1 en HEVC', "Le HEVC est moins efficace que l'AV1 : le fichier peut grossir.")}
        ${field('AV1 : hausse de taille acceptée', numIn('av1_grow', s.av1.max_growth_pct, 0, 1000, '%'), "Au-delà, l'original est conservé. Le gain minimal exigé ne s'applique pas à ces fichiers.")}`)
      + `<details class="card" id="det_gpu"><summary>Réglages avancés par type de carte</summary>
        <h4>NVIDIA (NVENC)</h4>
        ${field('Preset', selIn('q_preset', q.preset, ['p1', 'p2', 'p3', 'p4', 'p5', 'p6', 'p7'].map(p => [p, p + (p === 'p1' ? ' (rapide)' : p === 'p7' ? ' (le plus lent / meilleur)' : '')])))}
        ${field('Réglage (tune)', selIn('q_tune', q.tune, [['hq', 'hq : haute qualité (recommandé)'], ['ll', 'll : faible latence'], ['ull', 'ull : latence minimale']]))}
        ${field('Lookahead', numIn('q_look', q.lookahead, 0, 64, 'images'))}
        ${field('Images B', numIn('q_bf', q.bframes, 0, 4))}
        <h4>Intel (Quick Sync)</h4>
        ${field('Qualité', numIn('q_qsv', q.qsv_quality, 1, 51), 'Plus bas = meilleure qualité.')}
        ${field('Preset', selIn('q_qsv_preset', q.qsv_preset, plain(['veryfast', 'faster', 'fast', 'medium', 'slow', 'slower', 'veryslow'])))}
        <h4>AMD et VAAPI</h4>
        ${field('QP', numIn('q_amd', q.amd_qp ?? 24, 1, 51), 'Plus bas = meilleure qualité.')}
        <h4>Processeur (encodage logiciel x265)</h4>
        ${field('CRF', numIn('q_crf', q.cpu_crf, 0, 51), 'Plus bas = meilleure qualité.')}
        ${field('Preset', selIn('q_cpu_preset', q.cpu_preset, plain(CPU)))}</details>`,
    remplacement:
      card("Avant l'encodage", `
        ${check('pre_on', s.pretest !== false, "Tester d'avance les sources à risque", 'Vieux .avi, MPEG-2, son MP3… Une source abîmée passe en échec sans occuper de carte.')}
        ${field('Niveau de scan par défaut', selIn('scan_level', s.scan.level, [['quick', 'Rapide (relecture du conteneur)'], ['full', 'Complet (décodage vidéo)']]))}
        ${field('Fichiers scannés en parallèle', numIn('scan_conc', s.scan.concurrency, 1, 16))}`)
      + card('Conditions pour accepter un fichier encodé', `
        ${field('Gain minimal exigé', numIn('gain', s.min_gain_pct, 0, 90, '%'))}
        ${field('Écart de durée toléré', numIn('tol', s.tolerance_s, 0, 3600, 'secondes', 0.5))}
        ${field('Mesure VMAF : un fichier sur', numIn('vm_every', s.vmaf.every ?? 1, 0, 1000), "1 = chaque fichier, 0 = jamais. Compare l'image encodée à l'original, de 0 à 100 ; à partir d'environ 93, la différence ne se voit pas. Scores au Journal (source « vmaf ») et dans le bilan du dimanche.")}
        ${field("Durée de l'extrait mesuré", numIn('vm_sec', s.vmaf.seconds ?? 20, 5, 120, 'secondes'))}
        ${field('Score VMAF minimal', numIn('vm_min', s.vmaf.min_score ?? 87, 0, 100))}
        ${check('vm_keep', s.vmaf.keep_below ?? true, "Sous ce score, refaire une fois en meilleure qualité, puis garder l'original")}`)
      + card("Devenir de l'original et nom du fichier", `
        ${field('Après un encodage validé', selIn('replace_mode', s.replace_mode, [['replace', "Supprimer l'original tout de suite"], ['quarantine', "Garder l'original quelque temps"]]), 'Il est rangé dans <code>.quarantaine/originaux</code>, sur le même disque.')}
        ${field("Effacer les originaux gardés après", numIn('ko_days', s.keep_original?.days ?? 2, 0, 60, 'jours'), "0 = jamais, à vider à la main. Un original n'est effacé que si son remplaçant est bien en place.")}
        ${field('Ne plus en garder sous', numIn('ko_free', s.keep_original?.min_free_gb ?? 1000, 0, 100000, 'Go libres'), '0 = toujours garder.')}
        ${check('rn_en', s.rename.enabled, 'Renommer H264 / x264 en HEVC')}
        ${check('rn_tag', s.rename.strip_tag, 'Retirer le tag de release final', '-TG, -SUPPLY…')}
        ${check('rn_pad', s.rename.pad3, 'Normaliser E010 en E10')}`)
      + card('Quarantaine', `
        ${field('Alerte quand la quarantaine dépasse', numIn('q_alert', s.quarantine_alert_gb ?? 200, 0, 100000, 'Go'), '0 = jamais.')}
        <div class="card-foot"><span class="hint">Quarantaine actuelle : ${d.quarantine.files} fichier(s), ${fmtSize(d.quarantine.size)}.</span><button class="btn small" type="button" id="originals">Originaux gardés</button><button class="btn small danger" type="button" id="purge" ${d.quarantine.files ? '' : 'disabled'}>Vider la quarantaine (définitif)</button></div>`),
    disques:
      card("File d'attente", `
        ${field('Ordre de la file', selIn('q_order', s.queue_order === 'biggest' ? 'biggest' : 'order', [['order', 'Ordre de mise en file'], ['biggest', "Les plus gros fichiers d'abord"]]), "Les plus gros d'abord libèrent le plus de place vite.")}
        ${field('Tentatives par fichier', numIn('att', s.max_attempts, 1, 10))}`)
      + card('Disque des médias', `
        ${field('Nom affiché', txtIn('sp_label', s.space.label || 'DATA2'))}
        ${field("Alerte quand il est plein à", numIn('sp_pct', s.space.alert_pct ?? 95, 0, 100, '%'), '0 = jamais.')}`)
      + card('Mode « disques fragiles » (manuel)', `
        ${check('fr_on', fr.enabled, 'Ménager les disques', "Réglage manuel : il reste actif tant que vous ne le décochez pas, quel que soit l'état des disques. Un seul fichier lu à la fois, débit plafonné, horaires choisis. Le test d'avance des sources et la lecture directe du partage sont coupés.")}
        ${field('Débit maximal', numIn('fr_mbs', fr.max_mbs ?? 30, 0, 10000, 'Mo/s'), '0 = sans limite.')}
        ${field('Horaires de la file', txtIn('fr_hours', fr.hours || '', '01:00-09:00'), "Vide = toute la journée. Hors de ces horaires, aucun nouveau fichier ne part ; ceux déjà commencés se terminent.")}
        <div class="card-foot"><span class="hint">${fr.renewed ? `Fait le ${new Date(fr.renewed * 1000).toLocaleDateString('fr-FR')}. ` : ''}Le jour du remplacement : ce bouton coupe le mode et remet les annonces Jellyfin épisode par épisode. Il ne relance pas la file.</span><button class="btn small" type="button" id="disks_new">Nouveaux disques installés</button></div>`)
      + card('Surveillance du pool TrueNAS (automatique)', `
        ${field('Adresse du TrueNAS', txtIn('pl_url', pl.url || '', 'https://192.168.1.121'), 'En https:// obligatoirement.')}
        ${field('Utilisateur de la clé', txtIn('pl_user', pl.user || ''), "Le nom d'utilisateur TrueNAS auquel la clé est rattachée.")}
        ${field('Clé API (lecture seule)', keyIn('pl_key', pl.api_key || ''))}
        ${field('Nom du pool', txtIn('pl_name', pl.name || 'DATA2'))}
        ${check('pl_hold', pl.hold !== false, 'Retenir la file et prévenir par WhatsApp', "Pendant une reconstruction ou un contrôle du pool. La file repart seule ensuite, sauf si vous l'aviez mise en pause.")}
        <div class="card-foot"><button class="btn small" type="button" id="pl_test">Enregistrer et tester</button></div>`,
        "Le hub lit l'état du pool toutes les 5 minutes et retient la file pendant une reconstruction. Cette surveillance marche même quand le mode « disques fragiles » est coupé.", !!(pl.url && pl.user && pl.api_key)),
    machines:
      card('Adresses du hub', `
        ${field('URL publique du hub', txtIn('pub', s.public_url, 'http://adresse-du-hub:8095'), 'Celle que les agents du réseau local utilisent.')}
        ${field('Adresse pour les hosts à distance', txtIn('rem_url', s.remote_url || '', 'https://reencodearr.mondomaine.fr'), "Amis, famille. Relais HTTPS qui n'expose que <code>/api/agent/</code>, <code>/enroll/</code> et <code>/agent/agent.py</code> (voir le guide). Vide : pas d'installation à distance.")}`)
      + card('Débit vers les hosts à distance', `
        ${field('Débit maximal', numIn('tr_max', t.remote_max_mbs ?? 25, 0, 10000, 'Mo/s'), 'Tous hosts à distance confondus. 0 = sans limite.')}
        ${field('Heures creuses', `de ${numIn('tr_nfrom', t.night_from ?? 1, 0, 23, 'h')} à ${numIn('tr_nto', t.night_to ?? 7, 0, 23, 'h')}`)}
        ${field('Débit maximal en heures creuses', numIn('tr_night', t.night_mbs ?? 35, 0, 10000, 'Mo/s'), '0 = comme le jour.')}
        ${field("Quand quelqu'un regarde de l'extérieur, garder", numIn('tr_pct', t.jellyfin_pct ?? 40, 5, 100, '% du débit'), 'Détecté grâce aux serveurs de la rubrique Jellyfin.')}
        ${field('Adresses du relais des spectateurs extérieurs', txtIn('tr_relay', t.relay_ips || '', '10.66.0.1'), 'Optionnel.')}`,
        "Les sources partent par la ligne montante de la maison, qui sert aussi Jellyfin. Les hosts du réseau local et les résultats qui reviennent ne sont pas limités.")
      + card('Agents', `
        ${field('Service de réveil du PC GPU', txtIn('wk_url', s.wake.url || '', 'http://192.168.1.121:18106'), "Service partagé qui allume et endort un PC selon les besoins. Cochez aussi « PC géré par le service de réveil » sur le host concerné. Le hub ne l'endort jamais lui-même. Vide = aucun.")}
        ${field("Délai avant de reprendre le fichier d'un agent muet", numIn('lease', s.lease_s, 60, 86400, 'secondes'), 'Le fichier repart alors en file pour une autre carte. 300 s suffisent en général.')}`),
    arr:
      card('Sonarr (séries)', `
        ${field('URL', txtIn('sn_url', s.sonarr.url, 'http://sonarr:8989'))}
        ${field('Clé API', keyIn('sn_key', s.sonarr.api_key))}
        ${check('sn_rescan', s.sonarr.rescan !== false, 'Faire relire la série juste après chaque remplacement')}
        ${check('sn_prot', s.sonarr.protect !== false, 'Protéger les séries réencodées', 'Profil sans mise à niveau (« … - Reencodage protege ») : Sonarr ne remplace plus les fichiers.')}
        ${check('sn_unmon', s.sonarr.unmonitor_done, "Arrêter le suivi d'une série terminée", "Quand elle n'est plus diffusée et qu'elle est entièrement encodée.")}
        <div class="card-foot"><button class="btn small" type="button" id="sn_test">Enregistrer et tester</button></div>`,
        'Sert aux affiches et à relancer la recherche après « Supprimer les défectueux ».', !!(s.sonarr.url && s.sonarr.api_key))
      + card('Radarr (films)', `
        ${field('URL', txtIn('ra_url', s.radarr.url, 'http://radarr:7878'))}
        ${field('Clé API', keyIn('ra_key', s.radarr.api_key))}
        ${check('ra_rescan', s.radarr.rescan !== false, 'Faire relire le film juste après chaque remplacement')}
        ${check('ra_prot', s.radarr.protect !== false, 'Protéger les films réencodés', 'Profil sans mise à niveau (« … - Reencodage protege ») : Radarr ne remplace plus les fichiers.')}
        ${check('ra_unmon', s.radarr.unmonitor_done, "Arrêter le suivi d'un film dès qu'il est encodé")}
        <div class="card-foot"><button class="btn small" type="button" id="ra_test">Enregistrer et tester</button></div>`,
        'Sert aux affiches et à relancer la recherche après « Supprimer les défectueux ».', !!(s.radarr.url && s.radarr.api_key))
      + card('Affiches', `
        ${field('Clé TMDB', keyIn('tm_key', s.posters.tmdb_key, 'themoviedb.org → Paramètres → API'), 'Clé API v3 ou jeton de lecture v4.')}
        ${field('Clé OMDb', keyIn('om_key', s.posters.omdb_key, 'omdbapi.com/apikey.aspx'), 'Optionnel : affiches IMDb.')}
        ${field('Langue des affiches', txtIn('po_lang', s.posters.language, 'fr-FR'))}
        <div class="card-foot"><button class="btn small" type="button" id="po_clear">Vider le cache des affiches</button><button class="btn small" type="button" id="po_test">Enregistrer et tester</button></div>`,
        'Cherchées dans cet ordre : cache (30 jours), <code>poster.jpg</code> du dossier, Sonarr ou Radarr, TMDB, OMDb. Le titre vient du nom du dossier : « Titre (2013) » aide à choisir le bon film.'),
    jellyfin:
      [['Premier serveur', 'jf', 'jellyfin', 'http://192.168.1.121:8096', '/movies=/movies, /series=/tvshows'],
       ['Second serveur (optionnel)', 'jf2', 'jellyfin2', 'http://192.168.1.121:18096', '/movies=/media/films, /series=/media/series']].map(([title, p, k, url, paths]) => card(title, `
        ${field('Adresse', txtIn(p + '_url', t[k + '_url'] || '', url))}
        ${field('Clé pour voir les lectures en cours', keyIn(p + '_key', t[k + '_key'] || '', 'Tableau de bord → Clés API'), "Réduit le débit vers les hosts à distance quand quelqu'un regarde de l'extérieur.")}
        ${field('Clé « Reencodearr » pour prévenir Jellyfin', keyIn(p + '_rkey', t[k + '_refresh_key'] || '', 'Tableau de bord → Clés API'), "Clé dédiée. Sans elle, ce serveur n'est pas prévenu des remplacements.")}
        ${field('Dossiers vus par ce serveur', txtIn(p + '_paths', t[k + '_paths'] || '', paths), 'Dossier du hub=dossier Jellyfin, séparés par des virgules. Vide seulement si ce sont les mêmes (/series et /movies). Le texte gris est un exemple.')}
        <div class="card-foot"><button class="btn small" type="button" id="${p}_test">Tester la clé des lectures</button><button class="btn small" type="button" id="${p}r_test">Tester la clé « Reencodearr »</button></div>`, '', !!t[k + '_url'])).join('')
      + card('Annonces après un remplacement', `
        ${check('jf_group', t.jellyfin_group !== false, 'Grouper les annonces par série ou film', 'Envoyées 2 min après le dernier fichier remplacé : moins de travail pour Jellyfin. Décoché : une annonce par fichier, tout de suite.')}`,
        "Le hub demande à Jellyfin de relire seulement les fichiers remplacés, sans scan complet. Un fichier renommé est signalé supprimé à l'ancien nom et créé au nouveau."),
    alertes:
      card('Alertes sur le téléphone (WhatsApp)', `
        ${field("Adresse du service d'alertes", txtIn('nt_url', s.notify.url || '', 'http://192.168.1.121:18101'), 'WhatsApp de Niaflyx. Vide : aucune alerte.')}
        ${field('Destinataire', txtIn('nt_to', s.notify.recipient || 'admin', 'admin'))}
        ${check('nt_fin', s.notify.finished !== false, 'Message quand une série ou un film est entièrement traité', "Place gagnée et VMAF moyen, regroupés par quart d'heure.")}
        <div class="card-foot"><button class="btn small" type="button" id="nt_test">Enregistrer et envoyer un test</button></div>`,
        "Le hub prévient quand un host est hors ligne depuis 30 min et quand il revient, quand une carte NVIDIA tombe en panne, en cas de pic d'échecs (10 dans l'heure), si le dossier de transit est indisponible et quand la quarantaine dépasse son seuil.", !!s.notify.url)
      + card('Métriques', check('met_on', s.metrics.enabled !== false, 'Métriques Prometheus sur <code>/metrics</code>', 'Réseau local seulement, pour Grafana.')),
    acces:
      card('Mot de passe', `
        ${field('Ancien', '<input id="pw_old" class="long" type="password" autocomplete="current-password">')}
        ${field('Nouveau', '<input id="pw_new" class="long" type="password" autocomplete="new-password">', '8 caractères minimum.')}
        <div class="card-foot"><button class="btn small" type="button" id="pw_btn">Changer le mot de passe</button></div>`)
      + card('Sessions ouvertes', `<div id="sessList" class="muted">…</div>
        <div class="card-foot"><button class="btn small" type="button" id="sess_close">Fermer les autres sessions</button></div>`,
        'Les connexions, les échecs et toute connexion depuis une adresse jamais vue sont notés dans le Journal (source « auth »).')
      + card('API pour les outils tiers', [['api_key', 'read', 'Clé de lecture', "Pour Leanarr, Homepage ou un script. Ne permet que de lire : <code>GET /api/v1/status</code>, <code>/items</code>, <code>/stats</code>, <code>/queue</code> et <code>/damaged</code>, avec l'en-tête <code>X-Api-Key</code> (ou <code>?apikey=</code>). Détails dans le README."],
        ['api_wkey', 'write', "Clé d'écriture (Leanarr)", "Permet de <b>proposer</b> un réencodage, qui attend votre accord dans l'onglet File, et à Leanarr d'annoncer le remplacement d'un fichier abîmé. Ne la donnez qu'aux outils qui en ont besoin."]].map(([id, kind, l, h]) => `
        ${field(l, `<input id="${id}" class="long" type="password" readonly autocomplete="off" value="">`, h)}
        <div class="card-foot"><button class="btn small" type="button" data-akshow="${id}">Afficher</button><button class="btn small" type="button" data-akcopy="${id}">Copier</button><button class="btn small" type="button" data-akregen="${kind}">Régénérer</button></div>`).join('')),
    sauvegardes:
      card('Copie de la base sur un second support', `
        ${field('Dossier de copie', txtIn('bc_dir', s.backup_copy.dir || '', '/backup-copy'), 'Dossier du conteneur, par exemple un partage NFS du NAS. Vide : pas de copie.')}
        ${field('Copies gardées', numIn('bc_keep', s.backup_copy.keep ?? 4, 1, 30))}`,
        "Chaque jour, la sauvegarde de la base y est copiée, relue et vérifiée ; la plus ancienne n'est effacée qu'ensuite. Après deux jours d'échec, une alerte part sur le téléphone.", !!s.backup_copy.dir)
      + card('Exporter ou importer la configuration', `
        <div class="checks">${S.sections.map(x => `<label class="row"><input type="checkbox" class="bk_sec" value="${x.id}" checked> ${esc(x.label)}</label>`).join('')}</div>
        ${check('bk_secrets', false, 'Inclure les clés API', "Sonarr, Radarr, affiches, Jellyfin et TrueNAS. Sans elles, le fichier peut être partagé sans risque et l'import garde les clés déjà enregistrées. Avec elles, conservez-le en lieu sûr.")}
        <div class="card-foot"><button class="btn small" type="button" id="bk_import">Importer un fichier…</button><button class="btn small" type="button" id="bk_export">Exporter (.json)</button></div>`,
        "Fichier JSON à réimporter ici ou dans l'assistant d'une nouvelle installation. Les comptes, les hosts et l'historique des encodages n'en font pas partie.")
      + card('Assistant de configuration', `<div class="card-foot"><button class="btn small" type="button" id="setup_again">Relancer l'assistant</button></div>`,
        "Reprend pas à pas Sonarr, Radarr, les affiches et l'adresse du hub. Le compte administrateur n'est pas touché."),
  };
  $('#settingsForm').innerHTML = `
  <nav id="setNav" aria-label="Rubriques des paramètres">${PANES.map(([id, l]) => `<button type="button" data-pane="${id}">${l}</button>`).join('')}</nav>
  <div class="panes">${PANES.map(([id, l, intro]) => `<section class="pane" data-pane="${id}" hidden><header class="pane-head"><h2>${l}</h2><p class="hint">${intro}</p></header>${body[id]}</section>`).join('')}
  <div class="savebar"><span class="hint" id="saveInfo" role="status"></span><button class="btn" type="button" id="undoAll">Annuler</button><button class="btn primary" type="button" id="saveAll">Enregistrer</button></div></div>`;
  S.base = Object.fromEntries(settingFields().map(x => [x.id, fieldVal(x)]));
  for (const [id, v] of pending) { const x = $('#' + id); if (x) x.type === 'checkbox' ? x.checked = v : x.value = v; }
  opened.forEach(id => { const x = id && $('#' + id); if (x) x.open = true; });
  let last = S.pane; try { last = last || localStorage.getItem(PANE_STORE); } catch (e) {}
  openPane(last); markChanges();
  loadSessions().catch(() => {});
  api('GET', '/api/apikey').then(r => { $('#api_key').value = r.key || ''; $('#api_wkey').value = r.write_key || ''; }).catch(() => {});
}
$('#settingsForm').oninput = $('#settingsForm').onchange = markChanges;
const disksForm = () => ({
  fragile: { enabled: $('#fr_on').checked, max_mbs: +$('#fr_mbs').value || 0, hours: $('#fr_hours').value.trim() },
  pool: { url: $('#pl_url').value.trim(), user: $('#pl_user').value.trim(), api_key: $('#pl_key').value, name: $('#pl_name').value.trim() || 'DATA2', hold: $('#pl_hold').checked },
});
$('#settingsForm').onclick = async e => {
  const id = e.target.id;
  try {
    if (e.target.dataset.pane && e.target.closest('#setNav')) { openPane(e.target.dataset.pane); window.scrollTo(0, 0); }
    if (e.target.dataset.preset) { $('#q_cq').value = e.target.dataset.preset; markChanges(); }
    if (id === 'undoAll') loadSettings();
    if (id === 'saveAll') {
      await api('PUT', '/api/settings', {
        quality: { cq: +$('#q_cq').value, preset: $('#q_preset').value, tune: $('#q_tune').value, lookahead: +$('#q_look').value, bframes: +$('#q_bf').value, cpu_crf: +$('#q_crf').value, cpu_preset: $('#q_cpu_preset').value, maxrate_pct: +$('#q_cap').value, qsv_quality: +$('#q_qsv').value, qsv_preset: $('#q_qsv_preset').value, amd_qp: +$('#q_amd').value },
        replace_mode: $('#replace_mode').value, keep_original: { days: +$('#ko_days').value || 0, min_free_gb: +$('#ko_free').value || 0 },
        rename: { enabled: $('#rn_en').checked, strip_tag: $('#rn_tag').checked, pad3: $('#rn_pad').checked },
        tolerance_s: +$('#tol').value, min_gain_pct: +$('#gain').value, max_attempts: +$('#att').value,
        av1: { reencode: $('#av1_en').checked, max_growth_pct: +$('#av1_grow').value },
        audio_compat: { enabled: $('#ac_en').checked, bitrate_kbps: +$('#ac_kbps').value || 384 },
        pretest: $('#pre_on').checked, queue_order: $('#q_order').value, high_delta: +$('#hi_delta').value || 4, space: { label: $('#sp_label').value.trim() || 'DATA2', alert_pct: +$('#sp_pct').value || 0 }, metrics: { enabled: $('#met_on').checked },
        vmaf: { every: +$('#vm_every').value || 0, seconds: +$('#vm_sec').value || 20, min_score: +$('#vm_min').value || 0, keep_below: $('#vm_keep').checked },
        scan: { level: $('#scan_level').value, concurrency: +$('#scan_conc').value }, lease_s: +$('#lease').value, sonarr: { url: $('#sn_url').value, api_key: $('#sn_key').value, unmonitor_done: $('#sn_unmon').checked, protect: $('#sn_prot').checked, rescan: $('#sn_rescan').checked }, radarr: { url: $('#ra_url').value, api_key: $('#ra_key').value, unmonitor_done: $('#ra_unmon').checked, protect: $('#ra_prot').checked, rescan: $('#ra_rescan').checked }, posters: { tmdb_key: $('#tm_key').value, omdb_key: $('#om_key').value, language: $('#po_lang').value }, public_url: $('#pub').value.trim(), remote_url: $('#rem_url').value.trim(), notify: { url: $('#nt_url').value.trim(), recipient: $('#nt_to').value.trim() || 'admin', finished: $('#nt_fin').checked }, ...disksForm(), wake: { url: $('#wk_url').value.trim() }, transfer: transferForm(), backup_copy: { dir: $('#bc_dir').value.trim(), keep: +$('#bc_keep').value || 4 }, quarantine_alert_gb: +$('#q_alert').value || 0
      });
      toast('Paramètres enregistrés.'); loadSettings();
    }
    if (id === 'sn_test') {
      await api('PUT', '/api/settings', { sonarr: { url: $('#sn_url').value, api_key: $('#sn_key').value, unmonitor_done: $('#sn_unmon').checked, protect: $('#sn_prot').checked, rescan: $('#sn_rescan').checked } });
      markSaved('sn_');
      const r = await api('POST', '/api/settings/sonarr-test'); toast(`Sonarr ${r.version} : ${r.series} séries`);
    }
    if (id === 'ra_test') {
      await api('PUT', '/api/settings', { radarr: { url: $('#ra_url').value, api_key: $('#ra_key').value, unmonitor_done: $('#ra_unmon').checked, protect: $('#ra_prot').checked, rescan: $('#ra_rescan').checked } });
      markSaved('ra_');
      const r = await api('POST', '/api/settings/radarr-test'); toast(`Radarr ${r.version} : ${r.movies} films`);
    }
    if (id === 'bk_export') {
      const secs = $$('.bk_sec:checked').map(x => x.value);
      if (!secs.length) return toast('Cochez au moins une catégorie');
      const n = await exportConfig(secs, $('#bk_secrets').checked);
      toast(`Configuration exportée (${n} catégorie${n > 1 ? 's' : ''})`);
    }
    if (id === 'bk_import') {
      const r = await importConfig(await pickFile());
      if (r) { toast(`Configuration importée : ${r.applied.length} catégorie${r.applied.length > 1 ? 's' : ''}`); S.hash.library = ''; loadSettings(); }
    }
    if (id === 'setup_again') {
      await api('POST', '/api/setup/restart'); clearTimeout(timer); return boot();
    }
    if (id === 'po_test') {
      await api('PUT', '/api/settings', { posters: { tmdb_key: $('#tm_key').value, omdb_key: $('#om_key').value, language: $('#po_lang').value } });
      markSaved('tm_', 'om_', 'po_');
      const r = await api('POST', '/api/settings/posters-test'); toast('Affiches : ' + Object.entries(r).map(([k, v]) => k.toUpperCase() + ' ' + v).join(' · '), 6000);
    }
    if (id === 'jf_test') {
      const r = await api('POST', '/api/settings/jellyfin-test', { url: $('#jf_url').value.trim(), key: $('#jf_key').value });
      toast(`Jellyfin répond : ${r.sessions} session(s), ${r.watching} lecture(s) depuis l'extérieur`, 6000);
    }
    if (id === 'jf2_test') {
      const r = await api('POST', '/api/settings/jellyfin-test', { slot: 2, url: $('#jf2_url').value.trim(), key: $('#jf2_key').value });
      toast(`Second Jellyfin : ${r.sessions} session(s), ${r.watching} lecture(s) depuis l'extérieur`, 6000);
    }
    if (id === 'jfr_test' || id === 'jf2r_test') {
      const two = id === 'jf2r_test';
      await api('POST', '/api/settings/jellyfin-refresh-test', { slot: two ? 2 : 1, url: $(two ? '#jf2_url' : '#jf_url').value.trim(), key: $(two ? '#jf2_rkey' : '#jf_rkey').value });
      toast((two ? 'Second Jellyfin' : 'Jellyfin') + ' : clé « Reencodearr » acceptée', 6000);
    }
    if (id === 'nt_test') {
      await api('PUT', '/api/settings', { notify: { url: $('#nt_url').value.trim(), recipient: $('#nt_to').value.trim() || 'admin', finished: $('#nt_fin').checked } });
      markSaved('nt_');
      await api('POST', '/api/settings/notify-test'); toast('Message de test envoyé : vérifiez WhatsApp.', 6000);
    }
    if (id === 'pl_test') {
      await api('PUT', '/api/settings', { pool: disksForm().pool });
      markSaved('pl_');
      const r = await api('POST', '/api/settings/pool-test');
      toast(`${r.name} : ${r.status}${r.operation ? `, ${r.operation} en cours${r.pct != null ? ` (${r.pct} %)` : ''}` : ', aucune opération en cours'}`, 6000);
    }
    if (id === 'disks_new') {
      if (!await ask('Nouveaux disques installés', 'Le mode « disques fragiles » est coupé et Jellyfin est de nouveau prévenu <b>épisode par épisode</b>. La file n\'est pas relancée.', 'Confirmer')) return;
      const r = await api('POST', '/api/disks/renewed');
      toast('Réglages normaux rétablis.' + (r.paused ? ' La file est toujours en pause.' : ''), 6000); loadSettings(true, ['fr_on', 'jf_group']);
    }
    if (id === 'po_clear') { const r = await api('DELETE', '/api/posters/cache'); toast(r.removed + ' fichier(s) du cache supprimé(s)'); S.hash.library = ''; }
    const ak = e.target.dataset;
    if (ak.akshow) { const k = $('#' + ak.akshow); k.type = k.type === 'password' ? 'text' : 'password'; e.target.textContent = k.type === 'password' ? 'Afficher' : 'Masquer'; }
    if (ak.akcopy) {
      const el = $('#' + ak.akcopy);
      if (await copyText(el.value)) toast('Clé copiée');
      else { el.type = 'text'; el.select(); toast('Copie impossible ici : la clé est sélectionnée, faites Ctrl+C', 6000); }
    }
    if (ak.akregen) {
      const w = ak.akregen === 'write';
      if (!await ask('Régénérer la clé d\'API ' + (w ? 'écriture' : 'lecture'), 'Une nouvelle clé est créée et <b>l\'ancienne est refusée tout de suite</b> : les outils qui l\'utilisent (Leanarr, Homepage…) devront recevoir la nouvelle.', 'Régénérer', true)) return;
      const r = await api('POST', '/api/apikey/regenerate', { kind: ak.akregen }); $(w ? '#api_wkey' : '#api_key').value = r.key; toast('Nouvelle clé créée');
    }
    if (id === 'sess_close') {
      const r = await api('POST', '/api/sessions/close-others'); toast(r.closed + ' autre(s) session(s) fermée(s)'); loadSessions();
    }
    if (id === 'pw_btn') { await api('POST', '/api/password', { old: $('#pw_old').value, new: $('#pw_new').value }); toast('Mot de passe changé, reconnexion…'); setTimeout(showLogin, 1200); }
    if (id === 'originals') return openOriginals();
    if (id === 'purge') {
      if (!await ask('Vider la quarantaine', '<b>Tout le contenu de la quarantaine est supprimé définitivement.</b>', 'Supprimer définitivement', true)) return;
      const r = await api('DELETE', '/api/quarantine?confirm=yes'); toast(r.files + ' fichier(s) supprimé(s)'); loadSettings(true);
    }
  } catch (err) { toast('Erreur : ' + err.message, 6000); }
};

boot().catch(showLogin);
