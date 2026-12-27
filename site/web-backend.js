/**
 * 帧压 FramePress · 在线版浏览器后端
 *
 * GitHub Pages 只能托管静态文件，无法运行 Python / FFmpeg 服务。
 * 这个模块把原有界面调用的 /api/* 接口在浏览器内实现：
 *   - 用 ffmpeg.wasm 完成 ffprobe、封面、CRF / 指定码率 / 目标大小编码
 *   - 用内存里的任务状态模拟进度轮询、两遍编码、取消与结果下载
 *   - 视频文件不会离开当前页面；结果通过 Blob URL 直接交给浏览器下载
 */
import { FFmpeg } from './vendor/ffmpeg/index.js';
import { fetchFile } from './vendor/util/index.js';

window.__FRAMEPRESS_ONLINE__ = true;

const nativeFetch = window.fetch.bind(window);
const NativeXHR = window.XMLHttpRequest;
const MB = 1024 * 1024;
const GB = 1024 * MB;
const MAX_UPLOAD_BYTES = 1 * GB;
const MIN_VIDEO_KBPS = 50;
const MAX_VIDEO_KBPS = 100_000;
const MIN_TARGET_MB = 0.1;
const MAX_TARGET_MB = 20 * 1024;
const MIN_CRF = 14;
const MAX_CRF = 35;
const OVERHEAD = 0.985;
// 目标体积匹配：两遍编码后若偏差超过该比例，就微调视频码率再跑第二遍。
const TARGET_CORRECTION_TOLERANCE = 0.02;
const TARGET_MAX_CORRECTIONS = 2;
// 实际明显小于目标通常是因为画面太简单、编码器用不满码率，继续加码率意义不大。
const TARGET_UNDERSHOOT_ATTEMPT = 0.12;

const ALLOWED_EXTENSIONS = ['.mp4', '.m4v', '.mov', '.mkv', '.avi', '.webm', '.flv', '.wmv', '.mpg', '.mpeg', '.ts', '.mts', '.m2ts', '.3gp'];
const RESOLUTIONS = [
  { value: 'source', label: '原始分辨率' },
  { value: '2160', label: '4K · 2160p' },
  { value: '1440', label: '2K · 1440p' },
  { value: '1080', label: 'Full HD · 1080p' },
  { value: '720', label: 'HD · 720p' },
  { value: '480', label: '标清 · 480p' },
  { value: '360', label: '流畅 · 360p' },
];
const SPEEDS = [
  { value: 'veryslow', label: '极致压缩 · 最慢' },
  { value: 'slow', label: '慢速 · 更省体积' },
  { value: 'medium', label: '标准 · 推荐' },
  { value: 'fast', label: '快速 · 稍大' },
  { value: 'veryfast', label: '极速 · 体积最大' },
];
const AUDIO_BITRATES = [64, 96, 128, 160, 192, 256];
const FPS_CHOICES = [
  { value: 'source', label: '保持原帧率' },
  { value: 60, label: '60 fps' },
  { value: 30, label: '30 fps' },
  { value: 25, label: '25 fps' },
  { value: 24, label: '24 fps' },
  { value: 15, label: '15 fps' },
];
const PRESETS = {
  high: {
    id: 'high', name: '高画质', tag: '画质优先',
    description: '细节优先，适合收藏、归档与二次创作',
    crf: 18, speed: 'slow', resolution: 'source', audioBitrateKbps: 192, bitrateRatio: 0.68,
  },
  medium: {
    id: 'medium', name: '均衡', tag: '推荐',
    description: '画质与体积的平衡点，适合分享与网盘留存',
    crf: 23, speed: 'medium', resolution: '1080', audioBitrateKbps: 128, bitrateRatio: 0.46,
  },
  low: {
    id: 'low', name: '小体积', tag: '省空间',
    description: '体积优先，适合聊天软件、邮件与快速传输',
    crf: 28, speed: 'fast', resolution: '720', audioBitrateKbps: 96, bitrateRatio: 0.28,
  },
};
const RESOLUTION_VALUES = new Set(RESOLUTIONS.map((item) => item.value));
const SPEED_VALUES = new Set(SPEEDS.map((item) => item.value));
const FPS_VALUES = new Set(FPS_CHOICES.map((item) => item.value));
const MODE_LABELS = { quality: '画质优先', bitrate: '指定码率', target: '目标体积' };

class AppError extends Error {
  constructor(message, status = 422) {
    super(message);
    this.name = 'AppError';
    this.status = status;
  }
}

class CancelledError extends Error {
  constructor() {
    super('已取消');
    this.name = 'CancelledError';
  }
}

// ---------------------------------------------------------------------------
// 通用小工具
// ---------------------------------------------------------------------------

function num(value, fallback = 0) {
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : fallback;
}

function clamp(value, min, max) {
  return Math.min(max, Math.max(min, value));
}

function roundTo(value, digits = 1) {
  const factor = 10 ** digits;
  return Math.round(value * factor) / factor;
}

function cleanName(name) {
  const base = String(name || '').replace(/\\/g, '/').split('/').pop() || 'video';
  const cleaned = base.replace(/[\x00-\x1f\x7f<>:"/\\|?*]/g, '_').replace(/^[. ]+|[. ]+$/g, '');
  return (cleaned || 'video').slice(0, 180);
}

function baseStem(name) {
  const cleaned = cleanName(name);
  const index = cleaned.lastIndexOf('.');
  const stem = index > 0 ? cleaned.slice(0, index) : cleaned;
  return (stem || 'video').replace(/[. ]+$/g, '').slice(0, 120) || 'video';
}

function extensionOf(name) {
  const match = /\.[A-Za-z0-9]+$/.exec(String(name || ''));
  return match ? match[0].toLowerCase() : '';
}

function parseFps(value) {
  if (!value || value === '0/0') return null;
  const text = String(value);
  if (text.includes('/')) {
    const [top, bottom] = text.split('/').map(Number);
    if (!Number.isFinite(top) || !Number.isFinite(bottom) || bottom === 0) return null;
    const fps = top / bottom;
    return fps > 0 && fps < 10000 ? roundTo(fps, 3) : null;
  }
  const fps = Number(text);
  return Number.isFinite(fps) && fps > 0 && fps < 10000 ? roundTo(fps, 3) : null;
}

function rotationOf(stream) {
  let rotation = 0;
  if (stream && stream.tags) {
    for (const [key, value] of Object.entries(stream.tags)) {
      if (key.toLowerCase() === 'rotate') rotation = num(value, rotation);
    }
  }
  for (const sideData of (stream && stream.side_data_list) || []) {
    if (sideData && Object.prototype.hasOwnProperty.call(sideData, 'rotation')) {
      rotation = num(sideData.rotation, rotation);
    }
  }
  const normalized = Math.round(rotation) % 360;
  return normalized < 0 ? normalized + 360 : normalized;
}

function outputDimensions(width, height, resolution) {
  const w = Math.max(2, Math.trunc(num(width)));
  const h = Math.max(2, Math.trunc(num(height)));
  if (resolution === 'source') return [w, h];
  const cap = Number(resolution);
  const shortSide = Math.min(w, h);
  if (!cap || shortSide <= cap) return [w, h];
  const scale = cap / shortSide;
  return [
    Math.max(2, Math.round((w * scale) / 2) * 2),
    Math.max(2, Math.round((h * scale) / 2) * 2),
  ];
}

// ---------------------------------------------------------------------------
// 设置校验与压缩方案（与本地版 app/core.py 相同规则）
// ---------------------------------------------------------------------------

function strictInt(value, name, minimum, maximum) {
  let number = value;
  if (typeof number === 'string' && number.trim() !== '') number = Number(number);
  if (typeof number !== 'number' || !Number.isFinite(number) || !Number.isInteger(number)) {
    throw new AppError(`${name} 必须是整数。`);
  }
  if (number < minimum || number > maximum) {
    throw new AppError(`${name} 需要在 ${minimum} 到 ${maximum} 之间。`);
  }
  return number;
}

function normalizeSettings(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
    throw new AppError('压缩设置格式不正确。');
  }
  const mode = raw.mode === undefined ? 'quality' : raw.mode;
  if (!Object.prototype.hasOwnProperty.call(MODE_LABELS, mode)) {
    throw new AppError('不支持的压缩方式。');
  }
  const resolutionRaw = raw.resolution === undefined ? 'source' : raw.resolution;
  const resolution = typeof resolutionRaw === 'number' ? String(resolutionRaw) : resolutionRaw;
  if (typeof resolution !== 'string' || !RESOLUTION_VALUES.has(resolution)) {
    throw new AppError('不支持这个分辨率选项。');
  }
  const speed = raw.speed === undefined ? 'medium' : raw.speed;
  if (typeof speed !== 'string' || !SPEED_VALUES.has(speed)) {
    throw new AppError('不支持的编码速度选项。');
  }
  const fpsRaw = raw.fps === undefined ? 'source' : raw.fps;
  let fps = 'source';
  if (String(fpsRaw) !== 'source') {
    if (typeof fpsRaw === 'boolean' || fpsRaw === null) throw new AppError('帧率设置不正确。');
    const candidate = strictInt(fpsRaw, '帧率', 1, 240);
    if (!FPS_VALUES.has(candidate)) throw new AppError('不支持这个帧率选项。');
    fps = candidate;
  }
  const audioEnabled = raw.audioEnabled === undefined ? true : raw.audioEnabled;
  if (typeof audioEnabled !== 'boolean') throw new AppError('音频开关设置不正确。');
  const audioBitrateKbps = strictInt(raw.audioBitrateKbps === undefined ? 128 : raw.audioBitrateKbps, '音频码率', 32, 320);
  if (!AUDIO_BITRATES.includes(audioBitrateKbps)) throw new AppError('不支持这个音频码率选项。');
  const crf = strictInt(raw.crf === undefined ? 23 : raw.crf, 'CRF 画质值', MIN_CRF, MAX_CRF);

  let videoBitrateKbps = null;
  if (raw.videoBitrateKbps !== undefined && raw.videoBitrateKbps !== null) {
    videoBitrateKbps = strictInt(raw.videoBitrateKbps, '视频码率', MIN_VIDEO_KBPS, MAX_VIDEO_KBPS);
  }
  let targetSizeMB = null;
  if (raw.targetSizeMB !== undefined && raw.targetSizeMB !== null) {
    if (typeof raw.targetSizeMB === 'boolean') throw new AppError('目标大小必须是数字。');
    targetSizeMB = Number(raw.targetSizeMB);
    if (!Number.isFinite(targetSizeMB)) throw new AppError('请输入有效的目标大小。');
    if (targetSizeMB < MIN_TARGET_MB || targetSizeMB > MAX_TARGET_MB) {
      throw new AppError(`目标大小需要在 ${MIN_TARGET_MB} MB 到 ${MAX_TARGET_MB} MB 之间。`);
    }
    targetSizeMB = roundTo(targetSizeMB, 4);
  }
  if (mode === 'bitrate' && videoBitrateKbps === null) throw new AppError('请输入视频码率。');
  if (mode === 'target' && targetSizeMB === null) throw new AppError('请输入目标文件大小。');

  return { mode, resolution, speed, fps, audioEnabled, audioBitrateKbps, crf, videoBitrateKbps, targetSizeMB };
}

function resolutionLabel(resolution, width, height) {
  if (resolution === 'source') return '原始分辨率';
  const labels = { 2160: '4K', 1440: '2K', 1080: '1080p', 720: '720p', 480: '480p', 360: '360p' };
  return `${labels[resolution] || resolution + 'p'} · ${width}×${height}`;
}

function calculatePlan(settings, media) {
  const clean = normalizeSettings(settings);
  const width = outputDimensions(media.width, media.height, clean.resolution)[0];
  const height = outputDimensions(media.width, media.height, clean.resolution)[1];
  const duration = num(media.durationSec);
  if (!(duration > 0)) throw new AppError('无法读取视频时长，不能生成压缩方案。');
  const audioIncluded = Boolean(clean.audioEnabled && media.hasAudio);
  const audioKbps = audioIncluded ? clean.audioBitrateKbps : null;
  const sourceSize = num(media.sizeBytes);
  let crf = null;
  let videoKbps = null;
  let estimated = null;
  let targetBytes = null;
  let passes = 1;

  if (clean.mode === 'quality') {
    crf = clean.crf;
  } else if (clean.mode === 'bitrate') {
    videoKbps = clean.videoBitrateKbps;
    passes = 2;
    estimated = Math.round(((videoKbps + (audioKbps || 0)) * 1000 / 8 * duration) / OVERHEAD);
  } else {
    passes = 2;
    targetBytes = Math.round(clean.targetSizeMB * MB);
    const totalKbps = targetBytes * 8 / duration / 1000;
    videoKbps = Math.floor(totalKbps * OVERHEAD - (audioKbps || 0));
    if (videoKbps < MIN_VIDEO_KBPS) {
      throw new AppError(
        `目标 ${Number(clean.targetSizeMB.toFixed(4))} MB 太小，无法在这么短的视频里同时容纳画面和声音。`
        + `请把目标调大${audioIncluded ? '，或关闭音频后重试' : ''}。`,
      );
    }
    if (videoKbps > MAX_VIDEO_KBPS) {
      throw new AppError('目标大小相对视频时长过大，所需码率超出工具上限。请调小目标，或改用“画质优先 / 指定码率”。');
    }
    estimated = targetBytes;
  }

  const warnings = [];
  if (clean.mode === 'target' && targetBytes !== null && sourceSize > 0 && targetBytes >= sourceSize) {
    warnings.push('目标大小不小于原文件，压完未必会更小。');
  }
  if (clean.mode === 'bitrate' && estimated !== null && sourceSize > 0 && estimated > sourceSize * 1.02) {
    warnings.push('设定码率高于原片水平，输出可能比原文件更大。');
  }
  const sourceFps = num(media.fps);
  if (clean.fps !== 'source' && sourceFps > 0 && Number(clean.fps) > sourceFps + 0.01) {
    warnings.push(`所选帧率高于原片（约 ${sourceFps} fps），不会增加画面细节。`);
  }

  const scaled = width !== num(media.width) || height !== num(media.height);
  return {
    valid: true,
    mode: clean.mode,
    passes,
    resolution: clean.resolution,
    width,
    height,
    resolutionLabel: resolutionLabel(clean.resolution, width, height),
    sourceWidth: num(media.width),
    sourceHeight: num(media.height),
    scaled,
    fps: clean.fps === 'source' ? null : Number(clean.fps),
    sourceFps: sourceFps || null,
    speed: clean.speed,
    crf,
    videoBitrateKbps: videoKbps,
    audioIncluded,
    audioBitrateKbps: audioKbps,
    estimatedSizeBytes: estimated,
    target: targetBytes !== null ? { sizeBytes: targetBytes, sizeMB: clean.targetSizeMB } : null,
    source: {
      sizeBytes: sourceSize,
      durationSec: duration,
      videoBitrateKbps: media.videoBitrateKbps ?? null,
      fps: media.fps ?? null,
      hasAudio: Boolean(media.hasAudio),
    },
    overheadFactor: OVERHEAD,
    warnings,
    container: 'mp4',
    videoCodec: 'h264',
    audioCodec: audioIncluded ? 'aac' : null,
  };
}

function buildCommands(plan, inputName) {
  const filters = [];
  if (plan.scaled) {
    filters.push(`scale=${plan.width}:${plan.height}:flags=lanczos`, 'setsar=1');
  }
  if (plan.fps) filters.push(`fps=${plan.fps}`);
  const head = ['-hide_banner', '-loglevel', 'error', '-i', inputName];
  const videoMap = ['-map', '0:v:0'];
  if (filters.length) videoMap.push('-vf', filters.join(','));
  const rate = plan.mode === 'quality'
    ? ['-crf', String(plan.crf)]
    : ['-b:v', `${plan.videoBitrateKbps}k`];
  const videoCodec = [
    '-c:v', 'libx264', '-preset', plan.speed, '-pix_fmt', 'yuv420p', ...rate,
  ];
  const audioArgs = plan.audioIncluded
    ? ['-map', '0:a:0?', '-c:a', 'aac', '-b:a', `${plan.audioBitrateKbps}k`]
    : ['-an'];
  const finish = ['-sn', '-dn', '-map_metadata', '-1', '-map_chapters', '-1', '-movflags', '+faststart', 'output.mp4'];

  if (plan.passes === 2) {
    const first = [
      ...head, ...videoMap, ...videoCodec,
      '-pass', '1', '-passlogfile', 'passlog', '-an', '-sn', '-dn', '-f', 'null', 'pass1.tmp',
    ];
    const second = [...head, ...videoMap, ...videoCodec, '-pass', '2', '-passlogfile', 'passlog', ...audioArgs, ...finish];
    return [first, second];
  }
  return [[...head, ...videoMap, ...videoCodec, ...audioArgs, ...finish]];
}

function correctedTargetBitrate(plan, actualBytes) {
  if (!plan || plan.mode !== 'target' || plan.passes !== 2 || !plan.target) return null;
  const targetBytes = Number(plan.target.sizeBytes) || 0;
  const duration = Number((plan.source && plan.source.durationSec) || 0);
  const current = Number(plan.videoBitrateKbps);
  if (!(targetBytes > 0) || !(duration > 0) || !(actualBytes > 0) || !Number.isFinite(current)) return null;
  const drift = (actualBytes - targetBytes) / targetBytes;
  if (Math.abs(drift) <= TARGET_CORRECTION_TOLERANCE) return null;
  if (drift < -TARGET_UNDERSHOOT_ATTEMPT) return null;
  // 把体积差换算成码率差（kbps）：多出来的体积就降码率，少了的就加码率。
  const deltaKbps = (actualBytes - targetBytes) * 8 / duration / 1000;
  const proposed = Math.round(Math.max(MIN_VIDEO_KBPS, Math.min(MAX_VIDEO_KBPS, current - deltaKbps)));
  return proposed !== Math.round(current) ? proposed : null;
}

// ---------------------------------------------------------------------------
// ffmpeg.wasm 引擎与文件探测
// ---------------------------------------------------------------------------

let ffmpeg = null;
let enginePromise = null;
let engineLoading = false;
let engineThreadsActive = onlineThreads();
let currentLogs = [];
let activeJob = null;
let mediaRecord = null;
let lastThumbUrl = null;
let lastOutputUrl = null;
let uploadGeneration = 0;
let uploadQueue = Promise.resolve();
let uploadSerial = 0;
let jobSerial = 0;
let fileSerial = 0;
const jobs = new Map();

function onlineConfig() {
  return {
    app: { name: 'FramePress', title: '帧压 FramePress', version: '1.0.0' },
    levels: ['high', 'medium', 'low'].map((key) => PRESETS[key]),
    resolutions: RESOLUTIONS,
    speeds: SPEEDS,
    audioBitrates: AUDIO_BITRATES,
    fpsChoices: FPS_CHOICES,
    limits: {
      minVideoKbps: MIN_VIDEO_KBPS,
      maxVideoKbps: MAX_VIDEO_KBPS,
      minTargetMB: MIN_TARGET_MB,
      maxTargetMB: MAX_TARGET_MB,
      minCrf: MIN_CRF,
      maxCrf: MAX_CRF,
      maxUploadBytes: MAX_UPLOAD_BYTES,
      allowedExtensions: ALLOWED_EXTENSIONS,
    },
  };
}

async function safeDelete(instance, path) {
  try {
    await instance.deleteFile(path);
  } catch {
    // 文件不存在或引擎已终止：无需处理。
  }
}

async function ensureEngine() {
  if (ffmpeg && ffmpeg.loaded) return ffmpeg;
  if (!enginePromise) {
    engineLoading = true;
    enginePromise = (async () => {
      if (typeof WebAssembly === 'undefined') {
        throw new AppError('当前浏览器不支持 WebAssembly，无法运行在线压缩引擎。请换用较新的 Edge / Chrome / Firefox。', 503);
      }
      const vendor = new URL('./vendor/', import.meta.url);
      const threads = onlineThreads();
      // 启用多线程需要 SharedArrayBuffer 和跨源隔离（由 coi-serviceworker.js 提供）。
      // 如果多线程内核加载失败，自动退回单线程内核，保证在线版仍然可用。
      const candidates = [];
      if (threads > 1) candidates.push({ dir: 'core-mt', threads });
      candidates.push({ dir: 'core', threads: undefined });
      let lastError = null;
      for (const candidate of candidates) {
        const instance = new FFmpeg();
        instance.on('log', ({ message }) => {
          currentLogs.push(String(message));
          if (currentLogs.length > 300) currentLogs.shift();
        });
        instance.on('progress', (event) => {
          if (activeJob) handleFfmpegProgress(activeJob, event);
        });
        const config = {
          coreURL: new URL(`${candidate.dir}/ffmpeg-core.js`, vendor).href,
          wasmURL: new URL(`${candidate.dir}/ffmpeg-core.wasm`, vendor).href,
          classWorkerURL: new URL('ffmpeg/worker.js', vendor).href,
        };
        if (candidate.threads !== undefined) config.threads = candidate.threads;
        try {
          await instance.load(config);
          ffmpeg = instance;
          engineThreadsActive = candidate.threads || 1;
          return instance;
        } catch (error) {
          lastError = error;
          engineThreadsActive = 1;
          try {
            await instance.terminate();
          } catch {
            // 内核没有成功加载时 terminate 可能报错，忽略即可。
          }
        }
      }
      throw lastError || new Error('没有可用的编码内核。');
    })();
    enginePromise.catch(() => {
      engineLoading = false;
      enginePromise = null;
    });
  }
  try {
    const instance = await enginePromise;
    engineLoading = false;
    return instance;
  } catch (error) {
    engineLoading = false;
    throw new AppError(`在线引擎加载失败，请检查网络后刷新页面重试。（${error.message || error}）`, 503);
  }
}

function onlineThreads() {
  if (typeof SharedArrayBuffer === 'undefined') return 1;
  if (window.crossOriginIsolated !== true) return 1;
  const cores = Number(navigator.hardwareConcurrency) || 2;
  return Math.max(2, Math.min(cores, 8));
}

async function probeInMem(instance, inputName) {
  currentLogs = [];
  const outName = `probe-${Date.now()}-${Math.random().toString(36).slice(2)}.json`;
  let code;
  try {
    code = await instance.ffprobe([
      '-v', 'error', '-print_format', 'json', '-show_format', '-show_streams',
      inputName, '-o', outName,
    ]);
  } catch (error) {
    throw new AppError(`在线引擎无法读取这个文件：${error.message || error}`, 422);
  }
  try {
    if (code !== 0) {
      throw new AppError('无法识别这个文件，它可能不是视频或已经损坏。', 422);
    }
    let raw;
    try {
      raw = await instance.readFile(outName);
    } catch {
      throw new AppError('读取到的视频信息不完整，请重试。', 422);
    }
    const text = typeof raw === 'string' ? raw : new TextDecoder().decode(raw);
    let payload;
    try {
      payload = JSON.parse(text);
    } catch {
      throw new AppError('读取到的视频信息不完整，请重试。', 422);
    }
    return payload;
  } finally {
    await safeDelete(instance, outName);
  }
}

function parseProbe(payload, file) {
  const streams = Array.isArray(payload.streams) ? payload.streams : [];
  const format = payload.format || {};
  const video = streams.find((item) => item.codec_type === 'video' && !(item.disposition && item.disposition.attached_pic));
  if (!video) throw new AppError('这个文件里没有可处理的视频画面（它可能只有音频或只是图片）。', 422);
  let width = Math.trunc(num(video.width));
  let height = Math.trunc(num(video.height));
  if (width <= 0 || height <= 0) throw new AppError('无法读取视频分辨率，请更换文件后重试。', 422);
  const rotation = rotationOf(video);
  if (rotation === 90 || rotation === 270) [width, height] = [height, width];
  const duration = num(format.duration) > 0 ? num(format.duration) : num(video.duration);
  if (!(duration > 0)) throw new AppError('无法读取视频时长，这个文件可能不完整。', 422);
  const fileSize = num(file && file.size);
  const totalBps = num(format.bit_rate) > 0 ? num(format.bit_rate) : (duration > 0 && fileSize > 0 ? fileSize * 8 / duration : 0);
  const audio = streams.find((item) => item.codec_type === 'audio') || null;
  const audioBps = audio ? num(audio.bit_rate) : 0;
  let videoBps = num(video.bit_rate);
  if (!(videoBps > 0)) videoBps = Math.max(totalBps - audioBps, totalBps * 0.9);
  if (!(videoBps > 0) && fileSize > 0) videoBps = fileSize * 8 / duration * 0.95;
  const fps = parseFps(video.avg_frame_rate) || parseFps(video.r_frame_rate);
  const audioInfo = audio ? {
    codec: String(audio.codec_name || 'unknown'),
    bitrateKbps: audioBps > 0 ? Math.round(audioBps / 1000) : null,
    channels: Math.trunc(num(audio.channels)) || null,
    sampleRate: Math.trunc(num(audio.sample_rate)) || null,
  } : null;
  return {
    name: cleanName(file && file.name),
    sizeBytes: fileSize,
    durationSec: roundTo(duration, 3),
    width,
    height,
    fps,
    videoCodec: String(video.codec_name || 'unknown'),
    pixFmt: video.pix_fmt || null,
    bitrateKbps: totalBps > 0 ? Math.round(totalBps / 1000) : null,
    videoBitrateKbps: videoBps > 0 ? Math.round(videoBps / 1000) : null,
    hasAudio: Boolean(audio),
    audio: audioInfo,
    audioCodec: audioInfo ? audioInfo.codec : null,
    audioBitrateKbps: audioInfo ? audioInfo.bitrateKbps : null,
    container: format.format_name || null,
    rotation,
  };
}

async function extractThumbnail(instance, inputName, duration) {
  const seek = duration > 1 ? Math.max(0, Math.min(duration * 0.1, 4)) : 0;
  const argsFor = (position) => [
    '-hide_banner', '-loglevel', 'error', '-ss', position.toFixed(3), '-i', inputName,
    '-map', '0:v:0', '-frames:v', '1',
    '-vf', 'scale=720:720:force_original_aspect_ratio=decrease:force_divisible_by=2',
    '-q:v', '3', '-update', '1', 'thumb.jpg',
  ];
  try {
    let code = await instance.exec(argsFor(seek));
    if (code !== 0 && seek > 0) code = await instance.exec(argsFor(0));
    if (code !== 0) return null;
    const data = await instance.readFile('thumb.jpg');
    return URL.createObjectURL(new Blob([data], { type: 'image/jpeg' }));
  } catch {
    return null;
  } finally {
    await safeDelete(instance, 'thumb.jpg');
  }
}

function publicMedia(record) {
  const copy = { ...record };
  delete copy.file;
  delete copy.thumbnailBlob;
  return copy;
}

async function uploadFile(file, generation) {
  const name = cleanName(file && file.name);
  const extension = extensionOf(name);
  if (!ALLOWED_EXTENSIONS.includes(extension)) {
    throw new AppError('不支持这种文件格式。请选择 MP4、MOV、MKV、AVI、WebM、TS 等常见视频文件。', 415);
  }
  if (!file || file.size <= 0) throw new AppError('文件内容为空。', 400);
  if (file.size > MAX_UPLOAD_BYTES) {
    throw new AppError('在线版单个文件上限为 1 GB。更大的视频请使用本地完整版（支持 20 GB）。', 413);
  }
  if (generation !== uploadGeneration) throw new AppError('已取消导入。', 499);

  let instance;
  try {
    instance = await ensureEngine();
  } catch (error) {
    throw error instanceof AppError ? error : new AppError(`在线引擎加载失败：${error.message || error}`, 503);
  }
  if (generation !== uploadGeneration) throw new AppError('已取消导入。', 499);

  const inputName = `input${extension}`;
  try {
    currentLogs = [];
    await instance.writeFile(inputName, await fetchFile(file));
    if (generation !== uploadGeneration) throw new AppError('已取消导入。', 499);

    let payload;
    try {
      payload = await probeInMem(instance, inputName);
    } catch (error) {
      if (error instanceof AppError) throw error;
      throw new AppError('无法识别这个文件，它可能不是视频或格式不受当前浏览器引擎支持。', 422);
    }
    const info = parseProbe(payload, file);
    const thumbnailUrl = generation === uploadGeneration
      ? await extractThumbnail(instance, inputName, info.durationSec)
      : null;
    if (generation !== uploadGeneration) {
      if (thumbnailUrl) URL.revokeObjectURL(thumbnailUrl);
      throw new AppError('已取消导入。', 499);
    }

    // 新文件提交时才替换旧状态，取消的导入不会影响当前页面。
    if (lastThumbUrl) URL.revokeObjectURL(lastThumbUrl);
    if (lastOutputUrl) URL.revokeObjectURL(lastOutputUrl);
    lastThumbUrl = thumbnailUrl;
    lastOutputUrl = null;
    jobs.clear();
    activeJob = null;
    const id = `web-file-${++fileSerial}`;
    mediaRecord = {
      ...info,
      id,
      file,
      uploadedAt: Date.now(),
      thumbnailUrl,
    };
    return { fileId: id, media: publicMedia(mediaRecord) };
  } finally {
    await safeDelete(instance, inputName);
  }
}

function queueUpload(file, generation) {
  uploadSerial += 1;
  const task = uploadQueue.then(
    () => uploadFile(file, generation),
    () => uploadFile(file, generation),
  );
  uploadQueue = task.catch(() => {});
  return task;
}

// ---------------------------------------------------------------------------
// 任务状态与执行
// ---------------------------------------------------------------------------

function errorFromLogs() {
  const lines = currentLogs.map((line) => String(line).trim()).filter(Boolean);
  const text = lines.join('\n');
  const lower = text.toLowerCase();
  if (lower.includes('no space left on device')) return '浏览器存储空间不足，编码已停止。';
  if (lower.includes('invalid data found') || lower.includes('error opening input') || lower.includes('moov atom not found')) {
    return '无法读取视频文件，它可能已损坏或格式不受支持。';
  }
  if (lower.includes('unknown encoder') || lower.includes('encoder not found')) {
    return '当前在线引擎缺少 H.264 编码器。';
  }
  if (lower.includes('out of memory') || lower.includes('memory access out of bounds') || lower.includes('allocation failed')) {
    return '浏览器内存不足。请尝试更短的视频、更低的分辨率，或使用本地完整版。';
  }
  const detail = [...lines].reverse().find((line) => /error|invalid|failed|unable|unknown|not found/i.test(line))
    || lines[lines.length - 1]
    || '';
  return detail ? `编码失败：${detail.slice(0, 240)}` : '';
}

function handleFfmpegProgress(job, event) {
  if (!job || job.status !== 'running' || job.cancelled) return;
  const duration = num(job.plan.source.durationSec, 1) || 1;
  const timeSec = Math.max(0, num(event && event.time) / 1_000_000);
  const reported = num(event && event.progress);
  const ratio = clamp(Math.max(reported, timeSec / duration), 0, 1);
  const mapped = job.passes === 1
    ? 2 + ratio * 97
    : job.passIndex === 1 ? 2 + ratio * 48 : 50 + ratio * 49;
  const now = performance.now();
  const elapsed = Math.max(0, (now - job._startedAt) / 1000);
  const passElapsed = Math.max(0, (now - job._passStartedAt) / 1000);
  job.progress = Math.min(99, Math.max(job.progress, mapped));
  job.elapsedSec = elapsed;
  job.etaSec = job.progress >= 4 && elapsed >= 1 ? elapsed * (100 - job.progress) / job.progress : null;
  if (timeSec > 0 && passElapsed > 0.05) job.speed = timeSec / passElapsed;
}

function jobSnapshot(job) {
  const elapsed = job.status === 'running' && job._startedAt
    ? Math.max(job.elapsedSec || 0, (performance.now() - job._startedAt) / 1000)
    : (job.elapsedSec || 0);
  return {
    ok: true,
    id: job.id,
    fileId: job.fileId,
    status: job.status,
    progress: roundTo(clamp(job.progress || 0, 0, 100), 1),
    phase: job.phase,
    pass: job.passIndex,
    passes: job.passes,
    targetCorrections: job.corrections || 0,
    speed: job.speed ?? null,
    elapsedSec: roundTo(elapsed, 1),
    etaSec: job.etaSec === null || job.etaSec === undefined ? null : roundTo(job.etaSec, 1),
    error: job.error || null,
    errorDetail: job.status === 'error' ? (job.errorDetail || []).slice(-6) : [],
    result: job.result || null,
    createdAt: new Date(job.createdAt).toISOString(),
    startedAt: job.startedAt ? new Date(job.startedAt).toISOString() : null,
    finishedAt: job.finishedAt ? new Date(job.finishedAt).toISOString() : null,
  };
}

function startJob(fileId, settings) {
  if (!mediaRecord || mediaRecord.id !== fileId) {
    throw new AppError('找不到这个视频，请重新导入。', 404);
  }
  const plan = calculatePlan(settings, mediaRecord);
  const job = {
    id: `web-job-${++jobSerial}`,
    fileId,
    media: mediaRecord,
    plan,
    passes: plan.passes,
    passIndex: 0,
    corrections: 0,
    status: 'queued',
    progress: 0,
    phase: '排队中',
    speed: null,
    elapsedSec: 0,
    etaSec: null,
    error: null,
    errorDetail: [],
    result: null,
    cancelled: false,
    createdAt: Date.now(),
    startedAt: null,
    finishedAt: null,
    _startedAt: 0,
    _passStartedAt: 0,
  };
  jobs.set(job.id, job);
  runJob(job);
  return { jobId: job.id, plan, job: jobSnapshot(job) };
}

async function cleanupJobFiles(instance, inputName) {
  if (!instance) return;
  const names = [inputName, 'output.mp4', 'pass1.tmp'];
  try {
    const entries = await instance.listDir('/');
    for (const entry of entries || []) {
      const name = typeof entry === 'string' ? entry : entry.name;
      if (name && name.startsWith('passlog')) names.push(name);
    }
  } catch {
    // listDir 在某些内核版本中不可用，下面仍会尝试常见文件名。
  }
  names.push('passlog', 'passlog.log', 'passlog-0.log', 'passlog-0.log.mbtree', 'passlog.log.mbtree');
  for (const name of new Set(names)) await safeDelete(instance, name);
}

function outputProbe(instance, payload) {
  try {
    const streams = Array.isArray(payload.streams) ? payload.streams : [];
    const format = payload.format || {};
    const video = streams.find((item) => item.codec_type === 'video');
    if (!video) return null;
    let width = Math.trunc(num(video.width));
    let height = Math.trunc(num(video.height));
    const rotation = rotationOf(video);
    if (rotation === 90 || rotation === 270) [width, height] = [height, width];
    const duration = num(format.duration) > 0 ? num(format.duration) : num(video.duration);
    const totalBps = num(format.bit_rate);
    const audio = streams.find((item) => item.codec_type === 'audio') || null;
    const videoBps = num(video.bit_rate);
    return {
      width: width || null,
      height: height || null,
      durationSec: duration > 0 ? roundTo(duration, 3) : null,
      fps: parseFps(video.avg_frame_rate) || parseFps(video.r_frame_rate),
      videoBitrateKbps: videoBps > 0 ? Math.round(videoBps / 1000) : null,
      audioBitrateKbps: audio && num(audio.bit_rate) > 0 ? Math.round(num(audio.bit_rate) / 1000) : null,
      bitrateKbps: totalBps > 0 ? Math.round(totalBps / 1000) : null,
      hasAudio: Boolean(audio),
    };
  } catch {
    return null;
  }
}

async function runJob(job) {
  let instance = null;
  let readyAcknowledged = false;
  try {
    instance = await ensureEngine();
    if (job.cancelled) throw new CancelledError();
    job.status = 'running';
    job.startedAt = Date.now();
    job._startedAt = performance.now();
    job.phase = '准备编码…';
    job.progress = 1;
    activeJob = job;

    const inputName = `input${extensionOf(job.media.name) || '.mp4'}`;
    job.inputName = inputName;
    await instance.writeFile(inputName, await fetchFile(job.media.file));
    if (job.cancelled) throw new CancelledError();

    const commands = buildCommands(job.plan, inputName);
    for (let index = 0; index < commands.length; index += 1) {
      if (job.cancelled) throw new CancelledError();
      job.passIndex = index + 1;
      job.phase = job.passes === 2
        ? (index === 0 ? '第 1 遍 · 分析画面' : '第 2 遍 · 精细编码')
        : '正在编码';
      job._passStartedAt = performance.now();
      currentLogs = [];
      const code = await instance.exec(commands[index]);
      if (job.cancelled) throw new CancelledError();
      if (code !== 0) {
        const detail = errorFromLogs();
        job.errorDetail = currentLogs.slice(-6);
        throw new Error(detail || '编码失败，请重试或更换视频。');
      }
      job.progress = Math.max(job.progress, job.passes === 2 ? (index === 0 ? 50 : 99) : 99);
      job.phase = index === 0 && commands.length === 2 ? '正在整理两遍分析结果…' : '正在整理输出…';
    }
    if (job.cancelled) throw new CancelledError();

    // 目标体积匹配：两遍编码只是第一步。实际体积偏离目标超过容差时，按体积差微调
    // 视频码率，并复用第一遍的分析日志重跑第二遍，最多自动校正 TARGET_MAX_CORRECTIONS 次。
    if (job.plan.mode === 'target') {
      for (let attempt = 1; attempt <= TARGET_MAX_CORRECTIONS; attempt += 1) {
        if (job.cancelled) throw new CancelledError();
        const current = await instance.readFile('output.mp4');
        const actualBytes = current instanceof Uint8Array ? current.byteLength : new Uint8Array(current).byteLength;
        const nextKbps = correctedTargetBitrate(job.plan, actualBytes);
        if (nextKbps === null) break;
        job.plan.videoBitrateKbps = nextKbps;
        job.corrections = attempt;
        job.passIndex = 2;
        job.phase = `自动校正体积（第 ${attempt} 次）`;
        job._passStartedAt = performance.now();
        currentLogs = [];
        const correctionCommands = buildCommands(job.plan, inputName);
        const code = await instance.exec(correctionCommands[correctionCommands.length - 1]);
        if (job.cancelled) throw new CancelledError();
        if (code !== 0) {
          const detail = errorFromLogs();
          job.errorDetail = currentLogs.slice(-6);
          throw new Error(detail || '自动校正体积失败，请重试或更换视频。');
        }
        job.progress = Math.max(job.progress, 99);
      }
    }
    if (job.cancelled) throw new CancelledError();

    if (activeJob === job) activeJob = null;
    job.progress = 99.5;
    job.phase = '正在整理输出…';
    const data = await instance.readFile('output.mp4');
    const outputBytes = data instanceof Uint8Array ? data : new Uint8Array(data);
    if (!outputBytes.byteLength) throw new Error('编码结束但没有生成有效的输出文件，请重试。');
    let probed = null;
    try {
      probed = outputProbe(instance, await probeInMem(instance, 'output.mp4'));
    } catch {
      probed = null;
    }
    if (job.cancelled) throw new CancelledError();

    const plan = job.plan;
    const size = outputBytes.byteLength;
    const sourceSize = num(plan.source.sizeBytes);
    const duration = (probed && probed.durationSec) || num(plan.source.durationSec);
    const targetBytes = plan.target ? plan.target.sizeBytes : null;
    const savedBytes = sourceSize - size;
    const videoKbps = (probed && probed.videoBitrateKbps)
      || plan.videoBitrateKbps
      || Math.max(0, Math.round(size * 8 / duration / 1000 - (plan.audioBitrateKbps || 0)));
    const audioKbps = plan.audioIncluded ? ((probed && probed.audioBitrateKbps) || plan.audioBitrateKbps) : null;
    const targetDelta = targetBytes ? roundTo((size - targetBytes) / targetBytes * 100, 1) : null;
    const blob = new Blob([outputBytes], { type: 'video/mp4' });
    if (lastOutputUrl) URL.revokeObjectURL(lastOutputUrl);
    const downloadUrl = URL.createObjectURL(blob);
    lastOutputUrl = downloadUrl;
    job.elapsedSec = Math.max(0, (performance.now() - job._startedAt) / 1000);
    const filename = `${baseStem(job.media.name)}_压缩.mp4`;
    const result = {
      outputId: `${job.id}-output`,
      filename,
      downloadUrl,
      sizeBytes: size,
      width: (probed && probed.width) || plan.width,
      height: (probed && probed.height) || plan.height,
      durationSec: duration,
      fps: (probed && probed.fps) || plan.fps || job.media.fps || null,
      videoCodec: 'h264',
      audioCodec: plan.audioIncluded ? 'aac' : null,
      videoBitrateKbps: videoKbps,
      audioBitrateKbps: audioKbps,
      bitrateKbps: Math.round(size * 8 / duration / 1000),
      sourceSizeBytes: sourceSize,
      savedBytes,
      savedPercent: sourceSize > 0 ? roundTo(savedBytes / sourceSize * 100, 1) : null,
      targetSizeBytes: targetBytes,
      targetDeltaPercent: targetDelta,
      targetHit: targetDelta === null ? null : Math.abs(targetDelta) <= 5.0,
      targetCorrections: job.corrections || 0,
      elapsedSec: roundTo(job.elapsedSec, 1),
    };
    job.result = result;
    job.status = 'done';
    job.progress = 100;
    job.phase = '压缩完成';
    job.etaSec = 0;
    job.finishedAt = Date.now();
    readyAcknowledged = true;
  } catch (error) {
    const elapsed = job._startedAt ? Math.max(0, (performance.now() - job._startedAt) / 1000) : 0;
    job.elapsedSec = elapsed;
    if (job.cancelled || error instanceof CancelledError) {
      job.status = 'cancelled';
      job.phase = '已取消';
      job.error = null;
    } else {
      job.status = 'error';
      job.phase = '压缩失败';
      const message = error && error.message ? error.message : String(error);
      const lower = message.toLowerCase();
      if (/memory|allocation|out of bounds|worker failed/.test(lower)) {
        job.error = '浏览器内存不足或引擎意外中断。请尝试更短的视频、更低的分辨率，或使用本地完整版。';
      } else if (/load|fetch|network/.test(lower) && !currentLogs.length) {
        job.error = message;
      } else {
        job.error = message || '压缩过程中出现意外错误，请重试。';
      }
      console.error('FramePress online job failed:', error);
    }
    job.finishedAt = job.finishedAt || Date.now();
    job.etaSec = null;
  } finally {
    if (activeJob === job) activeJob = null;
    job.finishedAt = job.finishedAt || Date.now();
    if (instance) await cleanupJobFiles(instance, job.inputName || '');
    // 成功后任务结束，无需保留额外标记。
    void readyAcknowledged;
  }
}

function cancelJob(jobId) {
  const job = jobs.get(jobId);
  if (!job) throw new AppError('找不到这个压缩任务。', 404);
  if (job.status === 'done' || job.status === 'error' || job.status === 'cancelled') {
    return jobSnapshot(job);
  }
  job.cancelled = true;
  job.status = 'cancelled';
  job.phase = '已取消';
  job.result = null;
  job.error = null;
  job.finishedAt = Date.now();
  if (job._startedAt) job.elapsedSec = Math.max(0, (performance.now() - job._startedAt) / 1000);
  if (activeJob === job) activeJob = null;
  // 队列中取消时引擎可能仍在首次加载，交给 runJob 在加载结束后检查取消标记；
  // 只有真正进入编码后才需要终止 Worker，随后下一次任务会重新加载引擎。
  if (job._startedAt) {
    try {
      if (ffmpeg) ffmpeg.terminate();
    } catch {
      // 引擎可能已经结束，忽略。
    }
    ffmpeg = null;
    enginePromise = null;
    engineLoading = false;
  }
  return jobSnapshot(job);
}

// ---------------------------------------------------------------------------
// 浏览器内的 /api/* 路由
// ---------------------------------------------------------------------------

function jsonResponse(data, status = 200) {
  return new Response(JSON.stringify(data), {
    status,
    headers: { 'Content-Type': 'application/json; charset=utf-8', 'Cache-Control': 'no-store' },
  });
}

async function handleApi(pathname, method, init) {
  if (pathname === '/api/health' && method === 'GET') {
    return jsonResponse({
      ok: true,
      app: 'FramePress',
      version: '1.0.0',
      engine: {
        ready: true,
        kind: 'browser',
        threads: engineThreadsActive,
        version: engineThreadsActive > 1
          ? `ffmpeg.wasm 0.13.0 · ${engineThreadsActive} 线程 · 视频在浏览器本地处理`
          : 'ffmpeg.wasm 0.13.0 · 单线程 · 视频在浏览器本地处理',
        message: '',
      },
      config: onlineConfig(),
      outputDir: '浏览器下载',
    });
  }
  let payload = {};
  if (method === 'POST' && init && init.body) {
    try {
      payload = typeof init.body === 'string' ? JSON.parse(init.body) : init.body;
    } catch {
      throw new AppError('请求内容不是有效的 JSON。', 400);
    }
  }
  if (pathname === '/api/plan' && method === 'POST') {
    if (!mediaRecord || payload.fileId !== mediaRecord.id) throw new AppError('找不到这个视频，请重新导入。', 404);
    const plan = calculatePlan(payload.settings, mediaRecord);
    return jsonResponse({ ok: true, plan });
  }
  if (pathname === '/api/jobs' && method === 'POST') {
    const created = startJob(payload.fileId, payload.settings);
    return jsonResponse({ ok: true, ...created }, 201);
  }
  let match = /^\/api\/jobs\/([^/]+)\/cancel$/.exec(pathname);
  if (match && method === 'POST') {
    return jsonResponse({ ok: true, job: cancelJob(decodeURIComponent(match[1])) });
  }
  match = /^\/api\/jobs\/([^/]+)$/.exec(pathname);
  if (match && method === 'GET') {
    const job = jobs.get(decodeURIComponent(match[1]));
    if (!job) throw new AppError('找不到这个压缩任务。', 404);
    return jsonResponse(jobSnapshot(job));
  }
  if (/^\/api\/outputs\/[^/]+\/reveal$/.test(pathname) || pathname === '/api/reveal-output-folder') {
    return jsonResponse({ ok: true });
  }
  throw new AppError('页面或接口不存在。', 404);
}

window.fetch = async (input, init = {}) => {
  let url;
  try {
    url = input instanceof Request ? input.url : String(input);
  } catch {
    return nativeFetch(input, init);
  }
  let parsed;
  try {
    parsed = new URL(url, window.location.href);
  } catch {
    return nativeFetch(input, init);
  }
  if (parsed.origin !== window.location.origin || !parsed.pathname.startsWith('/api/')) {
    return nativeFetch(input, init);
  }
  const method = String(init.method || (input instanceof Request ? input.method : 'GET')).toUpperCase();
  try {
    return await handleApi(parsed.pathname, method, init);
  } catch (error) {
    const status = error instanceof AppError ? error.status : 500;
    return jsonResponse({ ok: false, error: error && error.message ? error.message : '请求失败，请重试。' }, status);
  }
};

// 原界面的上传使用 XMLHttpRequest，这里提供一个只接管 /api/upload 的轻量实现。
class OnlineUploadXHR {
  constructor() {
    this.upload = {};
    this.status = 0;
    this.statusText = '';
    this.responseText = '';
    this.response = '';
    this.readyState = 0;
    this.onload = null;
    this.onerror = null;
    this.onabort = null;
    this.ontimeout = null;
    this.onprogress = null;
    this.timeout = 0;
    this.withCredentials = false;
    this._method = 'GET';
    this._url = '';
    this._headers = {};
    this._aborted = false;
    this._finished = false;
  }

  open(method, url) {
    this._method = String(method || 'GET').toUpperCase();
    this._url = String(url || '');
    this.readyState = 1;
  }

  setRequestHeader(name, value) {
    this._headers[String(name)] = String(value);
  }

  getResponseHeader() {
    return null;
  }

  addEventListener(type, callback) {
    if (type === 'load') this.onload = callback;
    else if (type === 'error') this.onerror = callback;
    else if (type === 'abort') this.onabort = callback;
  }

  abort() {
    if (this._finished || this._aborted) return;
    this._aborted = true;
    this.readyState = 4;
    uploadGeneration += 1;
    queueMicrotask(() => {
      if (typeof this.onabort === 'function') this.onabort();
    });
  }

  send(file) {
    if (this._method !== 'POST' || !/\/api\/upload(?:\?|$)/.test(this._url)) {
      this.status = 0;
      this.readyState = 4;
      this._finished = true;
      queueMicrotask(() => {
        if (typeof this.onerror === 'function') this.onerror(new ProgressEvent('error'));
      });
      return;
    }
    const generation = ++uploadGeneration;
    const total = file && Number.isFinite(Number(file.size)) ? Number(file.size) : 0;
    queueMicrotask(() => {
      if (this._aborted) return;
      const progressEvent = { lengthComputable: true, loaded: total, total };
      try {
        if (typeof this.upload.onprogress === 'function') this.upload.onprogress(progressEvent);
        if (typeof this.upload.onload === 'function') this.upload.onload(progressEvent);
      } catch (error) {
        console.error(error);
      }
    });
    queueUpload(file, generation).then(
      (data) => {
        if (this._aborted) return;
        this._finished = true;
        this.status = 200;
        this.statusText = 'OK';
        this.readyState = 4;
        this.responseText = JSON.stringify({ ok: true, ...data });
        this.response = this.responseText;
        if (typeof this.onload === 'function') this.onload(new ProgressEvent('load'));
      },
      (error) => {
        if (this._aborted) return;
        this._finished = true;
        this.status = error instanceof AppError ? error.status : 500;
        this.statusText = 'Error';
        this.readyState = 4;
        this.responseText = JSON.stringify({ ok: false, error: error && error.message ? error.message : '导入失败，请重试。' });
        this.response = this.responseText;
        if (typeof this.onload === 'function') this.onload(new ProgressEvent('load'));
      },
    );
  }
}

window.XMLHttpRequest = OnlineUploadXHR;

// 供调试和自动化验证读取内部状态；不影响界面行为。
window.__FRAMEPRESS_BACKEND__ = {
  get media() { return mediaRecord; },
  get engineLoading() { return engineLoading; },
  get engineReady() { return Boolean(ffmpeg && ffmpeg.loaded); },
  get activeJob() { return activeJob ? jobSnapshot(activeJob) : null; },
  get jobs() { return Array.from(jobs.values()).map(jobSnapshot); },
  nativeXHR: NativeXHR,
};
