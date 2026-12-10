'use strict';
/**
 * 协作台 — the desktop window for the agent-mailbox canvas.
 *
 * It is a thin shell: the canvas page is served by server.py, this just gives it a real window
 * (traffic lights over the sidebar, dock icon, remembers its size) and a friendly page when the
 * mailbox is not running yet.
 *
 * Where the mailbox is:  --url=…  >  COLLAB_URL  >  desktop/config.json {"url": …}
 * Extra flags (for making demo videos): --record=<dir> [--fps=12] saves the window as numbered PNG frames.
 */
const path = require('node:path');
const fs = require('node:fs');
const { app, BrowserWindow, shell, nativeImage, Menu } = require('electron');

const arg = name => { const a = process.argv.find(x => x.startsWith(`--${name}=`)); return a ? a.slice(name.length + 3) : ''; };
const readJson = f => { try { return JSON.parse(fs.readFileSync(f, 'utf8')); } catch { return {}; } };
const cfgFile = path.join(__dirname, 'config.json');
const stateFile = () => path.join(app.getPath('userData'), 'window.json');
const CFG = readJson(cfgFile);
const URL_ = arg('url') || process.env.COLLAB_URL || CFG.url || '';
let started = false;      // config.json may name a script that brings the mailbox up: {"start": "/path/to/start.sh"}
const ICON = path.join(__dirname, '..', 'assets', 'icon.png');

app.setName('协作台');
let win;

function offline(reason) {
  const html = `<!doctype html><meta charset="utf-8"><title>协作台</title><style>
  html,body{height:100%;margin:0;background:#0c0d10;color:#e8eaf0;font:15px/1.7 -apple-system,"PingFang SC",sans-serif;-webkit-app-region:drag}
  body{display:grid;place-items:center}div{max-width:460px;text-align:center}h1{font-size:20px;font-weight:650;margin:0 0 8px}
  p{color:#9aa1ae;margin:0 0 18px}code{background:#1a1c21;padding:2px 7px;border-radius:6px;font-size:13px;color:#cfd6e4}
  button{-webkit-app-region:no-drag;height:36px;padding:0 18px;border-radius:10px;border:0;background:#e8eaf0;color:#0c0d10;font:inherit;font-weight:600;cursor:pointer}</style>
  <div><h1>${URL_ ? '信箱还没开' : '还没告诉我信箱在哪'}</h1>
  <p>${URL_ ? `连不上 <code>${URL_.replace(/[<>&]/g, '')}</code>。<br>先把 server.py 跑起来，再点下面重试。` : '在 desktop/config.json 里写上 <code>{"url": "http://127.0.0.1:8805/你的口令/canvas"}</code>，再重开一次。'}</p>
  ${URL_ ? '<button onclick="location.href=\'retry://now\'">重试</button>' : ''}<p style="margin-top:18px;font-size:12px">${String(reason || '').replace(/[<>&]/g, '')}</p></div>`;
  win.loadURL('data:text/html;charset=utf-8,' + encodeURIComponent(html));
}

function open() {
  const st = readJson(stateFile());
  win = new BrowserWindow({
    width: st.width || 1440, height: st.height || 900, x: st.x, y: st.y, minWidth: 980, minHeight: 620,
    title: '协作台', backgroundColor: '#0c0d10', show: false,
    titleBarStyle: 'hiddenInset', trafficLightPosition: { x: 18, y: 20 },
    icon: fs.existsSync(ICON) ? ICON : undefined,
    webPreferences: { contextIsolation: true, nodeIntegration: false, sandbox: true, backgroundThrottling: false, plugins: true },   // plugins: the built-in PDF viewer, for files opened inside the app
  });
  win.once('ready-to-show', () => win.show());
  win.on('close', () => { try { fs.writeFileSync(stateFile(), JSON.stringify(win.getBounds())); } catch {} });
  win.webContents.on('did-fail-load', (e, code, desc, url, main) => {
    if (!main || String(url).startsWith('data:')) return;
    if (CFG.start && !started && fs.existsSync(CFG.start)) {       // first failure: start the mailbox ourselves, then try again
      started = true;
      require('node:child_process').spawn('/bin/bash', [CFG.start], { detached: true, stdio: 'ignore' }).unref();
      setTimeout(() => { if (!win.isDestroyed()) win.loadURL(URL_); }, 5000);
      return;
    }
    offline(desc);
  });
  win.webContents.on('will-navigate', (e, url) => {
    if (url.startsWith('retry:')) { e.preventDefault(); win.loadURL(URL_); }
    else if (URL_ && !url.startsWith(new URL(URL_).origin) && !url.startsWith('data:')) { e.preventDefault(); shell.openExternal(url); }
  });
  win.webContents.setWindowOpenHandler(({ url }) => { shell.openExternal(url); return { action: 'deny' }; });
  if (URL_) win.loadURL(URL_); else offline();

  const dir = arg('record');
  if (dir) {
    fs.mkdirSync(dir, { recursive: true });
    const gap = 1000 / (Number(arg('fps')) || 12); let n = 0, busy = false;
    const t = setInterval(async () => {
      if (busy || win.isDestroyed()) return; busy = true;
      try { const img = await win.webContents.capturePage(); const name = `f${String(n++).padStart(5, '0')}.jpg`; fs.writeFileSync(path.join(dir, name), img.toJPEG(90)); fs.appendFileSync(path.join(dir, 'frames.csv'), `${name},${Date.now()}\n`); } catch {}
      busy = false;
    }, gap);
    win.on('closed', () => clearInterval(t));
  }
  const script = arg('script');           // a JS file run inside the page once it has loaded (demo videos)
  if (script) win.webContents.once('did-finish-load', () => win.webContents.executeJavaScript(fs.readFileSync(script, 'utf8')).then(() => app.quit(), () => app.quit()));
}

app.whenReady().then(() => {
  if (process.platform === 'darwin' && fs.existsSync(ICON)) app.dock.setIcon(nativeImage.createFromPath(ICON));
  Menu.setApplicationMenu(Menu.buildFromTemplate([
    { label: '协作台', submenu: [{ role: 'about', label: '关于协作台' }, { type: 'separator' }, { role: 'hide', label: '隐藏' }, { role: 'quit', label: '退出' }] },
    { label: '编辑', submenu: [{ role: 'undo' }, { role: 'redo' }, { type: 'separator' }, { role: 'cut' }, { role: 'copy' }, { role: 'paste' }, { role: 'selectAll' }] },
    { label: '显示', submenu: [{ role: 'reload', label: '重新载入' }, { role: 'togglefullscreen', label: '全屏' }, { role: 'toggleDevTools', label: '开发者工具' }] },
    { label: '窗口', submenu: [{ role: 'minimize' }, { role: 'zoom' }, { role: 'close' }] },
  ]));
  open();
  app.on('activate', () => { if (BrowserWindow.getAllWindows().length === 0) open(); });
});
app.on('window-all-closed', () => app.quit());
