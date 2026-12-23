import random
from typing import Dict, Tuple

# Channel state memory (to remember previous results for pattern recognition/trends)
_channel_states: Dict[str, dict] = {}


def generate_random_3digit_start(rounds_count: int = 6) -> int:
    """Returns a random 3-digit start ID so all consecutive (+1) session rounds stay <= 999."""
    count = max(1, min(900, int(rounds_count or 6)))
    min_start = 100
    max_start = max(min_start, 1000 - count)
    return random.randint(min_start, max_start)

def get_channel_state(channel_id: str) -> dict:
    if channel_id not in _channel_states:
        _channel_states[channel_id] = {
            "last_size": "BIG",
            "last_color": "GREEN",
            "streak_count": 0,
            "current_pattern": "dragon",  # 'dragon', 'alternate', 'double'
            "pattern_step": 0
        }
    return _channel_states[channel_id]

def generate_prediction_values(state: dict, mode: str = "smart") -> Tuple[str, str, str]:
    """
    Generates next prediction size and color based on patterns.
    Returns: (size_str, color_str, color_emoji)
    e.g. ("BIGGG", "GREEN", "💚") or ("SMALLL", "RED", "❤️")
    """
    last_size = state["last_size"]
    last_color = state["last_color"]
    streak = state["streak_count"]
    pattern = state["current_pattern"]
    step = state["pattern_step"]
    
    # Decide size based on pattern
    if mode == "alternate":
        # 1-1 pattern: BIG -> SMALL -> BIG
        next_size = "SMALL" if last_size == "BIG" else "BIG"
    elif mode == "dragon":
        # Dragon streak (repeats 3-6 times then flips)
        if streak < random.randint(3, 6):
            next_size = last_size
        else:
            next_size = "SMALL" if last_size == "BIG" else "BIG"
    elif mode == "double":
        # 2-2 pattern: BIG, BIG, SMALL, SMALL
        if step % 2 == 0:
            next_size = last_size
        else:
            next_size = "SMALL" if last_size == "BIG" else "BIG"
    else:  # "smart" (dynamic mixture of trends)
        rand_val = random.random()
        # 45% chance to continue streak if streak is small (<3)
        if streak < 3 and rand_val < 0.65:
            next_size = last_size
        elif streak >= 4:
            next_size = "SMALL" if last_size == "BIG" else "BIG"
        else:
            next_size = random.choice(["BIG", "SMALL"])

    # Update streak
    if next_size == last_size:
        state["streak_count"] += 1
    else:
        state["streak_count"] = 1
        
    state["pattern_step"] += 1
    state["last_size"] = next_size

    # Choose color associated with the size
    # In Wingo:
    # BIG numbers: 5 (Green+Violet), 6 (Red), 7 (Green), 8 (Red), 9 (Green)
    # SMALL numbers: 0 (Red+Violet), 1 (Green), 2 (Red), 3 (Green), 4 (Red)
    # Green and Red are roughly 50-50 for both Big and Small
    next_color = random.choice(["GREEN", "RED"])
    state["last_color"] = next_color

    size_display = "BIGGG" if next_size == "BIG" else "SMALLL"
    emoji = "💚" if next_color == "GREEN" else "❤️"

    return size_display, next_color, emoji


def to_bold_sans(value) -> str:
    """Converts ASCII letters/digits into Mathematical Sans-Serif Bold characters."""
    out = []
    for ch in str(value if value is not None else ""):
        code = ord(ch)
        if 65 <= code <= 90:
            out.append(chr(0x1D5D4 + (code - 65)))
        elif 97 <= code <= 122:
            out.append(chr(0x1D5EE + (code - 97)))
        elif 48 <= code <= 57:
            out.append(chr(0x1D7EC + (code - 48)))
        else:
            out.append(ch)
    return "".join(out)


def format_prediction_message(channel_cfg: dict) -> Tuple[str, int]:
    """
    Formats the prediction message in Classic Diamond VIP style (full bold, no backticks):
    *💎 𝗪𝗜𝗡𝗚𝗢 𝟯𝟬𝗦 𝗩𝗜𝗣 💎*

    *🎯 𝗣𝗲𝗿𝗶𝗼𝗱 ➠ 𝟰𝟮𝟱*
    *🔥 𝗕𝗲𝘁 𝗢𝗻 ➠ 𝗕𝗜𝗚 🟢*
    """
    channel_id = str(channel_cfg.get("channel_id"))
    state = get_channel_state(channel_id)

    current_round = channel_cfg.get("current_round", 500)
    raw_title = str(channel_cfg.get("game_title") or "").strip()
    pattern_mode = channel_cfg.get("pattern_mode", "smart")
    _size_str, color_str, _emoji = generate_prediction_values(state, pattern_mode)
    color_dot = "🟢" if color_str == "GREEN" else "🔴"

    clean_title = (
        "WINGO 30S VIP"
        if (not raw_title or raw_title.upper() == "WINGO 30 SEC")
        else "".join(c for c in raw_title.upper() if c not in "*_`[")
    )
    header_bold = to_bold_sans(clean_title)
    bold_round = to_bold_sans(current_round)
    bet_side = "SMALL" if state.get("last_size") == "SMALL" else "BIG"
    bold_bet_label = to_bold_sans("Bet On")
    bold_bet_side = to_bold_sans(bet_side)

    message = (
        f"*💎 {header_bold} 💎*\n\n"
        f"*🎯 𝗣𝗲𝗿𝗶𝗼𝗱 ➠ {bold_round}*\n"
        f"*🔥 {bold_bet_label} ➠ {bold_bet_side} {color_dot}*"
    )

    # Increment round for the next turn
    next_round = current_round + 1
    channel_cfg["current_round"] = next_round

    return message, current_round
