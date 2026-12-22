import { extractUrlsFromSnapshot } from './post_editor.js';

export const DEFAULT_WIN_STICKER = 'CAACAgIAAxUAAWsCbGral9rywpD9GM1ir-76tYZEAAIbAAPANk8Tfb2Kg8tETWo9BA';
export const DEFAULT_LOSS_STICKER = 'CAACAgIAAxUAAWsCbGo0r89aZy9vpey3_xIr1IqaAAIOAAPANk8TI1cURIdu1mU9BA';

export async function tgCall(token, method, payload = {}) {
  try {
    const resp = await fetch(`https://api.telegram.org/bot${token}/${method}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload)
    });
    const data = await resp.json().catch(() => null);
    if (!data) {
      return { ok: false, errorCode: resp.status, description: `HTTP ${resp.status}` };
    }
    if (!data.ok) {
      const retryAfter = data.parameters && data.parameters.retry_after ? Number(data.parameters.retry_after) : null;
      return {
        ok: false,
        errorCode: data.error_code || resp.status,
        retryAfter,
        description: data.description || `Telegram error ${data.error_code || resp.status}`
      };
    }
    return { ok: true, result: data.result };
  } catch (err) {
    return { ok: false, errorCode: 0, description: String(err && err.message ? err.message : err) };
  }
}

export async function sendWithMarkdownFallback(token, method, payload) {
  const withMd = { ...payload, parse_mode: 'Markdown' };
  const res = await tgCall(token, method, withMd);
  if (res.ok) return res;
  const errL = (res.description || '').toLowerCase();
  if (res.errorCode === 400 && (errL.includes('parse') || errL.includes('entit'))) {
    return await tgCall(token, method, payload);
  }
  return res;
}

export async function sendCustomPost(token, chatId, postData, onTrack = null) {
  if (!postData) return null;
  const postType = postData.type || 'text';
  const caption = postData.caption || '';
  const fileId = postData.file_id;

  let res = null;
  if (postType === 'photo' && fileId) {
    res = await sendWithMarkdownFallback(token, 'sendPhoto', { chat_id: chatId, photo: fileId, caption });
  } else if (postType === 'video' && fileId) {
    res = await sendWithMarkdownFallback(token, 'sendVideo', { chat_id: chatId, video: fileId, caption });
  } else if (postType === 'animation' && fileId) {
    res = await sendWithMarkdownFallback(token, 'sendAnimation', { chat_id: chatId, animation: fileId, caption });
  } else if (postType === 'document' && fileId) {
    res = await sendWithMarkdownFallback(token, 'sendDocument', { chat_id: chatId, document: fileId, caption });
  } else if (postType === 'sticker' && fileId) {
    res = await tgCall(token, 'sendSticker', { chat_id: chatId, sticker: fileId });
  } else {
    const text = postData.text || '';
    if (text) {
      res = await sendWithMarkdownFallback(token, 'sendMessage', { chat_id: chatId, text });
    }
  }

  if (res && res.ok && res.result) {
    const msg = res.result;
    if (onTrack && (String(chatId).startsWith('-100') || String(chatId).startsWith('@'))) {
      const msgTxt = msg.caption || msg.text || '';
      const msgEnts = msg.caption_entities || msg.entities || [];
      const urls = extractUrlsFromSnapshot(msgTxt, msgEnts, msg.reply_markup || null);
      onTrack(chatId, msg.message_id, urls);
    }
    return msg;
  }
  return null;
}

export async function sendResultSticker(token, chatId, isWin, roundNum, stickersCfg) {
  let stickerId = stickersCfg && typeof stickersCfg === 'object'
    ? (isWin ? stickersCfg.win_sticker_id : stickersCfg.loss_sticker_id)
    : null;
  const fallbackStk = isWin ? DEFAULT_WIN_STICKER : DEFAULT_LOSS_STICKER;
  if (!stickerId) stickerId = fallbackStk;

  let res = await tgCall(token, 'sendSticker', { chat_id: chatId, sticker: stickerId });
  if (!res.ok && stickerId !== fallbackStk) {
    res = await tgCall(token, 'sendSticker', { chat_id: chatId, sticker: fallbackStk });
  }
  if (!res.ok) {
    const text = isWin
      ? `✅✅ **WINNER WINNER** 🎯\n🎯 Round ${roundNum} PASSED! 💚🤑`
      : `❌ **LOSS** (Round ${roundNum})\n👉 Recover in next round with 3X Fund! ❤️`;
    res = await sendWithMarkdownFallback(token, 'sendMessage', { chat_id: chatId, text });
  }
  return res;
}

export async function fetchPostSnapshot(token, adminChatId, chatId, messageId) {
  const res = await tgCall(token, 'forwardMessage', {
    chat_id: adminChatId,
    from_chat_id: chatId,
    message_id: messageId,
    disable_notification: true
  });

  if (!res.ok) {
    return {
      ok: false,
      retryAfter: res.retryAfter || null,
      error: res.description || 'Forward failed'
    };
  }

  const fwd = res.result;
  try {
    const isMedia = Boolean(fwd.photo || fwd.video || fwd.document || fwd.animation || fwd.audio || fwd.voice);
    const text = (isMedia ? fwd.caption : fwd.text) || '';
    const entities = (isMedia ? fwd.caption_entities : fwd.entities) || [];
    const replyMarkup = fwd.reply_markup || null;
    const urls = extractUrlsFromSnapshot(text, entities, replyMarkup);
    return {
      ok: true,
      is_media: isMedia,
      text,
      entities,
      reply_markup: replyMarkup,
      urls
    };
  } finally {
    await tgCall(token, 'deleteMessage', {
      chat_id: adminChatId,
      message_id: fwd.message_id
    }).catch(() => null);
  }
}

export async function applyPostEdit(token, chatId, messageId, newText, opts = {}) {
  const {
    isMedia = null,
    entities = null,
    parseMode = null,
    replyMarkup = null,
    markupOnly = false
  } = opts;

  const tryEditText = async () => {
    const payload = { chat_id: chatId, message_id: messageId, text: newText };
    if (entities && entities.length) payload.entities = entities;
    else if (parseMode) payload.parse_mode = parseMode;
    if (replyMarkup) payload.reply_markup = replyMarkup;

    let r = await tgCall(token, 'editMessageText', payload);
    if (!r.ok && r.errorCode === 400) {
      const descL = (r.description || '').toLowerCase();
      if (descL.includes('not modified')) return { ok: true, note: 'unchanged' };
      if ((entities || parseMode) && (descL.includes('parse') || descL.includes('entit'))) {
        const fb = { chat_id: chatId, message_id: messageId, text: newText };
        if (replyMarkup) fb.reply_markup = replyMarkup;
        r = await tgCall(token, 'editMessageText', fb);
      }
    }
    if (r.ok) return { ok: true, note: 'updated' };
    return { ok: false, retryAfter: r.retryAfter || null, error: r.description };
  };

  const tryEditCaption = async () => {
    const payload = { chat_id: chatId, message_id: messageId, caption: newText };
    if (entities && entities.length) payload.caption_entities = entities;
    else if (parseMode) payload.parse_mode = parseMode;
    if (replyMarkup) payload.reply_markup = replyMarkup;

    let r = await tgCall(token, 'editMessageCaption', payload);
    if (!r.ok && r.errorCode === 400) {
      const descL = (r.description || '').toLowerCase();
      if (descL.includes('not modified')) return { ok: true, note: 'unchanged' };
      if ((entities || parseMode) && (descL.includes('parse') || descL.includes('entit'))) {
        const fb = { chat_id: chatId, message_id: messageId, caption: newText };
        if (replyMarkup) fb.reply_markup = replyMarkup;
        r = await tgCall(token, 'editMessageCaption', fb);
      }
    }
    if (r.ok) return { ok: true, note: 'updated' };
    return { ok: false, retryAfter: r.retryAfter || null, error: r.description };
  };

  if (markupOnly && replyMarkup) {
    const r = await tgCall(token, 'editMessageReplyMarkup', {
      chat_id: chatId,
      message_id: messageId,
      reply_markup: replyMarkup
    });
    if (r.ok) return { ok: true, note: 'updated' };
    if ((r.description || '').toLowerCase().includes('not modified')) return { ok: true, note: 'unchanged' };
    return { ok: false, retryAfter: r.retryAfter || null, error: r.description };
  }

  if (isMedia === true) return await tryEditCaption();
  if (isMedia === false) return await tryEditText();

  const textAttempt = await tryEditText();
  if (textAttempt.ok) return textAttempt;
  const errL = (textAttempt.error || '').toLowerCase();
  if (errL.includes('no text') || errL.includes('caption') || errL.includes('not a text')) {
    return await tryEditCaption();
  }
  return textAttempt;
}
