/* SparkOS browser security boundary: session/admin fetch, safe DOM and events. */
(() => {
  'use strict';
  const meta = document.querySelector('meta[name="sparkos-session"]');
  const sessionToken = meta ? meta.content : '';
  const nativeInner = Object.getOwnPropertyDescriptor(Element.prototype, 'innerHTML');
  const esc = value => String(value ?? '').replace(/[&<>"']/g, c => (
    {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));

  // Handler attributes are capabilities, not markup that untrusted content may
  // supply. ev() registers a one-time random reference; cleanTemplate() alone
  // can turn that reference back into data-on… attributes. In particular, a
  // model/web page cannot inject data-onclick + data-args through sanitize().
  const pendingHandlers = new Map();
  const HANDLER_EVENTS = new Set(['click', 'change', 'input', 'keydown']);
  function isHandlerAttribute(name) {
    return name === 'data-sparkos-handler' || name === 'data-args' ||
      name === 'data-if' || name === 'data-stop' || name === 'data-clear' ||
      name.startsWith('data-on');
  }
  function newHandlerReference() {
    if (!globalThis.crypto || typeof globalThis.crypto.getRandomValues !== 'function') {
      throw new Error('Secure random is required for UI handlers');
    }
    const bytes = new Uint8Array(18);
    globalThis.crypto.getRandomValues(bytes);
    return Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('');
  }

  function headersWithSession(init = {}, input = null) {
    const headers = new Headers(input && typeof input !== 'string' ? input.headers : (init.headers || {}));
    if (input && typeof input !== 'string' && init.headers) {
      new Headers(init.headers).forEach((value, key) => headers.set(key, value));
    }
    if (sessionToken) headers.set('X-SparkOS-Token', sessionToken);
    if (typeof init.body === 'string' && !headers.has('Content-Type')) {
      headers.set('Content-Type', 'application/json');
    }
    return headers;
  }

  async function rawFetch(input, init = {}) {
    const headers = headersWithSession(init, input);
    return fetch(input, {...init, headers, credentials: 'same-origin',
      redirect: 'error', referrerPolicy: 'no-referrer'});
  }

  let adminQueue = Promise.resolve();
  function serialAdmin(work) {
    const result = adminQueue.then(work, work);
    adminQueue = result.catch(() => {});
    return result;
  }

  function modal(title, content, fields, confirmLabel) {
    return new Promise(resolve => {
      const overlay = document.createElement('div');
      overlay.style.cssText = 'position:fixed;inset:0;z-index:100000;background:rgba(0,0,0,.72);display:grid;place-items:center;padding:20px';
      const card = document.createElement('div');
      card.setAttribute('role', 'dialog');
      card.setAttribute('aria-modal', 'true');
      card.style.cssText = 'width:min(560px,100%);max-height:90vh;overflow:auto;background:#14161f;color:#eceef4;border:1px solid #3b4257;border-radius:14px;padding:22px;font:14px/1.5 system-ui,sans-serif;box-shadow:0 20px 80px #000';
      const heading = document.createElement('h2');
      heading.textContent = title;
      heading.style.cssText = 'margin:0 0 12px;font-size:20px';
      const body = document.createElement('div');
      body.textContent = content;
      body.style.cssText = 'white-space:pre-wrap;color:#b8c0d4;margin-bottom:14px;overflow-wrap:anywhere';
      card.append(heading, body);
      const inputs = [];
      for (const field of fields) {
        const label = document.createElement('label');
        label.style.cssText = 'display:block;margin:10px 0;color:#dbe0ec';
        label.textContent = field.label;
        const input = document.createElement('input');
        input.type = field.type || 'text';
        input.value = field.value || '';
        input.autocomplete = 'off';
        input.spellcheck = false;
        input.style.cssText = 'display:block;width:100%;margin-top:5px;padding:10px;background:#0b0c10;color:#fff;border:1px solid #4a5268;border-radius:8px;box-sizing:border-box';
        label.appendChild(input);
        card.appendChild(label);
        inputs.push(input);
      }
      const error = document.createElement('div');
      error.style.cssText = 'color:#ff9b9b;min-height:20px;margin:8px 0;white-space:pre-wrap';
      const row = document.createElement('div');
      row.style.cssText = 'display:flex;gap:10px;justify-content:flex-end;margin-top:14px';
      const cancel = document.createElement('button');
      cancel.textContent = 'Отмена';
      const ok = document.createElement('button');
      ok.textContent = confirmLabel;
      for (const button of [cancel, ok]) {
        button.style.cssText = 'padding:10px 16px;border:1px solid #596179;border-radius:8px;background:#222838;color:#fff;cursor:pointer';
      }
      ok.style.background = '#6547e8';
      row.append(cancel, ok);
      card.append(error, row);
      overlay.appendChild(card);
      document.body.appendChild(overlay);
      const close = value => { overlay.remove(); resolve(value); };
      cancel.onclick = () => close(null);
      ok.onclick = () => { error.textContent = ''; resolve(inputs.map(input => input.value)); };
      overlay.addEventListener('keydown', event => {
        if (event.key === 'Escape') close(null);
        if (event.key === 'Enter' && fields.length === 0) { event.preventDefault(); ok.click(); }
      });
      (inputs[0] || ok).focus();
      // Validation errors are displayed by the caller through this hook.
      Object.defineProperty(ok, 'showError', {value: message => { error.textContent = message; }});
    });
  }

  async function adminStatus() {
    const response = await rawFetch('/api/admin/status');
    if (!response.ok) throw new Error('Admin status недоступен');
    return response.json();
  }

  async function unlockAdmin() {
    const status = await adminStatus();
    if (status.unlocked) return status;
    if (!status.available) {
      throw new Error('Admin credential не инициализирован. В этой же live-сессии, без reboot, в уже открытом локальном root TTY (не SSH/pts) выполните БЕЗ sudo:\n/usr/local/sbin/sparkos-admin-bootstrap');
    }
    while (true) {
      const values = await modal('Разблокировка Admin',
        'Обычная сессия не даёт root. Введите отдельный admin token. Он нужен только серверу и не сохраняется в браузере. Сессия действует 15 минут.',
        [{label: 'Admin token', type: 'password'}], 'Разблокировать');
      if (!values) throw new Error('Admin-действие отменено');
      const response = await rawFetch('/api/admin/unlock', {
        method: 'POST', body: JSON.stringify({token: values[0]}),
      });
      const result = await response.json();
      values[0] = '';
      if (response.ok && result.unlocked) return result;
      // Re-open with the server's error; no token is persisted in this file.
      const retry = await modal('Не удалось разблокировать', result.error || 'Неверный admin token',
        [{label: 'Повторите admin token', type: 'password'}], 'Повторить');
      if (!retry) throw new Error('Admin-действие отменено');
      const second = await rawFetch('/api/admin/unlock', {
        method: 'POST', body: JSON.stringify({token: retry[0]}),
      });
      const secondResult = await second.json();
      retry[0] = '';
      if (second.ok && secondResult.unlocked) return secondResult;
      throw new Error(secondResult.error || 'Неверный admin token');
    }
  }

  async function confirmChallenge(challenge, action, preview) {
    await unlockAdmin();
    const values = await modal('Подтвердите опасное действие',
      `Действие: ${action}\n\n${preview}\n\nТокен одноразовый и привязан к этим точным параметрам.`,
      [], 'Подтверждаю');
    if (!values) throw new Error('Действие отменено человеком');
    const response = await rawFetch('/api/admin/confirm', {
      method: 'POST', body: JSON.stringify({challenge, acknowledged: true}),
    });
    const result = await response.json();
    if (!response.ok || !result.token) throw new Error(result.error || 'Не удалось подтвердить действие');
    return result.token;
  }

  function requestPreview(input, init) {
    const url = typeof input === 'string' ? input : input.url;
    const method = init.method || (typeof input !== 'string' ? input.method : 'GET') || 'GET';
    let body = '';
    if (typeof init.body === 'string') body = init.body.slice(0, 3000);
    else if (init.body instanceof FormData) body = '[multipart form data]';
    // Access tokens are deliberately redacted from the confirmation preview.
    body = body.replace(/("(?:key|token|password|admin_token)"\s*:\s*")[^"]*(")/gi, '$1…(скрыто)$2');
    return `${method} ${url}\n${body}`;
  }

  async function prepareModelUpload(input, init) {
    if (!(init.body instanceof FormData)) throw new Error('model upload требует FormData');
    const file = init.body.get('file');
    if (!(file instanceof File)) throw new Error('model upload: файл не найден');
    const sha256 = await sha256File(file);
    const params = {filename: file.name, content_type: file.type || 'application/octet-stream',
      sha256, size: file.size};
    await unlockAdmin();
    const challengeResponse = await rawFetch('/api/admin/challenge', {
      method: 'POST', body: JSON.stringify({action: 'model.upload', params}),
    });
    const challenge = await challengeResponse.json();
    if (!challengeResponse.ok) throw new Error(challenge.error || 'Не удалось подготовить загрузку');
    const token = await confirmChallenge(challenge.challenge, 'model.upload',
      `${file.name}\nРазмер: ${file.size} байт\nSHA-256: ${sha256}`);
    const headers = headersWithSession(init);
    headers.set('X-SparkOS-Confirmation', token);
    headers.set('X-SparkOS-File-Name', params.filename);
    headers.set('X-SparkOS-File-Type', params.content_type);
    headers.set('X-SparkOS-File-Sha256', sha256);
    headers.set('X-SparkOS-File-Size', String(file.size));
    return {...init, headers};
  }

  async function secureFetch(input, init = {}) {
    return serialAdmin(async () => {
      if (String(typeof input === 'string' ? input : input.url).includes('/api/models/upload')) {
        init = await prepareModelUpload(input, init);
      }
      const master = new Request(input, {...init, headers: headersWithSession(init, input),
        credentials: 'same-origin', redirect: 'error', referrerPolicy: 'no-referrer'});
      const isMultipart = init.body instanceof FormData;
      // Multipart bodies are not cloned: only model upload is admin-gated and
      // it is pre-authorized above. This avoids browser tee buffering huge files.
      if (isMultipart) return rawFetch(master);
      for (let attempt = 0; attempt < 4; attempt++) {
        const response = await rawFetch(master.clone());
        if (response.status !== 403) return response;
        let detail;
        try { detail = await response.clone().json(); } catch (_) { return response; }
        if (!detail.admin_required) return response;
        if (!detail.confirmation_required) {
          await unlockAdmin();
          continue; // retry once to obtain the server-bound challenge
        }
        const token = await confirmChallenge(detail.challenge, detail.action,
          requestPreview(input, init));
        master.headers.set('X-SparkOS-Confirmation', token);
      }
      throw new Error('Слишком много повторов admin confirmation');
    });
  }

  // ── HTML sanitizer (defense in depth; markdown also escapes raw input) ──
  const ALLOWED = new Set(('a abbr article aside b blockquote br button canvas caption circle code col colgroup dd details div dl dt em fieldset figcaption figure footer g h2 h3 h4 h5 h6 header hgroup hr i img input label legend li line main mark nav ol optgroup option p path picture polyline polygon pre q rect s section select small source span strong sub summary sup svg table tbody td textarea tfoot th thead time tr u ul video').split(' '));
  const DROP = new Set('script style iframe object embed link meta base form foreignobject math animate animatetransform set'.split(' '));
  const ATTRS = new Set(('align alt aria-* class colspan controls disabled for height href id max method min multiple preload rel role rows selected span src start step style tabindex target title type value width viewbox fill stroke stroke-width stroke-linecap stroke-linejoin d cx cy r x y x1 x2 y1 y2 points transform data-*').split(' '));
  function allowedAttr(name) {
    name = name.toLowerCase();
    return ATTRS.has(name) || [...ATTRS].some(pattern => pattern.endsWith('-*') && name.startsWith(pattern.slice(0, -1)));
  }
  function safeUrl(value, tag, attr) {
    const url = String(value || '').trim();
    if (!url || /[\u0000-\u0020]/.test(url[0])) return '';
    if (/^(?:javascript|vbscript|file|filesystem):/i.test(url.replace(/&colon;/gi, ':'))) return '';
    if (attr === 'href') {
      if (/^https?:\/\//i.test(url)) return url;
      return /^(?:\/(?!\/)|\.\/|\.\.\/|#|\?)/.test(url) ? url : '';
    }
    if (/^blob:/i.test(url) || /^(?:\/(?!\/)|\.\/|\.\.\/)/.test(url)) return url;
    if (tag === 'img' && /^data:image\/(?:png|jpe?g|webp|gif);base64,[a-z0-9+/=\s]+$/i.test(url)) return url;
    return '';
  }
  function cleanTemplate(value) {
    const template = document.createElement('template');
    nativeInner.set.call(template, String(value ?? ''));
    for (const element of Array.from(template.content.querySelectorAll('*'))) {
      const tag = element.tagName.toLowerCase();
      if (DROP.has(tag) || !ALLOWED.has(tag)) { element.remove(); continue; }
      let handlerReference = '';
      for (const attr of Array.from(element.attributes)) {
        const name = attr.name.toLowerCase();
        if (name === 'data-sparkos-handler') {
          handlerReference = attr.value;
          element.removeAttribute(attr.name);
          continue;
        }
        // These attributes are interpreted as code by dispatch(). They are
        // never accepted from parsed markup, even though data-* is otherwise
        // allowed for ordinary rendering state.
        if (isHandlerAttribute(name)) { element.removeAttribute(attr.name); continue; }
        if (name.startsWith('on') || !allowedAttr(name)) { element.removeAttribute(attr.name); continue; }
        if (name === 'href' || name === 'src') {
          const safe = safeUrl(attr.value, tag, name);
          if (!safe) element.removeAttribute(attr.name); else element.setAttribute(attr.name, safe);
        }
        if (name === 'style' && /(?:expression|url\s*\(|-moz-binding|behavior\s*:)/i.test(attr.value)) {
          element.removeAttribute(attr.name);
        }
        if (name === 'target' && attr.value !== '_blank') element.removeAttribute(attr.name);
      }
      if (handlerReference) {
        const spec = pendingHandlers.get(handlerReference);
        // A reference is single-use. Unknown, replayed, or attacker-supplied
        // references simply produce an inert element.
        pendingHandlers.delete(handlerReference);
        if (spec) {
          element.setAttribute('data-on' + spec.type, spec.action);
          element.setAttribute('data-args', spec.argsJson);
          if (spec.extra.if) element.setAttribute('data-if', spec.extra.if);
          if (spec.extra.stop) element.setAttribute('data-stop', 'true');
          if (spec.extra.clear) element.setAttribute('data-clear', 'value');
        }
      }
      if (tag === 'a' && element.getAttribute('target') === '_blank') {
        element.setAttribute('rel', 'noopener noreferrer nofollow');
      }
    }
    return template;
  }
  function sanitize(value) {
    const clean = cleanTemplate(value);
    return nativeInner.get.call(clean);
  }
  function setHtml(element, value) {
    if (!element) throw new Error('setHtml: элемент не найден');
    const clean = cleanTemplate(value);
    nativeInner.set.call(element, '');
    element.appendChild(clean.content.cloneNode(true));
  }
  function insertHtml(element, position, value) {
    const clean = cleanTemplate(value);
    const holder = document.createElement('div');
    holder.appendChild(clean.content.cloneNode(true));
    element.insertAdjacentHTML(position, holder.innerHTML);
  }

  // ── declarative, non-eval event handlers ──
  const ACTIONS = new Set(('App.activateModel App.addMemory App.addSchedule App.addTask App.approveTool App.cancelDownload App.cancelJob App.cancelRegistration App.clearMemory App.clearNotices App.closeArtifact App.closeFilePicker App.closeOcrPreview App.confirmOpenOnlineEncoded App.confirmOpenOnlineMusicEncoded App.connectWifiIdx App.continueTool App.copyCode App.copyMsg App.createRegistration App.delTask App.deleteChat App.deleteCurrent App.deleteModel App.doneTask App.downloadModel App.exportChat App.fixKeyboard App.forgetMemory App.importModel App.importModelPath App.installModelPath App.loadMedia App.loadMusic App.mountModelStorage App.newChat App.openArtifact App.openChat App.openMediaEntry App.openMediaParent App.openMusicEntry App.openMusicParent App.openFilePicker App.refreshNet App.queueImage App.openRegistrationEncoded App.pickFiles App.pickPreset App.quick App.regenerate App.rejectTool App.removeAtt App.resumeJob App.retryTool App.runMaintenance App.runOcrIdx App.runTask App.saveImageBackend App.saveImageRemote App.savePrompt App.saveRemote App.saveRemoteFromForm App.saveSettings App.scanModelStorage App.scanWifi App.searchMedia App.searchMusic App.searchOnlineMedia App.searchOnlineMusic App.send App.stop App.testRemote App.toggleSide App.toggleTask App.toggleVision App.toggleWifi App.unloadModel App.uploadModel App.uploadModelFile App.verifyJob App.view App.wipeChats App.changeMediaRoot App.changeMusicRoot App.filterChats App.previewWhen App.remoteOff App.resetPrompt Wiz.back Wiz.next Wiz.pick Wiz.refresh Document.fileinput Document.tempV Location.reload').split(' '));
  function resolveToken(value, element, event) {
    if (Array.isArray(value)) return value.map(item => resolveToken(item, element, event));
    if (value && typeof value === 'object') {
      if (typeof value.$sparkos === 'string') {
        const kind = value.$sparkos;
        if (kind === 'value') return element.value;
        if (kind === 'checked') return element.checked;
        if (kind === 'files') return element.files;
        if (kind === 'element') return element;
        if (kind === 'dataset') return element.dataset[value.key || ''];
        if (kind === 'int') return parseInt(resolveToken(value.of, element, event) || value.fallback || 0, 10);
        if (kind === 'float') return parseFloat(resolveToken(value.of, element, event));
        if (kind === 'eventKey') return event.key;
        throw new Error('Unknown event token');
      }
      const out = {};
      for (const [key, item] of Object.entries(value)) out[key] = resolveToken(item, element, event);
      return out;
    }
    return value;
  }
  function dispatch(event) {
    const attribute = 'data-on' + event.type;
    const element = event.target.closest ? event.target.closest(`[${attribute}]`) : null;
    if (!element || element.disabled) return;
    const action = element.getAttribute(attribute);
    if (!ACTIONS.has(action)) return;
    if (element.dataset.if === 'target-self' && event.target !== element) return;
    if (element.dataset.if === 'enter' && event.key !== 'Enter') return;
    if (element.dataset.stop === 'true') event.stopPropagation();
    try {
      const raw = element.dataset.args || '[]';
      if (raw.length > 16_000) throw new Error('Слишком большие аргумент обработчика');
      const parsed = JSON.parse(raw);
      if (!Array.isArray(parsed)) throw new Error('Аргументы должны быть массивом');
      const args = resolveToken(parsed, element, event);
      let owner, fn;
      if (action === 'Document.fileinput') fn = () => document.getElementById('fileinput').click();
      else if (action === 'Document.tempV') fn = () => { document.getElementById('tempV').textContent = element.value; };
      else if (action === 'Location.reload') fn = () => location.reload();
      else {
        const [namespace, method] = action.split('.');
        owner = window[namespace];
        fn = owner && owner[method];
      }
      if (typeof fn !== 'function') throw new Error('Обработчик не найден');
      const result = fn.apply(owner, args);
      if (result && typeof result.catch === 'function') result.catch(error => console.error(error));
      if (element.dataset.clear === 'value') element.value = '';
    } catch (error) {
      console.error('SparkOS event handler rejected', error);
      if (window.App && typeof App.toast === 'function') App.toast('Действие отклонено: ' + error.message, 'err');
    }
  }
  for (const type of ['click', 'change', 'input', 'keydown']) {
    document.addEventListener(type, dispatch, true);
  }
  function ev(type, action, args = [], extra = {}) {
    if (!HANDLER_EVENTS.has(type)) throw new Error('Event not allowlisted: ' + type);
    if (!ACTIONS.has(action)) throw new Error('Action not allowlisted: ' + action);
    if (extra.if && !['enter', 'target-self'].includes(extra.if)) {
      throw new Error('Event condition not allowlisted');
    }
    const argsJson = JSON.stringify(args);
    if (typeof argsJson !== 'string' || argsJson.length > 16_000) {
      throw new Error('Invalid or excessive handler arguments');
    }
    const reference = newHandlerReference();
    if (pendingHandlers.size >= 8192) {
      pendingHandlers.delete(pendingHandlers.keys().next().value);
    }
    pendingHandlers.set(reference, {type, action, argsJson, extra: {...extra}});
    // No executable/data-on attribute is present until cleanTemplate() has
    // authenticated this reference. The reference itself is not emitted into
    // the final DOM, so replaying rendered markup does not replay a handler.
    return `data-sparkos-handler="${reference}"`;
  }

  // ── incremental SHA-256 for large model uploads ──
  const K = new Uint32Array([
    0x428a2f98,0x71374491,0xb5c0fbcf,0xe9b5dba5,0x3956c25b,0x59f111f1,0x923f82a4,0xab1c5ed5,
    0xd807aa98,0x12835b01,0x243185be,0x550c7dc3,0x72be5d74,0x80deb1fe,0x9bdc06a7,0xc19bf174,
    0xe49b69c1,0xefbe4786,0x0fc19dc6,0x240ca1cc,0x2de92c6f,0x4a7484aa,0x5cb0a9dc,0x76f988da,
    0x983e5152,0xa831c66d,0xb00327c8,0xbf597fc7,0xc6e00bf3,0xd5a79147,0x06ca6351,0x14292967,
    0x27b70a85,0x2e1b2138,0x4d2c6dfc,0x53380d13,0x650a7354,0x766a0abb,0x81c2c92e,0x92722c85,
    0xa2bfe8a1,0xa81a664b,0xc24b8b70,0xc76c51a3,0xd192e819,0xd6990624,0xf40e3585,0x106aa070,
    0x19a4c116,0x1e376c08,0x2748774c,0x34b0bcb5,0x391c0cb3,0x4ed8aa4a,0x5b9cca4f,0x682e6ff3,
    0x748f82ee,0x78a5636f,0x84c87814,0x8cc70208,0x90befffa,0xa4506ceb,0xbef9a3f7,0xc67178f2]);
  const rotr = (x, n) => (x >>> n) | (x << (32 - n));
  class Sha256 {
    constructor() {
      this.state = new Uint32Array([0x6a09e667,0xbb67ae85,0x3c6ef372,0xa54ff53a,0x510e527f,0x9b05688c,0x1f83d9ab,0x5be0cd19]);
      this.buffer = new Uint8Array(64); this.used = 0; this.bytes = 0;
    }
    compress(block, offset) {
      const w = new Uint32Array(64);
      for (let i = 0; i < 16; i++) {
        const j = offset + i * 4;
        w[i] = ((block[j] << 24) | (block[j+1] << 16) | (block[j+2] << 8) | block[j+3]) >>> 0;
      }
      for (let i = 16; i < 64; i++) {
        const a = w[i-15], b = w[i-2];
        const s0 = rotr(a,7) ^ rotr(a,18) ^ (a >>> 3);
        const s1 = rotr(b,17) ^ rotr(b,19) ^ (b >>> 10);
        w[i] = (w[i-16] + s0 + w[i-7] + s1) >>> 0;
      }
      let [a,b,c,d,e,f,g,h] = this.state;
      for (let i = 0; i < 64; i++) {
        const s1 = rotr(e,6) ^ rotr(e,11) ^ rotr(e,25);
        const ch = (e & f) ^ (~e & g);
        const t1 = (h + s1 + ch + K[i] + w[i]) >>> 0;
        const s0 = rotr(a,2) ^ rotr(a,13) ^ rotr(a,22);
        const maj = (a & b) ^ (a & c) ^ (b & c);
        const t2 = (s0 + maj) >>> 0;
        h=g; g=f; f=e; e=(d+t1)>>>0; d=c; c=b; b=a; a=(t1+t2)>>>0;
      }
      this.state[0]=(this.state[0]+a)>>>0; this.state[1]=(this.state[1]+b)>>>0;
      this.state[2]=(this.state[2]+c)>>>0; this.state[3]=(this.state[3]+d)>>>0;
      this.state[4]=(this.state[4]+e)>>>0; this.state[5]=(this.state[5]+f)>>>0;
      this.state[6]=(this.state[6]+g)>>>0; this.state[7]=(this.state[7]+h)>>>0;
    }
    update(data) {
      this.bytes += data.length;
      let offset = 0;
      if (this.used) {
        const take = Math.min(64 - this.used, data.length);
        this.buffer.set(data.subarray(0, take), this.used); this.used += take; offset = take;
        if (this.used === 64) { this.compress(this.buffer, 0); this.used = 0; }
      }
      while (offset + 64 <= data.length) { this.compress(data, offset); offset += 64; }
      if (offset < data.length) { this.buffer.set(data.subarray(offset), 0); this.used = data.length - offset; }
    }
    hex() {
      const bitLength = this.bytes * 8;
      const high = Math.floor(bitLength / 0x100000000);
      const low = bitLength >>> 0;
      this.update(new Uint8Array([0x80]));
      while (this.used !== 56) this.update(new Uint8Array([0]));
      const length = new Uint8Array(8);
      new DataView(length.buffer).setUint32(0, high); new DataView(length.buffer).setUint32(4, low);
      // Update length without including padding in the recorded bit count.
      const saved = this.bytes; this.bytes = 0; this.update(length); this.bytes = saved;
      return Array.from(this.state, word => word.toString(16).padStart(8, '0')).join('');
    }
  }
  async function sha256File(file) {
    const hash = new Sha256();
    const chunk = 4 * 1024 * 1024;
    for (let offset = 0; offset < file.size; offset += chunk) {
      hash.update(new Uint8Array(await file.slice(offset, Math.min(file.size, offset + chunk)).arrayBuffer()));
    }
    return hash.hex();
  }

  window.SparkSec = {fetch: secureFetch, rawFetch, sanitize, setHtml, insertHtml, cleanTemplate,
    ev, esc, sha256File, Sha256, sessionToken, unlockAdmin, adminStatus,
    // XHR uses the same exact-file challenge/confirmation as fetch, while
    // retaining browser upload progress events.
    prepareModelUpload: (input, init) => serialAdmin(() => prepareModelUpload(input, init))};
})();
