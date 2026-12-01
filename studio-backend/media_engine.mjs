#!/usr/bin/env node
/**
 * media_engine.mjs
 *
 * Standalone CLI & Storyboard Media Engine for Long Video Workflow.
 * Supports image/video generation plugins and reads configured channels/keys from
 * environment variables, studio_settings.json, or imagegen.channels.json.
 */

import { registerHooks } from 'node:module';
import fs from 'node:fs';
import fsp from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { spawn } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { fileURLToPath, pathToFileURL } from 'node:url';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);

function loadLocalDotenv(envPath = path.join(__dirname, '.env')) {
  if (!fs.existsSync(envPath)) return;
  try {
    const lines = fs.readFileSync(envPath, 'utf8').split(/\r?\n/);
    for (const raw of lines) {
      const line = raw.trim();
      if (!line || line.startsWith('#') || !line.includes('=')) continue;
      const eq = line.indexOf('=');
      const key = line.slice(0, eq).trim();
      if (!key || key in process.env) continue;
      let val = line.slice(eq + 1).trim();
      if (
        val.length >= 2 &&
        ((val.startsWith('"') && val.endsWith('"')) || (val.startsWith("'") && val.endsWith("'")))
      ) {
        val = val.slice(1, -1);
      }
      process.env[key] = val;
    }
  } catch {
    // ignore unreadable .env
  }
}

loadLocalDotenv();

function findInPath(cmdName) {
  const pathEnv = process.env.PATH || '';
  const dirs = pathEnv.split(path.delimiter).filter(Boolean);
  const exts =
    process.platform === 'win32'
      ? (process.env.PATHEXT || '.EXE;.CMD;.BAT').split(';').filter(Boolean)
      : [''];
  for (const dir of dirs) {
    for (const ext of exts) {
      const cand = path.join(dir, cmdName.endsWith(ext) ? cmdName : `${cmdName}${ext}`);
      try {
        if (fs.existsSync(cand) && fs.statSync(cand).isFile()) return cand;
      } catch {
        // continue
      }
    }
  }
  return null;
}

function resolveExecutable(envKeys, cmdName, winFallbacks = []) {
  for (const k of envKeys) {
    const val = (process.env[k] || '').trim();
    if (val) return val;
  }
  const onPath = findInPath(cmdName);
  if (onPath) return onPath;
  for (const fb of winFallbacks) {
    if (fs.existsSync(fb)) return fb;
  }
  return cmdName;
}

// 1. Stub host-only @deepseek-ai/* packages so lib/index.js loads standalone
registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.startsWith('@deepseek-ai/')) {
      return {
        url: 'data:text/javascript,const z=new Proxy(()=>z,{get:()=>z,apply:()=>z});export default z;export const SettingsConflictError=Error;export const credentialRef=x=>x;export const defineTool=x=>x;',
        shortCircuit: true,
      };
    }
    return nextResolve(specifier, context);
  },
});

const HOST_PLUGIN_PATH = path.join(
  os.homedir(),
  '.dsh',
  'profiles',
  'desktop',
  'node_modules',
  '@q253595422',
  'dsh-imagegen-video',
  'lib',
  'index.js'
);
const VENDOR_PLUGIN_PATH = path.join(__dirname, 'vendor', 'dsh-imagegen-video', 'lib', 'index.js');
const DEFAULT_CORDIS_PATCH_PATH =
  process.env.CORDIS_PATCH_PATH || path.join(os.homedir(), '.dsh', 'profiles', 'desktop', 'cordis.patch.yml');
const DEFAULT_CHANNELS_JSON_PATH = path.join(__dirname, 'imagegen.channels.json');
const DEFAULT_STUDIO_SETTINGS_PATH = path.join(
  process.env.STUDIO_DATA_DIR || path.join(__dirname, 'studio_data'),
  'studio_settings.json'
);

const FFMPEG_PATH = resolveExecutable(['FFMPEG_BIN', 'FFMPEG_PATH'], 'ffmpeg', []);
const FFPROBE_PATH = resolveExecutable(['FFPROBE_BIN', 'FFPROBE_PATH'], 'ffprobe', []);
process.env.FFMPEG_PATH ||= FFMPEG_PATH;
process.env.FFPROBE_PATH ||= FFPROBE_PATH;

function resolvePluginUrl() {
  const envPath = (process.env.DSH_IMAGEGEN_PLUGIN_PATH || '').trim();
  if (envPath && fs.existsSync(envPath)) return pathToFileURL(envPath).href;
  if (process.platform === 'win32' && fs.existsSync(HOST_PLUGIN_PATH)) {
    return pathToFileURL(HOST_PLUGIN_PATH).href;
  }
  if (fs.existsSync(VENDOR_PLUGIN_PATH)) return pathToFileURL(VENDOR_PLUGIN_PATH).href;
  if (fs.existsSync(HOST_PLUGIN_PATH)) return pathToFileURL(HOST_PLUGIN_PATH).href;
  throw new Error('找不到 @q253595422/dsh-imagegen-video 插件入口 (vendor 与宿主机均不存在)');
}

const plugin = await import(resolvePluginUrl());
const {
  generateImage,
  generateVideo,
  planVideoLocally,
  describeVideoModel,
} = plugin;

function parseCordisPatchYaml(ymlPath) {
  const raw = fs.readFileSync(ymlPath, 'utf8');
  const lines = raw.split(/\r?\n/);

  let inImagegen = false;
  let inChannels = false;
  let inChannelSecrets = false;
  let currentChannel = null;
  let currentListName = null; // 'models' | 'videoModels'
  let currentModelItem = null;

  const config = {
    channels: [],
    channelSecrets: {},
    defaultChannelId: '',
    defaultModel: 'models/gemini-2.5-flash-image',
    defaultVideoModel: 'gemini-omni-1.2-flash',
    promptModel: '',
    localStoragePath: 'D:\\视频\\VisualAI',
  };

  const unquote = (s) => {
    const t = s.trim();
    if ((t.startsWith('"') && t.endsWith('"')) || (t.startsWith("'") && t.endsWith("'"))) {
      return t.slice(1, -1);
    }
    return t;
  };

  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    if (/^- id:\s*imagegen\s*$/.test(line)) {
      inImagegen = true;
      continue;
    }
    if (inImagegen && /^- id:\s*/.test(line)) {
      break;
    }
    if (!inImagegen) continue;

    // Top-level config keys (4 spaces)
    const topMatch = /^    ([a-zA-Z0-9_]+):\s*(.*)$/.exec(line);
    if (topMatch) {
      const [, key, val] = topMatch;
      inChannels = key === 'channels';
      inChannelSecrets = key === 'channelSecrets';
      currentListName = null;
      currentModelItem = null;
      if (!inChannels && !inChannelSecrets && val !== '') {
        config[key] = unquote(val);
      }
      continue;
    }

    if (inChannelSecrets) {
      const secMatch = /^      ([a-zA-Z0-9-]+):\s*(.+)$/.exec(line);
      if (secMatch) {
        config.channelSecrets[secMatch[1].trim()] = unquote(secMatch[2]);
      }
      continue;
    }

    if (inChannels) {
      const chanStart = /^      - id:\s*(.+)$/.exec(line);
      if (chanStart) {
        currentChannel = {
          id: unquote(chanStart[1]),
          name: '',
          preset: '',
          apiUrl: '',
          apiUrlFull: false,
          watermark: false,
          protocol: 'auto',
          auth: 'api-key',
          subscription: '',
          models: [],
          videoModels: [],
        };
        config.channels.push(currentChannel);
        currentListName = null;
        currentModelItem = null;
        continue;
      }
      if (!currentChannel) continue;

      const chanProp = /^        ([a-zA-Z0-9_]+):\s*(.*)$/.exec(line);
      if (chanProp) {
        const [, k, v] = chanProp;
        if (k === 'models' || k === 'videoModels') {
          currentListName = v.trim() === '[]' ? null : k;
          currentModelItem = null;
        } else {
          currentListName = null;
          currentModelItem = null;
          const clean = unquote(v);
          if (k === 'apiUrlFull' || k === 'watermark') {
            currentChannel[k] = clean === 'true';
          } else {
            currentChannel[k] = clean;
          }
        }
        continue;
      }

      if (currentListName) {
        const aliasMatch = /^          - alias:\s*(.+)$/.exec(line);
        if (aliasMatch) {
          currentModelItem = { alias: unquote(aliasMatch[1]), id: unquote(aliasMatch[1]) };
          currentChannel[currentListName].push(currentModelItem);
          continue;
        }
        const idMatch = /^            id:\s*(.+)$/.exec(line);
        if (idMatch && currentModelItem) {
          currentModelItem.id = unquote(idMatch[1]);
          continue;
        }
      }
    }
  }
  return config;
}

/**
 * Load imagegen channel config from cordis.patch.yml (on host) or secret-free JSON + env vars (in Docker/portable).
 */
export function loadDshImagegenConfig(explicitPath) {
  let config;
  const envCfg = (process.env.IMAGEGEN_CONFIG_PATH || '').trim();
  const envYml = (process.env.CORDIS_PATCH_PATH || '').trim();

  if (explicitPath && fs.existsSync(explicitPath)) {
    config = explicitPath.endsWith('.json')
      ? JSON.parse(fs.readFileSync(explicitPath, 'utf8'))
      : parseCordisPatchYaml(explicitPath);
  } else if (envCfg && fs.existsSync(envCfg)) {
    config = envCfg.endsWith('.json')
      ? JSON.parse(fs.readFileSync(envCfg, 'utf8'))
      : parseCordisPatchYaml(envCfg);
  } else if (envYml && fs.existsSync(envYml)) {
    config = parseCordisPatchYaml(envYml);
  } else if (process.platform === 'win32' && fs.existsSync(DEFAULT_CORDIS_PATCH_PATH)) {
    config = parseCordisPatchYaml(DEFAULT_CORDIS_PATCH_PATH);
  } else if (fs.existsSync(DEFAULT_CHANNELS_JSON_PATH)) {
    config = JSON.parse(fs.readFileSync(DEFAULT_CHANNELS_JSON_PATH, 'utf8'));
  } else {
    throw new Error('找不到生图/生视频渠道配置 (cordis.patch.yml 或 imagegen.channels.json)');
  }

  config.channels ||= [];
  config.channelSecrets ||= {};
  config.defaultModel ||= 'models/gemini-2.5-flash-image';
  config.defaultVideoModel ||= 'gemini-omni-1.2-flash';

  const envSecretsJson = (process.env.IMAGEGEN_CHANNEL_SECRETS_JSON || '').trim();
  if (envSecretsJson) {
    try {
      Object.assign(config.channelSecrets, JSON.parse(envSecretsJson));
    } catch {
      // ignore invalid JSON override
    }
  }

  for (const ch of config.channels) {
    let key = config.channelSecrets[ch.id] || '';
    if (!key && ch.secretEnv && process.env[ch.secretEnv]) {
      key = process.env[ch.secretEnv].trim();
    }
    if (!key) {
      const apiUrl = ch.apiUrl || '';
      if (apiUrl.includes('generativelanguage.googleapis.com') && process.env.GEMINI_API_KEY) {
        key = process.env.GEMINI_API_KEY.trim();
      } else if (apiUrl.includes('dashscope') && (process.env.DASHSCOPE_API_KEY || process.env.QWEN_API_KEY)) {
        key = (process.env.DASHSCOPE_API_KEY || process.env.QWEN_API_KEY).trim();
      }
    }
    ch.apiKey = key;
  }

  // Apply UI-configured studio_settings.json overrides if present
  try {
    if (fs.existsSync(DEFAULT_STUDIO_SETTINGS_PATH)) {
      const st = JSON.parse(fs.readFileSync(DEFAULT_STUDIO_SETTINGS_PATH, 'utf8'));
      const gm = st?.gemini || {};
      if (gm.api_key) {
        const gCh = config.channels.find((c) => (c.apiUrl || '').includes('generativelanguage.googleapis.com') || c.name === 'Gemini');
        if (gCh) {
          gCh.apiKey = gm.api_key.trim();
          if (gm.base_url) gCh.apiUrl = gm.base_url.trim();
        } else {
          config.channels.unshift({
            id: 'studio-gemini',
            name: 'Gemini',
            apiUrl: (gm.base_url || 'https://generativelanguage.googleapis.com/v1beta').trim(),
            apiKey: gm.api_key.trim(),
            apiUrlFull: false,
            protocol: 'google-native',
            models: [{ alias: gm.image_model || 'gemini-3.1-flash-image', id: gm.image_model || 'gemini-3.1-flash-image' }],
            videoModels: [{ alias: gm.video_model || 'gemini-omni-1.2-flash', id: gm.video_model || 'gemini-omni-1.2-flash' }],
          });
        }
      }
      if (gm.image_model) config.defaultModel = gm.image_model;
      if (gm.video_model) config.defaultVideoModel = gm.video_model;
    }
  } catch {
    // ignore invalid studio_settings.json
  }

  const storageOverride = (process.env.VISUALAI_STORAGE_DIR || process.env.IMAGEGEN_LOCAL_STORAGE_PATH || '').trim();
  if (storageOverride) {
    config.localStoragePath = storageOverride;
  }

  if (!config.defaultChannelId && config.channels.length > 0) {
    const withKey = config.channels.find((c) => c.apiKey !== '');
    config.defaultChannelId = withKey ? withKey.id : config.channels[0].id;
  }
  return config;
}

/**
 * Resolve channel + model for image generation.
 */
export function resolveImageChannel(config, requestedModel) {
  const wanted = (requestedModel || config.defaultModel || 'models/gemini-2.5-flash-image').trim();
  for (const ch of config.channels) {
    if (!ch.apiKey) continue;
    const hit = ch.models.find((m) => m.alias === wanted || m.id === wanted);
    if (hit) {
      return { channel: ch, alias: hit.alias, upstreamId: hit.id };
    }
  }
  // Fallback: first channel with an apiKey
  const fallbackCh = config.channels.find((c) => c.apiKey !== '');
  if (!fallbackCh) {
    throw new Error('未找到配置了有效 API Key 的生图渠道，请检查 DSH 生图设置。');
  }
  return { channel: fallbackCh, alias: wanted, upstreamId: wanted };
}

/**
 * Resolve channel + model for video generation.
 */
export function resolveVideoChannel(config, requestedModel) {
  const wanted = (requestedModel || config.defaultVideoModel || 'gemini-omni-1.2-flash').trim();
  for (const ch of config.channels) {
    if (!ch.apiKey) continue;
    const hit = ch.videoModels.find((m) => m.alias === wanted || m.id === wanted);
    if (hit) {
      return { channel: ch, alias: hit.alias, upstreamId: hit.id };
    }
  }
  const fallbackCh = config.channels.find((c) => c.apiKey !== '' && c.videoModels.length > 0);
  if (!fallbackCh) {
    throw new Error(`未找到支持视频模型 ${wanted} 且包含有效 API Key 的渠道。`);
  }
  const firstModel = fallbackCh.videoModels[0];
  return { channel: fallbackCh, alias: firstModel.alias, upstreamId: firstModel.id };
}

/**
 * Convert a local image file into a data URL (`data:image/png;base64,...`).
 */
export async function fileToDataUrl(filePath) {
  const bytes = await fsp.readFile(filePath);
  const ext = path.extname(filePath).toLowerCase();
  const mime =
    ext === '.jpg' || ext === '.jpeg'
      ? 'image/jpeg'
      : ext === '.webp'
        ? 'image/webp'
        : ext === '.gif'
          ? 'image/gif'
          : 'image/png';
  return `data:${mime};base64,${bytes.toString('base64')}`;
}

/**
 * Generate an image using @q253595422/dsh-imagegen-video's generateImage engine.
 */
export async function runGenerateImage(config, options) {
  const {
    prompt,
    outPath,
    model,
    size = '16:9',
    quality = '1k',
    referencePaths = [],
  } = options;

  const { channel, alias, upstreamId } = resolveImageChannel(config, model);
  const isGoogle =
    channel.apiUrl.includes('generativelanguage.googleapis.com') &&
    (upstreamId.startsWith('models/gemini-') || upstreamId.startsWith('gemini-'));

  const upstream = {
    apiUrl: isGoogle
      ? 'https://generativelanguage.googleapis.com/v1beta'
      : channel.apiUrl,
    apiKey: channel.apiKey,
    apiUrlFull: isGoogle ? false : channel.apiUrlFull,
    watermark: false,
    protocol: isGoogle ? 'google-native' : channel.protocol || 'auto',
    channelName: channel.name,
  };

  const dataUrls = [];
  for (const refPath of referencePaths) {
    if (refPath && fs.existsSync(refPath)) {
      dataUrls.push(await fileToDataUrl(refPath));
    }
  }

  const mode = dataUrls.length > 0 ? 'edit' : 'text';
  const request = {
    mode,
    model: alias,
    upstream: upstreamId,
    prompt,
    size,
    quality,
    detail: '',
    n: 1,
    ...(dataUrls.length > 0 ? { image: dataUrls[0], images: dataUrls.slice(1) } : {}),
  };

  console.log(`[ImageGen] Channel="${channel.name}" Model="${upstreamId}" Mode="${mode}" Size="${size}" Refs=${dataUrls.length}`);
  const result = await generateImage(upstream, request);
  if (!result?.images || result.images.length === 0) {
    throw new Error('生图接口未返回图片数据');
  }
  const img = result.images[0];
  const bytes = Buffer.from(img.b64, 'base64');
  await fsp.mkdir(path.dirname(outPath), { recursive: true });
  await fsp.writeFile(outPath, bytes);
  console.log(`[ImageGen] Saved (${(bytes.length / 1024).toFixed(1)} KB) -> ${outPath}`);
  return { outPath, mime: img.mime, bytes: bytes.length, channel: channel.name, model: upstreamId };
}

/**
 * Generate a video clip using @q253595422/dsh-imagegen-video's generateVideo engine.
 */
export async function runGenerateVideo(config, options) {
  const {
    prompt,
    outPath,
    model,
    mode = 'image', // 'text' | 'image' | 'keyframe' | 'reference'
    firstFramePath,
    lastFramePath,
    referencePaths = [],
    aspectRatio = '16:9',
    resolution = '720P',
    seconds = 5,
    useDirectorPlan = false,
  } = options;

  const { channel, alias, upstreamId } = resolveVideoChannel(config, model);
  const entry = describeVideoModel(upstreamId);

  const upstream = {
    apiUrl: channel.apiUrl,
    apiKey: channel.apiKey,
    apiUrlFull: channel.apiUrlFull,
    watermark: false,
    channelName: channel.name,
  };

  // Clamp seconds to what the model supports
  let clampedSeconds = Math.round(Number(seconds) || 5);
  const hasBothKeyframes =
    mode === 'keyframe' &&
    firstFramePath &&
    fs.existsSync(firstFramePath) &&
    lastFramePath &&
    fs.existsSync(lastFramePath);

  if (entry.family === 'google-omni-video') {
    clampedSeconds = Math.max(3, Math.min(hasBothKeyframes ? 10 : 15, clampedSeconds));
  } else if (entry.durations && entry.durations.length > 0) {
    // Snap to closest supported duration
    clampedSeconds = entry.durations.reduce((prev, curr) =>
      Math.abs(curr - clampedSeconds) < Math.abs(prev - clampedSeconds) ? curr : prev
    );
  } else {
    clampedSeconds = Math.max(3, Math.min(15, clampedSeconds));
  }

  let effectivePrompt = prompt.trim();
  if (useDirectorPlan) {
    try {
      const plan = planVideoLocally({
        prompt: effectivePrompt,
        seconds: clampedSeconds,
        aspectRatio,
        resolution,
        mode,
        model: upstreamId,
      });
      if (plan?.prompt) {
        effectivePrompt = plan.prompt;
      }
    } catch {
      // keep original prompt if local planner fails
    }
  }

  const request = {
    mode,
    model: alias,
    upstream: upstreamId,
    channelId: channel.id,
    channel: channel.name,
    prompt: effectivePrompt,
    aspectRatio,
    resolution: resolution.toUpperCase(),
    seconds: clampedSeconds,
  };

  if (mode === 'image') {
    const imgPath = firstFramePath || referencePaths[0];
    if (!imgPath || !fs.existsSync(imgPath)) {
      throw new Error(`图生视频 (mode=image) 需要有效的首帧样图: ${imgPath}`);
    }
    request.image = await fileToDataUrl(imgPath);
  } else if (mode === 'keyframe') {
    if (!firstFramePath || !fs.existsSync(firstFramePath)) {
      throw new Error(`首尾帧模式 (mode=keyframe) 需要有效的首帧样图: ${firstFramePath}`);
    }
    request.firstFrame = await fileToDataUrl(firstFramePath);
    if (lastFramePath && fs.existsSync(lastFramePath)) {
      request.lastFrame = await fileToDataUrl(lastFramePath);
    }
  } else if (mode === 'reference') {
    const refs = [];
    for (const p of [firstFramePath, ...referencePaths]) {
      if (p && fs.existsSync(p)) refs.push(await fileToDataUrl(p));
    }
    if (refs.length === 0) {
      throw new Error('参考图模式 (mode=reference) 至少需要一张参考图');
    }
    request.image = refs[0];
    request.images = refs.slice(1);
  }

  console.log(
    `[VideoGen] Submitting -> Channel="${channel.name}" Model="${upstreamId}" (${entry.family}) Mode="${mode}" Aspect="${aspectRatio}" Res="${request.resolution}" Duration=${clampedSeconds}s`
  );
  const t0 = Date.now();
  const result = await generateVideo(upstream, request, { family: entry.family });
  if (!result?.videos || result.videos.length === 0) {
    throw new Error('生视频接口未返回有效视频数据');
  }
  const clip = result.videos[0];
  await fsp.mkdir(path.dirname(outPath), { recursive: true });
  await fsp.writeFile(outPath, clip.bytes);
  const elapsed = ((Date.now() - t0) / 1000).toFixed(1);
  console.log(
    `[VideoGen] Completed in ${elapsed}s (${(clip.bytes.length / 1024 / 1024).toFixed(2)} MB) -> ${outPath}`
  );

  // Also mirror to DSH VisualAI video history if storage path exists
  let mirrorPath = null;
  try {
    if (config.localStoragePath && fs.existsSync(config.localStoragePath)) {
      const mirrorDir = path.join(config.localStoragePath, 'videos', 'files');
      await fsp.mkdir(mirrorDir, { recursive: true });
      const id = randomUUID();
      const fileName = `${id}-0.mp4`;
      mirrorPath = path.join(mirrorDir, fileName);
      await fsp.copyFile(outPath, mirrorPath);
    }
  } catch {
    mirrorPath = null;
  }

  return {
    outPath,
    mirrorPath,
    bytes: clip.bytes.length,
    seconds: clampedSeconds,
    elapsedSeconds: Number(elapsed),
    model: upstreamId,
  };
}

/**
 * Run an external process (e.g., ffmpeg) and return stdout/stderr.
 */
function runCmd(bin, args) {
  return new Promise((resolve, reject) => {
    const child = spawn(bin, args, { stdio: ['ignore', 'pipe', 'pipe'] });
    let stdout = '';
    let stderr = '';
    child.stdout.on('data', (d) => (stdout += d.toString()));
    child.stderr.on('data', (d) => (stderr += d.toString()));
    child.on('error', reject);
    child.on('close', (code) => {
      if (code === 0) resolve({ stdout, stderr });
      else reject(new Error(`${path.basename(bin)} exited with code ${code}: ${stderr.slice(-600)}`));
    });
  });
}

/**
 * Extract the last frame of a video file to a PNG image (for "接上一镜尾帧续拍").
 */
export async function extractLastFrame(videoPath, outPngPath) {
  await fsp.mkdir(path.dirname(outPngPath), { recursive: true });
  await runCmd(FFMPEG_PATH, [
    '-y',
    '-v',
    'error',
    '-sseof',
    '-0.15',
    '-i',
    videoPath,
    '-frames:v',
    '1',
    '-q:v',
    '2',
    outPngPath,
  ]);
  return outPngPath;
}

/**
 * Generate a 1080p dynamic camera motion clip (Ken Burns pan/zoom) from a keyframe image using local FFmpeg.
 */
export async function generateKenBurnsClip(options) {
  const {
    imagePath,
    outPath,
    seconds = 5,
    aspectRatio = '16:9',
    cameraEffect = 'zoom_in',
  } = options;

  const isPortrait = aspectRatio === '9:16';
  const width = isPortrait ? 1080 : 1920;
  const height = isPortrait ? 1920 : 1080;
  const fps = 30;
  const frames = Math.max(30, Math.round(seconds * fps));

  let zpExpr;
  switch (cameraEffect) {
    case 'zoom_out':
      zpExpr = `z='if(eq(on,1),1.18,max(1.0,zoom-0.18/${frames}))':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'`;
      break;
    case 'pan_right':
      zpExpr = `z='1.12':x='(iw-iw/zoom)*(on/${frames})':y='(ih-ih/zoom)/2'`;
      break;
    case 'pan_left':
      zpExpr = `z='1.12':x='(iw-iw/zoom)*(1-on/${frames})':y='(ih-ih/zoom)/2'`;
      break;
    case 'pan_up':
      zpExpr = `z='1.12':x='(iw-iw/zoom)/2':y='(ih-ih/zoom)*(1-on/${frames})'`;
      break;
    case 'zoom_in':
    default:
      zpExpr = `z='min(zoom+0.16/${frames},1.16)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'`;
      break;
  }

  const vf = [
    `scale=${width * 2}:${height * 2}:force_original_aspect_ratio=increase`,
    `crop=${width * 2}:${height * 2}`,
    `zoompan=${zpExpr}:d=${frames}:s=${width}x${height}:fps=${fps}`,
    'format=yuv420p',
  ].join(',');

  await fsp.mkdir(path.dirname(outPath), { recursive: true });
  await runCmd(FFMPEG_PATH, [
    '-y',
    '-v',
    'error',
    '-loop',
    '1',
    '-i',
    imagePath,
    '-vf',
    vf,
    '-t',
    String(seconds),
    '-r',
    String(fps),
    '-c:v',
    'libx264',
    '-preset',
    'medium',
    '-crf',
    '18',
    '-pix_fmt',
    'yuv420p',
    outPath,
  ]);
  console.log(`[KenBurns] Rendered ${seconds}s 1080p clip (${cameraEffect}) -> ${outPath}`);
  return { outPath, seconds, model: 'ffmpeg-kenburns' };
}

/**
 * Sleep for ms milliseconds.
 */
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

/**
 * Determine whether an upstream API error is transient and worth retrying.
 */
function isTransientError(err) {
  const status = Number(err?.status || err?.cause?.status || 0);
  if ([408, 429, 500, 502, 503, 504].includes(status)) return true;
  const msg = String(err?.message || err || '').toLowerCase();
  return (
    msg.includes('429') ||
    msg.includes('rate limit') ||
    msg.includes('resource_exhausted') ||
    msg.includes('too many requests') ||
    msg.includes('timeout') ||
    msg.includes('timed out') ||
    msg.includes('econnreset') ||
    msg.includes('etimedout') ||
    msg.includes('socket') ||
    msg.includes('fetch failed') ||
    msg.includes('http 50') ||
    msg.includes('502') ||
    msg.includes('503') ||
    msg.includes('504')
  );
}

/**
 * Execute an async function with exponential backoff + jitter on transient errors.
 */
async function withRetry(fn, { maxRetries = 3, baseDelayMs = 2500, label = 'task' } = {}) {
  let attempt = 0;
  while (true) {
    try {
      return await fn();
    } catch (err) {
      attempt += 1;
      if (attempt > maxRetries || !isTransientError(err)) {
        throw err;
      }
      const jitter = Math.floor(Math.random() * 1200);
      const waitMs = Math.min(30_000, baseDelayMs * (2 ** (attempt - 1)) + jitter);
      console.warn(
        `[Retry] ${label} 遇到临时错误 (${err?.message || err})，${(waitMs / 1000).toFixed(1)}s 后自动重试 (${attempt}/${maxRetries})...`
      );
      await sleep(waitMs);
    }
  }
}

/**
 * Bounded concurrency semaphore that tracks worker slot IDs (1..limit).
 */
function createSemaphore(limit) {
  const cap = Math.max(1, Math.floor(Number(limit) || 1));
  let active = 0;
  const freeSlots = Array.from({ length: cap }, (_, i) => i + 1);
  const waiters = [];

  const acquire = () =>
    new Promise((resolve) => {
      if (active < cap) {
        active += 1;
        const slot = freeSlots.shift() ?? active;
        resolve(slot);
      } else {
        waiters.push(resolve);
      }
    });

  const release = (slot) => {
    freeSlots.push(slot);
    active -= 1;
    if (waiters.length > 0 && active < cap) {
      active += 1;
      const next = waiters.shift();
      const nextSlot = freeSlots.shift() ?? active;
      next(nextSlot);
    }
  };

  return {
    cap,
    async run(fn) {
      const slot = await acquire();
      try {
        return await fn(slot);
      } finally {
        release(slot);
      }
    },
  };
}

/**
 * Execute full storyboard image & video generation with concurrency, pipelining, and checkpointing.
 */
export async function runStoryboardPipeline(config, opts) {
  const {
    projectDir,
    stage = 'all', // 'keyframes' | 'videos' | 'media' | 'all'
    imageModel,
    videoModel,
    videoBackend = 'api', // 'api' | 'kenburns'
    force = false,
    concurrency = 4,
    imageConcurrency,
  } = opts;

  const videoWorkers = Math.max(1, Math.min(12, Math.floor(Number(concurrency) || 4)));
  const imgWorkers = Math.max(
    1,
    Math.min(12, Math.floor(Number(imageConcurrency) || Math.max(4, Math.min(8, videoWorkers + 2))))
  );

  const storyboardPath = path.join(projectDir, 'storyboard.json');
  if (!fs.existsSync(storyboardPath)) {
    throw new Error(`找不到分镜脚本文件: ${storyboardPath}`);
  }
  const storyboard = JSON.parse(await fsp.readFile(storyboardPath, 'utf8'));
  const aspectRatio = storyboard.aspect_ratio || '16:9';
  const videoResolution = storyboard.resolution || '720P';
  const globalStyle = storyboard.style_prompt ? `${storyboard.style_prompt}。` : '';

  const castDir = path.join(projectDir, 'cast');
  const keyframesDir = path.join(projectDir, 'keyframes');
  const clipsDir = path.join(projectDir, 'clips');
  await fsp.mkdir(castDir, { recursive: true });
  await fsp.mkdir(keyframesDir, { recursive: true });
  await fsp.mkdir(clipsDir, { recursive: true });

  // Serialize storyboard.json checkpoint writes across concurrent workers
  let saveChain = Promise.resolve();
  const saveStoryboard = () => {
    saveChain = saveChain.then(() =>
      fsp.writeFile(storyboardPath, JSON.stringify(storyboard, null, 2), 'utf8')
    );
    return saveChain;
  };

  const shots = storyboard.shots || [];
  const totalShots = shots.length;
  const castMembers = storyboard.cast || [];
  const castMap = new Map();

  for (const member of castMembers) {
    const castImgPath = path.join(castDir, `${member.id}.png`);
    castMap.set(member.id, { ...member, imagePath: castImgPath });
  }
  for (let i = 0; i < totalShots; i++) {
    const shot = shots[i];
    const shotId = shot.id || `shot_${String(i + 1).padStart(2, '0')}`;
    shot.id = shotId;
    shot.keyframe_path = path.join(keyframesDir, `${shotId}.png`);
    shot.clip_path = path.join(clipsDir, `${shotId}.mp4`);
  }

  const shouldRunKeyframes = stage === 'all' || stage === 'keyframes' || stage === 'media';
  const shouldRunVideos = stage === 'all' || stage === 'videos' || stage === 'media';

  const imageSem = createSemaphore(imgWorkers);
  const videoSem = createSemaphore(videoWorkers);

  // Stage A1: Cast Identity Anchors (parallel)
  if (shouldRunKeyframes && castMembers.length > 0) {
    console.log(`[CastPool] 启动 ${Math.min(imgWorkers, castMembers.length)} 路并发生成 ${castMembers.length} 个角色锚定图...`);
    let castDone = 0;
    const castResults = await Promise.allSettled(
      castMembers.map((member, idx) => {
        const castImgPath = castMap.get(member.id).imagePath;
        if (!force && fs.existsSync(castImgPath) && fs.statSync(castImgPath).size > 1024) {
          castDone += 1;
          console.log(`[Cast] Skipping existing anchor (${castDone}/${castMembers.length}): ${castImgPath}`);
          return Promise.resolve();
        }
        return imageSem.run(async (workerId) => {
          await sleep((idx % imgWorkers) * 120);
          const prompt = `${globalStyle}角色/设定参考图（${member.name}）：${member.prompt}`;
          console.log(`[Cast-W${workerId}] ▶ 生成角色锚定: ${member.id} (${member.name})`);
          await withRetry(
            () =>
              runGenerateImage(config, {
                prompt,
                outPath: castImgPath,
                model: imageModel || storyboard.image_model,
                size: aspectRatio,
                quality: '1k',
              }),
            { maxRetries: 3, baseDelayMs: 2500, label: `cast:${member.id}` }
          );
          castDone += 1;
          console.log(`[Cast-W${workerId}] ✅ 完成 ${member.id} [角色进度 ${castDone}/${castMembers.length}]`);
        });
      })
    );
    const failedCast = castResults
      .map((r, i) => (r.status === 'rejected' ? `${castMembers[i].id}: ${r.reason?.message || r.reason}` : null))
      .filter(Boolean);
    if (failedCast.length > 0) {
      throw new Error(`角色锚定图生成失败:\n  - ${failedCast.join('\n  - ')}`);
    }
  }

  // Stage A2: Shot Keyframes (parallel, each shot resolves independently to unblock VideoPool immediately)
  let keyframePromises = [];
  if (shouldRunKeyframes && totalShots > 0) {
    console.log(`[ImagePool] 启动 ${Math.min(imgWorkers, totalShots)} 路并发生成 ${totalShots} 个分镜首帧样图...`);
    let kfDone = 0;
    keyframePromises = shots.map((shot, i) => {
      const shotId = shot.id;
      const keyframePath = shot.keyframe_path;
      if (!force && fs.existsSync(keyframePath) && fs.statSync(keyframePath).size > 1024) {
        kfDone += 1;
        console.log(`[Keyframe] Skipping existing (${kfDone}/${totalShots}): ${keyframePath}`);
        return Promise.resolve(keyframePath);
      }
      return imageSem.run(async (workerId) => {
        await sleep((i % imgWorkers) * 120);
        const refPaths = [];
        const refNotes = [];
        for (const cid of shot.cast_ids || []) {
          const c = castMap.get(cid);
          if (c && fs.existsSync(c.imagePath)) {
            refPaths.push(c.imagePath);
            refNotes.push(`参考图${refPaths.length}为「${c.name}」（保持其外观与面部特征一致）`);
          }
        }
        const fullImagePrompt = [
          globalStyle,
          refNotes.length > 0 ? `${refNotes.join('，')}。` : '',
          shot.image_prompt || shot.video_prompt || shot.narration,
        ]
          .filter(Boolean)
          .join('');

        console.log(`[Img-W${workerId}] ▶ 生成分镜样图 ${shotId}...`);
        await withRetry(
          () =>
            runGenerateImage(config, {
              prompt: fullImagePrompt,
              outPath: keyframePath,
              model: imageModel || storyboard.image_model,
              size: aspectRatio,
              quality: '1k',
              referencePaths: refPaths,
            }),
          { maxRetries: 3, baseDelayMs: 2500, label: `keyframe:${shotId}` }
        );
        kfDone += 1;
        console.log(`[Img-W${workerId}] ✅ 样图完成 ${shotId} [样图进度 ${kfDone}/${totalShots}]`);
        await saveStoryboard();
        return keyframePath;
      });
    });
  } else {
    keyframePromises = shots.map((shot) => Promise.resolve(shot.keyframe_path));
  }

  // Stage B: Video Clips (parallel & pipelined with keyframes!)
  const clipPromises = [];
  if (shouldRunVideos && totalShots > 0) {
    const camCycle = ['zoom_in', 'pan_right', 'zoom_out', 'pan_left', 'pan_up'];
    console.log(
      `[VideoPool] 启动 ${Math.min(videoWorkers, totalShots)} 路并发渲染通道 (共 ${totalShots} 个片段, 后端=${videoBackend}, 流水线并发模式)...`
    );
    let vidDone = 0;

    for (let i = 0; i < totalShots; i++) {
      const shot = shots[i];
      const shotId = shot.id;
      const clipPath = shot.clip_path;
      const shotMode = shot.video_mode || 'image';
      const prevClipPromise = i > 0 ? clipPromises[i - 1] : null;

      const p = (async () => {
        // Wait for dependencies BEFORE acquiring a video worker slot (prevents deadlock!)
        if (shouldRunKeyframes) {
          await keyframePromises[i];
          if (shotMode === 'keyframe' && !shot.last_frame_path && i + 1 < totalShots) {
            await keyframePromises[i + 1];
          }
        }
        if (shotMode === 'chain_last_frame' && prevClipPromise) {
          await prevClipPromise;
        }

        if (!force && fs.existsSync(clipPath) && fs.statSync(clipPath).size > 10_000) {
          vidDone += 1;
          console.log(`[Clip] Skipping existing (${vidDone}/${totalShots}): ${clipPath}`);
          return clipPath;
        }

        return videoSem.run(async (workerId) => {
          await sleep((i % videoWorkers) * 180);
          const targetSeconds = Number(shot.target_seconds || shot.seconds || 5);
          const effectiveBackend = shot.video_backend || videoBackend;

          if (effectiveBackend === 'kenburns') {
            console.log(`[Vid-W${workerId}] ▶ 本地运镜渲染 ${shotId} (${targetSeconds}s)...`);
            await generateKenBurnsClip({
              imagePath: shot.keyframe_path,
              outPath: clipPath,
              seconds: targetSeconds,
              aspectRatio,
              cameraEffect: shot.camera_effect || camCycle[i % camCycle.length],
            });
            vidDone += 1;
            console.log(`[Vid-W${workerId}] ✅ 完成 ${shotId} [视频进度 ${vidDone}/${totalShots}]`);
            await saveStoryboard();
            return clipPath;
          }

          let modeForEngine = 'image';
          let firstFramePath = shot.keyframe_path;
          let lastFramePath = shot.last_frame_path;

          if (shotMode === 'chain_last_frame' && i > 0) {
            const prevClip = shots[i - 1].clip_path;
            if (prevClip && fs.existsSync(prevClip)) {
              const chainedFrame = path.join(keyframesDir, `${shotId}_chained_first.png`);
              await extractLastFrame(prevClip, chainedFrame);
              firstFramePath = chainedFrame;
            }
            modeForEngine = 'image';
          } else if (shotMode === 'keyframe') {
            modeForEngine = 'keyframe';
            if (!lastFramePath && i + 1 < totalShots) {
              const nextKf = shots[i + 1].keyframe_path;
              if (nextKf && fs.existsSync(nextKf)) {
                lastFramePath = nextKf;
              }
            }
          } else if (shotMode === 'text') {
            modeForEngine = 'text';
          } else if (shotMode === 'reference') {
            modeForEngine = 'reference';
          }

          const videoRefs = [];
          const videoRefNotes = [];
          for (const cid of shot.cast_ids || []) {
            const c = castMap.get(cid);
            if (c && fs.existsSync(c.imagePath)) {
              videoRefs.push(c.imagePath);
              videoRefNotes.push(`保持角色「${c.name}」与参考图一致`);
            }
          }
          if (shot.scene_ref_path && fs.existsSync(shot.scene_ref_path)) {
            videoRefs.push(shot.scene_ref_path);
          }
          // Auto-upgrade to multi-reference video mode when cast/scene anchors exist and user didn't force keyframe/text
          if (videoRefs.length > 0 && (shotMode === 'reference' || (shotMode === 'image' && shot.use_cast_refs !== false))) {
            const activeVidModel = videoModel || storyboard.video_model || config.defaultVideoModel || '';
            if (/gemini-omni/i.test(activeVidModel)) {
              modeForEngine = 'reference';
            }
          }

          const videoPrompt = [
            globalStyle,
            videoRefNotes.length > 0 ? `${videoRefNotes.join('，')}。` : '',
            shot.video_prompt || shot.image_prompt || shot.narration,
            shot.camera ? `运镜：${shot.camera}。` : '',
          ]
            .filter(Boolean)
            .join(' ');

          console.log(`[Vid-W${workerId}] ▶ 提交云端视频 ${shotId} (${targetSeconds}s, mode=${modeForEngine}, refs=${videoRefs.length})...`);
          const genRes = await withRetry(
            () =>
              runGenerateVideo(config, {
                prompt: videoPrompt,
                outPath: clipPath,
                model: videoModel || storyboard.video_model,
                mode: modeForEngine,
                firstFramePath,
                lastFramePath,
                referencePaths: videoRefs.slice(0, 5),
                aspectRatio,
                resolution: videoResolution,
                seconds: targetSeconds,
                useDirectorPlan: Boolean(shot.use_director_plan),
              }),
            { maxRetries: 3, baseDelayMs: 3500, label: `video:${shotId}` }
          );
          if (genRes?.mirrorPath) {
            shot.mirror_clip_path = genRes.mirrorPath;
          }
          vidDone += 1;
          console.log(
            `[Vid-W${workerId}] ✅ 完成 ${shotId} (${genRes.elapsedSeconds}s, ${(genRes.bytes / 1024 / 1024).toFixed(2)} MB) [视频进度 ${vidDone}/${totalShots}]`
          );
          await saveStoryboard();
          return clipPath;
        });
      })();

      clipPromises.push(p);
    }
  }

  // Wait for all active stages and summarize any errors clearly
  const kfSettled = shouldRunKeyframes ? await Promise.allSettled(keyframePromises) : [];
  const vidSettled = shouldRunVideos ? await Promise.allSettled(clipPromises) : [];
  await saveStoryboard();

  const failures = [];
  kfSettled.forEach((r, i) => {
    if (r.status === 'rejected') {
      failures.push(`样图 ${shots[i].id}: ${r.reason?.message || r.reason}`);
    }
  });
  vidSettled.forEach((r, i) => {
    if (r.status === 'rejected') {
      failures.push(`视频 ${shots[i].id}: ${r.reason?.message || r.reason}`);
    }
  });

  if (failures.length > 0) {
    throw new Error(`部分分镜生成失败 (${failures.length} 个)，其余已完成片段已自动缓存:\n  - ${failures.join('\n  - ')}`);
  }
}

// CLI Entrypoint
function parseArgs(argv) {
  const args = { _: [], refs: [] };
  for (let i = 0; i < argv.length; i++) {
    const token = argv[i];
    if (token.startsWith('--')) {
      const key = token.slice(2);
      const next = argv[i + 1];
      if (key === 'ref') {
        args.refs.push(next);
        i++;
      } else if (next === undefined || next.startsWith('--')) {
        args[key] = true;
      } else {
        args[key] = next;
        i++;
      }
    } else {
      args._.push(token);
    }
  }
  return args;
}

if (process.argv[1] && path.resolve(fileURLToPath(import.meta.url)) === path.resolve(process.argv[1])) {
  const args = parseArgs(process.argv.slice(2));
  const cmd = args._[0] || 'status';
  const config = loadDshImagegenConfig();

  if (cmd === 'status') {
    const summary = {
      defaultModel: config.defaultModel,
      defaultVideoModel: config.defaultVideoModel,
      localStoragePath: config.localStoragePath,
      channels: config.channels.map((c) => ({
        id: c.id,
        name: c.name,
        apiUrl: c.apiUrl,
        hasKey: Boolean(c.apiKey),
        imageModels: c.models.map((m) => m.alias),
        videoModels: c.videoModels.map((m) => m.alias),
      })),
    };
    console.log(JSON.stringify(summary, null, 2));
  } else if (cmd === 'image') {
    await runGenerateImage(config, {
      prompt: args.prompt,
      outPath: path.resolve(args.out),
      model: args.model,
      size: args.size || '16:9',
      quality: args.quality || '1k',
      referencePaths: args.refs.map((r) => path.resolve(r)),
    });
  } else if (cmd === 'video') {
    await runGenerateVideo(config, {
      prompt: args.prompt,
      outPath: path.resolve(args.out),
      model: args.model,
      mode: args.mode || (args['first-frame'] ? 'image' : 'text'),
      firstFramePath: args['first-frame'] ? path.resolve(args['first-frame']) : undefined,
      lastFramePath: args['last-frame'] ? path.resolve(args['last-frame']) : undefined,
      referencePaths: args.refs.map((r) => path.resolve(r)),
      aspectRatio: args.aspect || '16:9',
      resolution: args.resolution || '720P',
      seconds: Number(args.seconds || 5),
      useDirectorPlan: Boolean(args.plan),
    });
  } else if (cmd === 'run-storyboard') {
    await runStoryboardPipeline(config, {
      projectDir: path.resolve(args.project),
      stage: args.stage || 'all',
      imageModel: args['image-model'],
      videoModel: args['video-model'],
      videoBackend: args['video-backend'] || 'api',
      force: Boolean(args.force),
      concurrency: Number(args.concurrency || args['video-concurrency'] || 4),
      imageConcurrency: args['image-concurrency'] ? Number(args['image-concurrency']) : undefined,
    });
  } else {
    throw new Error(`Unknown command: ${cmd}`);
  }
}
