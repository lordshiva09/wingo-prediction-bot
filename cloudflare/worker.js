import { DurableObject } from 'cloudflare:workers';
import seedConfig from './seed-config.json' with { type: 'json' };
import {
  generateRandom3DigitStart,
  formatPredictionMessage,
  formatScorecardMessage
} from './pattern_engine.js';
import {
  MAX_TRACKED_PER_CHANNEL,
  escapeHtml,
  parseTelegramPostLinks,
  extractUrlsFromSnapshot,
  replaceReplyMarkupUrls,
  replaceWithEntities,
  parsePublicArchivePage,
  formatPostLink,
  countSavedConfigMatches,
  replaceInSavedConfigPosts
} from './post_editor.js';
import {
  tgCall,
  sendWithMarkdownFallback,
  sendCustomPost,
  sendResultSticker,
  fetchPostSnapshot,
  applyPostEdit
} from './telegram_api.js';

const IST_OFFSET_MS = 5.5 * 60 * 60 * 1000;

function cloneJson(obj) {
  return JSON.parse(JSON.stringify(obj));
}

function getIstDate(ts = Date.now()) {
  return new Date(ts + IST_OFFSET_MS);
}

function formatIstHHMM(ts = Date.now()) {
  const d = getIstDate(ts);
  return `${String(d.getUTCHours()).padStart(2, '0')}:${String(d.getUTCMinutes()).padStart(2, '0')}`;
}

function formatIstMinuteKey(ts = Date.now()) {
  const d = getIstDate(ts);
  const y = d.getUTCFullYear();
  const m = String(d.getUTCMonth() + 1).padStart(2, '0');
  const day = String(d.getUTCDate()).padStart(2, '0');
  const hh = String(d.getUTCHours()).padStart(2, '0');
  const mm = String(d.getUTCMinutes()).padStart(2, '0');
  return `${y}-${m}-${day} ${hh}:${mm}`;
}

function formatIstPretty(ts = Date.now(), withYear = true) {
  const d = getIstDate(ts);
  const months = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
  const day = String(d.getUTCDate()).padStart(2, '0');
  const mon = months[d.getUTCMonth()];
  const year = d.getUTCFullYear();
  let h = d.getUTCHours();
  const m = String(d.getUTCMinutes()).padStart(2, '0');
  const s = String(d.getUTCSeconds()).padStart(2, '0');
  const ampm = h >= 12 ? 'PM' : 'AM';
  h = h % 12 || 12;
  const hStr = String(h).padStart(2, '0');
  if (withYear) return `${day}-${mon}-${year} ${hStr}:${m}:${s} ${ampm}`;
  return `${day}-${mon} ${hStr}:${m} ${ampm}`;
}

function formatTime12h(hhmm) {
  const parts = String(hhmm || '').split(':');
  if (parts.length !== 2) return String(hhmm);
  let h = parseInt(parts[0], 10);
  const m = parseInt(parts[1], 10);
  if (Number.isNaN(h) || Number.isNaN(m)) return String(hhmm);
  const ampm = h >= 12 ? 'PM' : 'AM';
  h = h % 12 || 12;
  return `${String(h).padStart(2, '0')}:${String(m).padStart(2, '0')} ${ampm}`;
}

function subtractMinutesHHMM(hhmm, mins) {
  const parts = String(hhmm || '').split(':');
  if (parts.length !== 2) return null;
  const h = parseInt(parts[0], 10);
  const m = parseInt(parts[1], 10);
  if (Number.isNaN(h) || Number.isNaN(m)) return null;
  const total = ((h * 60 + m - mins) % 1440 + 1440) % 1440;
  return `${String(Math.floor(total / 60)).padStart(2, '0')}:${String(total % 60).padStart(2, '0')}`;
}

function nextOccurrenceIstTs(hhmm, nowTs = Date.now()) {
  const parts = String(hhmm || '').split(':');
  if (parts.length !== 2) return null;
  const h = parseInt(parts[0], 10);
  const m = parseInt(parts[1], 10);
  if (Number.isNaN(h) || Number.isNaN(m)) return null;

  const d = getIstDate(nowTs);
  const candidateUtcMs = Date.UTC(d.getUTCFullYear(), d.getUTCMonth(), d.getUTCDate(), h, m, 0, 0) - IST_OFFSET_MS;
  if (candidateUtcMs <= nowTs) {
    return candidateUtcMs + 24 * 60 * 60 * 1000;
  }
  return candidateUtcMs;
}

function parseTimesTokens(tokens) {
  const parsed = [];
  for (const arg of tokens || []) {
    const clean = String(arg).replace(/,/g, ' ').trim();
    for (const t of clean.split(/\s+/)) {
      if (!t) continue;
      const parts = t.split(':');
      if (parts.length !== 2) {
        return { times: null, error: `⚠️ Invalid format: \`${t}\`. Format HH:MM hona chahiye.` };
      }
      const h = Number(parts[0]);
      const m = Number(parts[1]);
      if (!Number.isInteger(h) || !Number.isInteger(m) || h < 0 || h >= 24 || m < 0 || m >= 60) {
        return { times: null, error: `⚠️ Invalid time: \`${t}\`. Hours 0-23 aur Minutes 0-59 hone chahiye.` };
      }
      parsed.push(`${String(h).padStart(2, '0')}:${String(m).padStart(2, '0')}`);
    }
  }
  if (!parsed.length) return { times: null, error: '⚠️ Koi valid time nahi mila.' };
  return { times: Array.from(new Set(parsed)).sort(), error: null };
}

function splitReplacePair(rawText) {
  const text = String(rawText || '');
  for (const sep of ['=>', '->', '|']) {
    const idx = text.indexOf(sep);
    if (idx !== -1) {
      const oldS = text.slice(0, idx).trim();
      const newS = text.slice(idx + sep.length).trim();
      if (oldS) return [oldS, newS];
    }
  }
  return [null, null];
}

function postPreviewLabel(postObj, maxLen = 42) {
  const ptype = (postObj && postObj.type) || 'text';
  const raw = (postObj && (postObj.text || postObj.caption)) || `[${ptype.toUpperCase()}]`;
  const clean = String(raw).split(/\s+/).join(' ').trim();
  return clean.length > maxLen ? `${clean.slice(0, maxLen)}...` : clean;
}

function extractMessageData(message) {
  if (message.photo && message.photo.length) {
    return {
      type: 'photo',
      file_id: message.photo[message.photo.length - 1].file_id,
      caption: message.caption || '',
      text: null
    };
  }
  if (message.video) {
    return { type: 'video', file_id: message.video.file_id, caption: message.caption || '', text: null };
  }
  if (message.animation) {
    return { type: 'animation', file_id: message.animation.file_id, caption: message.caption || '', text: null };
  }
  if (message.document) {
    return { type: 'document', file_id: message.document.file_id, caption: message.caption || '', text: null };
  }
  if (message.sticker) {
    return { type: 'sticker', file_id: message.sticker.file_id, caption: null, text: null };
  }
  return {
    type: 'text',
    file_id: null,
    caption: null,
    text: message.text || message.caption || ''
  };
}

function extractPostRefsFromMessage(msg) {
  const links = parseTelegramPostLinks(msg.text || msg.caption || '');
  const origin = msg.forward_origin;
  if (origin && origin.type === 'channel' && origin.chat) {
    const cid = String(origin.chat.id);
    const mid = Number(origin.message_id);
    const username = origin.chat.username || null;
    const url = username
      ? `https://t.me/${username}/${mid}`
      : `https://t.me/c/${cid.startsWith('-100') ? cid.slice(4) : cid}/${mid}`;
    const label = username ? `@${username}/${mid}` : `${cid}/${mid}`;
    if (!links.some((l) => String(l.chat_id).toLowerCase() === cid.toLowerCase() && l.message_id === mid)) {
      links.push({ chat_id: cid, message_id: mid, url, label });
    }
  }
  return links;
}

function findChannel(channels, channelId) {
  const target = String(channelId || '').trim().toLowerCase();
  return (channels || []).find((ch) => String(ch.channel_id || '').trim().toLowerCase() === target) || null;
}

function getEffectiveChannelSettings(channelCfg, config) {
  const sess = config.session_settings || {};
  const roundsCount = Number(channelCfg.rounds_per_session || sess.rounds_per_session || 6);
  const roundWait = Number(channelCfg.interval_seconds || sess.round_wait_seconds || 30);
  const nextDelay = Number(channelCfg.next_round_delay || sess.next_round_delay || 5);
  const winRate = channelCfg.win_rate !== undefined && channelCfg.win_rate !== null
    ? Number(channelCfg.win_rate)
    : Number(sess.win_rate ?? 0.8);
  const globalRandom = sess.random_round_mode !== undefined && sess.random_round_mode !== null
    ? Boolean(sess.random_round_mode)
    : true;
  const randomRoundMode = channelCfg.random_round_mode !== undefined && channelCfg.random_round_mode !== null
    ? Boolean(channelCfg.random_round_mode)
    : globalRandom;

  const chStk = channelCfg.stickers || {};
  const globStk = config.stickers || {};
  const stickers = {
    win_sticker_id: chStk.win_sticker_id || globStk.win_sticker_id,
    loss_sticker_id: chStk.loss_sticker_id || globStk.loss_sticker_id
  };

  return {
    roundsCount,
    roundWait,
    nextDelay,
    winRate,
    randomRoundMode,
    stickers,
    prePost: channelCfg.pre_post || config.pre_post || {},
    postPost: channelCfg.post_post || config.post_post || {}
  };
}

function getGlobalRandomRoundMode(config) {
  const sess = (config && config.session_settings) || {};
  return sess.random_round_mode !== undefined && sess.random_round_mode !== null
    ? Boolean(sess.random_round_mode)
    : true;
}

function buildAdminStartPanel(config) {
  const randomOn = getGlobalRandomRoundMode(config);
  const modeLabel = randomOn
    ? '🎲 ON (Random 3-Digit 100–994, 6 rounds +1)'
    : '🎯 OFF (Manual `/setround`)';
  const text =
    '🤖 **WINGO 30 SEC Prediction Master Admin Panel**\n\n' +
    '⚡ **Session Timing:** Subah 11:00 AM aur Raat 11:00 PM\n' +
    '📢 **Pre-Post:** 30 minute pehle (10:30 AM & 10:30 PM)\n' +
    '🎯 **Session:** 6 Rounds (80% Win Rate / 20% Loss Rate)\n' +
    `🔢 **Round Number Mode:** ${modeLabel}\n` +
    '🏁 **Post-Post:** 6th Round ke baad automatically send hoga\n\n' +
    '📌 **Quick Admin Actions:**\n' +
    '• `/autopost` - Custom Auto-Posts schedule & manage karein\n' +
    '• `/replacelink` ya `/editpost` - 1st link ko sabhi posts me 2nd link se replace karein\n' +
    '• `/editposts` - Multiple channel posts ko ek saath edit karein\n' +
    '• `/randomround` - Random 3-digit round (+1 × 6 rounds) ON/OFF karein\n' +
    '• `/setprepost` - 30 min pehle wala post set karein\n' +
    '• `/setpostpost` - Session end hone ke baad wala post set karein\n' +
    '• `/status` - Bot live status aur upcoming schedule dekhein\n' +
    '• `/settimes` - Session ke timing change karein (e.g. /settimes 11:00 16:00 23:00)\n' +
    '• `/preview` - Saved posts aur stickers ka preview dekhein\n' +
    '• `/startsession` - Abhi 6-round session start karein\n' +
    '• `/help` - Sabhi commands ki list\n';

  const keyboard = [
    [
      { text: '🚀 Start Session Now', callback_data: 'btn_start_session' },
      { text: '📢 Send Pre-Post Now', callback_data: 'btn_send_prepost' }
    ],
    [
      { text: '📆 Auto Posts', callback_data: 'btn_autopost' },
      { text: '🔗 Replace Link / Edit Posts', callback_data: 'btn_editposts' }
    ],
    [
      { text: '📊 Status & Schedule', callback_data: 'btn_status' },
      { text: '👀 Preview Saved Posts', callback_data: 'btn_preview' }
    ],
    [
      { text: '📋 Channels List', callback_data: 'btn_list_channels' },
      { text: randomOn ? '🎲 Random 3-Digit: ON' : '🎯 Random 3-Digit: OFF', callback_data: 'btn_toggle_random_round' }
    ],
    [
      { text: '⏸️ Pause All', callback_data: 'btn_pause_all' },
      { text: '▶️ Resume All', callback_data: 'btn_resume_all' }
    ]
  ];
  return { text, keyboard };
}

export class WingoBotDO extends DurableObject {
  constructor(ctx, env) {
    super(ctx, env);
    this.sql = this.ctx.storage.sql;
    this.ctx.blockConcurrencyWhile(async () => {
      this.sql.exec(`
        CREATE TABLE IF NOT EXISTS bot_state (
          key TEXT PRIMARY KEY,
          value_json TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS tracked_posts (
          chat_key TEXT NOT NULL,
          message_id INTEGER NOT NULL,
          urls_json TEXT,
          updated_at INTEGER NOT NULL,
          PRIMARY KEY (chat_key, message_id)
        );
        CREATE INDEX IF NOT EXISTS idx_tracked_chat_updated ON tracked_posts(chat_key, updated_at);
        CREATE TABLE IF NOT EXISTS alarm_tasks (
          task_id TEXT PRIMARY KEY,
          kind TEXT NOT NULL,
          next_run_at INTEGER NOT NULL,
          state_json TEXT NOT NULL
        );
      `);
    });
  }

  getState(key, fallback = null) {
    const row = this.sql.exec('SELECT value_json FROM bot_state WHERE key = ?', key).toArray()[0];
    if (!row) return fallback;
    try {
      return JSON.parse(row.value_json);
    } catch {
      return fallback;
    }
  }

  setState(key, value) {
    this.sql.exec(
      'INSERT INTO bot_state (key, value_json) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json',
      key,
      JSON.stringify(value)
    );
  }

  loadConfig() {
    let cfg = this.getState('config', null);
    if (!cfg) {
      cfg = cloneJson(seedConfig);
      this.setState('config', cfg);
    }
    if (!Array.isArray(cfg.auto_posts)) cfg.auto_posts = [];
    if (!Array.isArray(cfg.channels)) cfg.channels = [];
    if (!cfg.session_settings) cfg.session_settings = cloneJson(seedConfig.session_settings);
    if (!cfg.stickers) cfg.stickers = cloneJson(seedConfig.stickers);
    return cfg;
  }

  saveConfig(cfg) {
    const clean = cloneJson(cfg);
    delete clean.bot_token;
    this.setState('config', clean);
  }

  loadPatternStates() {
    return this.getState('pattern_states', {});
  }

  savePatternStates(states) {
    this.setState('pattern_states', states);
  }

  loadAdminSessions() {
    return this.getState('admin_sessions', {
      waitingState: {},
      tempSticker: {},
      tempPost: {},
      autopostDraft: {},
      editSessions: {}
    });
  }

  saveAdminSessions(sess) {
    this.setState('admin_sessions', sess);
  }

  recordTrackedPost(chatId, messageId, urls = null) {
    if (chatId === null || chatId === undefined || !messageId) return;
    const chatKey = String(chatId).trim();
    const mid = Number(messageId);
    const urlsJson = urls ? JSON.stringify(Array.from(new Set(urls))) : null;
    const now = Date.now();

    if (urlsJson !== null) {
      this.sql.exec(
        'INSERT INTO tracked_posts (chat_key, message_id, urls_json, updated_at) VALUES (?, ?, ?, ?) ON CONFLICT(chat_key, message_id) DO UPDATE SET urls_json = excluded.urls_json, updated_at = excluded.updated_at',
        chatKey,
        mid,
        urlsJson,
        now
      );
    } else {
      this.sql.exec(
        'INSERT INTO tracked_posts (chat_key, message_id, urls_json, updated_at) VALUES (?, ?, NULL, ?) ON CONFLICT(chat_key, message_id) DO UPDATE SET updated_at = excluded.updated_at',
        chatKey,
        mid,
        now
      );
    }

    const cntRow = this.sql.exec('SELECT COUNT(*) AS cnt FROM tracked_posts WHERE chat_key = ?', chatKey).toArray()[0];
    if (cntRow && Number(cntRow.cnt) > MAX_TRACKED_PER_CHANNEL) {
      const excess = Number(cntRow.cnt) - MAX_TRACKED_PER_CHANNEL;
      this.sql.exec(
        'DELETE FROM tracked_posts WHERE chat_key = ? AND message_id IN (SELECT message_id FROM tracked_posts WHERE chat_key = ? ORDER BY message_id ASC LIMIT ?)',
        chatKey,
        chatKey,
        excess
      );
    }
  }

  getTrackedEntries(chatKey) {
    const rows = this.sql.exec(
      'SELECT message_id, urls_json FROM tracked_posts WHERE chat_key = ? ORDER BY message_id DESC',
      String(chatKey).trim()
    ).toArray();
    return rows.map((r) => ({
      message_id: Number(r.message_id),
      urls: r.urls_json ? JSON.parse(r.urls_json) : null
    }));
  }

  getTask(taskId) {
    const row = this.sql.exec('SELECT task_id, kind, next_run_at, state_json FROM alarm_tasks WHERE task_id = ?', taskId).toArray()[0];
    if (!row) return null;
    return {
      task_id: row.task_id,
      kind: row.kind,
      next_run_at: Number(row.next_run_at),
      state: JSON.parse(row.state_json)
    };
  }

  listTasks() {
    return this.sql.exec('SELECT task_id, kind, next_run_at, state_json FROM alarm_tasks ORDER BY next_run_at ASC').toArray().map((row) => ({
      task_id: row.task_id,
      kind: row.kind,
      next_run_at: Number(row.next_run_at),
      state: JSON.parse(row.state_json)
    }));
  }

  async upsertTask(taskId, kind, nextRunAt, state) {
    this.sql.exec(
      'INSERT INTO alarm_tasks (task_id, kind, next_run_at, state_json) VALUES (?, ?, ?, ?) ON CONFLICT(task_id) DO UPDATE SET kind = excluded.kind, next_run_at = excluded.next_run_at, state_json = excluded.state_json',
      taskId,
      kind,
      Math.round(nextRunAt),
      JSON.stringify(state)
    );
    await this.syncAlarm();
  }

  async deleteTask(taskId) {
    this.sql.exec('DELETE FROM alarm_tasks WHERE task_id = ?', taskId);
    await this.syncAlarm();
  }

  async syncAlarm() {
    const row = this.sql.exec('SELECT MIN(next_run_at) AS min_ts FROM alarm_tasks').toArray()[0];
    if (row && row.min_ts !== null && row.min_ts !== undefined) {
      await this.ctx.storage.setAlarm(Number(row.min_ts));
    }
  }

  isAdmin(userId, cfg) {
    if (!cfg.admin_ids || !cfg.admin_ids.length) {
      cfg.admin_ids = [userId];
      this.saveConfig(cfg);
      return true;
    }
    return cfg.admin_ids.includes(userId);
  }

  async replyText(token, chatId, text, opts = {}) {
    const payload = { chat_id: chatId, text, ...opts };
    if (opts.parse_mode === 'Markdown') {
      return await sendWithMarkdownFallback(token, 'sendMessage', { chat_id: chatId, text, reply_markup: opts.reply_markup });
    }
    return await tgCall(token, 'sendMessage', payload);
  }

  async editMsgText(token, chatId, messageId, text, opts = {}) {
    const payload = { chat_id: chatId, message_id: messageId, text, ...opts };
    const r = await tgCall(token, 'editMessageText', payload);
    if (!r.ok && r.errorCode === 400 && opts.parse_mode === 'Markdown') {
      const fb = { chat_id: chatId, message_id: messageId, text };
      if (opts.reply_markup) fb.reply_markup = opts.reply_markup;
      return await tgCall(token, 'editMessageText', fb);
    }
    return r;
  }

  async startChannelSession(channelCfg, config) {
    const cid = String(channelCfg.channel_id);
    const taskId = `session:${cid}`;
    if (this.getTask(taskId)) {
      return false;
    }
    const eff = getEffectiveChannelSettings(channelCfg, config);
    if (eff.randomRoundMode) {
      const startRound = generateRandom3DigitStart(eff.roundsCount);
      channelCfg.current_round = startRound;
      this.saveConfig(config);
    }
    await this.upsertTask(taskId, 'session', Date.now() + 50, {
      channel_id: cid,
      step: 'pred',
      round_idx: 1,
      rounds_count: eff.roundsCount,
      wins: 0,
      losses: 0,
      last_round_sent: null,
      random_round: eff.randomRoundMode,
      start_round: Number(channelCfg.current_round ?? 500)
    });
    return true;
  }

  async broadcastPreSession(token, config) {
    for (const ch of config.channels || []) {
      if (ch.is_active !== false) {
        const eff = getEffectiveChannelSettings(ch, config);
        await sendCustomPost(token, ch.channel_id, eff.prePost, (c, m, u) => this.recordTrackedPost(c, m, u));
      }
    }
  }

  async broadcastAutopost(token, config, apItem) {
    if (!apItem) return [];
    const targetIds = new Set((apItem.channels || []).map((c) => String(c).trim().toLowerCase()));
    const sentResults = [];
    for (const ch of config.channels || []) {
      if (ch.is_active === false) continue;
      const cid = String(ch.channel_id);
      if (targetIds.size && !targetIds.has(cid.toLowerCase())) continue;
      const msg = await sendCustomPost(token, ch.channel_id, apItem, (c, m, u) => this.recordTrackedPost(c, m, u));
      if (msg) {
        let link;
        if (msg.chat && msg.chat.username) link = `https://t.me/${msg.chat.username}/${msg.message_id}`;
        else if (cid.startsWith('-100')) link = `https://t.me/c/${cid.slice(4)}/${msg.message_id}`;
        else link = `${cid}/${msg.message_id}`;
        sentResults.push({ channel_id: cid, message_id: msg.message_id, link });
      }
    }
    return sentResults;
  }

  async runSessionStep(token, task) {
    const st = task.state;
    const cfg = this.loadConfig();
    const ch = findChannel(cfg.channels, st.channel_id);
    if (!ch) {
      await this.deleteTask(task.task_id);
      return 0;
    }
    const eff = getEffectiveChannelSettings(ch, cfg);
    let subreqs = 0;

    try {
      if (st.step === 'pred') {
        const patternStates = this.loadPatternStates();
        const { message, roundSent } = formatPredictionMessage(ch, patternStates);
        const res = await sendWithMarkdownFallback(token, 'sendMessage', { chat_id: ch.channel_id, text: message });
        subreqs++;
        if (!res.ok) {
          throw new Error(res.description || 'Failed to send prediction');
        }
        this.saveConfig(cfg);
        this.savePatternStates(patternStates);
        this.recordTrackedPost(ch.channel_id, res.result.message_id, []);

        st.last_round_sent = roundSent;
        st.step = 'result';
        await this.upsertTask(task.task_id, 'session', Date.now() + eff.roundWait * 1000, st);
        return subreqs;
      }

      if (st.step === 'result') {
        const isWin = Math.random() < eff.winRate;
        if (isWin) st.wins += 1;
        else st.losses += 1;

        await sendResultSticker(token, ch.channel_id, isWin, st.last_round_sent, eff.stickers);
        subreqs += 2;

        if (st.round_idx < st.rounds_count) {
          st.round_idx += 1;
          st.step = 'pred';
          await this.upsertTask(task.task_id, 'session', Date.now() + eff.nextDelay * 1000, st);
        } else {
          st.step = 'scorecard';
          await this.upsertTask(task.task_id, 'session', Date.now() + 2000, st);
        }
        return subreqs;
      }

      if (st.step === 'scorecard') {
        const scorecard = formatScorecardMessage(ch, st.wins, st.losses, st.rounds_count);
        await sendWithMarkdownFallback(token, 'sendMessage', { chat_id: ch.channel_id, text: scorecard });
        subreqs++;
        st.step = 'postpost';
        await this.upsertTask(task.task_id, 'session', Date.now() + 2000, st);
        return subreqs;
      }

      if (st.step === 'postpost') {
        await sendCustomPost(token, ch.channel_id, eff.postPost, (c, m, u) => this.recordTrackedPost(c, m, u));
        subreqs++;
        await this.deleteTask(task.task_id);
        return subreqs;
      }
    } catch (err) {
      for (const adminId of cfg.admin_ids || []) {
        await this.replyText(
          token,
          adminId,
          `⚠️ **Channel Message Error:**\nChannel \`${st.channel_id}\` me prediction bhejne me error aaya:\n\`${err.message || err}\`\n\nKripya check karein ki bot channel me Admin hai aur 'Post Messages' permission on hai.`,
          { parse_mode: 'Markdown' }
        );
        subreqs++;
      }
      await this.deleteTask(task.task_id);
    }
    return subreqs;
  }

  async runReplaceStep(token, task, maxSubreqs) {
    const st = task.state;
    const cfg = this.loadConfig();
    let subreqs = 0;

    if (st.cancelled) {
      await this.finishReplaceTask(token, cfg, task);
      return subreqs + 2;
    }

    const maybeUpdateProgress = async (htmlText) => {
      if (Date.now() - (st.lastProgressAt || 0) < 4000) return;
      st.lastProgressAt = Date.now();
      subreqs++;
      await this.editMsgText(
        token,
        st.chatId,
        st.statusMsgId,
        `${htmlText}\n\n• <b>1st:</b> <code>${escapeHtml(st.oldLink.slice(0, 60))}</code>\n• <b>2nd:</b> <code>${escapeHtml(st.newLink.slice(0, 60))}</code>\n<i>(Rokne ke liye /cancel)</i>`,
        { parse_mode: 'HTML' }
      ).catch(() => null);
    };

    if (st.phase === 'init_channels') {
      const channels = (cfg.channels || []).map((c) => String(c.channel_id || '').trim()).filter(Boolean);
      st.channels = channels;
      st.channelIdx = 0;
      st.channelsScanned = channels.length;
      st.phase = channels.length ? 'prepare_channel' : 'edit';
      await this.upsertTask(task.task_id, 'replace', Date.now() + 30, st);
      return subreqs;
    }

    if (st.phase === 'prepare_channel') {
      if (st.channelIdx >= st.channels.length) {
        st.phase = 'edit';
        st.candidateIdx = 0;
        await this.upsertTask(task.task_id, 'replace', Date.now() + 30, st);
        return subreqs;
      }

      const cid = st.channels[st.channelIdx];
      let username = cid.startsWith('@') ? cid.slice(1) : null;
      let pinnedId = null;

      const chatInfoRes = await tgCall(token, 'getChat', { chat_id: cid });
      subreqs++;
      if (chatInfoRes.ok && chatInfoRes.result) {
        if (chatInfoRes.result.username) username = chatInfoRes.result.username;
        if (chatInfoRes.result.pinned_message) pinnedId = Number(chatInfoRes.result.pinned_message.message_id);
      }

      st.currentChannel = {
        cid,
        username,
        pinnedId,
        started: false,
        windows: [],
        winIdx: 0,
        matchedIds: [],
        newestHtmlId: 0
      };

      if (username) {
        st.phase = 'scan_public';
        await maybeUpdateProgress(`🔎 <b>@${escapeHtml(username)}</b> ke saare posts (#1 se latest tak) scan ho rahe hain...`);
      } else {
        st.privateChannels.push(cid);
        this.collectChannelCandidates(st, cid, null, pinnedId, []);
        st.channelIdx++;
        st.phase = 'prepare_channel';
      }

      await this.upsertTask(task.task_id, 'replace', Date.now() + 30, st);
      return subreqs;
    }

    if (st.phase === 'scan_public') {
      const cc = st.currentChannel;
      const fetchHtmlPage = async (before = null) => {
        const url = `https://t.me/s/${cc.username}${before ? `?before=${before}` : ''}`;
        try {
          subreqs++;
          const resp = await fetch(url, {
            headers: { 'User-Agent': 'Mozilla/5.0 (compatible; WingoBot/1.0)' }
          });
          if (!resp.ok) return { pageIds: [], matchedIds: [], rateLimited: resp.status === 429 };
          const text = await resp.text();
          return { ...parsePublicArchivePage(text, cc.username, st.oldLink), rateLimited: false };
        } catch {
          return { pageIds: [], matchedIds: [], rateLimited: false };
        }
      };

      if (!cc.started) {
        const p1 = await fetchHtmlPage(null);
        st.pagesFetched += 1;
        if (!p1.pageIds.length) {
          this.collectChannelCandidates(st, cc.cid, cc.username, cc.pinnedId, []);
          st.channelIdx++;
          st.phase = 'prepare_channel';
          await this.upsertTask(task.task_id, 'replace', Date.now() + (p1.rateLimited ? 3000 : 30), st);
          return subreqs;
        }
        cc.newestHtmlId = Math.max(...p1.pageIds);
        const oldestP1 = Math.min(...p1.pageIds);
        st.postsScanned += p1.pageIds.length;
        for (const id of p1.matchedIds) {
          if (!cc.matchedIds.includes(id)) cc.matchedIds.push(id);
        }

        if (oldestP1 > 1) {
          const concurrency = 4;
          const windowSize = Math.max(120, Math.min(600, Math.floor(oldestP1 / concurrency) + 1));
          let hi = oldestP1;
          while (hi > 1) {
            const lo = Math.max(1, hi - windowSize);
            cc.windows.push({ lo, hi, before: hi + 1, done: false });
            hi = lo;
          }
        }
        cc.started = true;
      }

      // Fetch up to 12 pages per alarm tick (safely under Cloudflare Free's 50 subrequest limit)
      let tickPages = 0;
      const maxTickPages = Math.min(12, Math.max(1, maxSubreqs - subreqs - 4));
      let hitRateLimit = false;

      while (tickPages < maxTickPages) {
        const activeWindows = cc.windows.filter((w) => !w.done);
        if (!activeWindows.length) break;

        const batch = activeWindows.slice(0, Math.min(4, maxTickPages - tickPages));
        const results = await Promise.all(batch.map((w) => fetchHtmlPage(w.before)));
        tickPages += batch.length;
        st.pagesFetched += batch.length;

        for (let i = 0; i < batch.length; i++) {
          const w = batch[i];
          const r = results[i];
          if (r.rateLimited) {
            hitRateLimit = true;
            continue;
          }
          if (!r.pageIds.length) {
            w.done = true;
            continue;
          }
          st.postsScanned += r.pageIds.length;
          for (const id of r.matchedIds) {
            if (!cc.matchedIds.includes(id)) cc.matchedIds.push(id);
          }
          const oldest = Math.min(...r.pageIds);
          if (oldest <= w.lo || oldest <= 1 || w.before === oldest) {
            w.done = true;
          } else {
            w.before = oldest;
          }
        }

        if (hitRateLimit) break;
      }

      const remaining = cc.windows.some((w) => !w.done);
      if (remaining) {
        await maybeUpdateProgress(
          `🔎 <b>@${escapeHtml(cc.username)}</b> scan chal raha hai...\n` +
          `• Pages: <b>${st.pagesFetched}</b> | Posts scanned: <b>~${st.postsScanned}</b> | Matches: <b>${cc.matchedIds.length}</b>`
        );
        await this.upsertTask(task.task_id, 'replace', Date.now() + (hitRateLimit ? 3000 : 50), st);
        return subreqs;
      }

      this.collectChannelCandidates(st, cc.cid, cc.username, cc.pinnedId, cc.matchedIds, cc.newestHtmlId);
      st.channelIdx++;
      st.phase = 'prepare_channel';
      await this.upsertTask(task.task_id, 'replace', Date.now() + 30, st);
      return subreqs;
    }

    if (st.phase === 'edit') {
      const queue = st.candidateQueue || [];
      let processedThisTick = 0;
      let nextDelayMs = 40;

      while (st.candidateIdx < queue.length && processedThisTick < 7 && (subreqs + 4) < maxSubreqs) {
        const item = queue[st.candidateIdx];
        const snap = await fetchPostSnapshot(token, st.userId, item.chat_id, item.message_id);
        subreqs += snap.ok ? 2 : 1;

        if (!snap.ok) {
          if (snap.retryAfter) {
            nextDelayMs = (snap.retryAfter + 1) * 1000;
            break;
          }
          if (item.from_public_scan) {
            st.failed += 1;
            st.details.push(`❌ ${item.url}: Read failed (${snap.error})`);
          }
          st.candidateIdx += 1;
          processedThisTick += 1;
          continue;
        }

        const { text: newText, entities: newEntities, changed: textChanged } = replaceWithEntities(
          snap.text,
          snap.entities,
          st.oldLink,
          st.newLink
        );
        const { replyMarkup: newMarkup, changed: markupChanged } = replaceReplyMarkupUrls(
          snap.reply_markup,
          st.oldLink,
          st.newLink
        );

        if (!textChanged && !markupChanged) {
          st.skipped += 1;
          st.candidateIdx += 1;
          processedThisTick += 1;
          continue;
        }

        const editRes = await applyPostEdit(token, item.chat_id, item.message_id, newText, {
          isMedia: snap.is_media,
          entities: newEntities,
          replyMarkup: snap.reply_markup ? newMarkup : null,
          markupOnly: markupChanged && !textChanged
        });
        subreqs += 1;

        if (!editRes.ok && editRes.retryAfter) {
          nextDelayMs = (editRes.retryAfter + 1) * 1000;
          break;
        }

        if (editRes.ok) {
          const updatedUrls = extractUrlsFromSnapshot(newText, newEntities || [], newMarkup || null);
          this.recordTrackedPost(item.chat_id, item.message_id, updatedUrls);
          if (editRes.note === 'unchanged') {
            st.unchanged += 1;
            st.details.push(`⏭️ ${item.url} (already same)`);
          } else {
            st.updated += 1;
            st.details.push(`✅ ${item.url}`);
          }
        } else {
          st.failed += 1;
          st.details.push(`❌ ${item.url}: ${editRes.error}`);
        }

        st.candidateIdx += 1;
        processedThisTick += 1;
      }

      if (st.candidateIdx < queue.length && !st.cancelled) {
        await maybeUpdateProgress(
          `✏️ <b>Posts update ho rahe hain (${st.candidateIdx}/${queue.length})...</b>\n` +
          `✅ Updated: <b>${st.updated}</b> | ⏭️ Same: <b>${st.unchanged}</b> | ❌ Failed: <b>${st.failed}</b>`
        );
        await this.upsertTask(task.task_id, 'replace', Date.now() + nextDelayMs, st);
        return subreqs;
      }

      await this.finishReplaceTask(token, cfg, task);
      return subreqs + 2;
    }

    await this.deleteTask(task.task_id);
    return subreqs;
  }

  collectChannelCandidates(st, cid, username, pinnedId, matchedIds, newestHtmlId = 0) {
    const candidateSet = new Set();
    const publicMatchedSet = new Set(matchedIds);
    for (const id of matchedIds) candidateSet.add(Number(id));
    if (pinnedId) candidateSet.add(Number(pinnedId));

    for (const key of [cid, username ? `@${username}` : '']) {
      if (!key) continue;
      const entries = this.getTrackedEntries(key);
      if (!username) st.postsScanned += entries.length;
      for (const ent of entries) {
        if (ent.urls !== null) {
          if (ent.urls.some((u) => u.includes(st.oldLink))) {
            candidateSet.add(ent.message_id);
          }
        } else if (!username || (newestHtmlId && ent.message_id >= newestHtmlId - 10)) {
          candidateSet.add(ent.message_id);
        }
      }
    }

    const seen = new Set(st.candidateQueue.map((c) => `${c.chat_id.toLowerCase()}:${c.message_id}`));
    const sortedIds = Array.from(candidateSet).sort((a, b) => b - a);
    for (const mid of sortedIds) {
      const k = `${cid.toLowerCase()}:${mid}`;
      if (seen.has(k)) continue;
      seen.add(k);
      st.candidateQueue.push({
        chat_id: cid,
        username,
        message_id: mid,
        url: formatPostLink(cid, username, mid),
        from_public_scan: publicMatchedSet.has(mid)
      });
    }
  }

  async finishReplaceTask(token, cfg, task) {
    const st = task.state;
    const sess = this.loadAdminSessions();
    sess.editSessions[String(st.userId)] = {
      links: [],
      snapshots: {},
      unique_urls: [],
      last_old: st.oldLink,
      last_new: st.newLink
    };
    this.saveAdminSessions(sess);

    const title = st.cancelled ? '🛑 <b>Link Replacement Cancelled</b>' : '📊 <b>Full-Channel Link Replacement Complete</b>';
    const lines = [
      title,
      `📢 Channels: <b>${st.channelsScanned}</b> | Total Posts Scanned: <b>${st.postsScanned}</b> | Matches: <b>${st.candidateQueue.length}</b>`,
      `✅ Updated: <b>${st.updated}</b> | ⏭️ Same: <b>${st.unchanged}</b> | ❌ Failed: <b>${st.failed}</b>`
    ];

    if (st.privateChannels && st.privateChannels.length) {
      const privLbl = st.privateChannels.map(escapeHtml).join(', ');
      lines.push(
        `\n🔒 <i>Private channel (${privLbl}) me Telegram sirf tracked/pinned posts hi dikhata hai; ` +
        `purane private posts ke liye <code>https://t.me/c/channel_id/1-500</code> range link bhej sakte hain.</i>`
      );
    }

    const details = st.details || [];
    if (details.length) {
      lines.push('');
      for (const d of details.slice(0, 25)) lines.push(escapeHtml(d));
      if (details.length > 25) {
        lines.push(`<i>...aur ${details.length - 25} aur posts updated/checked (neeche next message dekhein)</i>`);
      }
    } else if (st.updated === 0 && st.failed === 0) {
      lines.push(
        '\n⚠️ Channel ke kisi bhi post me yeh 1st link nahi mila.\n' +
        '<i>(Check karein ki 1st link exact match ho; agar private/custom post ho toh <code>https://t.me/...</code> link bhej kar edit kar sakte hain.)</i>'
      );
    }

    const savedMatches = countSavedConfigMatches(cfg, st.oldLink);
    const keyboard = [];
    if (savedMatches > 0) {
      lines.push(`\n📌 Bot ke <b>${savedMatches}</b> saved post(s) (Pre-Post / Auto-Post) me bhi yeh 1st link mila hai.`);
      keyboard.push([{ text: `🔄 Saved Posts (${savedMatches}) me bhi update karein`, callback_data: 'ep_sync_saved' }]);
    }
    keyboard.push([{ text: '✅ Done / Close', callback_data: 'ep_cancel' }]);

    await this.replyText(token, st.chatId, lines.join('\n'), {
      parse_mode: 'HTML',
      reply_markup: { inline_keyboard: keyboard }
    });

    if (details.length > 25) {
      const chunkLines = details.slice(25, 100).map(escapeHtml);
      if (details.length > 100) chunkLines.push(`<i>...total ${details.length} posts processed.</i>`);
      await this.replyText(token, st.chatId, `📋 <b>Remaining Posts:</b>\n${chunkLines.join('\n')}`, { parse_mode: 'HTML' });
    }

    await this.deleteTask(task.task_id);
  }

  async runBulkLoadStep(token, task, maxSubreqs) {
    const st = task.state;
    let subreqs = 0;
    let nextDelayMs = 40;
    let loadedNow = 0;

    while (st.idx < st.links.length && loadedNow < 8 && (subreqs + 3) < maxSubreqs) {
      const l = st.links[st.idx];
      const k = `${String(l.chat_id).toLowerCase()}:${l.message_id}`;
      if (!st.snapshots[k]) {
        const snap = await fetchPostSnapshot(token, st.userId, l.chat_id, l.message_id);
        subreqs += snap.ok ? 2 : 1;
        if (!snap.ok && snap.retryAfter) {
          nextDelayMs = (snap.retryAfter + 1) * 1000;
          break;
        }
        st.snapshots[k] = snap;
      }
      st.idx += 1;
      loadedNow += 1;
    }

    if (st.idx < st.links.length) {
      await this.upsertTask(task.task_id, 'bulk_load', Date.now() + nextDelayMs, st);
      return subreqs;
    }

    if (st.noticeMsgId) {
      await tgCall(token, 'deleteMessage', { chat_id: st.chatId, message_id: st.noticeMsgId }).catch(() => null);
      subreqs++;
    }

    await this.saveAndRenderLoadedEditSession(token, st.chatId, st.userId, st.links, st.snapshots);
    await this.deleteTask(task.task_id);
    return subreqs + 1;
  }

  async runBulkEditStep(token, task, maxSubreqs) {
    const st = task.state;
    let subreqs = 0;
    let nextDelayMs = 40;
    let editedNow = 0;
    const sess = this.loadAdminSessions();
    const editSess = sess.editSessions[String(st.userId)];

    while (st.idx < st.links.length && editedNow < 10 && (subreqs + 2) < maxSubreqs) {
      const l = st.links[st.idx];
      const k = `${String(l.chat_id).toLowerCase()}:${l.message_id}`;
      const snap = (editSess && editSess.snapshots[k]) || {};

      if (st.mode === 'replace') {
        if (!snap.ok) {
          st.failed += 1;
          st.report.push(`❌ <code>${escapeHtml(l.label)}</code>: post read nahi ho paya (${escapeHtml(snap.error || 'error')})`);
          st.idx += 1;
          editedNow += 1;
          continue;
        }
        const { text: newText, entities: newEntities, changed: textChanged } = replaceWithEntities(
          snap.text,
          snap.entities,
          st.oldStr,
          st.newStr
        );
        const { replyMarkup: newMarkup, changed: markupChanged } = replaceReplyMarkupUrls(
          snap.reply_markup,
          st.oldStr,
          st.newStr
        );
        if (!textChanged && !markupChanged) {
          st.skipped += 1;
          st.report.push(`⏭️ <code>${escapeHtml(l.label)}</code>: match nahi mila`);
          st.idx += 1;
          editedNow += 1;
          continue;
        }
        const res = await applyPostEdit(token, l.chat_id, l.message_id, newText, {
          isMedia: snap.is_media,
          entities: newEntities,
          replyMarkup: snap.reply_markup ? newMarkup : null,
          markupOnly: markupChanged && !textChanged
        });
        subreqs++;
        if (!res.ok && res.retryAfter) {
          nextDelayMs = (res.retryAfter + 1) * 1000;
          break;
        }
        if (res.ok) {
          if (res.note === 'unchanged') {
            st.unchanged += 1;
            st.report.push(`⏭️ <code>${escapeHtml(l.label)}</code>: already same`);
          } else {
            st.updated += 1;
            snap.text = newText;
            snap.entities = newEntities || [];
            snap.reply_markup = newMarkup;
            snap.urls = extractUrlsFromSnapshot(newText, snap.entities, newMarkup);
            st.report.push(`✅ <code>${escapeHtml(l.label)}</code>: updated`);
          }
        } else {
          st.failed += 1;
          st.report.push(`❌ <code>${escapeHtml(l.label)}</code>: ${escapeHtml(res.error)}`);
        }
      } else {
        const res = await applyPostEdit(token, l.chat_id, l.message_id, st.newText, {
          isMedia: snap.ok ? snap.is_media : null
        });
        subreqs++;
        if (!res.ok && res.retryAfter) {
          nextDelayMs = (res.retryAfter + 1) * 1000;
          break;
        }
        if (res.ok) {
          st.updated += 1;
          if (snap.ok) {
            snap.text = st.newText;
            snap.entities = [];
            snap.urls = extractUrlsFromSnapshot(st.newText, [], snap.reply_markup || null);
          }
          st.report.push(`✅ <code>${escapeHtml(l.label)}</code>: ${res.note}`);
        } else {
          st.failed += 1;
          st.report.push(`❌ <code>${escapeHtml(l.label)}</code>: ${escapeHtml(res.error)}`);
        }
      }

      st.idx += 1;
      editedNow += 1;
    }

    if (editSess) this.saveAdminSessions(sess);

    if (st.idx < st.links.length) {
      await this.upsertTask(task.task_id, 'bulk_edit', Date.now() + nextDelayMs, st);
      return subreqs;
    }

    const cfg = this.loadConfig();
    if (st.mode === 'replace') {
      if (editSess) {
        editSess.last_old = st.oldStr;
        editSess.last_new = st.newStr;
        const uniqueUrls = [];
        const seenU = new Set();
        for (const s of Object.values(editSess.snapshots || {})) {
          if (s.ok) {
            for (const u of s.urls || []) {
              if (!seenU.has(u)) {
                seenU.add(u);
                uniqueUrls.push(u);
              }
            }
          }
        }
        editSess.unique_urls = uniqueUrls;
        this.saveAdminSessions(sess);
      }

      let summary =
        `📊 <b>Bulk Edit Complete</b>\n` +
        `✅ Updated: <b>${st.updated}</b> | ⏭️ Skipped: <b>${st.skipped + st.unchanged}</b> | ❌ Failed: <b>${st.failed}</b>\n\n` +
        st.report.slice(0, 15).join('\n');
      if (st.report.length > 15) summary += `\n<i>...aur ${st.report.length - 15} aur posts</i>`;

      const keyboard = [
        [{ text: '🔄 Saved Auto-Posts & Pre-Post me bhi update karein', callback_data: 'ep_sync_saved' }],
        [{ text: '✅ Done / Close', callback_data: 'ep_cancel' }]
      ];
      await this.replyText(token, st.chatId, summary, { parse_mode: 'HTML', reply_markup: { inline_keyboard: keyboard } });
    } else {
      let summary =
        `📊 <b>Full Text/Caption Update Complete</b>\n` +
        `✅ Updated: <b>${st.updated}</b> | ❌ Failed: <b>${st.failed}</b>\n\n` +
        st.report.slice(0, 15).join('\n');
      if (st.report.length > 15) summary += `\n<i>...aur ${st.report.length - 15} aur posts</i>`;
      await this.replyText(token, st.chatId, summary, { parse_mode: 'HTML' });
    }

    await this.deleteTask(task.task_id);
    return subreqs + 1;
  }

  async alarm() {
    const token = this.env.BOT_TOKEN;
    if (!token) return;
    await this.processDueTasks(token);
  }

  async processDueTasks(token) {
    if (this._processingTasks) return;
    this._processingTasks = true;
    try {
      const now = Date.now();
      const tasks = this.listTasks().filter((t) => t.next_run_at <= now + 350);
      let subreqsUsed = 0;
      const MAX_EXTERNAL_SUBREQS = 38;

      for (const task of tasks) {
        if (subreqsUsed >= MAX_EXTERNAL_SUBREQS) break;
        const budget = MAX_EXTERNAL_SUBREQS - subreqsUsed;
        if (task.kind === 'session') {
          subreqsUsed += await this.runSessionStep(token, task);
        } else if (task.kind === 'replace') {
          subreqsUsed += await this.runReplaceStep(token, task, budget);
        } else if (task.kind === 'bulk_load') {
          subreqsUsed += await this.runBulkLoadStep(token, task, budget);
        } else if (task.kind === 'bulk_edit') {
          subreqsUsed += await this.runBulkEditStep(token, task, budget);
        }
      }

      await this.syncAlarm();
    } finally {
      this._processingTasks = false;
    }
  }

  async handleCron(ts = Date.now()) {
    const token = this.env.BOT_TOKEN;
    if (!token) return { ok: false, error: 'Missing BOT_TOKEN' };

    const cfg = this.loadConfig();
    const minuteKey = formatIstMinuteKey(ts);
    const lastCron = this.getState('last_cron_minute', '');
    const hhmm = formatIstHHMM(ts);

    let triggered = [];
    if (lastCron !== minuteKey) {
      this.setState('last_cron_minute', minuteKey);
      const sessCfg = cfg.session_settings || {};
      const timesList = sessCfg.session_times || ['11:00', '23:00'];
      const offsetMins = Number(sessCfg.pre_post_minutes_before ?? 30);

      for (const tStr of timesList) {
        const cleanT = tStr.trim();
        const preT = subtractMinutesHHMM(cleanT, offsetMins);
        if (preT && hhmm === preT) {
          await this.broadcastPreSession(token, cfg);
          triggered.push(`prepost_${cleanT}`);
        }
        if (hhmm === cleanT) {
          for (const ch of cfg.channels || []) {
            if (ch.is_active !== false) {
              await this.startChannelSession(ch, cfg);
            }
          }
          triggered.push(`session_${cleanT}`);
        }
      }

      for (const ap of cfg.auto_posts || []) {
        if (ap.is_active === false) continue;
        if ((ap.times || []).map((x) => String(x).trim()).includes(hhmm)) {
          await this.broadcastAutopost(token, cfg, ap);
          triggered.push(`autopost_${ap.id}_${hhmm}`);
        }
      }
    }

    // Also self-heal any overdue alarm task if needed
    const dueCount = this.listTasks().filter((t) => t.next_run_at <= Date.now() - 3000).length;
    if (dueCount > 0) {
      await this.processDueTasks(token);
    }

    return { ok: true, istMinute: minuteKey, triggered };
  }

  async saveAndRenderLoadedEditSession(token, chatId, userId, mergedLinks, snapshots) {
    const uniqueUrls = [];
    const seenUrls = new Set();
    for (const l of mergedLinks) {
      const k = `${String(l.chat_id).toLowerCase()}:${l.message_id}`;
      const snap = snapshots[k];
      if (snap && snap.ok) {
        for (const u of snap.urls || []) {
          if (!seenUrls.has(u)) {
            seenUrls.add(u);
            uniqueUrls.push(u);
          }
        }
      }
    }

    const sess = this.loadAdminSessions();
    delete sess.waitingState[String(userId)];
    sess.editSessions[String(userId)] = {
      links: mergedLinks,
      snapshots,
      unique_urls: uniqueUrls,
      selected_old_url: null,
      step_idx: 0,
      last_old: null,
      last_new: null
    };
    this.saveAdminSessions(sess);

    const readableCnt = Object.values(snapshots).filter((s) => s && s.ok).length;
    const lines = [`✏️ <b>Loaded ${mergedLinks.length} Post(s)</b> (Readable: ${readableCnt})\n`];

    for (let i = 0; i < Math.min(10, mergedLinks.length); i++) {
      const l = mergedLinks[i];
      const k = `${String(l.chat_id).toLowerCase()}:${l.message_id}`;
      const snap = snapshots[k];
      if (snap && snap.ok) {
        const kind = snap.is_media ? 'Media' : 'Text';
        const prev = (snap.text || '').split(/\s+/).join(' ').slice(0, 80) || '(no caption)';
        lines.push(`<b>${i + 1}.</b> <code>${escapeHtml(l.label)}</code> [${kind}]\n   ${escapeHtml(prev)}`);
      } else {
        lines.push(`<b>${i + 1}.</b> <code>${escapeHtml(l.label)}</code> ⚠️ Read failed (${escapeHtml((snap && snap.error) || 'unknown')})`);
      }
    }
    if (mergedLinks.length > 10) {
      lines.push(`<i>...aur ${mergedLinks.length - 10} aur posts</i>`);
    }

    if (uniqueUrls.length) {
      lines.push('\n🔗 <b>Posts me mile Links:</b>');
      uniqueUrls.slice(0, 5).forEach((u, idx) => {
        lines.push(`${idx + 1}. <code>${escapeHtml(u)}</code>`);
      });
    }

    const keyboard = [];
    uniqueUrls.slice(0, 5).forEach((u, idx) => {
      const shortU = u.length > 37 ? `${u.slice(0, 34)}...` : u;
      keyboard.push([{ text: `🔗 Replace: ${shortU}`, callback_data: `ep_pick_url_${idx}` }]);
    });
    keyboard.push([
      { text: '🔍 Find & Replace (old => new)', callback_data: 'ep_find_replace' },
      { text: '📝 Replace Full Text', callback_data: 'ep_full_text' }
    ]);
    if (mergedLinks.length > 1) {
      keyboard.push([{ text: '📋 Edit One-by-One', callback_data: 'ep_step_by_step' }]);
    }
    keyboard.push([
      { text: '➕ Add More Links', callback_data: 'ep_add_more' },
      { text: '❌ Cancel', callback_data: 'ep_cancel' }
    ]);

    await this.replyText(token, chatId, lines.join('\n'), {
      parse_mode: 'HTML',
      reply_markup: { inline_keyboard: keyboard }
    });
  }

  async loadEditSessionAndRender(token, chatId, userId, links, append = false) {
    if (!links.length) {
      await this.replyText(
        token,
        chatId,
        '⚠️ Koi valid Telegram post link nahi mila (Example: `https://t.me/channel/123` ya `https://t.me/c/123456/78`).',
        { parse_mode: 'Markdown' }
      );
      return;
    }

    const sess = this.loadAdminSessions();
    const existing = append ? sess.editSessions[String(userId)] : null;
    const mergedLinks = existing ? [...existing.links] : [];
    const seen = new Set(mergedLinks.map((l) => `${String(l.chat_id).toLowerCase()}:${l.message_id}`));
    for (const l of links) {
      const k = `${String(l.chat_id).toLowerCase()}:${l.message_id}`;
      if (!seen.has(k)) {
        seen.add(k);
        mergedLinks.push(l);
      }
    }
    const snapshots = existing ? { ...existing.snapshots } : {};

    if (mergedLinks.length > 10) {
      const notice = await this.replyText(token, chatId, `⏳ ${mergedLinks.length} posts read ho rahe hain, kripya wait karein...`);
      await this.upsertTask(`bulk_load:${userId}`, 'bulk_load', Date.now() + 20, {
        userId,
        chatId,
        links: mergedLinks,
        snapshots,
        idx: 0,
        noticeMsgId: notice && notice.ok ? notice.result.message_id : null
      });
      return;
    }

    for (const l of mergedLinks) {
      const k = `${String(l.chat_id).toLowerCase()}:${l.message_id}`;
      if (!snapshots[k]) {
        snapshots[k] = await fetchPostSnapshot(token, userId, l.chat_id, l.message_id);
      }
    }
    await this.saveAndRenderLoadedEditSession(token, chatId, userId, mergedLinks, snapshots);
  }

  async startGlobalLinkReplace(token, chatId, userId, cfg, oldLink, newLink) {
    const taskId = `replace:${userId}`;
    const existing = this.getTask(taskId);
    if (existing) {
      await this.replyText(token, chatId, '⏳ Ek full-channel scan already chal raha hai. Rokne ke liye /cancel bhejein.');
      return;
    }

    const statusMsg = await this.replyText(
      token,
      chatId,
      `🔎 <b>Poora channel scan start ho raha hai...</b>\n` +
      `• <b>1st (Existing):</b> <code>${escapeHtml(oldLink)}</code>\n` +
      `• <b>2nd (New):</b> <code>${escapeHtml(newLink)}</code>\n\n` +
      `<i>(Har channel ki #1 se latest post tak check hoga. Rokne ke liye /cancel)</i>`,
      { parse_mode: 'HTML' }
    );

    await this.upsertTask(taskId, 'replace', Date.now() + 20, {
      userId,
      chatId,
      statusMsgId: statusMsg && statusMsg.ok ? statusMsg.result.message_id : null,
      oldLink,
      newLink,
      phase: 'init_channels',
      channels: [],
      channelIdx: 0,
      channelsScanned: 0,
      currentChannel: null,
      pagesFetched: 0,
      postsScanned: 0,
      candidateQueue: [],
      candidateIdx: 0,
      updated: 0,
      unchanged: 0,
      skipped: 0,
      failed: 0,
      details: [],
      privateChannels: [],
      lastProgressAt: Date.now(),
      cancelled: false
    });
  }

  async runBulkReplace(token, chatId, userId, oldStr, newStr) {
    const sess = this.loadAdminSessions();
    const editSess = sess.editSessions[String(userId)];
    if (!editSess) {
      await this.replyText(token, chatId, '⚠️ Edit session expire ho gaya. Dubara `/editposts` run karein.', { parse_mode: 'Markdown' });
      return;
    }

    await this.upsertTask(`bulk_edit:${userId}`, 'bulk_edit', Date.now() + 20, {
      userId,
      chatId,
      mode: 'replace',
      oldStr,
      newStr,
      links: editSess.links,
      idx: 0,
      updated: 0,
      unchanged: 0,
      skipped: 0,
      failed: 0,
      report: []
    });
  }

  async runBulkFullEdit(token, chatId, userId, newText) {
    const sess = this.loadAdminSessions();
    const editSess = sess.editSessions[String(userId)];
    if (!editSess) {
      await this.replyText(token, chatId, '⚠️ Edit session expire ho gaya. Dubara `/editposts` run karein.', { parse_mode: 'Markdown' });
      return;
    }

    await this.upsertTask(`bulk_edit:${userId}`, 'bulk_edit', Date.now() + 20, {
      userId,
      chatId,
      mode: 'full',
      newText,
      links: editSess.links,
      idx: 0,
      updated: 0,
      unchanged: 0,
      skipped: 0,
      failed: 0,
      report: []
    });
  }

  async showStepPrompt(token, chatId, userId) {
    const sess = this.loadAdminSessions();
    const editSess = sess.editSessions[String(userId)];
    if (!editSess || editSess.step_idx >= editSess.links.length) {
      delete sess.waitingState[String(userId)];
      this.saveAdminSessions(sess);
      await this.replyText(token, chatId, '🎉 Sabhi selected posts complete ho gaye!');
      return;
    }

    const idx = editSess.step_idx;
    const total = editSess.links.length;
    const l = editSess.links[idx];
    const k = `${String(l.chat_id).toLowerCase()}:${l.message_id}`;
    const snap = editSess.snapshots[k] || {};

    const lines = [`📋 <b>Post ${idx + 1} / ${total}:</b> <code>${escapeHtml(l.label)}</code>\n`];
    if (snap.ok) {
      const prev = escapeHtml((snap.text || '').slice(0, 400) || '(no text/caption)');
      lines.push(`<b>Current:</b>\n<pre>${prev}</pre>`);
      const urls = snap.urls || [];
      if (urls.length === 1) {
        lines.push(`🔗 Found 1 link: <code>${escapeHtml(urls[0])}</code>`);
        lines.push('\nSirf <b>naya link</b> bhejein (auto-replace hoga), ya <code>old =&gt; new</code> likhein, ya poora naya text bhejein.');
      } else {
        lines.push('\n<code>old =&gt; new</code> likhein ya poora naya text/caption bhejein.');
      }
    } else {
      lines.push('⚠️ Purana text read nahi ho paya — poora naya text/caption bhejein.');
    }
    lines.push('<i>(Skip karne ke liye <code>skip</code> likhein, rokne ke liye /cancel)</i>');

    sess.waitingState[String(userId)] = 'waiting_for_editpost_step';
    this.saveAdminSessions(sess);
    await this.replyText(token, chatId, lines.join('\n'), { parse_mode: 'HTML' });
  }

  async renderAutopostList(token, chatId, cfg, editMsgId = null) {
    const autoPosts = cfg.auto_posts || [];
    const lines = ['📆 <b>Auto-Post Manager</b>\n'];
    const keyboard = [];

    if (!autoPosts.length) {
      lines.push('Abhi koi Auto-Post saved nahi hai.');
      lines.push('Neeche <b>➕ Add Auto-Post</b> dabayein ya <code>/autopost add</code> use karein.');
    } else {
      for (const ap of autoPosts) {
        const status = ap.is_active !== false ? '🟢 ACTIVE' : '🔴 PAUSED';
        const times = (ap.times && ap.times.length) ? ap.times.join(', ') : 'Manual Only';
        const prev = escapeHtml(postPreviewLabel(ap));
        lines.push(
          `<b>#${ap.id}. ${escapeHtml(ap.name || `Auto-Post #${ap.id}`)}</b> (${status})\n` +
          `• <b>Type:</b> <code>${escapeHtml(ap.type || 'text')}</code> | <b>IST:</b> <code>${escapeHtml(times)}</code>\n` +
          `• <b>Preview:</b> ${prev}\n`
        );
        keyboard.push([{ text: `⚙️ Manage #${ap.id} (${times})`, callback_data: `ap_manage_${ap.id}` }]);
      }
    }

    keyboard.push([{ text: '➕ Add New Auto-Post', callback_data: 'ap_add' }]);
    keyboard.push([{ text: '🔄 Refresh List', callback_data: 'ap_list' }]);
    const markup = { inline_keyboard: keyboard };

    if (editMsgId) {
      await this.editMsgText(token, chatId, editMsgId, lines.join('\n'), { parse_mode: 'HTML', reply_markup: markup });
    } else {
      await this.replyText(token, chatId, lines.join('\n'), { parse_mode: 'HTML', reply_markup: markup });
    }
  }

  async renderAutopostMenu(token, chatId, messageId, apId, cfg) {
    const ap = (cfg.auto_posts || []).find((a) => Number(a.id) === Number(apId));
    if (!ap) {
      await this.editMsgText(token, chatId, messageId, '❌ Auto-Post nahi mila.');
      return;
    }
    const status = ap.is_active !== false ? '🟢 ACTIVE' : '🔴 PAUSED';
    const times = (ap.times && ap.times.length) ? ap.times.join(', ') : 'Manual Only';
    const prev = escapeHtml(postPreviewLabel(ap, 140));
    const toggleLabel = ap.is_active !== false ? '⏸️ Pause' : '▶️ Resume';

    const text =
      `⚙️ <b>Auto-Post #${apId}</b>\n` +
      `━━━━━━━━━━━━━━━━━━━━━\n` +
      `• <b>Status:</b> ${status}\n` +
      `• <b>Type:</b> <code>${escapeHtml(ap.type || 'text')}</code>\n` +
      `• <b>Daily Times (IST):</b> <code>${escapeHtml(times)}</code>\n` +
      `• <b>Content:</b> ${prev}\n`;

    const keyboard = [
      [
        { text: '🚀 Send Now', callback_data: `ap_send_${apId}` },
        { text: toggleLabel, callback_data: `ap_toggle_${apId}` }
      ],
      [
        { text: '✏️ Edit Content', callback_data: `ap_edit_content_${apId}` },
        { text: '🔗 Replace Link', callback_data: `ap_edit_link_${apId}` }
      ],
      [
        { text: '⏰ Change Times', callback_data: `ap_edit_time_${apId}` },
        { text: '🗑️ Delete', callback_data: `ap_del_${apId}` }
      ],
      [{ text: '🔙 Back to Auto-Posts', callback_data: 'ap_list' }]
    ];

    await this.editMsgText(token, chatId, messageId, text, {
      parse_mode: 'HTML',
      reply_markup: { inline_keyboard: keyboard }
    });
  }

  async renderChannelsList(token, chatId, cfg, editMsgId = null) {
    const channels = cfg.channels || [];
    if (!channels.length) {
      await this.replyText(token, chatId, 'Koi channel configure nahi hai. `/addchannel` se naya channel jodein.', { parse_mode: 'Markdown' });
      return;
    }

    const lines = ['📋 **Configured Channels List:**\n'];
    const keyboard = [];
    channels.forEach((ch, i) => {
      const status = ch.is_active !== false ? '🟢 ACTIVE' : '🔴 PAUSED';
      const wr = ch.win_rate !== undefined && ch.win_rate !== null
        ? `${(Number(ch.win_rate) * 100).toFixed(0)}%`
        : '80% (Global)';
      const eff = getEffectiveChannelSettings(ch, cfg);
      const rMode = eff.randomRoundMode ? '🎲 Random 3-Digit' : '🎯 Manual';
      lines.push(
        `**${i + 1}. ${ch.name || 'Channel'}**\n` +
        `• ID: \`${ch.channel_id}\` | Status: ${status}\n` +
        `• Game: \`${ch.game_title || 'WINGO 30 SEC'}\`\n` +
        `• Current Round: \`${ch.current_round ?? 559}\` (${rMode})\n` +
        `• Win Rate: \`${wr}\`\n`
      );
      keyboard.push([{ text: `⚙️ Customize: ${(ch.name || 'Channel').slice(0, 18)}`, callback_data: `manage_ch_${i}` }]);
    });
    keyboard.push([{ text: '➕ Add New Channel', callback_data: 'btn_help_addchannel' }]);
    const markup = { inline_keyboard: keyboard };

    if (editMsgId) {
      await this.editMsgText(token, chatId, editMsgId, lines.join('\n'), { parse_mode: 'Markdown', reply_markup: markup });
    } else {
      await this.replyText(token, chatId, lines.join('\n'), { parse_mode: 'Markdown', reply_markup: markup });
    }
  }

  async renderChannelMenu(token, chatId, messageId, chIdx, cfg) {
    const channels = cfg.channels || [];
    if (chIdx >= channels.length) {
      await this.editMsgText(token, chatId, messageId, '❌ Channel nahi mila.');
      return;
    }
    const ch = channels[chIdx];
    const status = ch.is_active !== false ? '🟢 ACTIVE' : '🔴 PAUSED';
    const eff = getEffectiveChannelSettings(ch, cfg);
    const wr = ch.win_rate !== undefined && ch.win_rate !== null
      ? `${(Number(ch.win_rate) * 100).toFixed(0)}%`
      : '80% (Global Default)';
    const rndModeStr = ch.random_round_mode !== undefined && ch.random_round_mode !== null
      ? (ch.random_round_mode ? '🎲 Random 3-Digit ON (Custom)' : '🎯 Manual /setround (Custom)')
      : (eff.randomRoundMode ? '🎲 Random 3-Digit ON (Global)' : '🎯 Manual /setround (Global)');
    const customPre = ch.pre_post ? '✅ Custom Set' : '🌐 Global Default';
    const customEnd = ch.post_post ? '✅ Custom Set' : '🌐 Global Default';
    const customStk = ch.stickers ? '✅ Custom Set' : '🌐 Global Default';

    const text =
      `⚙️ **Channel Settings:** \`${ch.name}\`\n` +
      `━━━━━━━━━━━━━━━━━━━━━\n` +
      `• **Channel ID:** \`${ch.channel_id}\`\n` +
      `• **Status:** ${status}\n` +
      `• **Game Title:** \`${ch.game_title || 'WINGO 30 SEC'}\`\n` +
      `• **Current Round:** \`${ch.current_round ?? 559}\`\n` +
      `• **Round Mode:** ${rndModeStr}\n` +
      `• **Win Rate:** \`${wr}\`\n` +
      `• **Pre-Post (30m):** ${customPre}\n` +
      `• **End-Post:** ${customEnd}\n` +
      `• **Stickers:** ${customStk}\n` +
      `━━━━━━━━━━━━━━━━━━━━━\n` +
      `👇 *Neeche button se is channel ko customize karein:*`;

    const toggleText = ch.is_active !== false ? '⏸️ Pause Channel' : '▶️ Resume Channel';
    const rndBtnText = eff.randomRoundMode ? '🎲 Random 3-Digit: ON' : '🎯 Random 3-Digit: OFF';
    const keyboard = [
      [
        { text: '🎯 Set Round', callback_data: `ch_action_round_${chIdx}` },
        { text: rndBtnText, callback_data: `ch_action_random_${chIdx}` }
      ],
      [
        { text: '🎲 Set Win Rate', callback_data: `ch_action_winrate_${chIdx}` },
        { text: '🎮 Game Title', callback_data: `ch_action_game_${chIdx}` }
      ],
      [
        { text: '🚀 Run Session Now', callback_data: `ch_action_run_${chIdx}` },
        { text: toggleText, callback_data: `ch_action_toggle_${chIdx}` }
      ],
      [
        { text: '🔙 Back to Channels', callback_data: 'btn_list_channels' }
      ]
    ];

    await this.editMsgText(token, chatId, messageId, text, {
      parse_mode: 'Markdown',
      reply_markup: { inline_keyboard: keyboard }
    });
  }

  async sendStatusMessage(token, chatId, cfg) {
    const nowTs = Date.now();
    const randomGlobal = getGlobalRandomRoundMode(cfg);
    const lines = [
      '🤖 **WINGO Prediction Bot Live Status**\n',
      `🕒 **Bot Server Time (IST):** \`${formatIstPretty(nowTs, true)}\``,
      '🟢 **Status:** ONLINE & ACTIVE (Cloudflare 24/7)',
      `🎲 **Round Mode:** ${randomGlobal ? '`Random 3-Digit ON` (100–994, 6 rounds +1)' : '`Manual (/setround)`'}\n`
    ];

    const activeCh = (cfg.channels || []).filter((c) => c.is_active !== false);
    lines.push(`📢 **Active Channels (${activeCh.length}):**`);
    for (const c of activeCh) {
      lines.push(`• \`${c.name}\` (\`${c.channel_id}\`) | Round: \`${c.current_round}\``);
    }

    lines.push('\n⏰ **Daily Scheduled Sessions:**');
    const sessCfg = cfg.session_settings || {};
    const sessTimes = sessCfg.session_times || ['11:00', '23:00'];
    const offsetMins = Number(sessCfg.pre_post_minutes_before ?? 30);
    for (const t of sessTimes) {
      lines.push(`• 🎯 Session: \`${formatTime12h(t)}\` (Pre-post: ${offsetMins} min pehle)`);
    }

    const triggers = [];
    for (const t of sessTimes) {
      const pre = subtractMinutesHHMM(t, offsetMins);
      if (pre) {
        const tsPre = nextOccurrenceIstTs(pre, nowTs);
        if (tsPre) triggers.push({ name: `daily_prepost_${t.replace(':', '_')}`, ts: tsPre });
      }
      const tsSess = nextOccurrenceIstTs(t, nowTs);
      if (tsSess) triggers.push({ name: `daily_session_${t.replace(':', '_')}`, ts: tsSess });
    }
    for (const ap of cfg.auto_posts || []) {
      if (ap.is_active === false) continue;
      for (const t of ap.times || []) {
        const tsAp = nextOccurrenceIstTs(t, nowTs);
        if (tsAp) triggers.push({ name: `autopost_${ap.id}_${t.replace(':', '_')}`, ts: tsAp });
      }
    }
    triggers.sort((a, b) => a.ts - b.ts);

    lines.push('\n⏳ **Next Scheduled Triggers:**');
    if (triggers.length) {
      for (const tr of triggers.slice(0, 6)) {
        lines.push(`• \`${tr.name}\`: **${formatIstPretty(tr.ts, false)}**`);
      }
    } else {
      lines.push('• No jobs currently scheduled.');
    }

    const stk = cfg.stickers || {};
    const winStk = stk.win_sticker_id ? '✅ Custom Set' : '⚠️ Default';
    const lossStk = stk.loss_sticker_id ? '✅ Custom Set' : '⚠️ Default';
    lines.push(`\n🎨 **Stickers:** WIN: ${winStk} | LOSS: ${lossStk}`);

    await this.replyText(token, chatId, lines.join('\n'), {
      parse_mode: 'Markdown',
      reply_markup: {
        inline_keyboard: [[
          { text: '🚀 Start Session Now', callback_data: 'btn_start_session' },
          { text: '🔄 Refresh Status', callback_data: 'btn_status' }
        ]]
      }
    });
  }

  async sendPreviewMessage(token, chatId, cfg) {
    await this.replyText(token, chatId, '🔍 **1. Pre-Session Post (30 Min Pehle Jayega):**', { parse_mode: 'Markdown' });
    await sendCustomPost(token, chatId, cfg.pre_post);

    await this.replyText(token, chatId, '🔍 **2. Post-Session Post (Session Khatam Hone Ke Baad Jayega):**', { parse_mode: 'Markdown' });
    await sendCustomPost(token, chatId, cfg.post_post);

    const stk = cfg.stickers || {};
    await this.replyText(token, chatId, '🔍 **3. WIN Sticker (80% Chance):**', { parse_mode: 'Markdown' });
    if (stk.win_sticker_id) {
      const r = await tgCall(token, 'sendSticker', { chat_id: chatId, sticker: stk.win_sticker_id });
      if (!r.ok) await this.replyText(token, chatId, '⚠️ Win sticker ID invalid hai.');
    } else {
      await this.replyText(token, chatId, '*(Default text fallback set hai, abhi sticker save nahi kiya)*', { parse_mode: 'Markdown' });
    }

    await this.replyText(token, chatId, '🔍 **4. LOSS Sticker (20% Chance):**', { parse_mode: 'Markdown' });
    if (stk.loss_sticker_id) {
      const r = await tgCall(token, 'sendSticker', { chat_id: chatId, sticker: stk.loss_sticker_id });
      if (!r.ok) await this.replyText(token, chatId, '⚠️ Loss sticker ID invalid hai.');
    } else {
      await this.replyText(token, chatId, '*(Default text fallback set hai, abhi sticker save nahi kiya)*', { parse_mode: 'Markdown' });
    }
  }

  promptFirstLinkText() {
    return (
      '🔗 <b>Link Replace Mode (1st Link → 2nd Link):</b>\n\n' +
      '<b>1st Link bhejein</b> (Existing link jo abhi posts me hai):\n' +
      'Example: <code>https://shreewin23.site/#/register?invitationCode=123</code>\n\n' +
      '<i>(Tips: Aap ek saath dono links 2 lines par bhi bhej sakte hain, ' +
      'ya kisi specific post ke liye <code>https://t.me/channel/123</code> link bhi bhej sakte hain. Cancel: /cancel)</i>'
    );
  }

  async handleCommand(token, msg, cmdName, rawArgs, cfg) {
    const userId = msg.from && msg.from.id;
    const chatId = msg.chat && msg.chat.id;
    if (!userId || !chatId) return;

    if (cmdName === 'myid') {
      await this.replyText(token, chatId, `👤 Aapka Telegram User ID: \`${userId}\``, { parse_mode: 'Markdown' });
      return;
    }

    if (!this.isAdmin(userId, cfg)) {
      if (cmdName === 'start' || cmdName === 'admin') {
        await this.replyText(token, chatId, '⛔ Aap is bot ke admin nahi hain.');
      }
      return;
    }

    const args = rawArgs ? rawArgs.split(/\s+/).filter(Boolean) : [];
    const sess = this.loadAdminSessions();

    if (cmdName === 'start' || cmdName === 'admin') {
      const panel = buildAdminStartPanel(cfg);
      await this.replyText(token, chatId, panel.text, {
        parse_mode: 'Markdown',
        reply_markup: { inline_keyboard: panel.keyboard }
      });
      return;
    }

    if (cmdName === 'status' || cmdName === 'nextsession') {
      await this.sendStatusMessage(token, chatId, cfg);
      return;
    }

    if (cmdName === 'settimes' || cmdName === 'setschedule') {
      if (!args.length) {
        await this.replyText(
          token,
          chatId,
          '⚠️ Format: `/settimes <HH:MM> <HH:MM> ...`\n\n' +
          'Example: `/settimes 11:00 16:00 23:00`\n' +
          '*(24-hour format me dalein: 11:00 = 11 AM, 16:00 = 4 PM, 23:00 = 11 PM)*',
          { parse_mode: 'Markdown' }
        );
        return;
      }
      const { times, error } = parseTimesTokens(args);
      if (error) {
        await this.replyText(token, chatId, error, { parse_mode: 'Markdown' });
        return;
      }
      cfg.session_settings = cfg.session_settings || {};
      cfg.session_settings.session_times = times;
      this.saveConfig(cfg);
      await this.replyText(
        token,
        chatId,
        `✅ **Daily Session Timings update ho gayi hain!**\n\n` +
        `⏰ **New Times:** \`${times.join(', ')}\` (IST)\n` +
        `📢 Har session se **30 minutes pehle** automatically announcement post channel me jayega.\n\n` +
        `Check karne ke liye \`/status\` command dalein.`,
        { parse_mode: 'Markdown' }
      );
      return;
    }

    if (cmdName === 'help') {
      const helpText =
        '📖 **Admin Commands Guide**\n\n' +
        '1️⃣ **Auto-Posts & Link Replacement:**\n' +
        '• `/autopost` - Custom Auto-Posts add, schedule (IST), edit, ya send karein\n' +
        '• `/replacelink` ya `/editpost` - 1st link jis-jis post me ho sabko 2nd link se badlein\n' +
        '• `/editposts [t.me links...]` - Specific multiple posts ko ek saath edit karein\n\n' +
        '2️⃣ **Custom Posts & Stickers:**\n' +
        '• `/setprepost` - 30 minute pehle bhejne wala post set karein (Photo/Text/Forward)\n' +
        '• `/setpostpost` - Session khatam hone ke baad wala post set karein\n' +
        '• `/setwinsticker` - Win sticker set karein (reply karke ya send karke)\n' +
        '• `/setlosssticker` - Loss sticker set karein (reply karke ya send karke)\n' +
        '• `/preview` - Check karein ki kaisa post aur sticker save hai\n\n' +
        '3️⃣ **Session Controls:**\n' +
        '• `/startsession [channel_id]` - 6 rounds ka session abhi start karein\n' +
        '• `/sendprepost [channel_id]` - Pre-session post turant test bhejein\n' +
        '• `/sendpostpost [channel_id]` - End-session post turant test bhejein\n\n' +
        '4️⃣ **Channel & Round Management:**\n' +
        '• `/channels` - Configured channels list\n' +
        '• `/addchannel <channel_id> <starting_round> [name]` - Naya channel jodein\n' +
        '• `/delchannel <channel_id>` - Channel remove karein\n' +
        '• `/randomround [on|off]` - Har session me random 3-digit start (100–994, 6 rounds +1) ON/OFF karein\n' +
        '• `/setround <channel_id> <number>` - Round number reset/update karein\n' +
        '• `/pause <channel_id>` / `/resume <channel_id>`\n';
      await this.replyText(token, chatId, helpText, { parse_mode: 'Markdown' });
      return;
    }

    if (cmdName === 'preview') {
      await this.sendPreviewMessage(token, chatId, cfg);
      return;
    }

    if (cmdName === 'setprepost') {
      if (msg.reply_to_message) {
        cfg.pre_post = extractMessageData(msg.reply_to_message);
        this.saveConfig(cfg);
        await this.replyText(token, chatId, '✅ Replied message ko **PRE-SESSION POST** set kar diya gaya hai!', { parse_mode: 'Markdown' });
        return;
      }
      sess.waitingState[String(userId)] = 'waiting_for_prepost';
      this.saveAdminSessions(sess);
      await this.replyText(
        token,
        chatId,
        '📩 **Pre-Session Post Setup Mode ON:**\n\n' +
        'Ab aap jo bhi message (Text, Photo with caption, ya Forwarded message) yahan bhejenge, ' +
        'wo prediction shuru hone ke **30 minutes pehle** automatically channel me jayega.\n\n' +
        '*(Cancel karne ke liye /cancel likhein)*',
        { parse_mode: 'Markdown' }
      );
      return;
    }

    if (cmdName === 'setpostpost') {
      if (msg.reply_to_message) {
        cfg.post_post = extractMessageData(msg.reply_to_message);
        this.saveConfig(cfg);
        await this.replyText(token, chatId, '✅ Replied message ko **POST-SESSION POST** set kar diya gaya hai!', { parse_mode: 'Markdown' });
        return;
      }
      sess.waitingState[String(userId)] = 'waiting_for_postpost';
      this.saveAdminSessions(sess);
      await this.replyText(
        token,
        chatId,
        '📩 **Post-Session Post Setup Mode ON:**\n\n' +
        'Ab aap jo bhi message bhejenge, wo 6 rounds poore hone ke baad automatically channel me send hoga.\n\n' +
        '*(Cancel karne ke liye /cancel likhein)*',
        { parse_mode: 'Markdown' }
      );
      return;
    }

    if (cmdName === 'setwinsticker') {
      if (msg.reply_to_message && msg.reply_to_message.sticker) {
        cfg.stickers.win_sticker_id = msg.reply_to_message.sticker.file_id;
        this.saveConfig(cfg);
        await this.replyText(token, chatId, '✅ WIN Sticker successfully save ho gaya! (80% Win rate)', { parse_mode: 'Markdown' });
        return;
      }
      sess.waitingState[String(userId)] = 'waiting_for_winsticker';
      this.saveAdminSessions(sess);
      await this.replyText(token, chatId, '🎯 Kripya apna **WIN Sticker** yahan bhejein jise aap channel me bhejna chahte hain.\n*(Cancel ke liye /cancel)*', { parse_mode: 'Markdown' });
      return;
    }

    if (cmdName === 'setlosssticker') {
      if (msg.reply_to_message && msg.reply_to_message.sticker) {
        cfg.stickers.loss_sticker_id = msg.reply_to_message.sticker.file_id;
        this.saveConfig(cfg);
        await this.replyText(token, chatId, '✅ LOSS Sticker successfully save ho gaya! (20% Loss rate)', { parse_mode: 'Markdown' });
        return;
      }
      sess.waitingState[String(userId)] = 'waiting_for_losssticker';
      this.saveAdminSessions(sess);
      await this.replyText(token, chatId, '❌ Kripya apna **LOSS Sticker** yahan bhejein jise aap channel me bhejna chahte hain.\n*(Cancel ke liye /cancel)*', { parse_mode: 'Markdown' });
      return;
    }

    if (cmdName === 'cancel') {
      let hadState = Boolean(
        sess.waitingState[String(userId)] ||
        sess.autopostDraft[String(userId)] ||
        sess.editSessions[String(userId)]
      );
      delete sess.waitingState[String(userId)];
      delete sess.autopostDraft[String(userId)];
      delete sess.editSessions[String(userId)];
      this.saveAdminSessions(sess);

      const repTask = this.getTask(`replace:${userId}`);
      if (repTask) {
        repTask.state.cancelled = true;
        await this.upsertTask(repTask.task_id, repTask.kind, Date.now() + 20, repTask.state);
        hadState = true;
      }
      for (const tid of [`bulk_load:${userId}`, `bulk_edit:${userId}`]) {
        if (this.getTask(tid)) {
          await this.deleteTask(tid);
          hadState = true;
        }
      }

      await this.replyText(token, chatId, hadState ? '🚫 Active setup/scan cancel kar diya gaya.' : 'Koi active action nahi tha.');
      return;
    }

    if (cmdName === 'autopost' || cmdName === 'autoposts') {
      if (!args.length) {
        await this.renderAutopostList(token, chatId, cfg);
        return;
      }
      const sub = args[0].toLowerCase();
      if (sub === 'add') {
        let timesList = [];
        if (args.length >= 2) {
          const parsed = parseTimesTokens(args.slice(1));
          if (parsed.error) {
            await this.replyText(token, chatId, parsed.error, { parse_mode: 'Markdown' });
            return;
          }
          timesList = parsed.times;
        }

        if (msg.reply_to_message) {
          const postData = extractMessageData(msg.reply_to_message);
          if (timesList.length) {
            const nextId = Math.max(0, ...(cfg.auto_posts || []).map((a) => Number(a.id || 0))) + 1;
            cfg.auto_posts.push({
              id: nextId,
              name: `Auto-Post #${nextId}`,
              ...postData,
              times: timesList,
              channels: [],
              is_active: true
            });
            this.saveConfig(cfg);
            await this.replyText(token, chatId, `✅ Auto-Post **#${nextId}** save & schedule ho gaya (\`${timesList.join(', ')}\` IST)!`, { parse_mode: 'Markdown' });
          } else {
            sess.autopostDraft[String(userId)] = { mode: 'create', post_data: postData };
            sess.waitingState[String(userId)] = 'waiting_for_autopost_times';
            this.saveAdminSessions(sess);
            await this.replyText(token, chatId, '⏰ Ab daily IST timing bhejein (e.g. `14:00 20:00`) ya `skip` likhein (manual only).', { parse_mode: 'Markdown' });
          }
          return;
        }

        sess.autopostDraft[String(userId)] = { mode: 'create', times: timesList };
        sess.waitingState[String(userId)] = 'waiting_for_autopost_media';
        this.saveAdminSessions(sess);
        await this.replyText(
          token,
          chatId,
          '📩 **New Auto-Post Setup:**\nAb wo message (Text, Photo, Video, ya Sticker) bhejein ya forward karein jise Auto-Post karna hai.\n*(Cancel: /cancel)*',
          { parse_mode: 'Markdown' }
        );
        return;
      }

      if (args.length >= 2 && ['send', 'toggle', 'del', 'delete', 'time', 'times'].includes(sub)) {
        const apId = parseInt(args[1], 10);
        if (Number.isNaN(apId)) {
          await this.replyText(token, chatId, '⚠️ Valid Auto-Post ID dalein (e.g. `/autopost send 1`).', { parse_mode: 'Markdown' });
          return;
        }
        const ap = (cfg.auto_posts || []).find((a) => Number(a.id) === apId);
        if (!ap) {
          await this.replyText(token, chatId, `❌ Auto-Post \`#${apId}\` nahi mila.`, { parse_mode: 'Markdown' });
          return;
        }
        if (sub === 'send') {
          const sent = await this.broadcastAutopost(token, cfg, ap);
          if (!sent.length) {
            await this.replyText(token, chatId, '⚠️ Koi active channel me post send nahi ho paya.');
            return;
          }
          const linksTxt = sent.map((s) => `• ${escapeHtml(s.link)}`).join('\n');
          await this.replyText(token, chatId, `🚀 <b>Auto-Post #${apId} bhej diya gaya!</b>\n\n${linksTxt}`, { parse_mode: 'HTML' });
          return;
        }
        if (sub === 'toggle') {
          ap.is_active = ap.is_active === false;
          this.saveConfig(cfg);
          await this.replyText(token, chatId, `Auto-Post \`#${apId}\` ab **${ap.is_active ? 'ACTIVE 🟢' : 'PAUSED 🔴'}** hai.`, { parse_mode: 'Markdown' });
          return;
        }
        if (sub === 'del' || sub === 'delete') {
          cfg.auto_posts = cfg.auto_posts.filter((a) => Number(a.id) !== apId);
          this.saveConfig(cfg);
          await this.replyText(token, chatId, `🗑️ Auto-Post \`#${apId}\` delete kar diya gaya.`, { parse_mode: 'Markdown' });
          return;
        }
        if (sub === 'time' || sub === 'times') {
          if (args.length < 3) {
            await this.replyText(token, chatId, '⚠️ Format: `/autopost time <id> <HH:MM> [HH:MM]`', { parse_mode: 'Markdown' });
            return;
          }
          const { times, error } = parseTimesTokens(args.slice(2));
          if (error) {
            await this.replyText(token, chatId, error, { parse_mode: 'Markdown' });
            return;
          }
          ap.times = times;
          this.saveConfig(cfg);
          await this.replyText(token, chatId, `⏰ Auto-Post \`#${apId}\` ka time update ho gaya: \`${times.join(', ')}\` IST`, { parse_mode: 'Markdown' });
          return;
        }
      }

      await this.replyText(
        token,
        chatId,
        '📆 **Auto-Post Commands:**\n' +
        '• `/autopost` - List & manage panel\n' +
        '• `/autopost add [HH:MM ...]` - Naya auto-post add karein\n' +
        '• `/autopost send <id>` - Turant channels me bhejein\n' +
        '• `/autopost time <id> <HH:MM ...>` - Timing badlein\n' +
        '• `/autopost toggle <id>` - Pause / Resume\n' +
        '• `/autopost del <id>` - Delete karein',
        { parse_mode: 'Markdown' }
      );
      return;
    }

    if (['editpost', 'editlink', 'replacelink', 'editposts', 'editmultiposts', 'bulkedit'].includes(cmdName)) {
      const links = parseTelegramPostLinks(rawArgs);
      if (links.length === 1) {
        const cleaned = rawArgs.replace(links[0].url, '').trim();
        const [oldS, newS] = splitReplacePair(cleaned);
        if (oldS !== null) {
          const snap = await fetchPostSnapshot(token, userId, links[0].chat_id, links[0].message_id);
          if (!snap.ok) {
            await this.replyText(token, chatId, `❌ Post read nahi ho paya: ${snap.error}`);
            return;
          }
          const { text: newText, entities: newEntities, changed: textChanged } = replaceWithEntities(snap.text, snap.entities, oldS, newS);
          const { replyMarkup: newMarkup, changed: markupChanged } = replaceReplyMarkupUrls(snap.reply_markup, oldS, newS);
          if (!textChanged && !markupChanged) {
            await this.replyText(token, chatId, '⚠️ Is post me purana link/text nahi mila.');
            return;
          }
          const res = await applyPostEdit(token, links[0].chat_id, links[0].message_id, newText, {
            isMedia: snap.is_media,
            entities: newEntities,
            replyMarkup: snap.reply_markup ? newMarkup : null,
            markupOnly: markupChanged && !textChanged
          });
          if (res.ok) {
            await this.replyText(token, chatId, `✅ Post \`${links[0].label}\` update ho gaya (${res.note})!`, { parse_mode: 'Markdown' });
          } else {
            await this.replyText(token, chatId, `❌ Edit failed: ${res.error}`);
          }
          return;
        }
      }

      if (links.length) {
        await this.loadEditSessionAndRender(token, chatId, userId, links, false);
        return;
      }

      if (rawArgs) {
        const [oldS, newS] = splitReplacePair(rawArgs);
        if (oldS !== null) {
          await this.startGlobalLinkReplace(token, chatId, userId, cfg, oldS, newS);
          return;
        }
        let parts = rawArgs.split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
        if (parts.length < 2) parts = rawArgs.split(/\s+/).map((s) => s.trim()).filter(Boolean);
        if (parts.length === 2) {
          await this.startGlobalLinkReplace(token, chatId, userId, cfg, parts[0], parts[1]);
          return;
        }
        sess.editSessions[String(userId)] = { old_link: rawArgs };
        sess.waitingState[String(userId)] = 'waiting_for_global_new_link';
        this.saveAdminSessions(sess);
        await this.replyText(
          token,
          chatId,
          `✅ <b>1st Link (Existing):</b>\n<code>${escapeHtml(rawArgs)}</code>\n\n` +
          '🔗 Ab <b>2nd Link bhejein</b> (Naya / Changing link jo iski jagah sabhi posts me lagana hai):',
          { parse_mode: 'HTML' }
        );
        return;
      }

      delete sess.editSessions[String(userId)];
      sess.waitingState[String(userId)] = 'waiting_for_editpost_input';
      this.saveAdminSessions(sess);
      await this.replyText(token, chatId, this.promptFirstLinkText(), { parse_mode: 'HTML' });
      return;
    }

    if (cmdName === 'startsession') {
      const active = (cfg.channels || []).filter((c) => c.is_active !== false);
      if (!active.length) {
        await this.replyText(token, chatId, '⚠️ Koi active channel nahi mila. `/channels` check karein ya `/addchannel` karein.', { parse_mode: 'Markdown' });
        return;
      }
      let targets = active;
      if (args.length) {
        const matched = findChannel(active, args[0]);
        if (!matched) {
          await this.replyText(token, chatId, `❌ Channel \`${args[0]}\` list me nahi mila.`, { parse_mode: 'Markdown' });
          return;
        }
        targets = [matched];
      }
      for (const ch of targets) {
        const eff = getEffectiveChannelSettings(ch, cfg);
        const started = await this.startChannelSession(ch, cfg);
        const rangeInfo = eff.randomRoundMode
          ? `\n🎲 **Random 3-Digit Rounds:** \`${ch.current_round}\` → \`${ch.current_round + eff.roundsCount - 1}\``
          : '';
        await this.replyText(
          token,
          chatId,
          started
            ? `🚀 Channel \`${ch.channel_id}\` (${ch.name || 'VIP'}) me ${eff.roundsCount}-round session START ho raha hai...${rangeInfo}`
            : `⚠️ Channel \`${ch.channel_id}\` me session already chal raha hai.`,
          { parse_mode: 'Markdown' }
        );
      }
      return;
    }

    if (cmdName === 'sendprepost') {
      if (!(cfg.channels || []).length) {
        await this.replyText(token, chatId, '⚠️ Koi channel configure nahi hai.');
        return;
      }
      const ch = (args.length && findChannel(cfg.channels, args[0])) || cfg.channels[0];
      await sendCustomPost(token, ch.channel_id, cfg.pre_post, (c, m, u) => this.recordTrackedPost(c, m, u));
      await this.replyText(token, chatId, `📢 Pre-session post \`${ch.channel_id}\` me bhej diya gaya!`, { parse_mode: 'Markdown' });
      return;
    }

    if (cmdName === 'sendpostpost') {
      if (!(cfg.channels || []).length) {
        await this.replyText(token, chatId, '⚠️ Koi channel configure nahi hai.');
        return;
      }
      const ch = (args.length && findChannel(cfg.channels, args[0])) || cfg.channels[0];
      await sendCustomPost(token, ch.channel_id, cfg.post_post, (c, m, u) => this.recordTrackedPost(c, m, u));
      await this.replyText(token, chatId, `🏁 End-session post \`${ch.channel_id}\` me bhej diya gaya!`, { parse_mode: 'Markdown' });
      return;
    }

    if (cmdName === 'channels') {
      await this.renderChannelsList(token, chatId, cfg);
      return;
    }

    if (cmdName === 'addchannel') {
      if (!args.length) {
        await this.replyText(
          token,
          chatId,
          '⚠️ Format: `/addchannel <channel_id> [starting_round] [name]`\nExample: `/addchannel @my_channel 559 VIP Group`',
          { parse_mode: 'Markdown' }
        );
        return;
      }
      const channelId = args[0].trim();
      let roundNum = 559;
      if (args.length >= 2 && !Number.isNaN(parseInt(args[1], 10))) roundNum = parseInt(args[1], 10);
      const name = args.length >= 3 ? args.slice(2).join(' ') : `Channel (${channelId})`;

      const existing = findChannel(cfg.channels, channelId);
      if (existing) {
        existing.current_round = roundNum;
        existing.name = name;
        existing.is_active = true;
      } else {
        cfg.channels.push({
          channel_id: channelId,
          name,
          game_title: 'WINGO 30 SEC',
          interval_seconds: 30,
          current_round: roundNum,
          pattern_mode: 'smart',
          is_active: true
        });
      }
      this.saveConfig(cfg);
      await this.replyText(
        token,
        chatId,
        `✅ Channel successfully add ho gaya!\n\n` +
        `• **Channel:** \`${channelId}\`\n` +
        `• **Round Start:** ${roundNum}\n` +
        `• **Daily Schedule:** 11:00 AM & 11:00 PM (30 min pehle post) 🚀`,
        { parse_mode: 'Markdown' }
      );
      return;
    }

    if (cmdName === 'delchannel') {
      if (!args.length) {
        await this.replyText(token, chatId, '⚠️ Format: `/delchannel <channel_id>`', { parse_mode: 'Markdown' });
        return;
      }
      const channelId = args[0].trim();
      const ch = findChannel(cfg.channels, channelId);
      if (!ch) {
        await this.replyText(token, chatId, `❌ Channel \`${channelId}\` nahi mila.`, { parse_mode: 'Markdown' });
        return;
      }
      cfg.channels = cfg.channels.filter((c) => String(c.channel_id).trim().toLowerCase() !== channelId.toLowerCase());
      this.saveConfig(cfg);
      await this.replyText(token, chatId, `🗑️ Channel \`${channelId}\` remove kar diya gaya.`, { parse_mode: 'Markdown' });
      return;
    }

    if (cmdName === 'setround') {
      if (args.length < 2) {
        await this.replyText(token, chatId, '⚠️ Format: `/setround <channel_id> <round_number>`', { parse_mode: 'Markdown' });
        return;
      }
      const newRound = parseInt(args[1], 10);
      if (Number.isNaN(newRound)) {
        await this.replyText(token, chatId, '⚠️ Round number valid digit hona chahiye.');
        return;
      }
      const ch = findChannel(cfg.channels, args[0]);
      if (!ch) {
        await this.replyText(token, chatId, `❌ Channel \`${args[0]}\` nahi mila.`, { parse_mode: 'Markdown' });
        return;
      }
      ch.current_round = newRound;
      this.saveConfig(cfg);
      const eff = getEffectiveChannelSettings(ch, cfg);
      const modeNote = eff.randomRoundMode
        ? '\n\nℹ️ *Note: Abhi Random 3-Digit Mode ON hai (har session me naya 100–994 number lega). Fixed number se chalane ke liye `/randomround off` karein.*'
        : '';
      await this.replyText(token, chatId, `🎯 Channel \`${ch.name}\` ka round number set kar diya gaya: **${newRound}**${modeNote}`, { parse_mode: 'Markdown' });
      return;
    }

    if (cmdName === 'randomround' || cmdName === 'randomrounds') {
      if (!args.length) {
        const isOn = getGlobalRandomRoundMode(cfg);
        const chLines = (cfg.channels || []).map((c) => {
          const eff = getEffectiveChannelSettings(c, cfg);
          return `• \`${c.name}\` (\`${c.channel_id}\`): ${eff.randomRoundMode ? '🎲 ON' : '🎯 OFF'}`;
        });
        await this.replyText(
          token,
          chatId,
          `🎲 **Random 3-Digit Round Mode**\n\n` +
          `• **Global Status:** ${isOn ? '🟢 ON (100–994 se start, 6 rounds continuously +1)' : '🔴 OFF (Manual `/setround`)'}\n` +
          (chLines.length ? `\n**Channels:**\n${chLines.join('\n')}\n` : '\n') +
          `\n**Commands:**\n` +
          `• \`/randomround on\` ya \`/randomround off\` (Global)\n` +
          `• \`/randomround <channel_id> on|off|auto\` (Per-channel)`,
          {
            parse_mode: 'Markdown',
            reply_markup: {
              inline_keyboard: [[
                {
                  text: isOn ? '🔴 Global OFF Karein' : '🟢 Global ON Karein',
                  callback_data: 'btn_toggle_random_global'
                }
              ]]
            }
          }
        );
        return;
      }

      const firstLow = args[0].toLowerCase();
      if (['on', 'off', 'true', 'false', 'enable', 'disable'].includes(firstLow)) {
        const enabled = ['on', 'true', 'enable'].includes(firstLow);
        cfg.session_settings = cfg.session_settings || {};
        cfg.session_settings.random_round_mode = enabled;
        this.saveConfig(cfg);
        await this.replyText(
          token,
          chatId,
          enabled
            ? '🎲 **Random 3-Digit Mode ON!** Ab har session random 3-digit (`100–994`) se start hoke lagatar 6 rounds `+1` chalega.'
            : '🎯 **Random 3-Digit Mode OFF!** Ab sessions `/setround` ke number se chalenge.',
          { parse_mode: 'Markdown' }
        );
        return;
      }

      if (args.length >= 2) {
        const ch = findChannel(cfg.channels, args[0]);
        if (!ch) {
          await this.replyText(token, chatId, `❌ Channel \`${args[0]}\` nahi mila.`, { parse_mode: 'Markdown' });
          return;
        }
        const valLow = args[1].toLowerCase();
        if (valLow === 'auto' || valLow === 'global') {
          delete ch.random_round_mode;
          this.saveConfig(cfg);
          await this.replyText(token, chatId, `🌐 Channel \`${ch.name}\` ab Global Random Round setting use karega.`, { parse_mode: 'Markdown' });
          return;
        }
        if (['on', 'off', 'true', 'false'].includes(valLow)) {
          const enabled = ['on', 'true'].includes(valLow);
          ch.random_round_mode = enabled;
          this.saveConfig(cfg);
          await this.replyText(
            token,
            chatId,
            `${enabled ? '🎲' : '🎯'} Channel \`${ch.name}\` me Random 3-Digit Mode **${enabled ? 'ON' : 'OFF'}** kar diya gaya.`,
            { parse_mode: 'Markdown' }
          );
          return;
        }
      }

      await this.replyText(
        token,
        chatId,
        '⚠️ Format:\n• `/randomround on` ya `/randomround off`\n• `/randomround <channel_id> on|off|auto`',
        { parse_mode: 'Markdown' }
      );
      return;
    }

    if (cmdName === 'setwinrate') {
      if (args.length < 2) {
        await this.replyText(
          token,
          chatId,
          '⚠️ Format: `/setwinrate <channel_id> <percentage>`\nExample: `/setwinrate -1003808999105 85` (for 85% Win rate)',
          { parse_mode: 'Markdown' }
        );
        return;
      }
      const pct = Number(args[1].replace('%', '').trim());
      if (Number.isNaN(pct) || pct < 10 || pct > 100) {
        await this.replyText(token, chatId, '⚠️ Win rate 10% se 100% ke beech hona chahiye.');
        return;
      }
      const ch = findChannel(cfg.channels, args[0]);
      if (!ch) {
        await this.replyText(token, chatId, `❌ Channel \`${args[0]}\` nahi mila.`, { parse_mode: 'Markdown' });
        return;
      }
      ch.win_rate = pct / 100.0;
      this.saveConfig(cfg);
      await this.replyText(token, chatId, `🎲 Channel \`${ch.name}\` ka Win Rate set ho gaya: **${pct.toFixed(0)}%**!`, { parse_mode: 'Markdown' });
      return;
    }

    if (cmdName === 'setgametitle') {
      if (args.length < 2) {
        await this.replyText(
          token,
          chatId,
          '⚠️ Format: `/setgametitle <channel_id> <title>`\nExample: `/setgametitle -1003808999105 WINGO 1 MIN`',
          { parse_mode: 'Markdown' }
        );
        return;
      }
      const ch = findChannel(cfg.channels, args[0]);
      if (!ch) {
        await this.replyText(token, chatId, `❌ Channel \`${args[0]}\` nahi mila.`, { parse_mode: 'Markdown' });
        return;
      }
      const newTitle = args.slice(1).join(' ').trim();
      ch.game_title = newTitle;
      this.saveConfig(cfg);
      await this.replyText(token, chatId, `🎮 Channel \`${ch.name}\` ka Game Title update ho gaya: **${newTitle}**!`, { parse_mode: 'Markdown' });
      return;
    }

    if (cmdName === 'pause' || cmdName === 'resume') {
      if (!args.length) {
        await this.replyText(token, chatId, `⚠️ Format: \`/${cmdName} <channel_id>\``, { parse_mode: 'Markdown' });
        return;
      }
      const ch = findChannel(cfg.channels, args[0]);
      if (!ch) {
        await this.replyText(token, chatId, '❌ Channel nahi mila.');
        return;
      }
      ch.is_active = cmdName === 'resume';
      this.saveConfig(cfg);
      await this.replyText(
        token,
        chatId,
        cmdName === 'pause'
          ? `⏸️ Channel \`${ch.channel_id}\` pause kar diya gaya hai.`
          : `▶️ Channel \`${ch.channel_id}\` resume kar diya gaya hai.`,
        { parse_mode: 'Markdown' }
      );
    }
  }

  async handlePrivateMessage(token, msg, cfg) {
    const userId = msg.from && msg.from.id;
    const chatId = msg.chat && msg.chat.id;
    if (!userId || !chatId || !this.isAdmin(userId, cfg)) return;

    const sess = this.loadAdminSessions();
    const state = sess.waitingState[String(userId)];

    if (msg.sticker && !state) {
      sess.tempSticker[String(userId)] = msg.sticker.file_id;
      this.saveAdminSessions(sess);
      await this.replyText(token, chatId, '🎯 **Aapne Sticker bheja hai!**\nIse prediction result ke liye kaun sa sticker banana chahte hain?', {
        parse_mode: 'Markdown',
        reply_markup: {
          inline_keyboard: [[
            { text: '💚 Set as WIN Sticker (80%)', callback_data: 'set_sticker_win' },
            { text: '❤️ Set as LOSS Sticker (20%)', callback_data: 'set_sticker_loss' }
          ]]
        }
      });
      return;
    }

    if ((msg.photo || msg.video || msg.document || msg.animation || msg.text) && !state) {
      sess.tempPost[String(userId)] = extractMessageData(msg);
      this.saveAdminSessions(sess);
      await this.replyText(token, chatId, '📸 **Aapne Post bheja hai!**\nIse kahan lagana chahte hain?', {
        parse_mode: 'Markdown',
        reply_markup: {
          inline_keyboard: [
            [
              { text: '📢 Pre-Post (30 min pehle)', callback_data: 'set_post_pre' },
              { text: '🏁 End-Post (Session ke baad)', callback_data: 'set_post_end' }
            ],
            [{ text: '📆 Save as Auto-Post', callback_data: 'set_post_autopost' }]
          ]
        }
      });
      return;
    }

    if (!state) return;

    if (state === 'waiting_for_prepost') {
      cfg.pre_post = extractMessageData(msg);
      this.saveConfig(cfg);
      delete sess.waitingState[String(userId)];
      this.saveAdminSessions(sess);
      await this.replyText(token, chatId, '✅ **Pre-Session Post** successfully set ho gaya!\nYeh post har session se **30 minutes pehle** automatically channels me post hoga. 🚀', { parse_mode: 'Markdown' });
      return;
    }

    if (state === 'waiting_for_postpost') {
      cfg.post_post = extractMessageData(msg);
      this.saveConfig(cfg);
      delete sess.waitingState[String(userId)];
      this.saveAdminSessions(sess);
      await this.replyText(token, chatId, '✅ **Post-Session Post** successfully set ho gaya!\nYeh post 6 rounds poore hone ke baad channel me send hoga. 🎉', { parse_mode: 'Markdown' });
      return;
    }

    if (state === 'waiting_for_winsticker') {
      if (msg.sticker) {
        cfg.stickers.win_sticker_id = msg.sticker.file_id;
        this.saveConfig(cfg);
        delete sess.waitingState[String(userId)];
        this.saveAdminSessions(sess);
        await this.replyText(token, chatId, '✅ **WIN Sticker** save ho gaya! (80% Win rate applied) 💚', { parse_mode: 'Markdown' });
      } else {
        await this.replyText(token, chatId, '⚠️ Kripya valid Telegram sticker bhejein. (/cancel to abort)');
      }
      return;
    }

    if (state === 'waiting_for_losssticker') {
      if (msg.sticker) {
        cfg.stickers.loss_sticker_id = msg.sticker.file_id;
        this.saveConfig(cfg);
        delete sess.waitingState[String(userId)];
        this.saveAdminSessions(sess);
        await this.replyText(token, chatId, '✅ **LOSS Sticker** save ho gaya! (20% Loss rate applied) ❤️', { parse_mode: 'Markdown' });
      } else {
        await this.replyText(token, chatId, '⚠️ Kripya valid Telegram sticker bhejein. (/cancel to abort)');
      }
      return;
    }

    if (state === 'waiting_for_autopost_media') {
      const postData = extractMessageData(msg);
      const draft = sess.autopostDraft[String(userId)] || { mode: 'create' };
      const presetTimes = draft.times || [];
      if (presetTimes.length) {
        const nextId = Math.max(0, ...(cfg.auto_posts || []).map((a) => Number(a.id || 0))) + 1;
        cfg.auto_posts.push({
          id: nextId,
          name: `Auto-Post #${nextId}`,
          ...postData,
          times: presetTimes,
          channels: [],
          is_active: true
        });
        this.saveConfig(cfg);
        delete sess.waitingState[String(userId)];
        delete sess.autopostDraft[String(userId)];
        this.saveAdminSessions(sess);
        await this.replyText(token, chatId, `✅ Auto-Post **#${nextId}** save & schedule ho gaya (\`${presetTimes.join(', ')}\` IST)!`, { parse_mode: 'Markdown' });
      } else {
        draft.post_data = postData;
        sess.autopostDraft[String(userId)] = draft;
        sess.waitingState[String(userId)] = 'waiting_for_autopost_times';
        this.saveAdminSessions(sess);
        await this.replyText(
          token,
          chatId,
          '⏰ Ab is Auto-Post ka **daily IST time** bhejein (24-hour format):\nExample: `14:00 20:00` ya sirf `16:30`\n*(Agar sirf manual bhejna ho toh `skip` likhein)*',
          { parse_mode: 'Markdown' }
        );
      }
      return;
    }

    if (state === 'waiting_for_autopost_times') {
      const raw = (msg.text || '').trim();
      let timesList = [];
      if (raw.toLowerCase() !== 'skip') {
        const { times, error } = parseTimesTokens(raw.split(/\s+/));
        if (error) {
          await this.replyText(token, chatId, error, { parse_mode: 'Markdown' });
          return;
        }
        timesList = times;
      }

      const draft = sess.autopostDraft[String(userId)] || {};
      if (draft.mode === 'edit_time') {
        const ap = (cfg.auto_posts || []).find((a) => Number(a.id) === Number(draft.ap_id));
        delete sess.waitingState[String(userId)];
        delete sess.autopostDraft[String(userId)];
        this.saveAdminSessions(sess);
        if (!ap) {
          await this.replyText(token, chatId, '❌ Auto-Post nahi mila.');
          return;
        }
        ap.times = timesList;
        this.saveConfig(cfg);
        await this.replyText(token, chatId, `✅ Auto-Post \`#${draft.ap_id}\` ka time update ho gaya: \`${timesList.join(', ') || 'Manual Only'}\` IST`, { parse_mode: 'Markdown' });
      } else {
        if (!draft.post_data) {
          delete sess.waitingState[String(userId)];
          this.saveAdminSessions(sess);
          await this.replyText(token, chatId, '⚠️ Draft expire ho gaya. Dubara `/autopost add` karein.', { parse_mode: 'Markdown' });
          return;
        }
        const nextId = Math.max(0, ...(cfg.auto_posts || []).map((a) => Number(a.id || 0))) + 1;
        cfg.auto_posts.push({
          id: nextId,
          name: `Auto-Post #${nextId}`,
          ...draft.post_data,
          times: timesList,
          channels: [],
          is_active: true
        });
        this.saveConfig(cfg);
        delete sess.waitingState[String(userId)];
        delete sess.autopostDraft[String(userId)];
        this.saveAdminSessions(sess);
        await this.replyText(token, chatId, `✅ Auto-Post **#${nextId}** save ho gaya! Schedule: \`${timesList.join(', ') || 'Manual Only'}\` IST 🚀`, { parse_mode: 'Markdown' });
      }
      return;
    }

    if (state === 'waiting_for_autopost_edit_content') {
      const draft = sess.autopostDraft[String(userId)] || {};
      const ap = (cfg.auto_posts || []).find((a) => Number(a.id) === Number(draft.ap_id));
      delete sess.waitingState[String(userId)];
      delete sess.autopostDraft[String(userId)];
      this.saveAdminSessions(sess);
      if (!ap) {
        await this.replyText(token, chatId, '❌ Auto-Post nahi mila.');
        return;
      }
      const newData = extractMessageData(msg);
      ap.type = newData.type;
      ap.file_id = newData.file_id;
      ap.caption = newData.caption;
      ap.text = newData.text;
      this.saveConfig(cfg);
      await this.replyText(token, chatId, `✅ Auto-Post \`#${draft.ap_id}\` ka content update ho gaya!`, { parse_mode: 'Markdown' });
      return;
    }

    if (state === 'waiting_for_autopost_edit_link') {
      const draft = sess.autopostDraft[String(userId)] || {};
      const ap = (cfg.auto_posts || []).find((a) => Number(a.id) === Number(draft.ap_id));
      const raw = (msg.text || '').trim();
      if (!ap || !raw) {
        await this.replyText(token, chatId, '⚠️ Valid text/link bhejein (/cancel to abort).');
        return;
      }
      let [oldS, newS] = splitReplacePair(raw);
      if (oldS === null) {
        const urls = extractUrlsFromSnapshot(ap.text || ap.caption || '', []);
        if (urls.length === 1) {
          oldS = urls[0];
          newS = raw;
        } else {
          await this.replyText(token, chatId, '⚠️ Is post me ek se zyada ya 0 links hain. Format likhein: `purana_link => naya_link`', { parse_mode: 'Markdown' });
          return;
        }
      }
      let changed = false;
      for (const field of ['text', 'caption']) {
        if (typeof ap[field] === 'string' && ap[field].includes(oldS)) {
          ap[field] = ap[field].split(oldS).join(newS);
          changed = true;
        }
      }
      if (!changed) {
        await this.replyText(token, chatId, '⚠️ Auto-Post me purana link/text match nahi hua.');
        return;
      }
      this.saveConfig(cfg);
      delete sess.waitingState[String(userId)];
      delete sess.autopostDraft[String(userId)];
      this.saveAdminSessions(sess);
      await this.replyText(token, chatId, `✅ Auto-Post \`#${draft.ap_id}\` me link update ho gaya!`, { parse_mode: 'Markdown' });
      return;
    }

    if (state === 'waiting_for_editpost_input') {
      const raw = (msg.text || msg.caption || '').trim();
      const postRefs = extractPostRefsFromMessage(msg);
      if (postRefs.length) {
        await this.loadEditSessionAndRender(token, chatId, userId, postRefs, false);
        return;
      }

      const [oldS, newS] = splitReplacePair(raw);
      if (oldS !== null) {
        delete sess.waitingState[String(userId)];
        this.saveAdminSessions(sess);
        await this.startGlobalLinkReplace(token, chatId, userId, cfg, oldS, newS);
        return;
      }

      const lines = raw.split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
      if (lines.length === 2) {
        delete sess.waitingState[String(userId)];
        this.saveAdminSessions(sess);
        await this.startGlobalLinkReplace(token, chatId, userId, cfg, lines[0], lines[1]);
        return;
      }

      const tokens = raw.split(/\s+/).map((s) => s.trim()).filter(Boolean);
      if (tokens.length === 2) {
        delete sess.waitingState[String(userId)];
        this.saveAdminSessions(sess);
        await this.startGlobalLinkReplace(token, chatId, userId, cfg, tokens[0], tokens[1]);
        return;
      }

      if (!raw) {
        await this.replyText(token, chatId, '⚠️ Valid 1st link bhejein (/cancel to abort).');
        return;
      }

      sess.editSessions[String(userId)] = { old_link: raw };
      sess.waitingState[String(userId)] = 'waiting_for_global_new_link';
      this.saveAdminSessions(sess);
      await this.replyText(
        token,
        chatId,
        `✅ <b>1st Link (Existing):</b>\n<code>${escapeHtml(raw)}</code>\n\n` +
        '🔗 Ab <b>2nd Link bhejein</b> (Naya / Changing link jo 1st link ki jagah sabhi posts me lagana hai):',
        { parse_mode: 'HTML' }
      );
      return;
    }

    if (state === 'waiting_for_global_new_link') {
      const newLink = (msg.text || msg.caption || '').trim();
      const editSess = sess.editSessions[String(userId)] || {};
      const oldLink = editSess.old_link;
      if (!oldLink || !newLink) {
        await this.replyText(token, chatId, '⚠️ Valid 2nd link bhejein (/cancel to abort).');
        return;
      }
      delete sess.waitingState[String(userId)];
      this.saveAdminSessions(sess);
      await this.startGlobalLinkReplace(token, chatId, userId, cfg, oldLink, newLink);
      return;
    }

    if (state === 'waiting_for_editpost_links') {
      await this.loadEditSessionAndRender(token, chatId, userId, extractPostRefsFromMessage(msg), false);
      return;
    }

    if (state === 'waiting_for_editpost_add_links') {
      await this.loadEditSessionAndRender(token, chatId, userId, extractPostRefsFromMessage(msg), true);
      return;
    }

    if (state === 'waiting_for_editpost_new_url') {
      const newUrl = (msg.text || '').trim();
      const editSess = sess.editSessions[String(userId)] || {};
      const oldUrl = editSess.selected_old_url;
      if (!oldUrl || !newUrl) {
        await this.replyText(token, chatId, '⚠️ Valid naya link bhejein (/cancel to abort).');
        return;
      }
      delete sess.waitingState[String(userId)];
      this.saveAdminSessions(sess);
      await this.runBulkReplace(token, chatId, userId, oldUrl, newUrl);
      return;
    }

    if (state === 'waiting_for_editpost_find_replace') {
      const [oldS, newS] = splitReplacePair(msg.text || '');
      if (oldS === null) {
        await this.replyText(token, chatId, '⚠️ Format galat hai. Aise bhejein:\n`purana_link => naya_link`', { parse_mode: 'Markdown' });
        return;
      }
      delete sess.waitingState[String(userId)];
      this.saveAdminSessions(sess);
      await this.runBulkReplace(token, chatId, userId, oldS, newS);
      return;
    }

    if (state === 'waiting_for_editpost_full') {
      const newText = msg.text || msg.caption || '';
      if (!newText) {
        await this.replyText(token, chatId, '⚠️ Khali message send nahi ho sakta. Text/caption bhejein (/cancel).');
        return;
      }
      delete sess.waitingState[String(userId)];
      this.saveAdminSessions(sess);
      await this.runBulkFullEdit(token, chatId, userId, newText);
      return;
    }

    if (state === 'waiting_for_editpost_step') {
      const editSess = sess.editSessions[String(userId)];
      if (!editSess) {
        delete sess.waitingState[String(userId)];
        this.saveAdminSessions(sess);
        await this.replyText(token, chatId, '⚠️ Session expire ho gaya.');
        return;
      }
      const raw = (msg.text || msg.caption || '').trim();
      if (raw.toLowerCase() === 'skip') {
        editSess.step_idx += 1;
        this.saveAdminSessions(sess);
        await this.showStepPrompt(token, chatId, userId);
        return;
      }

      const l = editSess.links[editSess.step_idx];
      const k = `${String(l.chat_id).toLowerCase()}:${l.message_id}`;
      const snap = editSess.snapshots[k] || {};

      let newText = raw;
      let newEntities = null;
      let newMarkup = snap.reply_markup || null;
      let markupOnly = false;

      const [oldS, newS] = splitReplacePair(raw);
      if (oldS !== null && snap.ok) {
        const resTxt = replaceWithEntities(snap.text, snap.entities, oldS, newS);
        const resKb = replaceReplyMarkupUrls(snap.reply_markup, oldS, newS);
        if (!resTxt.changed && !resKb.changed) {
          await this.replyText(token, chatId, '⚠️ Is post me purana text match nahi hua. Dubara bhejein ya `skip` likhein.', { parse_mode: 'Markdown' });
          return;
        }
        newText = resTxt.text;
        newEntities = resTxt.entities;
        newMarkup = resKb.replyMarkup;
        markupOnly = resKb.changed && !resTxt.changed;
      } else if (snap.ok && (snap.urls || []).length === 1 && /^https?:\/\//i.test(raw) && !raw.includes(' ')) {
        const resTxt = replaceWithEntities(snap.text, snap.entities, snap.urls[0], raw);
        const resKb = replaceReplyMarkupUrls(snap.reply_markup, snap.urls[0], raw);
        newText = resTxt.text;
        newEntities = resTxt.entities;
        newMarkup = resKb.replyMarkup;
        markupOnly = resKb.changed && !resTxt.changed;
      }

      const res = await applyPostEdit(token, l.chat_id, l.message_id, newText, {
        isMedia: snap.ok ? snap.is_media : null,
        entities: newEntities,
        replyMarkup: snap.reply_markup ? newMarkup : null,
        markupOnly
      });
      if (res.ok) {
        if (snap.ok) {
          snap.text = newText;
          snap.entities = newEntities || [];
          snap.reply_markup = newMarkup;
          snap.urls = extractUrlsFromSnapshot(newText, snap.entities, newMarkup);
        }
        editSess.step_idx += 1;
        this.saveAdminSessions(sess);
        await this.replyText(token, chatId, `✅ Updated \`${l.label}\` (${res.note})!`, { parse_mode: 'Markdown' });
        await this.showStepPrompt(token, chatId, userId);
      } else {
        await this.replyText(token, chatId, `❌ Edit failed on \`${l.label}\`: ${res.error}\nDubara bhejein ya \`skip\` likhein.`, { parse_mode: 'Markdown' });
      }
    }
  }

  async handleCallbackQuery(token, query, cfg) {
    await tgCall(token, 'answerCallbackQuery', { callback_query_id: query.id }).catch(() => null);
    const userId = query.from && query.from.id;
    const msg = query.message;
    const chatId = msg && msg.chat && msg.chat.id;
    const messageId = msg && msg.message_id;
    if (!userId || !chatId) return;

    if (!this.isAdmin(userId, cfg)) {
      if (messageId) await this.editMsgText(token, chatId, messageId, '⛔ Unauthorized.');
      return;
    }

    const data = query.data || '';
    const sess = this.loadAdminSessions();

    if (data === 'btn_start_session') {
      const active = (cfg.channels || []).filter((c) => c.is_active !== false);
      if (!active.length) {
        await this.replyText(token, chatId, 'Pehle `/addchannel` karein.', { parse_mode: 'Markdown' });
        return;
      }
      for (const ch of active) {
        const eff = getEffectiveChannelSettings(ch, cfg);
        const started = await this.startChannelSession(ch, cfg);
        const rangeInfo = eff.randomRoundMode
          ? `\n🎲 **Random 3-Digit Rounds:** \`${ch.current_round}\` → \`${ch.current_round + eff.roundsCount - 1}\``
          : '';
        await this.replyText(
          token,
          chatId,
          started
            ? `🚀 Channel \`${ch.channel_id}\` (${ch.name || 'VIP'}) me ${eff.roundsCount}-round session START kiya ja raha hai...${rangeInfo}`
            : `⚠️ Channel \`${ch.channel_id}\` me session already chal raha hai.`,
          { parse_mode: 'Markdown' }
        );
      }
      return;
    }

    if (data === 'btn_send_prepost') {
      const active = (cfg.channels || []).filter((c) => c.is_active !== false);
      if (!active.length) {
        await this.replyText(token, chatId, 'Pehle channel add karein.');
        return;
      }
      for (const ch of active) {
        await sendCustomPost(token, ch.channel_id, cfg.pre_post, (c, m, u) => this.recordTrackedPost(c, m, u));
        await this.replyText(token, chatId, `📢 Pre-session post \`${ch.channel_id}\` me bhej diya gaya!`, { parse_mode: 'Markdown' });
      }
      return;
    }

    if (data === 'btn_autopost') {
      await this.renderAutopostList(token, chatId, cfg);
      return;
    }

    if (data === 'btn_editposts') {
      delete sess.editSessions[String(userId)];
      sess.waitingState[String(userId)] = 'waiting_for_editpost_input';
      this.saveAdminSessions(sess);
      await this.replyText(token, chatId, this.promptFirstLinkText(), { parse_mode: 'HTML' });
      return;
    }

    if (data === 'btn_preview') {
      await this.sendPreviewMessage(token, chatId, cfg);
      return;
    }

    if (data === 'btn_status') {
      await this.sendStatusMessage(token, chatId, cfg);
      return;
    }

    if (data === 'btn_list_channels') {
      await this.renderChannelsList(token, chatId, cfg, messageId);
      return;
    }

    if (data === 'btn_help_addchannel') {
      await this.replyText(token, chatId, 'Format: `/addchannel <channel_id> [starting_round] [name]`\nExample: `/addchannel @my_channel 700 VIP`', { parse_mode: 'Markdown' });
      return;
    }

    if (data === 'btn_pause_all') {
      for (const ch of cfg.channels || []) ch.is_active = false;
      this.saveConfig(cfg);
      await this.replyText(token, chatId, '⏸️ Sabhi channels pause kar diye gaye hain.');
      return;
    }

    if (data === 'btn_resume_all') {
      for (const ch of cfg.channels || []) ch.is_active = true;
      this.saveConfig(cfg);
      await this.replyText(token, chatId, '▶️ Sabhi channels resume kar diye gaye hain.');
      return;
    }

    if (data === 'btn_toggle_random_round') {
      const nextVal = !getGlobalRandomRoundMode(cfg);
      cfg.session_settings = cfg.session_settings || {};
      cfg.session_settings.random_round_mode = nextVal;
      this.saveConfig(cfg);
      const panel = buildAdminStartPanel(cfg);
      await this.editMsgText(token, chatId, messageId, panel.text, {
        parse_mode: 'Markdown',
        reply_markup: { inline_keyboard: panel.keyboard }
      });
      return;
    }

    if (data === 'btn_toggle_random_global') {
      const nextVal = !getGlobalRandomRoundMode(cfg);
      cfg.session_settings = cfg.session_settings || {};
      cfg.session_settings.random_round_mode = nextVal;
      this.saveConfig(cfg);
      await this.editMsgText(
        token,
        chatId,
        messageId,
        nextVal
          ? '🎲 **Random 3-Digit Mode: ON**\nHar session ab `100–994` random number se start hoke lagatar 6 rounds `+1` post karega.'
          : '🎯 **Random 3-Digit Mode: OFF**\nAb sessions `/setround` ke number se chalenge.',
        {
          parse_mode: 'Markdown',
          reply_markup: {
            inline_keyboard: [[
              {
                text: nextVal ? '🔴 Global OFF Karein' : '🟢 Global ON Karein',
                callback_data: 'btn_toggle_random_global'
              }
            ]]
          }
        }
      );
      return;
    }

    if (data === 'set_sticker_win') {
      const stkId = sess.tempSticker[String(userId)];
      if (stkId) {
        cfg.stickers.win_sticker_id = stkId;
        this.saveConfig(cfg);
        await this.editMsgText(token, chatId, messageId, '✅ Yeh sticker **WIN Sticker (80% Win Rate)** ke roop me save ho gaya! 💚', { parse_mode: 'Markdown' });
      } else {
        await this.editMsgText(token, chatId, messageId, '⚠️ Sticker cache expire ho gaya. Dubara sticker bhejein.');
      }
      return;
    }

    if (data === 'set_sticker_loss') {
      const stkId = sess.tempSticker[String(userId)];
      if (stkId) {
        cfg.stickers.loss_sticker_id = stkId;
        this.saveConfig(cfg);
        await this.editMsgText(token, chatId, messageId, '✅ Yeh sticker **LOSS Sticker (20% Loss Rate)** ke roop me save ho gaya! ❤️', { parse_mode: 'Markdown' });
      } else {
        await this.editMsgText(token, chatId, messageId, '⚠️ Sticker cache expire ho gaya. Dubara sticker bhejein.');
      }
      return;
    }

    if (data === 'set_post_pre') {
      const postData = sess.tempPost[String(userId)];
      if (postData) {
        cfg.pre_post = postData;
        this.saveConfig(cfg);
        await this.editMsgText(token, chatId, messageId, '✅ Yeh post **Pre-Session Announcement (30 min pehle)** set ho gaya! 📢', { parse_mode: 'Markdown' });
      } else {
        await this.editMsgText(token, chatId, messageId, '⚠️ Post cache expire ho gaya. Dubara post bhejein.');
      }
      return;
    }

    if (data === 'set_post_end') {
      const postData = sess.tempPost[String(userId)];
      if (postData) {
        cfg.post_post = postData;
        this.saveConfig(cfg);
        await this.editMsgText(token, chatId, messageId, '✅ Yeh post **End-Session Announcement (Session ke baad)** set ho gaya! 🏁', { parse_mode: 'Markdown' });
      } else {
        await this.editMsgText(token, chatId, messageId, '⚠️ Post cache expire ho gaya. Dubara post bhejein.');
      }
      return;
    }

    if (data === 'set_post_autopost') {
      const postData = sess.tempPost[String(userId)];
      if (postData) {
        sess.autopostDraft[String(userId)] = { mode: 'create', post_data: postData };
        sess.waitingState[String(userId)] = 'waiting_for_autopost_times';
        this.saveAdminSessions(sess);
        await this.editMsgText(
          token,
          chatId,
          messageId,
          '⏰ Ab is Auto-Post ka **daily IST time** bhejein (e.g. `14:00 20:00`) ya `skip` likhein (manual only).',
          { parse_mode: 'Markdown' }
        );
      } else {
        await this.editMsgText(token, chatId, messageId, '⚠️ Post cache expire ho gaya. Dubara post bhejein.');
      }
      return;
    }

    if (data === 'ap_list') {
      await this.renderAutopostList(token, chatId, cfg, messageId);
      return;
    }

    if (data === 'ap_add') {
      sess.autopostDraft[String(userId)] = { mode: 'create' };
      sess.waitingState[String(userId)] = 'waiting_for_autopost_media';
      this.saveAdminSessions(sess);
      await this.replyText(token, chatId, '📩 **New Auto-Post:**\nText, Photo, Video, ya Sticker yahan bhejein/forward karein.\n*(Cancel: /cancel)*', { parse_mode: 'Markdown' });
      return;
    }

    if (data.startsWith('ap_manage_')) {
      const apId = parseInt(data.split('_')[2], 10);
      await this.renderAutopostMenu(token, chatId, messageId, apId, cfg);
      return;
    }

    if (data.startsWith('ap_send_')) {
      const apId = parseInt(data.split('_')[2], 10);
      const ap = (cfg.auto_posts || []).find((a) => Number(a.id) === apId);
      if (!ap) {
        await this.editMsgText(token, chatId, messageId, '❌ Auto-Post nahi mila.');
        return;
      }
      const sent = await this.broadcastAutopost(token, cfg, ap);
      const linksTxt = sent.map((s) => `• ${escapeHtml(s.link)}`).join('\n') || 'Koi active channel nahi mila.';
      await this.replyText(token, chatId, `🚀 <b>Auto-Post #${apId} Sent:</b>\n\n${linksTxt}`, { parse_mode: 'HTML' });
      return;
    }

    if (data.startsWith('ap_toggle_')) {
      const apId = parseInt(data.split('_')[2], 10);
      const ap = (cfg.auto_posts || []).find((a) => Number(a.id) === apId);
      if (ap) {
        ap.is_active = ap.is_active === false;
        this.saveConfig(cfg);
        await this.renderAutopostMenu(token, chatId, messageId, apId, cfg);
      }
      return;
    }

    if (data.startsWith('ap_del_')) {
      const apId = parseInt(data.split('_')[2], 10);
      cfg.auto_posts = (cfg.auto_posts || []).filter((a) => Number(a.id) !== apId);
      this.saveConfig(cfg);
      await this.renderAutopostList(token, chatId, cfg, messageId);
      return;
    }

    if (data.startsWith('ap_edit_content_')) {
      const apId = parseInt(data.split('_')[3], 10);
      sess.autopostDraft[String(userId)] = { mode: 'edit_content', ap_id: apId };
      sess.waitingState[String(userId)] = 'waiting_for_autopost_edit_content';
      this.saveAdminSessions(sess);
      await this.replyText(token, chatId, `✏️ Auto-Post \`#${apId}\` ke liye naya message/photo/video bhejein (/cancel).`, { parse_mode: 'Markdown' });
      return;
    }

    if (data.startsWith('ap_edit_link_')) {
      const apId = parseInt(data.split('_')[3], 10);
      sess.autopostDraft[String(userId)] = { mode: 'edit_link', ap_id: apId };
      sess.waitingState[String(userId)] = 'waiting_for_autopost_edit_link';
      this.saveAdminSessions(sess);
      await this.replyText(
        token,
        chatId,
        `🔗 Auto-Post \`#${apId}\` ka link replace karne ke liye:\nNaya link bhejein (agar 1 link hai), ya \`purana => naya\` likhein. (/cancel)`,
        { parse_mode: 'Markdown' }
      );
      return;
    }

    if (data.startsWith('ap_edit_time_')) {
      const apId = parseInt(data.split('_')[3], 10);
      sess.autopostDraft[String(userId)] = { mode: 'edit_time', ap_id: apId };
      sess.waitingState[String(userId)] = 'waiting_for_autopost_times';
      this.saveAdminSessions(sess);
      await this.replyText(token, chatId, `⏰ Auto-Post \`#${apId}\` ke liye naya IST time bhejein (e.g. \`14:00 20:00\` ya \`skip\`).`, { parse_mode: 'Markdown' });
      return;
    }

    if (data.startsWith('ep_pick_url_')) {
      const idx = parseInt(data.split('_')[3], 10);
      const editSess = sess.editSessions[String(userId)];
      if (!editSess || idx >= (editSess.unique_urls || []).length) {
        await this.replyText(token, chatId, '⚠️ Session expire ho gaya. Dubara `/editposts` run karein.', { parse_mode: 'Markdown' });
        return;
      }
      const oldUrl = editSess.unique_urls[idx];
      editSess.selected_old_url = oldUrl;
      sess.waitingState[String(userId)] = 'waiting_for_editpost_new_url';
      this.saveAdminSessions(sess);
      await this.replyText(
        token,
        chatId,
        `🔗 <b>Old Link:</b>\n<code>${escapeHtml(oldUrl)}</code>\n\nAb <b>naya link</b> bhejein (ye sabhi selected posts me replace ho jaayega):`,
        { parse_mode: 'HTML' }
      );
      return;
    }

    if (data === 'ep_find_replace') {
      if (!sess.editSessions[String(userId)]) {
        await this.replyText(token, chatId, '⚠️ Session expire ho gaya. Dubara `/editposts` run karein.', { parse_mode: 'Markdown' });
        return;
      }
      sess.waitingState[String(userId)] = 'waiting_for_editpost_find_replace';
      this.saveAdminSessions(sess);
      await this.replyText(token, chatId, '🔍 Replace karne ke liye format bhejein:\n`purana_link_ya_text => naya_link_ya_text`\n\n(/cancel to abort)', { parse_mode: 'Markdown' });
      return;
    }

    if (data === 'ep_full_text') {
      if (!sess.editSessions[String(userId)]) {
        await this.replyText(token, chatId, '⚠️ Session expire ho gaya. Dubara `/editposts` run karein.', { parse_mode: 'Markdown' });
        return;
      }
      sess.waitingState[String(userId)] = 'waiting_for_editpost_full';
      this.saveAdminSessions(sess);
      await this.replyText(token, chatId, '📝 Sabhi selected posts par lagane ke liye poora naya text/caption bhejein (/cancel).');
      return;
    }

    if (data === 'ep_step_by_step') {
      const editSess = sess.editSessions[String(userId)];
      if (!editSess) {
        await this.replyText(token, chatId, '⚠️ Session expire ho gaya.');
        return;
      }
      editSess.step_idx = 0;
      this.saveAdminSessions(sess);
      await this.showStepPrompt(token, chatId, userId);
      return;
    }

    if (data === 'ep_add_more') {
      sess.waitingState[String(userId)] = sess.editSessions[String(userId)]
        ? 'waiting_for_editpost_add_links'
        : 'waiting_for_editpost_links';
      this.saveAdminSessions(sess);
      await this.replyText(token, chatId, '➕ Aur Telegram post links bhejein (ek ya multiple):');
      return;
    }

    if (data === 'ep_sync_saved') {
      const editSess = sess.editSessions[String(userId)] || {};
      if (!editSess.last_old) {
        await this.replyText(token, chatId, '⚠️ Koi recent replacement nahi mila.');
        return;
      }
      const count = replaceInSavedConfigPosts(cfg, editSess.last_old, editSess.last_new);
      this.saveConfig(cfg);
      await this.replyText(token, chatId, `✅ ${count} saved bot post(s) (Pre-Post / Auto-Posts) me bhi link update kar diya gaya!`);
      return;
    }

    if (data === 'ep_cancel') {
      delete sess.waitingState[String(userId)];
      delete sess.editSessions[String(userId)];
      this.saveAdminSessions(sess);
      await this.editMsgText(token, chatId, messageId, '✅ Edit session close kar diya gaya.');
      return;
    }

    if (data.startsWith('manage_ch_')) {
      const chIdx = parseInt(data.split('_')[2], 10);
      await this.renderChannelMenu(token, chatId, messageId, chIdx, cfg);
      return;
    }

    if (data.startsWith('ch_action_toggle_')) {
      const chIdx = parseInt(data.split('_')[3], 10);
      if (chIdx < (cfg.channels || []).length) {
        cfg.channels[chIdx].is_active = cfg.channels[chIdx].is_active === false;
        this.saveConfig(cfg);
        await this.renderChannelMenu(token, chatId, messageId, chIdx, cfg);
      }
      return;
    }

    if (data.startsWith('ch_action_run_')) {
      const chIdx = parseInt(data.split('_')[3], 10);
      if (chIdx < (cfg.channels || []).length) {
        const ch = cfg.channels[chIdx];
        const eff = getEffectiveChannelSettings(ch, cfg);
        const started = await this.startChannelSession(ch, cfg);
        const rangeInfo = eff.randomRoundMode
          ? `\n🎲 **Random 3-Digit Rounds:** \`${ch.current_round}\` → \`${ch.current_round + eff.roundsCount - 1}\``
          : '';
        await this.replyText(
          token,
          chatId,
          started
            ? `🚀 Channel \`${ch.name}\` (${ch.channel_id}) me session START ho gaya!${rangeInfo}`
            : `⚠️ Channel \`${ch.name}\` me session already chal raha hai.`,
          { parse_mode: 'Markdown' }
        );
      }
      return;
    }

    if (data.startsWith('ch_action_random_')) {
      const chIdx = parseInt(data.split('_')[3], 10);
      if (chIdx < (cfg.channels || []).length) {
        const ch = cfg.channels[chIdx];
        const eff = getEffectiveChannelSettings(ch, cfg);
        ch.random_round_mode = !eff.randomRoundMode;
        this.saveConfig(cfg);
        await this.renderChannelMenu(token, chatId, messageId, chIdx, cfg);
      }
      return;
    }

    if (data.startsWith('ch_action_round_')) {
      const chIdx = parseInt(data.split('_')[3], 10);
      const ch = (cfg.channels || [])[chIdx];
      if (ch) {
        await this.replyText(
          token,
          chatId,
          `🎯 **Round Number Badlna:**\n\nCommand likhein:\n\`/setround ${ch.channel_id} <new_round>\`\n\nExample: \`/setround ${ch.channel_id} 655\``,
          { parse_mode: 'Markdown' }
        );
      }
      return;
    }

    if (data.startsWith('ch_action_winrate_')) {
      const chIdx = parseInt(data.split('_')[3], 10);
      const ch = (cfg.channels || [])[chIdx];
      if (ch) {
        await this.editMsgText(
          token,
          chatId,
          messageId,
          `🎲 **Select Win Rate for:** \`${ch.name}\`\nKripya niche diye options me se choose karein ya command se set karein:\n\`/setwinrate ${ch.channel_id} 85\``,
          {
            parse_mode: 'Markdown',
            reply_markup: {
              inline_keyboard: [
                [70, 75, 80, 85, 90].map((p) => ({ text: `${p}%`, callback_data: `ch_set_wr_${chIdx}_${p}` })),
                [{ text: '🔙 Back to Channel', callback_data: `manage_ch_${chIdx}` }]
              ]
            }
          }
        );
      }
      return;
    }

    if (data.startsWith('ch_set_wr_')) {
      const parts = data.split('_');
      const chIdx = parseInt(parts[3], 10);
      const pct = parseInt(parts[4], 10);
      if (chIdx < (cfg.channels || []).length) {
        cfg.channels[chIdx].win_rate = pct / 100.0;
        this.saveConfig(cfg);
        await this.renderChannelMenu(token, chatId, messageId, chIdx, cfg);
      }
      return;
    }

    if (data.startsWith('ch_action_game_')) {
      const chIdx = parseInt(data.split('_')[3], 10);
      const ch = (cfg.channels || [])[chIdx];
      if (ch) {
        await this.replyText(
          token,
          chatId,
          `🎮 **Game Title Badlna:**\n\nCommand likhein:\n\`/setgametitle ${ch.channel_id} <title>\`\n\nExample:\n\`/setgametitle ${ch.channel_id} WINGO 1 MIN\``,
          { parse_mode: 'Markdown' }
        );
      }
    }
  }

  async handleUpdate(update) {
    const token = this.env.BOT_TOKEN;
    if (!token || !update) return;

    const post = update.channel_post || update.edited_channel_post;
    if (post && post.chat) {
      const txt = post.caption || post.text || '';
      const ents = post.caption_entities || post.entities || [];
      const urls = extractUrlsFromSnapshot(txt, ents, post.reply_markup || null);
      this.recordTrackedPost(post.chat.id, post.message_id, urls);
      if (post.chat.username) {
        this.recordTrackedPost(`@${post.chat.username}`, post.message_id, urls);
      }
      return;
    }

    const cfg = this.loadConfig();

    if (update.callback_query) {
      await this.handleCallbackQuery(token, update.callback_query, cfg);
      return;
    }

    const msg = update.message;
    if (!msg || !msg.chat) return;
    if (msg.chat.type !== 'private') return;

    const text = msg.text || '';
    if (text.startsWith('/')) {
      const firstLine = text.trim();
      const firstSpace = firstLine.search(/\s/);
      const cmdToken = (firstSpace === -1 ? firstLine : firstLine.slice(0, firstSpace)).slice(1);
      const cmdName = cmdToken.split('@')[0].toLowerCase();
      const rawArgs = firstSpace === -1 ? '' : firstLine.slice(firstSpace + 1).trim();
      await this.handleCommand(token, msg, cmdName, rawArgs, cfg);
      return;
    }

    await this.handlePrivateMessage(token, msg, cfg);
  }

  async fetch(request) {
    const url = new URL(request.url);

    if (url.pathname === '/internal/health') {
      const cfg = this.loadConfig();
      const tasks = this.listTasks().map((t) => ({ id: t.task_id, kind: t.kind, nextRunAt: t.next_run_at }));
      return new Response(JSON.stringify({
        ok: true,
        runtime: 'cloudflare-workers-do',
        istTime: formatIstPretty(Date.now(), true),
        activeChannels: (cfg.channels || []).filter((c) => c.is_active !== false).length,
        scheduledTimes: (cfg.session_settings && cfg.session_settings.session_times) || [],
        autoPostsCount: (cfg.auto_posts || []).length,
        activeTasks: tasks
      }), {
        status: 200,
        headers: { 'Content-Type': 'application/json; charset=utf-8' }
      });
    }

    if (url.pathname === '/internal/cron') {
      const body = await request.json().catch(() => ({}));
      const res = await this.handleCron(body.ts || Date.now());
      return new Response(JSON.stringify(res), {
        status: 200,
        headers: { 'Content-Type': 'application/json; charset=utf-8' }
      });
    }

    if (url.pathname === '/internal/webhook') {
      const update = await request.json().catch(() => null);
      if (update) {
        await this.handleUpdate(update);
      }
      return new Response('OK', { status: 200 });
    }

    return new Response('Not Found', { status: 404 });
  }
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);

    if (url.pathname === '/' && (request.method === 'GET' || request.method === 'HEAD')) {
      return new Response(request.method === 'HEAD' ? null : 'WINGO 30 SEC Prediction Bot is Running 24/7 on Cloudflare!', {
        status: 200,
        headers: { 'Content-Type': 'text/plain; charset=utf-8' }
      });
    }

    if (url.pathname === '/health' && request.method === 'GET') {
      const stub = env.WINGO_DO.get(env.WINGO_DO.idFromName('main'));
      return await stub.fetch(new Request('https://do/internal/health', { method: 'GET' }));
    }

    if (url.pathname === '/webhook' && request.method === 'POST') {
      if (env.WEBHOOK_SECRET) {
        const provided = request.headers.get('X-Telegram-Bot-Api-Secret-Token');
        if (provided !== env.WEBHOOK_SECRET) {
          return new Response('Forbidden', { status: 403 });
        }
      }
      const rawBody = await request.text();
      const stub = env.WINGO_DO.get(env.WINGO_DO.idFromName('main'));
      return await stub.fetch(new Request('https://do/internal/webhook', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: rawBody
      }));
    }

    return new Response('Not Found', { status: 404 });
  },

  async scheduled(event, env, ctx) {
    const stub = env.WINGO_DO.get(env.WINGO_DO.idFromName('main'));
    ctx.waitUntil(
      stub.fetch(new Request('https://do/internal/cron', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ts: event.scheduledTime || Date.now() })
      }))
    );
  }
};
