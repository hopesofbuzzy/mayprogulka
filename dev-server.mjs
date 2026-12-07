// Локальный dev-сервер фронта: раздаёт статику репозитория и проксирует
// /api/* на backend и /ocr/* на OCR-сервис, собирая всё на одном origin.
// Только для разработки: привязан к 127.0.0.1, ничего не кэширует.
// Запуск: node dev-server.mjs   (PORT, BACKEND_URL, OCR_URL — переменные окружения)

import { createServer, request as httpRequest } from 'node:http';
import { stat, readFile } from 'node:fs/promises';
import { extname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const HOST = '127.0.0.1';
const PORT = Number(process.env.PORT) || 3000;
const BACKEND_URL = process.env.BACKEND_URL || 'http://127.0.0.1:8000';
const OCR_URL = process.env.OCR_URL || 'http://127.0.0.1:8080';
const ROOT = fileURLToPath(new URL('.', import.meta.url));

const MIME = {
  '.html': 'text/html; charset=utf-8',
  '.js': 'text/javascript; charset=utf-8',
  '.mjs': 'text/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.json': 'application/json; charset=utf-8',
  '.png': 'image/png',
  '.jpg': 'image/jpeg',
  '.jpeg': 'image/jpeg',
  '.gif': 'image/gif',
  '.svg': 'image/svg+xml',
  '.webp': 'image/webp',
  '.ico': 'image/x-icon',
  '.woff': 'font/woff',
  '.woff2': 'font/woff2',
  '.ttf': 'font/ttf',
  '.otf': 'font/otf',
  '.txt': 'text/plain; charset=utf-8',
};

function sendJson(res, status, detail) {
  if (res.headersSent) {
    res.destroy();
    return;
  }
  res.writeHead(status, { 'Content-Type': 'application/json; charset=utf-8', 'Cache-Control': 'no-store' });
  res.end(JSON.stringify({ detail }));
}

function log(req, target) {
  console.log(new Date().toISOString().slice(11, 19), req.method, req.url, '→', target);
}

function proxy(req, res, base) {
  const headers = { ...req.headers };
  delete headers.host;
  delete headers.connection;
  delete headers['accept-encoding'];
  const upstream = httpRequest(base + req.url, { method: req.method, headers }, upstreamRes => {
    const outHeaders = {};
    if (upstreamRes.headers['content-type']) outHeaders['Content-Type'] = upstreamRes.headers['content-type'];
    outHeaders['Cache-Control'] = 'no-store';
    res.writeHead(upstreamRes.statusCode || 502, outHeaders);
    upstreamRes.pipe(res);
  });
  upstream.on('error', () => sendJson(res, 502, 'Сервис недоступен: проверьте, что backend и OCR запущены.'));
  req.pipe(upstream);
}

async function serveStatic(req, res) {
  let pathname;
  try {
    pathname = decodeURIComponent(new URL(req.url, 'http://localhost').pathname);
  } catch {
    return sendJson(res, 400, 'Некорректный путь.');
  }
  if (pathname.endsWith('/')) pathname += 'index.html';
  if (/(^|\/)\./.test(pathname)) return sendJson(res, 404, 'Не найдено.');
  const filePath = resolve(ROOT, '.' + pathname);
  if (!filePath.startsWith(ROOT)) return sendJson(res, 403, 'Доступ запрещён.');
  let target = filePath;
  try {
    const info = await stat(target);
    if (info.isDirectory()) target = join(target, 'index.html');
  } catch {
    return sendJson(res, 404, 'Не найдено: ' + pathname);
  }
  try {
    const data = await readFile(target);
    res.writeHead(200, {
      'Content-Type': MIME[extname(target).toLowerCase()] || 'application/octet-stream',
      'Cache-Control': 'no-store',
    });
    res.end(data);
  } catch {
    sendJson(res, 404, 'Не найдено: ' + pathname);
  }
}

createServer((req, res) => {
  const path = req.url.split('?')[0];
  if (path === '/api' || path.startsWith('/api/')) {
    log(req, 'backend');
    return proxy(req, res, BACKEND_URL);
  }
  if (path === '/ocr' || path.startsWith('/ocr/')) {
    log(req, 'ocr');
    return proxy(req, res, OCR_URL);
  }
  log(req, 'static');
  serveStatic(req, res).catch(error => sendJson(res, 500, 'Ошибка раздачи статики: ' + error.message));
}).listen(PORT, HOST, () => {
  console.log(`Фронт: http://${HOST}:${PORT}/  (API → ${BACKEND_URL}, OCR → ${OCR_URL})`);
});
