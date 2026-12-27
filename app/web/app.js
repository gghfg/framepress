/* 帧压 FramePress · 前端交互
   原生 JavaScript，无框架、无外部依赖。所有视频处理都由本地 Python 服务与 FFmpeg 完成。 */
(() => {
  'use strict';

  const $ = (id) => document.getElementById(id);
  const SVG_NS = 'http://www.w3.org/2000/svg';
  const MB = 1024 * 1024;
  const GB = 1024 * MB;
  const summaryViewIds = {
    empty: 'summaryEmpty',
    idle: 'summaryIdle',
    progress: 'summaryProgress',
    result: 'summaryResult',
  };
  const modeLabels = { quality: '画质优先', bitrate: '指定码率', target: '目标体积' };
  const modeHints = {
    quality: '固定画质，按画面复杂度自动分配码率；不用猜码率，体积由画面决定。',
    bitrate: '由你指定平均视频码率，两遍编码会尽量贴近这个数值。',
    target: '输入希望的最终文件大小，工具自动反推码率；两遍编码后如果偏差超过 2%，会自动微调码率再编码。',
  };
  const speedShort = { veryslow: '极致', slow: '慢速', medium: '标准', fast: '快速', veryfast: '极速' };
  const speedHints = {
    veryslow: '最慢，但通常能在同等画质下得到最小体积。',
    slow: '更慢，通常能用更小体积达到同等画质。',
    medium: '速度与压缩率的平衡点，推荐大多数情况使用。',
    fast: '编码更快，同等画质下体积通常会略大。',
    veryfast: '最快，适合只想快速拿到结果的情况。',
  };
  const audioLabels = { 64: '轻量', 96: '小体积', 128: '标准', 160: '较佳', 192: '高保真', 256: '很充裕' };

  const state = {
    config: null,
    engine: null,
    media: null,

    level: 'medium',
    mode: 'quality',
    crf: 23,
    resolution: '1080',
    fps: 'source',
    speed: 'medium',
    audioEnabled: true,
    audioBitrateKbps: 128,
    videoBitrateKbps: null,
    targetSizeMB: null,

    plan: null,
    planError: null,
    planPending: false,
    planSeq: 0,
    planTimer: null,

    uploading: false,
    uploadXhr: null,
    uploadAbortIntentional: false,

    active: false,
    starting: false,
    jobId: null,
    jobPlan: null,
    jobError: null,
    pollTimer: null,
    pollFailures: 0,
    pollToken: 0,

    result: null,
    everDone: false,
    view: 'empty',
  };

  // -----------------------------------------------------------------------
  // 小工具
  // -----------------------------------------------------------------------

  function clamp(value, minimum, maximum) {
    return Math.min(maximum, Math.max(minimum, value));
  }

  function createIcon(name, className = 'icon') {
    const svg = document.createElementNS(SVG_NS, 'svg');
    svg.setAttribute('class', className);
    svg.setAttribute('aria-hidden', 'true');
    const use = document.createElementNS(SVG_NS, 'use');
    use.setAttribute('href', `#i-${name}`);
    svg.append(use);
    return svg;
  }

  function spanEl(className, text) {
    const node = document.createElement('span');
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = text;
    return node;
  }

  function formatSize(bytes) {
    if (bytes === null || bytes === undefined) return '—';
    const number = Number(bytes);
    if (!Number.isFinite(number)) return '—';
    const sign = number < 0 ? '-' : '';
    const abs = Math.abs(number);
    if (abs < 1024) return `${sign}${Math.round(abs)} B`;
    let unit;
    let value;
    if (abs >= 1024 ** 4) {
      unit = 'TB';
      value = abs / 1024 ** 4;
    } else if (abs >= 1024 ** 3) {
      unit = 'GB';
      value = abs / 1024 ** 3;
    } else if (abs >= 1024 ** 2) {
      unit = 'MB';
      value = abs / 1024 ** 2;
    } else {
      unit = 'KB';
      value = abs / 1024;
    }
    let decimals;
    if (unit === 'GB' || unit === 'TB') decimals = value >= 100 ? 1 : 2;
    else if (unit === 'MB') decimals = value >= 10 ? 1 : 2;
    else decimals = value >= 100 ? 0 : 1;
    return `${sign}${value.toFixed(decimals)} ${unit}`;
  }

  function formatBitrate(kbps) {
    if (kbps === null || kbps === undefined) return '—';
    const number = Number(kbps);
    if (!Number.isFinite(number) || number <= 0) return '—';
    if (number >= 1000) {
      const value = number / 1000;
      const text = value.toFixed(value >= 10 ? 1 : 2).replace(/\.?0+$/, '');
      return `${text} Mbps`;
    }
    return `${Math.round(number)} kbps`;
  }

  function formatClock(seconds) {
    const total = Math.max(0, Math.round(Number(seconds) || 0));
    const hours = Math.floor(total / 3600);
    const minutes = Math.floor((total % 3600) / 60);
    const secs = total % 60;
    const mm = String(minutes).padStart(2, '0');
    const ss = String(secs).padStart(2, '0');
    return hours > 0 ? `${hours}:${mm}:${ss}` : `${mm}:${ss}`;
  }

  function formatFps(fps) {
    if (fps === null || fps === undefined) return '未知';
    const number = Number(fps);
    if (!Number.isFinite(number) || number <= 0) return '未知';
    const rounded = Math.round(number);
    if (Math.abs(number - rounded) < 0.01) return `${rounded} fps`;
    return `${Number(number.toFixed(2))} fps`;
  }

  function formatSpeed(speed) {
    const number = Number(speed);
    if (!Number.isFinite(number) || number <= 0) return '—';
    return `${number >= 10 ? number.toFixed(1) : number.toFixed(2)}×`;
  }

  function formatNumber(value, digits = 2) {
    if (value === null || value === undefined) return '';
    const number = Number(value);
    if (!Number.isFinite(number)) return '';
    return String(Number(number.toFixed(digits)));
  }

  function formatPercentValue(percent) {
    if (!Number.isFinite(percent)) return '—';
    return `${Number(percent.toFixed(1))}%`;
  }

  function codecName(codec) {
    if (!codec) return '';
    const map = {
      h264: 'H.264',
      avc1: 'H.264',
      hevc: 'H.265',
      h265: 'H.265',
      vp8: 'VP8',
      vp9: 'VP9',
      av1: 'AV1',
      mpeg4: 'MPEG-4',
      mpeg2video: 'MPEG-2',
      prores: 'ProRes',
      mjpeg: 'Motion JPEG',
      aac: 'AAC',
      mp3: 'MP3',
      opus: 'Opus',
      vorbis: 'Vorbis',
      ac3: 'AC-3',
      eac3: 'E-AC-3',
      flac: 'FLAC',
      pcm_s16le: 'PCM',
    };
    return map[String(codec).toLowerCase()] || String(codec).toUpperCase();
  }

  function bitDepthHint(pixFmt) {
    if (!pixFmt) return '';
    const match = /(\d{2})(?:le|be)$/.exec(String(pixFmt));
    if (!match) return '';
    const depth = Number(match[1]);
    return depth > 8 ? ` · ${depth}-bit` : '';
  }

  function codecDisplay(media) {
    return `${codecName(media.videoCodec)}${bitDepthHint(media.pixFmt)}`;
  }

  function shortResLabel(value) {
    const map = { source: '原分辨率', 2160: '4K', 1440: '2K', 1080: '1080p', 720: '720p', 480: '480p', 360: '360p' };
    return map[String(value)] || String(value);
  }

  function findLevel(levelId) {
    if (!state.config) return null;
    return state.config.levels.find((item) => item.id === levelId) || null;
  }

  function currentPreset() {
    return findLevel(state.level);
  }

  function speedLabel(value) {
    if (!state.config) return value;
    const item = state.config.speeds.find((entry) => entry.value === value);
    return item ? item.label : value;
  }

  function mediaHasAudio() {
    return Boolean(state.media && state.media.hasAudio);
  }

  function sourceVideoKbps() {
    if (!state.media) return null;
    if (Number.isFinite(Number(state.media.videoBitrateKbps)) && Number(state.media.videoBitrateKbps) > 0) {
      return Number(state.media.videoBitrateKbps);
    }
    if (Number.isFinite(Number(state.media.bitrateKbps)) && Number(state.media.bitrateKbps) > 0) {
      return Number(state.media.bitrateKbps) * 0.92;
    }
    return null;
  }

  function roundKbps(value) {
    let rounded;
    if (value >= 5000) rounded = Math.round(value / 100) * 100;
    else if (value >= 1000) rounded = Math.round(value / 50) * 50;
    else rounded = Math.round(value / 10) * 10;
    return clamp(rounded, 50, 100000);
  }

  function prettyTargetMB(raw) {
    let value;
    if (raw >= 100) value = Math.round(raw / 5) * 5;
    else if (raw >= 10) value = Math.round(raw);
    else if (raw >= 1) value = Math.round(raw * 10) / 10;
    else value = Math.round(raw * 100) / 100;
    return clamp(Number(value.toFixed(2)), 0.1, 20480);
  }

  function defaultBitrateFor(preset) {
    const source = sourceVideoKbps();
    if (!source) return null;
    const ratio = preset && Number.isFinite(Number(preset.bitrateRatio)) ? Number(preset.bitrateRatio) : 0.46;
    return roundKbps(source * ratio);
  }

  function defaultTargetFor() {
    if (!state.media || !state.media.sizeBytes) return null;
    return prettyTargetMB((Number(state.media.sizeBytes) / MB) * 0.35);
  }

  function targetDimsFor(media, resolution) {
    if (!media) return null;
    const width = Number(media.width) || 0;
    const height = Number(media.height) || 0;
    if (!width || !height) return null;
    if (resolution === 'source') return { width, height };
    const cap = Number(resolution) || 0;
    const shortSide = Math.min(width, height);
    if (!cap || shortSide <= cap) return { width, height };
    const scale = cap / shortSide;
    return {
      width: Math.max(2, Math.round((width * scale) / 2) * 2),
      height: Math.max(2, Math.round((height * scale) / 2) * 2),
    };
  }

  function buildSettings() {
    const settings = {
      mode: state.mode,
      resolution: state.resolution,
      speed: state.speed,
      fps: state.fps,
      audioEnabled: Boolean(state.audioEnabled),
      audioBitrateKbps: Number(state.audioBitrateKbps),
      crf: Number(state.crf),
    };
    if (state.mode === 'bitrate') settings.videoBitrateKbps = state.videoBitrateKbps;
    if (state.mode === 'target') settings.targetSizeMB = state.targetSizeMB;
    return settings;
  }

  function setInlineMessage(container, text, iconName = 'alert') {
    container.replaceChildren();
    if (!text) {
      container.hidden = true;
      return;
    }
    container.hidden = false;
    container.append(createIcon(iconName), spanEl('', text));
  }

  function setThumbImage(image, fallback, url, alt = '') {
    if (url) {
      if (image.dataset.src !== url) {
        image.dataset.src = url;
        image.src = url;
      }
      image.alt = alt;
      image.hidden = false;
      if (fallback) fallback.hidden = true;
    } else {
      image.hidden = true;
      if (fallback) fallback.hidden = false;
    }
  }

  function toast(message, type = 'info', duration = 4200) {
    const container = $('toastContainer');
    if (!container) return;
    while (container.children.length >= 4) container.firstElementChild.remove();
    const element = document.createElement('div');
    element.className = `toast toast-${type}`;
    element.setAttribute('role', type === 'error' ? 'alert' : 'status');
    const iconWrap = spanEl('toast-icon');
    iconWrap.append(createIcon(type === 'success' ? 'check' : type === 'error' || type === 'warning' ? 'alert' : 'info'));
    const messageNode = spanEl('toast-msg', message);
    const closeButton = document.createElement('button');
    closeButton.type = 'button';
    closeButton.className = 'toast-close';
    closeButton.setAttribute('aria-label', '关闭提示');
    closeButton.append(createIcon('close'));
    let timer = null;
    const dismiss = () => {
      if (timer) clearTimeout(timer);
      element.classList.add('is-leaving');
      setTimeout(() => element.remove(), 230);
    };
    closeButton.addEventListener('click', dismiss);
    element.addEventListener('mouseenter', () => {
      if (timer) clearTimeout(timer);
    });
    element.addEventListener('mouseleave', () => {
      timer = setTimeout(dismiss, 1600);
    });
    element.append(iconWrap, messageNode, closeButton);
    container.append(element);
    timer = setTimeout(dismiss, duration);
  }

  // -----------------------------------------------------------------------
  // 启动与健康检查
  // -----------------------------------------------------------------------

  async function init() {
    bindEvents();
    try {
      const response = await fetch('/api/health', { cache: 'no-store' });
      let data = null;
      try {
        data = await response.json();
      } catch (_) {
        data = null;
      }
      if (!response.ok || !data || !data.config) {
        throw new Error((data && data.error) || `本地服务返回异常（HTTP ${response.status}）`);
      }
      state.config = data.config;
      state.engine = data.engine;
      $('appVersion').textContent = `v${data.version || '1.0.0'}`;
      populateControls();
      renderLevelCards();
      applyLevel('medium', { silent: true });
      showSummaryView('empty');
      updateEngineUI();
    } catch (error) {
      console.error(error);
      state.engine = { ready: false, message: '无法连接本地服务。' };
      updateEngineUI('无法连接本地服务。请确认已通过启动脚本运行本工具，然后刷新页面。');
      toast('无法连接本地服务，请确认程序仍在运行后刷新页面。', 'error', 7000);
    }
  }

  function engineReady() {
    return Boolean(state.engine && state.engine.ready && state.config);
  }

  function updateEngineUI(connectionError = null) {
    const pill = $('enginePill');
    const text = $('engineText');
    const alert = $('engineAlert');
    const alertText = $('engineAlertText');
    const codeBlock = alert.querySelector('code');
    const dropzone = $('dropzone');
    if (state.engine && state.engine.ready) {
      pill.classList.remove('is-error');
      pill.classList.add('is-ready');
      if (state.engine.kind === 'browser') {
        const threads = Number(state.engine.threads) || 1;
        text.textContent = threads > 1 ? `浏览器引擎已就绪 · ${threads} 线程` : '浏览器引擎已就绪 · 单线程';
      } else {
        text.textContent = '本地引擎已就绪';
      }
      pill.title = state.engine.version || 'FFmpeg 已就绪';
      alert.hidden = true;
      dropzone.classList.remove('is-disabled');
      dropzone.setAttribute('aria-disabled', 'false');
      return;
    }
    pill.classList.remove('is-ready');
    pill.classList.add('is-error');
    const browserEngine = state.engine && state.engine.kind === 'browser';
    text.textContent = state.config
      ? browserEngine ? '浏览器引擎未就绪' : '压缩引擎未就绪'
      : '本地服务未连接';
    alert.hidden = false;
    const message = connectionError || (state.engine && state.engine.message) || 'FFmpeg 运行环境尚未准备好。';
    alertText.textContent = message;
    if (codeBlock) {
      codeBlock.hidden = Boolean(connectionError) || !state.config;
    }
    dropzone.classList.add('is-disabled');
    dropzone.setAttribute('aria-disabled', 'true');
  }

  function populateControls() {
    const config = state.config;
    fillSelect($('resolutionSelect'), config.resolutions.map((item) => ({ value: String(item.value), label: item.label })));
    fillSelect($('fpsSelect'), config.fpsChoices.map((item) => ({ value: String(item.value), label: item.label })));
    fillSelect($('speedSelect'), config.speeds.map((item) => ({ value: String(item.value), label: item.label })));
    fillSelect(
      $('audioBitrateSelect'),
      config.audioBitrates.map((kbps) => ({ value: String(kbps), label: `${kbps} kbps${audioLabels[kbps] ? ' · ' + audioLabels[kbps] : ''}` })),
    );
    const limits = config.limits;
    $('crfRange').min = String(limits.minCrf);
    $('crfRange').max = String(limits.maxCrf);
    $('videoBitrate').min = String(limits.minVideoKbps);
    $('videoBitrate').max = String(limits.maxVideoKbps);
    $('targetSize').min = String(limits.minTargetMB);
    $('targetSize').max = String(limits.maxTargetMB);
  }

  function fillSelect(select, items) {
    select.replaceChildren();
    for (const item of items) {
      const option = document.createElement('option');
      option.value = item.value;
      option.textContent = item.label;
      select.append(option);
    }
  }

  function renderLevelCards() {
    const grid = $('levelGrid');
    grid.replaceChildren();
    for (const level of state.config.levels) {
      const card = document.createElement('button');
      card.type = 'button';
      card.className = 'level-card';
      card.dataset.level = level.id;
      card.setAttribute('role', 'radio');
      card.setAttribute('aria-checked', String(level.id === state.level));
      card.tabIndex = level.id === state.level ? 0 : -1;

      const top = spanEl('level-top');
      top.append(spanEl('level-tag', level.tag), (() => {
        const radio = spanEl('level-radio');
        radio.append(createIcon('check'));
        return radio;
      })());
      const name = spanEl('level-name', level.name);
      const description = spanEl('level-desc', level.description);
      const meta = spanEl('level-meta');
      const parts = [
        `CRF ${level.crf}`,
        shortResLabel(level.resolution),
        `音频 ${level.audioBitrateKbps}k`,
        speedShort[level.speed] || level.speed,
      ];
      for (const part of parts) meta.append(spanEl('', part));
      card.append(top, name, description, meta);
      grid.append(card);
    }
  }

  function applyLevel(levelId, options = {}) {
    const preset = findLevel(levelId);
    if (!preset) return;
    const { silent = false, keepMode = false } = options;
    state.level = levelId;
    state.crf = Number(preset.crf);
    state.speed = preset.speed;
    state.resolution = String(preset.resolution);
    state.fps = 'source';
    state.audioEnabled = true;
    state.audioBitrateKbps = Number(preset.audioBitrateKbps);
    // 切换等级时保留用户在当前模式里已经填好的目标：指定码率 / 目标体积是明确的压缩目标，
    // 不应该因为换一档画质、分辨率与编码速度就被重置成默认值。
    const keepBitrate = keepMode && state.mode === 'bitrate'
      && state.videoBitrateKbps !== null && Number.isFinite(Number(state.videoBitrateKbps));
    const keepTarget = keepMode && state.mode === 'target'
      && state.targetSizeMB !== null && Number.isFinite(Number(state.targetSizeMB));
    state.videoBitrateKbps = keepBitrate ? Number(state.videoBitrateKbps) : defaultBitrateFor(preset);
    state.targetSizeMB = keepTarget ? Number(state.targetSizeMB) : defaultTargetFor();
    if (!keepMode) state.mode = 'quality';
    if (!silent) {
      state.jobError = null;
      clearTimeout(state.planTimer);
      syncControls();
      schedulePlan(0);
    } else {
      syncControls();
    }
  }

  // -----------------------------------------------------------------------
  // 设置界面同步
  // -----------------------------------------------------------------------

  function syncControls() {
    if (!state.config) return;
    document.querySelectorAll('#levelGrid .level-card').forEach((card) => {
      const active = card.dataset.level === state.level;
      card.classList.toggle('is-active', active);
      card.setAttribute('aria-checked', String(active));
      card.tabIndex = active ? 0 : -1;
    });
    updateCustomBadge();

    for (const mode of Object.keys(modeLabels)) {
      const tab = $(`modeTab-${mode}`);
      const active = state.mode === mode;
      tab.classList.toggle('is-active', active);
      tab.setAttribute('aria-selected', String(active));
      tab.tabIndex = active ? 0 : -1;
    }
    $('paneQuality').hidden = state.mode !== 'quality';
    $('paneBitrate').hidden = state.mode !== 'bitrate';
    $('paneTarget').hidden = state.mode !== 'target';
    $('modeHint').textContent = modeHints[state.mode];

    $('crfRange').value = String(state.crf);
    $('crfValue').textContent = String(state.crf);
    updateCrfFill(Number(state.crf));
    $('videoBitrate').value = state.videoBitrateKbps === null ? '' : String(state.videoBitrateKbps);
    $('targetSize').value = state.targetSizeMB === null ? '' : formatNumber(state.targetSizeMB, 2);
    $('targetSourceSize').textContent = state.media ? formatSize(state.media.sizeBytes) : '—';
    const sourceKbps = sourceVideoKbps();
    $('sourceVideoBitrate').textContent = sourceKbps ? formatBitrate(sourceKbps) : '—';

    $('resolutionSelect').value = String(state.resolution);
    $('fpsSelect').value = String(state.fps);
    $('speedSelect').value = state.speed;
    $('audioBitrateSelect').value = String(state.audioBitrateKbps);
    const hasAudio = mediaHasAudio();
    $('audioToggle').checked = Boolean(hasAudio && state.audioEnabled);
    $('audioToggle').disabled = !hasAudio;
    $('audioBitrateSelect').disabled = !hasAudio || !state.audioEnabled;

    updateControlHints();
    updateActiveChips();
    updateStartButtonState();
  }

  function updateCrfFill(value) {
    const range = $('crfRange');
    const min = Number(range.min);
    const max = Number(range.max);
    const percent = max > min ? ((value - min) / (max - min)) * 100 : 0;
    range.style.setProperty('--fill', `${clamp(percent, 0, 100).toFixed(2)}%`);
  }

  function updateCustomBadge() {
    const preset = currentPreset();
    const badge = $('customBadge');
    if (!preset) {
      badge.hidden = true;
      return;
    }
    const custom =
      state.mode !== 'quality' ||
      Number(state.crf) !== Number(preset.crf) ||
      state.speed !== preset.speed ||
      String(state.resolution) !== String(preset.resolution) ||
      state.fps !== 'source' ||
      Number(state.audioBitrateKbps) !== Number(preset.audioBitrateKbps) ||
      (mediaHasAudio() && !state.audioEnabled);
    badge.hidden = !custom;
  }

  function updateControlHints() {
    if (!state.media) return;
    const dims = targetDimsFor(state.media, state.resolution);
    if (dims) {
      const changed = dims.width !== Number(state.media.width) || dims.height !== Number(state.media.height);
      $('resolutionHint').textContent = `${dims.width}×${dims.height} · ${changed ? '保持宽高比缩放，不放大' : '保持原视频尺寸，不放大'}`;
    } else {
      $('resolutionHint').textContent = '保持原始宽高比，不会放大视频';
    }

    const fpsHint = $('fpsHint');
    fpsHint.classList.remove('is-warn');
    if (state.fps === 'source') {
      fpsHint.textContent = state.media.fps ? `保持原片约 ${formatFps(state.media.fps)}` : '保持原片帧率';
    } else {
      const chosen = Number(state.fps);
      if (state.media.fps && chosen > Number(state.media.fps) + 0.01) {
        fpsHint.textContent = `高于原片约 ${formatFps(state.media.fps)}，不会增加画面细节`;
        fpsHint.classList.add('is-warn');
      } else {
        fpsHint.textContent = `固定输出 ${chosen} fps`;
      }
    }

    $('speedHint').textContent = speedHints[state.speed] || '越慢通常越省体积';

    const audioHint = $('audioHint');
    if (!mediaHasAudio()) {
      audioHint.textContent = '原视频没有音轨，只能输出无声视频。';
    } else if (!state.audioEnabled) {
      audioHint.textContent = '将移除音轨，压缩后没有声音。';
    } else {
      const original = state.media.audioCodec ? ` · 原音轨 ${codecName(state.media.audioCodec)}` : '';
      audioHint.textContent = `转为 AAC ${state.audioBitrateKbps} kbps${original}`;
    }
  }

  function updateActiveChips() {
    document.querySelectorAll('#targetChips .chip-btn').forEach((button) => {
      const value = Number(button.dataset.value);
      const active =
        state.mode === 'target' &&
        state.targetSizeMB !== null &&
        Number.isFinite(Number(state.targetSizeMB)) &&
        Math.abs(value - Number(state.targetSizeMB)) < 0.006;
      button.classList.toggle('is-active', active);
      button.setAttribute('aria-pressed', String(active));
    });
    document.querySelectorAll('#bitrateChips .chip-btn').forEach((button) => {
      const value = Number(button.dataset.value);
      const active =
        state.mode === 'bitrate' &&
        state.videoBitrateKbps !== null &&
        Number.isFinite(Number(state.videoBitrateKbps)) &&
        Math.abs(value - Number(state.videoBitrateKbps)) < 0.5;
      button.classList.toggle('is-active', active);
      button.setAttribute('aria-pressed', String(active));
    });
  }

  function renderQuickChips() {
    const targetChips = $('targetChips');
    const bitrateChips = $('bitrateChips');
    targetChips.replaceChildren();
    bitrateChips.replaceChildren();
    if (!state.media) return;

    const sourceMB = Number(state.media.sizeBytes) / MB;
    const seenTargets = new Set();
    for (const ratio of [0.5, 0.35, 0.25]) {
      const value = prettyTargetMB(sourceMB * ratio);
      if (seenTargets.has(value)) continue;
      seenTargets.add(value);
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'chip-btn';
      button.dataset.value = String(value);
      button.setAttribute('aria-pressed', 'false');
      button.title = `把目标设为 ${formatSize(value * MB)}（原片的 ${Math.round(ratio * 100)}%）`;
      button.append(spanEl('', `${Math.round(ratio * 100)}% 原片`), spanEl('', formatSize(value * MB)));
      targetChips.append(button);
    }

    const sourceKbps = sourceVideoKbps();
    const seenBitrates = new Set();
    if (sourceKbps) {
      for (const ratio of [0.7, 0.5, 0.3]) {
        const value = roundKbps(sourceKbps * ratio);
        if (seenBitrates.has(value)) continue;
        seenBitrates.add(value);
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'chip-btn';
        button.dataset.value = String(value);
        button.setAttribute('aria-pressed', 'false');
        button.title = `设为 ${formatBitrate(value)}（原片视频码率的 ${Math.round(ratio * 100)}%）`;
        button.append(spanEl('', `原片 ${Math.round(ratio * 100)}%`), spanEl('', formatBitrate(value)));
        bitrateChips.append(button);
      }
    } else {
      bitrateChips.append(spanEl('field-hint', '原片视频码率未知，可直接输入数值。'));
    }
    updateActiveChips();
  }

  function updateStartButtonState() {
    const button = $('startBtn');
    if (!button) return;
    const label = $('startBtnText');
    const disabled =
      !state.media || !state.plan || state.planPending || state.uploading || state.active || state.starting || !engineReady();
    button.disabled = disabled;
    button.classList.toggle('is-busy', state.starting || state.planPending);
    if (state.starting) label.textContent = '正在启动…';
    else if (state.planPending) label.textContent = '正在计算参数…';
    else if (!state.plan) label.textContent = '请先修正设置';
    else label.textContent = state.everDone ? '再压一版' : '开始压缩';
  }

  // -----------------------------------------------------------------------
  // 压缩方案请求与渲染
  // -----------------------------------------------------------------------

  function schedulePlan(delay = 110) {
    if (!state.media || !state.config) return;
    clearTimeout(state.planTimer);
    state.planPending = true;
    updateStartButtonState();
    state.planTimer = setTimeout(() => {
      refreshPlan();
    }, delay);
  }

  async function refreshPlan() {
    clearTimeout(state.planTimer);
    state.planTimer = null;
    if (!state.media) {
      state.plan = null;
      state.planError = null;
      state.planPending = false;
      updateStartButtonState();
      return null;
    }
    const seq = ++state.planSeq;
    state.planPending = true;
    updateStartButtonState();
    try {
      const response = await fetch('/api/plan', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-FramePress': '1' },
        body: JSON.stringify({ fileId: state.media.id, settings: buildSettings() }),
      });
      let data = null;
      try {
        data = await response.json();
      } catch (_) {
        data = null;
      }
      if (seq !== state.planSeq) return null;
      if (response.ok && data && data.ok && data.plan) {
        state.plan = data.plan;
        state.planError = null;
      } else {
        state.plan = null;
        state.planError = (data && data.error) || `无法生成压缩方案（HTTP ${response.status}）。`;
      }
    } catch (error) {
      if (seq !== state.planSeq) return null;
      state.plan = null;
      state.planError = '无法连接本地服务，请确认程序仍在运行。';
      console.error(error);
    }
    if (seq !== state.planSeq) return null;
    state.planPending = false;
    renderPlan();
    return state.plan;
  }

  function renderPlan() {
    if (!state.media) return;
    const plan = state.plan;
    const error = state.planError;
    updateCustomBadge();

    if (state.mode === 'target') {
      const feedback = $('targetFeedback');
      const autoBox = $('autoBitrateBox');
      const autoValue = $('autoVideoBitrate');
      if (error) {
        feedback.textContent = error;
        feedback.classList.add('is-error');
        autoBox.classList.add('is-error');
        autoValue.textContent = '无法匹配';
        autoValue.title = error;
      } else if (plan && plan.target) {
        const ratio = state.media.sizeBytes > 0 ? (plan.target.sizeBytes / state.media.sizeBytes) * 100 : null;
        feedback.textContent = ratio === null
          ? '已根据目标大小自动反推视频码率。'
          : `约为原片的 ${formatPercentValue(ratio)}${plan.audioIncluded ? '' : ' · 不输出音频'}。`;
        feedback.classList.remove('is-error');
        autoBox.classList.remove('is-error');
        autoValue.textContent = formatBitrate(plan.videoBitrateKbps);
        autoValue.title = `${plan.videoBitrateKbps} kbps，两遍编码`;
      } else {
        feedback.textContent = '输入你希望得到的最终文件大小。';
        feedback.classList.remove('is-error');
        autoBox.classList.remove('is-error');
        autoValue.textContent = '—';
        autoValue.title = '';
      }
    }
    if (state.mode === 'bitrate') {
      $('bitrateEstimate').textContent = plan ? formatSize(plan.estimatedSizeBytes) : '—';
    }

    if (state.view === 'idle') renderIdleSummary();
  }

  function renderIdleSummary() {
    if (!state.media) return;
    const media = state.media;
    const plan = state.plan;
    const preset = currentPreset();

    setThumbImage($('summaryThumb'), $('summaryThumbFallback'), media.thumbnailUrl, `${media.name} 封面`);
    $('summaryName').textContent = media.name;
    $('summaryName').title = media.name;
    $('summaryDuration').textContent = formatClock(media.durationSec);
    $('summaryLevelPill').textContent = preset ? preset.name : '自定义';
    $('summaryModeLabel').textContent = modeLabels[state.mode];
    $('summarySourceSize').textContent = formatSize(media.sizeBytes);
    $('summarySourceRes').textContent = `${media.width}×${media.height}`;

    const estimateLabel = $('summaryEstimateLabel');
    const estimate = $('summaryEstimate');
    if (!plan) {
      estimateLabel.textContent = state.mode === 'target' ? '目标文件大小' : state.mode === 'quality' ? '压缩后体积' : '预计压缩后';
      estimate.textContent = '—';
    } else if (state.mode === 'quality') {
      estimateLabel.textContent = '压缩后体积';
      estimate.textContent = '以实际为准';
      estimate.title = 'CRF 模式不固定码率，实际体积由画面复杂度和编码结果决定';
    } else if (state.mode === 'bitrate') {
      estimateLabel.textContent = '预计压缩后';
      estimate.textContent = formatSize(plan.estimatedSizeBytes);
      estimate.title = '按目标平均码率、音频码率与封装开销估算，实际会略有浮动';
    } else {
      estimateLabel.textContent = '目标文件大小';
      estimate.textContent = formatSize(plan.target.sizeBytes);
      estimate.title = '两遍编码会尽量贴近这个大小';
    }
    $('summaryOutputRes').textContent = plan ? `${plan.width}×${plan.height}` : '—';

    $('summaryLevel').textContent = preset ? preset.name : '—';
    $('summaryVideo').textContent = plan
      ? plan.mode === 'quality'
        ? `CRF ${plan.crf} · 动态码率`
        : `${formatBitrate(plan.videoBitrateKbps)} · 两遍编码`
      : '—';
    $('summaryAudio').textContent = plan
      ? plan.audioIncluded
        ? `AAC ${plan.audioBitrateKbps} kbps`
        : media.hasAudio
          ? '不输出音轨'
          : '原片无音轨'
      : '—';
    $('summarySpeed').textContent = plan ? speedLabel(plan.speed) : speedLabel(state.speed);

    const warnings = $('summaryWarnings');
    warnings.replaceChildren();
    if (plan && plan.warnings && plan.warnings.length) {
      warnings.hidden = false;
      for (const warning of plan.warnings) {
        const row = spanEl('summary-warning');
        row.append(createIcon('alert'), spanEl('', warning));
        warnings.append(row);
      }
    } else {
      warnings.hidden = true;
    }
    setInlineMessage($('summaryError'), state.planError || '', 'alert');
    setInlineMessage($('summaryJobError'), state.jobError || '', 'alert');
    updateStartButtonState();
  }

  function showSummaryView(view) {
    state.view = view;
    for (const [name, id] of Object.entries(summaryViewIds)) {
      $(id).hidden = name !== view;
    }
    if (view === 'idle') renderIdleSummary();
  }

  // -----------------------------------------------------------------------
  // 视频导入
  // -----------------------------------------------------------------------

  function canAcceptFiles() {
    return engineReady() && !state.uploading && !state.active && !state.starting;
  }

  function rejectFileReason(file) {
    if (!state.config) return '本地服务尚未就绪，请稍后再试。';
    if (!state.engine || !state.engine.ready) {
      return (state.engine && state.engine.message) || '压缩引擎未就绪，请检查 FFmpeg。';
    }
    if (!file || !file.name) return '没有找到可导入的视频文件。';
    if (file.size <= 0) return '这个文件是空的，请选择其他视频。';
    const dot = file.name.lastIndexOf('.');
    const extension = dot >= 0 ? file.name.slice(dot).toLowerCase() : '';
    const allowed = state.config.limits.allowedExtensions || [];
    if (!allowed.includes(extension)) {
      return `暂不支持 ${extension || '无扩展名'} 文件。请选择 MP4、MOV、MKV、AVI、WebM、TS 等常见视频。`;
    }
    if (file.size > Number(state.config.limits.maxUploadBytes)) {
      const limit = Number(state.config.limits.maxUploadBytes);
      const label = limit >= GB
        ? `${Number((limit / GB).toFixed(1))} GB`
        : `${Math.round(limit / MB)} MB`;
      return `文件超过 ${label} 上限，请选择更小的视频。`;
    }
    return '';
  }

  function openPicker() {
    if (!engineReady()) {
      toast((state.engine && state.engine.message) || '压缩引擎未就绪，请检查 FFmpeg。', 'error', 6000);
      return;
    }
    if (state.uploading) {
      toast('视频正在导入中，请稍候。', 'info');
      return;
    }
    if (state.active || state.starting) {
      toast('压缩进行中，请等待完成或先取消任务。', 'info');
      return;
    }
    $('fileInput').click();
  }

  function handleFile(file) {
    const reason = rejectFileReason(file);
    if (reason) {
      toast(reason, 'error', 5500);
      return;
    }
    if (!canAcceptFiles()) {
      toast('当前无法导入新视频，请稍后再试。', 'info');
      return;
    }
    clearPolling();
    state.uploading = true;
    state.uploadAbortIntentional = false;
    state.jobError = null;
    state.jobId = null;
    state.starting = false;
    showUploadingUI(file);
    $('settingsPanel').classList.add('is-locked');
    if ($('settingsPanel').inert !== undefined) $('settingsPanel').inert = true;
    updateStartButtonState();
    startUpload(file);
  }

  function showUploadingUI(file) {
    $('dropzone').hidden = true;
    $('mediaCard').hidden = true;
    $('uploadProgress').hidden = false;
    $('uploadName').textContent = file.name;
    $('uploadName').title = file.name;
    $('uploadDetail').textContent = `准备上传 · ${formatSize(file.size)}`;
    updateUploadProgress(0, `准备上传 · ${formatSize(file.size)}`);
  }

  function updateUploadProgress(percent, detail) {
    const safe = clamp(Number(percent) || 0, 0, 100);
    $('uploadPercent').textContent = `${Math.round(safe)}%`;
    $('uploadFill').style.width = `${safe}%`;
    $('uploadTrack').setAttribute('aria-valuenow', String(Math.round(safe)));
    if (detail) $('uploadDetail').textContent = detail;
  }

  function startUpload(file) {
    const xhr = new XMLHttpRequest();
    state.uploadXhr = xhr;
    xhr.open('POST', `/api/upload?filename=${encodeURIComponent(file.name)}`, true);
    xhr.setRequestHeader('X-FramePress', '1');
    xhr.upload.onprogress = (event) => {
      if (state.uploadXhr !== xhr || !event.lengthComputable) return;
      const ratio = event.total > 0 ? event.loaded / event.total : 0;
      const percent = Math.min(99, Math.round(ratio * 100));
      updateUploadProgress(percent, `正在读取并传输… ${formatSize(event.loaded)} / ${formatSize(event.total)}`);
    };
    xhr.upload.onload = () => {
      if (state.uploadXhr !== xhr) return;
      updateUploadProgress(
        100,
        window.__FRAMEPRESS_ONLINE__
          ? '正在准备在线引擎并分析视频…'
          : '传输完成，正在读取视频信息并生成封面…',
      );
    };
    xhr.onerror = () => {
      if (state.uploadXhr !== xhr) return;
      finishUploadError('导入失败：无法连接本地服务，请确认程序仍在运行。');
    };
    xhr.onabort = () => {
      if (state.uploadXhr !== xhr) return;
      finishUploadAborted();
    };
    xhr.onload = () => {
      if (state.uploadXhr !== xhr) return;
      let data = null;
      try {
        data = JSON.parse(xhr.responseText);
      } catch (_) {
        data = null;
      }
      if (xhr.status >= 200 && xhr.status < 300 && data && data.ok && data.media) {
        finishUploadSuccess(data);
      } else {
        finishUploadError((data && data.error) || `导入失败（HTTP ${xhr.status}），请重试。`);
      }
    };
    xhr.send(file);
  }

  function resetUploadState() {
    state.uploading = false;
    state.uploadXhr = null;
    state.uploadAbortIntentional = false;
    $('uploadProgress').hidden = true;
    $('uploadFill').style.width = '0%';
  }

  function restoreAfterUpload() {
    resetUploadState();
    $('dropzone').hidden = Boolean(state.media);
    $('mediaCard').hidden = !state.media;
    if (!state.active) {
      $('settingsPanel').classList.remove('is-locked');
      if ($('settingsPanel').inert !== undefined) $('settingsPanel').inert = false;
    }
    updateStartButtonState();
  }

  function finishUploadError(message) {
    restoreAfterUpload();
    toast(message, 'error', 6000);
  }

  function finishUploadAborted() {
    restoreAfterUpload();
    toast('已取消导入。', 'info', 2600);
  }

  function cancelUpload() {
    if (!state.uploadXhr) return;
    state.uploadAbortIntentional = true;
    try {
      state.uploadXhr.abort();
    } catch (_) {
      // 如果 abort 没有触发 onabort，就主动收尾。
      if (state.uploading) finishUploadAborted();
    }
  }

  function finishUploadSuccess(data) {
    resetUploadState();
    clearPolling();
    state.media = data.media;
    state.jobId = null;
    state.jobPlan = null;
    state.result = null;
    state.everDone = false;
    state.jobError = null;
    state.plan = null;
    state.planError = null;
    state.planPending = false;
    state.active = false;
    state.starting = false;
    state.planSeq += 1;

    $('dropzone').hidden = true;
    $('uploadProgress').hidden = true;
    $('mediaCard').hidden = false;
    $('settingsPanel').hidden = false;
    $('settingsPanel').classList.remove('is-locked');
    if ($('settingsPanel').inert !== undefined) $('settingsPanel').inert = false;
    if ($('uploadPanel').inert !== undefined) $('uploadPanel').inert = false;
    $('uploadPanel').classList.remove('is-locked');

    renderMediaCard(data.media);
    showSummaryView('idle');
    renderQuickChips();
    applyLevel('medium');
    setTimeout(() => {
      $('settingsPanel').scrollIntoView({ behavior: 'smooth', block: 'start' });
    }, 100);
  }

  function renderMediaCard(media) {
    setThumbImage($('mediaThumb'), $('mediaThumbFallback'), media.thumbnailUrl, `${media.name} 封面`);
    $('mediaName').textContent = media.name;
    $('mediaName').title = media.name;
    $('mediaSub').textContent = `${media.hasAudio ? '含音轨' : '无音轨'} · 原视频 · 已载入本机`;
    $('mediaDuration').textContent = formatClock(media.durationSec);
    $('mediaSize').textContent = formatSize(media.sizeBytes);
    $('mediaResolution').textContent = `${media.width}×${media.height}`;
    $('mediaLength').textContent = formatClock(media.durationSec);
    $('mediaFps').textContent = formatFps(media.fps);
    $('mediaCodec').textContent = codecDisplay(media);
    $('mediaBitrate').textContent = formatBitrate(media.bitrateKbps);
  }

  // -----------------------------------------------------------------------
  // 开始压缩、轮询进度
  // -----------------------------------------------------------------------

  function setSettingsLocked(locked) {
    for (const id of ['uploadPanel', 'settingsPanel']) {
      const panel = $(id);
      panel.classList.toggle('is-locked', locked);
      if (panel.inert !== undefined) panel.inert = locked;
    }
    if (!locked) {
      // 恢复时以是否仍在导入为准，导入中只锁设置面板。
      $('uploadPanel').classList.remove('is-locked');
      if ($('uploadPanel').inert !== undefined) $('uploadPanel').inert = false;
      if (state.uploading) {
        $('settingsPanel').classList.add('is-locked');
        if ($('settingsPanel').inert !== undefined) $('settingsPanel').inert = true;
      }
    }
  }

  function clearPolling() {
    if (state.pollTimer) clearTimeout(state.pollTimer);
    state.pollTimer = null;
    state.pollToken += 1;
    state.pollFailures = 0;
  }

  async function startCompression() {
    if (!state.media || state.active || state.starting || state.uploading || !engineReady()) return;
    if (!state.plan) {
      toast(state.planError || '请先修正压缩设置。', 'warning');
      return;
    }
    state.starting = true;
    state.jobError = null;
    clearTimeout(state.planTimer);
    // 启动方案刷新与创建任务期间先锁住设置，避免“界面参数”和“实际提交参数”不一致。
    setSettingsLocked(true);
    updateStartButtonState();
    try {
      const plan = await refreshPlan();
      if (!plan) {
        state.starting = false;
        setSettingsLocked(false);
        updateStartButtonState();
        if (state.planError) toast(state.planError, 'warning', 5000);
        return;
      }
      const response = await fetch('/api/jobs', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-FramePress': '1' },
        body: JSON.stringify({ fileId: state.media.id, settings: buildSettings() }),
      });
      let data = null;
      try {
        data = await response.json();
      } catch (_) {
        data = null;
      }
      if (!response.ok || !data || !data.jobId) {
        throw new Error((data && data.error) || `无法开始压缩（HTTP ${response.status}）。`);
      }
      state.starting = false;
      state.active = true;
      state.jobId = data.jobId;
      state.jobPlan = data.plan || plan;
      state.jobError = null;
      clearPolling();
      setSettingsLocked(true);
      setupProgressView(state.jobPlan);
      showSummaryView('progress');
      updateProgress(data.job || {
        status: 'queued',
        progress: 0,
        phase: '排队中',
        pass: 0,
        passes: state.jobPlan.passes,
        speed: null,
        elapsedSec: 0,
        etaSec: null,
      });
      const token = state.pollToken;
      schedulePoll(token, 180);
    } catch (error) {
      console.error(error);
      state.starting = false;
      setSettingsLocked(false);
      updateStartButtonState();
      toast(error.message || '无法开始压缩，请重试。', 'error', 5500);
    }
  }

  function jobPlanLine(plan) {
    if (!plan) return '—';
    const parts = [`${plan.width}×${plan.height}`];
    if (plan.mode === 'quality') parts.push(`CRF ${plan.crf}`);
    else parts.push(formatBitrate(plan.videoBitrateKbps));
    if (plan.mode === 'target' && plan.target) parts.push(`目标 ${formatSize(plan.target.sizeBytes)}`);
    else if (plan.passes === 2) parts.push('两遍编码');
    else parts.push(plan.audioIncluded ? `音频 ${plan.audioBitrateKbps} kbps` : '无音频');
    return parts.join(' · ');
  }

  function setupProgressView(plan) {
    const media = state.media;
    if (!media) return;
    $('progressFileName').textContent = media.name;
    $('progressFileName').title = media.name;
    $('progressPlanLine').textContent = jobPlanLine(plan);
    setThumbImage($('progressThumb'), $('progressThumbFallback'), media.thumbnailUrl, '');
    $('progressPercent').textContent = '0';
    $('progressFill').style.width = '0%';
    $('progressTrack').setAttribute('aria-valuenow', '0');
    $('progressPhase').textContent = '准备编码…';
    $('progressPass').textContent = plan.passes > 1 ? `第 1 遍 / 共 ${plan.passes} 遍` : '';
    $('progressSpeed').textContent = '—';
    $('progressElapsed').textContent = '00:00';
    $('progressEta').textContent = '计算中';
    $('cancelBtn').disabled = false;
    $('cancelBtnText').textContent = '取消压缩';
    const note = $('progressNote').querySelector('span');
    if (note) {
      note.textContent = plan.mode === 'target'
        ? '正在本机编码。两遍编码后如果实际体积与目标偏差超过 2%，会自动微调码率再编码，最多校正 2 次。'
        : plan.passes === 2
          ? '正在本机编码。两遍编码会多花一点时间，但体积更贴近你的目标。'
          : '正在本机编码。画质优先（CRF）模式按画面复杂度分配码率，完成时间取决于视频长度与编码速度。';
    }
  }

  function updateProgress(job) {
    const percent = clamp(Number(job.progress) || 0, 0, 100);
    $('progressPercent').textContent = String(Math.round(percent));
    $('progressFill').style.width = `${percent}%`;
    $('progressTrack').setAttribute('aria-valuenow', String(Math.round(percent)));
    $('progressPhase').textContent = job.phase || '正在编码…';

    const passText = $('progressPass');
    if (job.status === 'queued') {
      passText.textContent = '正在排队';
    } else if (Number(job.targetCorrections) > 0) {
      passText.textContent = `体积已自动校正 ${job.targetCorrections} 次`;
    } else if (Number(job.passes) > 1 && Number(job.pass) > 0) {
      passText.textContent = `第 ${job.pass} 遍 / 共 ${job.passes} 遍`;
    } else if (Number(job.passes) > 1) {
      passText.textContent = `共 ${job.passes} 遍`;
    } else {
      passText.textContent = '';
    }

    $('progressSpeed').textContent = formatSpeed(job.speed);
    $('progressElapsed').textContent = formatClock(job.elapsedSec || 0);
    let etaText = '计算中';
    if (job.status === 'queued') etaText = '排队中';
    else if (percent >= 100) etaText = '00:00';
    else if (typeof job.etaSec === 'number' && Number.isFinite(job.etaSec) && job.etaSec > 0) {
      etaText = `约 ${formatClock(job.etaSec)}`;
    }
    $('progressEta').textContent = etaText;
  }

  function schedulePoll(token, delay) {
    clearTimeout(state.pollTimer);
    state.pollTimer = setTimeout(() => pollJob(token), delay);
  }

  async function pollJob(token) {
    if (!state.jobId || !state.active || token !== state.pollToken) return;
    const jobId = state.jobId;
    try {
      const response = await fetch(`/api/jobs/${jobId}`, { cache: 'no-store' });
      let data = null;
      try {
        data = await response.json();
      } catch (_) {
        data = null;
      }
      if (token !== state.pollToken || state.jobId !== jobId) return;
      if (!response.ok || !data) {
        const error = new Error((data && data.error) || `无法获取进度（HTTP ${response.status}）`);
        if (response.status === 404 || response.status === 410) {
          failPolling(error.message);
        } else {
          throw error;
        }
        return;
      }
      state.pollFailures = 0;
      if (data.status === 'done') {
        completeJob(data);
        return;
      }
      if (data.status === 'error' || data.status === 'cancelled') {
        concludeJob(data);
        return;
      }
      updateProgress(data);
      schedulePoll(token, 420);
    } catch (error) {
      if (token !== state.pollToken || state.jobId !== jobId) return;
      state.pollFailures += 1;
      if (state.pollFailures <= 7) {
        schedulePoll(token, Math.min(2000, 450 * state.pollFailures));
      } else {
        console.error(error);
        failPolling('与本地服务的连接中断');
      }
    }
  }

  function completeJob(data) {
    clearPolling();
    state.active = false;
    state.jobId = null;
    state.everDone = true;
    state.jobError = null;
    state.result = data.result;
    setSettingsLocked(false);
    updateStartButtonState();
    showSummaryView('result');
    renderResult(data.result);
    toast('压缩完成，输出文件已保存到本机。', 'success', 3600);
    setTimeout(() => {
      const heading = $('resultHeading');
      if (heading && state.view === 'result') heading.focus({ preventScroll: true });
    }, 140);
  }

  function concludeJob(data) {
    clearPolling();
    state.active = false;
    state.jobId = null;
    setSettingsLocked(false);
    if (data.status === 'error') {
      state.jobError = data.error || '压缩失败，请重试或调整参数。';
      if (data.errorDetail && data.errorDetail.length) console.warn('FFmpeg detail:', data.errorDetail.join('\n'));
      showSummaryView('idle');
      renderPlan();
      updateStartButtonState();
      toast(state.jobError, 'error', 6500);
    } else {
      state.jobError = null;
      showSummaryView('idle');
      renderPlan();
      updateStartButtonState();
      toast('已取消压缩，临时文件已清理。', 'info', 3000);
    }
  }

  function failPolling(message) {
    clearPolling();
    state.active = false;
    state.jobId = null;
    setSettingsLocked(false);
    state.jobError = `无法获取压缩进度：${message}。任务可能仍在后台运行，请确认本地服务状态后重试。`;
    showSummaryView('idle');
    renderPlan();
    updateStartButtonState();
    toast(state.jobError, 'error', 7000);
  }

  async function cancelCompression() {
    const jobId = state.jobId;
    if (!jobId || !state.active) return;
    $('cancelBtn').disabled = true;
    $('cancelBtnText').textContent = '正在取消…';
    try {
      const response = await fetch(`/api/jobs/${jobId}/cancel`, {
        method: 'POST',
        headers: { 'X-FramePress': '1' },
      });
      let data = null;
      try {
        data = await response.json();
      } catch (_) {
        data = null;
      }
      if (!response.ok) throw new Error((data && data.error) || `取消失败（HTTP ${response.status}）`);
      toast('正在取消压缩并清理临时文件…', 'info', 2200);
    } catch (error) {
      console.error(error);
      if (state.active) {
        $('cancelBtn').disabled = false;
        $('cancelBtnText').textContent = '取消压缩';
      }
      toast(error.message || '取消失败，请重试。', 'error', 5000);
    }
  }

  // -----------------------------------------------------------------------
  // 结果视图
  // -----------------------------------------------------------------------

  function renderResult(result) {
    if (!result) return;
    const savedBytes = Number(result.savedBytes) || 0;
    const savedPercent = Number(result.savedPercent) || 0;
    const savingBox = $('resultSaving');
    savingBox.classList.toggle('is-warning', savedBytes < 0);

    const targetBytes = Number(result.targetSizeBytes) || 0;
    const targetDelta = Number(result.targetDeltaPercent);
    const hasTarget = targetBytes > 0;
    const corrections = Number(result.targetCorrections) || 0;

    if (savedBytes > 0) {
      $('resultSavingLabel').textContent = '比原文件小';
      $('resultSavedPercent').textContent = `−${Math.abs(savedPercent).toFixed(1)}%`;
      $('resultSavedBytes').textContent = `省下 ${formatSize(savedBytes)}`;
      $('resultSummary').textContent = hasTarget && result.targetHit
        ? (corrections > 0 ? `目标命中，已自动校正 ${corrections} 次。` : '目标命中，体积控制得很准。')
        : `比原文件小了 ${formatSize(savedBytes)}，可以直接下载。`;
    } else if (savedBytes < 0) {
      $('resultSavingLabel').textContent = '比原文件大';
      $('resultSavedPercent').textContent = `+${Math.abs(savedPercent).toFixed(1)}%`;
      $('resultSavedBytes').textContent = `多出 ${formatSize(Math.abs(savedBytes))}`;
      $('resultSummary').textContent = '输出比原文件更大，可以尝试调低码率或目标大小。';
    } else {
      $('resultSavingLabel').textContent = '体积基本持平';
      $('resultSavedPercent').textContent = '0.0%';
      $('resultSavedBytes').textContent = '没有明显变小';
      $('resultSummary').textContent = '输出体积与原文件基本相同。';
    }

    $('resultSourceSize').textContent = formatSize(result.sourceSizeBytes);
    $('resultSize').textContent = formatSize(result.sizeBytes);
    $('resultName').textContent = result.filename || '压缩视频.mp4';
    $('resultName').title = result.filename || '';

    const audioLabel = result.audioCodec ? ` + ${codecName(result.audioCodec)}` : ' · 无音频';
    $('resultMeta').textContent = `${result.width}×${result.height} · ${codecName(result.videoCodec)}${audioLabel}${result.fps ? ' · ' + formatFps(result.fps) : ''}`;

    const targetNode = $('resultTarget');
    targetNode.className = 'result-target';
    targetNode.replaceChildren();
    if (hasTarget) {
      const hit = Boolean(result.targetHit);
      const sign = Number.isFinite(targetDelta) && targetDelta > 0 ? '+' : '';
      const deltaText = Number.isFinite(targetDelta) ? `${sign}${targetDelta.toFixed(1)}%` : '—';
      const verdict = hit
        ? '命中目标（±5% 以内）'
        : Number.isFinite(targetDelta) && targetDelta < 0
          ? '小于目标（画面较简单时编码器可能用不满目标体积）'
          : '高于目标，已尽量贴近';
      const correctionNote = corrections > 0 ? ` · 已自动校正 ${corrections} 次` : '';
      const message = `目标 ${formatSize(targetBytes)} · 实际 ${formatSize(result.sizeBytes)} · 偏差 ${deltaText}，${verdict}${correctionNote}`;
      const icon = hit ? 'check' : 'alert';
      targetNode.classList.add(hit ? 'is-success' : 'is-warning');
      targetNode.append(createIcon(icon), spanEl('', message));
      if (!hit) {
        $('resultSummary').textContent = Number.isFinite(targetDelta) && targetDelta < 0
          ? '压缩完成。画面较简单或目标偏大，实际体积小于目标，无法继续用满目标体积。'
          : '压缩完成，实际体积高于目标；可以调小目标，或降低分辨率 / 码率后重试。';
      }
    } else {
      const bitrateText = result.videoBitrateKbps ? formatBitrate(result.videoBitrateKbps) : '—';
      targetNode.append(createIcon('info'), spanEl('', `未指定目标大小 · 实际平均视频码率 ${bitrateText}`));
    }

    $('resultResolution').textContent = `${result.width}×${result.height}`;
    $('resultBitrate').textContent = result.videoBitrateKbps ? formatBitrate(result.videoBitrateKbps) : '—';
    $('resultElapsed').textContent = formatClock(result.elapsedSec || 0);

    const download = $('downloadBtn');
    download.href = result.downloadUrl || '#';
    download.setAttribute('download', result.filename || 'compressed.mp4');
    download.title = `下载 ${formatSize(result.sizeBytes)} 的压缩视频`;
    $('revealBtn').dataset.outputId = result.outputId || '';
  }

  function backToSettings() {
    if (state.active) return;
    state.result = null;
    state.jobError = null;
    showSummaryView('idle');
    renderPlan();
    updateStartButtonState();
    const settings = $('settingsPanel');
    if (settings && !settings.hidden) {
      settings.scrollIntoView({ behavior: 'smooth', block: 'start' });
    }
  }

  async function revealOutput(outputId) {
    let endpoint = '/api/reveal-output-folder';
    if (outputId) endpoint = `/api/outputs/${encodeURIComponent(outputId)}/reveal`;
    try {
      const response = await fetch(endpoint, { method: 'POST', headers: { 'X-FramePress': '1' } });
      let data = null;
      try {
        data = await response.json();
      } catch (_) {
        data = null;
      }
      if (!response.ok) throw new Error((data && data.error) || `无法打开文件夹（HTTP ${response.status}）`);
      toast(outputId ? '已在文件夹中定位输出文件。' : '已打开输出文件夹。', 'success', 2600);
    } catch (error) {
      console.error(error);
      toast(error.message || '无法打开文件夹，请手动前往项目的 output 文件夹。', 'error', 5000);
    }
  }

  // -----------------------------------------------------------------------
  // 事件绑定
  // -----------------------------------------------------------------------

  function bindEvents() {
    const dropzone = $('dropzone');
    const fileInput = $('fileInput');
    let dragDepth = 0;

    dropzone.addEventListener('click', openPicker);
    dropzone.addEventListener('keydown', (event) => {
      if (event.key === 'Enter' || event.key === ' ') {
        event.preventDefault();
        openPicker();
      }
    });
    $('replaceBtn').addEventListener('click', openPicker);
    fileInput.addEventListener('change', (event) => {
      const file = event.target.files && event.target.files[0];
      event.target.value = '';
      if (file) handleFile(file);
    });

    dropzone.addEventListener('dragenter', (event) => {
      event.preventDefault();
      dragDepth += 1;
      if (canAcceptFiles()) dropzone.classList.add('is-dragover');
    });
    dropzone.addEventListener('dragover', (event) => {
      event.preventDefault();
      if (event.dataTransfer) event.dataTransfer.dropEffect = 'copy';
    });
    dropzone.addEventListener('dragleave', (event) => {
      event.preventDefault();
      dragDepth = Math.max(0, dragDepth - 1);
      if (dragDepth === 0) dropzone.classList.remove('is-dragover');
    });
    dropzone.addEventListener('drop', (event) => {
      event.preventDefault();
      event.stopPropagation();
      dragDepth = 0;
      dropzone.classList.remove('is-dragover');
      const files = event.dataTransfer ? Array.from(event.dataTransfer.files) : [];
      if (!files.length) return;
      if (files.length > 1) toast('一次只处理一个视频，已选择第一个文件。', 'info', 3000);
      handleFile(files[0]);
    });

    window.addEventListener('dragover', (event) => {
      if (event.dataTransfer && Array.from(event.dataTransfer.types || []).includes('Files')) {
        event.preventDefault();
      }
    });
    window.addEventListener('drop', (event) => {
      if (event.defaultPrevented) return;
      const files = event.dataTransfer ? Array.from(event.dataTransfer.files || []) : [];
      if (!files.length) return;
      event.preventDefault();
      dropzone.classList.remove('is-dragover');
      handleFile(files[0]);
    });

    $('cancelUploadBtn').addEventListener('click', cancelUpload);
    $('levelGrid').addEventListener('click', (event) => {
      const card = event.target.closest('.level-card');
      if (!card || state.active || state.starting) return;
      // 切换压缩等级只更新编码参数，不应把用户正在使用的目标体积 / 指定码率模式悄悄切回画质优先。
      applyLevel(card.dataset.level, { keepMode: true });
    });
    $('levelGrid').addEventListener('keydown', (event) => {
      const keys = ['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown', 'Home', 'End'];
      if (!keys.includes(event.key)) return;
      const cards = Array.from(document.querySelectorAll('#levelGrid .level-card'));
      const index = cards.indexOf(document.activeElement);
      if (index < 0) return;
      event.preventDefault();
      let nextIndex = index;
      if (event.key === 'ArrowLeft' || event.key === 'ArrowUp') nextIndex = (index - 1 + cards.length) % cards.length;
      else if (event.key === 'ArrowRight' || event.key === 'ArrowDown') nextIndex = (index + 1) % cards.length;
      else if (event.key === 'Home') nextIndex = 0;
      else if (event.key === 'End') nextIndex = cards.length - 1;
      const next = cards[nextIndex];
      next.focus();
      if (next.dataset.level !== state.level) applyLevel(next.dataset.level, { keepMode: true });
    });

    $('modeTabs').addEventListener('click', (event) => {
      const tab = event.target.closest('.segment');
      if (!tab || state.active || state.starting) return;
      setMode(tab.dataset.mode);
    });
    $('modeTabs').addEventListener('keydown', (event) => {
      if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
      const tabs = Array.from(document.querySelectorAll('#modeTabs .segment'));
      const index = tabs.indexOf(document.activeElement);
      if (index < 0) return;
      event.preventDefault();
      let nextIndex = index;
      if (event.key === 'ArrowLeft') nextIndex = (index - 1 + tabs.length) % tabs.length;
      else if (event.key === 'ArrowRight') nextIndex = (index + 1) % tabs.length;
      else if (event.key === 'Home') nextIndex = 0;
      else if (event.key === 'End') nextIndex = tabs.length - 1;
      const next = tabs[nextIndex];
      next.focus();
      if (next.dataset.mode !== state.mode) setMode(next.dataset.mode);
    });

    $('crfRange').addEventListener('input', (event) => {
      state.crf = Number(event.target.value);
      $('crfValue').textContent = String(state.crf);
      updateCrfFill(state.crf);
      updateCustomBadge();
      state.jobError = null;
      schedulePlan(110);
    });

    $('videoBitrate').addEventListener('input', (event) => {
      const raw = event.target.value.trim();
      const value = raw === '' ? null : Number(raw);
      state.videoBitrateKbps = value !== null && Number.isFinite(value) ? value : null;
      state.jobError = null;
      schedulePlan(120);
    });
    $('targetSize').addEventListener('input', (event) => {
      const raw = event.target.value.trim();
      const value = raw === '' ? null : Number(raw);
      state.targetSizeMB = value !== null && Number.isFinite(value) ? value : null;
      state.jobError = null;
      schedulePlan(120);
    });

    $('bitrateChips').addEventListener('click', (event) => {
      const chip = event.target.closest('.chip-btn');
      if (!chip) return;
      const value = Number(chip.dataset.value);
      if (!Number.isFinite(value)) return;
      state.videoBitrateKbps = value;
      state.jobError = null;
      syncControls();
      schedulePlan(0);
    });
    $('targetChips').addEventListener('click', (event) => {
      const chip = event.target.closest('.chip-btn');
      if (!chip) return;
      const value = Number(chip.dataset.value);
      if (!Number.isFinite(value)) return;
      state.targetSizeMB = value;
      state.jobError = null;
      syncControls();
      schedulePlan(0);
    });

    $('resolutionSelect').addEventListener('change', (event) => {
      state.resolution = event.target.value;
      state.jobError = null;
      syncControls();
      schedulePlan(0);
    });
    $('fpsSelect').addEventListener('change', (event) => {
      const value = event.target.value;
      state.fps = value === 'source' ? 'source' : Number(value);
      state.jobError = null;
      syncControls();
      schedulePlan(0);
    });
    $('speedSelect').addEventListener('change', (event) => {
      state.speed = event.target.value;
      state.jobError = null;
      syncControls();
      schedulePlan(0);
    });
    $('audioToggle').addEventListener('change', (event) => {
      state.audioEnabled = Boolean(event.target.checked);
      state.jobError = null;
      syncControls();
      schedulePlan(0);
    });
    $('audioBitrateSelect').addEventListener('change', (event) => {
      state.audioBitrateKbps = Number(event.target.value);
      state.jobError = null;
      syncControls();
      schedulePlan(0);
    });

    $('startBtn').addEventListener('click', startCompression);
    $('cancelBtn').addEventListener('click', cancelCompression);
    $('againBtn').addEventListener('click', backToSettings);
    $('revealBtn').addEventListener('click', () => {
      revealOutput($('revealBtn').dataset.outputId || '');
    });
    $('openFolderTop').addEventListener('click', () => revealOutput(''));
    $('downloadBtn').addEventListener('click', () => {
      toast('已开始下载压缩视频。', 'success', 2400);
    });

    for (const [imageId, fallbackId] of [
      ['mediaThumb', 'mediaThumbFallback'],
      ['summaryThumb', 'summaryThumbFallback'],
      ['progressThumb', 'progressThumbFallback'],
    ]) {
      const image = $(imageId);
      image.addEventListener('error', () => {
        image.hidden = true;
        const fallback = $(fallbackId);
        if (fallback) fallback.hidden = false;
      });
    }

    window.addEventListener('beforeunload', (event) => {
      if (state.active || state.uploading) {
        event.preventDefault();
        event.returnValue = '';
      }
    });
  }

  function setMode(mode) {
    if (!modeLabels[mode] || state.mode === mode) return;
    state.mode = mode;
    if (mode === 'target' && (state.targetSizeMB === null || !Number.isFinite(Number(state.targetSizeMB)))) {
      state.targetSizeMB = defaultTargetFor();
    }
    if (mode === 'bitrate' && (state.videoBitrateKbps === null || !Number.isFinite(Number(state.videoBitrateKbps)))) {
      state.videoBitrateKbps = defaultBitrateFor(currentPreset());
    }
    state.jobError = null;
    syncControls();
    schedulePlan(0);
  }

  init();
})();
