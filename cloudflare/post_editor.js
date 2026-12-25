export const MAX_TRACKED_PER_CHANNEL = 5000;
export const MAX_RANGE_SPAN = 2000;

const PRIVATE_LINK_RE = /https?:\/\/(?:t\.me|telegram\.me)\/c\/(\d+)\/(\d+)(?:-(\d+))?(?:[^\s]*)?/gi;
const PUBLIC_LINK_RE = /https?:\/\/(?:t\.me|telegram\.me)\/([A-Za-z0-9_]{3,})\/(\d+)(?:-(\d+))?(?:[^\s]*)?/gi;
const URL_RE = /https?:\/\/[^\s<>"']+/gi;

export function escapeHtml(str) {
  return String(str ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

export function decodeHtmlEntities(str) {
  if (!str) return '';
  const named = {
    amp: '&',
    lt: '<',
    gt: '>',
    quot: '"',
    apos: "'",
    nbsp: '\u00a0',
    '#39': "'",
    '#x27': "'"
  };
  return String(str).replace(/&(#x?[0-9a-fA-F]+|[a-zA-Z]+);/g, (full, ent) => {
    const low = ent.toLowerCase();
    if (Object.prototype.hasOwnProperty.call(named, low)) {
      return named[low];
    }
    if (low.startsWith('#x')) {
      const cp = parseInt(low.slice(2), 16);
      return Number.isFinite(cp) ? String.fromCodePoint(cp) : full;
    }
    if (low.startsWith('#')) {
      const cp = parseInt(low.slice(1), 10);
      return Number.isFinite(cp) ? String.fromCodePoint(cp) : full;
    }
    return full;
  });
}

export function parseTelegramPostLinks(rawText) {
  if (!rawText) return [];
  const matches = [];

  const expandRange = (startId, endId) => {
    if (!endId) return [startId];
    const hiRaw = parseInt(endId, 10);
    let lo = Math.min(startId, hiRaw);
    const hi = Math.max(startId, hiRaw);
    if (hi - lo + 1 > MAX_RANGE_SPAN) {
      lo = hi - MAX_RANGE_SPAN + 1;
    }
    const out = [];
    for (let id = hi; id >= lo; id--) out.push(id);
    return out;
  };

  PRIVATE_LINK_RE.lastIndex = 0;
  let m;
  while ((m = PRIVATE_LINK_RE.exec(rawText)) !== null) {
    const chatNum = m[1];
    const startId = parseInt(m[2], 10);
    const endId = m[3];
    for (const msgId of expandRange(startId, endId)) {
      matches.push({
        pos: m.index,
        item: {
          chat_id: `-100${chatNum}`,
          message_id: msgId,
          url: endId ? `https://t.me/c/${chatNum}/${msgId}` : m[0].replace(/[.,);]+$/, ''),
          label: `-100${chatNum}/${msgId}`
        }
      });
    }
  }

  PUBLIC_LINK_RE.lastIndex = 0;
  while ((m = PUBLIC_LINK_RE.exec(rawText)) !== null) {
    const username = m[1];
    if (username.toLowerCase() === 'c' || username.toLowerCase() === 's') continue;
    const startId = parseInt(m[2], 10);
    const endId = m[3];
    for (const msgId of expandRange(startId, endId)) {
      matches.push({
        pos: m.index,
        item: {
          chat_id: `@${username}`,
          message_id: msgId,
          url: endId ? `https://t.me/${username}/${msgId}` : m[0].replace(/[.,);]+$/, ''),
          label: `@${username}/${msgId}`
        }
      });
    }
  }

  matches.sort((a, b) => a.pos - b.pos);
  const seen = new Set();
  const results = [];
  for (const { item } of matches) {
    const key = `${String(item.chat_id).toLowerCase()}:${item.message_id}`;
    if (!seen.has(key)) {
      seen.add(key);
      results.push(item);
    }
  }
  return results;
}

export function extractUrlsFromSnapshot(text, entities = [], replyMarkup = null) {
  const urls = [];
  const seen = new Set();

  URL_RE.lastIndex = 0;
  let m;
  while ((m = URL_RE.exec(text || '')) !== null) {
    const u = m[0].replace(/[.,);]+$/, '');
    if (!seen.has(u)) {
      seen.add(u);
      urls.push(u);
    }
  }

  for (const ent of entities || []) {
    if (ent && ent.url && !seen.has(ent.url)) {
      seen.add(ent.url);
      urls.push(ent.url);
    }
  }

  if (replyMarkup && Array.isArray(replyMarkup.inline_keyboard)) {
    for (const row of replyMarkup.inline_keyboard) {
      for (const btn of row) {
        if (btn && btn.url && !seen.has(btn.url)) {
          seen.add(btn.url);
          urls.push(btn.url);
        }
      }
    }
  }

  return urls;
}

export function replaceReplyMarkupUrls(replyMarkup, oldStr, newStr) {
  if (!replyMarkup || !Array.isArray(replyMarkup.inline_keyboard) || !oldStr) {
    return { replyMarkup, changed: false };
  }
  let changed = false;
  const newRows = replyMarkup.inline_keyboard.map((row) =>
    row.map((btn) => {
      if (btn && btn.url && btn.url.includes(oldStr)) {
        changed = true;
        return { text: btn.text, url: btn.url.split(oldStr).join(newStr) };
      }
      return btn;
    })
  );
  if (!changed) return { replyMarkup, changed: false };
  return { replyMarkup: { inline_keyboard: newRows }, changed: true };
}

export function replaceWithEntities(text, entities, oldStr, newStr) {
  if (!oldStr) {
    return { text, entities: entities || null, changed: false };
  }

  let entList = (entities || []).map((e) => ({ ...e }));
  let changed = false;

  for (const d of entList) {
    if (d.type === 'text_link' && d.url && d.url.includes(oldStr)) {
      d.url = d.url.split(oldStr).join(newStr);
      changed = true;
    }
  }

  // JS string length & indexOf operate directly in UTF-16 code units, matching Telegram entity offsets.
  let current = text || '';
  let searchPos = 0;
  const oldU16 = oldStr.length;
  const newU16 = newStr.length;
  const delta = newU16 - oldU16;

  while (true) {
    const idx = current.indexOf(oldStr, searchPos);
    if (idx === -1) break;

    changed = true;
    const startU16 = idx;
    const endU16 = startU16 + oldU16;

    current = current.slice(0, idx) + newStr + current.slice(idx + oldU16);
    searchPos = idx + newU16;

    const updated = [];
    for (const d of entList) {
      const off = d.offset;
      const length = d.length;
      const entEnd = off + length;

      if (off >= endU16) {
        d.offset = off + delta;
        updated.push(d);
      } else if (off <= startU16 && entEnd >= endU16) {
        const newLen = length + delta;
        if (newLen > 0) {
          d.length = newLen;
          updated.push(d);
        }
      } else if (entEnd <= startU16) {
        updated.push(d);
      }
    }
    entList = updated;
  }

  return {
    text: current,
    entities: entList.length ? entList : null,
    changed
  };
}

export function parsePublicArchivePage(htmlText, username, oldLink) {
  const uname = String(username || '').replace(/^@/, '');
  const escapedUname = uname.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const postRe = new RegExp(`data-post="${escapedUname}/(\\d+)"`, 'i');
  const authorRe = /<div class="tgme_widget_message_author[^"]*"[\s\S]*?<\/div>/;

  const chunks = String(htmlText || '').split(/(?=<div class="tgme_widget_message_wrap\b)/);
  const pageIds = [];
  const matchedIds = [];

  for (const chunk of chunks) {
    const m = postRe.exec(chunk);
    if (!m) continue;
    const mid = parseInt(m[1], 10);
    pageIds.push(mid);
    const body = chunk.replace(authorRe, '');
    if (oldLink && decodeHtmlEntities(body).includes(oldLink)) {
      matchedIds.push(mid);
    }
  }
  return { pageIds, matchedIds };
}

export function formatPostLink(chatId, username, messageId) {
  if (username) return `https://t.me/${username}/${messageId}`;
  const cid = String(chatId);
  if (cid.startsWith('-100')) return `https://t.me/c/${cid.slice(4)}/${messageId}`;
  return `${cid}/${messageId}`;
}

export function countSavedConfigMatches(config, oldStr, targetChannelIds = null) {
  if (!oldStr) return 0;
  const hasStr = (p) =>
    p && ((typeof p.text === 'string' && p.text.includes(oldStr)) || (typeof p.caption === 'string' && p.caption.includes(oldStr)));

  const scope = targetChannelIds && targetChannelIds.length
    ? new Set(targetChannelIds.map((c) => String(c).trim().toLowerCase()))
    : null;

  let cnt = 0;
  if (!scope) {
    if (hasStr(config.pre_post)) cnt++;
    if (hasStr(config.post_post)) cnt++;
    for (const ap of config.auto_posts || []) {
      if (hasStr(ap)) cnt++;
    }
    for (const ch of config.channels || []) {
      if (hasStr(ch.pre_post)) cnt++;
      if (hasStr(ch.post_post)) cnt++;
    }
    return cnt;
  }

  for (const ch of config.channels || []) {
    const cid = String(ch.channel_id || '').trim().toLowerCase();
    if (!scope.has(cid)) continue;
    const effPre = ch.pre_post || config.pre_post;
    const effEnd = ch.post_post || config.post_post;
    if (hasStr(effPre)) cnt++;
    if (hasStr(effEnd)) cnt++;
  }
  for (const ap of config.auto_posts || []) {
    const apCh = (ap.channels || []).map((c) => String(c).trim().toLowerCase()).filter(Boolean);
    if (apCh.length && apCh.every((c) => scope.has(c)) && hasStr(ap)) {
      cnt++;
    }
  }
  return cnt;
}

export function replaceInSavedConfigPosts(config, oldStr, newStr, targetChannelIds = null) {
  if (!oldStr) return 0;
  let updatedCount = 0;

  const cloneObj = (obj) => (obj && typeof obj === 'object' ? JSON.parse(JSON.stringify(obj)) : null);
  const replaceObj = (obj) => {
    if (!obj || typeof obj !== 'object') return false;
    let changed = false;
    for (const field of ['text', 'caption']) {
      if (typeof obj[field] === 'string' && obj[field].includes(oldStr)) {
        obj[field] = obj[field].split(oldStr).join(newStr);
        changed = true;
      }
    }
    return changed;
  };

  const scope = targetChannelIds && targetChannelIds.length
    ? new Set(targetChannelIds.map((c) => String(c).trim().toLowerCase()))
    : null;

  if (!scope) {
    if (replaceObj(config.pre_post)) updatedCount++;
    if (replaceObj(config.post_post)) updatedCount++;
    for (const ap of config.auto_posts || []) {
      if (replaceObj(ap)) updatedCount++;
    }
    for (const ch of config.channels || []) {
      if (replaceObj(ch.pre_post)) updatedCount++;
      if (replaceObj(ch.post_post)) updatedCount++;
    }
    return updatedCount;
  }

  // Channel-scoped replacement: never mutate global posts or other channels' configs!
  for (const ch of config.channels || []) {
    const cid = String(ch.channel_id || '').trim().toLowerCase();
    if (!scope.has(cid)) continue;

    if (ch.pre_post) {
      if (replaceObj(ch.pre_post)) updatedCount++;
    } else if (config.pre_post) {
      const cloned = cloneObj(config.pre_post);
      if (replaceObj(cloned)) {
        ch.pre_post = cloned;
        updatedCount++;
      }
    }

    if (ch.post_post) {
      if (replaceObj(ch.post_post)) updatedCount++;
    } else if (config.post_post) {
      const cloned = cloneObj(config.post_post);
      if (replaceObj(cloned)) {
        ch.post_post = cloned;
        updatedCount++;
      }
    }
  }

  for (const ap of config.auto_posts || []) {
    const apCh = (ap.channels || []).map((c) => String(c).trim().toLowerCase()).filter(Boolean);
    if (apCh.length && apCh.every((c) => scope.has(c))) {
      if (replaceObj(ap)) updatedCount++;
    }
  }
  return updatedCount;
}
