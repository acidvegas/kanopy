// kanopy - Developed by acidvegas (https://github.com/acidvegas)
// static/utils.js

const $ = (sel) => document.querySelector(sel);


/* ---------- helpers ---------- */

async function api(method, url, body) {
	const headers = body ? { 'Content-Type': 'application/json' } : {};
	const write   = method !== 'GET';
	if (write) KB.writing++; // stream events wait until this write's reply is in, so the page never reloads for its own change
	let res;
	try {
		res = await fetch(url, { method, headers, body: body ? JSON.stringify(body) : undefined });
	} finally {
		if (write) KB.writing--;
	}
	if (res.headers.get('X-Revision-Was') !== null && +res.headers.get('X-Revision-Was') === KB.revision) KB.revision = +res.headers.get('X-Revision'); // our own write is already on screen; reads and others' changes leave it for the event stream
	else if (!KB.revision && res.headers.get('X-Revision')) KB.revision = +res.headers.get('X-Revision'); // the first load is what is on screen
	if (KB.behind && KB.behind <= KB.revision) KB.behind = 0; // the held-back event was this write, or is older than what is now on screen
	if (write && !KB.writing && KB.behind) setTimeout(() => kbPoll(KB.behind).catch(() => {})); // someone else's change came in during the write
	if (res.status === 401 && !url.startsWith('/api/login')) {
		KB.me = null;
		kbLiveStop();
		authShow('login');
		throw new Error('sign in first');
	}
	const data = await res.json().catch(() => ({}));
	if (!res.ok) {
		const err = new Error(data.error || res.statusText);
		err.status = res.status;
		throw err;
	}
	return data;
}

function ask({ title, text = '', value = null, ok = 'OK', danger = false, path = false, secret = false, check = null }) { // check: label for an on-by-default switch; OK then resolves to its state
	return new Promise((resolve) => {
		const dlg   = $('#dialog');
		const input = $('#dlg-input');
		$('#dlg-title').textContent = title;
		$('#dlg-text').textContent  = text;
		$('#dlg-ok').textContent    = ok;
		$('#dlg-ok').classList.toggle('danger', danger);
		input.hidden = value === null;
		input.type   = secret ? 'password' : 'text';
		input.value  = value ?? '';
		$('#dlg-check').hidden = check === null;
		$('#dlg-check b').textContent = check ?? '';
		$('#dlg-check input').checked = true;
		dlg.returnValue = '';
		dlg.showModal();
		if (!input.hidden) input.focus();
		dlg.addEventListener('close', () => resolve(dlg.returnValue === 'ok' ? (check !== null ? $('#dlg-check input').checked : value === null ? true : answer(input.value, path, secret)) : null), { once: true });
	});
}

function answer(text, path, secret) {
	if (secret) return text;
	text = text.trim();
	return path ? text.replace(/^\/+|\/+$/g, '') : text;
}

function grip(handle, prop, target, size) {
	const saved = store(prop);
	if (saved) target.style.setProperty(prop, saved);
	handle.addEventListener('dblclick', () => { target.style.removeProperty(prop); store(prop, null); });
	handle.addEventListener('pointerdown', (e) => {
		e.preventDefault();
		handle.setPointerCapture(e.pointerId);
		document.body.classList.add('dragging');
		const move = (ev) => target.style.setProperty(prop, size(ev));
		handle.addEventListener('pointermove', move);
		handle.addEventListener('pointerup', () => {
			handle.removeEventListener('pointermove', move);
			document.body.classList.remove('dragging');
			store(prop, target.style.getPropertyValue(prop));
		}, { once: true });
	});
}

async function guard(fn) {
	try { await fn(); } catch (err) { toast(err.message, true); }
}

function store(key, value) {
	try {
		if (value === undefined) return JSON.parse(localStorage.getItem('kanban:' + key));
		localStorage.setItem('kanban:' + key, JSON.stringify(value));
	} catch { return null; }
}

let toastTimer;
function toast(msg, error = false) {
	const el = $('#toast');
	el.textContent = msg;
	el.classList.toggle('error', error);
	if (el.matches(':popover-open')) el.hidePopover();
	el.showPopover(); // shown again so it lands above any dialog opened since
	clearTimeout(toastTimer);
	toastTimer = setTimeout(() => el.matches(':popover-open') && el.hidePopover(), error ? 5000 : 2200);
}


const KB = {
	revision  : 0,
	live      : null, // EventSource on /api/events while the tab is visible
	behind    : 0,    // a newer revision skipped because an edit, drag or write was in progress
	writing   : 0,    // writes waiting on their reply
	projects  : [],
	tasks     : [],
	labels    : [],
	teams     : [],
	project   : undefined,
	task      : null,
	doneLimit : 25,
	commentsShown : 30,
	selecting : false,
	loadSeq   : 0,
	routeSeq  : 0,
	patchSeq  : 0,
	thumbs    : new Map(), // attachment id -> Promise of a blob URL, for the open task
	thumbsFor : null,
	picked    : new Set(),
	archived  : false,
	view      : 'board',
	month     : new Date(new Date().getFullYear(), new Date().getMonth(), 1),
	calSort   : [],
	collapsed : new Set(store('kbCollapsed') || [])
};

const STATUS = { todo: 'To-Do', doing: 'Doing', done: 'Done' };
const PREFS  = ['notify_remind', 'notify_due', 'notify_digest', 'notify_agent', 'notify_mention', 'notify_assign', 'notify_activity']; // which pushes go to your ntfy topic
const browserZone = () => { try { return Intl.DateTimeFormat().resolvedOptions().timeZone || ''; } catch { return ''; } };
const KINDS  = { blocking: 'blocks', blocked: 'blocked by', subtask: 'subtask', parenttask: 'parent', related: 'related', duplicates: 'duplicates', duplicateof: 'duplicate of', precedes: 'precedes', follows: 'follows' };
const PRIO   = ['none', 'low', 'medium', 'high', 'urgent', 'do now'];

const SVG = {
	chat  : '<svg viewBox="0 0 24 24"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg>',
	reply : '<svg viewBox="0 0 24 24"><path d="M9 17 4 12l5-5"/><path d="M20 18v-2a4 4 0 0 0-4-4H4"/></svg>',
	link  : '<svg viewBox="0 0 24 24"><path d="M10 13a5 5 0 0 0 7.5.5l3-3a5 5 0 0 0-7-7l-1.7 1.7"/><path d="M14 11a5 5 0 0 0-7.5-.5l-3 3a5 5 0 0 0 7 7l1.7-1.7"/></svg>',
	chev  : '<svg class="chev" viewBox="0 0 24 24"><path d="m9 6 6 6-6 6"/></svg>',
	check : '<svg viewBox="0 0 24 24"><rect x="3" y="3" width="18" height="18" rx="3"/><path d="m8 12 3 3 5-6"/></svg>',
	clip  : '<svg viewBox="0 0 24 24"><path d="m21 12-8.5 8.5a5 5 0 0 1-7-7L14 5a3.5 3.5 0 0 1 5 5l-8.5 8.5a2 2 0 0 1-3-3L15 8"/></svg>',
	down  : '<svg viewBox="0 0 24 24"><path d="M12 4v12M6 10l6 6 6-6M4 20h16"/></svg>',
	back  : '<svg viewBox="0 0 24 24"><path d="M19 12H5M12 19l-7-7 7-7"/></svg>',
	expand: '<svg viewBox="0 0 24 24"><path d="M15 3h6v6M9 21H3v-6M21 3l-7 7M3 21l7-7"/></svg>',
	panel : '<svg viewBox="0 0 24 24"><rect x="3" y="4" width="18" height="16" rx="2"/><path d="M14 4v16"/></svg>',
	prev  : '<svg viewBox="0 0 24 24"><path d="m15 6-6 6 6 6"/></svg>',
	next  : '<svg viewBox="0 0 24 24"><path d="m9 6 6 6-6 6"/></svg>',
	clock : '<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></svg>',
	edit  : '<svg viewBox="0 0 24 24"><path d="M12 20h9"/><path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4z"/></svg>',
	plus  : '<svg viewBox="0 0 24 24"><path d="M12 5v14M5 12h14"/></svg>',
	repeat: '<svg viewBox="0 0 24 24"><path d="m17 2 4 4-4 4"/><path d="M3 11V9a3 3 0 0 1 3-3h15"/><path d="m7 22-4-4 4-4"/><path d="M21 13v2a3 3 0 0 1-3 3H3"/></svg>',
	proj  : '<svg viewBox="0 0 24 24"><rect x="3" y="4" width="18" height="16" rx="2"/><path d="M9 4v16M15 4v16"/></svg>',
	trash : '<svg viewBox="0 0 24 24"><path d="M3 6h18M8 6V4a1 1 0 0 1 1-1h6a1 1 0 0 1 1 1v2M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6M10 11v6M14 11v6"/></svg>',
	x     : '<svg viewBox="0 0 24 24"><path d="M18 6 6 18M6 6l12 12"/></svg>',
	leave : '<svg viewBox="0 0 24 24"><path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4M16 17l5-5-5-5M21 12H9"/></svg>',
	folder: '<svg viewBox="0 0 24 24"><path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/></svg>',
	hook  : '<svg viewBox="0 0 24 24"><path d="M18 16.98h-5.99c-1.1 0-1.95.94-2.48 1.9A4 4 0 0 1 2 17c.01-.7.2-1.4.57-2"/><path d="m6 17 3.13-5.78c.53-.97.1-2.18-.5-3.1a4 4 0 1 1 6.89-4.06"/><path d="m12 6 3.13 5.73C15.66 12.7 16.9 13 18 13a4 4 0 0 1 0 8"/></svg>'
};

const esc     = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);
const linkify = (md) => md.replace(/(^|[\s(])#(\d+)\b/g, (m, pre, id) => `${pre}[#${id}](${taskHref(id)})`);
const mdHtml  = (text) => extMedia(DOMPurify.sanitize(marked.parse(linkify(text).replace(/^(\s*(?:[-*+]|\d+[.)])\s+\[[ xX]\]\s+\d+[.)]) /gm, '$1\u00a0')), { FORBID_ATTR: ['id', 'name', 'class', 'style'], FORBID_TAGS: ['style', 'form'] }).replace(/<table>/g, '<div class="md-table"><table>').replace(/<\/table>/g, '</table></div>')); // wide tables scroll inside their own box; user markup must not clobber or restyle the app's own elements; "- [ ] 1. step" keeps its number on the checkbox line instead of nesting a numbered list
const extMedia = (html) => { // images and media from other sites wait for a click, so whoever wrote the text cannot log who opens it
	const t = document.createElement('template');
	t.innerHTML = html;
	const ext = (url) => { try { const u = new URL(url, location.href); return !['data:', 'blob:'].includes(u.protocol) && u.origin !== location.origin; } catch { return true; } }; // parsed the way the browser would, so //host, \\host and odd spacing all count
	for (const el of t.content.querySelectorAll('[srcset]')) el.removeAttribute('srcset'); // which candidate loads is up to the browser, so none do
	for (const el of t.content.querySelectorAll('[poster], image, source')) for (const a of ['poster', 'href', 'xlink:href', 'src']) if (el.hasAttribute(a) && ext(el.getAttribute(a))) el.removeAttribute(a);
	for (const el of t.content.querySelectorAll('[src]')) {
		const src = el.getAttribute('src');
		if (!ext(src)) continue;
		if (el.tagName !== 'IMG') { el.removeAttribute('src'); continue; }
		const btn = document.createElement('button');
		let host = 'another site';
		try { host = new URL(src, location.href).host; } catch {}
		btn.type = 'button';
		btn.className = 'md-ext-img';
		btn.dataset.src = src;
		btn.dataset.alt = el.getAttribute('alt') || '';
		btn.textContent = `Show image from ${host}`;
		el.replaceWith(btn);
	}
	return t.innerHTML;
};
const pane    = () => KB.view === 'task' ? $('#taskpage') : $('#drawer');
const narrow  = () => matchMedia('(max-width: 800px)').matches;
const taskHref = (id) => ['task', 'activity'].includes(KB.view) || narrow() ? `#/task/${id}` : `${kbBase()}/${id}`; // phones open the full page, not the side panel
const kbView  = () => KB.view === 'calendar' ? 'calendar' : 'board';
const kbBase  = () => `#/${kbView()}/${KB.project ?? 'all'}`;
const ymd     = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
const project = (id) => KB.projects.find((p) => p.id === id);
const tint    = (id) => { let p = project(id); while (p && !p.color) p = project(p.parent_id); return p?.color || ''; };
const chip    = (l, extra = '') => { const m = KB.labels.find((x) => x.name === l); const c = m?.color; return `<span class="chip${m ? '' : ' foreign'}" data-ns="${esc(l.split(':')[0])}"${c ? ` style="--c:${c}"` : ''}>${esc(l)}${extra}</span>`; };
const COLORS  = ['#a78bfa', '#f472b6', '#f87171', '#fb923c', '#fbbf24', '#4ade80', '#2dd4bf', '#22d3ee', '#60a5fa', '#94a3b8'];
const size    = (n) => n < 1024 ? `${n} B` : n < 1048576 ? `${(n / 1024).toFixed(0)} KB` : `${(n / 1048576).toFixed(1)} MB`;
const inbox   = () => KB.projects.find((p) => p.title === 'Inbox' && !p.parent_id && p.role >= 2) || KB.projects.find((p) => p.role >= 2);
const face    = (name) => { // the picture alone, or initials on a color worked out from the name
	const u = (KB.users || []).find((x) => x.username === name);
	let h = 0;
	for (const c of name) h = (h * 31 + c.charCodeAt(0)) % 997;
	return u?.avatar_at ? `<img class="av" src="/api/users/${u.id}/avatar?v=${encodeURIComponent(u.avatar_at)}" alt="" title="${esc(name)}" data-profile="${esc(name)}">` : `<i class="av" style="--c:${COLORS[h % COLORS.length]}" title="${esc(name)}" data-profile="${esc(name)}">${esc(name.slice(0, 2))}</i>`;
};
const avatar  = (name) => { // the picture with their status emoji on its corner
	const u = (KB.users || []).find((x) => x.username === name);
	return u?.status?.emoji ? `<span class="av-wrap">${face(name)}<b class="av-status" title="${esc(u.status.text || '')}">${esc(u.status.emoji)}</b></span>` : face(name);
};


/* ---------- data ---------- */

async function kbLoad() {
	const seq   = ++KB.loadSeq;
	const query = '?' + new URLSearchParams({ ...(KB.project ? { project: KB.project } : {}), ...(KB.view !== 'calendar' ? { done_limit: KB.doneLimit } : {}) }); // the calendar needs every task; elsewhere only the newest done ones load
	const [p, t, l, me, u, tm, pp] = await Promise.all([api('GET', '/api/projects'), api('GET', '/api/tasks' + query), api('GET', '/api/labels'), api('GET', '/api/me'), api('GET', '/api/users'), api('GET', '/api/teams'), KB.project ? api('GET', `/api/projects/${KB.project}/people`).catch(() => ({ people: [] })) : { people: [] }]);
	if (seq !== KB.loadSeq) return; // a newer load is on its way
	KB.projects = p.projects;
	KB.tasks    = t.tasks;
	KB.doneTotal = t.done_total ?? t.tasks.filter((x) => x.status === 'done').length;
	KB.labels   = l.labels;
	KB.me       = me;
	if (browserZone() && me.timezone_auto !== browserZone() && !KB.zoneSent) { KB.zoneSent = true; api('PATCH', '/api/me', { timezone_auto: browserZone() }).catch(() => {}); } // pushes follow your own clock unless you pick a timezone
	KB.users    = u.users;
	KB.teams    = tm.teams;
	KB.people   = { project: KB.project, names: pp.people };
	meRender();
	kbTree();
	kbRender();
	kbLive();
}

function kbLive() {
	if (KB.live || !KB.me || document.hidden) return;
	KB.live = new EventSource('/api/events'); // the first event is the current revision, so opening it also catches up
	KB.live.onmessage = (e) => kbPoll(+e.data).catch(() => {});
	KB.live.onerror   = () => { // the browser retries a dropped connection itself, but gives up for good on an error reply (a 502 while kanopy restarts)
		if (KB.live?.readyState !== EventSource.CLOSED) return;
		kbLiveStop();
		setTimeout(kbLiveRetry, 5000);
	};
}

function kbLiveRetry() {
	if (!KB.me || document.hidden || KB.live) return; // signed out, hidden (showing the tab reopens it) or already back
	api('GET', '/api/revision').then(kbLive, () => setTimeout(kbLiveRetry, 5000)); // a 401 signs the page out; anything else tries again
}

function kbLiveStop() {
	KB.live?.close();
	KB.live = null;
}

async function kbPoll(revision) {
	if (revision === KB.revision) KB.behind = 0; // already on screen, nothing to retry
	if (!KB.me || document.hidden || !revision || revision === KB.revision) return;
	if (KB.writing) { KB.behind = revision; return; } // decided once the write's reply says whether this was our own change
	const typing = document.activeElement?.matches('input, textarea, select') && document.activeElement.closest('#drawer, #taskpage, #settings'); // the board filter does not count
	const busy   = $('#dialog').open || pane()?.querySelector('.desc-edit') || typing || document.querySelector('.sortable-chosen');
	KB.behind    = busy ? revision : 0; // retried after the edit or drag
	if (busy) return;
	KB.revision = revision;
	if (KB.reloading) { KB.again = true; return; } // a burst of changes: one more reload after this one, not one each
	KB.reloading = true;
	try {
		do {
			KB.again = false;
			await kbLoad();
			if (KB.task) await kbRefreshTask(KB.task.id).catch(() => kbLost());
		} while (KB.again);
	} finally {
		KB.reloading = false;
	}
}

async function kbRefreshTask(id) {
	if (KB.task?.id !== id) return;
	KB.task = await api('GET', `/api/tasks/${id}`);
	kbDrawer();
}

async function kbTaskSaved(task) {
	KB.task = task;
	kbDrawer();
	await kbLoad();
}


/* ---------- sidebar ---------- */

function kbTree() {
	const nav    = $('#kb-tree');
	const open   = KB.projects.reduce((n, p) => n + p.open, 0);
	const hidden = (p) => p.path.split('/').slice(0, -1).some((_, i, a) => KB.collapsed.has(p.path.split('/').slice(0, i + 1).join('/')));
	const parent = (p) => KB.projects.some((c) => c.parent_id === p.id && (KB.archived || !c.archived));
	const mine   = $('#kb-filter').value.trim() === '@me';
	const words  = $('#kb-filter').value.toLowerCase().split(/\s+/).filter((w) => w && !/^[#@]|:/.test(w)); // plain words; #id, @user and labels leave the tree alone
	const teams  = $('#kb-filter').value.toLowerCase().split(/\s+/).filter((w) => w.startsWith('team:')).map((w) => kbTeam(w.slice(5))).filter(Boolean); // known teams only
	const hit    = (p) => words.every((w) => p.path.toLowerCase().includes(w));
	const pool   = teams.length ? KB.projects.filter((p) => teams.every((t) => t.has(p.id))) : null; // team:name keeps that team's projects
	const shown  = words.length && (pool || KB.projects).some(hit) ? (pool || KB.projects).filter(hit) : pool;
	const keep   = shown ? new Set(shown.flatMap((p) => p.path.split('/').map((_, i, a) => a.slice(0, i + 1).join('/')))) : null; // matches plus their parents; no match = text is about tasks, show every project
	nav.innerHTML = `<a class="item${KB.project === null && !mine ? ' active' : ''}" href="#/${kbView()}/all" data-all="1" style="--depth:0">${SVG.proj}<span>All tasks</span><b class="count">${open}</b></a>` +
		`<a class="item${KB.project === null && mine ? ' active' : ''}" href="#/${kbView()}/all" data-mine="1" style="--depth:0">${avatar(KB.me?.username || '?')}<span>Assigned to me</span></a>`;
	for (const p of KB.projects) {
		if ((p.archived && !KB.archived && p.id !== KB.project) || (keep ? !keep.has(p.path) : hidden(p))) continue;
		const depth = p.path.split('/').length - 1;
		const chev  = parent(p) ? `<i class="chev-btn" data-path="${esc(p.path)}">${SVG.chev}</i>` : '<i class="chev-pad"></i>';
		const dot   = p.color ? `<i class="dot" style="--c:${p.color}"></i>` : '<i class="dot none"></i>';
		nav.insertAdjacentHTML('beforeend', `<a class="item project${p.id === KB.project ? ' active' : ''}${p.archived ? ' archived' : ''}${KB.collapsed.has(p.path) ? '' : ' open'}" href="#/${kbView()}/${p.id}" draggable="true" style="--depth:${depth}">${chev}${dot}<span>${esc(p.title)}</span>${p.open ? `<b class="count">${p.open}</b>` : ''}</a>`);
	}
	const archived = KB.projects.filter((p) => p.archived).length;
	if (archived) nav.insertAdjacentHTML('beforeend', `<button class="link-btn" id="kb-archived">${KB.archived ? 'Hide' : 'Show'} archived (${archived})</button>`);
}


/* ---------- board ---------- */

function kbTeam(name) {
	const team = KB.teams.find((t) => t.name.toLowerCase() === name);
	if (!team) return null;
	const out = new Set(team.projects);
	for (let grew = true; grew;) { grew = false; for (const p of KB.projects) if (!out.has(p.id) && out.has(p.parent_id)) { out.add(p.id); grew = true; } } // shared projects and their sub-projects, by parent links
	return out;
}

function kbMatch(task) {
	const terms = $('#kb-filter').value.toLowerCase().split(/\s+/).filter(Boolean).map((term) => term === '@me' && KB.me ? '@' + KB.me.username : term);
	const hay   = `#${task.id} ${task.title} ${task.project} ${task.labels.join(' ')} p${task.priority} ${task.assignees.map((a) => '@' + a).join(' ')}`.toLowerCase();
	return terms.every((term) => {
		const team = term.startsWith('team:') && kbTeam(term.slice(5)); // team:name = tasks on projects shared with that team; an unknown team matches as text
		return team ? team.has(task.project_id) : hay.includes(term);
	});
}

function kbCard(t) {
	const today = new Date().toLocaleDateString('en-CA'); // local YYYY-MM-DD
	const due   = t.due ? t.due.slice(0, 10) : '';
	const late  = due && t.status !== 'done' ? (due < today ? ' late' : due === today ? ' soon' : '') : '';
	const proj  = KB.project === null || t.project_id !== KB.project ? `<span class="proj">${tint(t.project_id) ? `<i class="dot" style="--c:${tint(t.project_id)}"></i>` : ''}${esc(KB.project ? t.project.slice(project(KB.project).path.length + 1) : t.project)}</span>` : '';
	const foot  = [
		...t.labels.map((l) => chip(l)),
		due ? `<span class="due${late}">${SVG.clock}${new Date(due + 'T00:00').toLocaleDateString(undefined, { month: 'short', day: 'numeric' })}</span>` : '',
		t.repeat ? `<span title="Repeats ${esc(t.repeat)}">${SVG.repeat}</span>` : '',
		t.checks[1] ? `<span class="${t.checks[0] === t.checks[1] ? 'ok' : ''}">${SVG.check}${t.checks[0]}/${t.checks[1]}</span>` : '',
		t.comments ? `<span>${SVG.chat}${t.comments}</span>` : '',
		t.files ? `<span>${SVG.clip}${t.files}</span>` : '',
		(t.people || t.assignees).length ? `<span class="avs" title="${esc((t.people || t.assignees).join(', '))}">${(t.people || t.assignees).map(avatar).join('')}</span>` : '', // who made it, who has it and who commented
		t.status === 'doing' && t.claimed_by ? `<span class="claim" title="Being worked on by ${esc(t.claimed_by)}">${esc(t.claimed_by.split(' #')[0])}</span>` : ''
	].join('');
	return `<div class="card${t.id === KB.task?.id ? ' active' : ''}${KB.picked.has(t.id) ? ' picked' : ''}" data-id="${t.id}">
		<div class="meta"><span class="id">#${t.id}</span>${proj}${t.priority ? `<span class="prio p${t.priority}">${PRIO[t.priority]}</span>` : ''}<a class="open-new" href="#/task/${t.id}" target="_blank" rel="noopener" draggable="false" title="Open in a new tab" aria-label="Open #${t.id} in a new tab">${SVG.expand}</a></div>
		<div class="title">${esc(t.title)}</div>
		${foot ? `<div class="foot">${foot}</div>` : ''}
	</div>`;
}

function kbBoard() {
	const visible  = KB.tasks.filter(kbMatch);
	const filtered = visible.length !== KB.tasks.length;
	for (const status of Object.keys(STATUS)) {
		let list = visible.filter((t) => t.status === status);
		const col = $(`.column[data-status="${status}"]`);
		col.querySelector('.count').textContent = status === 'done' && !filtered ? KB.doneTotal : list.length;
		if (status === 'done') {
			list = list.sort((a, b) => (b.done_at || '').localeCompare(a.done_at || ''));
			col.querySelector('.more').hidden = (filtered ? list.length : KB.doneTotal) <= KB.doneLimit;
			list = list.slice(0, KB.doneLimit);
		}
		col.querySelector('.cards').innerHTML = list.map(kbCard).join('');
	}
	const p = project(KB.project);
	if (!(p && $('#kb-desc .desc-input') && $('#kb-desc').dataset.pid === String(p.id))) descRender(p); // keep an open description edit
	bulkBar();
}

function kbTitle() {
	const p    = project(KB.project);
	const page = { search: 'Search', settings: 'Settings', inbox: 'Inbox', task: 'Task', user: KB.profileName }[KB.view] || `${p ? p.title : 'All tasks'}${KB.view === 'activity' ? ' activity' : ''}`;
	document.title = `${KB.task ? `#${KB.task.id} ${KB.task.title}` : page} · Kanopy`;
}

function kbBar() {
	const p = project(KB.project);
	$('#crumb').innerHTML = '';
	(p ? p.path.split('/') : ['All tasks']).forEach((part, i, parts) => {
		if (i) $('#crumb').insertAdjacentHTML('beforeend', '<span class="sep">/</span>');
		const span = document.createElement('span');
		span.textContent = part;
		if (i < parts.length - 1) span.className = 'dim';
		$('#crumb').append(span);
	});
	const page = { search: 'Search', settings: 'Settings', inbox: 'Inbox', task: KB.task ? `Task #${KB.task.id}` : 'Task', user: KB.profileName }[KB.view];
	if (page) $('#crumb').textContent = page;
	if (KB.view === 'activity') $('#crumb').insertAdjacentHTML('beforeend', '<span class="sep">/</span><span>Activity</span>');
	const names = p && !page && KB.people?.project === p.id ? KB.people.names : []; // shown only once someone besides the owner can see it
	if (names.length > 1) $('#crumb').insertAdjacentHTML('beforeend', `<span class="people">${names.slice(0, 10).map(avatar).join('')}${names.length > 10 ? `<span class="dim">and ${names.length - 10} other${names.length > 11 ? 's' : ''}</span>` : ''}</span>`);
	kbTitle();
	$('#kb-project-ops').hidden = !p || !!page || p.role < 1; // anyone who can see a project can export it
	for (const id of ['#kb-access', '#kb-rename', '#kb-archive']) $(id).hidden = !p || p.role < 3;
	$('#kb-delete').hidden      = !p || p.role < 4;
	$('#nav-inbox').classList.toggle('active', KB.view === 'inbox');
	$('#kb-new-task').hidden    = !!page || KB.view === 'activity';
	$('#kb-activity').hidden    = !p || !!page;
	$('#kb-activity').classList.toggle('on', KB.view === 'activity');
	$('#kb-more').hidden = $('#kb-project-ops').hidden && $('#kb-activity').hidden;
	$('#bar').classList.remove('more-open');
	$('#kb-select').hidden      = KB.view !== 'board';
	$('#kb-select').classList.toggle('on', KB.selecting);
	$('#nav-search').classList.toggle('active', KB.view === 'search');
	$('#nav-settings').classList.toggle('active', KB.view === 'settings');
	$('#cal-ops').hidden        = KB.view !== 'calendar';
	document.querySelectorAll('.views a').forEach((a) => {
		a.classList.toggle('active', a.dataset.view === KB.view);
		a.href = `#/${a.dataset.view}/${KB.project ?? 'all'}`;
	});
	$('#kb-archive').title = p?.archived ? 'Unarchive project' : 'Archive project';
	$('#kb-archive').classList.toggle('on', !!p?.archived);
}

async function kbNewTask(status = 'todo') {
	const target = project(KB.project)?.role >= 2 ? project(KB.project) : inbox();
	if (!target) return toast('Create a project first, or ask for editor access to one', true);
	const title  = await ask({ title: 'New task', text: `In ${target.path}`, value: '', ok: 'Create' });
	if (!title) return;
	await guard(async () => {
		const task = await api('POST', '/api/tasks', { project_id: target.id, title, status });
		location.hash = taskHref(task.id);
	});
}


/* ---------- views ---------- */

function kbRender() {
	for (const v of ['board', 'calendar', 'search', 'settings']) $(`#${v}`).hidden = KB.view !== v;
	$('#taskpage').hidden = KB.view !== 'task';
	$('#inbox').hidden    = KB.view !== 'inbox';
	$('#activity').hidden = KB.view !== 'activity';
	$('#userpage').hidden = KB.view !== 'user';
	if (KB.view === 'inbox') inboxLoad();
	if (KB.view === 'activity') activityLoad();
	if (KB.view !== 'board') $('#bulk').hidden = true;
	if (KB.view === 'board') kbBoard();
	if (KB.view === 'calendar') kbCalendar();
	if (KB.view === 'search') searchFilters();
	if (KB.view === 'settings') {
		const tab = KB.setTab === 'admin' && !KB.me?.is_admin ? 'account' : KB.setTab;
		document.querySelectorAll('#set-tabs a').forEach((a) => a.classList.toggle('active', a.dataset.tab === tab));
		$('#set-title').textContent = $(`#set-tabs a[data-tab="${tab}"]`).textContent; // phones show the tabs as icons, so the name goes here
		document.querySelectorAll('#settings .set-wrap > [data-tab]').forEach((el) => el.classList.toggle('tab-off', el.dataset.tab !== tab));
		lblRender();
		trashLoad();
		if (tab === 'data') exportStats();
		if (!KB.setLoaded) { KB.setLoaded = true; accountLoad(); if (KB.me?.is_admin) setLoad(); }
	}
	kbBar();
}


/* ---------- calendar ---------- */

function calDay(key) {
	const list = (KB.calEvents || {})[key] || [];
	if (!list.length) return;
	$('#day-title').textContent = new Date(key + 'T00:00').toLocaleDateString(undefined, { weekday: 'long', month: 'long', day: 'numeric' });
	$('#day-list').innerHTML = list.map(({ t, kind, future }) => {
		const c = tint(t.project_id);
		return `<button type="button" class="sugg ${t.status}" data-id="${t.id}">
			<span class="id">#${t.id}</span>
			<span class="sugg-text"><span class="title">${kind === 'remind' ? `<b>${t.remind_at.slice(11, 16)}</b> ` : ''}${esc(t.title)}${future ? ' <small class="dim">(repeat)</small>' : ''}</span><span class="proj">${c ? `<i class="dot" style="--c:${c}"></i>` : ''}${esc(t.project)}</span></span>
			<span class="st st-${t.status}">${STATUS[t.status]}</span>
		</button>`;
	}).join('');
	$('#day-dlg').showModal();
}

function kbCalendar() {
	const m      = KB.month;
	const start  = new Date(m.getFullYear(), m.getMonth(), 1 - new Date(m.getFullYear(), m.getMonth(), 1).getDay());
	const today  = ymd(new Date());
	const events = {};
	const range  = `${ymd(start)}:${ymd(new Date(start.getFullYear(), start.getMonth(), start.getDate() + 41))}`;
	for (const t of KB.tasks.filter(kbMatch)) {
		if (t.due) (events[t.due.slice(0, 10)] ??= []).push({ t, kind: 'due' });
		if (t.remind_at) (events[t.remind_at.slice(0, 10)] ??= []).push({ t, kind: 'remind' });
		if (KB.repeats?.range === range) for (const day of KB.repeats.dates[t.id] || []) (events[day] ??= []).push({ t, kind: t.due ? 'due' : 'remind', future: true });
	}
	KB.calEvents = events; // for the day list phones open
	if (KB.repeats?.range !== range || KB.repeats.seq !== KB.loadSeq) repeatsLoad(range); // upcoming repeats, fetched per month and board load
	$('#cal-title').textContent = m.toLocaleDateString(undefined, { month: 'long', year: 'numeric' });
	let html = [0, 1, 2, 3, 4, 5, 6].map((i) => `<div class="dow">${new Date(2026, 1, i + 1).toLocaleDateString(undefined, { weekday: 'short' })}</div>`).join('');
	for (let i = 0; i < 42; i++) {
		const d    = new Date(start.getFullYear(), start.getMonth(), start.getDate() + i);
		const key  = ymd(d);
		const evs  = (events[key] || []).map(({ t, kind, future }) => {
			const c    = tint(t.project_id);
			const late = kind === 'due' && t.status !== 'done' && key < today && !future ? ' late' : '';
			return `<div class="ev ${kind} ${t.status}${late}${future ? ' future' : ''}" data-id="${t.id}" data-kind="${kind}" title="#${t.id} ${esc(t.title)} (${esc(t.project)})${future ? `, repeats ${esc(t.repeat)}` : ''}">${c ? `<i class="dot" style="--c:${c}"></i>` : ''}${kind === 'remind' ? `<b>${t.remind_at.slice(11, 16)}</b>` : ''}<span>${esc(t.title)}</span></div>`;
		}).join('');
		html += `<div class="day${d.getMonth() !== m.getMonth() ? ' other' : ''}${key === today ? ' today' : ''}"><span class="num">${d.getDate()}</span><div class="evs" data-date="${key}">${evs}</div></div>`;
	}
	$('#cal-grid').innerHTML = html;
	KB.calSort.forEach((s) => s.destroy());
	KB.calSort = [...document.querySelectorAll('#cal-grid .evs')].map((el) => new Sortable(el, {
		group: 'cal', sort: false, filter: '.future', animation: 150, delay: 150, delayOnTouchOnly: true, ghostClass: 'ghost',
		onEnd: (evt) => {
			const date = evt.to.dataset.date;
			if (evt.from === evt.to) return;
			const t     = KB.tasks.find((x) => x.id === +evt.item.dataset.id);
			const field = evt.item.dataset.kind === 'due' ? { due: date } : { remind_at: `${date}T${t.remind_at.slice(11, 16)}` };
			guard(async () => {
				await api('PATCH', `/api/tasks/${t.id}`, field).catch(async (err) => { await kbLoad(); throw err; }); // refused: redraw so the card goes back
				await kbLoad();
				await kbRefreshTask(t.id);
				toast(`#${t.id} ${evt.item.dataset.kind === 'due' ? 'due' : 'reminder'} moved to ${date}`);
			});
		}
	}));
}

async function repeatsLoad(range) {
	const seq  = KB.loadSeq;
	const [from, to] = range.split(':');
	const data = await api('GET', `/api/repeats?from=${from}&to=${to}`);
	KB.repeats = { range, seq, dates: data.dates };
	if (KB.view === 'calendar') kbCalendar();
}

function kbMonth(delta) {
	KB.month = delta === 0 ? new Date(new Date().getFullYear(), new Date().getMonth(), 1) : new Date(KB.month.getFullYear(), KB.month.getMonth() + delta, 1);
	kbCalendar();
}


/* ---------- labels ---------- */

async function lblNew(glob) {
	const name = await ask({ title: glob ? 'New global label' : 'New label', text: glob ? 'namespace:value; everyone sees it' : 'namespace:value, like host:pi; only you see it', value: '', ok: 'Create' });
	if (name) await guard(async () => { await api('POST', '/api/labels', { name, global: glob }); await kbLoad(); toast(`Created ${name}`); });
}

function lblRender() {
	$('#labels').innerHTML = [['Global', true], ['Mine', false]].map(([title, glob]) => {
		const groups = {};
		for (const l of KB.labels.filter((x) => x.global === glob)) (groups[l.name.split(':')[0]] ??= []).push(l);
		return `<h3 class="lbl-scope">${title}</h3>` + (lblGroups(groups, !glob || KB.me?.is_admin) || '<p class="dim">No labels yet.</p>');
	}).join('');
}

function lblGroups(groups, mine) {
	return Object.entries(groups).sort().map(([ns, list]) => `
		<section class="lbl-group">
			<h3>${esc(ns)}: <span class="dim">${list.length}</span></h3>
			<div class="lbl-list">${list.map((l) => `
				<div class="lbl-row" data-name="${esc(l.name)}">
					<button class="swatch${l.color ? '' : ' none'}" style="--c:${l.color || 'transparent'}" data-act="lcolor" title="Change color" aria-label="Change color"${mine ? '' : ' disabled'}></button>
					<span class="lbl-name">${chip(l.name)}
					${l.count ? `<a class="lbl-count" href="#/board/all" data-act="lfilter">${l.count} task${l.count === 1 ? '' : 's'}</a>` : ''}</span>
					<span class="spacer"></span>
					${mine ? `<span class="lbl-acts"><button class="icon small" data-act="lrename" title="Rename / merge" aria-label="Rename / merge">${SVG.edit}</button>
					<button class="icon small danger" data-act="ldelete" title="Delete label" aria-label="Delete label">${SVG.trash}</button></span>` : ''}
				</div>`).join('')}
			</div>
		</section>`).join('');
}

async function lblAction(act, el) {
	const name = el.closest('.lbl-row').dataset.name;
	const l    = KB.labels.find((x) => x.name === name);
	if (act === 'lfilter') {
		$('#kb-filter').value = name;
		KB.project = undefined;
		return;
	}
	if (act === 'lcolor') {
		const box  = $('#lbl-palette');
		const rect = el.getBoundingClientRect();
		box.dataset.name = name;
		box.innerHTML = COLORS.map((c) => `<button class="swatch${l.color === c ? ' on' : ''}" data-color="${c}" style="--c:${c}" aria-label="${c}"></button>`).join('') + `<button class="swatch none${l.color ? '' : ' on'}" data-color="" title="No color" aria-label="No color"></button>`;
		box.style.left = `${rect.left}px`;
		box.style.top  = `${rect.bottom + 6}px`;
		box.hidden = false;
		return;
	}
	if (act === 'lrename') {
		const next = await ask({ title: 'Rename label', text: 'Use an existing label name to merge into it.', value: name, ok: 'Save' });
		if (!next || next.toLowerCase() === name) return;
		const target = KB.labels.find((x) => x.name === next.toLowerCase());
		if (target && !await ask({ title: `Merge into ${target.name}?`, text: `${l.count} task(s) move from ${name} to ${target.name}, and ${name} is deleted.`, ok: 'Merge', danger: true })) return;
		return guard(async () => { await api('PATCH', '/api/labels', { name, new_name: next }); await kbLoad(); toast(target ? `Merged into ${target.name}` : `Renamed to ${next.toLowerCase()}`); });
	}
	if (act === 'ldelete') {
		if (!await ask({ title: `Delete ${name}?`, text: `It is removed from ${l.count} task(s). This cannot be undone.`, ok: 'Delete', danger: true })) return;
		return guard(async () => { await api('DELETE', `/api/labels?name=${encodeURIComponent(name)}`); await kbLoad(); toast(`Deleted ${name}`); });
	}
}


/* ---------- profiles ---------- */

const SOCIAL = { // platform -> name, icon, profile address from the username (none: a click copies it), input hint
	github  : { name: 'GitHub', url: (v) => `https://github.com/${v}`, hint: 'username', svg: '<path d="M15 22v-4a4.8 4.8 0 0 0-1-3.5c3 0 6-2 6-5.5.1-1.3-.3-2.5-1-3.5.3-1.1.3-2.4 0-3.5 0 0-1 0-3 1.5a12.3 12.3 0 0 0-8 0C6 2 5 2 5 2c-.3 1.1-.3 2.4 0 3.5A5.4 5.4 0 0 0 4 9c0 3.5 3 5.5 6 5.5-.4.5-.7 1-.9 1.7-.2.6-.2 1.2-.1 1.8v4"/><path d="M9 18c-4.5 2-5-2-7-2"/>' },
	gitea   : { name: 'Gitea', url: (v) => `https://${v}`, hint: 'git.example.com/username', svg: '<path d="M4 8h13v5a5 5 0 0 1-5 5H9a5 5 0 0 1-5-5z"/><path d="M17 9.5h1.5a2 2 0 0 1 0 4H17"/><path d="M8 4v2M11 3v3M14 4v2"/>' },
	x       : { name: 'X', url: (v) => `https://x.com/${v}`, hint: 'username', svg: '<path d="M4 4l11.7 16H20L8.3 4z"/><path d="M4 20l6.8-6.8M20 4l-6.8 6.8"/>' },
	mastodon: { name: 'Mastodon', url: (v) => { const [, user, host] = v.match(/^@?([^@]+)@(.+)$/); return `https://${host}/@${user}`; }, hint: '@name@mastodon.social', svg: '<path d="M20 8.5c0-3-2-4.5-5-4.5H9C6 4 4 5.5 4 8.5V13c0 4 2.5 5.5 5.5 6 1.5.2 3.5 0 5-.5v-1.8c-1.5.4-3 .5-4.5.3-1.4-.2-2-1-2-2h6c3 0 6-1.5 6-5z"/><path d="M8.5 13V9.8a1.6 1.6 0 0 1 3.2 0V12M11.7 12V9.8a1.6 1.6 0 0 1 3.2 0V13"/>' },
	bluesky : { name: 'Bluesky', url: (v) => `https://bsky.app/profile/${v}`, hint: 'name.bsky.social', svg: '<path d="M12 11C10 7 6.5 4.2 4.5 4.8 2.5 5.5 3.3 11 7 12c-3 1-3.2 4 0 5.2 3 1.1 4.6-2.2 5-4.4.4 2.2 2 5.5 5 4.4 3.2-1.2 3-4.2 0-5.2 3.7-1 4.5-6.5 2.5-7.2C17.5 4.2 14 7 12 11z"/>' },
	nostr   : { name: 'Nostr', url: (v) => `https://njump.me/${v}`, hint: 'npub1...', svg: '<path d="M13 2 4 14h7l-1 8 9-12h-7z"/>' },
	signal  : { name: 'Signal', url: null, hint: 'name.42', svg: '<path d="M12 3a9 9 0 0 0-7.7 13.6L3 21l4.4-1.3A9 9 0 1 0 12 3z"/>' },
	discord : { name: 'Discord', url: null, hint: 'username', svg: '<path d="M8.5 6.5C6.5 7 5 7.7 4.5 8.5 3 11.5 2.6 14.5 3 17.5c1.5 1.2 3 2 4.5 2.5l1-2.2M15.5 6.5c2 .5 3.5 1.2 4 2 1.5 3 1.9 6 1.5 9-1.5 1.2-3 2-4.5 2.5l-1-2.2M8.5 6.5l.6 1.4a12 12 0 0 1 5.8 0l.6-1.4M7.5 17c3 1.3 6 1.3 9 0"/><circle cx="9.5" cy="13" r="1.2"/><circle cx="14.5" cy="13" r="1.2"/>' }
};
const PF_SVG = {
	pin : '<path d="M12 21s-7-6.2-7-12a7 7 0 0 1 14 0c0 5.8-7 12-7 12z"/><circle cx="12" cy="9" r="2.5"/>',
	web : '<circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3a14 14 0 0 1 0 18M12 3a14 14 0 0 0 0 18"/>',
	key : '<circle cx="7.5" cy="15.5" r="4.5"/><path d="m10.7 12.3 9.3-9.3M16 7l3 3M14 9l2 2"/>',
	team: '<circle cx="9" cy="8" r="3.5"/><path d="M2.5 20a6.5 6.5 0 0 1 13 0"/><circle cx="17" cy="9" r="2.5"/><path d="M16 14.5a5 5 0 0 1 5.5 5.5"/>'
};
const picon = (svg) => `<svg class="si" viewBox="0 0 24 24">${svg}</svg>`;
const SVG_CLOCK = '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>';

function profileLinks(p) { // the website, then one icon per account: platforms with profile pages open them, Signal and Discord copy the username
	return (p.website ? `<a class="icon small" href="${esc(p.website)}" target="_blank" rel="noopener noreferrer" title="Website: ${esc(p.website)}" aria-label="Website">${picon(PF_SVG.web)}</a>` : '') + p.socials.map((s) => {
		const k = SOCIAL[s.platform];
		if (!k) return '';
		const label = `${k.name}: ${esc(s.value)}`;
		return k.url ? `<a class="icon small" href="${esc(k.url(s.value))}" target="_blank" rel="noopener noreferrer" title="${label}" aria-label="${label}">${picon(k.svg)}</a>` : `<button type="button" class="icon small" data-copy="${esc(s.value)}" title="${label} (click to copy)" aria-label="${label}">${picon(k.svg)}</button>`;
	}).join('');
}

function profileMeta(p) { // location, their time, then their website and accounts; empty when they set none of it
	let clock = '';
	try { clock = p.timezone ? new Date().toLocaleTimeString([], { timeZone: p.timezone, hour: 'numeric', minute: '2-digit' }) : ''; } catch { clock = ''; } // a zone this browser does not know shows no time
	const links = p.website || p.socials.length ? `<span class="pf-links">${profileLinks(p)}</span>` : '';
	const meta  = (p.location ? `<span class="pf-where">${picon(PF_SVG.pin)}${esc(p.location)}</span>` : '') + (clock ? `<span class="pf-where">${picon(SVG_CLOCK)}${clock}</span>` : '') + links;
	return meta ? `<div class="pf-meta">${meta}</div>` : '';
}

function profileHead(p, extra = '', side = '') { // extra goes under the name, side at the far right
	return `<div class="pf-head">${face(p.username).replace('class="av"', 'class="av av-lg"')}<div class="pf-who"><b>${esc(p.username)}</b>
		${p.status ? `<span class="pf-status">${esc(p.status.emoji)} ${esc(p.status.text)}${p.status.until ? ` <small class="dim">until ${new Date(p.status.until).toLocaleString([], { weekday: 'short', hour: 'numeric', minute: '2-digit' })}</small>` : ''}</span>` : ''}
		${extra}</div>${side}</div>`;
}

async function profileCard(name, anchor) {
	const card = $('#pcard');
	const p    = await api('GET', `/api/users/${encodeURIComponent(name)}/profile`);
	card.innerHTML = profileHead(p) + profileMeta(p) + `<a class="pf-view" href="#/user/${encodeURIComponent(p.username)}" data-close>View profile<svg class="si" viewBox="0 0 24 24"><path d="M5 12h14M13 6l6 6-6 6"/></svg></a>`;
	if (!card.matches(':popover-open')) card.showPopover();
	const r = anchor.getBoundingClientRect();
	card.style.left = `${Math.max(8, Math.min(r.left, innerWidth - card.offsetWidth - 8))}px`;
	card.style.top  = `${r.bottom + card.offsetHeight + 14 > innerHeight ? Math.max(8, r.top - card.offsetHeight - 6) : r.bottom + 6}px`;
}

async function profilePage(name) {
	const p   = await api('GET', `/api/users/${encodeURIComponent(name)}/profile`);
	if (KB.view !== 'user') return;
	if (KB.pgpUrl) URL.revokeObjectURL(KB.pgpUrl); // the previous profile's key download
	KB.pgpUrl = null;
	const sec = (title, body) => `<section class="pf-sec"><h3>${title}</h3>${body}</section>`;
	const together = p.id === KB.me.id ? [] : [...p.projects.map((x) => `<a class="pf-row" href="#/board/${x.id}"><i class="dot" style="--c:${tint(x.id) || 'var(--muted)'}"></i><span>${esc(x.path)}</span></a>`), ...p.teams.map((t) => `<span class="pf-row">${picon(PF_SVG.team)}<span>${esc(t)}</span><small class="dim">team</small></span>`)];
	$('#userpage').innerHTML = `<div class="activity-wrap pf-page">
		${profileHead(p, profileMeta(p), p.id === KB.me.id ? `<a class="icon pf-edit" href="#/settings/account" title="Edit your profile" aria-label="Edit your profile">${SVG.edit}</a>` : '')}
		${p.pgp ? sec('PGP key', `<div class="pf-pgp"><span class="pf-fp">${picon(PF_SVG.key)}<code>${esc(p.pgp.fingerprint)}</code></span><button type="button" class="pf-btn" data-copy="${esc(p.pgp.key)}" data-copy-label="PGP key">Copy key</button><a class="pf-btn" href="${KB.pgpUrl = URL.createObjectURL(new Blob([p.pgp.key + '\n'], { type: 'application/pgp-keys' }))}" download="${esc(p.username)}.asc">Download .asc</a></div>`) : ''}
		${together.length ? sec('In common', `<div class="pf-list">${together.join('')}</div>`) : ''}
		${p.tasks.length ? sec(`Working on <span class="count">${p.tasks.length}</span>`, `<ul class="events">${p.tasks.map((t) => `<li><span><a href="#/task/${t.id}">#${t.id} ${esc(t.title)}</a> <span class="dim">· ${esc(t.project)}</span></span><span class="pill">${STATUS[t.status]}</span></li>`).join('')}</ul>`) : ''}
		${p.activity.length ? `<details class="pf-sec pf-fold"><summary><h3>Recent activity <span class="count">${p.activity.length}</span></h3></summary><ul class="events">${p.activity.map((e) => kbEvent(e, `<a href="#/task/${e.task_id}">#${e.task_id} ${esc(e.title)}</a> · `)).join('')}</ul></details>` : ''}
	</div>`;
}

/* the status emoji picker: a searchable grid of common emoji, each with the words it is found by */
const EMOJI = '😀 grin smile happy|😃 smile happy joy|😄 laugh happy|😁 beam grin|😆 laugh lol|😅 sweat relief|🤣 rofl laugh|😂 joy tears laugh|🙂 slight smile|🙃 upside down|😉 wink|😊 blush happy|😇 angel innocent|🥰 love hearts|😍 heart eyes love|🤩 star struck wow|😘 kiss|😋 yum tasty|😛 tongue|😜 wink tongue crazy|🤪 zany crazy|🤑 money rich|🤗 hug|🤭 oops giggle|🤫 shush quiet secret|🤔 thinking hmm|🤐 zipper mouth secret|🤨 raised eyebrow skeptic|😐 neutral meh|😑 expressionless|😶 no mouth silent|😏 smirk|😒 unamused|🙄 eye roll|😬 grimace awkward|😌 relieved calm|😔 pensive sad|😪 sleepy|🤤 drool|😴 sleeping zzz tired|😷 mask sick|🤒 sick fever ill|🤕 hurt injured|🤢 nauseous sick|🤮 vomit sick|🥵 hot heat|🥶 cold freezing|🥴 woozy drunk|😵 dizzy|🤯 mind blown exploding|🤠 cowboy|🥳 party celebrate|😎 cool sunglasses|🤓 nerd geek|🧐 monocle inspect|😕 confused|😟 worried|🙁 frown sad|😮 open mouth surprised|😲 astonished shock|😳 flushed embarrassed|🥺 pleading puppy|😦 frowning|😨 fearful scared|😰 anxious sweat|😢 cry sad tear|😭 sob crying|😱 scream fear|😖 confounded|😣 persevere|😞 disappointed|😓 downcast sweat|😩 weary tired|😫 tired exhausted|🥱 yawn bored tired|😤 triumph huff angry|😡 angry rage mad|😠 angry mad|🤬 cursing swear|😈 devil evil|💀 skull dead|💩 poop|🤡 clown|👻 ghost|👽 alien|🤖 robot bot ai|👋 wave hi hello bye|👍 thumbs up yes ok|👎 thumbs down no|👌 ok perfect|✌️ peace victory|🤞 fingers crossed luck|🤘 rock horns metal|👏 clap applause|🙌 raise hands praise|🙏 pray please thanks|💪 muscle strong flex|🫡 salute|🤝 handshake deal|✍️ writing|🧠 brain think|👀 eyes look watching|❤️ heart love red|🧡 orange heart|💛 yellow heart|💚 green heart|💙 blue heart|💜 purple heart|🖤 black heart|💔 broken heart|💯 hundred perfect|💥 boom collision|💫 dizzy star|💤 zzz sleep afk nap|🔥 fire hot lit|✨ sparkles magic new|⭐ star|🌟 glowing star|⚡ zap lightning power|☀️ sun sunny|🌙 moon night|☁️ cloud|🌧️ rain|❄️ snow cold|🌈 rainbow|🌊 wave ocean water|🌴 palm tree vacation|🏖️ beach vacation holiday off|🏝️ island vacation|⛰️ mountain|🏕️ camping|🏠 home house|🏢 office building work|🏥 hospital sick|✈️ plane flight travel|🚗 car drive|🚆 train travel|🚀 rocket launch ship|🛸 ufo|🗺️ map travel|🧳 luggage travel|🎉 party tada celebrate|🎊 confetti celebrate|🎂 birthday cake|🎁 gift present|🎄 christmas tree holiday|🎃 halloween pumpkin|🏆 trophy win|🥇 gold medal first|⚽ soccer football|🏀 basketball|🎮 game gaming controller|🕹️ joystick arcade|🎲 dice game|♟️ chess|🎯 target goal focus|🎨 art paint|🎵 music note|🎧 headphones music focus|🎤 microphone sing|🎬 movie film|📺 tv television|📷 camera photo|☕ coffee tea break|🍵 tea|🍺 beer drink|🍷 wine|🍕 pizza food|🍔 burger food|🌮 taco food|🍣 sushi food|🍜 noodles ramen food|🍩 donut|🍪 cookie|🍎 apple fruit|🥑 avocado|🌶️ pepper spicy hot|🍽️ lunch dinner eating|🐶 dog puppy|🐱 cat kitty|🦊 fox|🐻 bear|🐼 panda|🐧 penguin|🦉 owl night|🐝 bee busy|🐛 bug|🦋 butterfly|🐢 turtle slow|🐍 snake python|🦀 crab rust|🐳 whale docker|🐙 octopus github|🦄 unicorn|🌱 seedling growth new|🌸 blossom flower spring|🍀 clover luck|🍂 leaves autumn fall|💻 laptop computer work code|🖥️ desktop computer|⌨️ keyboard typing|🖱️ mouse|📱 phone mobile|🔌 plug power|🔋 battery|💾 floppy save|💿 disc|🧪 test tube experiment|🔬 microscope research|🔭 telescope|📡 satellite antenna|🛰️ satellite space|🔧 wrench fix tool|🔨 hammer build|🛠️ tools fix build|⚙️ gear settings|🧰 toolbox|🔒 lock secure private|🔓 unlocked open|🔑 key|🛡️ shield security|⚠️ warning caution|🚧 construction wip|🚨 alert siren emergency|🐞 bug ladybug debug|📦 package box ship release|📝 memo note writing|📚 books study reading|📖 book reading|📅 calendar date|⏰ alarm clock|⏳ hourglass waiting|⌛ hourglass done time|📈 chart up growth|📉 chart down|📊 bar chart stats|📌 pin|📎 paperclip|✂️ scissors|🗑️ trash delete|📁 folder|📂 open folder|📬 mailbox mail|📧 email|💬 speech chat talk|💭 thought bubble thinking|🗣️ speaking|🔔 bell notification|🔕 mute quiet|🔇 muted silent|📢 loudspeaker announce|💡 idea bulb|🔍 search magnify|✅ check done yes|☑️ check box|✔️ check mark|❌ cross no wrong|⛔ no entry stop|🚫 prohibited no|❗ exclamation important|❓ question|🟢 green available online|🟡 yellow away|🔴 red busy|⚫ black|⚪ white|🟣 purple|🔵 blue|🏁 finish flag done|🚩 red flag|🏳️ white flag|🏴‍☠️ pirate|🌍 earth world globe|🌐 globe web internet|🗓️ planning schedule|🤒 sick out ill|🤧 sneeze cold sick|🏃 running busy|🚶 walking|🧘 meditate calm zen|🛌 bed sleep rest|👶 baby|🎓 graduate school|💼 briefcase work business|🏋️ gym workout|🚴 cycling bike|🏊 swimming|⛷️ ski|🎣 fishing';

function emojiPick(input) {
	const box  = $('#emoji-pop');
	const draw = () => {
		const q = box.querySelector('input').value.trim().toLowerCase();
		const hits = EMOJI.split('|').filter((e) => !q || e.slice(e.indexOf(' ') + 1).split(' ').some((w) => w.startsWith(q)));
		box.querySelector('.emoji-grid').innerHTML = hits.map((e) => { const [ch, ...words] = e.split(' '); return `<button type="button" title="${esc(words.join(' '))}" data-emoji="${ch}">${ch}</button>`; }).join('') || '<p class="dim">No match.</p>';
	};
	box.innerHTML = '<input type="search" placeholder="Search emoji" autocomplete="off" spellcheck="false"><div class="emoji-grid"></div><div class="row"><button type="button" class="link-btn" data-emoji="">Clear</button></div>';
	box.querySelector('input').oninput = draw;
	box.onclick = (e) => { const b = e.target.closest('[data-emoji]'); if (!b) return; input.value = b.dataset.emoji; box.hidePopover(); };
	draw();
	box.showPopover();
	const r = input.getBoundingClientRect();
	box.style.left = `${Math.max(8, Math.min(r.left, innerWidth - box.offsetWidth - 8))}px`;
	box.style.top  = `${r.bottom + box.offsetHeight + 8 > innerHeight ? Math.max(8, r.top - box.offsetHeight - 6) : r.bottom + 6}px`;
	box.querySelector('input').focus();
}

function socialRow(platform, value = '') { // ids and classes say acct, not social: ad blockers hide social-named elements; a saved account shows as its link, the pencil turns it back into a field
	const k = SOCIAL[platform];
	const name = `<span class="acct-name">${picon(k.svg)}${k.name}</span>`;
	const del  = `<button type="button" class="icon small" data-acct-del title="Remove" aria-label="Remove">${SVG.x}</button>`;
	if (value) return `<div class="acct-row" data-platform="${platform}" data-value="${esc(value)}">${name}${k.url ? `<a class="acct-link" href="${esc(k.url(value))}" target="_blank" rel="noopener noreferrer">${esc(value)}</a>` : `<button type="button" class="acct-link" data-copy="${esc(value)}" title="Click to copy">${esc(value)}</button>`}<button type="button" class="icon small" data-acct-edit title="Edit" aria-label="Edit">${SVG.edit}</button>${del}</div>`;
	return `<div class="acct-row" data-platform="${platform}">${name}<input placeholder="${esc(k.hint)}" spellcheck="false" autocomplete="off">${del}</div>`;
}

function socialMenu(btn) { // the + button's list of platforms, each with its icon
	const box = $('#acct-pop');
	box.innerHTML = Object.entries(SOCIAL).map(([key, k]) => `<button type="button" data-acct-add="${key}">${picon(k.svg)}${k.name}</button>`).join('');
	box.onclick = (e) => {
		const b = e.target.closest('[data-acct-add]');
		if (!b) return;
		box.hidePopover();
		$('#acct-rows').insertAdjacentHTML('beforeend', socialRow(b.dataset.acctAdd));
		$('#acct-rows .acct-row:last-child input').focus();
	};
	box.showPopover();
	const r = btn.getBoundingClientRect();
	box.style.left = `${Math.max(8, Math.min(r.left, innerWidth - box.offsetWidth - 8))}px`;
	box.style.top  = `${r.bottom + box.offsetHeight + 8 > innerHeight ? Math.max(8, r.top - box.offsetHeight - 6) : r.bottom + 6}px`;
}

async function bioLoad() {
	const form = $('#bio-form');
	const p    = await api('GET', `/api/users/${encodeURIComponent(KB.me.username)}/profile`);
	form.elements.status_emoji.value = p.status?.emoji || '';
	form.elements.status_text.value  = p.status?.text || '';
	form.elements.status_clear.innerHTML = (p.status?.until ? `<option value="keep">Until ${esc(new Date(p.status.until).toLocaleString([], { weekday: 'short', hour: 'numeric', minute: '2-digit' }))}</option>` : '') + '<option value="">Never clear</option><option value="hour">Clear after 1 hour</option><option value="day">Clear at end of today</option><option value="week">Clear at end of this week</option>';
	form.elements.location.value = p.location;
	form.elements.website.value  = p.website;
	form.elements.pgp_key.value  = p.pgp?.key || '';
	$('#acct-rows').innerHTML  = p.socials.filter((s) => SOCIAL[s.platform]).map((s) => socialRow(s.platform, s.value)).join('');
}

async function bioSave() {
	const f    = $('#bio-form').elements;
	const when = f.status_clear.value;
	const end  = new Date();
	if (when === 'hour') end.setHours(end.getHours() + 1);
	if (when === 'day') end.setHours(23, 59, 59, 0);
	if (when === 'week') { end.setDate(end.getDate() + (7 - end.getDay()) % 7); end.setHours(23, 59, 59, 0); } // through Sunday
	const socials = [...$('#acct-rows').querySelectorAll('.acct-row')].map((row) => ({ platform: row.dataset.platform, value: row.querySelector('input')?.value ?? row.dataset.value }));
	const body = { status_emoji: f.status_emoji.value, status_text: f.status_text.value, location: f.location.value, website: f.website.value, socials, pgp_key: f.pgp_key.value };
	if (when !== 'keep') body.status_until = when ? end.toISOString() : '';
	await api('PATCH', '/api/me', body);
	await kbLoad();
	await bioLoad();
	toast('Profile saved');
}


/* ---------- project description ---------- */

function descRender(p, editing = false) {
	const box = $('#kb-desc');
	box.hidden = !p;
	box.dataset.pid = p ? p.id : '';
	if (!p) return;
	const open = narrow() ? KB.descFull : !store('descCollapsed'); // a phone starts on one line and opens it on tap
	if (editing) {
		const swatches = COLORS.map((c) => `<button class="swatch${p.color === c ? ' on' : ''}" data-desc="color" data-color="${c}" style="--c:${c}" aria-label="${c}"></button>`).join('') + `<button class="swatch none${p.color ? '' : ' on'}" data-desc="color" data-color="" title="No color" aria-label="No color"></button>`;
		box.innerHTML = `<div class="desc-head"><b>Description</b></div>${mdEditor('desc-input', p.description, 'Markdown. One line on what this is.', 5)}<div class="desc-colors"><b>Color</b>${swatches}</div><div class="row end"><button data-desc="cancel">Cancel</button><button class="primary" data-desc="save">Save</button></div>`;
		const input = box.querySelector('textarea');
		input.style.height = Math.max(110, input.scrollHeight + 4) + 'px';
		return input.focus();
	}
	box.innerHTML = `<div class="desc-head"><button class="desc-toggle${open ? ' open' : ''}" data-desc="toggle">${SVG.chev}<b>Description</b></button>${p.folder ? `<button type="button" class="desc-path" data-desc="folder" title="Your folder for this project (only you see it); click to change">${esc(p.folder)}</button>` : `<button type="button" class="icon small" data-desc="folder" title="Set your folder for this project" aria-label="Set your folder for this project">${SVG.folder}</button>`}<span class="spacer"></span><button class="icon small" data-desc="edit" title="Edit description and color" aria-label="Edit description and color">${SVG.edit}</button></div>` +
		(open ? `<div class="markdown desc-body">${p.description.trim() ? mdHtml(p.description) : '<p class="dim">No description yet. Click the pencil to add one.</p>'}</div>` : narrow() && p.description.trim() ? `<div class="desc-body desc-peek" data-desc="more">${esc(new DOMParser().parseFromString(mdHtml(p.description), 'text/html').body.firstElementChild?.textContent.trim() ?? '')}</div>` : '');
}


/* ---------- project activity ---------- */

async function activityLoad(more = false) {
	const pid    = KB.project;
	const events = more ? KB.activity.events : [];
	const data   = await api('GET', `/api/projects/${pid}/activity?before=${more ? events.at(-1).id : 0}`);
	if (KB.view !== 'activity' || KB.project !== pid) return;
	KB.activity = { events: events.concat(data.events), done: data.events.length < 100 }; // the server sends 100 a page
	let day = '';
	const rows = KB.activity.events.map((e) => {
		const d = new Date(e.at).toLocaleDateString(undefined, { weekday: 'long', year: 'numeric', month: 'long', day: 'numeric' });
		const head = d === day ? '' : `${day ? '</ul>' : ''}<h3>${d}</h3><ul class="events">`;
		day = d;
		return head + kbEvent(e, `<a href="${taskHref(e.task_id)}">#${e.task_id} ${esc(e.title)}</a> · `).replace(/>[^<]*<\/span><\/li>$/, `>${new Date(e.at).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })}</span></li>`);
	}).join('') + (day ? '</ul>' : '');
	$('#activity').innerHTML = `<div class="activity-wrap">
		<header class="inbox-head"><h2>Activity</h2><span class="dim">${esc(project(pid)?.path || '')} and its sub-projects</span></header>
		${rows || '<p class="dim">No activity yet.</p>'}
		${KB.activity.done ? '' : '<button class="more link-btn" id="activity-more">Show more</button>'}
	</div>`;
}


/* ---------- search ---------- */

let searchTimer;
function searchFilters() {
	const form = $('#search-filters');
	const keep = (el, html) => { const v = el.value; el.innerHTML = html; el.value = [...el.options].some((o) => o.value === v) ? v : ''; };
	keep(form.elements.project, '<option value="">All projects</option>' + KB.projects.map((p) => `<option value="${p.id}">${esc(p.path)}</option>`).join(''));
	keep(form.elements.assignee, '<option value="">Anyone</option><option value="me">Me</option>' + KB.users.map((u) => `<option value="${esc(u.username)}">${esc(u.username)}</option>`).join(''));
	keep(form.elements.label, '<option value="">Any label</option>' + KB.labels.map((l) => `<option value="${esc(l.name)}">${esc(l.name)}</option>`).join(''));
}

async function searchRun() {
	const q      = $('#search-q').value.trim();
	const form   = $('#search-filters');
	const box    = $('#search-results');
	const picked = (name) => [...form.querySelectorAll(`[name=${name}]:checked`)].map((el) => el.value);
	const status = picked('status');
	const fields = picked('fields');
	const who    = form.elements.assignee.value === 'me' ? KB.me.username : form.elements.assignee.value;
	const params = new URLSearchParams({ q, assignee: who, project: form.elements.project.value, label: form.elements.label.value, priority: form.elements.priority.value, due: form.elements.due.value, sort: form.elements.sort.value, status: status.length === 3 ? '' : status.join(','), fields: fields.join(',') });
	const narrow = params.get('assignee') || params.get('project') || params.get('label') || params.get('priority') !== '0' || params.get('due') || params.get('status');
	if (!q && !narrow) return box.innerHTML = '<p class="dim">Type to search every task, or pick a filter to list tasks.</p>';
	if (!status.length) return box.innerHTML = '<p class="dim">Pick at least one status.</p>';
	const query = params.toString();
	searchRun.last = query;
	const { results, total } = await api('GET', `/api/search?${query}`);
	if (searchRun.last !== query) return;
	const words = q.split(/\s+/).filter(Boolean).map((w) => w.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'));
	const mark  = (text) => words.length ? String(text ?? '').split(new RegExp(`(${words.join('|')})`, 'gi')).map((part, i) => i % 2 ? `<mark>${esc(part)}</mark>` : esc(part)).join('') : esc(text);
	box.innerHTML = results.length ? `<p class="dim">${total > results.length ? `First ${results.length} of ${total} results; add words or filters to narrow it down` : `${total} result${total === 1 ? '' : 's'}`}</p>` + results.map((r) => {
		const c = tint(r.project_id);
		return `<a class="hit ${r.status}" href="#/task/${r.id}">
			<div class="meta"><span class="id">#${r.id}</span>${c ? `<i class="dot" style="--c:${c}"></i>` : ''}<span>${esc(r.project)}</span>${r.due ? `<span>due ${r.due}</span>` : ''}${r.priority ? `<span class="prio p${r.priority}">${PRIO[r.priority]}</span>` : ''}${r.archived ? '<span class="st">Archived</span>' : ''}<span class="st st-${r.status}">${STATUS[r.status]}</span></div>
			<div class="title">${mark(r.title)}</div>
			${r.snippet ? `<div class="snip"><span class="dim">${r.where}:</span> ${mark(r.snippet)}</div>` : ''}
			${r.labels.length ? `<div class="hit-labels">${r.labels.map((l) => chip(l)).join('')}</div>` : ''}
		</a>`;
	}).join('') : '<p class="dim">No matches.</p>';
}


/* ---------- settings ---------- */

async function versionLoad() {
	const v   = await api('GET', '/api/version');
	const box = $('#version-text');
	const tag = (t) => t.replace(/^v/, '');
	box.classList.toggle('warn', v.outdated);
	box.innerHTML = v.outdated
		? `Running ${esc(v.current)}. <b>${esc(tag(v.latest))} is out</b>: <a href="https://github.com/acidvegas/kanopy/releases/latest" target="_blank" rel="noopener">see what changed</a> and update.`
		: v.latest ? `Running ${esc(v.current)}, the latest release.` : `Running ${esc(v.current)}. ${v.check ? 'Could not reach GitHub to check for a newer release.' : 'The update check is off (KANOPY_UPDATE_CHECK=0).'}`;
}

async function setLoad() {
	versionLoad().catch(() => {});
	const conf = await api('GET', '/api/settings');
	const form = $('#settings-form');
	for (const key of ['due_time', 'digest_time', 'timezone']) form.elements[key].value = conf[key] ?? '';
	$('#board-form').elements.archive_days.value = conf.archive_days;
	$('#board-form').elements.signup.value = conf.signup;
	invitesShow(conf.signup !== 'open');
}

function usersFilter() { // the users matching the filter box, 100 at a time; scrolling near the end of the box adds the next 100
	const q = $('#users-filter').value.trim().toLowerCase();
	KB.usersMatch = KB.users.filter((u) => u.username.toLowerCase().includes(q));
	KB.usersShown = 0;
	$('#users').innerHTML = '';
	$('#users').scrollTop = 0;
	usersMore();
}

function usersMore() {
	const next = KB.usersMatch.slice(KB.usersShown, KB.usersShown + 100);
	KB.usersShown += next.length;
	$('#users').insertAdjacentHTML('beforeend', next.map((u) => `<div class="user-row" data-name="${esc(u.username)}"><span class="user-name">${avatar(u.username)}<b>${esc(u.username)}</b>${u.is_admin ? '<small class="pill">admin</small>' : ''}</span><span class="dim" title="${new Date(u.created).toLocaleString()}">joined ${ago(u.created)}</span>${u.id === KB.me.id ? '' : `<span class="row-acts">${KB.me.passwords ? `<button type="button" class="link-btn" data-user-act="reset" data-id="${u.id}" data-name="${esc(u.username)}">Reset password</button><button type="button" class="link-btn" data-user-act="2fa" data-id="${u.id}" data-name="${esc(u.username)}">Reset 2FA</button>` : ''}<button type="button" class="icon small danger" data-user-act="delete" data-id="${u.id}" data-name="${esc(u.username)}" title="Delete ${esc(u.username)}" aria-label="Delete ${esc(u.username)}">${SVG.trash}</button></span>`}</div>`).join('') || (KB.usersShown ? '' : '<p class="dim">No users match.</p>'));
}

function invitesShow(on) { // with open signup nobody needs an invite, so the card is just Users
	$('#invite-new').hidden = $('#invite-sec').hidden = $('#users-h3').hidden = !on;
	$('#users-title').textContent = on ? 'Users and invites' : 'Users';
	$('#users-text').hidden = !on;
}

async function setSave() {
	const form = $('#settings-form');
	await api('PUT', '/api/settings', { due_time: form.elements.due_time.value, digest_time: form.elements.digest_time.value, timezone: form.elements.timezone.value });
	await setLoad();
	toast('Settings saved');
}


/* ---------- sidebar drag and drop ---------- */

function dndBind() {
	const tree  = $('#kb-tree');
	const clear = () => tree.querySelectorAll('.drop-before, .drop-after, .drop-into').forEach((el) => el.classList.remove('drop-before', 'drop-after', 'drop-into'));
	const zone  = (e, el) => {
		if (KB.dragTask || !el.classList.contains('project')) return 'into';
		const r = el.getBoundingClientRect(), y = (e.clientY - r.top) / r.height;
		return y < .3 ? 'before' : y > .7 ? 'after' : 'into';
	};
	tree.addEventListener('dragstart', (e) => {
		const el = e.target.closest('.item.project');
		if (!el) return;
		KB.dragProject = +el.href.split('/').pop();
		e.dataTransfer.effectAllowed = 'move';
		e.dataTransfer.setData('text/plain', String(KB.dragProject));
	});
	tree.addEventListener('dragend', () => { KB.dragProject = null; clear(); });
	tree.addEventListener('dragover', (e) => {
		const el = e.target.closest('.item');
		if (!el || !(KB.dragProject || KB.dragTask)) return;
		e.preventDefault();
		clear();
		el.classList.add(`drop-${zone(e, el)}`);
	});
	tree.addEventListener('dragleave', (e) => { if (!tree.contains(e.relatedTarget)) clear(); });
	tree.addEventListener('drop', (e) => {
		const el = e.target.closest('.item');
		if (!el) return;
		e.preventDefault();
		const where  = zone(e, el);
		const target = el.classList.contains('project') ? +el.href.split('/').pop() : null;
		clear();
		if (KB.dragTask) {
			const id = KB.dragTask;
			KB.dragTask = null;
			if (!target) return;
			return guard(async () => { await api('PATCH', `/api/tasks/${id}`, { project_id: target }); await kbLoad(); await kbRefreshTask(id); toast(`Moved #${id} to ${project(target).path}`); });
		}
		const moving = KB.dragProject;
		KB.dragProject = null;
		if (!moving || moving === target) return;
		const parent = !target ? null : where === 'into' ? target : project(target).parent_id;
		const ids    = KB.projects.filter((p) => p.parent_id === parent && p.id !== moving).map((p) => p.id);
		if (where === 'into' || !target) ids.push(moving);
		else ids.splice(ids.indexOf(target) + (where === 'after' ? 1 : 0), 0, moving);
		guard(async () => { await api('POST', '/api/projects/order', { parent_id: parent, ids }); await kbLoad(); });
	});
}


/* ---------- bulk select ---------- */

async function bulkApply(change, done) {
	const ids = [...KB.picked];
	if (!ids.length) return toast('Select some tasks first', true);
	await guard(async () => {
		await api('POST', '/api/tasks/bulk', { ids, ...change });
		await kbLoad();
		toast(done);
	});
}

function bulkBar() {
	const bar = $('#bulk');
	bar.hidden = !KB.selecting || KB.view !== 'board';
	if (bar.hidden) return;
	const tasks = KB.tasks.filter((t) => KB.picked.has(t.id));
	const used  = [...new Set(tasks.flatMap((t) => t.labels))].sort();
	$('#bulk-count').textContent = `${KB.picked.size} selected`;
	$('#bulk-status').value = '';
	$('#bulk-project').innerHTML = '<option value="">Move to project</option>' + KB.projects.filter((p) => !p.archived).map((p) => `<option value="${p.id}">${esc(p.path)}</option>`).join('');
	$('#bulk-labels').innerHTML = KB.labels.map((l) => `<option value="${esc(l.name)}">`).join('');
	$('#bulk-label').value = '';
	$('#bulk-unlabel').innerHTML = '<option value="">Remove label</option>' + used.map((l) => `<option value="${esc(l)}">${esc(l)}</option>`).join('');
	$('#bulk-unlabel').disabled = !used.length;
	document.body.style.setProperty('--bulk-h', bar.offsetHeight + 'px'); // the card lists leave this much room so the bar never covers the last card
}

function bulkMode(on) {
	KB.selecting = on;
	KB.picked.clear();
	document.body.classList.toggle('selecting', on);
	if (on && KB.task) location.hash = kbBase();
	kbBar();
	kbBoard();
}


/* ---------- attachments ---------- */

function thumbsFree() {
	for (const p of KB.thumbs.values()) p.then(URL.revokeObjectURL).catch(() => {});
	KB.thumbs.clear();
	KB.thumbsFor = null;
}

async function fileBlob(id) {
	const res = await fetch(`/api/attachments/${id}`);
	if (!res.ok) throw new Error(`download failed (${res.status})`);
	return URL.createObjectURL(await res.blob());
}

async function fileUpload(files) {
	const id   = KB.task.id;
	const form = new FormData();
	for (const f of files) form.append('file', f);
	await guard(async () => {
		toast(`Uploading ${files.length} file${files.length === 1 ? '' : 's'}...`);
		const res  = await fetch(`/api/tasks/${id}/attachments`, { method: 'POST', body: form });
		const data = await res.json().catch(() => ({}));
		if (!res.ok) throw new Error(data.error || (res.status === 413 ? 'upload too large' : res.statusText));
		if (KB.task?.id === id) await kbTaskSaved(data);
		toast('Uploaded');
	});
}


/* ---------- themes ---------- */

const THEMES = [ // key, name, panel, bg, accent, accent2, text, muted
	['', 'Purple (default)', '#0c0a16', '#07060d', '#a78bfa', '#f472b6', '#e6e3f2', '#8a85a8'],
	['dracula', 'Dracula', '#282a36', '#21222c', '#bd93f9', '#ff79c6', '#f8f8f2', '#9ea4c8'],
	['nord', 'Nord', '#2e3440', '#242933', '#88c0d0', '#81a1c1', '#eceff4', '#9aa5b8'],
	['gruvbox', 'Gruvbox', '#282828', '#1d2021', '#fabd2f', '#fe8019', '#ebdbb2', '#a89984'],
	['catppuccin', 'Catppuccin Mocha', '#181825', '#11111b', '#cba6f7', '#f5c2e7', '#cdd6f4', '#9399b2'],
	['tokyonight', 'Tokyo Night', '#1a1b26', '#16161e', '#7aa2f7', '#bb9af7', '#c0caf5', '#7f86ad'],
	['onedark', 'One Dark', '#21252b', '#1e2127', '#61afef', '#c678dd', '#abb2bf', '#7f848e'],
	['monokai', 'Monokai', '#272822', '#1e1f1c', '#a6e22e', '#66d9ef', '#f8f8f2', '#90908a'],
	['githubdark', 'GitHub Dark', '#161b22', '#0d1117', '#58a6ff', '#bc8cff', '#e6edf3', '#8b949e'],
	['github', 'GitHub Light', '#ffffff', '#f6f8fa', '#0969da', '#8250df', '#1f2328', '#656d76']
];

function themeRender() {
	const cur = document.documentElement.dataset.theme || '';
	$('#themes').innerHTML = THEMES.map(([key, name, panel, bg, accent, accent2, text, muted]) => `<button type="button" class="theme${key === cur ? ' on' : ''}" data-theme-key="${key}">
		<span class="theme-preview" style="background:${bg}"><i style="background:${panel}"></i><span class="tp-main2"><span class="bar" style="background:linear-gradient(90deg, ${accent}, ${accent2}); width: 60%"></span><span class="bar" style="background:${text}; width: 85%; opacity: .8"></span><span class="bar" style="background:${muted}; width: 45%"></span></span></span>
		<span class="theme-name">${esc(name)}</span>
	</button>`).join('');
}

function themeSet(key) {
	document.documentElement.dataset.theme = key;
	document.cookie = `kb_theme=${key}; max-age=${key ? 31536000 : 0}; path=/; samesite=lax`;
	window.kbLogo(key);
	themeRender();
}


/* ---------- accounts ---------- */

const SET_TABS = ['account', 'notifications', 'teams', 'data', 'admin'];

async function accountLoad() {
	const form = $('#profile-form');
	themeRender();
	$('#me-name').textContent = KB.me.username + (KB.me.is_admin ? ' (admin)' : '');
	$('#me-avatar').innerHTML = avatar(KB.me.username);
	form.elements.ntfy_topic.value = KB.me.ntfy_topic;
	form.elements.ntfy_url.value   = KB.me.ntfy_url;
	form.elements.ntfy_token.value = '';
	form.elements.ntfy_token.placeholder = KB.me.ntfy_token_set ? 'set (blank keeps it)' : 'not set';
	$('#me-token-clear').hidden = !KB.me.ntfy_token_set;
	for (const k of PREFS) form.elements[k].checked = !!KB.me[k];
	form.elements.timezone.value = KB.me.timezone;
	form.elements.timezone.placeholder = `automatic (${KB.me.timezone_auto || browserZone()})`;
	if (!$('#tz-list').options.length && Intl.supportedValuesOf) $('#tz-list').innerHTML = Intl.supportedValuesOf('timeZone').map((z) => `<option value="${esc(z)}">`).join('');
	const [teams, tokens] = await Promise.all([api('GET', '/api/teams'), api('GET', '/api/tokens')]);
	KB.teams = teams.teams;
	teamsRender();
	tokensRender(tokens.tokens);
	tfaLoad();
	ssoLoad();
	bioLoad();
	if (KB.me.is_admin) usersLoad();
}

async function ssoLoad() {
	ssoRender((await api('GET', '/api/me/sso')).providers);
}

function ssoRender(providers) { // the sign-in methods beside "Signed in as": this session's in colour, the rest grey; each opens its own box
	KB.providers = providers;
	const now  = KB.me.signed_in_with;
	const lock = '<svg class="si" viewBox="0 0 24 24"><rect x="4" y="11" width="16" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 8 0v4"/></svg>';
	const shield = '<svg class="si" viewBox="0 0 24 24"><path d="M12 3 4 6v6c0 5 3.5 8 8 9 4.5-1 8-4 8-9V6z"/><path d="m9 12 2 2 4-4"/></svg>';
	const via  = now === 'password' ? `<span class="sso-icon">${lock}</span>password` : providers.find((p) => p.provider === now) ? `${ssoIcon(providers.find((p) => p.provider === now))}${esc(providers.find((p) => p.provider === now).label)}` : '';
	$('#signin-via').innerHTML = via ? ` with <span class="via">${via}</span>` : '';
	const last = !(KB.me.passwords && KB.me.password_set) && providers.filter((p) => p.linked).length === 1; // the only way in can't be unlinked
	const btn  = (act, key, text, cls = '') => `<button type="button" class="link-btn ${cls}" data-mact="${act}" data-key="${key}">${text}</button>`;
	const pass = KB.me.passwords ? `<div class="row-item"><span class="sso-icon">${lock}</span><b>Password</b>${KB.me.password_set ? '<small class="pill">set</small>' : '<small class="pill off">not set</small>'}${now === 'password' ? '<small class="pill">in use</small>' : ''}<span class="spacer"></span>${btn('password', 'password', KB.me.password_set ? 'Change' : 'Add a password')}</div>` : '';
	const rows = providers.map((p) => `<div class="row-item">${ssoIcon(p)}<b>${esc(p.label)}</b>${p.linked ? `<span class="dim">${esc(p.name)}</span>` : '<small class="pill off">not linked</small>'}${now === p.provider ? '<small class="pill">in use</small>' : ''}<span class="spacer"></span>${p.linked && now !== p.provider ? btn('switch', p.provider, 'Sign in with it') : ''}${p.linked && !last ? btn('unlink', p.provider, 'Unlink', 'danger') : ''}${!p.linked ? btn('link', p.provider, 'Link') : ''}</div>`).join('');
	const tfa  = KB.me.passwords ? `<div class="row-item"><span class="sso-icon">${shield}</span><b>Two-factor sign-in</b>${KB.tfaOn ? '<small class="pill">on</small>' : '<small class="pill off">off</small>'}<span class="spacer"></span>${btn('tfa', 'tfa', 'Manage')}</div>` : '';
	const devs = `<div class="row-item"><span class="sso-icon"><svg class="si" viewBox="0 0 24 24"><rect x="3" y="4" width="18" height="12" rx="2"/><path d="M8 20h8M12 16v4"/></svg></span><b>Signed-in devices</b><span class="spacer"></span>${btn('sessions', 'sessions', 'Manage')}</div>`;
	$('#methods').innerHTML = pass + rows + tfa + devs;
}

async function sessionsOpen() {
	sessionsRender((await api('GET', '/api/me/sessions')).sessions);
	$('#sessions-dlg').showModal();
}

function sessionsRender(list) {
	const via = (m) => m === 'password' ? 'password' : KB.providers.find((p) => p.provider === m)?.label || '';
	$('#sessions').innerHTML = list.map((s) => `<div class="row-item"><b>${esc(browserName(s.agent))}</b>${s.current ? '<small class="pill">this device</small>' : ''}<span class="dim">${via(s.method) ? `with ${esc(via(s.method))} · ` : ''}${s.seen ? `active ${ago(s.seen)}` : 'signed in'}</span><span class="spacer"></span>${s.current ? '' : `<button type="button" class="link-btn danger" data-session="${s.id}">Sign out</button>`}</div>`).join('');
	$('#sessions-others').hidden = list.length < 2;
}

function browserName(agent) { // "Firefox on Linux" from a User-Agent; unknown parts are left out
	const b = /Edg\//.test(agent) ? 'Edge' : /Firefox\//.test(agent) ? 'Firefox' : /Chrome\//.test(agent) ? 'Chrome' : /Safari\//.test(agent) ? 'Safari' : '';
	const o = /iPhone/.test(agent) ? 'iPhone' : /iPad/.test(agent) ? 'iPad' : /Android/.test(agent) ? 'Android' : /Windows/.test(agent) ? 'Windows' : /Mac OS X/.test(agent) ? 'Mac' : /Linux/.test(agent) ? 'Linux' : '';
	return b && o ? `${b} on ${o}` : b || o || 'Unknown browser';
}

function pwOpen() {
	const set   = KB.me.password_set;
	const names = KB.providers.filter((p) => p.linked).map((p) => p.label).join(' or ');
	const f     = $('#pw-form');
	f.reset();
	$('#pw-title').textContent = set ? 'Change password' : 'Add a password';
	$('#pw-text').textContent  = set ? 'Your other signed-in sessions are signed out.' : `A backup way in${names ? ` if ${names} is ever down` : ''}. You can then protect it with two-factor sign-in.`;
	$('#pw-current').hidden = !set;
	f.elements.current_password.required = set;
	$('#pw-dlg').showModal();
	(set ? f.elements.current_password : f.elements.password).focus();
}

async function pwSave(f) {
	if (f.elements.password.value !== f.elements.confirm.value) return toast('The new passwords do not match', true);
	const had = KB.me.password_set;
	KB.me = { ...KB.me, ...await api('PATCH', '/api/me', { password: f.elements.password.value, current_password: f.elements.current_password.value }) };
	$('#pw-dlg').close();
	ssoRender(KB.providers);
	tfaLoad();
	toast(had ? 'Password changed' : 'Password added');
}

function accountBind() {
	$('#auth-form').addEventListener('submit', (e) => { e.preventDefault(); authSubmit(); });
	$('#auth-passkey').onclick = () => authPasskey();
	$('#tfa').addEventListener('click', (e) => { const btn = e.target.closest('[data-tfa]'); if (btn) guard(() => tfaAction(btn)); });
	$('#pw-form').addEventListener('submit', (e) => { e.preventDefault(); guard(() => pwSave(e.target)); });
	$('#pw-cancel').onclick = () => $('#pw-dlg').close();
	$('#signin-change').onclick = () => $('#methods-dlg').showModal();
	$('#users-filter').oninput = usersFilter;
	$('#sessions').addEventListener('click', (e) => { const id = e.target.closest('[data-session]')?.dataset.session; if (id) guard(async () => { sessionsRender((await api('DELETE', `/api/me/sessions/${id}`)).sessions); toast('Signed out'); }); });
	$('#sessions-others').onclick = () => guard(async () => { sessionsRender((await api('DELETE', '/api/me/sessions')).sessions); toast('Signed out everywhere else'); });
	$('#users').onscroll = (e) => { const box = e.target; if (box.scrollTop + box.clientHeight > box.scrollHeight - 200 && KB.usersShown < KB.usersMatch.length) usersMore(); };
	$('#methods').addEventListener('click', (e) => {
		const btn = e.target.closest('[data-mact]');
		if (!btn) return;
		const act = btn.dataset.mact, key = btn.dataset.key;
		if (act === 'tfa') { $('#methods-dlg').close(); return $('#tfa-dlg').showModal(); }
		if (act === 'sessions') { $('#methods-dlg').close(); return guard(sessionsOpen); }
		if (act !== 'unlink') $('#methods-dlg').close();
		if (act === 'password') return pwOpen();
		if (act === 'link') return guard(async () => { const password = KB.me.password_set ? await ask({ title: 'Confirm your password', value: '', ok: 'Continue', secret: true }) : ''; if (password !== null) location.href = (await api('POST', `/api/me/sso/${key}`, { password })).url; });
		if (act === 'switch') return void (location.href = `/api/sso/${key}`);
		guard(async () => { ssoRender((await api('DELETE', `/api/me/sso/${key}`)).providers); toast('Unlinked'); });
	});
	$('#themes').addEventListener('click', (e) => { const btn = e.target.closest('[data-theme-key]'); if (btn) themeSet(btn.dataset.themeKey); });
	$('#avatar-pick').onclick = () => $('#avatar-file').click();
	$('#avatar-file').onchange = (e) => { const file = e.target.files[0]; e.target.value = ''; if (file) guard(() => avatarUpload(file)); };
	$('#logout').onclick = () => guard(async () => { await api('POST', '/api/logout'); location.reload(); });
	$('#bio-form').addEventListener('submit', (e) => { e.preventDefault(); guard(bioSave); });
	$('#bio-form').addEventListener('click', (e) => {
		if (e.target.matches('.bio-emoji')) return emojiPick(e.target);
		if (e.target.closest('#acct-add')) return socialMenu(e.target.closest('#acct-add'));
		if (e.target.closest('[data-acct-del]')) return e.target.closest('.acct-row').remove();
		const edit = e.target.closest('[data-acct-edit]');
		if (edit) { const row = edit.closest('.acct-row'); row.outerHTML = socialRow(row.dataset.platform).replace('<input ', `<input value="${esc(row.dataset.value)}" `); $(`#acct-rows .acct-row:not([data-value]) input`).focus(); }
	});
	$('#profile-form').addEventListener('submit', (e) => {
		e.preventDefault();
		const f    = e.target.elements;
		const body = { ntfy_topic: f.ntfy_topic.value, ntfy_url: f.ntfy_url.value, ntfy_token: f.ntfy_token.value };
		for (const k of PREFS) body[k] = f[k].checked;
		body.timezone = f.timezone.value.trim();
		guard(async () => { KB.me = { ...KB.me, ...await api('PATCH', '/api/me', body) }; accountLoad(); toast('Notifications saved'); });
	});
	$('#me-token-clear').onclick = () => guard(async () => { KB.me = { ...KB.me, ...await api('PATCH', '/api/me', { clear_ntfy_token: true }) }; accountLoad(); toast('Token removed'); });
	$('#team-new').addEventListener('submit', (e) => {
		e.preventDefault();
		guard(async () => { KB.teams = (await api('POST', '/api/teams', { name: e.target.elements.name.value })).teams; e.target.reset(); teamsRender(); });
	});
	$('#teams').addEventListener('click', async (e) => {
		const btn = e.target.closest('[data-team]');
		if (!btn) return;
		const id   = btn.closest('.team').dataset.id;
		const user = btn.dataset.user;
		const act  = btn.dataset.team;
		const team = KB.teams.find((t) => String(t.id) === id);
		if (act === 'delete' && !await ask({ title: 'Delete this team?', text: 'Projects shared with it stop being shared with its members.', ok: 'Delete', danger: true })) return;
		if (act === 'leave' && !await ask({ title: `Leave ${team.name}?`, text: 'You lose access to projects shared only with this team.', ok: 'Leave', danger: true })) return;
		const name = act === 'add' ? await ask({ title: `Add to ${team.name}`, text: 'Their username.', value: '', ok: 'Add' }) : null;
		const hook = act === 'hook' ? await hookAsk(team) : null;
		if ((act === 'add' && !name) || (act === 'hook' && hook === null)) return;
		guard(async () => {
			const res = act === 'delete' ? await api('DELETE', `/api/teams/${id}`)
				: act === 'add' ? await api('POST', `/api/teams/${id}/members`, { username: name })
				: act === 'hook' ? await api('PUT', `/api/teams/${id}/webhook`, hook)
				: act === 'remove' || act === 'leave' ? await api('DELETE', `/api/teams/${id}/members/${user || KB.me.id}`)
				: await api('PATCH', `/api/teams/${id}/members/${user}`, { owner: act === 'promote' });
			KB.teams = res.teams;
			teamsRender();
		});
	});
	$('#token-new').addEventListener('submit', (e) => {
		e.preventDefault();
		guard(async () => {
			const projects = [...e.target.querySelectorAll('.tok-list input:checked')].map((c) => +c.value);
			const t = await api('POST', '/api/tokens', { name: e.target.elements.name.value, role: e.target.elements.role.value, projects, days: +e.target.elements.days.value || null });
			e.target.reset();
			$('.tok-proj').open = false;
			tokProjects();
			secretShow($('#token-shown'), 'Copy this token now; it is not shown again.', t.token, `claude mcp add --transport http -s user kanopy ${location.origin}/mcp --header "X-Agent: claude" --header "X-Key: ${t.token}"`);
			tokensRender((await api('GET', '/api/tokens')).tokens);
		});
	});
	$('.tok-proj').addEventListener('toggle', (e) => { if (e.target.open && !e.target.querySelector('.tok-list input')) tokProjects(); });
	$('.tok-list').addEventListener('change', () => { const n = $('.tok-list').querySelectorAll('input:checked').length; $('.tok-proj summary').textContent = n ? `${n} project${n === 1 ? '' : 's'}` : 'All projects'; });
	$('#tokens').addEventListener('click', async (e) => {
		const btn = e.target.closest('[data-token]');
		if (!btn || !await ask({ title: 'Revoke this token?', text: 'Agents using it stop working.', ok: 'Revoke', danger: true })) return;
		guard(async () => { await api('DELETE', `/api/tokens/${btn.dataset.token}`); tokensRender((await api('GET', '/api/tokens')).tokens); });
	});
	$('#trash').addEventListener('click', (e) => {
		const btn = e.target.closest('[data-trash]');
		if (btn) guard(async () => { const t = await api('POST', `/api/trash/${btn.dataset.trash}/restore`); await kbLoad(); trashLoad(); toast(`Restored #${t.id}`); });
	});
	$('#invite-new').onclick = () => guard(async () => {
		const inv = await api('POST', '/api/invites');
		secretShow($('#invite-shown'), 'Send this link to the person you are inviting. It works once and expires in 7 days.', inv.url);
		usersLoad();
	});
	$('#invites').addEventListener('click', (e) => {
		const btn = e.target.closest('[data-invite]');
		if (btn) guard(async () => { await api('DELETE', `/api/invites/${btn.dataset.invite}`); usersLoad(); });
	});
	$('#users').addEventListener('click', async (e) => {
		const btn = e.target.closest('[data-user-act]');
		if (!btn) return;
		const id = btn.dataset.id, name = btn.dataset.name;
		if (btn.dataset.userAct === '2fa') {
			if (await ask({ title: `Turn off two-factor sign-in for ${name}?`, text: 'Their authenticator app, passkeys and recovery codes are removed, so their password alone signs them in. Use this when they are locked out.', ok: 'Turn off', danger: true })) guard(async () => { await api('DELETE', `/api/users/${id}/2fa`); toast(`Two-factor sign-in off for ${name}`); });
		} else if (btn.dataset.userAct === 'reset') {
			const pw = await ask({ title: `New password for ${name}`, text: 'At least 8 characters. They are signed out everywhere.', value: '', ok: 'Set password', secret: true });
			if (pw) guard(async () => { await api('POST', `/api/users/${id}/password`, { password: pw }); toast(`Password set for ${name}`); });
		} else guard(async () => {
			const f      = await api('GET', `/api/users/${id}/footprint`);
			const shared = f.shared ? ` ${f.shared} of those projects ${f.shared === 1 ? 'is' : 'are'} shared with others.` : '';
			const keep   = await ask({ title: `Delete ${name}?`, text: `This permanently deletes ${f.projects} project${f.projects === 1 ? '' : 's'} and ${f.tasks} task${f.tasks === 1 ? '' : 's'} they own.${shared} Their comments elsewhere stay. This cannot be undone.`, ok: 'Delete', danger: true, check: `Keep their labels as yours (${f.tags} tag${f.tags === 1 ? '' : 's'} on other people's tasks)` });
			if (keep === null) return;
			await api('DELETE', `/api/users/${id}`, { keep_labels: keep });
			await kbLoad();
			usersLoad();
		});
	});
	$('#kb-access').onclick = () => shareOpen();
	$('#access-add').onclick = () => shareAdd();
	$('#access-dlg').addEventListener('close', () => guard(kbLoad)); // the avatars beside the project name pick up the change
	$('#access-who').addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); shareAdd(); } });
	$('#access-filter').addEventListener('input', () => shareRender());
	$('#access-list').addEventListener('click', (e) => {
		const btn = e.target.closest('[data-access-del]');
		if (btn) guard(async () => shareRender((await api('DELETE', `/api/shares/${btn.dataset.accessDel}`)).shares));
	});
	$('#access-list').addEventListener('change', (e) => {
		const sel = e.target.closest('[data-access-role]');
		if (sel) guard(async () => shareRender((await api('POST', `/api/projects/${KB.project}/shares`, { [sel.dataset.kind === 'team' ? 'team' : 'username']: sel.dataset.name, role: sel.value })).shares));
	});
	$('#kb-more').onclick = (e) => { e.stopPropagation(); $('#kb-more').setAttribute('aria-expanded', $('#bar').classList.toggle('more-open')); };
	document.addEventListener('click', (e) => { if (!e.target.closest('#kb-more')) { $('#bar').classList.remove('more-open'); $('#kb-more').setAttribute('aria-expanded', 'false'); } }); // any tap, in the menu or outside it, closes it
	$('#kb-activity').onclick = () => location.hash = KB.view === 'activity' ? `#/board/${KB.project}` : `#/activity/${KB.project}`;
	$('#activity').addEventListener('click', (e) => { const btn = e.target.closest('#activity-more'); if (btn && !btn.disabled) { btn.disabled = true; guard(() => activityLoad(true)).finally(() => btn.disabled = false); } });
	$('#inbox').addEventListener('click', (e) => {
		if (e.target.closest('#inbox-read')) return guard(async () => { inboxRender(await api('POST', '/api/notifications/read', {})); KB.me.unread = 0; meRender(); });
		const row = e.target.closest('.note[data-id]');
		if (row && row.classList.contains('unread')) api('POST', '/api/notifications/read', { ids: [+row.dataset.id] }).then((n) => { KB.me.unread = n.unread; meRender(); });
	});
	$('#kb-tree').addEventListener('click', (e) => {
		if (e.target.closest('[data-mine]')) $('#kb-filter').value = '@me';
		else if (e.target.closest('[data-all]') && $('#kb-filter').value.trim() === '@me') $('#kb-filter').value = '';
		else return;
		setTimeout(() => { kbTree(); kbRender(); });
	});
}

async function avatarUpload(file) {
	const img = await createImageBitmap(file).catch(() => { throw new Error('that file is not an image this browser can read'); });
	const side = Math.min(img.width, img.height);
	const can  = Object.assign(document.createElement('canvas'), { width: 256, height: 256 });
	can.getContext('2d').drawImage(img, (img.width - side) / 2, (img.height - side) / 2, side, side, 0, 0, 256, 256);
	const blob = await new Promise((resolve) => can.toBlob(resolve, 'image/webp', .88));
	const form = new FormData();
	form.append('file', blob, 'avatar.webp');
	const res  = await fetch('/api/me/avatar', { method: 'PUT', body: form });
	const data = await res.json().catch(() => ({}));
	if (!res.ok) throw new Error(data.error || res.statusText);
	KB.me = { ...KB.me, ...data };
	await kbLoad();
	accountLoad();
	toast('Picture updated');
}

function authShow(mode, token, picked = {}) { // mode sso: a GitHub or Google sign-in picks its username; token is then its signup ticket
	const f = $('#auth-form');
	$('#auth').hidden = false;
	$('#auth').dataset.mode = mode;
	$('#auth').dataset.token = token || '';
	const fresh = mode !== 'login'; // signup, setup and sso all make a new account
	const sso   = mode === 'sso';
	$('#auth-title').textContent = { signup: 'Create your account', setup: 'Create the admin account', login: 'Welcome back', sso: 'Pick a username' }[mode];
	$('#auth-submit').textContent = fresh ? 'Create account' : 'Sign in';
	$('#auth-text').textContent = { signup: `${token ? 'You were invited to this board. ' : ''}Pick a username (lowercase) and a password of at least 8 characters.`, setup: 'This board has no accounts yet. The first one is the admin: pick a username (lowercase) and a password of at least 8 characters.', login: 'Sign in to your board.', sso: `Signed in as ${picked.name}. Pick a username for this board (lowercase).` }[mode];
	$('#auth-password').hidden = sso;
	f.elements.password.required = !sso;
	$('#auth-confirm').hidden = !fresh || sso;
	f.elements.password.autocomplete = fresh ? 'new-password' : 'current-password';
	if (sso) f.elements.username.value = picked.username || '';
	$('#auth-error').hidden = true;
	if (mode === 'signup' && token) fetch(`/api/invites/check/${token}`).then((res) => { if (!res.ok) authError('This invite link is invalid, used or expired. Ask for a new one.'); });
	f.elements.username.focus();
	authOptions();
}

const SSO_ICONS = { // sign-in provider logos (Simple Icons, CC0; Google's four-colour G); an OpenID Connect provider named Gitea or Forgejo gets its own logo
	github : '<svg viewBox="0 0 24 24" fill="currentColor"><path d="M12 .297c-6.63 0-12 5.373-12 12 0 5.303 3.438 9.8 8.205 11.385.6.113.82-.258.82-.577 0-.285-.01-1.04-.015-2.04-3.338.724-4.042-1.61-4.042-1.61C4.422 18.07 3.633 17.7 3.633 17.7c-1.087-.744.084-.729.084-.729 1.205.084 1.838 1.236 1.838 1.236 1.07 1.835 2.809 1.305 3.495.998.108-.776.417-1.305.76-1.605-2.665-.3-5.466-1.332-5.466-5.93 0-1.31.465-2.38 1.235-3.22-.135-.303-.54-1.523.105-3.176 0 0 1.005-.322 3.3 1.23.96-.267 1.98-.399 3-.405 1.02.006 2.04.138 3 .405 2.28-1.552 3.285-1.23 3.285-1.23.645 1.653.24 2.873.12 3.176.765.84 1.23 1.91 1.23 3.22 0 4.61-2.805 5.625-5.475 5.92.42.36.81 1.096.81 2.22 0 1.606-.015 2.896-.015 3.286 0 .315.21.69.825.57C20.565 22.092 24 17.592 24 12.297c0-6.627-5.373-12-12-12"/></svg>',
	google : '<svg viewBox="0 0 48 48"><path fill="#FFC107" d="M43.6 20.1H42V20H24v8h11.3c-1.6 4.7-6.1 8-11.3 8-6.6 0-12-5.4-12-12s5.4-12 12-12c3.1 0 5.8 1.2 8 3l5.7-5.7C34 6.1 29.3 4 24 4 13 4 4 13 4 24s9 20 20 20 20-9 20-20c0-1.3-.1-2.6-.4-3.9z"/><path fill="#FF3D00" d="m6.3 14.7 6.6 4.8C14.7 15.1 19 12 24 12c3.1 0 5.8 1.2 8 3l5.7-5.7C34 6.1 29.3 4 24 4 16.3 4 9.7 8.3 6.3 14.7z"/><path fill="#4CAF50" d="M24 44c5.2 0 9.9-2 13.4-5.2l-6.2-5.2A11.9 11.9 0 0 1 24 36c-5.2 0-9.6-3.3-11.3-7.9l-6.5 5C9.5 39.6 16.2 44 24 44z"/><path fill="#1976D2" d="M43.6 20.1H42V20H24v8h11.3a12 12 0 0 1-4.1 5.6l6.2 5.2C37 39.2 44 34 44 24c0-1.3-.1-2.6-.4-3.9z"/></svg>',
	gitea  : '<svg viewBox="0 0 24 24" fill="#609926"><path d="M4.209 4.603c-.247 0-.525.02-.84.088-.333.07-1.28.283-2.054 1.027C-.403 7.25.035 9.685.089 10.052c.065.446.263 1.687 1.21 2.768 1.749 2.141 5.513 2.092 5.513 2.092s.462 1.103 1.168 2.119c.955 1.263 1.936 2.248 2.89 2.367 2.406 0 7.212-.004 7.212-.004s.458.004 1.08-.394c.535-.324 1.013-.893 1.013-.893s.492-.527 1.18-1.73c.21-.37.385-.729.538-1.068 0 0 2.107-4.471 2.107-8.823-.042-1.318-.367-1.55-.443-1.627-.156-.156-.366-.153-.366-.153s-4.475.252-6.792.306c-.508.011-1.012.023-1.512.027v4.474l-.634-.301c0-1.39-.004-4.17-.004-4.17-1.107.016-3.405-.084-3.405-.084s-5.399-.27-5.987-.324c-.187-.011-.401-.032-.648-.032zm.354 1.832h.111s.271 2.269.6 3.597C5.549 11.147 6.22 13 6.22 13s-.996-.119-1.641-.348c-.99-.324-1.409-.714-1.409-.714s-.73-.511-1.096-1.52C1.444 8.73 2.021 7.7 2.021 7.7s.32-.859 1.47-1.145c.395-.106.863-.12 1.072-.12zm8.33 2.554c.26.003.509.127.509.127l.868.422-.529 1.075a.686.686 0 0 0-.614.359.685.685 0 0 0 .072.756l-.939 1.924a.69.69 0 0 0-.66.527.687.687 0 0 0 .347.763.686.686 0 0 0 .867-.206.688.688 0 0 0-.069-.882l.916-1.874a.667.667 0 0 0 .237-.02.657.657 0 0 0 .271-.137 8.826 8.826 0 0 1 1.016.512.761.761 0 0 1 .286.282c.073.21-.073.569-.073.569-.087.29-.702 1.55-.702 1.55a.692.692 0 0 0-.676.477.681.681 0 1 0 1.157-.252c.073-.141.141-.282.214-.431.19-.397.515-1.16.515-1.16.035-.066.218-.394.103-.814-.095-.435-.48-.638-.48-.638-.467-.301-1.116-.58-1.116-.58s0-.156-.042-.27a.688.688 0 0 0-.148-.241l.516-1.062 2.89 1.401s.48.218.583.619c.073.282-.019.534-.069.657-.24.587-2.1 4.317-2.1 4.317s-.232.554-.748.588a1.065 1.065 0 0 1-.393-.045l-.202-.08-4.31-2.1s-.417-.218-.49-.596c-.083-.31.104-.691.104-.691l2.073-4.272s.183-.37.466-.497a.855.855 0 0 1 .35-.077z"/></svg>',
	forgejo: '<svg viewBox="0 0 24 24" fill="#fb923c"><path d="M16.7773 0c1.6018 0 2.9004 1.2986 2.9004 2.9005s-1.2986 2.9004-2.9004 2.9004c-1.0854 0-2.0315-.596-2.5288-1.4787H12.91c-2.3322 0-4.2272 1.8718-4.2649 4.195l-.0007 2.1175a7.0759 7.0759 0 0 1 4.148-1.4205l.1176-.001 1.3385.0002c.4973-.8827 1.4434-1.4788 2.5288-1.4788 1.6018 0 2.9004 1.2986 2.9004 2.9005s-1.2986 2.9004-2.9004 2.9004c-1.0854 0-2.0315-.596-2.5288-1.4787H12.91c-2.3322 0-4.2272 1.8718-4.2649 4.195l-.0007 2.319c.8827.4973 1.4788 1.4434 1.4788 2.5287 0 1.602-1.2986 2.9005-2.9005 2.9005-1.6018 0-2.9004-1.2986-2.9004-2.9005 0-1.0853.596-2.0314 1.4788-2.5287l-.0002-9.9831c0-3.887 3.1195-7.0453 6.9915-7.108l.1176-.001h1.3385C14.7458.5962 15.692 0 16.7773 0ZM7.2227 19.9052c-.6596 0-1.1943.5347-1.1943 1.1943s.5347 1.1943 1.1943 1.1943 1.1944-.5347 1.1944-1.1943-.5348-1.1943-1.1944-1.1943Zm9.5546-10.4644c-.6596 0-1.1944.5347-1.1944 1.1943s.5348 1.1943 1.1944 1.1943c.6596 0 1.1943-.5347 1.1943-1.1943s-.5347-1.1943-1.1943-1.1943Zm0-7.7346c-.6596 0-1.1944.5347-1.1944 1.1943s.5348 1.1943 1.1944 1.1943c.6596 0 1.1943-.5347 1.1943-1.1943s-.5347-1.1943-1.1943-1.1943Z"/></svg>',
	oidc   : '<svg viewBox="0 0 24 24" fill="#f78c40"><path d="M14.54.889l-3.63 1.773v18.17c-4.15-.52-7.27-2.78-7.27-5.5 0-2.58 2.8-4.75 6.63-5.41v-2.31C4.42 8.322 0 11.502 0 15.332c0 3.96 4.74 7.24 10.91 7.78l3.63-1.71V.888m.64 6.724v2.31c1.43.25 2.71.7 3.76 1.31l-1.97 1.11 7.03 1.53-.5-5.21-1.87 1.06c-1.74-1.06-3.96-1.81-6.45-2.11z"/></svg>'
};

function ssoIcon(p) {
	const key = p.provider === 'oidc' && SSO_ICONS[p.label.toLowerCase()] ? p.label.toLowerCase() : p.provider;
	return `<span class="sso-icon">${SSO_ICONS[key] || SSO_ICONS.oidc}</span>`;
}

async function authOptions() { // GitHub and Google buttons, and the link between signing in and signing up
	const info  = await fetch('/api/setup').then((res) => res.json()).catch(() => ({ sso: [] }));
	const mode  = $('#auth').dataset.mode, token = $('#auth').dataset.token;
	const sso   = ['login', 'signup'].includes(mode) ? info.sso : [];
	const query = mode === 'signup' && token ? `?invite=${encodeURIComponent(token)}` : '';
	const form  = info.passwords !== false || !['login', 'signup'].includes(mode); // passwords off: only the provider buttons
	const wide  = !form || sso.length === 1; // full "Continue with" buttons; beside a password form, two or more share a row as logos
	const solo  = !form && sso.length === 1; // one provider and no passwords: kanopy and the provider side by side, and one big button
	$('#auth-sso').innerHTML = sso.map((p) => `<a href="/api/sso/${p.provider}${query}" title="Continue with ${esc(p.label)}" aria-label="Continue with ${esc(p.label)}">${ssoIcon(p)}${wide ? `<span>Continue with ${esc(p.label)}</span>` : ''}</a>`).join('');
	$('#auth-sso').hidden = !sso.length;
	$('#auth-sso').classList.toggle('row', !wide);
	$('#auth-sso').classList.toggle('solo', solo);
	$('#auth-pair').innerHTML = solo ? `<span class="pair-tile"><img src="${esc($('.auth-brand img').src)}" alt=""></span><span class="pair-line"></span><span class="pair-tile">${ssoIcon(sso[0])}</span>` : '';
	$('#auth-pair').hidden = !solo;
	$('.auth-brand').hidden = solo;
	$('#auth-or').hidden  = !sso.length || !form;
	$('#auth-submit').hidden = !form;
	if (!form) {
		const names = sso.map((p) => p.label).join(sso.length > 2 ? ', ' : ' or ').replace(/, ([^,]*)$/, ' or $1');
		if (solo && mode === 'login') $('#auth-title').textContent = `Sign in with ${sso[0].label}`;
		$('#auth-text').textContent = mode === 'signup' ? `Your account is made the first time you continue with ${names}.` : `Use your ${names} account to get to your board.`;
		document.querySelectorAll('#auth .auth-first, #auth-confirm').forEach((el) => { el.hidden = true; el.querySelector('input').required = false; });
	}
	$('#auth-alt').innerHTML = !form ? (mode !== 'login' || !sso.length ? '' : info.signup === 'open' ? 'New here? Continuing makes your account.' : 'New here? Ask an admin for an invite link.') : mode === 'login' && info.signup === 'open' ? 'No account? <a href="#/signup">Create one</a>' : mode === 'signup' && !token ? 'Have an account? <a href="#/login">Sign in</a>' : '';
	$('#auth-alt').hidden = !$('#auth-alt').innerHTML;
	if (mode === 'setup' && !token) { // the admin is only made from the setup link printed at start
		$('#auth-text').textContent = 'To create the admin, open the setup link kanopy printed when it started. With Docker: docker logs kanopy';
		$('#auth-submit').hidden = true;
		document.querySelectorAll('#auth .auth-first, #auth-confirm').forEach((el) => { el.hidden = true; el.querySelector('input').required = false; });
	}
}

function ssoReturn(q) { // back from GitHub or Google; the outcome is in the #fragment
	history.replaceState(null, '', '#/board/all');
	if (KB.me) {
		location.replace('#/settings/account');
		toast(q.has('linked') ? `${q.get('linked')} linked` : q.get('error') || 'Something went wrong.', !q.has('linked'));
	} else if (q.has('signup')) {
		authShow('sso', q.get('signup'), { name: q.get('name'), username: q.get('username') });
	} else {
		authShow('login');
		authError(q.get('error') || 'Something went wrong.');
	}
}

function authError(msg) {
	$('#auth-error').textContent = msg;
	$('#auth-error').hidden = false;
}

async function authSubmit() {
	const f      = $('#auth-form').elements;
	const mode   = $('#auth').dataset.mode;
	if (mode === 'second') return authSecond({ code: f.code.value });
	if (!['login', 'sso'].includes(mode) && f.password.value !== f.confirm.value) return authError('The passwords do not match.');
	const body = mode === 'sso' ? { ticket: $('#auth').dataset.token, username: f.username.value } : { username: f.username.value, password: f.password.value, token: $('#auth').dataset.token };
	const res  = await fetch(mode === 'sso' ? '/api/sso/signup' : `/api/${mode}`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
	const data = await res.json().catch(() => ({}));
	if (!res.ok) return authError(data.error || 'Something went wrong.');
	if (data.two_factor) return authSecondShow(data.ticket, data.two_factor); // the password was right; now the second factor
	$('#auth-form').reset();
	$('#auth').hidden = true;
	if (mode !== 'login') location.hash = '#/board/all';
	location.reload();
}

function authSecondShow(ticket, ways) {
	$('#auth').dataset.mode   = 'second';
	$('#auth').dataset.ticket = ticket;
	document.querySelectorAll('#auth .auth-first').forEach((el) => { el.hidden = true; el.querySelector('input').required = false; });
	$('#auth-sso').hidden = $('#auth-alt').hidden = true;
	$('#auth-second').hidden  = !ways.some((m) => m !== 'passkey');
	$('#auth-passkey').hidden = !ways.includes('passkey');
	$('#auth-text').textContent = !window.isSecureContext && $('#auth-second').hidden ? 'This account signs in with a passkey, which needs https. Open kanopy at its https address.' : '';
	$('#auth-error').hidden = true;
	if (!$('#auth-second').hidden) $('#auth-form').elements.code.focus();
}

async function authSecond(proof) {
	const res  = await fetch('/api/login/2fa', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ ticket: $('#auth').dataset.ticket, ...proof }) });
	const data = await res.json().catch(() => ({}));
	if (!res.ok) {
		if (/expired|password again/.test(data.error || '')) return location.reload(); // back to the password
		return authError(data.error || 'Something went wrong.');
	}
	location.reload();
}

async function authPasskey() {
	try {
		const opts = await fetch('/api/login/passkey', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ ticket: $('#auth').dataset.ticket }) }).then((res) => res.json());
		if (opts.error) return authError(opts.error);
		const cred = await navigator.credentials.get({ publicKey: PublicKeyCredential.parseRequestOptionsFromJSON(opts) });
		await authSecond({ passkey: cred.toJSON() });
	} catch (err) {
		authError(window.isSecureContext ? `Passkey sign-in did not finish: ${err.message}` : 'Passkeys need https. Open kanopy at its https address.');
	}
}

async function tfaLoad() {
	tfaRender(await api('GET', '/api/me/2fa'));
}

function tfaRender(st, setup = null) {
	KB.tfaOn = !!(st.totp || st.passkeys.length);
	if (KB.providers) ssoRender(KB.providers);
	if (!KB.me.password_set && !st.totp && !st.passkeys.length) return void ($('#tfa').innerHTML = '<p class="dim small">Add a password first: two-factor sign-in protects password sign-in.</p>');
	const secure = window.isSecureContext && 'PublicKeyCredential' in window;
	const keys   = st.passkeys.map((k) => `<div class="row-item"><b>${esc(k.name)}</b><span class="dim">added ${new Date(k.created).toLocaleDateString()} · ${k.used ? `last used ${new Date(k.used).toLocaleString()}` : 'never used'}</span><span class="spacer"></span><button type="button" class="link-btn danger" data-tfa="key-remove" data-id="${k.id}">Remove</button></div>`).join('');
	$('#tfa').innerHTML = `
		<div class="row-item"><b>Authenticator app</b>${st.totp ? '<small class="pill">on</small>' : '<small class="pill off">off</small>'}<span class="spacer"></span><button type="button" class="link-btn${st.totp ? ' danger' : ''}" data-tfa="${st.totp ? 'totp-off' : 'totp-on'}">${st.totp ? 'Turn off' : 'Set up'}</button></div>
		${setup ? `<div class="tfa-setup"><div class="tfa-qr">${qrSvg(setup.uri)}</div><div><p class="dim small">Scan this with your authenticator app, or enter the key by hand, then type the 6-digit code it shows.</p><input readonly class="mono" value="${esc(setup.secret)}"><form class="inline-form" id="tfa-confirm"><input name="code" autocomplete="one-time-code" inputmode="numeric" placeholder="123456" required><button class="primary">Turn on</button></form></div></div>` : ''}
		<h3>Passkeys</h3>
		${keys || '<p class="dim small">No passkeys yet.</p>'}
		<div class="row-item"><span class="dim">${secure ? 'A passkey on this device, a phone or a security key.' : 'Adding passkeys needs kanopy on https.'}</span><span class="spacer"></span><button type="button" class="link-btn" data-tfa="key-add"${secure ? '' : ' disabled'}>Add passkey</button></div>
		${st.totp || st.passkeys.length ? `<h3>Recovery codes</h3><div class="row-item"><span class="dim">${st.recovery_left} unused. Each one signs you in once if you lose your device.</span><span class="spacer"></span><button type="button" class="link-btn" data-tfa="recovery">New codes</button></div>` : ''}
		<div id="tfa-codes" class="secret" hidden></div>`;
	if (st.recovery) tfaCodes(st.recovery);
	$('#tfa-confirm')?.addEventListener('submit', (e) => {
		e.preventDefault();
		guard(async () => { const next = await api('POST', '/api/me/2fa/totp/confirm', { code: e.target.elements.code.value }); tfaRender(next); toast('Authenticator app on'); });
	});
}

function tfaCodes(codes) {
	const box = $('#tfa-codes');
	box.innerHTML = `<p>Save these recovery codes somewhere safe; they are not shown again.</p><textarea readonly class="mono" rows="5">${codes.join('\n')}</textarea><button type="button" class="link-btn" data-close>Hide</button>`;
	box.hidden = false;
	box.querySelector('textarea').onclick = (e) => e.target.select();
	box.querySelector('[data-close]').onclick = () => { box.hidden = true; box.innerHTML = ''; };
}

function qrSvg(text) {
	const qr = qrcode(0, 'M');
	qr.addData(text);
	qr.make();
	return qr.createSvgTag({ cellSize: 4, margin: 2, scalable: true });
}

function loadScript(src) {
	return new Promise((resolve, reject) => {
		if (document.querySelector(`script[src="${src}"]`)) return resolve();
		const el = document.createElement('script');
		el.src = src;
		el.onload = resolve;
		el.onerror = () => reject(new Error(`could not load ${src}`));
		document.head.append(el);
	});
}

async function tfaAction(btn) {
	const act = btn.dataset.tfa;
	const pw  = () => KB.me.password_set ? ask({ title: 'Confirm your password', value: '', ok: 'Continue', secret: true }) : Promise.resolve(''); // null when cancelled
	if (act === 'totp-on') {
		const password = await pw();
		if (password === null) return;
		const setup = await api('POST', '/api/me/2fa/totp', { password });
		await loadScript('/vendor/qrcode.js'); // only needed here, so it is not on every page load
		tfaRender(await api('GET', '/api/me/2fa'), setup);
		$('#tfa-confirm').elements.code.focus();
	} else if (act === 'totp-off') {
		const password = await pw();
		if (password !== null) { tfaRender(await api('DELETE', '/api/me/2fa/totp', { password })); toast('Authenticator app off'); }
	} else if (act === 'recovery') {
		const password = await pw();
		if (password !== null) tfaRender(await api('POST', '/api/me/2fa/recovery', { password }));
	} else if (act === 'key-remove') {
		const password = await pw();
		if (password !== null) { tfaRender(await api('DELETE', `/api/me/2fa/passkeys/${btn.dataset.id}`, { password })); toast('Passkey removed'); }
	} else if (act === 'key-add') {
		const name = await ask({ title: 'Name this passkey', value: '', ok: 'Next', text: 'Like laptop or phone, so you can tell them apart.' });
		if (name === null) return;
		const password = await pw();
		if (password === null) return;
		const opts = await api('POST', '/api/me/2fa/passkeys/options', { password });
		const cred = await navigator.credentials.create({ publicKey: PublicKeyCredential.parseCreationOptionsFromJSON(opts) });
		tfaRender(await api('POST', '/api/me/2fa/passkeys', { name, credential: cred.toJSON() }));
		toast('Passkey added');
	}
}

async function inboxLoad() {
	inboxRender(await api('GET', '/api/notifications'));
}

function inboxRender(data) {
	KB.me.unread = data.unread;
	meRender();
	const icon = { mention: '@', assign: '→', activity: '•' };
	$('#inbox').innerHTML = `<div class="inbox-wrap">
		<header class="inbox-head"><h2>Inbox</h2><span class="dim">${data.unread} unread</span><span class="spacer"></span>${data.unread ? '<button id="inbox-read">Mark all read</button>' : ''}</header>
		${data.notifications.map((n) => `<a class="note${n.read ? '' : ' unread'}" data-id="${n.id}" href="${n.task_id ? `#/task/${n.task_id}${n.comment_id ? `/c/${n.comment_id}` : ''}` : '#/inbox'}">
			<span class="note-kind k-${n.kind}">${icon[n.kind] || '•'}</span>
			<span class="note-body"><span class="note-text">${esc(n.text)}</span>${n.title ? `<span class="dim note-title">${esc(n.title)}</span>` : ''}</span>
			<span class="dim note-time">${new Date(n.created).toLocaleString()}</span>
		</a>`).join('') || '<p class="dim">Nothing yet. Mentions, assignments and activity on your tasks show up here.</p>'}
	</div>`;
}

function meRender() {
	const badge = $('#nav-inbox .badge');
	badge.hidden = !KB.me?.unread;
	badge.textContent = KB.me?.unread > 99 ? '99+' : KB.me?.unread || '';
	document.body.classList.toggle('is-admin', !!KB.me?.is_admin);
	$('#user-list').innerHTML = (KB.users || []).map((u) => `<option value="${esc(u.username)}">`).join('');
}

function mentionCheck(ta) {
	const box = ta.closest('.md-editor');
	let pop   = box.querySelector('.mention-pop');
	const m   = ta.value.slice(0, ta.selectionStart).match(/(?:^|[^\w@])@([a-z0-9_-]{0,32})$/i);
	const hit = m ? (KB.users || []).filter((u) => u.username.startsWith(m[1].toLowerCase())).slice(0, 6) : [];
	if (!hit.length) return pop && (pop.hidden = true);
	if (!pop) {
		pop = document.createElement('div');
		pop.className = 'mention-pop';
		box.append(pop);
	}
	pop.dataset.start = ta.selectionStart - m[1].length;
	pop.innerHTML = hit.map((u, i) => `<button type="button" class="mention${i ? '' : ' active'}" data-user="${esc(u.username)}">${avatar(u.username)}${esc(u.username)}</button>`).join('');
	pop.hidden = false;
}

function mentionPick(ta, name) {
	const pop = ta.closest('.md-editor').querySelector('.mention-pop');
	mdInsert(ta, +pop.dataset.start, ta.selectionStart, name + ' ');
	pop.hidden = true;
}

function secretShow(box, text, secret, extra) {
	box.innerHTML = `<p>${esc(text)}</p><input readonly value="${esc(secret)}">${extra ? `<p class="dim small">Claude Code:</p><input readonly value="${esc(extra)}">` : ''}<button type="button" class="link-btn" data-close>Hide</button>`;
	box.hidden = false;
	box.querySelectorAll('input').forEach((i) => i.onclick = () => i.select());
	box.querySelector('input').select();
	box.querySelector('[data-close]').onclick = () => { box.hidden = true; box.innerHTML = ''; };
}

async function shareAdd() {
	const who = $('#access-who').value.trim();
	if (!who) return;
	const body = who.startsWith('team:') ? { team: who.slice(5) } : { username: who.replace(/^@/, '') };
	await guard(async () => { shareRender((await api('POST', `/api/projects/${KB.project}/shares`, { ...body, role: $('#access-role').value })).shares); $('#access-who').value = ''; toast(`Shared with ${who.replace(/^@/, '')}`); });
}

async function shareOpen() {
	const p = project(KB.project);
	$('#access-title').textContent = p.path;
	const [shares, teams] = await Promise.all([api('GET', `/api/projects/${p.id}/shares`), api('GET', '/api/teams')]);
	$('#access-targets').innerHTML = KB.users.filter((u) => u.id !== KB.me.id).map((u) => `<option value="${esc(u.username)}">`).join('') + teams.teams.map((t) => `<option value="team:${esc(t.name)}">`).join('');
	$('#access-filter').value = '';
	shareRender(shares.shares);
	$('#access-dlg').showModal();
}

function shareRender(shares) { // ids and classes avoid the word "share", which ad blockers hide as social buttons
	if (shares) KB.access = shares;
	const filter = $('#access-filter');
	filter.hidden = KB.access.length <= 10;
	const q     = filter.hidden ? '' : filter.value.trim().toLowerCase();
	const roles = ['viewer', 'editor', 'manager'];
	const rows  = [...KB.access.filter((s) => !s.inherited && s.role !== 'owner').reverse(), ...KB.access.filter((s) => s.inherited || s.role === 'owner')].filter((s) => s.name.toLowerCase().includes(q)); // newest shares first, then the owner and shares from parent projects
	$('#access-list').innerHTML = rows.slice(0, 10).map((s) => `<div class="access-row${s.inherited ? ' inherited' : ''}">
		${s.kind === 'team' ? '<i class="av team">T</i>' : avatar(s.name)}
		<span class="access-name">${esc(s.name)}${s.kind === 'team' ? ' <small class="dim">team</small>' : ''}${s.inherited ? ` <small class="dim">via ${esc(s.project)}</small>` : ''}</span>
		${s.role === 'owner' ? '<span class="dim">owner</span>' : s.inherited ? `<span class="dim">${s.role}</span>` : `<select data-access-role data-kind="${s.kind}" data-name="${esc(s.name)}">${roles.map((r) => `<option${r === s.role ? ' selected' : ''}>${r}</option>`).join('')}</select><button type="button" class="icon small" data-access-del="${s.id}" title="Remove access" aria-label="Remove access">${SVG.x}</button>`}
	</div>`).join('') + (rows.length > 10 ? `<p class="dim small">and ${rows.length - 10} more; filter to find them</p>` : '') || `<p class="dim">${q ? 'No one matches.' : 'Only you (and admins) can see this project.'}</p>`;
}

function teamsRender() {
	$('#teams').innerHTML = KB.teams.map((t) => `<div class="team" data-id="${t.id}">
		<div class="team-head"><b>${esc(t.name)}</b><span class="dim">${t.members.length} member${t.members.length === 1 ? '' : 's'}</span><span class="team-acts">
			${t.owner ? `<button type="button" class="icon small" data-team="add" title="Add a member" aria-label="Add a member">${SVG.plus}</button><button type="button" class="icon small${t.webhook_error ? ' failing' : t.webhook ? ' on' : ''}" data-team="hook" title="${t.webhook_error ? `Webhook: last send failed: ${esc(t.webhook_error)}` : t.webhook ? `Webhook: posts to ${esc(webhookHost(t.webhook))}` : 'Set up a webhook'}" aria-label="Webhook">${SVG.hook}</button>` : ''}
			${t.members.some((m) => m.id === KB.me.id) ? `<button type="button" class="icon small" data-team="leave" title="Leave team" aria-label="Leave team">${SVG.leave}</button>` : ''}
			${t.owner ? `<button type="button" class="icon small danger" data-team="delete" title="Delete team" aria-label="Delete team">${SVG.trash}</button>` : ''}
		</span></div>
		<div class="team-members">${t.members.map((m) => `<span class="person">${avatar(m.username)}${esc(m.username)}${m.owner ? ' <small>owner</small>' : ''}${t.owner && m.id !== KB.me.id ? `<button type="button" class="link-btn" data-team="${m.owner ? 'demote' : 'promote'}" data-user="${m.id}">${m.owner ? 'make member' : 'make owner'}</button><button type="button" data-team="remove" data-user="${m.id}" aria-label="Remove">${SVG.x}</button>` : ''}</span>`).join('')}</div>
		${t.owner && t.webhook_error ? `<small class="team-hook-error">Webhook send failed ${ago(t.webhook_failed)}: ${esc(t.webhook_error)}</small>` : ''}
	</div>`).join('') || '<p class="dim">You are not in any team yet.</p>';
}

function hookAsk(team) { // the team webhook dialog: resolves to { url, format }, url '' to delete it, or null when cancelled
	return new Promise((resolve) => {
		const dlg = $('#hook-dlg'), f = $('#hook-form'), result = $('#hook-result');
		$('#hook-title').textContent = `Webhook for ${team.name}`;
		f.elements.url.value    = team.webhook;
		f.elements.format.value = team.webhook_format || '';
		$('#hook-delete').hidden = $('#hook-test').hidden = !team.webhook;
		result.hidden = true;
		const done = (value) => { f.onsubmit = $('#hook-delete').onclick = $('#hook-cancel').onclick = $('#hook-test').onclick = null; dlg.close(); resolve(value); };
		f.onsubmit = (e) => { e.preventDefault(); done({ url: f.elements.url.value.trim(), format: f.elements.format.value }); };
		$('#hook-delete').onclick = () => done({ url: '', format: '' });
		$('#hook-test').onclick = async () => { // tests the saved webhook, so save a changed one first
			const changed = f.elements.url.value.trim() !== team.webhook || f.elements.format.value !== (team.webhook_format || '');
			result.hidden = false;
			result.classList.remove('bad');
			result.textContent = changed ? 'Save first, then send a test.' : 'Sending...';
			if (changed) return;
			try { await api('POST', `/api/teams/${team.id}/webhook/test`); result.textContent = 'Test message sent.'; }
			catch (err) { result.classList.add('bad'); result.textContent = err.message; }
		};
		$('#hook-cancel').onclick = () => done(null);
		dlg.onclose = () => { if (f.onsubmit) done(null); };
		dlg.showModal();
		f.elements.url.focus();
	});
}

function commentWho(author) { // agents comment as "claude (acidvegas)": the person and their avatar lead, the agent follows
	const [, agent, name] = author.match(/^(.+) \((.+)\)$/) || [, '', author || 'unknown'];
	return `${avatar(name)}<b>${esc(name)}</b>${agent ? ` <span class="dim">via 🤖 ${esc(agent)}</span>` : ''}`;
}

function when(iso) { // relative time with the exact one on hover
	return `<span title="${new Date(iso).toLocaleString()}">${ago(iso)}</span>`;
}

function ago(when) { // "3 hours ago", "yesterday", "in 2 days"
	const secs = (new Date(when) - Date.now()) / 1000;
	const fmt  = new Intl.RelativeTimeFormat(undefined, { numeric: 'auto' });
	for (const [unit, size] of [['year', 31536000], ['month', 2592000], ['week', 604800], ['day', 86400], ['hour', 3600], ['minute', 60]])
		if (Math.abs(secs) >= size) return fmt.format(Math.round(secs / size), unit);
	return 'just now';
}

async function exportStats() {
	const s    = await api('GET', '/api/export/stats');
	const n    = (v) => v.toLocaleString();
	const tile = (num, label, sub = '') => `<div class="stat"><b>${num}</b><span>${label}${sub ? ` <small>· ${sub}</small>` : ''}</span></div>`;
	$('#export-stats').innerHTML = tile(n(s.projects), 'projects') + tile(n(s.tasks), 'tasks', `${n(s.done)} done`) + tile(n(s.comments), 'comments') + tile(n(s.events), 'history entries') + tile(n(s.attachments), 'attachments') + tile(bytes(s.bytes), 'export file');
}

function bytes(size) {
	return size < 1024 ? `${size} B` : size < 1048576 ? `${Math.round(size / 1024)} KB` : size < 1073741824 ? `${Math.round(size / 1048576)} MB` : `${(size / 1073741824).toFixed(1)} GB`; // a decimal only from a gigabyte up
}

function webhookHost(url) {
	try { return new URL(url).host; } catch { return url; }
}

function tokProjects() {
	$('.tok-list').innerHTML = KB.projects.filter((p) => p.role).map((p) => `<label><input type="checkbox" value="${p.id}">${esc(p.path)}</label>`).join('') || '<p class="dim">No projects yet.</p>';
	$('.tok-proj summary').textContent = 'All projects';
}

function tokensRender(tokens) {
	const ROLE = { viewer: 'read-only', editor: 'editor', manager: 'manager' };
	$('#tokens').innerHTML = tokens.length ? '<div class="tok-row tok-labels"><span>Token</span><span>Created</span><span>Last used</span><span>Expires</span><span></span></div>' + tokens.map((t) => `<div class="tok-row"><span class="tok-name"><b>${esc(t.name)}</b>${ROLE[t.role] ? `<small class="pill">${ROLE[t.role]}</small>` : ''}${t.projects.length ? `<small class="pill off" title="${esc(t.projects.join(', '))}">${t.projects.length === 1 ? esc(t.projects[0]) : `${t.projects.length} projects`}</small>` : ''}</span><span class="dim" title="${new Date(t.created).toLocaleString()}">${ago(t.created)}</span><span class="dim"${t.used ? ` title="${new Date(t.used).toLocaleString()}"` : ''}>${t.used ? ago(t.used) : 'never'}</span><span class="${t.expires && t.expires < new Date().toISOString() ? 'expired' : 'dim'}"${t.expires ? ` title="${new Date(t.expires).toLocaleString()}"` : ''}>${!t.expires ? 'never' : t.expires < new Date().toISOString() ? 'expired' : ago(t.expires)}</span><button type="button" class="link-btn danger" data-token="${t.id}">Revoke</button></div>`).join('') : '<p class="dim">No tokens yet.</p>';
}

async function trashLoad() {
	const data = await api('GET', '/api/trash');
	$('#trash-days').textContent = data.days;
	$('#trash').innerHTML = data.trash.length ? '<div class="trash-row tok-labels"><span>Task</span><span>Project</span><span>Deleted by</span><span>Deleted</span><span></span></div>' + data.trash.map((t) => `<div class="trash-row"><b>#${t.task_id} ${esc(t.title)}</b><span class="dim">${esc(t.project)}</span><span class="dim">${esc(t.deleted_by)}</span><span class="dim" title="${new Date(t.deleted).toLocaleString()}">${ago(t.deleted)}</span><button type="button" class="link-btn" data-trash="${t.id}">Restore</button></div>`).join('') : '<p class="dim">Trash is empty.</p>';
}

async function usersLoad() {
	const [users, invites] = await Promise.all([api('GET', '/api/users'), api('GET', '/api/invites')]);
	const now = new Date().toISOString();
	KB.users = users.users;
	$('#users-count').textContent = `(${KB.users.length})`;
	usersFilter();
	$('#invites').innerHTML = invites.invites.map((i) => `<div class="row-item"><span title="${new Date(i.created).toLocaleString()}">Created ${ago(i.created)}</span><span class="dim">${i.used ? `used by ${esc(i.used_by || 'a deleted user')}` : i.expires < now ? 'expired' : `pending, expires ${ago(i.expires)}`}</span><span class="spacer"></span>${!i.used && i.expires >= now ? `<button type="button" class="link-btn danger" data-invite="${i.id}">Revoke</button>` : ''}</div>`).join('') || '<p class="dim">No invites yet.</p>';
}


/* ---------- markdown editor ---------- */

const MD_TOOLS = [
	['bold', 'Bold (Ctrl+B)', '<b>B</b>'],
	['italic', 'Italic (Ctrl+I)', '<i>I</i>'],
	['heading', 'Heading', '<b>H</b>'],
	['code', 'Code', '<svg viewBox="0 0 24 24"><path d="m8 7-5 5 5 5M16 7l5 5-5 5"/></svg>'],
	['link', 'Link (Ctrl+K)', '<svg viewBox="0 0 24 24"><path d="M10 14a4 4 0 0 0 5.7 0l3-3a4 4 0 0 0-5.7-5.7l-1 1M14 10a4 4 0 0 0-5.7 0l-3 3a4 4 0 0 0 5.7 5.7l1-1"/></svg>'],
	['ul', 'Bullet list', '<svg viewBox="0 0 24 24"><path d="M9 6h12M9 12h12M9 18h12"/><circle cx="4" cy="6" r="1"/><circle cx="4" cy="12" r="1"/><circle cx="4" cy="18" r="1"/></svg>'],
	['check', 'Checklist', '<svg viewBox="0 0 24 24"><rect x="3" y="4" width="6" height="6" rx="1"/><path d="m3.5 17 2 2 3.5-4M13 7h8M13 17h8"/></svg>'],
	['quote', 'Quote', '<svg viewBox="0 0 24 24"><path d="M5 6v12M10 8h10M10 12h10M10 16h7"/></svg>'],
	['task', 'Link a task (#123)', '<b>#</b>']
];

function mdEditor(cls, value, placeholder, rows) {
	return `<div class="md-editor">
		<div class="md-bar"><button type="button" class="md-tab on" data-md="write">Write</button><button type="button" class="md-tab" data-md="preview">Preview</button><span class="md-sep"></span>${MD_TOOLS.map(([k, title, icon]) => `<button type="button" class="md-tool" data-md="${k}" title="${title}" aria-label="${title}">${icon}</button>`).join('')}</div>
		<textarea class="md-input ${cls}" rows="${rows}" spellcheck="false" placeholder="${esc(placeholder)}">${esc(value)}</textarea>
		<div class="md-preview markdown" hidden></div>
	</div>`;
}

function grow(ta) { // the comment box grows with its text, up to its CSS max-height, then scrolls
	const kept = [];
	for (let e = ta.parentElement; e; e = e.parentElement) if (e.scrollTop) kept.push([e, e.scrollTop]); // measuring collapses the box for a moment, and Firefox would scroll its panel up to fit
	ta.style.height = 'auto';
	ta.style.height = `${ta.scrollHeight}px`;
	for (const [e, top] of kept) e.scrollTop = top;
}

function mdInsert(ta, start, end, text, selStart, selEnd) {
	ta.focus();
	ta.setSelectionRange(start, end);
	if (!document.execCommand('insertText', false, text)) ta.setRangeText(text, start, end, 'end');
	ta.setSelectionRange(selStart ?? start + text.length, selEnd ?? start + text.length);
}

function mdKey(e) {
	const ta  = e.target;
	const pop = ta.closest('.md-editor')?.querySelector('.mention-pop:not([hidden])');
	if (pop && ['ArrowDown', 'ArrowUp', 'Enter', 'Tab', 'Escape'].includes(e.key)) {
		e.preventDefault();
		e.stopPropagation();
		const items = [...pop.querySelectorAll('.mention')];
		const at    = items.findIndex((x) => x.classList.contains('active'));
		if (e.key === 'Escape') return pop.hidden = true;
		if (e.key === 'Enter' || e.key === 'Tab') return mentionPick(ta, items[Math.max(at, 0)].dataset.user);
		const next = (at + (e.key === 'ArrowDown' ? 1 : -1) + items.length) % items.length;
		return items.forEach((x, i) => x.classList.toggle('active', i === next));
	}
	if ((e.ctrlKey || e.metaKey) && !e.shiftKey && !e.altKey && ['b', 'i', 'k'].includes(e.key.toLowerCase())) {
		e.preventDefault();
		return mdTool(ta, { b: 'bold', i: 'italic', k: 'link' }[e.key.toLowerCase()]);
	}
	if (e.key !== 'Enter' || e.shiftKey || e.ctrlKey || e.metaKey || e.altKey || ta.selectionStart !== ta.selectionEnd) return;
	const s     = ta.selectionStart;
	const begin = ta.value.lastIndexOf('\n', s - 1) + 1;
	const line  = ta.value.slice(begin, s);
	const m     = line.match(/^(\s*)([-*] \[[ xX]\] |[-*] |(\d+)\. |> )/);
	if (!m) return;
	e.preventDefault();
	if (line.length === m[0].length) return mdInsert(ta, begin, s, '');
	mdInsert(ta, s, s, '\n' + m[1] + (m[3] ? `${+m[3] + 1}. ` : m[2].replace(/\[[xX]\]/, '[ ]')));
}

async function mdTool(ta, kind) {
	const s = ta.selectionStart, e = ta.selectionEnd, v = ta.value, sel = v.slice(s, e);
	const wrap = (a, b, ph) => { const body = sel || ph; mdInsert(ta, s, e, a + body + b, s + a.length, s + a.length + body.length); };
	if (kind === 'bold') return wrap('**', '**', 'bold');
	if (kind === 'italic') return wrap('_', '_', 'italic');
	if (kind === 'code') return sel.includes('\n') ? wrap('```\n', '\n```', 'code') : wrap('`', '`', 'code');
	if (kind === 'link') { const text = sel || 'text'; const at = s + text.length + 3; return mdInsert(ta, s, e, `[${text}](url)`, at, at + 3); }
	if (kind === 'task') {
		const id = await ask({ title: 'Link a task', text: 'Task number', value: '', ok: 'Insert' });
		const n  = parseInt((id || '').replace('#', ''), 10);
		return n ? mdInsert(ta, s, e, `#${n}`) : ta.focus();
	}
	const prefix = { heading: '## ', ul: '- ', check: '- [ ] ', quote: '> ' }[kind];
	const begin  = v.lastIndexOf('\n', s - 1) + 1;
	const lines  = v.slice(begin, e).split('\n');
	const on     = lines.every((l) => l.startsWith(prefix));
	const out    = lines.map((l) => on ? l.slice(prefix.length) : prefix + l).join('\n');
	mdInsert(ta, begin, e, out, begin, begin + out.length);
}

function mdTab(btn) {
	const box     = btn.closest('.md-editor');
	const ta      = box.querySelector('.md-input');
	const preview = box.querySelector('.md-preview');
	const show    = btn.dataset.md === 'preview';
	box.querySelectorAll('.md-tab').forEach((b) => b.classList.toggle('on', b === btn));
	box.querySelectorAll('.md-tool').forEach((b) => b.disabled = show);
	if (show) {
		preview.style.minHeight = ta.offsetHeight + 'px';
		preview.innerHTML = ta.value.trim() ? mdHtml(ta.value) : '<p class="dim">Nothing to preview</p>';
	}
	ta.hidden = show;
	preview.hidden = !show;
	if (!show) ta.focus();
}


/* ---------- drawer ---------- */

function kbEvent(e, task = '') {
	const v = (x) => `<b>${esc(x)}</b>`;
	const who = e.agent ? `${v(e.agent)} <span class="dim">(${esc(e.actor)})</span>` : v(e.actor);
	const link = (x) => { const [k, id] = x.split(':'); return `${KINDS[k] || esc(k)} <a href="${taskHref(+id)}">#${+id}</a>`; };
	const what = {
		created    : () => 'created the task',
		title      : () => `renamed it to ${v(e.new)}`,
		description: () => 'edited the description' + (e.old != null && !task && KB.task?.role >= 2 ? ` <button type="button" class="link-btn" data-act="restore-desc" data-event="${e.id}" title="${esc(e.old.slice(0, 300))}">restore the text before this</button>` : ''),
		status     : () => `moved it from ${v(STATUS[e.old] || e.old)} to ${v(STATUS[e.new] || e.new)}`,
		priority   : () => `set priority to ${v(PRIO[+e.new] ?? e.new)}`,
		due        : () => e.new ? `set the due date to ${v(e.new)}` : 'cleared the due date',
		remind_at  : () => e.new ? `set a reminder for ${v(new Date(e.new).toLocaleString())}` : 'cleared the reminder',
		repeat     : () => e.new ? `set it to repeat ${v(e.new)}` : 'stopped it repeating',
		next       : () => `finished it; the next one is <a href="${taskHref(+e.new)}">#${+e.new}</a>`,
		project    : () => `moved it from ${v(e.old)} to ${v(e.new)}`,
		label      : () => e.new ? `added label ${v(e.new)}` : `removed label ${v(e.old)}`,
		assignee   : () => e.new ? `assigned ${v(e.new)}` : `unassigned ${v(e.old)}`,
		link       : () => e.new ? `added link: ${link(e.new)}` : `removed link: ${link(e.old)}`,
		attachment : () => e.new ? `attached ${v(e.new)}` : `removed attachment ${v(e.old)}`,
		comment    : () => 'commented',
		restored   : () => 'restored it from the trash'
	}[e.field];
	return `<li><span>${task}${who} ${what ? what() : esc(e.field)}</span><span class="dim at" title="${new Date(e.at).toLocaleString()}">${ago(e.at)}</span></li>`;
}

function kbDrawer() {
	kbTitle();
	const t     = KB.task;
	const old   = pane();
	const same  = old.dataset.task === String(t.id);
	if (!same) KB.commentsShown = 30; // each task opens on its newest comments
	const draft = same ? old.querySelector('.comment-input')?.value : '';
	const edit  = same ? old.querySelector('.desc-input')?.value : undefined;
	const typed = same && old.contains(document.activeElement) && document.activeElement.matches('input[type=text], input:not([type]), input[type=search], textarea:not(.desc-input, .comment-input)') ? document.activeElement : null; // a field mid-typing survives the redraw
	const keep  = typed && { sel: typed.dataset.field ? `[data-field="${typed.dataset.field}"]` : '.' + typed.classList[0], value: typed.value, from: typed.selectionStart, to: typed.selectionEnd };
	const page  = KB.view === 'task';
	const opts  = (items, value) => items.map(([v, label]) => `<option value="${esc(v)}"${String(v) === String(value) ? ' selected' : ''}>${esc(label)}</option>`).join('');
	const title = `<textarea class="title" rows="1" data-field="title" spellcheck="false">${esc(t.title)}</textarea>`;
	const fields = `<div class="fields">
				<label>Project<select data-field="project_id">${opts(KB.projects.filter((p) => !p.archived || p.id === t.project_id).map((p) => [p.id, p.path]), t.project_id)}</select></label>
				<label>Status<select data-field="status">${opts(Object.entries(STATUS), t.status)}</select></label>
				<label>Priority<select data-field="priority">${opts(PRIO.map((p, i) => [i, i ? `${i} · ${p}` : p]), t.priority)}</select></label>
				<label>Due<input type="date" data-field="due" value="${esc((t.due || '').slice(0, 10))}"></label>
				<label>Reminder<input type="datetime-local" data-field="remind_at" value="${esc((t.remind_at || '').slice(0, 16))}"></label>
				<label title="daily, weekly, monthly, yearly, every 3 days, weekdays, mon wed fri; marking it done makes the next one">Repeat<input data-field="repeat" list="repeat-list" placeholder="never" value="${esc(t.repeat || '')}" spellcheck="false"><datalist id="repeat-list">${['daily', 'weekdays', 'weekly', 'every 2 weeks', 'monthly', 'yearly'].map((r) => `<option value="${r}">`).join('')}</datalist></label>
			</div>`;
	const labels = `<section>
				<h4>Labels</h4>
				<div class="chips">
					${t.labels.map((l) => chip(l, `<button data-act="unlabel" data-label="${esc(l)}" aria-label="Remove ${esc(l)}">${SVG.x}</button>`)).join('')}
					<input class="label-input" list="kb-label-list" placeholder="add  ns:value" spellcheck="false">
					<datalist id="kb-label-list">${KB.labels.filter((l) => !t.labels.includes(l.name)).map((l) => `<option value="${esc(l.name)}">`).join('')}</datalist>
				</div>
			</section>`;
	const people = `<section>
				<h4>Assignees</h4>
				<div class="chips">
					${t.assignees.map((a) => `<span class="person">${avatar(a)}${esc(a)}<button data-act="unassign" data-user="${esc(a)}" aria-label="Unassign ${esc(a)}">${SVG.x}</button></span>`).join('')}
					<input class="assign-input" list="user-list" placeholder="add  @user" spellcheck="false">
				</div>
			</section>`;
	const desc = `<section>
				<h4>Description <button class="icon small" data-act="edit-desc" title="Edit description" aria-label="Edit description">${SVG.edit}</button></h4>
				<div class="markdown desc">${t.description.trim() ? mdHtml(t.description) : '<p class="dim">No description</p>'}</div>
			</section>`;
	const files = `<section>
				<h4>Attachments <button class="icon small" data-act="attach" title="Attach files (or drop them here)" aria-label="Attach files">${SVG.plus}</button></h4>
				<input type="file" class="file-input" multiple hidden>
				<ul class="files">${t.attachments.map((a) => `<li data-id="${a.id}" data-name="${esc(a.name)}" data-mime="${esc(a.mime)}">${a.mime.startsWith('image/') ? '<img class="thumb" alt="">' : `<span class="ficon">${SVG.clip}</span>`}<button class="fname link-btn" data-act="open-file" title="Open">${esc(a.name)}</button><span class="dim fsize">${size(a.size)}</span><button class="icon small" data-act="save-file" title="Download" aria-label="Download">${SVG.down}</button><button class="icon small" data-act="del-file" title="Delete" aria-label="Delete">${SVG.x}</button></li>`).join('') || '<li class="dim empty">Drop files here or click +</li>'}</ul>
			</section>`;
	const links = `<section>
				<h4>Links</h4>
				<ul class="links">${t.links.map((l) => `<li class="${l.status === 'done' ? 'done' : ''}"><span class="kind">${KINDS[l.kind] || l.kind}</span><a href="${taskHref(l.id)}">#${l.id} ${esc(l.title)}</a><button class="icon small" data-act="unlink" data-kind="${l.kind}" data-other="${l.id}" aria-label="Remove link">${SVG.x}</button></li>`).join('')}</ul>
				<div class="row"><select class="link-kind">${opts(Object.entries(KINDS), 'related')}</select><div class="link-pick"><input class="link-other" placeholder="#id or title" autocomplete="off" spellcheck="false"><div class="link-sugg" hidden></div></div><button class="icon" data-act="link" title="Add link" aria-label="Add link">${SVG.plus}</button></div>
			</section>`;
	const comments = `<section>
				<h4>Comments</h4>
				${t.comments.length > KB.commentsShown ? `<button class="more link-btn" data-act="earlier-comments">Show ${Math.min(30, t.comments.length - KB.commentsShown)} earlier comment${t.comments.length - KB.commentsShown === 1 ? '' : 's'} (${t.comments.length - KB.commentsShown} hidden)</button>` : ''}
				<div class="comments">${t.comments.slice(-KB.commentsShown).map((c) => `<div class="comment" data-cid="${c.id}"><div class="who">${commentWho(c.author)} <a class="dim permalink" href="#/task/${t.id}/c/${c.id}" title="${new Date(c.created).toLocaleString()} (link to this comment)">${ago(c.created)}</a><button class="icon small copy-link" data-copy="${location.origin}${location.pathname}#/task/${t.id}/c/${c.id}" data-copy-label="link to comment" title="Copy link to this comment" aria-label="Copy link to this comment">${SVG.link}</button>${t.role >= 2 ? `<button class="icon small reply" data-act="reply" data-cid="${c.id}" title="Reply" aria-label="Reply">${SVG.reply}</button>` : ''}</div><div class="markdown">${mdHtml(c.body)}</div></div>`).join('')}</div>
				${mdEditor('comment-input', '', 'Add a comment  (markdown, Ctrl+Enter to send)', 3)}
				<div class="row end"><button class="primary" data-act="comment">Comment</button></div>
			</section>`;
	const history = t.history.length ? `<section>
				<details class="history"${same && old.querySelector('.history')?.open ? ' open' : ''}>
					<summary><h4>${SVG.chev}History <span class="dim">${t.history.length}</span></h4></summary>
					<ul class="events">${t.history.map((e) => kbEvent(e)).join('')}</ul>
				</details>
			</section>` : '';
	const maker  = t.created_by && t.created_by !== 'system' ? ` by <span class="maker">${avatar(t.created_by)}<b>${esc(t.created_by)}</b>${t.created_agent ? ` via 🤖 ${esc(t.created_agent)}` : ''}</span>` : '';
	const stamps = `<p class="stamps dim">Created ${when(t.created)}${maker} · updated ${when(t.updated)}${t.done_at ? ` · done ${when(t.done_at)}` : ''}${t.archived ? ' · archived' : ''}</p>`;
	const el = pane();
	if (page) {
		const column = KB.tasks.filter((x) => x.status === t.status);
		if (t.status === 'done') column.sort((a, b) => (b.done_at || '').localeCompare(a.done_at || ''));
		const at   = column.findIndex((x) => x.id === t.id);
		const step = (d, icon, label) => { const x = at < 0 ? null : column[at + d]; return x ? `<a class="icon btn" href="#/task/${x.id}" title="${label}: #${x.id} ${esc(x.title)}" aria-label="${label}">${icon}</a>` : `<span class="icon btn off">${icon}</span>`; };
		const c    = tint(t.project_id);
		el.innerHTML = `<div class="tp">
			<header class="tp-head">
				<a class="icon btn" href="${kbBase()}" title="Back to the board (Esc)" aria-label="Back to the board">${SVG.back}</a>
				<span class="id">#${t.id}</span>
				<a class="proj" href="#/board/${t.project_id}">${c ? `<i class="dot" style="--c:${c}"></i>` : ''}${esc(t.project)}</a>
				<span class="st st-${t.status}">${STATUS[t.status]}</span>
				<span class="spacer"></span>
				${at >= 0 ? `<span class="dim pos">${at + 1} / ${column.length} in ${STATUS[t.status]}</span>` : ''}
				${step(-1, SVG.prev, 'Previous')}${step(1, SVG.next, 'Next')}
				<button class="icon" data-act="panel" title="Open in the side panel" aria-label="Open in the side panel">${SVG.panel}</button>
				<button class="icon danger" data-act="delete" title="Delete task" aria-label="Delete task">${SVG.trash}</button>
			</header>
			${title}
			<div class="tp-grid">
				<div class="tp-main">${desc}${files}${comments}${history}</div>
				<aside class="tp-side">${fields}${people}${labels}${links}${stamps}</aside>
			</div>
		</div>`;
	} else {
		el.innerHTML = `
		<header>
			<span class="id">#${t.id}</span>
			<span class="spacer"></span>
			<button class="icon" data-act="expand" title="Open as a full page" aria-label="Open as a full page">${SVG.expand}</button>
			<button class="icon danger" data-act="delete" title="Delete task" aria-label="Delete task">${SVG.trash}</button>
			<button class="icon" data-act="close" title="Close (Esc)" aria-label="Close">${SVG.x}</button>
		</header>
		<div class="body">${title}${fields}${people}${labels}${desc}${files}${links}${comments}${history}${stamps}</div>`;
		el.hidden = false;
		document.querySelectorAll('.card').forEach((card) => card.classList.toggle('active', +card.dataset.id === t.id));
	}
	el.classList.toggle('readonly', t.role < 2);
	if (t.role < 2) {
		el.querySelectorAll('input, select, textarea').forEach((x) => x.disabled = true);
		el.querySelectorAll('[data-act]').forEach((x) => x.hidden = !['close', 'expand', 'panel', 'open-file', 'save-file'].includes(x.dataset.act));
		el.querySelectorAll('.md-editor, .assign-input, .label-input, .row').forEach((x) => x.hidden = true);
	} else {
		el.querySelectorAll('.desc input[type=checkbox]').forEach((box) => box.disabled = false);
	}
	if (KB.thumbsFor !== t.id) thumbsFree();
	KB.thumbsFor = t.id;
	el.querySelectorAll('.files li[data-mime^="image/"]').forEach((li) => {
		if (!KB.thumbs.has(li.dataset.id)) KB.thumbs.set(li.dataset.id, fileBlob(li.dataset.id));
		KB.thumbs.get(li.dataset.id).then((url) => li.querySelector('.thumb').src = url).catch(() => KB.thumbs.delete(li.dataset.id));
	});
	el.dataset.task = t.id;
	el.setAttribute('aria-label', `Task #${t.id}: ${t.title}`);
	if (!same && !el.contains(document.activeElement)) el.focus({ preventScroll: true }); // keyboard focus moves into a newly opened task
	if (draft) { el.querySelector('.comment-input').value = draft; grow(el.querySelector('.comment-input')); }
	if (edit !== undefined && t.role >= 2) { const base = KB.descBase; kbAction('edit-desc'); KB.descBase = base; el.querySelector('.desc-input').value = edit; } // a reopened edit keeps the text it started from, so a conflicting save still warns
	const back = keep && el.querySelector(keep.sel);
	if (back && !back.disabled) { back.value = keep.value; back.focus({ preventScroll: true }); back.setSelectionRange(keep.from, keep.to); }
}

function kbClose() {
	const id = KB.task?.id;
	const back = id && !$('#drawer').hidden && $('#drawer').contains(document.activeElement) ? document.querySelector(`#board .card[data-id="${id}"]`) : null;
	KB.task = null;
	kbTitle();
	$('#drawer').hidden = true;
	thumbsFree();
	delete $('#drawer').dataset.task; // reopening starts fresh
	if (back) { back.tabIndex = -1; back.focus({ preventScroll: true }); } // focus returns to the card it was opened from
	document.querySelectorAll('.card.active').forEach((c) => c.classList.remove('active'));
}

async function kbPatch(fields) {
	const id  = KB.task.id;
	const seq = ++KB.patchSeq;
	Object.assign(KB.task, fields); // the next quick edit builds on this one
	await guard(async () => {
		let saved;
		try {
			saved = await api('PATCH', `/api/tasks/${id}`, fields);
		} catch (err) {
			if (KB.task?.id === id) { KB.task = await api('GET', `/api/tasks/${id}`); kbDrawer(); }
			throw err;
		}
		if (seq === KB.patchSeq && KB.task?.id === id) await kbTaskSaved(saved);
	});
}

async function kbAction(act, el) {
	const t = KB.task;
	if (act === 'close') return location.hash = kbBase();
	if (act === 'expand') return location.hash = `#/task/${t.id}`;
	if (act === 'panel') return location.hash = `#/board/${KB.project ?? 'all'}/${t.id}`;
	if (act === 'unlabel') return kbPatch({ labels: t.labels.filter((l) => l !== el.dataset.label) });
	if (act === 'unassign') return kbPatch({ assignees: t.assignees.filter((a) => a !== el.dataset.user) });
	if (act === 'unlink') return guard(async () => kbTaskSaved(await api('DELETE', `/api/tasks/${t.id}/links?kind=${el.dataset.kind}&other=${el.dataset.other}`)));
	if (act === 'link') {
		const other = parseInt(pane().querySelector('.link-other').value.replace('#', ''), 10);
		if (!other) return toast('Enter a task id', true);
		pane().querySelector('.link-other').value = '';
		return guard(async () => kbTaskSaved(await api('POST', `/api/tasks/${t.id}/links`, { kind: pane().querySelector('.link-kind').value, other })));
	}
	if (act === 'reply') { // quote the comment and @mention its author, who then gets a "replied to you" notification
		const c     = t.comments.find((x) => x.id === Number(el.dataset.cid));
		const input = pane().querySelector('.comment-input');
		if (!c || !input) return;
		const name  = (c.author.match(/^.+ \((.+)\)$/) || [, c.author])[1];
		const text  = c.body.split('\n').filter((l) => !l.startsWith('>')).join(' ').replace(/\s+/g, ' ').trim(); // earlier quotes left out, so replies do not nest
		const quote = `> **@${name}** [wrote](#/task/${t.id}/c/${c.id}):\n> ${text.length > 200 ? text.slice(0, 199) + '…' : text}\n\n`;
		input.value = quote + input.value;
		grow(input);
		input.focus();
		input.setSelectionRange(input.value.length, input.value.length);
		return input.scrollIntoView({ block: 'center' });
	}
	if (act === 'comment') {
		const input = pane().querySelector('.comment-input');
		const body  = input.value;
		if (!body.trim() || KB.commenting) return;
		KB.commenting = true;
		return guard(async () => { await api('POST', `/api/tasks/${t.id}/comments`, { body }).then((saved) => { input.value = ''; grow(input); return kbTaskSaved(saved); }); }).finally(() => { KB.commenting = false; });
	}
	if (act === 'delete') {
		if (!await ask({ title: 'Delete task?', text: `#${t.id} ${t.title}\nIt stays in the trash on the Settings page for 30 days.`, ok: 'Delete', danger: true })) return;
		return guard(async () => {
			await api('DELETE', `/api/tasks/${t.id}`);
			location.hash = kbBase();
			await kbLoad();
			toast(`Deleted #${t.id}`);
		});
	}
	if (act === 'edit-desc') {
		const box = pane().querySelector('.desc');
		if (!box) return pane().querySelector('.desc-input')?.focus(); // already editing
		box.outerHTML = `<div class="desc-edit">${mdEditor('desc-input', t.description, 'Markdown. Steps as "- [ ] ".', 8)}<div class="row end"><button data-act="cancel-desc">Cancel</button><button class="primary" data-act="save-desc">Save</button></div></div>`;
		KB.descBase = t.description;
		const input = pane().querySelector('.desc-input');
		input.style.height = Math.max(160, input.scrollHeight + 4) + 'px';
		return input.focus();
	}
	if (act === 'attach') return pane().querySelector('.file-input').click();
	if (act === 'open-file' || act === 'save-file') {
		const li = el.closest('li');
		return guard(async () => {
			const url = await fileBlob(li.dataset.id);
			setTimeout(() => URL.revokeObjectURL(url), 60_000); // long enough for the tab or download to read it
			if (act === 'open-file' && /^(image\/(png|jpeg|gif|webp|avif)|application\/pdf|text\/plain)$/.test(li.dataset.mime)) return window.open(url, '_blank');
			Object.assign(document.createElement('a'), { href: url, download: li.dataset.name }).click();
		});
	}
	if (act === 'del-file') {
		const li = el.closest('li');
		if (!await ask({ title: `Delete ${li.dataset.name}?`, text: 'This cannot be undone.', ok: 'Delete', danger: true })) return;
		return guard(async () => kbTaskSaved(await api('DELETE', `/api/attachments/${li.dataset.id}`)));
	}
	if (act === 'cancel-desc') return kbDrawer();
	if (act === 'earlier-comments') { KB.commentsShown += 30; return kbDrawer(); }
	if (act === 'restore-desc') { const e = t.history.find((h) => h.id === +el.dataset.event); await kbPatch({ description: e.old, description_was: t.description }); if (KB.task?.description === e.old) toast('Description restored'); return; } // a refused save already showed why
	if (act === 'save-desc') {
		const draft = pane().querySelector('.desc-input').value;
		const save  = async (fields) => { const task = await api('PATCH', `/api/tasks/${t.id}`, fields); pane().querySelector('.desc-edit')?.remove(); await kbTaskSaved(task); }; // the editor goes first, or the redraw would reopen it with the old starting text
		return guard(async () => {
			try {
				await save({ description: draft, description_was: KB.descBase });
			} catch (err) {
				if (err.status !== 409) throw err;
				KB.task = await api('GET', `/api/tasks/${t.id}`);
				kbDrawer(); // shows the newer text
				if (await ask({ title: 'Description changed', text: 'Someone changed this description while you were editing it. Their version is showing now.\nSave yours over it anyway? Theirs stays in the history.', ok: 'Save mine' })) await save({ description: draft });
			}
		});
	}
}


/* ---------- routing ---------- */

function kbLost() {
	toast('That page does not exist', true);
	location.replace('#/board/all');
}

async function kbRoute(hash) {
	const seq = ++KB.routeSeq;
	if ($('#pcard').matches(':popover-open')) $('#pcard').hidePopover(); // a profile card never outlives the page it was opened on
	const [, kind, a, b] = hash.match(/^#\/(board|calendar|labels|search|settings|task|inbox|activity|user)\/?([^/]*)\/?([^/]*)/) || [];
	if (['task', 'activity'].includes(kind) ? !/^\d+$/.test(a) : ['board', 'calendar'].includes(kind) && !(/^(all|\d+)?$/.test(a) && /^\d*$/.test(b))) return kbLost();
	if (kind === 'labels') return location.replace('#/settings/data');
	if (kind === 'user') {
		KB.view = 'user';
		KB.profileName = decodeURIComponent(a);
		kbClose();
		if (KB.project === undefined) KB.project = null;
		await kbLoad();
		guard(() => profilePage(KB.profileName));
		return store('last', hash);
	}
	if (['search', 'settings', 'inbox'].includes(kind)) {
		if (KB.view !== kind) KB.setLoaded = false;
		KB.view = kind;
		if (kind === 'settings') KB.setTab = SET_TABS.includes(a) ? a : 'account';
		kbClose();
		if (KB.project === undefined) KB.project = null;
		await kbLoad();
		if (kind === 'search') { $('#search-q').focus(); guard(searchRun); }
		return store('last', hash);
	}
	if (kind === 'task') {
		const t = await api('GET', `/api/tasks/${parseInt(a, 10)}`);
		if (seq !== KB.routeSeq) return;
		KB.task = t;
		KB.view = 'task';
		if (KB.project === undefined) KB.project = null;
		$('#drawer').hidden = true;
		await kbLoad();
		kbDrawer();
		$('#taskpage').scrollTop = 0;
		const cid = Number((hash.match(/^#\/task\/\d+\/c\/(\d+)/) || [])[1]); // a comment's own link, from a notification, a reply's quote or a shared URL
		const at  = t.comments.findIndex((c) => c.id === cid);
		if (at >= 0) {
			if (t.comments.length - at > KB.commentsShown) { KB.commentsShown = t.comments.length - at; kbDrawer(); }
			const el = $(`#taskpage .comment[data-cid="${cid}"]`);
			el?.scrollIntoView({ block: 'center' });
			el?.classList.add('flash');
			setTimeout(() => el?.classList.remove('flash'), 2000);
		}
		return;
	}
	const pid  = a && a !== 'all' ? parseInt(a, 10) : null;
	const view = kind;
	if (pid !== KB.project || view !== KB.view) {
		KB.view      = view;
		KB.project   = pid;
		KB.doneLimit = 25;
		await kbLoad();
	} else {
		kbBar();
	}
	if (b) {
		const t = await api('GET', `/api/tasks/${b}`);
		if (seq !== KB.routeSeq) return;
		KB.task = t;
		kbDrawer();
	} else {
		kbClose();
	}
	store('last', hash);
}


/* ---------- events ---------- */

function kbBind() {
	$('#kb-filter').addEventListener('input', () => { kbTree(); kbRender(); });
	dndBind();
	$('#search-q').addEventListener('input', () => { clearTimeout(searchTimer); searchTimer = setTimeout(() => guard(searchRun), 200); });
	$('#search-filters').addEventListener('change', () => guard(searchRun));
	$('#search-filters').addEventListener('submit', (e) => e.preventDefault());
	$('#search-filters').addEventListener('reset', () => setTimeout(() => guard(searchRun)));
	$('#settings-form').addEventListener('submit', (e) => { e.preventDefault(); guard(setSave); });
	$('#export-all').onclick = () => { location.href = '/api/export'; };
	$('#me-test').onclick = () => guard(async () => { await api('POST', '/api/me/test'); toast('Test push sent'); });
	$('#kb-desc').addEventListener('click', (e) => {
		const box = $('#kb-desc');
		const act = e.target.closest('[data-desc]')?.dataset.desc;
		const p   = project(KB.project);
		if (!act || !p) return;
		if (act === 'toggle') { if (narrow()) KB.descFull = !KB.descFull; else store('descCollapsed', !store('descCollapsed')); return descRender(p); }
		if (act === 'more') { KB.descFull = true; return descRender(p); }
		if (act === 'edit') return descRender(p, true);
		if (act === 'folder') return guard(async () => {
			const folder = await ask({ title: `Your folder for ${p.path}`, text: 'Where you have it checked out. Only you see it, and your agents\' session briefings match it.', value: p.folder, ok: 'Save' });
			if (folder === null) return;
			await api('PATCH', `/api/projects/${p.id}`, { folder: folder.trim() });
			await kbLoad();
			toast(folder.trim() ? 'Folder saved' : 'Folder cleared');
		});
		if (act === 'cancel') return descRender(p);
		if (act === 'color') return box.querySelectorAll('.swatch').forEach((el) => el.classList.toggle('on', el === e.target.closest('.swatch')));
		if (act === 'save') guard(async () => { await api('PATCH', `/api/projects/${p.id}`, { description: box.querySelector('textarea').value, color: box.querySelector('.swatch.on')?.dataset.color ?? p.color ?? '' }); await kbLoad(); descRender(project(p.id)); toast('Project saved'); }); // kbLoad leaves an open edit alone, so close it here
	});
	$('#cal-prev').onclick  = () => kbMonth(-1);
	$('#cal-next').onclick  = () => kbMonth(1);
	$('#cal-today').onclick = () => kbMonth(0);
	$('#lbl-new').onclick   = () => lblNew(false);
	$('#lbl-new-global').onclick = () => lblNew(true);
	$('#cal-grid').addEventListener('click', (e) => {
		const ev  = e.target.closest('.ev');
		const day = e.target.closest('.day');
		if (narrow() && day) return calDay(day.querySelector('.evs').dataset.date); // phones list the whole day, titles and all
		if (ev) location.hash = taskHref(ev.dataset.id);
	});
	$('#day-list').addEventListener('click', (e) => {
		const btn = e.target.closest('[data-id]');
		if (!btn) return;
		$('#day-dlg').close();
		location.hash = taskHref(btn.dataset.id);
	});
	$('#labels').addEventListener('click', (e) => {
		const btn = e.target.closest('[data-act]');
		if (!btn) return;
		if (btn.dataset.act === 'lcolor') e.stopPropagation();
		lblAction(btn.dataset.act, btn);
	});
	$('#lbl-palette').onclick = async (e) => {
		const sw = e.target.closest('.swatch');
		if (!sw) return;
		$('#lbl-palette').hidden = true;
		await guard(async () => { await api('PATCH', '/api/labels', { name: $('#lbl-palette').dataset.name, color: sw.dataset.color }); await kbLoad(); });
	};
	document.addEventListener('click', (e) => { if (!e.target.closest('#lbl-palette')) $('#lbl-palette').hidden = true; });
	$('#kb-filter').addEventListener('keydown', (e) => { if (e.key === 'Escape') { e.target.value = ''; kbTree(); kbRender(); e.target.blur(); } });
	$('#kb-new-task').onclick = () => kbNewTask();
	$('#kb-new-project').onclick = async () => {
		const base = project(KB.project);
		const path = await ask({ title: 'New project', text: 'Path, like Code/AI/hermes. Missing parents are created.', value: base ? base.path + '/' : '', ok: 'Create', path: true });
		if (path) await guard(async () => { const p = await api('POST', '/api/projects', { path }); location.hash = `#/board/${p.id}`; KB.project = undefined; });
	};
	$('#kb-rename').onclick = async () => {
		const p = project(KB.project);
		const path = await ask({ title: 'Rename / move project', value: p.path, ok: 'Save', path: true });
		if (path && path !== p.path) await guard(async () => { await api('PATCH', `/api/projects/${p.id}`, { path }); await kbLoad(); if (KB.task) await kbRefreshTask(KB.task.id); });
	};
	$('#kb-export').onclick = () => { location.href = `/api/export?project=${KB.project}`; };
	$('#kb-archive').onclick = async () => {
		const p = project(KB.project);
		await guard(async () => { await api('PATCH', `/api/projects/${p.id}`, { archived: !p.archived }); await kbLoad(); toast(p.archived ? 'Unarchived' : 'Archived'); });
	};
	$('#kb-delete').onclick = async () => {
		const p = project(KB.project);
		if (!await ask({ title: 'Delete project?', text: `${p.path}\nOnly empty projects (no tasks, no sub-projects) can be deleted.`, ok: 'Delete', danger: true })) return;
		await guard(async () => { await api('DELETE', `/api/projects/${p.id}`); location.hash = '#/board/all'; });
	};

	$('#kb-tree').addEventListener('click', (e) => {
		const chev = e.target.closest('.chev-btn');
		if (e.target.closest('#kb-archived')) { KB.archived = !KB.archived; return kbTree(); }
		if (!chev) return $('#app').classList.remove('open');
		e.preventDefault();
		KB.collapsed.has(chev.dataset.path) ? KB.collapsed.delete(chev.dataset.path) : KB.collapsed.add(chev.dataset.path);
		store('kbCollapsed', [...KB.collapsed]);
		kbTree();
	});

	document.querySelectorAll('.column').forEach((col) => {
		const status = col.dataset.status;
		col.querySelector('.add').onclick = () => kbNewTask(status);
		new Sortable(col.querySelector('.cards'), {
			group: 'kb', animation: 150, sort: status !== 'done', delay: 150, delayOnTouchOnly: true, ghostClass: 'ghost',
			scroll: $('.columns'), scrollSensitivity: 60, scrollSpeed: 14, forceAutoScrollFallback: true, // holding a card near the edge slides the columns over (phones show one at a time)
			onStart: (evt) => { KB.dragTask = +evt.item.dataset.id; $('.columns').classList.add('dragging'); },
			onEnd: (evt) => {
				$('.columns').classList.remove('dragging');
				setTimeout(() => { KB.dragTask = null; }, 0);
				if (evt.from === evt.to && evt.oldIndex === evt.newIndex) return;
				const to = evt.to.closest('.column').dataset.status;
				guard(async () => {
					await api('POST', '/api/reorder', { status: to, ids: [...evt.to.children].map((c) => +c.dataset.id) }).catch(async (err) => { await kbLoad(); throw err; }); // refused: redraw so the card goes back
					await kbLoad();
					if (KB.task) {
						KB.task = await api('GET', `/api/tasks/${KB.task.id}`);
						kbDrawer();
					}
				});
			}
		});
	});
	$('.column[data-status="done"] .more').onclick = () => { KB.doneLimit += 50; guard(kbLoad); };
	$('#board').addEventListener('click', (e) => {
		const card = e.target.closest('.card');
		if (!card || e.target.closest('.open-new')) return;
		if (!KB.selecting) return location.hash = taskHref(card.dataset.id);
		const id = +card.dataset.id;
		KB.picked.has(id) ? KB.picked.delete(id) : KB.picked.add(id);
		card.classList.toggle('picked', KB.picked.has(id));
		bulkBar();
	});

	paneBind($('#drawer'));
	paneBind($('#taskpage'));
	$('#kb-select').onclick = () => bulkMode(!KB.selecting);
	$('#bulk-close').onclick = () => bulkMode(false);
	$('#bulk-all').onclick = () => { document.querySelectorAll('#board .card').forEach((c) => KB.picked.add(+c.dataset.id)); kbBoard(); };
	$('#bulk-status').onchange = (e) => bulkApply({ status: e.target.value }, `Moved to ${STATUS[e.target.value]}`);
	$('#bulk-project').onchange = (e) => bulkApply({ project_id: +e.target.value }, `Moved to ${project(+e.target.value)?.path}`);
	$('#bulk-unlabel').onchange = (e) => bulkApply({ remove_label: e.target.value }, `Removed ${e.target.value}`);
	$('#bulk-label').onkeydown = (e) => {
		const name = e.target.value.trim();
		if (e.key !== 'Enter' || !name) return;
		e.target.value = ''; // cleared first so the change event that follows Enter has nothing to add again
		bulkApply({ add_label: name }, `Added ${name}`);
	};
	$('#bulk-label').onchange = (e) => { if (KB.labels.some((l) => l.name === e.target.value.trim())) bulkApply({ add_label: e.target.value.trim() }, `Added ${e.target.value.trim()}`); };
	$('#bulk-delete').onclick = async () => {
		const n = KB.picked.size;
		if (!n || !await ask({ title: `Delete ${n} task${n === 1 ? '' : 's'}?`, text: 'They stay in the trash on the Settings page for 30 days.', ok: 'Delete', danger: true })) return;
		await bulkApply({ delete: true }, `Deleted ${n}`);
		KB.picked.clear();
		kbBoard();
	};
	$('#board-form').addEventListener('submit', (e) => { e.preventDefault(); guard(async () => { await api('PUT', '/api/settings', { archive_days: e.target.elements.archive_days.value, signup: e.target.elements.signup.value }); invitesShow(e.target.elements.signup.value !== 'open'); await kbLoad(); toast('Board settings saved'); }); });
}

function taskBoxes(md) {
	// Offset of the character inside each task item's "[ ]", in the order marked renders the checkboxes; null where it cannot be placed
	const out  = [];
	const walk = (tokens, text, base) => {
		let cur = 0;
		for (const tok of tokens || []) {
			const at  = base === null ? -1 : text.indexOf(tok.raw, cur);
			const pos = at < 0 ? null : base + at;
			if (at >= 0) cur = at + tok.raw.length;
			if (tok.type === 'list') walk(tok.items, tok.raw, pos);
			else if (tok.type === 'list_item') {
				const m = tok.task && tok.raw.match(/^\s*(?:[-*+]|\d+[.)])\s+\[[ xX]\]/);
				if (tok.task) out.push(pos !== null && m ? pos + m[0].length - 2 : null);
				walk(tok.tokens, tok.raw, pos);
			} else if (tok.type === 'blockquote') walk(tok.tokens, tok.raw, null); // quoted text is re-indented; count its boxes without placing them
		}
	};
	walk(marked.lexer(md), md, 0);
	return out;
}

function paneBind(drawer) {
	drawer.addEventListener('click', (e) => {
		const btn = e.target.closest('[data-act]');
		if (btn) return kbAction(btn.dataset.act, btn);
		const box = e.target.closest('.desc input[type=checkbox]');
		if (!box) return;
		e.preventDefault();
		const index = [...drawer.querySelectorAll('.desc li > input[type=checkbox], .desc li > p:first-child > input[type=checkbox]')].indexOf(box);
		const at    = taskBoxes(KB.task.description)[index];
		if (at == null) return;
		const text  = KB.task.description;
		kbPatch({ description: text.slice(0, at) + (text[at] === ' ' ? 'x' : ' ') + text.slice(at + 1), description_was: text }); // if someone changed it meanwhile, the save is refused and their text shows
	});
	drawer.addEventListener('change', (e) => {
		const el = e.target;
		if (el.matches('.label-input')) {
			const name = el.value.trim().toLowerCase();
			el.value = ''; // cleared now, so the redraw does not bring it back
			if (name) kbPatch({ labels: [...KB.task.labels, name] });
			return;
		}
		if (el.matches('.assign-input')) {
			const name = el.value.trim().toLowerCase().replace(/^@/, '');
			el.value = '';
			if (name) kbPatch({ assignees: [...KB.task.assignees, name] });
			return;
		}
		const field = el.dataset.field;
		if (!field) return;
		const value = ['project_id', 'priority'].includes(field) ? parseInt(el.value, 10) : el.value;
		if (field === 'title' && !value.trim()) return kbDrawer();
		kbPatch({ [field]: value });
	});
	drawer.addEventListener('keydown', (e) => {
		if (e.target.matches('.title') && e.key === 'Enter') { e.preventDefault(); e.target.blur(); }
		if (e.target.matches('.assign-input') && e.key === 'Enter') { e.preventDefault(); e.target.dispatchEvent(new Event('change', { bubbles: true })); }
		if (e.target.matches('.label-input') && e.key === 'Enter') { e.preventDefault(); e.target.dispatchEvent(new Event('change', { bubbles: true })); }
		if (e.target.matches('.comment-input') && e.key === 'Enter' && (e.ctrlKey || e.metaKey)) kbAction('comment');
		if (e.target.matches('.link-other')) linkKey(e);
	});
	drawer.addEventListener('input', (e) => { if (e.target.matches('.link-other')) linkSuggest(); });
	drawer.addEventListener('change', (e) => { if (e.target.matches('.file-input') && e.target.files.length) fileUpload(e.target.files); });
	drawer.addEventListener('dragover', (e) => { if (e.dataTransfer.types.includes('Files')) { e.preventDefault(); drawer.classList.add('drop-files'); } });
	drawer.addEventListener('dragleave', (e) => { if (!drawer.contains(e.relatedTarget)) drawer.classList.remove('drop-files'); });
	drawer.addEventListener('drop', (e) => {
		if (!e.dataTransfer.files.length) return;
		e.preventDefault();
		drawer.classList.remove('drop-files');
		fileUpload(e.dataTransfer.files);
	});
	drawer.addEventListener('focusin', (e) => { if (e.target.matches('.link-other')) guard(async () => { if (KB.allTasksAt !== KB.revision) { KB.allTasks = (await api('GET', '/api/tasks?brief=1')).tasks; KB.allTasksAt = KB.revision; } linkSuggest(); }); }); // slim rows, fetched again only after the board changed
	drawer.addEventListener('focusout', (e) => { if (e.target.matches('.link-other')) drawer.querySelector('.link-sugg').hidden = true; });
	drawer.addEventListener('mousedown', (e) => {
		const item = e.target.closest('.sugg');
		if (!item) return;
		e.preventDefault();
		linkPick(item);
	});
}

function linkKey(e) {
	const box   = pane().querySelector('.link-sugg');
	const items = [...box.querySelectorAll('.sugg')];
	const at    = items.findIndex((el) => el.classList.contains('active'));
	if (box.hidden || !items.length) {
		if (e.key === 'Enter') kbAction('link');
		return;
	}
	if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
		e.preventDefault();
		const next = (at + (e.key === 'ArrowDown' ? 1 : -1) + items.length) % items.length;
		items.forEach((el, i) => el.classList.toggle('active', i === next));
		items[next].scrollIntoView({ block: 'nearest' });
	}
	else if (e.key === 'Enter') { e.preventDefault(); linkPick(items[Math.max(at, 0)]); }
	else if (e.key === 'Escape') { e.stopPropagation(); box.hidden = true; }
}

function linkPick(item) {
	const input = pane().querySelector('.link-other');
	input.value = `#${item.dataset.id} ${item.dataset.title}`;
	pane().querySelector('.link-sugg').hidden = true;
	input.focus();
}

function linkSuggest() {
	const input = pane().querySelector('.link-other');
	const box   = pane().querySelector('.link-sugg');
	const q     = input.value.trim().toLowerCase().replace(/^#/, '');
	if (!q || !KB.task || !KB.allTasks) return box.hidden = true;
	const skip  = new Set([KB.task.id, ...KB.task.links.map((l) => l.id)]);
	const words = q.split(/\s+/);
	const rank  = (t) => {
		const id = String(t.id), title = t.title.toLowerCase();
		if (id === q) return 0;
		if (/^\d+$/.test(q) && id.startsWith(q)) return 1;
		if (title.startsWith(q)) return 2;
		if (words.every((w) => `${id} ${title} ${t.project.toLowerCase()}`.includes(w))) return 3;
		return -1;
	};
	const hits = KB.allTasks.filter((t) => !skip.has(t.id)).map((t) => [rank(t), t]).filter(([r]) => r >= 0).sort((a, b) => a[0] - b[0] || (a[1].status === 'done') - (b[1].status === 'done') || b[1].id - a[1].id).slice(0, 8);
	box.innerHTML = hits.map(([, t], i) => {
		const c = tint(t.project_id);
		return `<button type="button" class="sugg${i ? '' : ' active'} ${t.status}" data-id="${t.id}" data-title="${esc(t.title)}">
			<span class="id">#${t.id}</span>
			<span class="sugg-text"><span class="title">${esc(t.title)}</span><span class="proj">${c ? `<i class="dot" style="--c:${c}"></i>` : ''}${esc(t.project)}</span></span>
			<span class="st st-${t.status}">${STATUS[t.status]}</span>
		</button>`;
	}).join('') || '<p class="dim">No matching tasks</p>';
	box.hidden = false;
}

function kbKey(e) {
	if (e.key === 'Escape' && e.target.closest?.('.md-editor')?.querySelector('.mention-pop:not([hidden])')) return; // the editor's own handler closes the @mention list
	if (e.key === 'Escape' && KB.task && !document.querySelector('dialog[open]') && e.target.closest?.('#drawer, #taskpage') && e.target.matches('input, textarea, select')) {
		e.target.blur(); // first Esc leaves the field, the next one closes the task
		return pane().focus({ preventScroll: true });
	}
	const typing = e.target.closest('input, textarea, select') || document.querySelector('dialog[open]');
	if (e.key === 'Escape' && !typing && KB.task) return location.hash = kbBase();
	if (e.key === 'Escape' && !typing && KB.selecting) return bulkMode(false);
	if (typing || e.ctrlKey || e.metaKey || e.altKey) return;
	if (e.key === '/') { e.preventDefault(); (KB.view === 'search' ? $('#search-q') : $('#kb-filter')).focus(); }
	else if (e.key === 'n') { e.preventDefault(); KB.view === 'settings' ? lblNew() : kbNewTask(); }
}


/* ---------- boot ---------- */

document.addEventListener('DOMContentLoaded', () => {
	if (store('collapsed')) $('#app').classList.add('collapsed');
	marked.setOptions({ gfm: true });
	marked.use({ extensions: [{ name: 'mention', level: 'inline', start: (src) => src.match(/(?<![\w@/])@[a-z0-9_-]/)?.index, tokenizer(src) { // @name of a known user links to their profile, which a click opens as a card; code spans are left alone
		const m = /^@([a-z0-9_-]{2,32})/.exec(src);
		if (m && (KB.users || []).some((u) => u.username === m[1])) return { type: 'mention', raw: m[0], name: m[1] };
	}, renderer: (t) => `<a href="#/user/${t.name}">@${t.name}</a>` }] });
	kbBind();
	$('#toggle').onclick = () => {
		if (narrow()) return $('#app').classList.toggle('open');
		$('#app').classList.toggle('collapsed');
		store('collapsed', $('#app').classList.contains('collapsed'));
	};
	$('#scrim').onclick      = () => $('#app').classList.remove('open');
	$('#dlg-cancel').onclick = () => $('#dialog').close();
	grip($('#side-grip'), '--side', $('#app'), (e) => Math.min(Math.max(e.clientX, 180), innerWidth * .6) + 'px');
	document.addEventListener('keydown', kbKey);
	document.addEventListener('keydown', (e) => { if (e.target.matches?.('.md-input')) mdKey(e); });
	document.addEventListener('mousedown', (e) => { if (e.target.closest('.md-tool')) e.preventDefault(); });
	document.addEventListener('click', (e) => {
		const btn = e.target.closest('[data-md]');
		if (!btn) return;
		if (btn.classList.contains('md-tab')) return mdTab(btn);
		mdTool(btn.closest('.md-editor').querySelector('.md-input'), btn.dataset.md);
	});
	document.addEventListener('click', (e) => { // a held-back image from another site loads only when asked
		const btn = e.target.closest('.md-ext-img');
		if (!btn) return;
		e.preventDefault();
		e.stopPropagation();
		const img = document.createElement('img');
		img.src = btn.dataset.src;
		img.alt = btn.dataset.alt;
		btn.replaceWith(img);
	});
	document.addEventListener('click', (e) => { // avatars open a profile card; data-copy buttons copy; links in the card close it
		const pic  = e.target.closest('[data-profile]');
		if (pic && !pic.closest('button, a, label')) { e.stopPropagation(); return guard(() => profileCard(pic.dataset.profile, pic)); }
		const at   = e.target.closest('.markdown a[href^="#/user/"]');
		if (at) { e.preventDefault(); e.stopPropagation(); return guard(() => profileCard(decodeURIComponent(at.getAttribute('href').slice(7)), at)); }
		const copy = e.target.closest('[data-copy]');
		if (copy) return navigator.clipboard?.writeText(copy.dataset.copy).then(() => toast(`Copied ${copy.dataset.copyLabel || copy.dataset.copy}`), () => toast(copy.dataset.copy)) ?? toast(copy.dataset.copy);
		if (e.target.closest('#pcard [data-close]')) $('#pcard').hidePopover();
	});
	document.addEventListener('input', (e) => { if (e.target.matches?.('.md-input')) mentionCheck(e.target); if (e.target.matches?.('.comment-input')) grow(e.target); });
	document.addEventListener('mousedown', (e) => {
		const item = e.target.closest('.mention');
		if (!item) return;
		e.preventDefault();
		mentionPick(item.closest('.md-editor').querySelector('.md-input'), item.dataset.user);
	});
	document.addEventListener('focusout', (e) => { if (e.target.matches?.('.md-input')) setTimeout(() => e.target.closest('.md-editor')?.querySelectorAll('.mention-pop').forEach((p) => p.hidden = true), 150); });
	accountBind();
	const route = () => {
		const invite = location.hash.match(/^#\/invite\/([\w-]+)/);
		if (invite) return authShow('signup', invite[1]);
		if (location.hash.startsWith('#/sso?')) return ssoReturn(new URLSearchParams(location.hash.slice(6)));
		if (!KB.me && ['#/signup', '#/login'].includes(location.hash)) return authShow(location.hash.slice(2));
		if (!KB.me) return;
		if (!/^#\/(board|calendar|labels|search|settings|task|inbox|activity|user)(\/|$)/.test(location.hash)) return location.replace(((store('last') || '').match(/^#\/(?!task\/)\w+(\/[^/]+)?/) || ['#/board/all'])[0]); // the last board or page, without the task that was open on it
		$('#app').classList.remove('open');
		kbRoute(location.hash).catch((err) => [403, 404].includes(err.status) ? kbLost() : toast(err.message, true));
	};
	window.addEventListener('hashchange', route);
	setInterval(() => { if (KB.behind) kbPoll(KB.behind).catch(() => {}); }, 3_000);
	document.addEventListener('visibilitychange', () => document.hidden ? kbLiveStop() : kbLive()); // hidden tabs hold no stream, so many open tabs never use up the browser's connections
	fetch('/api/me').then((res) => res.ok ? res.json() : null).then((me) => {
		KB.me = me;
		if (me || /^#\/(invite\/|sso\?|signup$)/.test(location.hash)) return route();
		fetch('/api/setup').then((res) => res.json()).then((data) => authShow(data.needed ? 'setup' : 'login', data.needed ? (location.hash.match(/^#\/setup\/([\w-]+)/) || [])[1] : ''), () => authShow('login'));
	});
});
