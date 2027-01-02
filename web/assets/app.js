/* ═══════════════════════════════════════════════════════════════
   SparkOS UI — единственный человеческий интерфейс системы.
   Чат · файлы · модели. Ничего лишнего.
   ═══════════════════════════════════════════════════════════════ */

const $ = (s) => document.querySelector(s);
const $$ = (s) => Array.from(document.querySelectorAll(s));

const App = {
  state: {
    chatId: null,
    chats: [],
    chat: null,
    files: [],          // вложения текущего сообщения
    ws: null,
    generating: false,
    models: [],
    networks: [],
    downloads: {},      // modelId -> {dl_id, pct, speed, downloaded, total, timer}
    status: null,
    lastUserText: "",
    // Действия принадлежат конкретному ответу, а не всей ленте. Иначе
    // appendChild в #stream переносил их в новый чат и ставил после ответа.
    activeActions: [],
    runToken: 0,
    settingsLoadToken: 0,
    settingsSave: Promise.resolve(),
    settingsDirty: new Set(),
    imageBackendDirty: false,
    mediaRoot: '',
    mediaPath: '',
    musicRoot: '',
    musicPath: '',
    registrations: [],
    jobs: [],
    imageJobs: new Set(),
    browserTabs: [],
    browserActiveId: null,
    browserInitialized: false,
    browserSequence: 0,
  },

  /* ── утилиты ─────────────────────────────────────────────── */
  fmtSize(b) {
    if (!b && b !== 0) return '';
    const u = ['Б', 'КБ', 'МБ', 'ГБ'];
    let i = 0, n = b;
    while (n >= 1024 && i < 3) { n /= 1024; i++; }
    return (n >= 10 || i === 0 ? Math.round(n) : n.toFixed(1)) + ' ' + u[i];
  },
  esc(s) {
    return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  },
  fileUrl(fileId, action) {
    const id = String(fileId || '').toLowerCase();
    if (!/^[0-9a-f]{10}$/.test(id) || !['preview', 'content', 'download'].includes(action)) return '';
    return `/api/files/${id}/${action}`;
  },
  toast(msg, cls = '') {
    const t = $('#toast');
    t.textContent = msg;
    t.className = 'toast show ' + cls;
    clearTimeout(this._toastT);
    this._toastT = setTimeout(() => t.className = 'toast ' + cls, 3200);
  },
  async api(path, opts = {}) {
    const r = await SparkSec.fetch(path, {headers: {'Content-Type': 'application/json'}, ...opts});
    if (!r.ok) {
      let msg = r.statusText;
      try { msg = (await r.json()).error || msg; } catch (e) {}
      throw new Error(msg);
    }
    return r.json();
  },
  uiGet(key, fallback = '') {
    try { return localStorage.getItem('sparkos.' + key) ?? fallback; }
    catch (_) { return fallback; }
  },
  uiSet(key, value) {
    try { localStorage.setItem('sparkos.' + key, String(value ?? '')); }
    catch (_) { /* private/kiosk profiles may disable localStorage */ }
  },

  /* ── инициализация ───────────────────────────────────────── */
  async init() {
    this.bindKeys();
    this.bindDnd();
    this.initBrowser();
    await this.refreshStatus();
    await this.loadChats();
    await this.loadModels();
    this.renderHero();
    setInterval(() => this.refreshStatus(true), 20000);
    // уведомления планировщика: проверяем раз в 15 с, чтобы человек узнал
    // о выполненной задаче, даже если он в чате
    this.pollNotices();
    setInterval(() => this.pollNotices(), 15000);
    // Image-generation jobs may finish after the assistant message was saved.
    // Poll only known image cards; no browser-facing localhost calls.
    this.pollImageJobs();
    setInterval(() => this.pollImageJobs(), 3000);
  },

  bindKeys() {
    const inp = $('#input');
    inp.addEventListener('input', () => {
      inp.style.height = 'auto';
      inp.style.height = Math.min(inp.scrollHeight, 210) + 'px';
      $('#sendBtn').disabled = !inp.value.trim() && !this.state.files.length;
    });
    inp.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); this.send(); }
    });
    $('#sendBtn').disabled = true;
    document.addEventListener('keydown', (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'n') { e.preventDefault(); this.newChat(); }
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') { e.preventDefault(); $('#q').focus(); }
      if (e.key === 'Escape') {
        if (!$('#artifactOverlay')?.classList.contains('hidden')) this.closeArtifact();
        else if (this.state.generating) this.stop();
      }
    });
    // подсказки по Ctrl в футере
    $('#hintRight').textContent = 'SparkOS 1.0 · всё локально';
  },

  bindDnd() {
    const z = $('#composer');
    let depth = 0;
    window.addEventListener('dragenter', (e) => {
      e.preventDefault(); depth++; z.classList.add('drag');
    });
    window.addEventListener('dragover', (e) => e.preventDefault());
    window.addEventListener('dragleave', (e) => {
      e.preventDefault(); if (--depth <= 0) { depth = 0; z.classList.remove('drag'); }
    });
    window.addEventListener('drop', (e) => {
      e.preventDefault(); depth = 0; z.classList.remove('drag');
      if (e.dataTransfer?.files?.length) this.pickFiles(e.dataTransfer.files);
    });
    // вставка файла из буфера обмена
    $('#input').addEventListener('paste', (e) => {
      const items = Array.from(e.clipboardData?.items || []);
      const files = items.filter(i => i.kind === 'file').map(i => i.getAsFile()).filter(Boolean);
      if (files.length) { e.preventDefault(); this.pickFiles(files); }
    });
  },

  /* ── статус / железо ─────────────────────────────────────── */
  async refreshStatus(silent = false) {
    try {
      const s = await this.api('/api/status');
      this.state.status = s;
      this.renderStatus();
      this.renderHw();
      // ── ЧЕСТНОЕ ПРЕДУПРЕЖДЕНИЕ ВМЕСТО ТИШИНЫ ───────────────────────
      // Если сервер не может держать живой чат (нет websockets), человек
      // должен узнать это СРАЗУ и с объяснением, а не после того, как
      // напишет вопрос и не получит ответа. Показываем один раз.
      if (s.chat_ws === false && !this.state.warnedNoChat) {
        this.state.warnedNoChat = true;
        const det = (s.problems || []).join(' ');
        this.renderFatal('Чат сейчас не сможет ответить',
          'Системе не хватает части, которая доставляет ответы из модели в окно. ' +
          'Это лечится само: подключите интернет и перезагрузите компьютер — ' +
          'при запуске система догрузит недостающее. ' +
          (det ? 'Подробность: ' + det : ''));
      }
      if (!silent) this.renderHero();
    } catch (e) { /* сервер ещё поднимается */ }
  },

  renderStatus() {
    const s = this.state.status;
    if (!s) return;
    const pill = $('#modelPill'), txt = $('#modelPillTxt');
    const e = s.engine || {};
    // ── ВИДНО, ОТКУДА ОТВЕТ ────────────────────────────────────────────
    // Человек должен одним взглядом понимать, отвечает ли его локальная
    // модель (его процессор, его данные никуда не уходят) или облако
    // (быстро, но текст уходит на сервер). Иначе включённое облако — это
    // невидимый режим, о котором забывают.
    if (e.backend === 'remote') {
      pill.className = 'pill remote';
      txt.textContent = '☁ ' + (e.model_name || 'внешняя модель');
      pill.title = 'Отвечает внешний сервер. Доступ к файлам закрыт.';
      return;
    }
    if (e.state === 'loading' || e.state === 'reloading') {
      pill.className = 'pill';
      txt.textContent = 'модель · восстанавливается';
      pill.title = 'Модель загружается заново. История чата сохранена.';
      return;
    }
    if (e.state === 'error') {
      pill.className = 'pill bad';
      txt.textContent = 'модель · ошибка';
      pill.title = e.last_error || 'Модель не запустилась; следующий запрос попробует восстановление.';
      return;
    }
    if (e.state === 'unloaded') {
      pill.className = 'pill ok';
      txt.textContent = (e.model_name || e.model || 'модель') + ' · выгружена';
      pill.title = 'Модель выгружена для экономии памяти и загрузится при следующем вопросе. История сохранена.';
      return;
    }
    if (e.state === 'invalid_model' || e.state === 'unavailable') {
      pill.className = 'pill bad';
      txt.textContent = (e.model_name || e.model || 'модель') + ' · не готова';
      pill.title = e.model_validation?.reason || 'GGUF/backend/ресурсы не прошли проверку';
      return;
    }
    if (s.ready) {
      pill.className = 'pill ok';
      txt.textContent = (e.model_name || e.model || 'модель') + (e.loaded ? ' · загружена' : ' · готова к загрузке');
      pill.title = e.loaded
        ? 'Отвечает локальная модель на этом компьютере.'
        : 'Файл модели найден; сама модель загрузится при первом вопросе.';
    } else {
      const anyDl = (s.models_downloaded || 0) > 0;
      pill.className = 'pill bad';
      txt.textContent = anyDl ? 'выберите модель' : 'модель не скачана';
    }
  },

  renderHw() {
    const s = this.state.status; if (!s) return;
    const h = s.hardware;
    $('#hwline').innerHTML = SparkSec.sanitize(`<div><b>${this.esc(h.os.split(' ')[0])}</b> · ${this.esc(h.cpu ? h.cpu.slice(0, 34) + (h.cpu.length > 34 ? '…' : '') : h.arch)}</div>` +
      `<div>ОЗУ <b>${h.ram_total_gb} ГБ</b> · ядер <b>${h.cores}</b>${h.gpu ? ' · <b>GPU</b> ' + this.esc(h.gpu.slice(0, 90)) : ''}</div>`);
    const g = $('#hwgrid');
    if (g) g.innerHTML = SparkSec.sanitize(`
      <div class="stat"><div class="v">${h.ram_total_gb} ГБ</div><div class="k">Оперативная память</div></div>
      <div class="stat"><div class="v">${h.cores}</div><div class="k">Потоков CPU</div></div>
      <div class="stat"><div class="v">${h.gpu ? (h.gpu_count || 1) : 'Нет'}</div><div class="k">GPU (дискретных: ${h.gpu_discrete || 0})</div></div>
      <div class="stat"><div class="v">${h.disk_free_gb} ГБ</div><div class="k">Свободно на диске</div></div>`);
  },

  /* ── чаты ────────────────────────────────────────────────── */
  async loadChats(filter = '') {
    const chats = await this.api('/api/chats' + (filter ? '?q=' + encodeURIComponent(filter) : ''));
    this.state.chats = chats;
    this.renderChats();
  },

  renderChats() {
    const box = $('#chatlist');
    const cs = this.state.chats;
    if (!cs.length) {
      box.innerHTML = SparkSec.sanitize(`<div class="empty-chats">Здесь появятся ваши диалоги.<br>Начните с любого вопроса →</div>`);
      return;
    }
    box.innerHTML = SparkSec.sanitize(cs.map(c => `
      <div class="chat-item ${c.id === this.state.chatId ? 'on' : ''}" ${SparkSec.ev("click","App.openChat",[c.id])}>
        <div class="t">${this.esc(c.title)}</div>
        <div class="p">${this.esc(c.preview || `${c.count} сообщ.`)}</div>
        <button class="del" title="Удалить" ${SparkSec.ev("click","App.deleteChat",[c.id],{stop:true})}>
          <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4"><path d="M6 6l12 12M18 6L6 18"/></svg>
        </button>
      </div>`).join(''));
  },

  filterChats(q) { this.loadChats(q.trim()); },

  toggleSide(force) {
    const side = $('#side');
    const on = force === undefined ? !side.classList.contains('open') : force;
    side.classList.toggle('open', on);
    $('#scrim').classList.toggle('on', on);
  },

  async newChat() {
    // Нельзя оставлять старый generator слушать тот же WebSocket: его поздние
    // tool-события иначе попадают уже в новый чат.
    if (this.state.generating) this.stop();
    this.state.runToken += 1;
    this.state.lastTool = null;
    this.state.activeActions = [];
    this.state.chatId = null;
    this.state.chat = null;
    this.state.files = [];
    this.renderAtts();
    $('#topTitle').textContent = 'Новый чат';
    this.renderChats();
    // ── СТАРЫЕ СООБЩЕНИЯ ДОЛЖНЫ ИСЧЕЗНУТЬ СРАЗУ ─────────────────────────
    // Владелец 10.12.2026: «когда нажимаешь новый чат, старые сообщения
    // висят в окне чата и только после отправки нового пропадают».
    // Причина: здесь не звали renderMessages() — чистилось только Hero,
    // а лента сообщений оставалась от прежнего чата до первой отправки.
    this.renderMessages();
    $('#input').value = '';
    $('#input').dispatchEvent(new Event('input'));
    $('#input').focus();
    this.view('chat');
  },

  async openChat(id) {
    if (this.state.generating) this.stop();
    this.state.runToken += 1;
    this.state.lastTool = null;
    this.state.activeActions = [];
    const c = await this.api('/api/chats/' + id);
    this.state.chatId = id;
    this.state.chat = c;
    this.state.files = [];
    this.renderAtts();
    $('#topTitle').textContent = c.title;
    this.renderChats();
    this.renderMessages();
    this.view('chat');
    this.toggleSide(false);
    this.loadPendingApprovals();
  },

  async deleteChat(id) {
    if (!confirm('Удалить этот чат?')) return;
    await this.api('/api/chats/' + id, {method: 'DELETE'});
    if (this.state.chatId === id) this.newChat();
    await this.loadChats($('#q').value.trim());
  },

  async deleteCurrent() {
    if (!this.state.chatId) { this.toast('Чат ещё пуст'); return; }
    await this.deleteChat(this.state.chatId);
  },

  async exportChat() {
    if (!this.state.chatId) { this.toast('Сначала откройте чат'); return; }
    // скачивание в браузере; в окне pywebview открываем markdown через API
    const r = await SparkSec.fetch(`/api/chats/${this.state.chatId}/export?fmt=md`);
    const blob = await r.blob();
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = (this.state.chat?.title || 'chat') + '.md';
    a.click();
    URL.revokeObjectURL(a.href);
    this.toast('Чат сохранён в Markdown', 'ok');
  },

  /* ── отрисовка сообщений ─────────────────────────────────── */
  /* Экран «всё сломалось» с внятной причиной и кнопкой повтора.
     Без него при потере связи человек видел пустое окно и не знал, что делать.
     Кнопка перезапускает саму страницу — это самый надёжный способ поднять
     заново WebSocket, не трогая систему. */
  renderFatal(title, hint) {
    const box = $('#stream');
    if (!box) return;
    box.innerHTML = SparkSec.sanitize(`
      <div style="display:grid;place-items:center;height:100%;padding:40px 20px">
        <div style="max-width:460px;text-align:center">
          <div style="font-size:40px;margin-bottom:14px">⚡</div>
          <div style="font-size:17px;font-weight:650;color:#eceef4;margin-bottom:8px">${this.esc(title)}</div>
          <div style="font-size:13.5px;color:#9aa1b5;line-height:1.65">${this.esc(hint)}</div>
          <button class="btn primary" style="margin-top:20px;padding:10px 22px"
            ${SparkSec.ev("click","Location.reload",[])}>Повторить</button>
        </div>
      </div>`);
  },

  renderHero() {
    const holder = $('#heroHolder');
    if (this.state.chatId) { holder.innerHTML = SparkSec.sanitize(''); return; }
    const s = this.state.status;
    const needModel = s && !s.ready;
    holder.innerHTML = SparkSec.sanitize(`
      <div class="hero">
        <svg class="mark" viewBox="0 0 64 64" fill="none">
          <defs><linearGradient id="hg" x1="0" y1="0" x2="64" y2="64">
            <stop stop-color="#9a7bff"/><stop offset="1" stop-color="#3ecfbf"/></linearGradient></defs>
          <path d="M32 4l5.2 19.4L56 32l-18.8 8.6L32 60l-5.2-19.4L8 32l18.8-8.6L32 4z" fill="url(#hg)"/>
          <circle cx="32" cy="32" r="7" fill="#0b0c10"/><circle cx="32" cy="32" r="3.4" fill="url(#hg)"/>
        </svg>
        <h1>Привет. Я <span>Spark</span>.</h1>
        <p>${needModel ? 'Остался один шаг: скачайте модель — и я отвечу на всё.<br>Сначала — прямо здесь:' :
          'Я работаю на этом компьютере и никуда не отправляю ваши данные.<br>Спросите что угодно или приложите файл.'}</p>
        ${needModel ? `<div style="margin:-10px 0 24px"><button class="btn primary" style="padding:11px 20px;font-size:13.5px" ${SparkSec.ev("click","App.view",['models'])}>Выбрать модель</button></div>` : ''}
        <div class="cards">
          ${[
            ['📄', 'Разбери файл', 'Перетащите PDF, DOCX, таблицу или код — получите выжимку'],
            ['💻', 'Напиши код', 'Скрипт, функция, ревью, объяснение — на любом языке'],
            ['✍️', 'Текст и письма', 'Письмо, пост, резюме, перевод — в вашем тоне'],
            ['🧠', 'Подумаем вместе', 'План, разбор задачи, подготовка к экзамену'],
          ].map((c, i) => `<div class="card" ${SparkSec.ev("click","App.quick",[i])}><b>${c[0]} ${c[1]}</b><span>${c[2]}</span></div>`).join('')}
        </div>
      </div>`);
  },

  quick(i) {
    const prompts = [
      'Сделай выжимку по этому файлу: главные тезисы, цифры и выводы.',
      'Напиши функцию на Python, которая ',
      'Напиши письмо: ',
      'Помоги мне спланировать: ',
    ];
    const p = prompts[i];
    const inp = $('#input');
    inp.value = p;
    inp.focus();
    inp.setSelectionRange(inp.value.length, inp.value.length);
    inp.dispatchEvent(new Event('input'));
  },

  renderMessages() {
    const box = $('#messages');
    const c = this.state.chat;
    $('#heroHolder').innerHTML = SparkSec.sanitize('');
    if (!c || !c.messages.length) { box.innerHTML = SparkSec.sanitize(''); this.renderHero(); return; }
    box.innerHTML = SparkSec.sanitize(c.messages.map((m, i) => this.msgHtml(m, i)).join(''));
    this.postRender(box);
    this.scrollBottom();
  },

  mediaHtml(meta) {
    const m = meta?.media;
    if (!m || !m.stream_url || !m.media_id) return '';
    // Сервер выдаёт только относительный подписанный URL. Не позволяем
    // результату модели превратить карточку действия в произвольный iframe.
    const url = String(m.stream_url);
    if (!url.startsWith('/api/media/stream/')) return '';
    return `<div class="media-player" data-media-id="${this.esc(m.media_id)}">
      <video controls preload="metadata" src="${this.esc(url)}"></video>
      <div class="media-caption"><span>${this.esc(m.name || 'локальное видео')}</span><span>${this.esc(m.root || '')}</span></div>
    </div>`;
  },

  onlineSourceHtml(item) {
    const url = String(item?.url || '');
    if (!url.startsWith('https://')) return '';
    const enc = value => encodeURIComponent(String(value || '')).replace(/'/g, '%27');
    const encoded = enc(url);
    const title = this.esc(item.title || 'Источник видео');
    const provider = this.esc(item.provider || 'известный сервис');
    const domain = this.esc(item.domain || '');
    const note = this.esc(item.snippet || item.availability_note || 'Доступность зависит от страны и подписки.');
    return `<div class="media-entry online-source"><span class="kind">↗</span><div class="mi"><b>${title}</b><span>${provider}${domain ? ' · ' + domain : ''}${item.catalog_only ? ' · каталог' : ''}</span><span>${note}</span></div><button class="btn primary sm" ${SparkSec.ev("click","App.confirmOpenOnlineEncoded",[encoded, enc(item.title || 'Источник видео'), enc(item.provider || '')])}>Открыть</button></div>`;
  },

  musicOnlineSourceHtml(item) {
    const url = String(item?.url || '');
    if (!url.startsWith('https://')) return '';
    const enc = value => encodeURIComponent(String(value || '')).replace(/'/g, '%27');
    const title = this.esc(item.title || 'Музыкальный источник');
    const provider = this.esc(item.provider || 'официальный сервис');
    const domain = this.esc(item.domain || '');
    const note = this.esc(item.snippet || item.availability_note || 'Доступность зависит от страны и подписки.');
    return `<div class="media-entry online-source"><span class="kind">♫</span><div class="mi"><b>${title}</b><span>${provider}${domain ? ' · ' + domain : ''}${item.catalog_only ? ' · каталог' : ''}</span><span>${note}</span></div><button class="btn primary sm" ${SparkSec.ev("click","App.confirmOpenOnlineMusicEncoded",[enc(url), enc(item.title || 'Музыкальный источник'), enc(item.provider || '')])}>Открыть</button></div>`;
  },

  onlineHtml(meta) {
    const one = meta?.online_media;
    if (one) return this.onlineSourceHtml(one);
    const many = Array.isArray(meta?.sources) ? meta.sources : [];
    return many.map(item => this.onlineSourceHtml(item)).join('');
  },

  musicOnlineHtml(meta) {
    const one = meta?.online_music;
    if (one) return this.musicOnlineSourceHtml(one);
    const many = Array.isArray(meta?.sources) ? meta.sources : [];
    return many.map(item => this.musicOnlineSourceHtml(item)).join('');
  },

  registrationHtml(meta) {
    const r = meta?.registration;
    if (!r || !r.id || !r.url) return '';
    const enc = value => encodeURIComponent(String(value || '')).replace(/'/g, '%27');
    const steps = (r.requires_user_steps || []).slice(0, 3).map(x => `• ${this.esc(x)}`).join('<br>');
    const state = this.esc(r.state || 'draft');
    return `<div class="registration-card"><div class="rhead"><span class="rname">${this.esc(r.site_name || r.domain || 'Регистрация')}</span><span class="toolstate">${state}</span></div><div class="rmeta">${this.esc(r.domain || '')} · секреты не передаются агенту</div><div class="rsteps">${steps}</div><button class="btn primary sm" ${SparkSec.ev("click","App.openRegistrationEncoded",[enc(r.id), enc(r.site_name || r.domain || 'площадка')])}>Открыть сайт</button></div>`;
  },

  imageGenerationHtml(meta) {
    const g = meta?.image_generation;
    if (!g || !g.job_id) return '';
    const id = this.esc(g.job_id);
    const url = String(g.image_url || '');
    const safeUrl = url.startsWith('/api/imagegen/jobs/') ? this.esc(url) : '';
    return `<div class="image-job" data-image-job="${id}"><div class="image-wait">Изображение: job ${id} · backend ${this.esc(g.backend || 'auto')} · ожидаю durable queue и verifier…</div>${safeUrl ? `<img class="image-result hidden" alt="Сгенерированное изображение" src="${safeUrl}" loading="lazy">` : ''}</div>`;
  },

  actionHtml(a) {
    const meta = a.meta || {};
    const pending = !!a.pending;
    const needsApproval = !!meta.approval_required;
    const state = pending ? 'выполняется' : (needsApproval ? 'нужно разрешение' : (a.ok ? 'готово' : 'ошибка'));
    const icon = pending ? '●' : (a.ok ? '✓' : (needsApproval ? '!' : '✕'));
    const args = Object.entries(a.args || {})
      .map(([k, v]) => `${this.esc(k)}: <code>${this.esc(String(v).slice(0, 240))}</code>`)
      .join(' · ');
    const approval = meta.approval_id && needsApproval
      ? `<div class="toolcontrols"><b class="tool-label">Подтверждение человека</b><button class="btn primary" style="padding:6px 11px;font-size:12px" ${SparkSec.ev("click","App.approveTool",[meta.approval_id])}>Разрешить</button><button class="btn" style="padding:6px 11px;font-size:12px" ${SparkSec.ev("click","App.rejectTool",[meta.approval_id])}>Отменить</button></div>` : '';
    const retry = meta.retryable && meta.retry_id
      ? `<div class="toolcontrols"><b class="tool-label">Ошибка узла</b><button class="btn primary" style="padding:6px 11px;font-size:12px" ${SparkSec.ev("click","App.retryTool",[meta.retry_id])}>Повторить узел</button><button class="btn" style="padding:6px 11px;font-size:12px" ${SparkSec.ev("click","App.continueTool",[meta.retry_id])}>Оставить ошибку</button></div>` : '';
    const decision = meta.approval_decision ? `<div class="toolmeta">Подтверждение: ${this.esc(meta.approval_decision)}</div>` : '';
    const provider = meta.provider ? `<div class="toolmeta">Источник: ${this.esc(meta.provider)}${meta.count ? ` · результатов: ${this.esc(meta.count)}` : ''}</div>` : '';
    const providers = meta.providers_checked ? `<div class="toolmeta">Проверены: ${this.esc(meta.providers_checked.join(', '))}</div>` : '';
    const result = a.text ? `<div class="tool-label">${a.ok ? 'Результат' : 'Ошибка'}</div><div class="toolout">${this.esc(String(a.text).slice(0, 1800))}</div>` : '';
    const media = this.mediaHtml(meta);
    const online = (meta.online_music || meta.media_kind === 'music') ? this.musicOnlineHtml(meta) : this.onlineHtml(meta);
    const registration = this.registrationHtml(meta);
    const image = this.imageGenerationHtml(meta);
    return `<details class="toolbox ${pending ? 'pending' : (a.ok ? 'ok' : 'fail')}" ${pending || approval || retry || media || online || registration || image ? 'open' : ''}${meta.approval_id ? ` data-approval-id="${this.esc(meta.approval_id)}"` : ''}${meta.retry_id ? ` data-retry-id="${this.esc(meta.retry_id)}"` : ''}>
      <summary class="toolhead"><span class="toolspin">${icon}</span><b>${this.esc(this.toolTitle(a.name))}</b><span class="toolname">${this.esc(a.name)}</span><span class="toolstate">${state}</span></summary>
      <div class="toolbody"><div class="tool-label">Аргументы</div><div class="toolargs">${args || '<i>без аргументов</i>'}</div>${result}${media}${online}${registration}${image}${provider}${providers}${decision}${approval}${retry}</div>
    </details>`;
  },

  renderActions(actions) {
    if (!actions || !actions.length) return '';
    const open = actions.some(a => a.pending || a.meta?.approval_required || a.meta?.retryable);
    return `<details class="agent-actions" aria-label="Действия агента" ${open ? 'open' : ''}>
      <summary class="actions-summary">Действия агента <span>${actions.length}</span></summary>
      <div class="actions-body">${actions.map(a => this.actionHtml(a)).join('')}</div>
    </details>`;
  },

  renderFileArtifacts(files) {
    if (!Array.isArray(files) || !files.length) return '';
    const cards = files.map(f => {
      const id = String(f?.id || '').toLowerCase();
      const name = String(f?.name || 'Вложение');
      const rawExt = String(f?.ext || name.match(/[.][^.]+$/)?.[0] || '').toLowerCase();
      let kind = String(f?.kind || 'other');
      if (kind === 'other' && /[.](png|jpe?g|gif|webp|bmp)$/.test(rawExt)) kind = 'image';
      if (kind === 'other' && /[.](wav|mp3|ogg|opus|flac|aac|m4a|aiff?)$/.test(rawExt)) kind = 'audio';
      const labels = {image: 'Изображение', audio: 'Аудио', pdf: 'PDF', office: 'Документ', text: 'Текст / код', other: 'Файл'};
      const size = Number.isSafeInteger(f?.size) && f.size >= 0 ? this.fmtSize(f.size) : '';
      const previewUrl = this.fileUrl(id, 'preview');
      const contentUrl = this.fileUrl(id, 'content');
      const downloadUrl = this.fileUrl(id, 'download');
      const previewable = ['text', 'pdf', 'office'].includes(kind) && previewUrl;
      const controls = `${previewable ? `<button class="btn sm" ${SparkSec.ev("click","App.openArtifact",[id])}>Просмотр</button>` : ''}${downloadUrl ? `<a class="btn sm" href="${downloadUrl}" download>Скачать</a>` : ''}`;
      let media = '';
      if (kind === 'image' && contentUrl) {
        media = `<button class="artifact-thumb" ${SparkSec.ev("click","App.openArtifact",[id])} aria-label="Открыть ${this.esc(name)}"><img src="${contentUrl}" alt="${this.esc(name)}" loading="lazy"></button>`;
      } else if (kind === 'audio' && contentUrl) {
        media = `<audio class="artifact-audio" controls preload="none" src="${contentUrl}">Ваш браузер не поддерживает аудио.</audio>`;
      }
      return `<article class="artifact-card"><div class="artifact-head"><span class="artifact-kind">${this.esc(labels[kind] || 'Файл')}</span><div class="artifact-info"><b title="${this.esc(name)}">${this.esc(name)}</b><span>${this.esc(rawExt ? rawExt.slice(1).toUpperCase() : kind)}${size ? ' · ' + this.esc(size) : ''}</span></div><div class="artifact-controls">${controls}</div></div>${media}</article>`;
    }).join('');
    return `<div class="files-row artifacts-row" aria-label="Вложения сообщения">${cards}</div>`;
  },

  async openArtifact(fileId) {
    const id = String(fileId || '').toLowerCase();
    const previewUrl = this.fileUrl(id, 'preview');
    const downloadUrl = this.fileUrl(id, 'download');
    if (!previewUrl) { this.toast('Не удалось открыть вложение', 'err'); return; }
    const overlay = $('#artifactOverlay');
    const title = $('#artifactTitle');
    const body = $('#artifactBody');
    const download = $('#artifactDownload');
    title.textContent = 'Предпросмотр вложения';
    download.href = downloadUrl;
    body.innerHTML = SparkSec.sanitize('<div class="artifact-loading">Подготавливаю предпросмотр…</div>');
    overlay.classList.remove('hidden');
    try {
      const data = await this.api(previewUrl);
      title.textContent = data.name || 'Предпросмотр вложения';
      if (data.kind === 'image') {
        const src = this.fileUrl(id, 'content');
        body.innerHTML = SparkSec.sanitize(`<img class="artifact-large-image" src="${src}" alt="${this.esc(data.name || '')}">`);
      } else if (data.kind === 'audio') {
        const src = this.fileUrl(id, 'content');
        body.innerHTML = SparkSec.sanitize(`<audio class="artifact-large-audio" controls preload="metadata" src="${src}">Ваш браузер не поддерживает аудио.</audio>`);
      } else if (typeof data.text === 'string') {
        body.innerHTML = SparkSec.sanitize(`${data.truncated ? '<div class="artifact-note">Показана только часть извлечённого текста.</div>' : ''}<pre class="artifact-text">${this.esc(data.text || 'В этом файле не найден текст.')}</pre>`);
      } else {
        body.innerHTML = SparkSec.sanitize(`<div class="artifact-note">${this.esc(data.preview_note || 'Предпросмотр для этого формата недоступен. Можно скачать оригинал.')}</div>`);
      }
    } catch (e) {
      body.innerHTML = SparkSec.sanitize(`<div class="artifact-note error">Не удалось открыть файл: ${this.esc(e.message)}</div>`);
    }
  },

  closeArtifact() {
    const overlay = $('#artifactOverlay');
    overlay?.classList.add('hidden');
    const body = $('#artifactBody');
    if (body) body.innerHTML = SparkSec.sanitize('');
  },

  msgHtml(m, idx) {
    const isUser = m.role === 'user';
    const t = m.t ? new Date(m.t * 1000).toLocaleTimeString('ru-RU', {hour: '2-digit', minute: '2-digit'}) : '';
    const files = this.renderFileArtifacts(m.files || []);
    // ── СКОРОСТЬ ОТВЕТА: «8 с · 47 симв.» человеку ничего не говорит ─────
    // Владелец 05.12.2026 первым делом спросил «может, мощности не хватает?».
    // Ответ на этот вопрос — в скорости: 2–5 симв./с на процессоре и
    // 30+ на видеокарте. Показываем, чтобы человек видел, что происходит,
    // и мог сравнить с ожиданием, а не гадать.
    let stats = '';
    if (m.stats) {
      const sec = Number(m.stats.sec || 0), ch = Number(m.stats.chars || 0);
      const sp = (sec > 0.3 && ch > 0) ? Math.max(1, Math.round(ch / sec)) : 0;
      const speed = sp ? ` · <b>${sp} симв./с</b>` : '';
      const hint = sp && ch > 40 && sp < 6
        ? ' <span title="Это нормально для процессора без видеокарты">процессор</span>'
        : '';
      stats = `<div class="stats">${sec ? sec + ' с · ' : ''}${ch ? ch + ' симв.' : ''}${speed}${hint}</div>`;
    }
    return `
      <div class="msg ${isUser ? 'user' : 'bot'}" data-idx="${idx}">
        <div class="av">${isUser
          ? 'Вы'
          : '<svg width="17" height="17" viewBox="0 0 64 64" fill="none"><path d="M32 4l5.2 19.4L56 32l-18.8 8.6L32 60l-5.2-19.4L8 32l18.8-8.6L32 4z" fill="#fff"/><circle cx="32" cy="32" r="6" fill="#7c5cff"/></svg>'}</div>
        <div class="body">
          <div class="who">${isUser ? 'Вы' : 'Spark'} <time>${t}</time></div>
          ${files}
          ${!isUser ? this.renderActions(m.actions || []) : ''}
          <div class="content">${isUser ? this.md(m.content)
            : (m.not_ready
                ? `<div class="notready"><b>Нужна модель.</b><br>${this.md(m.content, true)}
                   <br><button ${SparkSec.ev("click","App.view",['models'])}>Открыть менеджер моделей</button></div>`
                : (m.error
                    ? `<div class="notready"><b>Не получилось ответить.</b><br>${this.md(m.content, true)}</div>`
                    : this.md(m.content, true)))}</div>
          ${stats}
          ${!isUser ? `<div class="msg-actions" style="opacity:1">
            <button ${SparkSec.ev("click","App.copyMsg",[idx])}><svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg> Копировать</button>
            <button ${SparkSec.ev("click","App.regenerate",[idx])}><svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M23 4v6h-6M1 20v-6h6"/><path d="M3.5 9a9 9 0 0 1 14.9-3.4L23 10M1 14l4.6 4.4A9 9 0 0 0 20.5 15"/></svg> Заново</button>
          </div>` : ''}
        </div>
      </div>`;
  },

  copyMsg(idx) {
    const m = this.state.chat?.messages[idx];
    if (!m) return;
    navigator.clipboard?.writeText(m.content).then(
      () => this.toast('Скопировано', 'ok'),
      () => this.toast('Не удалось скопировать'));
  },

  regenerate(idx) {
    if (this.state.generating) return;
    const c = this.state.chat;
    if (!c || !c.messages[idx]) return;
    this.askWs({text: '', files: [], regenerate: true});
  },

  /* ── markdown-рендер (без внешних библиотек) ─────────────── */
  md(src, blocks = true) {
    if (!src) return '';
    const stash = [];
    const keep = (html) => { stash.push(html); return `\u0000${stash.length - 1}\u0000`; };

    let s = String(src);
    // блоки кода
    s = s.replace(/```([\w+-]*)\n?([\s\S]*?)(?:```|$)/g, (_, lang, code) => {
      const l = (lang || '').trim() || 'code';
      return keep(`<pre><div class="hd"><span>${this.esc(l)}</span><button ${SparkSec.ev("click","App.copyCode",[{$sparkos:'element'}])}>Копировать</button></div><code>${this.esc(code.replace(/\n$/, ''))}</code></pre>`);
    });
    s = s.replace(/`([^`\n]+)`/g, (_, c) => keep(`<code>${this.esc(c)}</code>`));
    // Escape every remaining raw HTML tag exactly once. Code blocks/inline
    // code were already escaped into the stash above.
    s = this.esc(s);

    // таблицы
    s = s.replace(/((?:^\|.*\|\s*$\n?)+)/gm, (tbl) => {
      const rows = tbl.trim().split('\n').map(r => r.replace(/^\||\|$/g, '').split('|').map(c => c.trim()));
      if (rows.length < 2) return tbl;
      const body = rows.filter((r, i) => i !== 1);
      const head = body.shift();
      return keep(`<table><thead><tr>${head.map(c => `<th>${this.inline(c)}</th>`).join('')}</tr></thead>
        <tbody>${body.map(r => `<tr>${r.map(c => `<td>${this.inline(c)}</td>`).join('')}</tr>`).join('')}</tbody></table>`);
    });

    // заголовки, цитаты, правила
    s = s.replace(/^(#{1,6})\s+(.+)$/gm, (_, h, t) => {
      const lvl = Math.min(h.length + 1, 4);
      return `<h${lvl}>${t}</h${lvl}>`;
    })
      .replace(/^&gt;\s?(.+)$/gm, '<blockquote>$1</blockquote>')
      .replace(/^(?:---+|\*\*\*+)$/gm, '<hr>');

    // списки: группируем последовательные строки
    s = s.replace(/(?:^(?:\s*[-*•]|\s*\d+\.)\s+.+$\n?)+/gm, (group) => {
      const items = group.trim().split('\n').map(line => {
        const m = line.match(/^\s*(?:[-*•]|(\d+)\.)\s+(.*)$/);
        return m ? `<li>${this.inline(m[2])}</li>` : '';
      }).join('');
      const ordered = /^\s*\d+\./.test(group.trim());
      return group.includes('\n') || ordered ? `<${ordered ? 'ol' : 'ul'}>${items}</${ordered ? 'ol' : 'ul'}>` : group;
    });

    s = s.replace(/\*\*([^*\n]+)\*\*/g, '<b>$1</b>')
      .replace(/(^|[\s(])\*([^*\n]+)\*/g, '$1<i>$2</i>')
      .replace(/(^|[\s(])_([^_\n]+)_(?=$|[\s.,;:!?)…])/g, '$1<i>$2</i>')
      .replace(/~~([^~\n]+)~~/g, '<s>$1</s>')
      .replace(/(https?:\/\/[^\s<]+[^\s<.,;:!?)])/g, '<a href="$1" target="_blank" rel="noopener">$1</a>');

    // абзацы и переносы
    const parts = s.split(/\n{2,}/).map(p => {
      p = p.trim();
      if (!p) return '';
      if (/^<(h\d|ul|ol|pre|table|blockquote|hr)/.test(p) || /^\u0000\d+\u0000$/.test(p)) return p;
      return `<p>${p.replace(/\n/g, '<br>')}</p>`;
    });
    s = parts.join('\n');

    s = s.replace(/\u0000(\d+)\u0000/g, (_, i) => stash[+i]);
    return s;
  },

  inline(html) {
    // Input has already been escaped by md(); do not double-escape entities.
    return String(html)
      .replace(/\*\*([^*]+)\*\*/g, '<b>$1</b>')
      .replace(/`([^`]+)`/g, '<code>$1</code>');
  },

  postRender(root) { /* место для будущих пост-обработок */ },

  scrollBottom() {
    const st = $('#stream');
    requestAnimationFrame(() => { st.scrollTop = st.scrollHeight; });
  },

  /* ── приём файла ──────────────────────────────────────────── */
  openFilePicker() {
    const ov = $('#pickOverlay');
    if (!ov) { $('#fileinput').click(); return; }
    ov.classList.remove('hidden');
    const card = $('#pickCard');
    // подсветка карточки при перетаскивании файла НА неё
    card.ondragover = (e) => { e.preventDefault(); card.classList.add('over'); };
    card.ondragleave = () => card.classList.remove('over');
    card.ondrop = (e) => {
      e.preventDefault(); card.classList.remove('over');
      if (e.dataTransfer?.files?.length) { this.closeFilePicker(); this.pickFiles(e.dataTransfer.files); }
    };
  },

  closeFilePicker() {
    $('#pickOverlay')?.classList.add('hidden');
  },

  /* ── вложения ─────────────────────────────────────────────── */
  async pickFiles(fileList) {
    for (const f of Array.from(fileList)) {
      this.toast(`Загружаю ${f.name}…`);
      try {
        const fd = new FormData();
        fd.append('file', f);
        const r = await SparkSec.fetch('/api/upload', {method: 'POST', body: fd});
        if (!r.ok) throw new Error((await r.json()).error || 'ошибка');
        const meta = await r.json();
        this.state.files.push(meta);
        if (meta.note) this.toast(meta.note);
        else if (meta.chars) this.toast(`Файл готов: ${meta.chars.toLocaleString('ru-RU')} символов`, 'ok');
        else this.toast('Файл прикреплён', 'ok');
      } catch (e) {
        this.toast('Не удалось загрузить: ' + e.message, 'err');
      }
    }
    this.renderAtts();
    $('#sendBtn').disabled = !$('#input').value.trim() && !this.state.files.length;
  },

  renderAtts() {
    $('#atts').innerHTML = SparkSec.sanitize(this.state.files.map((f, i) => `
      <span class="att">
        <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="color:#8f9bb8"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><path d="M14 2v6h6"/></svg>
        <span class="nm">${this.esc(f.name)}</span>
        <span class="sz">${this.fmtSize(f.size)}${f.chars ? (f.chars >= 1000 ? ' · ' + Math.round(f.chars / 1000) + 'т.зн.' : ' · ' + f.chars + ' зн.') : ''}</span>
        ${['image', 'pdf'].includes(f.kind) ? `<button class="att-ocr" ${SparkSec.ev("click","App.runOcrIdx",[i])} title="Распознать текст локально">OCR</button>` : ''}
        <button class="x" ${SparkSec.ev("click","App.removeAtt",[i])}>
          <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6"><path d="M6 6l12 12M18 6L6 18"/></svg>
        </button>
      </span>`).join(''));
  },

  async runOcrIdx(index) {
    const file = (this.state.files || [])[index];
    if (file) await this.runOcr(file.id, file.name || 'OCR');
  },

  async runOcr(fileId, name = 'OCR') {
    if (!fileId) return;
    const box = $('#ocrPreview'), title = $('#ocrPreviewTitle'), text = $('#ocrPreviewText');
    title.textContent = 'OCR · ' + name;
    text.textContent = 'Распознаю локально…';
    box.classList.remove('hidden');
    try {
      const data = await this.api('/api/files/' + encodeURIComponent(fileId) + '/ocr', {method: 'POST'});
      const result = data.result || {};
      text.textContent = result.text || data.message || result.reason || 'Текст не найден.';
      this.toast(result.ok ? 'OCR готов' : (data.message || 'OCR недоступен'), result.ok ? 'ok' : 'warn');
    } catch (e) {
      text.textContent = 'OCR не запустился: ' + e.message;
      this.toast('OCR не запустился: ' + e.message, 'err');
    }
  },

  closeOcrPreview() {
    $('#ocrPreview')?.classList.add('hidden');
  },

  removeAtt(i) {
    this.state.files.splice(i, 1);
    this.renderAtts();
    $('#sendBtn').disabled = !$('#input').value.trim() && !this.state.files.length;
  },

  /* ── отправка и стриминг ─────────────────────────────────── */
  async send() {
    if (this.state.generating) return;
    const text = $('#input').value.trim();
    const files = this.state.files;
    if (!text && !files.length) return;
    // ── ПЕРЕД ВОПРОСОМ — СКАЗАТЬ О МОДЕЛИ ────────────────────────────────
    // Если модель не готова, человек не должен узнать об этом ПОСЛЕ
    // отправки: он видел пустое окно и не понимал, что произошло. Лучше
    // остановить его здесь и объяснить, что нажать — одна строка и кнопка.
    const st = this.state.status;
    if (st && !st.ready) {
      const anyDl = st.models_downloaded > 0;
      this.toast(anyDl
        ? 'Сначала подключите модель: «Модели» → «Использовать»'
        : 'Сначала скачайте модель — раздел «Модели» слева', 'err');
      this.view('models');
      return;
    }
    $('#input').value = '';
    $('#input').style.height = 'auto';
    this.state.files = [];
    this.renderAtts();
    $('#sendBtn').disabled = true;
    await this.askWs({text, files: files.map(f => ({id: f.id, name: f.name, kind: f.kind, ext: f.ext, size: f.size}))});
  },

  wsConnect() {
    if (this.state.ws && this.state.ws.readyState === 1) return Promise.resolve(this.state.ws);
    const proto = location.protocol === 'https:' ? 'wss' : 'ws';
    if (!SparkSec.sessionToken) throw new Error('Нет session token; откройте страницу через SparkOS server');
    const ws = new WebSocket(`${proto}://${location.host}/ws/chat`, `sparkos.${SparkSec.sessionToken}`);
    this.state.ws = ws;
    return new Promise((res, rej) => {
      // ── ТАЙМАУТ ────────────────────────────────────────────────────────
      // Раньше промис ждал открытия БЕСКОНЕЧНО: если сеть ушла в никуда (не
      // отказ, а «тишина»), окно навсегда оставалось в состоянии «думаю».
      // Человек видел «чат упал» и мог только перезагружать компьютер.
      const t = setTimeout(() => {
        try { ws.close(); } catch (e) {}
        rej(new Error('сервер не ответил за 8 секунд'));
      }, 8000);
      ws.onopen = () => { clearTimeout(t); res(ws); };
      ws.onerror = () => { clearTimeout(t); rej(new Error('нет связи с сервером')); };
    });
  },

  /* ── восстановление после обрыва ────────────────────────────────────
     Причина «упал чат»: WebSocket обрывается (сервер перезапустился,
     ноутбук уснул, сеть мигнула), а переподключения НЕ БЫЛО ВООБЩЕ.
     Люди видели мёртвое окно и перезагружали компьютер.
     Теперь: до 6 попыток с растущей паузой, с явным сообщением человеку,
     и только потом — честная ошибка с кнопкой «Повторить». */
  async wsEnsure(retries = 6) {
    let delay = 500;
    for (let i = 0; i < retries; i++) {
      try {
        const ws = await this.wsConnect();
        if (i > 0) this.toast('Связь восстановлена', 'ok');
        return ws;
      } catch (e) {
        if (i === 0) this.toast('Связь с ядром пропала — переподключаюсь…');
        await new Promise(r => setTimeout(r, delay));
        delay = Math.min(delay * 2, 5000);
      }
    }
    return null;
  },

  /* ── ЗАПАСНОЙ ПУТЬ БЕЗ WEBSOCKET ─────────────────────────────────────
     Если живой канал не поднимается (в системе нет websockets, соединение
     режет прокси, порт занят кем-то ещё), человек не должен остаться с
     тишиной. Отправляем вопрос обычным HTTP-запросом и ждём полный ответ.

     Медленнее и без «печатания» по буквам — но ЛУЧШЕ, ЧЕМ НИЧЕГО.
     Ровно эту тишину владелец видел 05.12.2026 и не мог понять, в чём дело. */
  async askHttp(text, files) {
    const st = this.state;
    const runToken = st.runToken;
    st.activeActions = [];
    st.lastTool = null;
    st.generating = true;
    this.toast('Живой канал недоступен — спрашиваю обычным способом (чуть медленнее)');
    try {
      const d = await this.api('/api/chat/simple', {
        method: 'POST',
        body: JSON.stringify({chat_id: st.chatId, text, files}),
      });
      if (runToken !== this.state.runToken) return;
      if (d.error) {
        this.toast('Модель ответить не смогла: ' + d.error, 'err');
      }
      if (d.chat) {
        st.chat = d.chat;
        this.renderMessages();
      }
      const canonical = [...(st.chat?.messages || [])].reverse().find(m => m.role === 'assistant');
      // Сервер уже сохранил action group в сообщении. Не проигрываем тот же
      // журнал второй раз поверх него после HTTP-ответа.
      if (!canonical?.actions?.length) {
        for (const ev of (d.events || [])) {
          if (ev.type === 'tool_call') this.showToolCall(ev);
          else if (ev.type === 'tool_result') this.showToolResult(ev);
          else if (ev.type === 'plan') this.showPlan(ev);
        }
      }
      const last = [...(st.chat?.messages || [])].reverse().find(m => m.role === 'assistant');
      if (last && !last.actions?.length && this.state.activeActions.length) last.actions = JSON.parse(JSON.stringify(this.state.activeActions));
      this.loadChats($('#q') ? $('#q').value.trim() : '');
    } catch (e) {
      this.renderFatal('Не удалось получить ответ',
        'Вопрос не дошёл до модели. Проверьте, что ноутбук не спит, и нажмите «Повторить». ' +
        'Если повторяется — перезагрузите компьютер.');
    } finally {
      this.finishGen();
    }
  },

  async askWs({text, files = [], regenerate = false}) {
    files = files.map(file => ({id: file.id}));
    const runToken = ++this.state.runToken;
    this.state.activeActions = [];
    this.state.lastTool = null;
    if (!this.state.chatId) {
      const c = await this.api('/api/chats', {method: 'POST'});
      if (runToken !== this.state.runToken) return;
      this.state.chatId = c.id;
      this.state.chat = c;
    }
    // Передаём ID и публичные метаданные, но не путь/текст; сервер сверяет файл по ID.
    let ws = await this.wsEnsure();
    if (runToken !== this.state.runToken) return;
    if (!ws) {
      // Живой канал не поднялся — не сдаёмся, спрашиваем обычным запросом.
      // Тишина в чате недопустима: это ровно то, на что жаловался владелец.
      await this.askHttp(text, files);
      return;
    }

    this.state.generating = true;
    $('#stopWrap').classList.remove('hidden');
    $('#messages').innerHTML = SparkSec.sanitize('');
    $('#heroHolder').innerHTML = SparkSec.sanitize('');

    // оптимистичная отрисовка на копии — сервер пришлёт каноническую историю
    const c = this.state.chat ? JSON.parse(JSON.stringify(this.state.chat)) : null;
    this.state.chat = c;
    if (!regenerate && c) {
      c.messages.push({role: 'user', content: text, files, t: Date.now() / 1000});
    } else if (regenerate && c) {
      while (c.messages.length && c.messages[c.messages.length - 1].role === 'assistant') c.messages.pop();
    }
    c && c.messages.push({role: 'assistant', content: '', actions: [], t: Date.now() / 1000});
    this.renderMessages();
    const stream = $('#stream');
    stream.scrollTop = stream.scrollHeight;

    const lastEl = () => $('#messages').lastElementChild?.querySelector('.content');
    if (lastEl()) lastEl().innerHTML = SparkSec.sanitize(`<span class="thinking"><i></i><i></i><i></i>&nbsp;думаю…</span>`);

    let acc = '';
    let first = true;

    const onToken = (t) => {
      acc += t;
      const el = lastEl();
      if (el) {
        el.innerHTML = SparkSec.sanitize(this.md(acc, true) + '<span class="cursor"></span>');
      }
      const s = $('#stream');
      if (s.scrollHeight - s.scrollTop - s.clientHeight < 140) s.scrollTop = s.scrollHeight;
    };

    ws.onmessage = (ev) => {
      if (runToken !== this.state.runToken) return;
      const d = JSON.parse(ev.data);
      if (d.type === 'token') { first = false; onToken(d.t); }
      else if (d.type === 'memory') { this.showMemoryNote(d.text); }
      else if (d.type === 'step') { this.state.agentStep = d; }
      else if (d.type === 'plan') { this.showPlan(d); }
      else if (d.type === 'continuity') { this.showContinuity(d); }
      else if (d.type === 'graph') { this.state.agentGraph = d.nodes || []; }
      else if (d.type === 'tool_call') { this.showToolCall(d); }
      else if (d.type === 'tool_result') { this.showToolResult(d); }
      else if (d.type === 'approval_wait') { this.toast('Ожидается решение по опасному действию'); }
      else if (d.type === 'retry_wait') { this.toast('Узел завершился ошибкой — можно повторить только его'); }
      else if (d.type === 'done') {
        this.finishGen();
        if (d.chat) {
          // Сервер хранит канонический текст, а короткий журнал действий
          // уже собран в этом ответе. Прикрепляем его перед перерисовкой,
          // чтобы действия остались НАД ответом, а не исчезли или не ушли
          // в следующий чат.
          const last = [...(d.chat.messages || [])].reverse().find(m => m.role === 'assistant');
          if (last && this.state.activeActions.length) last.actions = JSON.parse(JSON.stringify(this.state.activeActions));
          this.state.chat = d.chat;
          this.renderMessages();
        }
        this.loadChats($('#q').value.trim());
        $('#topTitle').textContent = this.state.chat?.title || 'Чат';
      }
      else if (d.type === 'error') {
        // ── НИКОГДА НЕ ОСТАВЛЯТЬ ПУСТОЕ ОКНО ────────────────────────────
        // Раньше текст ошибки вставлялся только если на экране уже был
        // пузырь ответа. Если пузыря не было (например, чат не создался),
        // человек видел ровно ничего — «чат молчит». Теперь объяснение
        // гарантированно появляется: либо в пузыре, либо отдельной плашкой.
        this.finishGen();
        const html = d.not_ready
          ? `<div class="notready"><b>Нужна модель.</b><br>${this.esc(d.message)}
              <br><button ${SparkSec.ev("click","App.view",['models'])}>Открыть менеджер моделей</button></div>`
          : `<div class="notready"><b>${d.recoverable ? 'Движок восстанавливается.' : 'Не получилось ответить.'}</b><br>${this.esc(d.message)}${d.recoverable ? '<br>История чата сохранена. Повторите запрос после восстановления.' : ''}</div>`;
        const el = lastEl();
        if (el) el.innerHTML = SparkSec.sanitize(html);
        else {
          const box = $('#messages');
          const d0 = document.createElement('div');
          d0.className = 'msg bot';
          d0.innerHTML = SparkSec.sanitize(`<div class="avatar">…</div><div class="body">${html}</div>`);
          box.appendChild(d0);
        }
        this.toast(d.not_ready ? 'Модель не подключена' : 'Ошибка генерации', 'err');
      }
    };
    ws.onclose = () => {
      if (this.state.generating) {
        this.finishGen();
        this.toast('Связь прервалась — ответ мог не дойти до конца', 'err');
      }
    };

    ws.send(JSON.stringify({action: 'chat', chat_id: this.state.chatId, text, files, regenerate}));
  },

  // ── инструменты: человек должен видеть, ЧТО система делает ──────────────
  toolTitle(name) {
    const map = {
      list_dir: 'Смотрит папку', read_file: 'Читает файл',
      document: 'Читает документ', search: 'Ищет на диске',
      system_info: 'Смотрит систему', analyze_image: 'Разбирает изображение',
      system_admin: 'Обслуживает систему', mount_storage: 'Подключает накопитель', storage: 'Ищет съёмный диск',
      media_search: 'Ищет видео', media_open: 'Открывает видео',
      music_search: 'Ищет музыку', music_open: 'Открывает музыку',
      media_online_search: 'Ищет онлайн-источники', media_online_open: 'Готовит открытие источника',
      music_online_search: 'Ищет online-музыку', music_online_open: 'Готовит открытие музыки',
      generate_image: 'Ставит генерацию изображения', image_backend_status: 'Проверяет image-backend',
      image_model_install: 'Запрашивает image-модель', ocr: 'Распознаёт OCR',
      registration_start: 'Готовит регистрацию', registration_list: 'Показывает регистрации',
      registration_open: 'Открывает сайт для регистрации', registration_cancel: 'Отменяет черновик',
      write_file: 'Пишет файл', make_document: 'Создаёт документ',
      run_script: 'Выполняет скрипт', bash: 'Выполняет Bash', run_command: 'Выполняет команду',
      request_install: 'Просит установить', web_fetch: 'Открывает страницу',
      web_search: 'Ищет в интернете',
    };
    return map[name] || name;
  },

  showMemoryNote(text) {
    // Уведомление тоже относится к текущему ответу: не оставляем его
    // отдельным ребёнком #stream, иначе оно переживает смену чата.
    const host = this._actionHost();
    const el = document.createElement('div');
    el.className = 'memnote';
    el.textContent = '🧠 запомнил: ' + text;
    host.prepend(el);
    $('#stream').scrollTop = $('#stream').scrollHeight;
  },

  async loadPendingApprovals() {
    try {
      const d = await this.api('/api/tools/approvals');
      for (const r of (d.requests || [])) {
        if (r.status !== 'pending' || !r.resumable || r.chat_id !== this.state.chatId) continue;
        if (document.querySelector(`[data-approval-id="${CSS.escape(r.id)}"]`)) continue;
        this.showToolCall({name: r.name, args: {preview: r.preview || ''}});
        const meta = r.kind === 'retry'
          ? {retryable: true, retry_id: r.id}
          : {approval_required: true, approval_id: r.id};
        this.showToolResult({ok: false, text: 'Ожидает решения после перезапуска.\n' + (r.preview || ''), meta});
      }
    } catch (e) { /* сервер может быть ещё на запуске */ }
  },

  _actionHost() {
    const msg = $('#messages')?.lastElementChild;
    if (!msg || !msg.classList.contains('bot')) return $('#messages');
    let group = msg.querySelector('.agent-actions');
    if (!group) {
      group = document.createElement('details');
      group.className = 'agent-actions';
      group.open = true;
      group.innerHTML = SparkSec.sanitize('<summary class="actions-summary">Действия агента <span>0</span></summary><div class="actions-body"></div>');
      const content = msg.querySelector('.content');
      if (content) content.before(group);
      else msg.querySelector('.body')?.appendChild(group);
    }
    return group.querySelector('.actions-body') || group;
  },

  _updateActionGroup() {
    const group = $('#messages')?.lastElementChild?.querySelector('.agent-actions');
    if (!group) return;
    const count = group.querySelector('.actions-body')?.children.length || this.state.activeActions.length;
    const badge = group.querySelector('.actions-summary span');
    if (badge) badge.textContent = count;
    group.open = this.state.activeActions.some(a => a.pending || a.meta?.approval_required || a.meta?.retryable);
  },

  _rememberActionCall(d) {
    const action = {id: d.action_id || ('action-' + Math.random().toString(16).slice(2)), name: d.name, args: d.args || {}, pending: true, ok: false, text: '', meta: {}};
    this.state.activeActions.push(action);
    return action;
  },

  _rememberActionResult(d) {
    let action = [...this.state.activeActions].reverse().find(a =>
      a.pending && (d.action_id ? a.id === d.action_id : a.name === d.name));
    if (!action) {
      action = {id: d.action_id || ('action-' + Math.random().toString(16).slice(2)), name: d.name, args: d.args || {}, pending: false};
      this.state.activeActions.push(action);
    }
    action.pending = false;
    action.ok = !!d.ok;
    action.text = d.text || '';
    action.meta = d.meta || {};
    return action;
  },

  showToolCall(d) {
    const action = this._rememberActionCall(d);
    const host = this._actionHost();
    const box = document.createElement('div');
    box.innerHTML = SparkSec.sanitize(this.actionHtml(action));
    const details = box.firstElementChild;
    if (details) host.appendChild(details);
    this.state.lastTool = details || null;
    this._updateActionGroup();
    $('#stream').scrollTop = $('#stream').scrollHeight;
  },

  showToolResult(d) {
    const action = this._rememberActionResult(d);
    const old = this.state.lastTool;
    // Перерисовываем только карточку текущего действия. Это сохраняет её
    // внутри текущего пузыря и не позволяет ей «прилипнуть» к новому чату.
    if (old && old.parentNode) {
      const holder = document.createElement('div');
      holder.innerHTML = SparkSec.sanitize(this.actionHtml(action));
      const fresh = holder.firstElementChild;
      if (fresh) old.replaceWith(fresh);
      this.state.lastTool = fresh || null;
    } else {
      const host = this._actionHost();
      const holder = document.createElement('div');
      holder.innerHTML = SparkSec.sanitize(this.actionHtml(action));
      this.state.lastTool = holder.firstElementChild || null;
      if (this.state.lastTool) host.appendChild(this.state.lastTool);
    }
    $('#stream').scrollTop = $('#stream').scrollHeight;
    if (!action.meta?.approval_required && !action.meta?.retryable) this.state.lastTool = null;
    this._updateActionGroup();
  },

  applyApprovalResume(r) {
    if (r.chat) {
      this.state.chat = r.chat;
      this.renderMessages();
    }
    const last = [...(this.state.chat?.messages || [])].reverse().find(m => m.role === 'assistant');
    // Продолжение уже записывает каноническую группу в сообщение. События
    // нужны только для старого/минимального сервера, который её не вернул.
    if (!last?.actions?.length) {
      for (const ev of (r.events || [])) {
        if (ev.type === 'tool_call') this.showToolCall(ev);
        else if (ev.type === 'tool_result') this.showToolResult(ev);
        else if (ev.type === 'plan') this.showPlan(ev);
        else if (ev.type === 'graph') this.state.agentGraph = ev.nodes || [];
      }
      if (last && this.state.activeActions.length) last.actions = JSON.parse(JSON.stringify(this.state.activeActions));
    }
    this.loadChats($('#q') ? $('#q').value.trim() : '');
  },

  _markActionDecision(id, r, kind = 'approval') {
    const action = [...this.state.activeActions].reverse().find(a => {
      const meta = a.meta || {};
      return kind === 'approval' ? meta.approval_id === id : meta.retry_id === id;
    });
    if (!action) return;
    action.pending = false;
    action.ok = !!r.ok;
    action.text = r.text || r.message || '';
    action.meta = {...(r.meta || {})};
    delete action.meta.approval_required;
    delete action.meta.approval_id;
    delete action.meta.retryable;
    delete action.meta.retry_id;
  },

  async approveTool(id) {
    try {
      const r = await this.api('/api/tools/approve', {method: 'POST', body: JSON.stringify({id})});
      this._markActionDecision(id, r, 'approval');
      const box = document.querySelector(`[data-approval-id="${CSS.escape(id)}"]`);
      if (box) {
        box.classList.toggle('ok', !!r.ok);
        box.classList.toggle('fail', !r.ok);
        const icon = box.querySelector('.toolspin'); if (icon) icon.textContent = r.ok ? '✓' : '✕';
        const out = document.createElement('div'); out.className = 'toolout';
        out.textContent = r.text || (r.ok ? 'Выполнено.' : 'Не выполнено.');
        box.appendChild(out);
        box.querySelectorAll('button').forEach(b => b.disabled = true);
      }
      this.applyApprovalResume(r);
      this.toast(r.ok ? (r.resumed ? 'Действие выполнено, агент продолжил работу' : 'Действие выполнено')
                      : 'Действие не выполнено', r.ok ? 'ok' : 'err');
    } catch (e) { this.toast(e.message, 'err'); }
  },

  async rejectTool(id) {
    try {
      const r = await this.api('/api/tools/reject', {method: 'POST', body: JSON.stringify({id})});
      this._markActionDecision(id, r, 'approval');
      const box = document.querySelector(`[data-approval-id="${CSS.escape(id)}"]`);
      if (box) {
        const out = document.createElement('div'); out.className = 'toolout';
        out.textContent = r.text || 'Действие отменено.'; box.appendChild(out);
        box.querySelectorAll('button').forEach(b => b.disabled = true);
      }
      this.applyApprovalResume(r);
      this.toast(r.resumed ? 'Действие отменено, агент продолжил работу' : 'Действие отменено');
    } catch (e) { this.toast(e.message, 'err'); }
  },

  async retryTool(id) {
    try {
      const r = await this.api('/api/tools/retry', {method: 'POST', body: JSON.stringify({id})});
      this._markActionDecision(id, r, 'retry');
      const box = document.querySelector(`[data-retry-id="${CSS.escape(id)}"]`);
      if (box) {
        box.classList.toggle('ok', !!r.ok);
        box.classList.toggle('fail', !r.ok);
        const icon = box.querySelector('.toolspin'); if (icon) icon.textContent = r.ok ? '✓' : '✕';
        const out = document.createElement('div'); out.className = 'toolout';
        out.textContent = r.text || 'Повтор завершён.'; box.appendChild(out);
        box.querySelectorAll('button').forEach(b => b.disabled = true);
      }
      this.applyApprovalResume(r);
      this.toast(r.ok ? 'Узел повторен, агент продолжил работу' : 'Повтор снова завершился ошибкой', r.ok ? 'ok' : 'err');
    } catch (e) { this.toast(e.message, 'err'); }
  },

  async continueTool(id) {
    try {
      const r = await this.api('/api/tools/continue', {method: 'POST', body: JSON.stringify({id})});
      this._markActionDecision(id, r, 'retry');
      const box = document.querySelector(`[data-retry-id="${CSS.escape(id)}"]`);
      if (box) {
        const out = document.createElement('div'); out.className = 'toolout';
        out.textContent = r.text || 'Продолжаю с ошибкой.'; box.appendChild(out);
        box.querySelectorAll('button').forEach(b => b.disabled = true);
      }
      this.applyApprovalResume(r);
      this.toast('Продолжаю с зафиксированной ошибкой');
    } catch (e) { this.toast(e.message, 'err'); }
  },

  showContinuity(d) {
    if (d.ok) {
      const status = d.status ? ` · ${d.status}` : '';
      this.toast('Состояние проекта сохранено' + status, 'ok');
    } else {
      this.toast('Checkpoint не сохранён: ' + (d.error || 'ошибка схемы'), 'err');
    }
  },

  showPlan(d) {
    const nodes = d.nodes || [];
    const host = this._actionHost();
    let box = host.querySelector('.agent-plan-live');
    if (!box) {
      box = document.createElement('details');
      box.className = 'toolbox agent-plan-live';
      box.open = true;
      host.appendChild(box);
    }
    const icon = {ok:'✓', error:'✕', skipped:'–', running:'●', pending:'…'};
    const active = nodes.some(n => ['running', 'pending'].includes(n.status));
    box.open = active;
    box.innerHTML = SparkSec.sanitize(`<summary class="toolhead"><span class="toolspin">${active ? '●' : '✓'}</span><b>План агента</b><span class="toolname">DAG · ${nodes.length} шагов</span><span class="toolstate">${active ? 'выполняется' : 'готово'}</span></summary>` +
      `<div class="toolbody"><div class="toolargs">${nodes.map(n =>
        `<span style="display:block;margin:3px 0;color:${n.status === 'error' ? '#f87171' : n.status === 'ok' ? '#6ee7b7' : '#cbd5e1'}">` +
        `${icon[n.status] || '…'} <b>${this.esc(n.id)}</b> · ${this.esc(n.tool)}${n.depends_on?.length ? ' ← ' + this.esc(n.depends_on.join(', ')) : ''}</span>`
      ).join('')}</div></div>`);
    $('#stream').scrollTop = $('#stream').scrollHeight;
  },

  finishGen() {
    this.state.generating = false;
    $('#stopWrap').classList.add('hidden');
    $$('.cursor').forEach(e => e.remove());
  },

  stop() {
    if (!this.state.generating) return;
    try { this.state.ws?.send(JSON.stringify({action: 'cancel'})); } catch (e) {}
    this.finishGen();
    this.toast('Генерация остановлена');
  },

  copyCode(btn) {
    const code = btn.closest('pre').querySelector('code').textContent;
    navigator.clipboard?.writeText(code).then(() => {
      btn.textContent = 'Скопировано ✓';
      setTimeout(() => (btn.textContent = 'Копировать'), 1500);
    });
  },

  /* ── виды ────────────────────────────────────────────────── */
  view(name) {
    $$('.panelview').forEach(v => v.classList.add('hidden'));
    const isChat = name === 'chat';
    $('#stream').style.display = isChat ? '' : 'none';
    $('#composerZone').style.display = isChat ? '' : 'none';
    $('#stopWrap').style.display = isChat ? '' : 'none';
    if (!isChat) $('#view-' + name).classList.remove('hidden');
    ['chat', 'net', 'models', 'media', 'sites', 'browser', 'memory', 'tasks', 'settings'].forEach(n =>
      $('#nav-' + n).classList.toggle('on', n === name));
    if (name === 'browser') this.initBrowser();
    if (name === 'net') this.loadNet();
    if (name === 'models') { this.loadModels(); this.loadImageGenStatus(); }
    if (name === 'media') { this.loadMedia(); this.loadMusic(); }
    if (name === 'sites') this.loadRegistrations();
    if (name === 'memory') this.loadMemory();
    if (name === 'tasks') this.loadTasks();
    if (name === 'settings') this.loadSettingsPanel();
  },

  /* ── внутренний браузер ─────────────────────────────────────
     Вкладки хранятся в state и в DOM. view('chat') только скрывает
     #view-browser, поэтому iframe и его история не уничтожаются.
     Внешний контент изолирован sandbox без allow-same-origin;
     для сайтов, запрещающих embedding, есть кнопка внешней вкладки.
     ──────────────────────────────────────────────────────────── */
  initBrowser() {
    if (this.state.browserInitialized) return;
    this.state.browserInitialized = true;
    const address = $('#browserAddress');
    if (!address) return;
    address.addEventListener('keydown', (event) => {
      if (event.key === 'Enter') { event.preventDefault(); this.browserNavigate(); }
    });
    $('#browserGo')?.addEventListener('click', () => this.browserNavigate());
    $('#browserNewTab')?.addEventListener('click', () => this.browserNewTab());
    $('#browserReload')?.addEventListener('click', () => this.browserReload());
    $('#browserExternal')?.addEventListener('click', () => this.browserExternal());
    if (!this.state.browserTabs.length) this.browserNewTab();
  },

  browserNewTab() {
    if (!this.state.browserInitialized) this.initBrowser();
    const tab = {id: ++this.state.browserSequence, url: '', title: 'Новая вкладка',
      frame: null, placeholder: null};
    this.state.browserTabs.push(tab);
    const host = $('#browserFrames');
    if (host) {
      const placeholder = document.createElement('div');
      placeholder.className = 'browser-frame browser-placeholder hidden';
      placeholder.textContent = 'Введите интернет-адрес выше и нажмите «Открыть».';
      host.appendChild(placeholder);
      tab.placeholder = placeholder;
    }
    this.renderBrowserTabs();
    this.browserSelectTab(tab.id);
    setTimeout(() => {
      if (this.state.browserActiveId === tab.id) $('#browserAddress')?.focus();
    }, 0);
    return tab.id;
  },

  renderBrowserTabs() {
    const bar = $('#browserTabs');
    if (!bar) return;
    bar.replaceChildren();
    for (const tab of this.state.browserTabs) {
      const item = document.createElement('div');
      item.className = 'browser-tab' + (tab.id === this.state.browserActiveId ? ' active' : '');
      const select = document.createElement('button');
      select.type = 'button';
      select.className = 'browser-tab-select';
      select.textContent = tab.title || tab.url || 'Новая вкладка';
      select.title = tab.url || 'Новая вкладка';
      select.addEventListener('click', () => this.browserSelectTab(tab.id));
      const close = document.createElement('button');
      close.type = 'button';
      close.className = 'browser-tab-close';
      close.textContent = '×';
      close.title = 'Закрыть эту вкладку';
      close.setAttribute('aria-label', 'Закрыть вкладку ' + select.textContent);
      close.addEventListener('click', (event) => {
        event.stopPropagation();
        this.browserCloseTab(tab.id);
      });
      item.append(select, close);
      bar.appendChild(item);
    }
  },

  browserSelectTab(id) {
    const tab = this.state.browserTabs.find(item => item.id === id);
    if (!tab) return;
    this.state.browserActiveId = id;
    for (const item of this.state.browserTabs) {
      const visible = item.id === id;
      item.frame?.classList.toggle('hidden', !visible);
      item.placeholder?.classList.toggle('hidden', !visible);
    }
    const address = $('#browserAddress');
    if (address) address.value = tab.url || '';
    this.renderBrowserTabs();
  },

  browserCloseTab(id) {
    const index = this.state.browserTabs.findIndex(item => item.id === id);
    if (index < 0) return;
    const wasActive = this.state.browserActiveId === id;
    const [tab] = this.state.browserTabs.splice(index, 1);
    tab.frame?.remove();
    tab.placeholder?.remove();
    if (!this.state.browserTabs.length) {
      this.state.browserActiveId = null;
      this.browserNewTab();
      return;
    }
    if (wasActive) {
      const next = this.state.browserTabs[Math.min(index, this.state.browserTabs.length - 1)];
      this.browserSelectTab(next.id);
    } else this.renderBrowserTabs();
  },

  browserNormalizeUrl(value) {
    let raw = String(value || '').trim();
    if (!raw) return '';
    if (!/^[a-zA-Z][a-zA-Z0-9+.-]*:/.test(raw)) raw = 'https://' + raw;
    let parsed;
    try { parsed = new URL(raw); } catch (_) { return ''; }
    if (!['https:', 'http:'].includes(parsed.protocol) || parsed.username || parsed.password) return '';
    const host = parsed.hostname.toLowerCase().replace(/^\[|\]$/g, '');
    // Never embed SparkOS itself or a loopback service in an untrusted frame.
    if (host === 'localhost' || host === '::1' || host === '0.0.0.0'
        || host.startsWith('127.') || parsed.host === location.host) return '';
    return parsed.href;
  },

  browserTitle(url) {
    try {
      const parsed = new URL(url);
      const tail = parsed.pathname === '/' ? '' : parsed.pathname;
      return (parsed.hostname + tail).slice(0, 90) || url.slice(0, 90);
    } catch (_) { return url.slice(0, 90); }
  },

  browserEnsureFrame(tab) {
    if (tab.frame) return tab.frame;
    tab.placeholder?.remove();
    tab.placeholder = null;
    const frame = document.createElement('iframe');
    frame.className = 'browser-frame hidden';
    // No allow-same-origin and no top-navigation: a remote page cannot read
    // the SparkOS session or navigate the chat window away from the user.
    frame.setAttribute('sandbox', 'allow-scripts allow-forms allow-popups allow-downloads');
    frame.setAttribute('referrerpolicy', 'no-referrer');
    frame.title = tab.title || 'Веб-страница';
    $('#browserFrames')?.appendChild(frame);
    tab.frame = frame;
    return frame;
  },

  browserNavigate(value) {
    const raw = value === undefined ? ($('#browserAddress')?.value || '') : value;
    const url = this.browserNormalizeUrl(raw);
    if (!url) {
      this.toast('Введите корректный HTTP(S) адрес без локального SparkOS-адреса', 'err');
      return;
    }
    let tab = this.state.browserTabs.find(item => item.id === this.state.browserActiveId);
    if (!tab) {
      const id = this.browserNewTab();
      tab = this.state.browserTabs.find(item => item.id === id);
    }
    if (!tab) return;
    tab.url = url;
    tab.title = this.browserTitle(url);
    const frame = this.browserEnsureFrame(tab);
    frame.title = tab.title;
    frame.src = url;
    const address = $('#browserAddress');
    if (address) address.value = url;
    this.browserSelectTab(tab.id);
  },

  browserReload() {
    const tab = this.state.browserTabs.find(item => item.id === this.state.browserActiveId);
    if (tab?.url && tab.frame) tab.frame.src = tab.url;
    else this.toast('Сначала откройте страницу', 'err');
  },

  browserExternal() {
    const tab = this.state.browserTabs.find(item => item.id === this.state.browserActiveId);
    if (!tab?.url) { this.toast('Сначала введите адрес страницы', 'err'); return; }
    // A real user gesture opens a normal browser tab/window. The SparkOS
    // document and all of its internal tabs remain alive underneath it.
    const link = document.createElement('a');
    link.href = tab.url;
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    link.style.display = 'none';
    document.body.appendChild(link);
    link.click();
    link.remove();
    this.toast('Страница открыта во внешней вкладке; SparkOS осталась открытой', 'ok');
  },

  /* ── сеть ─────────────────────────────────────────────────
     Владелец первого живого образца подключил телефон по USB и не увидел
     НИЧЕГО: в киоске нет терминала, а раздела сети не было вовсе. Теперь
     это обычный экран: состояние, Wi-Fi с паролем, инструкция для USB.
     ─────────────────────────────────────────────────────────── */
  async loadNet() {
    try {
      const d = await this.api('/api/net/status');
      const box = $('#netStatusBox');
      if (!d.nm) {
        box.innerHTML = SparkSec.sanitize(`<div class="notready"><b>NetworkManager недоступен.</b><br>${this.esc(d.hint || '')}</div>`);
        return;
      }
      const wifiDev = d.devices.find(x => x.type === 'wifi');
      const ethDev = d.devices.filter(x => x.type === 'ethernet');
      const phone = ethDev.find(x => /usb|rndis|enx/i.test(x.dev) && x.state === 'connected');
      const rows = [];

      rows.push(d.internet
        ? `<div class="lab"><b>Интернет</b><span style="color:#3ddc97">есть${d.ip ? ' · ' + this.esc(d.ip) : ''}${d.ssid ? ' · ' + this.esc(d.ssid) : ''}</span></div>`
        : `<div class="lab"><b>Интернет</b><span style="color:#ff9f6b">нет</span></div>`);

      if (d.devices.length) {
        for (const dev of d.devices) {
          const kind = dev.type === 'wifi' ? 'Wi-Fi' : 'Кабель/USB';
          const st = dev.state === 'connected' ? (dev.connection || 'подключено') : dev.state;
          rows.push(`<div class="lab"><b>${kind} · ${this.esc(dev.dev)}</b><span>${this.esc(st)}</span></div>`);
        }
      } else {
        rows.push(`<div class="lab"><b>Устройства</b><span>не найдено ни одного</span></div>`);
      }
      if (phone) rows.push(`<div class="lab"><b>Телефон по USB</b><span style="color:#3ddc97">виден</span></div>`);

      box.innerHTML = SparkSec.sanitize(`<div class="sec">${rows.join('')}
        ${d.hint ? `<div class="sub" style="margin-top:10px;line-height:1.6">${this.esc(d.hint)}</div>` : ''}</div>`);

      if (wifiDev) {
        const btn = $('#wifiToggle');
        btn.textContent = d.wifi_enabled ? 'Выключить Wi-Fi' : 'Включить Wi-Fi';
        btn.dataset.on = d.wifi_enabled ? '1' : '0';
      }
      // значок «!» у пункта меню, если интернета нет
      $('#netAlert')?.classList.toggle('hidden', !!d.internet);
    } catch (e) {
      $('#netStatusBox').innerHTML = SparkSec.sanitize(`<div class="notready">Не удалось получить состояние сети: ${this.esc(e.message)}</div>`);
    }
  },

  async refreshNet() {
    this.toast('Проверяю…');
    await this.loadNet();
    this.toast('Готово', 'ok');
  },

  async toggleWifi() {
    const on = $('#wifiToggle').dataset.on !== '1';
    try {
      await this.api('/api/net/wifi/radio', {method: 'POST', body: JSON.stringify({on})});
      this.toast(on ? 'Wi-Fi включён' : 'Wi-Fi выключен', 'ok');
      await this.loadNet();
      if (on) await this.scanWifi();
    } catch (e) {
      this.toast('Не получилось: ' + e.message, 'err');
    }
  },

  async scanWifi() {
    const box = $('#wifiList');
    box.innerHTML = SparkSec.sanitize('<div class="sub">Ищу сети…</div>');
    try {
      const d = await this.api('/api/net/wifi');
      if (!d.networks.length) {
        box.innerHTML = SparkSec.sanitize('<div class="sub">Сетей не видно. Wi-Fi включён? Если да — подойдите ближе к роутеру.</div>');
        return;
      }
      this.state.networks = d.networks;   // по индексу, а не по строке SSID:
                                          // имя сети может содержать кавычки и
                                          // ломать onclick — проверено при разборе
      box.innerHTML = SparkSec.sanitize(d.networks.map((n, i) => `
        <div class="netrow" data-i="${i}" ${SparkSec.ev("click","App.connectWifiIdx",[i])}>
          <div class="nmain">
            <div class="nm">${this.esc(n.ssid)} ${n.active ? '<span style="color:#3ddc97">● сейчас</span>' : ''}</div>
            <div class="nmeta">${n.secure ? '🔒 защищена' : 'открытая'} · сигнал ${n.signal}%</div>
          </div>
          <button class="btn">${n.active ? 'Подключиться заново' : 'Подключить'}</button>
        </div>`).join(''));
    } catch (e) {
      box.innerHTML = SparkSec.sanitize(`<div class="notready">Не удалось получить список: ${this.esc(e.message)}</div>`);
    }
  },

  connectWifiIdx(i) {
    const n = (this.state.networks || [])[i];
    if (!n) return;
    this.connectWifi(n.ssid, n.secure);
  },

  async connectWifi(ssid, secure) {
    let password = '';
    if (secure) {
      password = window.prompt(`Пароль от сети «${ssid}»:\n(если сеть открытая — оставьте пустым)`);
      if (password === null) return;
    }
    this.toast(`Подключаюсь к ${ssid}…`);
    try {
      const r = await SparkSec.fetch('/api/net/wifi/connect', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({ssid, password}),
      });
      const d = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(d.error || 'ошибка подключения');
      this.toast('Подключено! Проверяю интернет…', 'ok');
      const chk = await this.api('/api/net/check').catch(() => ({internet: false}));
      if (chk.internet) this.toast('Интернет работает', 'ok');
      else this.toast('Сеть подключена, но интернета нет — проверьте её на телефоне/роутере', 'err');
      await this.loadNet();
      await this.scanWifi();
    } catch (e) {
      this.toast('Не подключилось: ' + e.message, 'err');
    }
  },

  /* ── задачи по расписанию ────────────────────────────────── */
  /* ── обслуживание системы ─────────────────────────────────── */
  async loadMaintenance() {
    try {
      const d = await this.api('/api/maintenance');
      const box = $('#maintBox');
      if (!box) return;
      const gb = (mb) => (mb / 1024).toFixed(1);
      const rows = [
        `<div class="lab"><b>Память</b><span>${d.ram_gb} ГБ${d.swappiness !== null ? ' · swappiness ' + d.swappiness : ''}</span></div>`,
        `<div class="lab"><b>Диск</b><span>свободно ${d.disk_free_gb} из ${gb(d.disk_total_mb)} ГБ</span></div>`,
        `<div class="lab"><b>Модель</b><span>${d.model_ready ? 'на месте · ' + d.model_mb + ' МБ' : 'ещё не скачана'}</span></div>`,
      ];
      if (d.profile && d.profile.cpu) {
        rows.push(`<div class="lab"><b>Железо</b><span>${this.esc(d.profile.cpu)} · ${d.profile.cores} ядер</span></div>`);
      }
      if (d.disk_free_mb < 3072) {
        rows.push(`<div class="lab"><b style="color:#ff9f6b">Место</b><span style="color:#ff9f6b">мало — освободите 3 ГБ под модель</span></div>`);
      }
      box.innerHTML = SparkSec.sanitize(rows.join('') + (d.log && d.log.length
        ? `<div style="margin-top:12px;font-size:11.5px;color:#6b7385;font-family:ui-monospace,monospace;white-space:pre-wrap;line-height:1.7">${this.esc(d.log.slice(-4).join('\n'))}</div>`
        : ''));
    } catch (e) { /* не критично */ }
  },

  async runMaintenance() {
    this.toast('Запускаю проверку…');
    try {
      await this.api('/api/maintenance/run', {method: 'POST'});
      this.toast('Проверка идёт в фоне — результат появится через несколько секунд', 'ok');
      setTimeout(() => this.loadMaintenance(), 6000);
    } catch (e) {
      this.toast('Не запустилось: ' + e.message, 'err');
    }
  },

  /* ── ВНЕШНЯЯ МОДЕЛЬ (ОБЛАКО) ───────────────────────────────────────────
     Человек выбирает сервис из списка, вставляет ключ, жмёт «Проверить
     подключение» — и видит список моделей этого сервера. Никаких догадок
     по названиям и никаких файлов на правку.

     Ключ сохраняется на этом компьютере и показывается замаскированным.
     В интерфейс он целиком не возвращается никогда. */
  async loadRemote() {
    try {
      const d = await this.api('/api/remote');
      this.state.remote = d;
      const sel = $('#remPreset');
      if (sel && !sel.options.length) {
        sel.innerHTML = SparkSec.sanitize(d.presets.map(p =>
          `<option value="${p.id}">${this.esc(p.name)}</option>`).join(''));
      }
      if (sel) {
        const preset = d.preset || 'openrouter';
        if ([...sel.options].some(o => o.value === preset)) sel.value = preset;
      }
      if ($('#remUrl')) $('#remUrl').value = d.base_url || '';
      if ($('#remKey')) { $('#remKey').value = ''; $('#remKey').placeholder = d.key_masked || 'sk-…'; }
      if ($('#remEnabled')) $('#remEnabled').checked = !!d.enabled;
      this.applyRemoteState(d);
      // модель, уже сохранённая, должна быть выбрана даже до проверки
      const msel = $('#remModel');
      if (msel && d.model && ![...msel.options].some(o => o.value === d.model)) {
        msel.insertAdjacentHTML('beforeend', SparkSec.sanitize(`<option value="${this.esc(d.model)}">${this.esc(d.model)}</option>`));
      }
      if (msel && d.model) msel.value = d.model;
    } catch (e) { /* настройки не критичны для работы */ }
  },

  applyRemoteState(d) {
    const t = $('#remStateTxt');
    if (!t) return;
    if (d.active) {
      t.innerHTML = SparkSec.sanitize(`<b style="color:var(--ok,#3ddc97)">Отвечает: ${this.esc(d.label || 'внешняя модель')}</b> — файлы закрыты`);
    } else if (d.enabled) {
      t.innerHTML = SparkSec.sanitize('<b style="color:var(--warn,#ffb454)">Включено, но не настроено</b> — укажите адрес и модель');
    } else {
      t.textContent = 'выключено — отвечает локальная модель';
    }
  },

  async pickPreset() {
    const id = $('#remPreset').value;
    const p = (this.state.remote?.presets || []).find(x => x.id === id);
    if (!p) return;
    if ($('#remUrl') && p.url) $('#remUrl').value = p.url;
    if ($('#remPresetHint')) $('#remPresetHint').textContent = p.hint || '';
    // The preset is itself a setting. Previously only the URL changed on
    // screen, so a reload silently returned to the old provider.
    await this.saveRemote({preset: id, base_url: p.url || undefined});
  },

  async testRemote() {
    const msg = $('#remMsg');
    if (msg) msg.innerHTML = SparkSec.sanitize('Проверяю…');
    try {
      const r = await this.api('/api/remote/test', {
        method: 'POST',
        body: JSON.stringify({base_url: $('#remUrl').value, key: $('#remKey').value || null}),
      });
      if (!r.ok) {
        if (msg) msg.innerHTML = SparkSec.sanitize(`<span style="color:var(--danger,#ff6b6b)">${this.esc(r.error)}</span>`);
        return;
      }
      const sel = $('#remModel');
      if (sel) {
        sel.innerHTML = SparkSec.sanitize(r.models.length
          ? r.models.map(m => `<option value="${this.esc(m)}">${this.esc(m)}</option>`).join('')
          : '<option value="">— впишите название вручную —</option>');
      }
      if (msg) {
        msg.innerHTML = SparkSec.sanitize(`<span style="color:var(--ok,#3ddc97)">Связь есть. Моделей: ${r.count}.</span>`
          + (r.models.length ? ' Выберите модель в списке.' : ' ' + this.esc(r.hint || '')));
      }
    } catch (e) {
      if (msg) msg.innerHTML = SparkSec.sanitize(`<span style="color:var(--danger,#ff6b6b)">${this.esc(e.message)}</span>`);
    }
  },

  async saveRemote(patch) {
    try {
      const r = await this.api('/api/remote/save', {method: 'POST', body: JSON.stringify(patch)});
      if (!patch.enabled && !patch.model) this.toast('Сохранено', 'ok');
      const d = await this.api('/api/remote');
      this.state.remote = d;
      this.applyRemoteState(d);
      this.refreshStatus();
      if (r.warning) this.toast(r.warning, 'err');
      if (patch.enabled === true && r.active) {
        this.toast('Внешняя модель включена: файлы закрыты', 'ok');
      }
      return r;
    } catch (e) {
      this.toast('Не сохранилось: ' + e.message, 'err');
    }
  },

  async saveRemoteFromForm() {
    const r = await this.saveRemote({
      base_url: $('#remUrl').value,
      key: $('#remKey').value || undefined,
      model: $('#remModel') ? $('#remModel').value : undefined,
      preset: $('#remPreset') ? $('#remPreset').value : undefined,
    });
    if (r && r.active) this.toast('Готово: отвечает внешняя модель', 'ok');
    else if (r && r.warning) this.toast(r.warning, 'err');
    if ($('#remKey')) $('#remKey').value = '';
  },

  async remoteOff() {
    try {
      await this.api('/api/remote/off', {method: 'POST'});
      this.toast('Вернулись на локальную модель', 'ok');
      await this.loadRemote();
      this.refreshStatus();
    } catch (e) { this.toast('Не вышло: ' + e.message, 'err'); }
  },

  /* ── КЛАВИАТУРА ────────────────────────────────────────────────────────
     Человек 05.12.2026: «не могу переключиться на русскую раскладку».
     Причина была в том, что в образе не было setxkbmap вообще, а не в
     настройке. Теперь пакет есть, раскладка включается при старте сессии,
     а здесь — видимое состояние и кнопка «применить заново» на случай,
     если что-то сбилось. */
  async loadKeyboard() {
    try {
      const d = await this.api('/api/keyboard');
      const el = $('#kbState');
      if (!el) return;
      if (!d.has_setxkbmap) {
        el.innerHTML = SparkSec.sanitize('<span style="color:var(--warn,#e0a24a)">' +
          this.esc(d.hint || 'раскладку переключать нечем') + '</span>');
        return;
      }
      const lay = (d.layout || '').toLowerCase();
      const hasRu = lay.includes('ru');
      el.innerHTML = SparkSec.sanitize(hasRu
        ? `Включено: <b>русская + английская</b>. Переключение — Alt+Shift или Win+Пробел.`
        : `Сейчас включена только <b>английская</b> — нажмите «Применить раскладку».`);
    } catch (e) { /* не критично */ }
  },

  async fixKeyboard() {
    this.toast('Применяю раскладку…');
    try {
      const r = await this.api('/api/keyboard/fix', {method: 'POST'});
      this.toast(r.message || (r.ok ? 'Готово' : 'Не вышло'), r.ok ? 'ok' : 'err');
      this.loadKeyboard();
    } catch (e) {
      this.toast('Не вышло: ' + e.message, 'err');
    }
  },

  async loadTasks() {
    try {
      const d = await this.api('/api/schedule');
      const box = $('#taskList');
      box.innerHTML = SparkSec.sanitize(d.tasks.length ? d.tasks.map(t => `
        <div class="taskitem ${t.enabled ? '' : 'off'}">
          <div class="tmain">
            <div class="ttitle">${this.esc(t.title)}</div>
            <div class="tmeta">
              ${this.esc(t.human)} · следующий: ${this.esc(t.next)}
              ${t.last_status ? ' · последний: ' + this.esc(t.last_status) : ''}
            </div>
          </div>
          <div class="tactions">
            <button title="Выполнить сейчас" ${SparkSec.ev("click","App.runTask",[{$sparkos:'element'}])} data-id="${t.id}">▶</button>
            <button title="${t.enabled ? 'Выключить' : 'Включить'}"
              ${SparkSec.ev("click","App.toggleTask",[{$sparkos:'element'}])} data-id="${t.id}">${t.enabled ? '⏸' : '⏵'}</button>
            <button title="Удалить" ${SparkSec.ev("click","App.delTask",[{$sparkos:'element'}])} data-id="${t.id}">✕</button>
          </div>
        </div>`).join('')
        : '<div class="muted">Ничего не запланировано. Создайте задачу выше — ' +
          'или просто скажите в чате: «каждый день в 9 проверяй папку».');
      this.renderNotices(await this.api('/api/schedule/notifications'));
    } catch (e) {}
    this.loadJobs();
  },

  async loadJobs() {
    const box = $('#jobList');
    if (!box) return;
    try {
      const d = await this.api('/api/jobs?limit=60');
      this.state.jobs = d.jobs || [];
      this.renderJobs();
    } catch (e) {
      box.innerHTML = SparkSec.sanitize(`<div class="notready">${this.esc(e.message)}</div>`);
    }
  },

  renderJobs() {
    const box = $('#jobList');
    if (!box) return;
    const names = {
      queued: 'в очереди', running: 'выполняется', waiting: 'ждёт подтверждения',
      succeeded: 'проверено и выполнено', failed: 'ошибка', cancelled: 'отменено',
    };
    const rows = this.state.jobs || [];
    if (!rows.length) {
      box.innerHTML = SparkSec.sanitize('<div class="muted">Запусков пока нет.</div>');
      return;
    }
    const when = ts => ts ? new Date(Number(ts) * 1000).toLocaleString() : '—';
    box.innerHTML = SparkSec.sanitize(rows.map(j => {
      const state = String(j.status || '');
      const verification = j.verification?.message ? ` · ${j.verification.message}` : '';
      const buttons = [];
      if (['queued', 'running', 'waiting'].includes(state)) {
        buttons.push(`<button class="btn" ${SparkSec.ev("click","App.cancelJob",[j.id])}>Отменить</button>`);
      }
      if (['failed', 'cancelled', 'waiting'].includes(state)) {
        buttons.push(`<button class="btn" ${SparkSec.ev("click","App.resumeJob",[j.id])}>Возобновить</button>`);
      }
      if (['succeeded', 'failed'].includes(state)) {
        buttons.push(`<button class="btn" ${SparkSec.ev("click","App.verifyJob",[j.id])}>Проверить</button>`);
      }
      const result = j.result && typeof j.result === 'object' ? (j.result.text || j.result.status || '') : (j.result || '');
      return `<div class="jobitem ${this.esc(state)}">
        <div class="jhead"><span class="jtitle">${this.esc(j.title || j.kind || j.id)}</span><span class="jstate">${this.esc(names[state] || state)}</span></div>
        <div class="jmeta">${this.esc(j.kind || '')} · обновлено: ${this.esc(when(j.updated))} · попыток: ${this.esc(j.attempts ?? 0)}${verification ? this.esc(verification) : ''}</div>
        ${j.error ? `<div class="jerror">${this.esc(j.error)}</div>` : (result ? `<div class="jmeta">${this.esc(String(result).slice(0, 220))}</div>` : '')}
        ${buttons.length ? `<div class="jactions">${buttons.join('')}</div>` : ''}
      </div>`;
    }).join(''));
  },

  async cancelJob(id) {
    if (!confirm('Отменить этот запуск?')) return;
    try {
      await this.api(`/api/jobs/${encodeURIComponent(id)}/cancel`, {method: 'POST'});
      this.toast('Отмена запрошена', 'ok');
      await this.loadJobs();
    } catch (e) { this.toast('Не получилось отменить: ' + e.message, 'err'); }
  },

  async resumeJob(id) {
    if (!confirm('Возобновить запуск? Опасные действия снова потребуют отдельного подтверждения.')) return;
    try {
      await this.api(`/api/jobs/${encodeURIComponent(id)}/resume`, {method: 'POST'});
      this.toast('Запуск возвращён в очередь', 'ok');
      await this.loadJobs();
    } catch (e) { this.toast('Не получилось возобновить: ' + e.message, 'err'); }
  },

  async verifyJob(id) {
    try {
      const r = await this.api(`/api/jobs/${encodeURIComponent(id)}/verify`, {method: 'POST'});
      this.toast(r.verification?.message || (r.ok ? 'Проверка прошла' : 'Проверка не прошла'), r.ok ? 'ok' : 'err');
      await this.loadJobs();
    } catch (e) { this.toast('Проверка не удалась: ' + e.message, 'err'); }
  },

  renderNotices(d) {
    const items = (d && d.notifications) || [];
    // новое выполнение — показываем тост (один раз на уведомление)
    // при первой отрисовке старые уведомления помечаем «уже виденными»,
    // чтобы тосты не выскакивали пачкой за прошлую неделю
    const fresh = !this.state.seenNotices;
    this.state.seenNotices = this.state.seenNotices || new Set();
    const cutoff = Date.now() - 5 * 60 * 1000;
    for (const n of items) {
      const key = n.at + '|' + (n.text || '').slice(0, 40);
      if (this.state.seenNotices.has(key)) continue;
      this.state.seenNotices.add(key);
      const when = n.ts ? n.ts * 1000 : Date.parse((n.at || '').replace(' ', 'T'));
      const recent = !isNaN(when) && when > cutoff;
      if (!fresh && recent && (n.kind === 'schedule_run' || n.kind === 'schedule_missed')) {
        this.toast(n.text.slice(0, 140), n.kind === 'schedule_missed' ? 'warn' : 'ok');
      }
    }
    const box = $('#taskResults');
    if (!box) return;
    box.innerHTML = SparkSec.sanitize(items.length ? items.slice().reverse().map(n => `
      <div class="notice ${n.kind === 'schedule_missed' ? 'missed' : ''}">
        <div class="nhead">${this.esc(n.at)}</div>
        <div class="ntext">${this.esc(n.text)}</div>
      </div>`).join('') : '<div class="muted">Пока ничего.</div>');
    // бейдж в навигации
    const badge = $('#taskBadge');
    const unseen = items.filter(n => n.kind !== 'schedule_created').length;
    if (badge) {
      badge.textContent = unseen;
      badge.classList.toggle('hidden', unseen === 0);
    }
  },

  async previewWhen() {
    const el = $('#taskWhen'), hint = $('#whenHint');
    const v = (el.value || '').trim();
    if (!v) { hint.textContent = ''; hint.className = 'whenhint'; return; }
    const r = await this.api('/api/schedule/preview', {method: 'POST', body: {when: v}});
    if (r.ok) {
      hint.textContent = `Понял так: ${r.human}${r.next ? ' · первый запуск ' + r.next : ''}`;
      hint.className = 'whenhint ok';
    } else {
      hint.textContent = r.error || 'Не понял';
      hint.className = 'whenhint bad';
    }
  },

  async addSchedule() {
    const prompt = ($('#taskPrompt').value || '').trim();
    const when = ($('#taskWhen').value || '').trim();
    if (!prompt || !when) { this.toast('Нужно заполнить оба поля', 'warn'); return; }
    const r = await this.api('/api/schedule/add', {method: 'POST', body: {prompt, when}});
    if (!r.ok) { this.toast(r.error || 'Не получилось', 'warn'); return; }
    $('#taskPrompt').value = ''; $('#taskWhen').value = ''; $('#whenHint').textContent = '';
    this.toast('Задача создана: ' + (r.human || ''), 'ok');
    this.loadTasks();
  },

  async runTask(btn) {
    await this.api(`/api/schedule/${btn.dataset.id}/run`, {method: 'POST'});
    this.toast('Запущено — результат появится ниже', 'ok');
    setTimeout(() => this.loadTasks(), 4000);
  },

  async toggleTask(btn) {
    await this.api(`/api/schedule/${btn.dataset.id}/toggle`, {method: 'POST'});
    this.loadTasks();
  },

  async delTask(btn) {
    if (!confirm('Удалить задачу?')) return;
    await this.api(`/api/schedule/${btn.dataset.id}`, {method: 'DELETE'});
    this.loadTasks();
  },

  async clearNotices() {
    await this.api('/api/schedule/notifications/clear', {method: 'POST'});
    this.loadTasks();
  },

  // уведомления приходят по таймеру, даже если человек в чате
  async pollNotices() {
    try {
      const d = await this.api('/api/schedule/notifications');
      this.renderNotices(d);
      if (!$('#view-tasks')?.classList.contains('hidden')) this.loadJobs();
    } catch (e) {}
  },

  /* ── память ──────────────────────────────────────────────── */
  async loadMemory() {
    try {
      const d = await this.api('/api/memory');
      const facts = $('#memFacts'), tasks = $('#memTasks');
      facts.innerHTML = SparkSec.sanitize(d.facts.length
        ? d.facts.map(f => `<div class="memitem">
             <span>${this.esc(f.replace(/^-\s*/, '').replace(/\s*_\([^)]*\)_$/, ''))}</span>
             <button title="Забыть" ${SparkSec.ev("click","App.forgetMemory",[{$sparkos:'element'}])}
               data-t="${this.esc(f)}">✕</button></div>`).join('')
        : '<div class="muted">Пока ничего. Скажите в чате «запомни, что…» или добавьте здесь.</div>');
      tasks.innerHTML = SparkSec.sanitize(d.tasks_open.length
        ? d.tasks_open.map(x => `<div class="memitem">
             <span>${this.esc(x.replace(/^-\s*\[ \]\s*/, ''))}</span>
             <button title="Выполнено" ${SparkSec.ev("click","App.doneTask",[{$sparkos:'element'}])}
               data-t="${this.esc(x)}">✓</button></div>`).join('')
        : '<div class="muted">Открытых задач нет.</div>');
      const f = d.files;
      $('#memFiles').innerHTML = SparkSec.sanitize(`Факты: <code>${this.esc(f.facts)}</code><br>` +
        `Задачи: <code>${this.esc(f.tasks)}</code><br>` +
        `Журнал действий: <code>${this.esc(f.journal)}</code>`);
      const pv = await this.api('/api/memory/preview');
      $('#memPreview').textContent = pv.block || '(память пуста — в промпт ничего не добавляется)';
      $('#memChars').textContent = pv.chars;
    } catch (e) {}
  },

  async addMemory() {
    const el = $('#memNew'); const text = (el.value || '').trim();
    if (!text) return;
    const r = await this.api('/api/memory/add', {method: 'POST', body: {text}});
    if (r.ok) { el.value = ''; this.loadMemory(); }
    else alert(r.message || 'Не получилось');
  },

  async addTask() {
    const el = $('#memTask'); const text = (el.value || '').trim();
    if (!text) return;
    const r = await this.api('/api/memory/add', {method: 'POST', body: {text, kind: 'task'}});
    if (r.ok) { el.value = ''; this.loadMemory(); }
    else alert(r.message || 'Не получилось');
  },

  async forgetMemory(btn) {
    await this.api('/api/memory/forget', {method: 'POST', body: {text: btn.dataset.t}});
    this.loadMemory();
  },

  async doneTask(btn) {
    await this.api('/api/memory/task_done', {method: 'POST', body: {text: btn.dataset.t}});
    this.loadMemory();
  },

  async clearMemory() {
    if (!confirm('Стереть всю память? Факты и задачи будут удалены. Журнал действий останется.')) return;
    await this.api('/api/memory/clear', {method: 'POST', body: {kind: 'all'}});
    this.loadMemory();
  },

  /* ── файлы и локальное видео ─────────────────────────────── */
  async loadMedia() {
    const hint = $('#mediaHint'), list = $('#mediaList'), select = $('#mediaRoot');
    if (!hint || !list || !select) return;
    hint.textContent = 'Проверяю разрешённые папки и съёмные накопители…';
    list.innerHTML = SparkSec.sanitize('<div class="muted">Загружаю список…</div>');
    try {
      const d = await this.api('/api/media/storage');
      const roots = d.roots || [];
      select.innerHTML = SparkSec.sanitize(roots.length
        ? roots.map(r => `<option value="${this.esc(r.path)}">${this.esc(r.label || r.path)}${r.kind === 'removable' ? ' · флешка' : ''}</option>`).join('')
        : '<option value="">Нет доступных папок</option>');
      const remembered = this.state.mediaRoot || this.state.status?.config?.media_root || this.uiGet('mediaRoot', '');
      const selected = roots.find(r => r.path === remembered) || roots[0];
      this.state.mediaRoot = selected?.path || '';
      if (selected) this.uiSet('mediaRoot', selected.path);
      this.state.mediaPath = this.state.mediaRoot;
      if (selected) select.value = selected.path;
      const deviceHint = d.hint || (!roots.length ? 'Подключённых и разрешённых папок пока нет.' : '');
      hint.textContent = deviceHint;
      if (!selected) {
        list.innerHTML = SparkSec.sanitize((d.devices || []).length
          ? '<div class="notready">Накопитель обнаружен, но его раздел ещё не смонтирован. Откройте раздел в проводнике или используйте подключение в разделе «Модели» с подтверждением.</div>'
          : '<div class="notready">Съёмные накопители не найдены. Подключите флешку и нажмите «Обновить».</div>');
        return;
      }
      await this.listMedia(this.state.mediaPath);
    } catch (e) {
      hint.textContent = '';
      list.innerHTML = SparkSec.sanitize(`<div class="notready">Не удалось получить хранилище: ${this.esc(e.message)}</div>`);
    }
  },

  async changeMediaRoot(path) {
    this.state.mediaRoot = path || '';
    this.uiSet('mediaRoot', this.state.mediaRoot);
    this.saveSettings('media_root', this.state.mediaRoot);
    this.state.mediaPath = this.state.mediaRoot;
    $('#mediaPlayer').innerHTML = SparkSec.sanitize('');
    if (path) await this.listMedia(path);
    else await this.loadMedia();
  },

  async listMedia(path) {
    const list = $('#mediaList'), hint = $('#mediaHint');
    if (!list || !path) return;
    list.innerHTML = SparkSec.sanitize('<div class="muted">Читаю папку…</div>');
    try {
      const d = await this.api('/api/media/list?path=' + encodeURIComponent(path));
      if (!d.ok) throw new Error(d.error || 'не удалось прочитать папку');
      this.state.mediaPath = d.path || path;
      this.state.mediaEntries = d.entries || [];
      $('#mediaPath').textContent = `${d.root?.label || 'Хранилище'} · ${d.relative || '/'}`;
      if (d.truncated) hint.textContent = 'Показана только безопасная часть списка. Для фильма используйте поиск по названию.';
      this.renderMediaEntries(d.entries || [], d.parent);
    } catch (e) {
      list.innerHTML = SparkSec.sanitize(`<div class="notready">${this.esc(e.message)}</div>`);
    }
  },

  renderMediaEntries(entries, parent = null) {
    const list = $('#mediaList');
    if (!list) return;
    const rows = [];
    if (parent) rows.push(`<div class="media-entry"><span class="kind">↩</span><div class="mi"><b>На уровень выше</b><span>Вернуться в родительскую папку</span></div><button class="btn sm" ${SparkSec.ev("click","App.openMediaParent",[])}>Открыть</button></div>`);
    if (!entries.length && !parent) {
      list.innerHTML = SparkSec.sanitize('<div class="muted">Папка пуста или в ней нет доступных файлов.</div>');
      return;
    }
    list.innerHTML = SparkSec.sanitize(rows.concat(entries.map((e, i) => {
      const icon = e.kind === 'dir' ? '▰' : (e.kind === 'video' ? '▶' : '·');
      const meta = e.kind === 'dir' ? 'папка' : `${this.fmtSize(e.size)}${e.mime ? ' · ' + this.esc(e.mime) : ''}`;
      const button = e.kind === 'dir'
        ? `<button class="btn sm" ${SparkSec.ev("click","App.openMediaEntry",[i])}>Открыть</button>`
        : (e.openable ? `<button class="btn primary sm" ${SparkSec.ev("click","App.openMediaEntry",[i])}>Смотреть</button>` : '');
      return `<div class="media-entry"><span class="kind">${icon}</span><div class="mi"><b>${this.esc(e.name)}</b><span>${meta}</span></div>${button}</div>`;
    })).join(''));
    this.state.mediaParent = parent;
  },

  openMediaParent() {
    if (this.state.mediaParent) this.listMedia(this.state.mediaParent);
  },

  openMediaEntry(index) {
    const entry = (this.state.mediaEntries || [])[index];
    if (!entry) return;
    if (entry.kind === 'dir') this.listMedia(entry.path);
    else if (entry.openable) this.openMedia(entry.media_id, entry.path);
  },

  async searchMedia() {
    const q = ($('#mediaQuery')?.value || '').trim();
    const list = $('#mediaList'), hint = $('#mediaHint');
    if (!q) { await this.listMedia(this.state.mediaPath || this.state.mediaRoot); return; }
    list.innerHTML = SparkSec.sanitize('<div class="muted">Ищу только локальные видео…</div>');
    try {
      const path = this.state.mediaRoot ? '&path=' + encodeURIComponent(this.state.mediaRoot) : '';
      const d = await this.api('/api/media/search?q=' + encodeURIComponent(q) + path);
      if (!d.ok) throw new Error(d.error || 'поиск не удался');
      this.state.mediaEntries = d.files || [];
      $('#mediaPath').textContent = `Поиск: «${q}»`;
      hint.textContent = `Найдено: ${d.count || 0}${d.truncated ? ' · поиск ограничен безопасным лимитом' : ''}`;
      this.renderMediaEntries(d.files || [], null);
    } catch (e) {
      hint.textContent = '';
      list.innerHTML = SparkSec.sanitize(`<div class="notready">${this.esc(e.message)}</div>`);
    }
  },

  async openMedia(mediaId, path = '') {
    try {
      const r = await this.api('/api/media/open', {
        method: 'POST', body: JSON.stringify({media_id: mediaId || '', path: path || ''})
      });
      if (!r.ok || !r.media) throw new Error(r.error || 'видео не найдено');
      this.renderMediaPlayer(r.media);
    } catch (e) { this.toast('Видео не открылось: ' + e.message, 'err'); }
  },

  renderMediaPlayer(m) {
    const box = $('#mediaPlayer');
    if (!box || !m || !String(m.stream_url || '').startsWith('/api/media/stream/')) return;
    box.innerHTML = SparkSec.sanitize(`<div class="media-player"><video controls preload="metadata" src="${this.esc(m.stream_url)}"></video><div class="media-caption"><span>${this.esc(m.name || 'локальное видео')}</span><span>${this.esc(m.root || '')}</span></div></div>`);
    box.querySelector('video')?.focus();
    box.scrollIntoView({behavior: 'smooth', block: 'nearest'});
  },

  async searchOnlineMedia() {
    const q = ($('#mediaOnlineQuery')?.value || '').trim();
    const hint = $('#mediaOnlineHint'), list = $('#mediaOnlineList');
    if (!q) { hint.textContent = 'Введите название фильма или сериала.'; list.innerHTML = SparkSec.sanitize(''); return; }
    hint.textContent = 'Проверяю источники через web_search…';
    list.innerHTML = SparkSec.sanitize('<div class="muted">Ищу известные видеосервисы…</div>');
    try {
      const d = await this.api('/api/media/online-search?q=' + encodeURIComponent(q));
      if (!d.ok) throw new Error(d.text || 'онлайн-поиск не удался');
      const sources = d.meta?.sources || [];
      hint.textContent = sources.length
        ? `Найдено источников: ${sources.length}. Перед открытием проверьте страну и подписку.`
        : (d.text || 'Разрешённых источников не найдено.');
      list.innerHTML = SparkSec.sanitize(sources.length ? sources.map(x => this.onlineSourceHtml(x)).join('')
        : '<div class="muted">Случайные сайты намеренно не показываются.</div>');
    } catch (e) {
      hint.textContent = '';
      list.innerHTML = SparkSec.sanitize(`<div class="notready">${this.esc(e.message)}</div>`);
    }
  },

  confirmOpenOnlineEncoded(encodedUrl, encodedTitle = '', encodedProvider = '') {
    let url = '', title = '', provider = '';
    try {
      url = decodeURIComponent(encodedUrl || '');
      title = decodeURIComponent(encodedTitle || '');
      provider = decodeURIComponent(encodedProvider || '');
    } catch (e) { this.toast('Ссылка повреждена', 'err'); return; }
    this.confirmOpenOnline(url, title, provider);
  },

  async confirmOpenOnline(url, title = '', provider = '') {
    if (!url || !url.startsWith('https://')) return;
    if (!confirm(`Открыть внешний источник?\n\n${provider || 'Видеосервис'}\n${title || url}\n\nДоступность зависит от страны и подписки.`)) return;
    try {
      const r = await this.api('/api/media/online-open', {
        method: 'POST', body: JSON.stringify({url, title, provider, confirm: true})
      });
      if (!r.ok || !r.media?.url) throw new Error(r.error || 'источник не разрешён');
      const tab = window.open(r.media.url, '_blank', 'noopener,noreferrer');
      if (!tab) this.toast('Браузер заблокировал новую вкладку. Разрешите всплывающие окна.', 'err');
      else this.toast('Источник открыт', 'ok');
    } catch (e) { this.toast('Источник не открыт: ' + e.message, 'err'); }
  },

  /* ── локальная и online-музыка ───────────────────────────── */
  async loadMusic() {
    const hint = $('#musicHint'), list = $('#musicList'), select = $('#musicRoot');
    if (!hint || !list || !select) return;
    hint.textContent = 'Проверяю музыкальные папки и съёмные накопители…';
    list.innerHTML = SparkSec.sanitize('<div class="muted">Загружаю список…</div>');
    try {
      const d = await this.api('/api/music/storage');
      const roots = d.roots || [];
      select.innerHTML = SparkSec.sanitize(roots.length
        ? roots.map(r => `<option value="${this.esc(r.path)}">${this.esc(r.label || r.path)}${r.kind === 'removable' ? ' · флешка' : ''}</option>`).join('')
        : '<option value="">Нет доступных папок</option>');
      const remembered = this.state.musicRoot || this.state.status?.config?.music_root || this.uiGet('musicRoot', '');
      const selected = roots.find(r => r.path === remembered) || roots[0];
      this.state.musicRoot = selected?.path || '';
      if (selected) this.uiSet('musicRoot', selected.path);
      this.state.musicPath = this.state.musicRoot;
      if (selected) select.value = selected.path;
      hint.textContent = d.hint || (!roots.length ? 'Подключённых и разрешённых папок пока нет.' : '');
      if (!selected) {
        list.innerHTML = SparkSec.sanitize('<div class="notready">Музыкальные папки не найдены. Подключите накопитель и нажмите «Обновить».</div>');
        return;
      }
      await this.listMusic(this.state.musicPath);
    } catch (e) {
      list.innerHTML = SparkSec.sanitize(`<div class="notready">Не удалось получить музыкальное хранилище: ${this.esc(e.message)}</div>`);
    }
  },

  async changeMusicRoot(path) {
    this.state.musicRoot = path || '';
    this.uiSet('musicRoot', this.state.musicRoot);
    this.saveSettings('music_root', this.state.musicRoot);
    this.state.musicPath = this.state.musicRoot;
    $('#musicPlayer').innerHTML = SparkSec.sanitize('');
    if (path) await this.listMusic(path); else await this.loadMusic();
  },

  async listMusic(path) {
    const list = $('#musicList');
    if (!list || !path) return;
    list.innerHTML = SparkSec.sanitize('<div class="muted">Читаю папку…</div>');
    try {
      const d = await this.api('/api/music/list?path=' + encodeURIComponent(path));
      if (!d.ok) throw new Error(d.error || 'не удалось прочитать папку');
      this.state.musicPath = d.path || path;
      this.state.musicEntries = d.entries || [];
      $('#musicPath').textContent = `${d.root?.label || 'Музыка'} · ${d.relative || '/'}`;
      this.renderMusicEntries(d.entries || [], d.parent);
    } catch (e) { list.innerHTML = SparkSec.sanitize(`<div class="notready">${this.esc(e.message)}</div>`); }
  },

  renderMusicEntries(entries, parent = null) {
    const list = $('#musicList');
    if (!list) return;
    const rows = [];
    if (parent) rows.push(`<div class="media-entry"><span class="kind">↩</span><div class="mi"><b>На уровень выше</b><span>Вернуться в родительскую папку</span></div><button class="btn sm" ${SparkSec.ev("click","App.openMusicParent",[])}>Открыть</button></div>`);
    if (!entries.length && !parent) { list.innerHTML = SparkSec.sanitize('<div class="muted">Папка пуста или в ней нет доступных аудиофайлов.</div>'); return; }
    list.innerHTML = SparkSec.sanitize(rows.concat(entries.map((e, i) => {
      const icon = e.kind === 'dir' ? '▰' : (e.kind === 'audio' ? '♫' : '·');
      const meta = e.kind === 'dir' ? 'папка' : `${this.fmtSize(e.size)}${e.mime ? ' · ' + this.esc(e.mime) : ''}`;
      const button = e.kind === 'dir'
        ? `<button class="btn sm" ${SparkSec.ev("click","App.openMusicEntry",[i])}>Открыть</button>`
        : (e.openable ? `<button class="btn primary sm" ${SparkSec.ev("click","App.openMusicEntry",[i])}>Слушать</button>` : '');
      return `<div class="media-entry"><span class="kind">${icon}</span><div class="mi"><b>${this.esc(e.name)}</b><span>${meta}</span></div>${button}</div>`;
    })).join(''));
    this.state.musicParent = parent;
  },

  openMusicParent() { if (this.state.musicParent) this.listMusic(this.state.musicParent); },

  openMusicEntry(index) {
    const entry = (this.state.musicEntries || [])[index];
    if (!entry) return;
    if (entry.kind === 'dir') this.listMusic(entry.path);
    else if (entry.openable) this.openMusic(entry.music_id, entry.path);
  },

  async searchMusic() {
    const q = ($('#musicQuery')?.value || '').trim();
    const list = $('#musicList'), hint = $('#musicHint');
    if (!q) { await this.listMusic(this.state.musicPath || this.state.musicRoot); return; }
    list.innerHTML = SparkSec.sanitize('<div class="muted">Ищу только локальную музыку…</div>');
    try {
      const path = this.state.musicRoot ? '&path=' + encodeURIComponent(this.state.musicRoot) : '';
      const d = await this.api('/api/music/search?q=' + encodeURIComponent(q) + path);
      if (!d.ok) throw new Error(d.error || 'поиск не удался');
      this.state.musicEntries = d.files || [];
      $('#musicPath').textContent = `Поиск: «${q}»`;
      hint.textContent = `Найдено: ${d.count || 0}${d.truncated ? ' · поиск ограничен безопасным лимитом' : ''}`;
      this.renderMusicEntries(d.files || [], null);
    } catch (e) { hint.textContent = ''; list.innerHTML = SparkSec.sanitize(`<div class="notready">${this.esc(e.message)}</div>`); }
  },

  async openMusic(musicId, path = '') {
    try {
      const r = await this.api('/api/music/open', {method: 'POST', body: JSON.stringify({music_id: musicId || '', path: path || ''})});
      if (!r.ok || !r.music) throw new Error(r.error || 'аудио не найдено');
      const m = r.music;
      if (!String(m.stream_url || '').startsWith('/api/music/stream/')) throw new Error('сервер не выдал безопасный audio URL');
      $('#musicPlayer').innerHTML = SparkSec.sanitize(`<div class="media-player"><audio controls preload="metadata" src="${this.esc(m.stream_url)}"></audio><div class="media-caption"><span>${this.esc(m.name || 'локальная музыка')}</span><span>${this.esc(m.root || '')}</span></div></div>`);
      $('#musicPlayer').scrollIntoView({behavior: 'smooth', block: 'nearest'});
    } catch (e) { this.toast('Музыка не открылась: ' + e.message, 'err'); }
  },

  async searchOnlineMusic() {
    const q = ($('#musicOnlineQuery')?.value || '').trim();
    const hint = $('#musicOnlineHint'), list = $('#musicOnlineList');
    if (!q) { hint.textContent = 'Введите трек, исполнителя или альбом.'; list.innerHTML = SparkSec.sanitize(''); return; }
    hint.textContent = 'Проверяю официальные источники через web_search…';
    list.innerHTML = SparkSec.sanitize('<div class="muted">Ищу allowlisted music-сервисы…</div>');
    try {
      const d = await this.api('/api/music/online-search?q=' + encodeURIComponent(q));
      if (!d.ok) throw new Error(d.text || 'online-поиск не удался');
      const sources = d.meta?.sources || [];
      hint.textContent = sources.length ? `Найдено источников: ${sources.length}. Перед открытием проверьте лицензию и подписку.` : (d.text || 'Разрешённых источников не найдено.');
      list.innerHTML = SparkSec.sanitize(sources.length ? sources.map(x => this.musicOnlineSourceHtml(x)).join('') : '<div class="muted">Случайные и пиратские сайты намеренно не показываются.</div>');
    } catch (e) { hint.textContent = ''; list.innerHTML = SparkSec.sanitize(`<div class="notready">${this.esc(e.message)}</div>`); }
  },

  confirmOpenOnlineMusicEncoded(encodedUrl, encodedTitle = '', encodedProvider = '') {
    let url = '', title = '', provider = '';
    try { url = decodeURIComponent(encodedUrl || ''); title = decodeURIComponent(encodedTitle || ''); provider = decodeURIComponent(encodedProvider || ''); }
    catch (e) { this.toast('Ссылка повреждена', 'err'); return; }
    this.confirmOpenOnlineMusic(url, title, provider);
  },

  async confirmOpenOnlineMusic(url, title = '', provider = '') {
    if (!url || !url.startsWith('https://')) return;
    if (!confirm(`Открыть официальный музыкальный источник?\\n\\n${provider || 'Музыкальный сервис'}\\n${title || url}\\n\\nSparkOS не скачивает треки и не обходит DRM.`)) return;
    try {
      const r = await this.api('/api/music/online-open', {method: 'POST', body: JSON.stringify({url, title, provider, confirm: true})});
      if (!r.ok || !r.music?.url) throw new Error(r.error || 'источник не разрешён');
      const tab = window.open(r.music.url, '_blank', 'noopener,noreferrer');
      if (!tab) this.toast('Браузер заблокировал новую вкладку.', 'err'); else this.toast('Музыкальный источник открыт', 'ok');
    } catch (e) { this.toast('Источник не открыт: ' + e.message, 'err'); }
  },

  async loadRegistrations() {
    const box = $('#registrationList');
    if (!box) return;
    box.innerHTML = SparkSec.sanitize('<div class="muted">Загружаю черновики…</div>');
    try {
      const d = await this.api('/api/registrations');
      this.state.registrations = d.registrations || [];
      this.renderRegistrations();
    } catch (e) { box.innerHTML = SparkSec.sanitize(`<div class="notready">${this.esc(e.message)}</div>`); }
  },

  renderRegistrations() {
    const box = $('#registrationList');
    if (!box) return;
    if (!this.state.registrations.length) {
      box.innerHTML = SparkSec.sanitize('<div class="muted">Черновиков нет. Создайте его только для конкретной площадки.</div>');
      return;
    }
    const enc = value => encodeURIComponent(String(value || '')).replace(/'/g, '%27');
    box.innerHTML = SparkSec.sanitize(this.state.registrations.map(r => {
      const steps = (r.requires_user_steps || []).slice(0, 2).map(x => this.esc(x)).join('<br>');
      return `<div class="registration-card"><div class="rhead"><span class="rname">${this.esc(r.site_name || r.domain)}</span><span class="toolstate">${this.esc(r.state)}</span></div><div class="rmeta">${this.esc(r.domain)} · ${this.esc(r.url)}</div><div class="rsteps">${steps}</div><button class="btn primary sm" ${SparkSec.ev("click","App.openRegistrationEncoded",[enc(r.id), enc(r.site_name || r.domain)])}>Открыть сайт</button> <button class="btn sm" ${SparkSec.ev("click","App.cancelRegistration",[enc(r.id)])}>Отменить</button></div>`;
    }).join(''));
  },

  async createRegistration() {
    const url = ($('#registrationUrl')?.value || '').trim();
    const siteName = ($('#registrationSite')?.value || '').trim();
    const displayName = ($('#registrationName')?.value || '').trim();
    if (!url) { this.toast('Укажите HTTPS-адрес площадки', 'err'); return; }
    if (!confirm(`Создать локальный черновик для ${url}?\nПароли и коды сюда не вводятся.`)) return;
    try {
      const r = await this.api('/api/registrations/start', {method: 'POST', body: JSON.stringify({url, site_name: siteName, display_name: displayName, confirm: true})});
      if (!r.ok) throw new Error(r.error || 'черновик не создан');
      $('#registrationUrl').value = ''; $('#registrationSite').value = ''; $('#registrationName').value = '';
      this.toast('Черновик создан', 'ok');
      await this.loadRegistrations();
    } catch (e) { this.toast('Не получилось: ' + e.message, 'err'); }
  },

  openRegistrationEncoded(encodedId, encodedSite = '') {
    try { this.openRegistration(decodeURIComponent(encodedId || ''), decodeURIComponent(encodedSite || '')); }
    catch (e) { this.toast('Черновик повреждён', 'err'); }
  },

  async openRegistration(id, site = '') {
    if (!id) return;
    if (!confirm(`Открыть официальный сайт «${site || id}»?\nРегистрацию, пароль и подтверждения вы выполните сами.`)) return;
    try {
      const r = await this.api('/api/registrations/open', {method: 'POST', body: JSON.stringify({id, confirm: true})});
      if (!r.ok || !r.open_url) throw new Error(r.error || 'сайт не разрешён');
      const tab = window.open(r.open_url, '_blank', 'noopener,noreferrer');
      if (!tab) this.toast('Браузер заблокировал новую вкладку', 'err');
      else this.toast('Сайт открыт. Дальше действует человек.', 'ok');
      await this.loadRegistrations();
    } catch (e) { this.toast('Сайт не открыт: ' + e.message, 'err'); }
  },

  async cancelRegistration(id) {
    if (!confirm('Отменить этот локальный черновик?')) return;
    try { await this.api('/api/registrations/cancel', {method: 'POST', body: JSON.stringify({id})}); await this.loadRegistrations(); this.toast('Черновик отменён', 'ok'); }
    catch (e) { this.toast('Не получилось: ' + e.message, 'err'); }
  },

  /* ── модели ──────────────────────────────────────────────── */
  async loadModels() {
    try {
      this.state.models = await this.api('/api/models');
      this.renderModels();
    } catch (e) {}
  },

  renderModels() {
    const s = this.state.status;
    const active = s?.config?.active_model;
    const anyDl = this.state.models.some(m => m.downloaded && m.valid && m.fits);
    const e = s?.engine || {};
    $('#readyBox').innerHTML = SparkSec.sanitize(s?.ready
      ? `<div class="readybox ok"><div class="ic"><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4"><path d="M20 6L9 17l-5-5"/></svg></div>
         <div><b>SparkOS готова к работе</b><span>Активная модель: ${this.esc(e.model_name || active)} ${e.loaded ? '· загружена в память' : '· загрузится при первом сообщении'}</span></div></div>`
      : `<div class="readybox no"><div class="ic"><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2"><path d="M12 9v4M12 17h.01"/><path d="M10.3 3.9L1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z"/></svg></div>
         <div><b>${active ? 'Модель выбрана, но не готова' : 'Модель не выбрана'}</b><span>${active ? this.esc(e.model_validation?.reason || 'Проверка backend/ресурсов не пройдена; модель не объявляется рабочей.') : (anyDl ? 'Модели уже есть на диске — нажмите «Использовать».' : 'Скачайте рекомендованную модель ниже — это один раз и навсегда.')}</span></div></div>`);

    $('#modelsPath').textContent = 'Файлы моделей: ~/.sparkos/models · диск: ' +
      (s ? s.hardware.disk_free_gb + ' ГБ свободно' : '…');

    $('#modelList').innerHTML = SparkSec.sanitize(this.state.models.map(m => {
      const dl = this.state.downloads[m.id];
      const isActive = active === m.id;
      const isLocal = (m.tags || []).includes('локальная');
      const canActivate = m.downloaded && m.valid && m.fits;
      const act = m.downloaded
        ? `${canActivate
            ? `<button class="btn ${isActive ? 'green' : 'primary'}" ${isActive ? 'disabled' : ''} ${SparkSec.ev("click","App.activateModel",[m.id])}>${isActive ? '✓ Активна' : 'Использовать'}</button>`
            : `<button class="btn" disabled title="${this.esc(m.validation || 'проверка не пройдена')}">${m.valid ? 'Недоступна' : 'Не GGUF'}</button>`}
           <button class="btn danger sm" ${SparkSec.ev("click","App.deleteModel",[m.id, m.name])}>Удалить</button>`
        : isLocal
          ? `<button class="btn" disabled>Неполная модель</button>`
          : dl
            ? `<button class="btn danger sm" ${SparkSec.ev("click","App.cancelDownload",[m.id])}>Отменить</button>`
            : `<button class="btn primary" ${SparkSec.ev("click","App.downloadModel",[m.id])}>Скачать</button>
               <div style="font-size:10.5px;color:var(--dim)">${this.fmtSize(m.size)} · ОЗУ от ${m.ram} ГБ</div>`;

      const bar = dl ? `<div class="dlbar"><div class="tr"><div class="fi" id="dlf-${m.id}"></div></div>
        <div class="in"><span id="dlt-${m.id}">${dl.pct}% · ${this.fmtSize(dl.downloaded)} из ${this.fmtSize(dl.total)}</span>
        <span>${dl.speed ? this.fmtSize(dl.speed) + '/с' : ''}</span></div></div>` : '';

      return `<div class="mcard ${isActive ? 'active' : ''}">
        <div class="mi"><svg width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><rect x="4" y="4" width="16" height="16" rx="3"/><path d="M9 9h6v6H9z"/></svg></div>
        <div class="mm">
          <div class="nm">${this.esc(m.name)}
            ${m.recommended ? '<span class="tag rec">Рекомендуем</span>' : ''}
            ${isActive ? '<span class="tag on">активна</span>' : ''}
            ${!m.fits ? '<span class="tag no">мало ОЗУ</span>' : ''}
          </div>
          <div class="ds">${this.esc(m.desc)}</div>
          <div class="meta">${(m.tags || []).map(t => `<span class="tag">${this.esc(t)}</span>`).join('')}
            <span class="tag">${this.fmtSize(m.size)}</span>
            ${m.valid && !m.ready ? `<span class="tag no">не готова к запуску</span>` : ''}
          </div>
          ${m.downloaded && m.validation && (!m.ready || !m.valid) ? `<div class="validation-note">${this.esc(m.validation)}</div>` : ''}
          ${bar}
        </div>
        <div class="mact">${act}</div>
      </div>`;
    }).join(''));
    // восстановление прогресс-баров
    Object.values(this.state.downloads).forEach(d => this.paintProgress(d.model));
  },

  paintProgress(modelId) {
    const dl = this.state.downloads[modelId];
    if (!dl) return;
    const fi = document.getElementById('dlf-' + modelId);
    const tx = document.getElementById('dlt-' + modelId);
    if (fi) fi.style.width = dl.pct + '%';
    if (tx) tx.textContent = `${dl.pct}% · ${this.fmtSize(dl.downloaded)} из ${this.fmtSize(dl.total)}`;
  },

  async downloadModel(id) {
    try {
      const {download_id} = await this.api(`/api/models/${id}/download`, {method: 'POST'});
      this.state.downloads[id] = {model: id, dl_id: download_id, pct: 0, downloaded: 0, total: 0, speed: 0};
      this.renderModels();
      const tick = async () => {
        const d = this.state.downloads[id];
        if (!d) return;
        try {
          const p = await this.api('/api/models/progress/' + d.dl_id);
          if (p.error === 'not_found') { delete this.state.downloads[id]; this.loadModels(); return; }
          d.pct = p.total ? Math.min(100, Math.round(p.downloaded / p.total * 100)) : 0;
          d.downloaded = p.downloaded; d.total = p.total || d.total; d.speed = p.speed || 0;
          this.paintProgress(id);
          if (p.done) {
            delete this.state.downloads[id];
            // ── СКАЧАЛ — ЗНАЧИТ ГОТОВ ────────────────────────────────────
            // Раньше после загрузки модель оставалась НЕ ВЫБРАННОЙ: система
            // подсказывала «нажмите Использовать» и на этом всё. Человек шёл
            // в чат, спрашивал, получал пустое окно — и справедливо решал,
            // что «чат молчит». Владелец 10.12.2026: «пробовал и на ноуте и
            // на пк — чат в ответ молчит». Именно это.
            //
            // Если модель на диске одна и ничего не выбрано — выбираем её
            // сами. Это очевидный ожидаемый шаг: другого кандидата нет.
            try {
              const st = await this.api('/api/status');
              if (!st.config?.active_model) {
                const picked = await this.api(`/api/models/${id}/activate`, {method: 'POST'});
                this.toast(picked.ready
                  ? 'Модель прошла проверку — можно спрашивать'
                  : 'Файл скачан и проверен, но backend ещё не готов; смотрите пояснение в карточке',
                  picked.ready ? 'ok' : 'err');
              } else {
                this.toast('Модель скачана и проверена — включается кнопкой «Использовать»', 'ok');
              }
            } catch (e) {
              this.toast('Модель скачана — нажмите «Использовать»', 'ok');
            }
            await this.refreshStatus(true);
            this.loadModels(); this.renderChats(); this.renderHero();
            return;
          }
          if (p.error && p.error !== 'cancelled') { this.toast('Ошибка загрузки: ' + p.error, 'err'); delete this.state.downloads[id]; this.renderModels(); return; }
          if (p.error === 'cancelled') { delete this.state.downloads[id]; this.renderModels(); return; }
          d.timer = setTimeout(tick, 700);
        } catch (e) { delete this.state.downloads[id]; this.renderModels(); }
      };
      tick();
    } catch (e) { this.toast('Не удалось начать загрузку: ' + e.message, 'err'); }
  },

  cancelDownload(id) {
    const d = this.state.downloads[id];
    if (!d) return;
    this.api(`/api/models/progress/${d.dl_id}/cancel`, {method: 'POST'}).catch(() => {});
    clearTimeout(d.timer);
    delete this.state.downloads[id];
    this.renderModels();
  },

  async activateModel(id) {
    try {
      const r = await this.api(`/api/models/${id}/activate`, {method: 'POST'});
      await this.refreshStatus();
      this.loadModels();
      this.toast(r.ready ? 'Модель прошла предварительную проверку' : 'Модель выбрана, но ещё не готова к запуску', r.ready ? 'ok' : 'err');
      this.renderHero();
    } catch (e) { this.toast('Модель не подключена: ' + e.message, 'err'); }
  },

  async deleteModel(id, name) {
    if (!confirm(`Удалить модель «${name}» с диска?`)) return;
    await this.api('/api/models/' + encodeURIComponent(id), {method: 'DELETE'});
    this.toast('Модель удалена');
    await this.refreshStatus(true);
    this.loadModels();
  },

  /* ── своя модель .gguf ───────────────────────────────────────────────
     Раньше «своя модель» требовала вписать полный путь руками. В киоске это
     невозможно: нет ни проводника, ни терминала — владелец первого образца
     (02.12.2026) так и спросил: «куда и как её положить?». Теперь файл
     грузится прямо из интерфейса.
     ──────────────────────────────────────────────────────────────────── */
  uploadModel() {
    const inp = $('#modelfile');
    if (inp) inp.click();
    else this.toast('Не найден выбор файла', 'err');
  },

  async uploadModelFile(input) {
    const f = input.files?.[0];
    if (!f) return;
    if (!f.name.toLowerCase().endsWith('.gguf')) {
      this.toast('Нужен файл .gguf', 'err'); return;
    }
    const prog = $('#modelUpProg'), txt = $('#modelUpTxt');
    const mb = (f.size / 1048576).toFixed(0);
    prog.style.display = ''; prog.value = 0;
    txt.textContent = `Загружаю ${f.name} (${mb} МБ)…`;
    const fd = new FormData();
    fd.append('file', f);
    try {
      // Prepare the same admin + exact-file confirmation as secureFetch, but
      // send through XHR so the existing progress bar continues to work.
      const prepared = await SparkSec.prepareModelUpload('/api/models/upload', {
        method: 'POST', body: fd,
      });
      const xhr = new XMLHttpRequest();
      xhr.open(prepared.method || 'POST', '/api/models/upload');
      new Headers(prepared.headers).forEach((value, key) => xhr.setRequestHeader(key, value));
      xhr.upload.onprogress = (e) => {
        if (e.lengthComputable) {
          const pct = Math.round(e.loaded / e.total * 100);
          prog.value = pct;
          txt.textContent = `${pct}% · ${(e.loaded / 1048576).toFixed(0)} из ${mb} МБ`;
        }
      };
      xhr.onload = async () => {
        prog.style.display = 'none';
        if (xhr.status === 200) {
          this.toast('Модель добавлена', 'ok');
          txt.textContent = '';
          await this.loadModels();
        } else {
          let msg = 'загрузка не удалась';
          try { msg = JSON.parse(xhr.responseText).error || msg; } catch (e) {}
          this.toast('Не получилось: ' + msg, 'err');
          txt.textContent = msg;
        }
      };
      xhr.onerror = () => {
        prog.style.display = 'none';
        txt.textContent = '';
        this.toast('Связь прервалась — проверьте, что сервер работает', 'err');
      };
      xhr.send(prepared.body);
    } catch (e) {
      prog.style.display = 'none';
      txt.textContent = '';
      this.toast('Не получилось подготовить загрузку: ' + e.message, 'err');
    }
  },

  async importModel() {
    const p = $('#importPath').value.trim();
    if (!p) return;
    await this.importModelPath(p);
    $('#importPath').value = '';
  },

  async importModelPath(path) {
    try {
      const r = await this.api('/api/models/import', {method: 'POST', body: JSON.stringify({path})});
      this.toast(r.ready ? 'GGUF проверен и добавлен' : 'Файл добавлен, но запуск backend не подтверждён', r.ready ? 'ok' : 'err');
      await this.loadModels();
    } catch (e) { this.toast('Не удалось добавить модель: ' + e.message, 'err'); }
  },

  async installModelPath(path) {
    if (!path) return;
    if (!confirm(`Скопировать модель на этот компьютер?\n\n${path}\n\nФайл останется на флешке, а SparkOS создаст копию в ~/.sparkos/models. Форматирование и запуск с флешки не выполняются.`)) return;
    try {
      const r = await this.api('/api/models/storage/install', {
        method: 'POST', body: JSON.stringify({path, confirm: true}),
      });
      if (!r.ok) throw new Error(r.error || 'копирование не завершено');
      this.toast('Модель скопирована в библиотеку на этом компьютере; admin не нужен', 'ok');
      await this.loadModels();
      await this.scanModelStorage();
    } catch (e) { this.toast('Не удалось установить модель: ' + e.message, 'err'); }
  },

  async mountModelStorage(device) {
    if (!device || !confirm(`Подключить раздел ${device}? SparkOS не форматирует и не изменяет данные.`)) return;
    try {
      const r = await this.api('/api/models/storage/mount', {method: 'POST', body: JSON.stringify({device, confirm: true})});
      if (!r.ok) throw new Error(r.text || 'не удалось подключить');
      this.toast(r.text || 'Накопитель подключён', 'ok');
      await this.scanModelStorage();
    } catch (e) { this.toast('Накопитель не подключён: ' + e.message, 'err'); }
  },

  async scanModelStorage() {
    const box = $('#modelStorage'), hint = $('#modelStorageHint');
    if (!box) return;
    box.innerHTML = SparkSec.sanitize('<div class="muted">Ищу только на смонтированных съёмных накопителях…</div>');
    try {
      const d = await this.api('/api/models/storage');
      if (!d.ok) throw new Error(d.error || 'сканирование не удалось');
      if (!d.files?.length) {
        hint.textContent = d.hint || 'Файлы .gguf не найдены. Проверьте, что флешка открыта в проводнике, и повторите.';
        const devices = d.devices || [];
        const deviceHtml = devices.map(dev => {
          const mounted = (dev.mountpoints || []).filter(Boolean).join(', ');
          const isPartition = dev.mountable === true || dev.type === 'part';
          const canMount = dev.path && !mounted && isPartition;
          const action = canMount
            ? `<button class="btn primary sm" data-device="${this.esc(dev.path)}" ${SparkSec.ev("click","App.mountModelStorage",[{$sparkos:'dataset',key:'device'}])}>Подключить</button>`
            : (!mounted && dev.path && !isPartition ? '<span class="sub" style="margin:0">сначала выберите раздел</span>' : '');
          return `<div class="storage-file"><div><b>${this.esc(dev.label || dev.name || dev.path || 'съёмный раздел')}</b><span>${this.esc(dev.path || '')} · ${this.esc(dev.size || '')} · ${mounted ? this.esc(mounted) : 'не смонтирован'}${dev.type ? ' · ' + this.esc(dev.type) : ''}</span></div>${action}</div>`;
        }).join('');
        box.innerHTML = SparkSec.sanitize(deviceHtml || '<div class="notready"><b>Съёмный накопитель не виден как смонтированный.</b><br>Подключите флешку, откройте её в проводнике и нажмите «Найти» ещё раз. Без точки монтирования SparkOS не станет угадывать устройство.</div>');
        return;
      }
      hint.textContent = `Найдено файлов: ${d.files.length}`;
      box.innerHTML = SparkSec.sanitize(d.files.map(f => {
        const canImport = f.valid && f.shards_complete !== false && f.first_shard !== false;
        const state = f.ready ? 'готова после проверки' : (f.validation || 'запуск не подтверждён');
        const action = canImport
          ? `<button class="btn primary sm" data-path="${this.esc(f.path)}" ${SparkSec.ev("click","App.installModelPath",[{$sparkos:'dataset',key:'path'}])}>Установить на диск</button>`
          : `<button class="btn sm" disabled>${f.first_shard === false ? 'Выберите первый шард' : 'Несовместима'}</button>`;
        return `<div class="storage-file"><div><b>${this.esc(f.name)}</b><span>${this.fmtSize(f.size)} · ${this.esc(f.mount)} · ${this.esc(state)}</span></div>${action}</div>`;
      }).join(''));
    } catch (e) {
      hint.textContent = '';
      box.innerHTML = SparkSec.sanitize(`<div class="notready">${this.esc(e.message)}</div>`);
    }
  },

  async loadImageGenStatus() {
    const box = $('#imagegenStatus');
    if (!box) return;
    try {
      const d = await this.api('/api/imagegen/status');
      const local = d.backends?.local || {};
      const remote = d.backends?.remote || {};
      const modelRows = Object.values(d.models || {}).map(x => `<div class="sub">${this.esc(x.model?.name || x.model_id || 'local model')}: <b>${x.available ? 'доступна' : 'недоступна'}</b>${x.reason ? ' · ' + this.esc(x.reason) : ''}</div>`).join('');
      box.innerHTML = SparkSec.sanitize(`<div class="lab"><b>Локальный Diffusers backend</b><span>${local.available ? 'Модель и runtime прошли проверку; prompt останется на компьютере.' : 'Пока не готов — выбор отключён.'}</span>${modelRows}</div><div class="lab" style="margin-top:8px"><b>Внешний image API</b><span>${remote.available ? 'включён человеком' : 'выключен или не настроен — выбор отключён'}${remote.reason ? ' · ' + this.esc(remote.reason) : ''}</span></div>`);
      const localOpt = $('#imageBackend option[value="local"]');
      const remoteOpt = $('#imageBackend option[value="remote"]');
      if (localOpt) { localOpt.disabled = !local.available; localOpt.title = local.reason || ''; }
      if (remoteOpt) { remoteOpt.disabled = !remote.available; remoteOpt.title = remote.reason || ''; }
      const queueBtn = $('#imageQueueBtn');
      if (queueBtn) {
        const canGenerate = !!local.available || !!remote.available;
        queueBtn.disabled = !canGenerate;
        queueBtn.title = canGenerate ? '' : 'Нет доступного image-backend: установите runtime и модель либо настройте внешний API.';
      }
      if ($('#imageRemoteEnabled')) $('#imageRemoteEnabled').checked = !!remote.enabled;
      if ($('#imageRemoteUrl')) $('#imageRemoteUrl').value = remote.base_url || '';
      if ($('#imageRemoteModel')) $('#imageRemoteModel').value = remote.model || '';
      if ($('#imageRemoteKey')) { $('#imageRemoteKey').value = ''; $('#imageRemoteKey').placeholder = remote.has_key ? 'ключ сохранён (оставьте пустым)' : 'API key (останется локально)'; }
      const backend = this.state.status?.config?.image_backend || this.uiGet('imageBackend', 'auto');
      const backendSelect = $('#imageBackend');
      if (!this.state.imageBackendDirty && backendSelect && [...backendSelect.options].some(o => o.value === backend)) backendSelect.value = backend;
      this.state.imagegen = d;
    } catch (e) { box.innerHTML = SparkSec.sanitize(`<div class="notready">Image status недоступен: ${this.esc(e.message)}</div>`); }
  },

  async saveImageBackend(value) {
    const backend = String(value || 'auto');
    if (!['auto', 'local', 'remote'].includes(backend)) return;
    this.state.imageBackendDirty = true;
    this.uiSet('imageBackend', backend);
    await this.saveSettings('image_backend', backend);
    const saved = this.state.status?.config?.image_backend || 'auto';
    if (saved !== backend) {
      const select = $('#imageBackend');
      if (select) select.value = saved;
      this.uiSet('imageBackend', saved);
    }
    this.state.imageBackendDirty = false;
  },

  async queueImage() {
    const prompt = ($('#imagePrompt')?.value || '').trim();
    if (!prompt) { this.toast('Введите prompt', 'warn'); return; }
    try {
      const result = await this.api('/api/imagegen/generate', {method: 'POST', body: JSON.stringify({
        prompt, backend: $('#imageBackend')?.value || 'auto',
      })});
      if (!result.ok) throw new Error(result.message || 'image job не создан');
      $('#imagePrompt').value = '';
      this.toast(result.message || 'Генерация поставлена в очередь', 'ok');
      await this.loadJobs();
      this.renderImageJobCard(result.image_generation);
    } catch (e) { this.toast('Генерация не поставлена: ' + e.message, 'err'); }
  },

  async saveImageRemote() {
    const enabled = !!$('#imageRemoteEnabled')?.checked;
    if (enabled && !confirm('Включить внешний image API? Prompt будет отправляться на выбранный HTTPS-сервер.')) {
      if ($('#imageRemoteEnabled')) $('#imageRemoteEnabled').checked = false;
      return;
    }
    try {
      const r = await this.api('/api/imagegen/remote', {method: 'POST', body: JSON.stringify({
        enabled, confirm: enabled, base_url: $('#imageRemoteUrl')?.value || '',
        model: $('#imageRemoteModel')?.value || '', key: $('#imageRemoteKey')?.value || undefined,
      })});
      if (!r.ok) throw new Error(r.error || 'не сохранено');
      if ($('#imageRemoteKey')) $('#imageRemoteKey').value = '';
      $('#imageRemoteHint').textContent = r.message || 'Image API сохранён.';
      this.toast('Настройка image API сохранена', 'ok');
      this.loadImageGenStatus();
    } catch (e) { this.toast('Image API не сохранён: ' + e.message, 'err'); }
  },

  async toggleVision(enabled) {
    if (enabled && !confirm('Разрешить отправлять изображения на внешний vision endpoint?')) {
      $('#visionEnabled').checked = false;
      return;
    }
    try {
      await this.api('/api/config', {method: 'POST', body: JSON.stringify({vision_remote_enabled: !!enabled, confirm: !!enabled})});
      this.toast(enabled ? 'Vision разрешён отдельно' : 'Vision выключен', 'ok');
    } catch (e) { $('#visionEnabled').checked = !enabled; this.toast('Vision не изменён: ' + e.message, 'err'); }
  },

  renderImageJobCard(g) {
    if (!g?.job_id) return;
    const box = $('#imagegenStatus');
    if (!box) return;
    const old = Array.from(box.querySelectorAll('[data-image-job]'))
      .find(node => node.getAttribute('data-image-job') === String(g.job_id));
    if (old) return;
    const wrap = document.createElement('div');
    wrap.innerHTML = SparkSec.sanitize(this.imageGenerationHtml({image_generation: g}));
    const card = wrap.firstElementChild;
    if (card) box.appendChild(card);
  },

  async pollImageJobs() {
    const cards = Array.from(document.querySelectorAll('[data-image-job]'));
    for (const card of cards.slice(0, 20)) {
      const id = card.getAttribute('data-image-job');
      if (!id || card.dataset.ready === '1') continue;
      try {
        const d = await this.api('/api/jobs/' + encodeURIComponent(id));
        const job = d.job || {};
        if (job.status === 'succeeded' && job.result?.image_url) {
          const img = card.querySelector('.image-result');
          const wait = card.querySelector('.image-wait');
          if (img && String(job.result.image_url).startsWith('/api/imagegen/jobs/')) {
            img.src = job.result.image_url;
            img.classList.remove('hidden');
          }
          if (wait) wait.textContent = `Изображение готово · backend ${job.result.backend || ''} · SHA-256 ${String(job.result.sha256 || '').slice(0, 12)}…`;
          card.dataset.ready = '1';
        } else if (['failed', 'cancelled'].includes(job.status)) {
          const wait = card.querySelector('.image-wait');
          if (wait) wait.textContent = `Генерация ${job.status}: ${job.error || 'без подробностей'}`;
          card.dataset.ready = '1';
        }
      } catch (_) { /* job может быть восстановлен после перезапуска */ }
    }
  },

  async unloadModel() {
    await this.api('/api/models/unload', {method: 'POST'});
    await this.refreshStatus();
    this.toast('Модель выгружена из памяти', 'ok');
  },

  /* ── настройки ───────────────────────────────────────────── */
  async loadSysPrompt() {
    if (!$('#sysprompt')) return;
    const token = ++this.state.settingsLoadToken;
    try {
      const {prompt} = await this.api('/api/system_prompt');
      if (token !== this.state.settingsLoadToken) return;
      if (document.activeElement !== $('#sysprompt')) $('#sysprompt').value = prompt;
      const c = this.state.status?.config || {};
      // Не перезаписываем select во время клика/сохранения. Именно гонка
      // двух старых loadSysPrompt делала вид «Агент/Читать» неизменяемым.
      // settingsDirty закрывает и короткое окно после change, когда focus
      // уже ушёл на другую кнопку, но POST ещё не завершился.
      const dirty = this.state.settingsDirty;
      const locked = (id, key) => document.activeElement === $('#' + id) || dirty.has(key);
      if (!locked('temp', 'temperature')) {
        $('#temp').value = c.temperature ?? 0.7;
        $('#tempV').textContent = (+($('#temp').value || 0.7)).toFixed(2);
      }
      if (!locked('ctx', 'context_size')) $('#ctx').value = String(c.context_size || 4096);
      if (!locked('gpu', 'gpu_layers')) $('#gpu').value = c.gpu_layers || 0;
      if (!locked('threads', 'threads')) $('#threads').value = c.threads || 0;
      if (!locked('agentMode', 'agent_mode') && $('#agentMode')) $('#agentMode').value = c.agent_mode || 'agent';
      if (!locked('accessLevel', 'access_level') && $('#accessLevel')) $('#accessLevel').value = c.access_level || 'read';
      if (!locked('memAuto', 'memory_auto') && $('#memAuto')) $('#memAuto').checked = c.memory_auto !== false;
    } catch (e) {
      this.toast('Не удалось загрузить настройки: ' + e.message, 'err');
    }
  },

  async loadSettingsPanel() {
    await this.refreshStatus(true);
    const vision = $('#visionEnabled');
    if (vision) vision.checked = !!this.state.status?.config?.vision_remote_enabled;
    await this.loadSysPrompt();
    this.loadMaintenance();
    this.loadKeyboard();
    this.loadRemote();
  },

  loadMemAuto() {
    const el = $('#memAuto');
    if (!el) return;
    el.checked = this.state.status?.config?.memory_auto !== false;
  },

  async saveSettings(key = '', value = undefined) {
    const patch = key ? {[key]: value} : {
      temperature: parseFloat($('#temp').value),
      context_size: parseInt($('#ctx').value, 10),
      gpu_layers: parseInt($('#gpu').value || 0, 10),
      threads: parseInt($('#threads').value || 0, 10),
      memory_auto: !!$('#memAuto')?.checked,
      agent_mode: $('#agentMode')?.value || 'agent',
      access_level: $('#accessLevel')?.value || 'read',
    };
    const touched = Object.keys(patch);
    touched.forEach(k => this.state.settingsDirty.add(k));
    // Обновления идут последовательно: быстрые изменения двух select не
    // могут записать устаревший полный снимок поверх нового уровня.
    const request = this.state.settingsSave.then(() => this.api('/api/config', {
      method: 'POST', body: JSON.stringify(patch),
    }));
    this.state.settingsSave = request.catch(() => {});
    try {
      const r = await request;
      this.state.status = this.state.status || {};
      this.state.status.config = r.config || {...(this.state.status.config || {}), ...patch};
      touched.forEach(k => this.state.settingsDirty.delete(k));
      this.toast('Настройки сохранены', 'ok');
      if (r.message?.includes('перезагруз')) this.toast(r.message, 'ok');
    } catch (e) {
      touched.forEach(k => this.state.settingsDirty.delete(k));
      this.toast('Настройка не сохранена: ' + e.message, 'err');
      // Возвращаем серверное значение, а не оставляем на экране ложный выбор.
      try { await this.refreshStatus(true); await this.loadSysPrompt(); } catch (_) {}
    }
  },

  async savePrompt() {
    await this.api('/api/system_prompt', {method: 'POST', body: JSON.stringify({prompt: $('#sysprompt').value})});
    this.toast('Характер ИИ обновлён', 'ok');
  },

  async resetPrompt() {
    const r = await SparkSec.fetch('/api/system_prompt');
    // стандартный промпт хранится на сервере; вернём дефолт локально
    await this.api('/api/system_prompt', {method: 'POST', body: JSON.stringify({
      prompt: 'Ты — Spark, искусственный интеллект, встроенный в операционную систему SparkOS. Ты работаешь локально на компьютере пользователя: никакие данные никуда не отправляются. Отвечай кратко, точно и по делу, на языке пользователя. Если пользователь приложил файл — используй его содержимое: код пиши в ```блоках с указанием языка, для табличных данных предлагай таблицы, а для длинных документов — выжимку по структуре. Помогай с кодом, текстами, анализом, учёбой и планами — это твоя основная работа.'
    })});
    this.loadSysPrompt();
    this.toast('Вернул стандартный характер', 'ok');
  },

  async wipeChats() {
    if (!confirm('Удалить ВСЕ чаты? Это нельзя отменить.')) return;
    const chats = await this.api('/api/chats');
    for (const c of chats) await this.api('/api/chats/' + c.id, {method: 'DELETE'});
    this.newChat();
    this.loadChats();
    this.toast('История очищена', 'ok');
  },
};

/* старт */
document.addEventListener('DOMContentLoaded', () => App.init());
window.App = App;
