/* SparkOS setup wizard. All server data is untrusted display data. */
(() => {
  'use strict';

  const $ = selector => document.querySelector(selector);
  const $$ = selector => Array.from(document.querySelectorAll(selector));
  const sec = window.SparkSec;
  if (!sec) throw new Error('SparkSec is required for the setup wizard');
  const ACK = 'ERASE AND INSTALL SPARKOS';
  const DISK_RE = /^\/dev\/(?:sd[a-z]|mmcblk[0-9]+|nvme[0-9]+n[0-9]+)$/;
  const esc = value => sec.esc(value);

  function jsonOf(response) {
    return response.json().catch(() => ({}));
  }

  function errorText(error, fallback) {
    return error && error.message ? error.message : fallback;
  }

  const Wiz = {
    step: 0,
    info: {disks: [], requirements: {}, tools: {}, is_root: false, is_sudo: false},
    selDisk: null,
    poll: null,
    pollBusy: false,
    starting: false,
    installDone: false,
    error: null,
    rebootError: null,
    loadError: null,

    async init() {
      $('#next').addEventListener('click', () => {
        Promise.resolve(this.next()).catch(error => this.fail(error));
      });
      $('#back').addEventListener('click', () => this.back());
      await this.fetchInfo();
      this.render();
    },

    async fetchInfo() {
      try {
        const response = await sec.fetch('/api/setup/info');
        const data = await jsonOf(response);
        if (!response.ok) throw new Error(data.error || 'Не удалось получить сведения об установке');
        this.info = this.normalizeInfo(data);
        this.loadError = null;
      } catch (error) {
        this.info = {disks: [], requirements: {}, tools: {}, is_root: false, is_sudo: false};
        this.loadError = errorText(error, 'Нет связи с установщиком');
      }
    },

    async refresh() {
      if (this.starting || this.step === 3) return;
      await this.fetchInfo();
      this.render();
    },

    normalizeInfo(data) {
      const source = data && typeof data === 'object' ? data : {};
      const disks = Array.isArray(source.disks) ? source.disks.slice(0, 128).map(disk => {
        if (!disk || typeof disk !== 'object' || typeof disk.dev !== 'string' ||
            !DISK_RE.test(disk.dev) || disk.dev.length > 80 ||
            typeof disk.is_live !== 'boolean' ||
            !Number.isSafeInteger(disk.size_bytes) || disk.size_bytes <= 0 ||
            typeof disk.model !== 'string' || disk.model.length > 256) return null;
        const parts = Array.isArray(disk.parts) ? disk.parts.slice(0, 128).map(part => {
          if (!part || typeof part !== 'object') return null;
          if (typeof part.dev !== 'string' || typeof part.size !== 'string' ||
              typeof part.fs !== 'string' || typeof part.label !== 'string') return null;
          return {dev: part.dev.slice(0, 160), size: part.size.slice(0, 64),
            fs: part.fs.slice(0, 64), label: part.label.slice(0, 256)};
        }).filter(Boolean) : [];
        return {dev: disk.dev, size: typeof disk.size === 'string' ? disk.size.slice(0, 64) : '',
          size_bytes: disk.size_bytes, model: disk.model, removable: disk.removable === true,
          is_live: disk.is_live, parts};
      }).filter(Boolean) : [];
      const requirements = source.requirements && typeof source.requirements === 'object' ?
        source.requirements : {};
      const tools = source.tools && typeof source.tools === 'object' ? source.tools : {};
      return {disks, requirements, tools, is_root: source.is_root === true,
        is_sudo: source.is_sudo === true};
    },

    selected() {
      return (this.info.disks || []).find(disk => disk.dev === this.selDisk) || null;
    },

    canInstall() {
      // Legacy is_sudo means admin credential + fixed helper availability;
      // it is not a general-sudo check. The server still enforces admin gate.
      return !!(this.info.is_root || this.info.is_sudo);
    },

    setStep(step) {
      if (this.step === 3 && step !== 3) {
        clearTimeout(this.poll);
        this.poll = null;
      }
      this.step = step;
      $$('.step').forEach(element => {
        const number = Number(element.dataset.s);
        element.classList.toggle('on', number === step);
        element.classList.toggle('done', number < step);
      });
      this.render();
    },

    render() {
      const content = $('#content');
      const heading = $('#h1');
      const lead = $('#lead');
      const next = $('#next');
      const back = $('#back');
      const hint = $('#hint');
      back.classList.toggle('hidden', this.step === 0 || this.step >= 3);
      next.classList.remove('danger');
      hint.textContent = '';
      sec.setHtml(content, '');
      lead.textContent = '';

      if (this.step === 0) {
        heading.textContent = 'Добро пожаловать';
        lead.textContent = 'SparkOS установится на выбранный диск. Сначала проверьте требования и сохраните резервную копию важных данных.';
        const requirements = this.info.requirements || {};
        const tools = this.info.tools || {};
        const toolsOk = Object.values(tools).every(value => typeof value === 'string' && value.length > 0);
        const ram = Number(requirements.ram_gb);
        const ramOk = Number.isFinite(ram) && ram >= 2;
        const uefi = requirements.uefi === true;
        const secureBoot = requirements.secure_boot === true;
        const canInstall = this.canInstall();
        sec.setHtml(content, `
          <div class="ver ${ramOk ? 'ok' : 'bad'}">
            <div class="l"><b>Память</b> · ${esc(Number.isFinite(ram) ? ram : '?')} ГБ</div>
            <span class="tag ${ramOk ? 'ok' : 'bad'}">${ramOk ? 'достаточно' : 'мало (нужно 2 ГБ)'}</span>
          </div>
          <div class="ver ok">
            <div class="l"><b>Загрузка</b> · ${uefi ? 'UEFI' + (secureBoot ? ' + Secure Boot' : '') : 'BIOS (legacy)'}</div>
            <span class="tag ok">проверяется установщиком</span>
          </div>
          <div class="ver ${toolsOk ? 'ok' : 'bad'}">
            <div class="l"><b>Инструменты установки</b> · ${toolsOk ? 'все на месте' : 'чего-то не хватает'}</div>
            <span class="tag ${toolsOk ? 'ok' : 'bad'}">${toolsOk ? 'готово' : 'проверьте ISO'}</span>
          </div>
          <div class="ver ${canInstall ? 'ok' : 'bad'}">
            <div class="l"><b>Admin-доступ к записи диска</b> · ${canInstall ? 'доступен' : 'не настроен'}</div>
            <span class="tag ${canInstall ? 'ok' : 'bad'}">${canInstall ? 'потребуется подтверждение' : 'создаётся одной командой ниже'}</span>
          </div>
          ${!canInstall ? `<div class="warnbox"><div><b>Admin-доступ ещё не создан — сделайте это один раз за live-сессию.</b>
            <div class="sub" style="margin-top:8px;line-height:1.9;color:#c9cede">
            1. Нажмите <b>Ctrl+Alt+F2</b> — откроется текстовый терминал.<br>
            2. Войдите как <b>root</b> (пароль пустой — просто Enter).<br>
            3. Выполните: <span class="mono">/usr/local/sbin/sparkos-admin-bootstrap</span><br>
            4. Перепишите показанный токен — он выводится <b>один раз</b>.<br>
            5. Вернитесь сюда и нажмите «Проверить снова».
            </div>
            <div class="sub" style="margin-top:9px;line-height:1.7;color:#9aa1b5">
            Если терминал молчит (чёрный экран) или root не пускает: перезагрузитесь,
            в меню загрузки на любом пункте нажмите <b>e</b>, добавьте в строку
            <span class="mono">linux</span> параметр
            <span class="mono">systemd.unit=rescue.target</span>, загрузитесь в консоль,
            выполните команду выше, затем <span class="mono">systemctl default</span>
            (без перезагрузки — иначе токен потеряется).
            </div></div></div>
            <button class="btn" style="margin-top:10px" ${sec.ev('click', 'Wiz.refresh', [])}>Проверить снова</button>` : ''}
          ${this.loadError ? `<div class="warnbox"><div><b>Не удалось загрузить сведения.</b><br>${esc(this.loadError)}</div></div>` : ''}
          <div class="box" style="margin-top:14px">
            <b>Используйте только тестовый диск и изолированную проверку.</b>
            <div class="sub">Этот remediation draft не является сертификатом безопасности. Перед записью проверьте identity диска, backup и загрузку в disposable VM.</div>
          </div>`);
        next.textContent = 'Далее';
        next.disabled = !!this.loadError;
      }

      if (this.step === 1) {
        heading.textContent = 'Куда установить';
        lead.textContent = 'Выберите диск. Он будет полностью очищен; живой установочный носитель заблокирован.';
        const disks = this.info.disks || [];
        if (!disks.length) {
          sec.setHtml(content, '<div class="box"><b>Подходящие диски не найдены</b><div class="sub">Проверьте, что система загружена с установочного носителя, и обновите страницу.</div></div>');
        } else {
          const cards = disks.map(disk => {
            const handler = disk.is_live ? '' : sec.ev('click', 'Wiz.pick', [disk.dev]);
            const parts = disk.parts.length ? disk.parts.map(part =>
              `${esc(part.dev)} ${esc(part.size)}${part.fs ? ' ' + esc(part.fs) : ''}`).join(' · ') : 'разделов нет';
            return `<div class="disk ${disk.is_live ? 'dis' : ''} ${this.selDisk === disk.dev ? 'sel' : ''}" ${handler}>
              <div class="ic">Диск</div>
              <div class="b">
                <div class="nm">${esc(disk.dev)} · ${esc(disk.size)}
                  ${disk.removable ? '<span class="tag">съёмный</span>' : ''}
                  ${disk.is_live ? '<span class="tag bad">живой носитель — заблокирован</span>' : ''}
                </div>
                <div class="meta">${esc(disk.model || 'модель не указана')}</div>
                <div class="parts">разделы: ${parts}</div>
              </div>
              <div class="check">${this.selDisk === disk.dev ? '✓' : ''}</div>
            </div>`;
          }).join('');
          sec.setHtml(content, cards);
        }
        next.textContent = 'Далее';
        const disk = this.selected();
        next.disabled = !disk || disk.is_live;
      }

      if (this.step === 2) {
        const disk = this.selected();
        if (!disk || disk.is_live) { this.setStep(1); return; }
        heading.textContent = 'Подтверждение';
        lead.textContent = 'Последняя проверка перед безвозвратным стиранием выбранного диска.';
        sec.setHtml(content, `
          <div class="box">
            <b>Диск: ${esc(disk.dev)} · ${esc(disk.size)} · ${esc(disk.model || '')}</b>
            <div class="sub" style="margin-top:7px">Будет создана разметка GPT и три раздела:</div>
            <div class="sub mono" style="margin-top:8px;font-size:12.3px;line-height:1.8">
              /dev/…1 → 512 МБ, FAT32, ESP (EFI)<br>
              /dev/…2 → 1 МБ, BIOS-boot<br>
              /dev/…3 → весь остаток, ext4, root
            </div>
          </div>
          <div class="warnbox"><div><b>Всё содержимое ${esc(disk.dev)} будет удалено безвозвратно.</b><br>
          Проверьте модель и размер: ${esc(disk.model || 'модель не указана')}, ${esc(String(disk.size_bytes))} байт.</div></div>
          ${!this.canInstall() ? `<div class="warnbox"><div><b>Нет admin-доступа — установка заблокирована до его создания.</b>
            <div class="sub" style="margin-top:7px;line-height:1.9;color:#c9cede">
            Ctrl+Alt+F2 → войти <b>root</b> (пароль пустой) → выполнить <span class="mono">/usr/local/sbin/sparkos-admin-bootstrap</span>
            → переписать токен (показывается один раз) → вернуться сюда и нажать «Проверить снова».
            Если терминал молчит или root не пускает — запасной путь (rescue-режим)
            описан на первом шаге.
            </div></div></div>
            <button class="btn" style="margin-top:10px" ${sec.ev('click', 'Wiz.refresh', [])}>Проверить снова</button>
            <div style="height:14px"></div>` : ''}
          <label for="ack" class="sub">Введите точно: <span class="mono">${ACK}</span></label>
          <input id="ack" class="mono" autocomplete="off" spellcheck="false" style="width:100%;margin-top:8px;padding:11px;background:#0b0c10;color:#fff;border:1px solid #596179;border-radius:8px">`);
        const ack = $('#ack');
        const update = () => {
          next.disabled = !this.canInstall() || !ack || ack.value !== ACK || this.starting;
        };
        if (ack) ack.addEventListener('input', update);
        next.textContent = this.canInstall() ? 'Установить' : 'Нет admin-доступа';
        next.classList.add('danger');
        update();
      }

      if (this.step === 3) {
        heading.textContent = 'Установка';
        lead.textContent = 'Не выключайте питание. Результат будет принят только после done-marker установщика.';
        sec.setHtml(content, `<div class="prog">
          <div class="pct" id="pct">0%</div><div class="bar"><i id="bar"></i></div>
          <div class="now" id="now">Подготовка…</div><div class="log" id="log"></div>
        </div>`);
        next.textContent = 'Устанавливаю…';
        next.disabled = true;
        this.startPoll();
      }

      if (this.step === 4) {
        heading.textContent = this.error ? 'Установка не завершилась' : 'Установщик завершил работу';
        if (this.error) {
          sec.setHtml(content, `<div class="donebox"><h2>Установка не завершилась</h2>
            <p>${esc(this.error)}</p><p class="mini">Журнал: /var/log/sparkos-install.log на установочном носителе</p></div>`);
          next.textContent = 'Попробовать снова';
          next.disabled = false;
          back.classList.remove('hidden');
        } else {
          sec.setHtml(content, `<div class="donebox"><h2>Done-marker получен</h2>
            <p>Установщик сообщил о завершении. Это ещё не доказательство успешной загрузки: проверьте диск в изолированной VM или на тестовом оборудовании.</p></div>
            ${this.rebootError ? `<div class="warnbox"><div><b>Перезагрузка не запущена.</b><br>${esc(this.rebootError)}</div></div>` : ''}
            <div class="box"><b>Перед перезагрузкой</b><div class="sub">Убедитесь, что выбран именно тестовый диск и сохранены важные данные.</div></div>`);
          next.textContent = this.rebootError ? 'Повторить перезагрузку' : 'Перезагрузиться для проверки';
          next.disabled = !this.installDone;
        }
      }
    },

    pick(dev) {
      const disk = (this.info.disks || []).find(item => item.dev === dev);
      if (!disk || disk.is_live || this.starting) return;
      this.selDisk = dev;
      this.installDone = false;
      this.error = null;
      this.rebootError = null;
      this.render();
    },

    async next() {
      if (this.starting) return;
      if (this.step === 0) return this.setStep(1);
      if (this.step === 1) {
        const disk = this.selected();
        if (!disk || disk.is_live) return;
        return this.setStep(2);
      }
      if (this.step === 2) return this.startInstall();
      if (this.step === 3) return;
      if (this.step === 4) {
        if (this.error) { this.error = null; return this.setStep(1); }
        return this.reboot();
      }
    },

    back() {
      if (this.starting || this.step === 3) return;
      if (this.step === 4 && !this.error) return;
      if (this.step === 4 && this.error) { this.error = null; return this.setStep(1); }
      this.setStep(Math.max(0, this.step - 1));
    },

    fail(error) {
      this.starting = false;
      this.error = errorText(error, 'Операция отклонена');
      this.setStep(4);
    },

    async startInstall() {
      if (this.starting) return;
      const disk = this.selected();
      const ack = $('#ack') ? $('#ack').value : '';
      if (!disk || disk.is_live) { this.setStep(1); return; }
      if (ack !== ACK) {
        $('#hint').textContent = 'Введите точную фразу подтверждения.';
        return;
      }
      if (!Number.isSafeInteger(disk.size_bytes) || disk.size_bytes <= 0 || typeof disk.model !== 'string') {
        $('#hint').textContent = 'Обновите список дисков: identity диска неполная.';
        return;
      }
      this.starting = true;
      this.error = null;
      $('#next').disabled = true;
      $('#next').textContent = 'Запускаю…';
      const payload = {disk: disk.dev, ack: ACK,
        expected: {size_bytes: disk.size_bytes, model: disk.model}};
      try {
        const response = await sec.fetch('/api/setup/install', {
          method: 'POST', headers: {'Content-Type': 'application/json'},
          body: JSON.stringify(payload),
        });
        const data = await jsonOf(response);
        if (!response.ok) throw new Error(data.error || 'Не удалось начать установку');
        this.installDone = false;
        this.setStep(3);
      } catch (error) {
        this.error = errorText(error, 'Нет связи с установщиком');
        this.setStep(4);
      } finally {
        this.starting = false;
        if (this.step === 2) this.render();
      }
    },

    startPoll() {
      clearTimeout(this.poll);
      const tick = async () => {
        if (this.step !== 3 || this.pollBusy) return;
        this.pollBusy = true;
        try {
          const response = await sec.fetch('/api/setup/progress');
          const data = await jsonOf(response);
          if (!response.ok) throw new Error(data.error || 'Не удалось получить прогресс');
          const rawPercent = Number(data.percent);
          const percent = Number.isFinite(rawPercent) ? Math.max(0, Math.min(100, rawPercent)) : 0;
          if ($('#pct')) $('#pct').textContent = percent + '%';
          if ($('#bar')) $('#bar').style.width = percent + '%';
          if ($('#now')) $('#now').textContent = typeof data.line === 'string' ? data.line : 'работаю…';
          const log = $('#log');
          if (log && typeof data.tail === 'string') { log.textContent = data.tail; log.scrollTop = log.scrollHeight; }
          if (typeof data.error === 'string' && data.error) {
            this.error = data.error;
            this.installDone = false;
            this.setStep(4);
            return;
          }
          if (data.done === true) {
            this.error = null;
            this.installDone = true;
            this.setStep(4);
            return;
          }
        } catch (error) {
          // A transient disconnect is not success. Keep polling and do not
          // enable reboot unless the server later returns done === true.
        } finally {
          this.pollBusy = false;
        }
        if (this.step === 3) this.poll = setTimeout(tick, 700);
      };
      this.poll = setTimeout(tick, 0);
    },

    async reboot() {
      const disk = this.selected();
      if (!this.installDone || !disk || this.starting) return;
      this.starting = true;
      this.rebootError = null;
      $('#next').disabled = true;
      $('#next').textContent = 'Перезагружаюсь…';
      try {
        const response = await sec.fetch('/api/setup/reboot', {
          method: 'POST', headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({disk: disk.dev}),
        });
        const data = await jsonOf(response);
        if (!response.ok) throw new Error(data.error || 'Перезагрузка отклонена');
        sec.setHtml(document.body, `<div style="height:100vh;display:grid;place-items:center;text-align:center;font-family:system-ui;background:#0b0c10;color:#9aa1b5">
          <div><div style="font-size:44px;margin-bottom:10px">✦</div>
          <div style="font-size:17px;color:#eceef4">Перезагрузка…</div>
          <div style="font-size:13px;margin-top:8px">Дождитесь выключения экрана перед извлечением носителя.<br>
          Если загрузка не удалась, вернитесь в живую систему и проверьте журнал.</div></div></div>`);
      } catch (error) {
        this.rebootError = errorText(error, 'Перезагрузка не запущена');
        this.error = null;
        this.starting = false;
        this.setStep(4);
      }
    },
  };

  window.Wiz = Wiz;
  document.addEventListener('DOMContentLoaded', () => {
    Wiz.init().catch(error => Wiz.fail(error));
  });
})();
