export function generateRandom3DigitStart(roundsCount = 6) {
  const count = Math.max(1, Math.min(900, Number(roundsCount) || 6));
  const minStart = 100;
  // Keep all sequential (+1) rounds inside 3-digit bounds (<= 999) when possible.
  const maxStart = Math.max(minStart, 1000 - count);
  return minStart + Math.floor(Math.random() * (maxStart - minStart + 1));
}

export function createInitialChannelState() {
  return {
    last_size: 'BIG',
    last_color: 'GREEN',
    streak_count: 0,
    current_pattern: 'dragon',
    pattern_step: 0
  };
}

export function generatePredictionValues(state, mode = 'smart') {
  const lastSize = state.last_size || 'BIG';
  const streak = Number(state.streak_count || 0);
  const step = Number(state.pattern_step || 0);

  let nextSize;
  if (mode === 'alternate') {
    nextSize = lastSize === 'BIG' ? 'SMALL' : 'BIG';
  } else if (mode === 'dragon') {
    const dragonTarget = 3 + Math.floor(Math.random() * 4);
    nextSize = streak < dragonTarget ? lastSize : (lastSize === 'BIG' ? 'SMALL' : 'BIG');
  } else if (mode === 'double') {
    nextSize = step % 2 === 0 ? lastSize : (lastSize === 'BIG' ? 'SMALL' : 'BIG');
  } else {
    const randVal = Math.random();
    if (streak < 3 && randVal < 0.65) {
      nextSize = lastSize;
    } else if (streak >= 4) {
      nextSize = lastSize === 'BIG' ? 'SMALL' : 'BIG';
    } else {
      nextSize = Math.random() < 0.5 ? 'BIG' : 'SMALL';
    }
  }

  if (nextSize === lastSize) {
    state.streak_count = streak + 1;
  } else {
    state.streak_count = 1;
  }
  state.pattern_step = step + 1;
  state.last_size = nextSize;

  const nextColor = Math.random() < 0.5 ? 'GREEN' : 'RED';
  state.last_color = nextColor;

  const sizeDisplay = nextSize === 'BIG' ? 'BIGGG' : 'SMALLL';
  const emoji = nextColor === 'GREEN' ? '💚' : '❤️';

  return { sizeDisplay, nextColor, emoji };
}

export function toBoldSans(value) {
  return String(value ?? '').replace(/[A-Za-z0-9]/g, (ch) => {
    const code = ch.charCodeAt(0);
    if (code >= 65 && code <= 90) return String.fromCodePoint(0x1D5D4 + (code - 65));
    if (code >= 97 && code <= 122) return String.fromCodePoint(0x1D5EE + (code - 97));
    return String.fromCodePoint(0x1D7EC + (code - 48));
  });
}

export function formatPredictionMessage(channelCfg, patternStates) {
  const cid = String(channelCfg.channel_id);
  if (!patternStates[cid]) {
    patternStates[cid] = createInitialChannelState();
  }
  const state = patternStates[cid];
  const currentRound = Number(channelCfg.current_round ?? 500);
  const patternMode = channelCfg.pattern_mode || 'smart';
  const { nextColor } = generatePredictionValues(state, patternMode);
  const colorEmoji = nextColor === 'GREEN' ? '🟢' : '🔴';

  const rawTitle = String(channelCfg.game_title || '').trim();
  const cleanTitle = (!rawTitle || rawTitle.toUpperCase() === 'WINGO 30 SEC')
    ? 'WINGO 30S VIP'
    : rawTitle.replace(/[*_`[]/g, '').toUpperCase();
  const headerBold = toBoldSans(cleanTitle);
  const boldRound = toBoldSans(currentRound);
  const betSide = state.last_size === 'SMALL' ? 'SMALL' : 'BIG';
  const boldBetLabel = toBoldSans('Bet On');
  const boldBetSide = toBoldSans(betSide);

  const message =
    `*💎 ${headerBold} 💎*\n\n` +
    `*🎯 𝗣𝗲𝗿𝗶𝗼𝗱 ➠ ${boldRound}*\n` +
    `*🔥 ${boldBetLabel} ➠ ${boldBetSide} ${colorEmoji}*`;

  channelCfg.current_round = currentRound + 1;
  return { message, roundSent: currentRound };
}

export function formatScorecardMessage(channelCfg, wins, losses, total) {
  const accuracy = total > 0 ? (wins / total) * 100 : 0;
  const gameTitle = channelCfg.game_title || 'WINGO 30 SEC';

  return (
    `📊━━━━━━━━━━━━━━━━━━━━📊\n` +
    `   🏆 𝗦𝗘𝗦𝗦𝗜𝗢𝗡 𝗙𝗜𝗡𝗔𝗟 𝗥𝗘𝗣𝗢𝗥𝗧 🏆\n` +
    `📊━━━━━━━━━━━━━━━━━━━━📊\n\n` +
    `🎮 **Game**          : \`${gameTitle}\`\n` +
    `🎯 **Total Rounds**  : \`${total}\`\n` +
    `✅ **Passed (WIN)**  : \`${wins} Rounds\`\n` +
    `❌ **Failed (LOSS)** : \`${losses} Rounds\`\n` +
    `🔥 **Accuracy Rate** : \`${accuracy.toFixed(1)}% Win Rate\`\n` +
    `💰 **Status**        : \`Massive Profit Booked 🤑\`\n\n` +
    `━━━━━━━━━━━━━━━━━━━━━\n` +
    `💸 **MUST SEND YOUR WINNING PROOFS** 💸\n` +
    `🔔 Turn Notifications ON for Next Session!`
  );
}
