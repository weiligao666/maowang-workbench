'use strict';

const { app, BrowserWindow, ipcMain, Menu, session, shell } = require('electron');
const { spawn } = require('node:child_process');
const fs = require('node:fs');
const http = require('node:http');
const net = require('node:net');
const path = require('node:path');

// Prevent local HTTP proxy tools (e.g., Clash / v2ray) from intercepting localhost backends
function ensureLocalNoProxy() {
  const locals = ['127.0.0.1', 'localhost', '::1'];
  for (const key of ['NO_PROXY', 'no_proxy']) {
    const existing = (process.env[key] || '')
      .split(',')
      .map((s) => s.trim())
      .filter(Boolean);
    for (const h of locals) {
      if (!existing.includes(h)) existing.push(h);
    }
    process.env[key] = existing.join(',');
  }
}

ensureLocalNoProxy();

function getAppRoot() {
  return app.isPackaged ? process.resourcesPath : path.resolve(__dirname, '..');
}

function getWorkspaceRoot() {
  return app.isPackaged ? path.dirname(process.execPath) : path.resolve(__dirname, '..');
}

function resolvePythonExecutable(appRoot) {
  const candidates = [];
  if (process.env.MAOWANG_PYTHON) candidates.push(process.env.MAOWANG_PYTHON.trim());
  candidates.push(
    path.join(appRoot, 'media-engine', 'python', 'python.exe'),
    path.join(appRoot, '.venv', 'Scripts', 'python.exe'),
    path.join(appRoot, '.venv', 'bin', 'python'),
    path.join(appRoot, 'venv', 'Scripts', 'python.exe'),
    path.join(appRoot, 'venv', 'bin', 'python')
  );
  for (const cand of candidates) {
    if (cand && fs.existsSync(cand)) return cand;
  }
  return process.platform === 'win32' ? 'python' : 'python3';
}

function isPortAvailable(port) {
  return new Promise((resolve) => {
    const srv = net.createServer();
    srv.unref();
    srv.on('error', () => resolve(false));
    srv.listen(port, '127.0.0.1', () => {
      srv.close(() => resolve(true));
    });
  });
}

async function allocatePort(preferredPort) {
  for (let p = preferredPort; p < preferredPort + 20; p++) {
    if (await isPortAvailable(p)) return p;
  }
  return new Promise((resolve, reject) => {
    const srv = net.createServer();
    srv.listen(0, '127.0.0.1', () => {
      const addr = srv.address();
      srv.close(() => resolve(addr.port));
    });
    srv.on('error', reject);
  });
}

function probeHttpJson(port, urlPath, timeoutMs = 1500) {
  return new Promise((resolve) => {
    const req = http.get(
      {
        hostname: '127.0.0.1',
        port,
        path: urlPath,
        timeout: timeoutMs,
      },
      (res) => {
        let raw = '';
        res.on('data', (chunk) => {
          raw += chunk;
        });
        res.on('end', () => {
          resolve({ ok: res.statusCode >= 200 && res.statusCode < 400, status: res.statusCode, body: raw });
        });
      }
    );
    req.on('error', () => resolve({ ok: false }));
    req.on('timeout', () => {
      req.destroy();
      resolve({ ok: false });
    });
  });
}

function killProcessTree(proc) {
  if (!proc || proc.killed || !proc.pid) return;
  try {
    if (process.platform === 'win32') {
      spawn('taskkill', ['/F', '/T', '/PID', String(proc.pid)], {
        windowsHide: true,
        stdio: 'ignore',
      });
    } else {
      proc.kill('SIGTERM');
    }
  } catch {
    // ignore cleanup error
  }
}

let mainWindow = null;
const appRoot = getAppRoot();
const workspaceRoot = getWorkspaceRoot();
const userDataDir = path.join(workspaceRoot, 'user-data');
const downloadsDir = path.join(workspaceRoot, 'downloads');
const studioDataDir = path.join(workspaceRoot, 'studio-data');
const privateDataDir = process.env.MAOWANG_PRIVATE_DIR || path.join(workspaceRoot, 'private-data');
const BROWSER_PARTITION = 'persist:maowang-browser';
const bookmarksFile = path.join(userDataDir, 'browser-bookmarks.json');

const DEFAULT_BROWSER_BOOKMARKS = [
  { name: '抖音', url: 'https://www.douyin.com/', icon: '🎵', builtin: true },
  { name: '快手', url: 'https://www.kuaishou.com/', icon: '⚡', builtin: true },
  { name: '小红书', url: 'https://www.xiaohongshu.com/', icon: '📕', builtin: true },
  { name: 'B站', url: 'https://www.bilibili.com/', icon: '📺', builtin: true },
  { name: '西瓜视频', url: 'https://www.ixigua.com/', icon: '🍉', builtin: true },
  { name: 'YouTube', url: 'https://www.youtube.com/', icon: '▶️', builtin: true },
];

// Portable isolation: keep Chromium/Electron state inside workspaceRoot (never write to C:\ AppData)
try {
  fs.mkdirSync(userDataDir, { recursive: true });
  app.setPath('userData', userDataDir);
  app.setPath('sessionData', path.join(userDataDir, 'session'));
} catch {
  // fallback to default if workspaceRoot is read-only
}

function getCleanBrowserUserAgent() {
  const raw = app.userAgentFallback || '';
  const cleaned = raw
    .replace(/\s+Electron\/[^\s]+/gi, '')
    .replace(/\s+maowang-workbench\/[^\s]+/gi, '')
    .replace(/\s+[^\s]*魔王工作台[^\s]*\/[^\s]+/gi, '')
    .replace(/\s{2,}/g, ' ')
    .trim();
  if (cleaned && /Chrome\//i.test(cleaned)) return cleaned;
  return 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36';
}

function sanitizeBookmarkList(list, isBuiltin = false) {
  if (!Array.isArray(list)) return [];
  const out = [];
  const seen = new Set();
  for (const item of list) {
    if (!item || typeof item !== 'object') continue;
    const url = String(item.url || '').trim();
    if (!/^https?:\/\//i.test(url) || seen.has(url)) continue;
    seen.add(url);
    out.push({
      name: String(item.name || url).trim().slice(0, 32) || '书签',
      url: url.slice(0, 512),
      icon: String(item.icon || '🌐').slice(0, 4),
      builtin: Boolean(isBuiltin),
    });
  }
  return out;
}

function loadBrowserBookmarks() {
  let defaults = DEFAULT_BROWSER_BOOKMARKS.slice();
  const extraFile = path.join(privateDataDir, 'bookmarks.json');
  if (fs.existsSync(extraFile)) {
    try {
      const extra = sanitizeBookmarkList(JSON.parse(fs.readFileSync(extraFile, 'utf8')), true);
      const seen = new Set(defaults.map((x) => x.url));
      for (const b of extra) {
        if (!seen.has(b.url)) {
          defaults.push(b);
          seen.add(b.url);
        }
      }
    } catch {
      // ignore invalid optional bookmark seed
    }
  }
  let custom = [];
  if (fs.existsSync(bookmarksFile)) {
    try {
      custom = sanitizeBookmarkList(JSON.parse(fs.readFileSync(bookmarksFile, 'utf8')), false);
    } catch {
      custom = [];
    }
  }
  return { defaults, custom };
}

function saveCustomBookmarks(customList) {
  const clean = sanitizeBookmarkList(customList, false);
  fs.mkdirSync(userDataDir, { recursive: true });
  fs.writeFileSync(bookmarksFile, JSON.stringify(clean, null, 2), 'utf8');
  return loadBrowserBookmarks();
}

function formatNetscapeCookies(cookies) {
  const lines = [
    '# Netscape HTTP Cookie File',
    '# Exported by Maowang Workbench Embedded Browser',
    '',
  ];
  for (const c of cookies || []) {
    const domain = String(c.domain || '').replace(/[\r\n\t]/g, '');
    const name = String(c.name || '').replace(/[\r\n\t]/g, '');
    const value = String(c.value || '').replace(/[\r\n\t]/g, '');
    if (!domain || !name) continue;
    const includeSubdomains = domain.startsWith('.') ? 'TRUE' : 'FALSE';
    const cookiePath = String(c.path || '/').replace(/[\r\n\t]/g, '') || '/';
    const secure = c.secure ? 'TRUE' : 'FALSE';
    const expiry = typeof c.expirationDate === 'number' && Number.isFinite(c.expirationDate)
      ? Math.max(0, Math.floor(c.expirationDate))
      : 0;
    lines.push(`${domain}\t${includeSubdomains}\t${cookiePath}\t${secure}\t${expiry}\t${name}\t${value}`);
  }
  return lines.join('\n') + '\n';
}

function buildCookieHeader(cookies) {
  const map = new Map();
  for (const c of cookies || []) {
    const name = String(c.name || '').trim();
    const val = String(c.value || '');
    if (!name || /[\r\n]/.test(name) || /[\r\n]/.test(val)) continue;
    map.set(name, val);
  }
  return Array.from(map.entries())
    .map(([k, v]) => `${k}=${v}`)
    .join('; ');
}

function writeFileAtomic(targetPath, content) {
  fs.mkdirSync(path.dirname(targetPath), { recursive: true });
  const tmpPath = `${targetPath}.${process.pid}.${Date.now()}.tmp`;
  fs.writeFileSync(tmpPath, content, 'utf8');
  try {
    fs.renameSync(tmpPath, targetPath);
  } catch {
    fs.copyFileSync(tmpPath, targetPath);
    try { fs.unlinkSync(tmpPath); } catch {}
  }
}

function readPrivateVersionTag() {
  const vf = path.join(workspaceRoot, 'version-private.txt');
  if (!fs.existsSync(vf)) return '';
  try {
    const raw = fs.readFileSync(vf, 'utf8').replace(/^﻿/, '');
    const m = raw.match(/private\s*=\s*(.+)/);
    return m ? m[1].trim() : '';
  } catch {
    return '';
  }
}

const services = {
  collector: {
    id: 'collector',
    name: '多平台解析与离线文案',
    preferredPort: Number(process.env.COLLECTOR_PORT || 8860),
    port: 0,
    healthPath: '/api/collector/health',
    status: 'stopped',
    error: '',
    pluginCount: 0,
    proc: null,
    logs: [],
  },
  studio: {
    id: 'studio',
    name: 'AI 创作画布',
    preferredPort: Number(process.env.STUDIO_PORT || 8765),
    port: 0,
    healthPath: '/api/studio/health',
    status: 'stopped', // starting | ready | error | stopped
    error: '',
    proc: null,
    logs: [],
  },
  media: {
    id: 'media',
    name: '视频寻源与去水印',
    preferredPort: Number(process.env.MEDIA_PORT || 8848),
    port: 0,
    healthPath: '/api/status',
    status: 'stopped',
    error: '',
    proc: null,
    logs: [],
  },
};

function pushLog(svc, line) {
  const clean = String(line || '').replace(/\r?\n$/, '');
  if (!clean) return;
  const entry = `[${new Date().toTimeString().slice(0, 8)}] [${svc.id}] ${clean}`;
  svc.logs.push(entry);
  if (svc.logs.length > 300) svc.logs.shift();
  if (mainWindow && !mainWindow.isDestroyed()) {
    mainWindow.webContents.send('backend:log', { id: svc.id, line: entry });
  }
}

function broadcastState() {
  if (!mainWindow || mainWindow.isDestroyed()) return;
  mainWindow.webContents.send('backend:state', getPublicState());
}

function getPublicState() {
  const pubServices = {};
  for (const [key, s] of Object.entries(services)) {
    pubServices[key] = {
      id: s.id,
      name: s.name,
      port: s.port,
      url: s.port ? `http://127.0.0.1:${s.port}/` : '',
      status: s.status,
      error: s.error,
      pluginCount: Number(s.pluginCount || 0),
      logs: s.logs.slice(-120),
    };
  }
  return {
    downloadsDir,
    studioDataDir,
    userDataDir,
    privateVersion: readPrivateVersionTag(),
    browserPartition: BROWSER_PARTITION,
    browserUserAgent: getCleanBrowserUserAgent(),
    services: pubServices,
  };
}

function buildBackendEnv(extraEnv) {
  const pluginCand = fs.existsSync(path.join(appRoot, 'plugins'))
    ? path.join(appRoot, 'plugins')
    : path.join(workspaceRoot, 'plugins');
  const env = {
    ...process.env,
    PYTHONIOENCODING: 'utf-8',
    PYTHONUTF8: '1',
    STUDIO_DATA_DIR: studioDataDir,
    STUDIO_MEDIA_DIR: downloadsDir,
    COLLECTOR_OUTDIR: downloadsDir,
    BILIFETCH_OUTDIR: downloadsDir,
    BILIFETCH_KD_DIR: downloadsDir,
    SOURCING_WORKFLOW_ROOT: path.join(appRoot, 'media-engine'),
    MAOWANG_PRIVATE_DIR: process.env.MAOWANG_PRIVATE_DIR || path.join(workspaceRoot, 'private-data'),
    ...(fs.existsSync(pluginCand) && !process.env.MAOWANG_PLUGIN_DIR ? { MAOWANG_PLUGIN_DIR: pluginCand } : {}),
    ...extraEnv,
  };
  const aiSite = path.join(appRoot, 'media-engine', 'ai_site');
  if (fs.existsSync(aiSite)) {
    env.PYTHONPATH = env.PYTHONPATH ? `${aiSite}${path.delimiter}${env.PYTHONPATH}` : aiSite;
  }
  const binDir = path.join(appRoot, 'media-engine', 'bin');
  if (fs.existsSync(binDir)) {
    env.PATH = `${binDir}${path.delimiter}${env.PATH || ''}`;
    const ff = path.join(binDir, process.platform === 'win32' ? 'ffmpeg.exe' : 'ffmpeg');
    const fp = path.join(binDir, process.platform === 'win32' ? 'ffprobe.exe' : 'ffprobe');
    const yt = path.join(binDir, process.platform === 'win32' ? 'yt-dlp.exe' : 'yt-dlp');
    if (fs.existsSync(ff)) { env.FFMPEG_BIN = ff; env.FFMPEG_PATH = ff; }
    if (fs.existsSync(fp)) { env.FFPROBE_BIN = fp; env.FFPROBE_PATH = fp; }
    if (fs.existsSync(yt)) { env.YTDLP_BIN = yt; env.YT_DLP_PATH = yt; }
  }
  const bundledAsr = path.join(appRoot, 'collector-engine', 'models', 'sensevoice');
  if (fs.existsSync(bundledAsr) && !env.ASR_MODEL_DIR) {
    env.ASR_MODEL_DIR = bundledAsr;
  }
  return env;
}

async function startService(id) {
  const svc = services[id];
  if (!svc) return;
  if (svc.proc) {
    killProcessTree(svc.proc);
    svc.proc = null;
  }

  fs.mkdirSync(downloadsDir, { recursive: true });
  fs.mkdirSync(studioDataDir, { recursive: true });

  svc.status = 'starting';
  svc.error = '';
  svc.port = await allocatePort(svc.preferredPort);
  broadcastState();

  const pyBin = resolvePythonExecutable(appRoot);
  let scriptPath = '';
  let cwd = appRoot;
  let svcEnv = {};
  if (id === 'collector') {
    scriptPath = path.join(appRoot, 'collector-engine', 'collector_server.py');
    cwd = path.join(appRoot, 'collector-engine');
    svcEnv = { COLLECTOR_PORT: String(svc.port) };
  } else if (id === 'studio') {
    scriptPath = path.join(appRoot, 'studio-backend', 'studio_server.py');
    cwd = path.join(appRoot, 'studio-backend');
    svcEnv = { STUDIO_PORT: String(svc.port) };
  } else {
    scriptPath = path.join(appRoot, 'media-engine', 'web', 'server.py');
    cwd = path.join(appRoot, 'media-engine', 'web');
  }

  if (!fs.existsSync(scriptPath)) {
    svc.status = 'error';
    svc.error = `找不到后端脚本: ${scriptPath}`;
    pushLog(svc, svc.error);
    broadcastState();
    return;
  }

  pushLog(svc, `启动 ${path.basename(scriptPath)} (Python=${pyBin}, Port=${svc.port})`);

  const child = spawn(pyBin, [scriptPath, '--host', '127.0.0.1', '--port', String(svc.port)], {
    cwd,
    env: buildBackendEnv(svcEnv),
    windowsHide: true,
    stdio: ['ignore', 'pipe', 'pipe'],
  });
  svc.proc = child;

  child.stdout.on('data', (d) => {
    for (const line of d.toString('utf8').split(/\r?\n/)) pushLog(svc, line);
  });
  child.stderr.on('data', (d) => {
    for (const line of d.toString('utf8').split(/\r?\n/)) pushLog(svc, line);
  });
  child.on('error', (err) => {
    svc.status = 'error';
    svc.error = `无法启动 Python (${err.message})，请确认已安装 Python 3.10+ 并执行 pip install -r requirements.txt`;
    pushLog(svc, svc.error);
    broadcastState();
  });
  child.on('exit', (code) => {
    if (svc.proc === child) svc.proc = null;
    if (svc.status !== 'stopped') {
      svc.status = 'error';
      if (!svc.error) {
        svc.error = `后端进程意外退出 (code=${code})，请点击右上角「后端日志」查看缺少的依赖或报错。`;
      }
      pushLog(svc, `进程已退出 (code=${code})`);
      broadcastState();
    }
  });

  // Poll health endpoint up to 25 seconds
  const deadline = Date.now() + 25000;
  while (Date.now() < deadline && svc.proc === child) {
    const r = await probeHttpJson(svc.port, svc.healthPath);
    if (r.ok) {
      if (id === 'collector' && r.body) {
        try {
          const parsed = JSON.parse(r.body);
          svc.pluginCount = Number(parsed.plugin_count || 0);
        } catch {
          svc.pluginCount = 0;
        }
      }
      svc.status = 'ready';
      svc.error = '';
      pushLog(svc, `服务已就绪: http://127.0.0.1:${svc.port}/`);
      broadcastState();
      return;
    }
    await new Promise((res) => setTimeout(res, 400));
  }

  if (svc.proc === child && svc.status === 'starting') {
    svc.status = 'error';
    svc.error = '后端启动超时，请查看运行日志。';
    broadcastState();
  }
}

function createWindow() {
  Menu.setApplicationMenu(null);
  mainWindow = new BrowserWindow({
    width: 1440,
    height: 900,
    minWidth: 1080,
    minHeight: 700,
    backgroundColor: '#0B1120',
    icon: path.join(__dirname, 'icon.ico'),
    title: '魔王工作台 — 开源 AI 创作与视频工作流桌面端',
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: false,
      webviewTag: true,
    },
  });

  mainWindow.loadFile(path.join(__dirname, 'shell.html'));

  mainWindow.webContents.on('will-attach-webview', (_ev, webPreferences, params) => {
    delete webPreferences.preload;
    webPreferences.nodeIntegration = false;
    webPreferences.contextIsolation = true;
    webPreferences.sandbox = true;
    if (params && params.partition && params.partition !== BROWSER_PARTITION) {
      params.partition = BROWSER_PARTITION;
    }
  });

  mainWindow.webContents.setWindowOpenHandler(({ url }) => {
    if (url.startsWith('http://127.0.0.1') || url.startsWith('http://localhost')) {
      return { action: 'allow' };
    }
    shell.openExternal(url);
    return { action: 'deny' };
  });
}

ipcMain.handle('maowang:getState', () => getPublicState());
ipcMain.handle('maowang:restartService', async (_ev, id) => {
  await startService(id);
  return getPublicState();
});
ipcMain.handle('maowang:openFolder', async (_ev, kind) => {
  const target = kind === 'data' ? studioDataDir : downloadsDir;
  fs.mkdirSync(target, { recursive: true });
  await shell.openPath(target);
  return target;
});
ipcMain.handle('maowang:openExternal', async (_ev, url) => {
  if (typeof url === 'string' && /^https?:\/\//i.test(url)) {
    await shell.openExternal(url);
  }
});
ipcMain.handle('maowang:browser:getBookmarks', () => loadBrowserBookmarks());
ipcMain.handle('maowang:browser:saveBookmarks', (_ev, customList) => saveCustomBookmarks(customList));

ipcMain.handle('maowang:browser:syncCookies', async (_ev, opts = {}) => {
  const currentUrl = typeof opts.currentUrl === 'string' ? opts.currentUrl.trim() : '';
  const syncPlugin = Boolean(opts.syncPlugin);
  const browserSes = session.fromPartition(BROWSER_PARTITION);
  const allCookies = await browserSes.cookies.get({});
  const cookieFile = path.join(studioDataDir, 'collector_cookies.txt');
  writeFileAtomic(cookieFile, formatNetscapeCookies(allCookies));

  let host = '';
  let hostCookies = [];
  let cookieHeader = '';
  if (/^https?:\/\//i.test(currentUrl)) {
    try {
      host = new URL(currentUrl).hostname;
      hostCookies = await browserSes.cookies.get({ url: currentUrl });
      cookieHeader = buildCookieHeader(hostCookies);
    } catch {
      host = '';
    }
  }

  let biliSynced = false;
  try {
    const biliCookies = await browserSes.cookies.get({ url: 'https://www.bilibili.com/' });
    if (biliCookies.some((c) => c.name === 'SESSDATA' && c.value)) {
      const biliFile = path.join(appRoot, 'media-engine', 'web', 'cookie_v.txt');
      if (fs.existsSync(path.dirname(biliFile))) {
        writeFileAtomic(biliFile, buildCookieHeader(biliCookies) + '\n');
        biliSynced = true;
      }
    }
  } catch {
    // non-fatal
  }

  let pluginConfigSynced = false;
  let pluginConfigPath = '';
  if (syncPlugin && cookieHeader) {
    try {
      fs.mkdirSync(privateDataDir, { recursive: true });
      pluginConfigPath = path.join(privateDataDir, 'config.json');
      let existing = {};
      if (fs.existsSync(pluginConfigPath)) {
        try {
          existing = JSON.parse(fs.readFileSync(pluginConfigPath, 'utf8')) || {};
        } catch {
          existing = {};
        }
      }
      existing.ua = getCleanBrowserUserAgent();
      existing.cookie = cookieHeader;
      writeFileAtomic(pluginConfigPath, JSON.stringify(existing, null, 2) + '\n');
      pluginConfigSynced = true;
    } catch {
      pluginConfigSynced = false;
    }
  }

  return {
    ok: true,
    totalCount: allCookies.length,
    host,
    hostCount: hostCookies.length,
    cookieFile,
    biliSynced,
    pluginConfigSynced,
    pluginConfigPath,
  };
});

ipcMain.handle('maowang:browser:clearCookies', async (_ev, currentUrl) => {
  const browserSes = session.fromPartition(BROWSER_PARTITION);
  if (typeof currentUrl === 'string' && /^https?:\/\//i.test(currentUrl)) {
    const origin = new URL(currentUrl).origin;
    await browserSes.clearStorageData({ origin });
    return { ok: true, scope: origin };
  }
  await browserSes.clearStorageData();
  return { ok: true, scope: 'all' };
});

app.on('web-contents-created', (_ev, contents) => {
  if (contents.getType() !== 'webview') return;
  contents.setUserAgent(getCleanBrowserUserAgent());
  contents.setWindowOpenHandler(({ url }) => {
    if (typeof url === 'string' && /^https?:\/\//i.test(url)) {
      setImmediate(() => {
        if (!contents.isDestroyed()) {
          contents.loadURL(url).catch(() => {});
        }
      });
    }
    return { action: 'deny' };
  });
});

app.whenReady().then(() => {
  try {
    session.fromPartition(BROWSER_PARTITION).setUserAgent(getCleanBrowserUserAgent());
  } catch {
    // ignore
  }
  createWindow();
  startService('collector');
  startService('studio');
  startService('media');

  app.on('activate', () => {
    if (BrowserWindow.getAllWindows().length === 0) createWindow();
  });
});

app.on('before-quit', () => {
  for (const svc of Object.values(services)) {
    svc.status = 'stopped';
    killProcessTree(svc.proc);
    svc.proc = null;
  }
});

app.on('window-all-closed', () => {
  if (process.platform !== 'darwin') app.quit();
});
