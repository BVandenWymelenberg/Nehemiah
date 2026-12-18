import crypto from 'node:crypto';
import { driveConfig, folderIdFromUrl, listDriveFiles, asExtractable, isReadable, driveErrorMessage } from './_gdrive.js';

function validToken(token) {
  const secret = process.env.NEHEMIAH_PASSWORD;
  if (!secret || !token) return false;
  const today = new Date().toISOString().split('T')[0];
  const expected = crypto.createHmac('sha256', secret).update(today).digest('hex');
  return token === expected;
}

// GET /api/drive?folder=<Drive folder link>
// Lists the files Nehemiah can read in a property's Drive folder, so the
// Property Analyzer can show what the Executive Summary will draw on.
export async function driveListHandler(req, res) {
  if (req.method !== 'GET') { res.setHeader('Allow', 'GET'); return res.status(405).json({ error: 'Method not allowed' }); }
  const token = (req.headers.authorization || '').startsWith('Bearer ')
    ? req.headers.authorization.slice(7) : req.query.token;
  if (!validToken(token)) return res.status(401).json({ error: 'Unauthorized' });

  const cfg = driveConfig();
  const base = { configured: cfg.configured, mode: cfg.mode, serviceAccountEmail: cfg.email };
  if (!cfg.configured) return res.status(200).json({ ...base, ok: false, message: driveErrorMessage(null) });

  const folderId = folderIdFromUrl(req.query.folder);
  if (!folderId) return res.status(200).json({ ...base, ok: false, message: 'That doesn\'t look like a Google Drive folder link.' });

  try {
    const files = await listDriveFiles(folderId);
    res.setHeader('Cache-Control', 'private, max-age=30');
    return res.status(200).json({
      ...base,
      ok: true,
      files: files.map((f) => ({
        name: f.path,
        mimeType: f.mimeType,
        size: f.size,
        modifiedTime: f.modifiedTime,
        url: f.webViewLink,
        readable: isReadable(asExtractable(f)),
      })),
    });
  } catch (err) {
    console.warn('drive list failed', err.message, err.detail || '');
    return res.status(200).json({ ...base, ok: false, message: driveErrorMessage(err) });
  }
}
