// Google Drive reader shared by /api/drive and /api/exec-summary.
// (Files starting with "_" in /api are helpers, not routes.)
//
// Auth, in order of preference:
//   GOOGLE_SERVICE_ACCOUNT_JSON — the service-account key JSON (raw or base64).
//     Share each property folder (or one parent folder) with the service
//     account's client_email as a Viewer. Works for private folders.
//   GOOGLE_API_KEY — only reads folders shared as "Anyone with the link".
import crypto from 'node:crypto';

const DRIVE = 'https://www.googleapis.com/drive/v3';
const FOLDER_MIME = 'application/vnd.google-apps.folder';
const MAX_FILES = 60;               // per property folder (incl. subfolders)
const MAX_DEPTH = 2;                // how deep to walk subfolders
export const MAX_DRIVE_BYTES = 25 * 1024 * 1024; // skip anything bigger

// Google-native files have no bytes of their own; export them to a readable type.
const EXPORTS = {
  'application/vnd.google-apps.document': { mime: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document', ext: '.docx' },
  'application/vnd.google-apps.spreadsheet': { mime: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', ext: '.xlsx' },
  'application/vnd.google-apps.presentation': { mime: 'text/plain', ext: '.txt' },
};

function serviceAccount() {
  const raw = (process.env.GOOGLE_SERVICE_ACCOUNT_JSON || '').trim();
  if (!raw) return null;
  try {
    const json = raw.startsWith('{') ? raw : Buffer.from(raw, 'base64').toString('utf8');
    const sa = JSON.parse(json);
    if (!sa.client_email || !sa.private_key) return null;
    sa.private_key = sa.private_key.replace(/\\n/g, '\n');
    return sa;
  } catch (e) {
    console.warn('GOOGLE_SERVICE_ACCOUNT_JSON is not valid JSON:', e.message);
    return null;
  }
}

export function driveConfig() {
  const sa = serviceAccount();
  if (sa) return { configured: true, mode: 'service_account', email: sa.client_email };
  if (process.env.GOOGLE_API_KEY) return { configured: true, mode: 'api_key', email: null };
  return { configured: false, mode: null, email: null };
}

let cachedToken = null; // { token, exp }
async function accessToken() {
  const sa = serviceAccount();
  if (!sa) return null;
  const now = Math.floor(Date.now() / 1000);
  if (cachedToken && cachedToken.exp - 60 > now) return cachedToken.token;
  const b64 = (o) => Buffer.from(JSON.stringify(o)).toString('base64url');
  const unsigned = b64({ alg: 'RS256', typ: 'JWT' }) + '.' + b64({
    iss: sa.client_email,
    scope: 'https://www.googleapis.com/auth/drive.readonly',
    aud: 'https://oauth2.googleapis.com/token',
    iat: now,
    exp: now + 3600,
  });
  const sig = crypto.createSign('RSA-SHA256').update(unsigned).sign(sa.private_key).toString('base64url');
  const r = await fetch('https://oauth2.googleapis.com/token', {
    method: 'POST',
    headers: { 'content-type': 'application/x-www-form-urlencoded' },
    body: new URLSearchParams({ grant_type: 'urn:ietf:params:oauth:grant-type:jwt-bearer', assertion: unsigned + '.' + sig }),
  });
  const j = await r.json().catch(() => ({}));
  if (!r.ok || !j.access_token) throw new Error('Google auth failed: ' + (j.error_description || j.error || r.status));
  cachedToken = { token: j.access_token, exp: now + (j.expires_in || 3600) };
  return cachedToken.token;
}

async function driveFetch(path, params = {}) {
  const url = new URL(DRIVE + path);
  for (const [k, v] of Object.entries(params)) url.searchParams.set(k, v);
  const headers = {};
  const tok = await accessToken();
  if (tok) headers.authorization = 'Bearer ' + tok;
  else if (process.env.GOOGLE_API_KEY) url.searchParams.set('key', process.env.GOOGLE_API_KEY);
  else throw new Error('Google Drive is not configured');
  return fetch(url, { headers });
}

// Pull the folder id out of any Drive folder link (or accept a bare id).
export function folderIdFromUrl(url) {
  const s = String(url || '').trim();
  const m = s.match(/\/folders\/([A-Za-z0-9_-]{10,})/) || s.match(/[?&]id=([A-Za-z0-9_-]{10,})/);
  if (m) return m[1];
  return /^[A-Za-z0-9_-]{20,}$/.test(s) ? s : '';
}

async function listChildren(folderId) {
  const out = [];
  let pageToken = '';
  do {
    const params = {
      q: `'${folderId}' in parents and trashed = false`,
      fields: 'nextPageToken, files(id, name, mimeType, size, modifiedTime, webViewLink)',
      pageSize: '200',
      supportsAllDrives: 'true',
      includeItemsFromAllDrives: 'true',
      orderBy: 'folder,name',
    };
    if (pageToken) params.pageToken = pageToken;
    const r = await driveFetch('/files', params);
    if (!r.ok) {
      const t = await r.text().catch(() => '');
      const err = new Error(r.status === 404 ? 'not_found' : r.status === 403 ? 'forbidden' : 'drive_error ' + r.status);
      err.status = r.status; err.detail = t.slice(0, 300);
      throw err;
    }
    const j = await r.json();
    out.push(...(j.files || []));
    pageToken = j.nextPageToken || '';
  } while (pageToken && out.length < MAX_FILES * 2);
  return out;
}

// Every file in the folder (walking subfolders), as { id, name, path, mimeType, size, webViewLink }.
export async function listDriveFiles(folderId) {
  const files = [];
  const walk = async (id, prefix, depth) => {
    const kids = await listChildren(id);
    for (const k of kids) {
      if (files.length >= MAX_FILES) return;
      if (k.mimeType === FOLDER_MIME) {
        if (depth < MAX_DEPTH) await walk(k.id, prefix + k.name + '/', depth + 1);
      } else {
        files.push({ ...k, path: prefix + k.name, size: k.size ? Number(k.size) : null });
      }
    }
  };
  await walk(folderId, '', 0);
  return files;
}

// Shape a Drive file like an uploaded file so the existing text extractors work on it.
export function asExtractable(f) {
  const ex = EXPORTS[f.mimeType];
  return {
    name: ex && !f.name.toLowerCase().endsWith(ex.ext) ? f.name + ex.ext : f.name,
    displayName: f.path || f.name,
    contentType: ex ? ex.mime : f.mimeType,
    driveId: f.id,
    driveMime: f.mimeType,
    size: f.size,
    source: 'drive',
  };
}

// True when the file is a type we can pull text from (skip photos, video, etc.).
export function isReadable(f) {
  const ct = (f.contentType || '').toLowerCase();
  const name = (f.name || '').toLowerCase();
  if (f.size && f.size > MAX_DRIVE_BYTES) return false;
  return ct === 'application/pdf' || /wordprocessing|msword|sheet|excel|csv/.test(ct) || ct.startsWith('text/') ||
    /\.(pdf|docx|xlsx?|csv|txt|md)$/.test(name);
}

export async function downloadDriveFile(f) {
  const ex = EXPORTS[f.driveMime];
  const r = ex
    ? await driveFetch(`/files/${f.driveId}/export`, { mimeType: ex.mime })
    : await driveFetch(`/files/${f.driveId}`, { alt: 'media', supportsAllDrives: 'true' });
  if (!r.ok) return null;
  const buf = Buffer.from(await r.arrayBuffer());
  return buf.length > MAX_DRIVE_BYTES ? null : buf;
}

// Human-readable reason for a failed folder read.
export function driveErrorMessage(err) {
  const cfg = driveConfig();
  if (!cfg.configured) return 'Google Drive reading is not set up on the server yet.';
  if (err && (err.message === 'not_found' || err.message === 'forbidden')) {
    return cfg.mode === 'service_account'
      ? `Nehemiah can't open this folder. Share it (Viewer) with ${cfg.email}.`
      : 'Nehemiah can\'t open this folder. Set its sharing to "Anyone with the link can view".';
  }
  return 'Could not read the Google Drive folder' + (err && err.message ? ` (${err.message})` : '') + '.';
}
