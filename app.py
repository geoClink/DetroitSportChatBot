import html
import io
import json
import os
import time
import anthropic
import groq
import streamlit as st
from gtts import gTTS
from chatbot import chat
from dotenv import load_dotenv
from pathlib import Path
from sports_tools import get_nfl_scores, get_nba_scores, get_mlb_scores, get_nhl_scores


RATE_LIMIT = 10  # max requests per minute
MAX_CONTEXT_MESSAGES = 20  # ~10 back-and-forth exchanges sent to the API

DETROIT_TEAMS = {
    "nfl": "Detroit Lions",
    "nba": "Detroit Pistons",
    "mlb": "Detroit Tigers",
    "nhl": "Detroit Red Wings",
}

PROVIDERS = {"Groq": "GPT-OSS 120B (Groq)", "Anthropic": "Claude Sonnet (Anthropic)"}

ASSISTANT_AVATAR = ":material/scoreboard:"
USER_AVATAR = ":material/person:"

SUGGESTED_QUESTIONS = [
    "How did the Red Wings do in their last game?",
    "Where are the Pistons in the standings?",
    "When do the Lions play next?",
    "Who were the Bad Boys?",
]

# Both providers raise their own versions of these errors
RATE_LIMIT_ERRORS = (groq.RateLimitError, anthropic.RateLimitError)
KEY_ERRORS = (groq.AuthenticationError, anthropic.AuthenticationError)
MODEL_ERRORS = (groq.APIError, anthropic.APIError)

TOOL_LABELS = {
    "get_nfl_scores": "NFL scores",
    "get_nba_scores": "NBA scores",
    "get_mlb_scores": "MLB scores",
    "get_nhl_scores": "NHL scores",
    "get_standings": "standings",
    "get_schedule": "schedule",
    "get_recent_results": "recent results",
    "get_injuries": "injury report",
    "get_roster": "roster",
    "get_news": "news",
    "get_team_stats": "team stats",
    "get_transactions": "transactions",
    "get_depth_chart": "depth chart",
    "get_leaders": "game leaders",
    "get_play_by_play": "play-by-play",
    "get_box_score": "box score",
}

def load_eval_score() -> dict | None:
    """Load the most recent eval results from disk, or return None if not run yet."""
    path = Path(__file__).parent / "eval_results.json"
    if path.exists():
        with open(path) as f:
            return json.load(f)
    return None

def trim_messages(messages: list) -> list:
    """Return only the most recent MAX_CONTEXT_MESSAGES, always starting with a user turn."""
    if len(messages) <= MAX_CONTEXT_MESSAGES:
        return messages
    trimmed = messages[-MAX_CONTEXT_MESSAGES:]
    # Drop a leading assistant message if the slice starts mid-exchange
    while trimmed and trimmed[0]["role"] != "user":
        trimmed = trimmed[1:]
    return trimmed


load_dotenv()

# Must be the first Streamlit call
st.set_page_config(
    page_title="Detroit Sports Chatbot",
    page_icon=":material/scoreboard:",
    layout="centered",
)

st.markdown(
    """
    <style>
    :root {
        --accent: #00629B;
        --text: #131A21;
        --text-muted: #5C6872;
        --surface: #FFFFFF;
        --hairline: rgba(19, 26, 33, 0.10);
    }

    .intro { color: var(--text-muted); margin: 0 0 24px; }

    /* Scoreboard card: one row per team, scores in a single right-hand column */
    .score-card {
        background: var(--surface);
        border: 1px solid var(--hairline);
        border-left: 4px solid var(--accent);
        border-radius: 8px;
        padding: 12px;
        margin-bottom: 8px;
    }
    .score-card .team {
        display: flex;
        justify-content: space-between;
        gap: 12px;
        font-size: 0.875rem;
        line-height: 24px;
        color: var(--text-muted);
    }
    .score-card .team.detroit { color: var(--text); font-weight: 600; }
    .score-card .points { font-variant-numeric: tabular-nums; }
    .score-card .status {
        color: var(--text-muted);
        font-size: 0.75rem;
        margin-top: 4px;
    }

    /* Suggested questions read as a list, so their labels align left */
    .st-key-suggestions button { justify-content: flex-start; text-align: left; min-height: 44px; }
    .st-key-suggestions button > div { justify-content: flex-start; width: 100%; }

    @media (max-width: 768px) {
        .block-container { padding: 56px 16px 24px; }
        h1 { font-size: 1.75rem !important; }
    }
    </style>
    """,
    unsafe_allow_html=True,
)


@st.cache_data(ttl=300)
def fetch_detroit_scores() -> list[dict]:
    """Check all four scoreboards and return only games that include a Detroit team."""
    score_fns = {
        "nfl": get_nfl_scores,
        "nba": get_nba_scores,
        "mlb": get_mlb_scores,
        "nhl": get_nhl_scores,
    }
    detroit_games = []
    for sport, fn in score_fns.items():
        games = fn()
        detroit_name = DETROIT_TEAMS[sport]
        for game in games:
            if "error" in game:
                continue
            is_detroit = game["home"] == detroit_name or game["away"] == detroit_name
            is_active = game["status"] != "Scheduled"
            if is_detroit and is_active:
                detroit_games.append({**game, "sport": sport})
    return detroit_games


def score_card(game: dict) -> str:
    """Build the HTML for one scoreboard card, away team first."""
    rows = ""
    for side in ("away", "home"):
        css_class = "team detroit" if game[side] == DETROIT_TEAMS[game["sport"]] else "team"
        rows += (
            f'<div class="{css_class}"><span>{html.escape(game[side])}</span>'
            f'<span class="points">{html.escape(str(game[f"{side}_score"]))}</span></div>'
        )
    return f'<div class="score-card">{rows}<div class="status">{html.escape(game["status"])}</div></div>'


def show_scores() -> None:
    """Show the latest game for each Detroit team on today's scoreboards."""
    st.subheader("Detroit scores")
    detroit_games = fetch_detroit_scores()
    if detroit_games:
        st.markdown("".join(score_card(game) for game in detroit_games), unsafe_allow_html=True)
    else:
        st.caption("No Detroit games in progress or just finished")
    if st.button("Refresh scores", width="stretch"):
        fetch_detroit_scores.clear()
        st.rerun()


def show_settings() -> tuple[str, str, bool]:
    """Show the settings and return (provider, api_key, voice_enabled)."""
    st.subheader("Settings")
    provider = st.selectbox("Model", list(PROVIDERS), format_func=PROVIDERS.get)
    server_key = os.environ.get(f"{provider.upper()}_API_KEY", "")
    # Always offer this box, so visitors can keep chatting when the shared key runs out
    visitor_key = st.text_input(
        "Your own API key (optional)" if server_key else "API key",
        type="password",
        key=f"{provider}_visitor_key",
        help="Used for this session only and never saved",
    )
    voice_enabled = st.checkbox("Read answers aloud", value=False)
    return provider, visitor_key or server_key, voice_enabled


def show_eval_score() -> None:
    """Show the most recent eval result, in either the current or the old format."""
    st.subheader("Answer quality")
    eval_data = load_eval_score()
    if not eval_data:
        st.caption("Run eval.py to see the current score")
        return
    if "pass_rate" in eval_data:
        # Current format: pass/fail judges, stored as a 0-1 pass rate
        st.progress(eval_data["pass_rate"], text=f"Eval pass rate: {eval_data['pass_rate']:.0%}")
    else:
        # Older results files used a 1-5 average score
        st.progress(eval_data["average_score"] / 5, text=f"Eval score: {eval_data['average_score']:.1f} / 5")
    st.caption(f"{eval_data['total_cases']} test questions")


def transcribe(audio_file, groq_key: str) -> str:
    """Turn a voice question into text with Groq Whisper, or return '' on failure."""
    try:
        transcription = groq.Groq(api_key=groq_key).audio.transcriptions.create(
            model="whisper-large-v3",
            file=("audio.wav", audio_file.getvalue()),
        )
        return transcription.text
    except groq.APIError:
        st.error("Voice input isn't available right now. Type your question instead.")
        return ""


def answer_with_backup(messages: list, provider: str, api_key: str):
    """Stream an answer, switching to Claude if the shared Groq key hits its limit.

    Visitors using their own key never switch, so their choice of model is kept.
    Yields {"restart": True} on a switch, so a half-written answer can be cleared.
    """
    backup_key = os.environ.get("ANTHROPIC_API_KEY", "")
    uses_shared_groq = provider == "Groq" and api_key == os.environ.get("GROQ_API_KEY", "")
    try:
        yield from chat(messages, provider.lower(), api_key)
    except groq.RateLimitError:
        if not (uses_shared_groq and backup_key):
            raise
        yield {"restart": True}
        yield from chat(messages, "anthropic", backup_key)


def choose_suggestion(question: str) -> None:
    """Remember a clicked suggestion so this run treats it as typed input."""
    st.session_state.suggested_question = question


def show_suggestions() -> None:
    """Fill the empty first screen with questions that show what the bot can do."""
    with st.container(key="suggestions"):
        for question in SUGGESTED_QUESTIONS:
            st.button(question, on_click=choose_suggestion, args=(question,), width="stretch")


with st.sidebar:
    show_scores()
    st.divider()
    provider, api_key, voice_enabled = show_settings()
    st.divider()
    show_eval_score()

st.title("Detroit Sports Chatbot")
st.markdown(
    '<p class="intro">Live scores, standings and history for the Lions, Tigers, Red Wings and Pistons</p>',
    unsafe_allow_html=True,
)

if "messages" not in st.session_state:
    st.session_state.messages = []

if "request_times" not in st.session_state:
    st.session_state.request_times = []

if "pending_input" not in st.session_state:
    st.session_state.pending_input = None

# Voice input is transcribed by Groq, whichever model answers the question
groq_key = api_key if provider == "Groq" else os.environ.get("GROQ_API_KEY", "")
submission = st.chat_input("Ask about Detroit sports", accept_audio=bool(groq_key))
user_input = st.session_state.pop("suggested_question", None)
if submission and groq_key:
    # With audio enabled, chat_input returns an object instead of a string
    user_input = submission.text or (transcribe(submission.audio, groq_key) if submission.audio else "")
elif submission:
    user_input = submission

if not st.session_state.messages and not user_input:
    show_suggestions()

for msg in st.session_state.messages:
    avatar = ASSISTANT_AVATAR if msg["role"] == "assistant" else USER_AVATAR
    with st.chat_message(msg["role"], avatar=avatar):
        st.write(msg["content"])

# If a previous message was dropped by the rate limiter, offer to resend it
if st.session_state.pending_input:
    col1, col2 = st.columns([3, 1])
    col1.caption(f"Message not sent: _{st.session_state.pending_input}_")
    if col2.button("Resend"):
        st.session_state.pending_input = None
        st.rerun()

if user_input:
    if not api_key:
        st.error("Please enter an API key in the sidebar to continue.")
    else:
        # Remove requests older than 60 seconds
        now = time.time()
        st.session_state.request_times = [t for t in st.session_state.request_times if now - t < 60]
        if len(st.session_state.request_times) >= RATE_LIMIT:
            st.session_state.pending_input = user_input
            st.warning("You're sending messages too quickly. Wait a moment and try again.")
            st.stop()

        st.session_state.request_times.append(now)
        st.session_state.messages.append({"role": "user", "content": user_input})
        with st.chat_message("user", avatar=USER_AVATAR):
            st.write(user_input)

        with st.chat_message("assistant", avatar=ASSISTANT_AVATAR):
            thinking_placeholder = st.empty()
            tool_placeholder = st.empty()
            text_placeholder = st.empty()
            full_text = ""
            tools_called = []

            thinking_placeholder.caption("Thinking")

            try:
                for chunk in answer_with_backup(trim_messages(st.session_state.messages), provider, api_key):
                    if isinstance(chunk, dict) and "restart" in chunk:
                        full_text = ""
                        tools_called = []
                        tool_placeholder.empty()
                        text_placeholder.empty()
                        st.toast("The free model is at its limit, so Claude is answering")
                        continue
                    if isinstance(chunk, dict) and "tool" in chunk:
                        # Show which ESPN tool is being called
                        thinking_placeholder.empty()
                        label = TOOL_LABELS.get(chunk["tool"], chunk["tool"])
                        tools_called.append(label)
                        tool_placeholder.caption(
                            "Checking live " + ", ".join(tools_called)
                        )
                    else:
                        thinking_placeholder.empty()
                        full_text += chunk
                        text_placeholder.markdown(full_text)
            except RATE_LIMIT_ERRORS:
                thinking_placeholder.empty()
                tool_placeholder.empty()
                text_placeholder.warning(
                    "The shared key has reached its limit for now. To keep chatting, get a free key at "
                    "[console.groq.com](https://console.groq.com) and paste it under Settings in the sidebar."
                )
                st.stop()
            except KEY_ERRORS:
                thinking_placeholder.empty()
                tool_placeholder.empty()
                text_placeholder.error("That API key didn't work. Check it under Settings in the sidebar.")
                st.stop()
            except MODEL_ERRORS:
                thinking_placeholder.empty()
                tool_placeholder.empty()
                text_placeholder.error("This model isn't available right now. Choose the other one under Settings.")
                st.stop()

            # Clear tool indicator once response is complete
            tool_placeholder.empty()
            response_text = full_text

            # Voice output: only play if the user has enabled it
            if voice_enabled:
                tts = gTTS(text=response_text, lang="en")
                audio_buffer = io.BytesIO()
                tts.write_to_fp(audio_buffer)
                audio_buffer.seek(0)
                st.audio(audio_buffer, format="audio/mp3", autoplay=True)

        st.session_state.messages.append({"role": "assistant", "content": response_text})
        # Redraw from history, or this answer shows twice while the next one loads.
        # Skip it when reading aloud, because a redraw would stop the audio.
        if not voice_enabled:
            st.rerun()

# Shown after an answer, so the button appears as soon as there is a chat to clear
if st.session_state.messages and st.button("Clear chat", type="tertiary", icon=":material/delete:"):
    st.session_state.messages = []
    st.rerun()
