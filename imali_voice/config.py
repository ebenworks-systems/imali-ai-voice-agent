"""Settings, all read from the environment. See .env.example for every name."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_dotenv(path: Path = ROOT / ".env") -> None:
    """Read NAME=value lines from .env into the environment; a name already set in the shell wins."""
    if not path.is_file():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, _, value = line.partition("=")
        name, value = name.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        os.environ.setdefault(name, value)


def _bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name, "")
    return int(raw) if raw.strip() else default


@dataclass
class Voice:
    """Attributes of Twilio's <ConversationRelay> noun. Empty means Twilio's default."""
    language: str = "en-US"
    tts_provider: str = ""
    voice: str = ""
    transcription_provider: str = ""
    speech_model: str = ""
    turn_detection: bool = True
    interrupt_sensitivity: str = "medium"
    ignore_backchannel: bool = True
    echo_prompt_filtering: bool = False
    hints: str = "rand,invoice,Thandi,Sipho,Lerato,Grace,EFT"

    def attributes(self) -> dict[str, str]:
        out = {
            "language": self.language,
            "interruptible": "any",
            "welcomeGreetingInterruptible": "any",
            "interruptSensitivity": self.interrupt_sensitivity,
            "ignoreBackchannel": "true" if self.ignore_backchannel else "false",
            "dtmfDetection": "true",
            "hints": self.hints,
        }
        if self.turn_detection:
            out["turnDetection"] = "true"
        if self.echo_prompt_filtering:
            out["echoPromptFiltering"] = "true"
        for key, value in (("ttsProvider", self.tts_provider), ("voice", self.voice),
                           ("transcriptionProvider", self.transcription_provider),
                           ("speechModel", self.speech_model)):
            if value:
                out[key] = value
        return out


@dataclass
class Settings:
    public_url: str = "http://localhost:8080"
    twilio_auth_token: str = ""
    allow_unsigned: bool = False
    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_model: str = "fast"
    llm_extra_body: str = ""     # JSON merged into every chat request, such as {"reasoning_effort": "low"}
    llm_max_tokens: int = 1024   # counts a thinking model's reasoning too, so it is well above a spoken reply
    book: str = "demo"
    demo_book: Path = ROOT / "data" / "demo_book.json"
    state_path: Path | None = ROOT / "var" / "book-state.json"
    imali_api_url: str = "https://imali-api.ebenworks.co"
    imali_api_key: str = ""
    imali_invoice_id: str = ""
    max_calls: int = 2
    calls_per_number_per_day: int = 6
    calls_per_day: int = 60
    limits_path: Path | None = None   # SQLite file for the daily counts; None keeps them in memory (tests)
    max_call_s: int = 300
    voice: Voice = field(default_factory=Voice)

    @property
    def ws_url(self) -> str:
        base = self.public_url.rstrip("/")
        if base.startswith("https://"):
            return "wss://" + base[len("https://"):] + "/relay"
        if base.startswith("http://"):
            return "ws://" + base[len("http://"):] + "/relay"
        return base + "/relay"

    @classmethod
    def from_env(cls) -> Settings:
        load_dotenv()
        state = os.environ.get("STATE_PATH", str(ROOT / "var" / "book-state.json"))
        return cls(
            public_url=os.environ.get("PUBLIC_URL", "http://localhost:8080"),
            twilio_auth_token=os.environ.get("TWILIO_AUTH_TOKEN", ""),
            allow_unsigned=_bool("ALLOW_UNSIGNED", False),
            llm_base_url=os.environ.get("LLM_BASE_URL", ""),
            llm_api_key=os.environ.get("LLM_API_KEY", ""),
            llm_model=os.environ.get("LLM_MODEL", "fast"),
            llm_extra_body=os.environ.get("LLM_EXTRA_BODY", ""),
            llm_max_tokens=int(os.environ.get("LLM_MAX_TOKENS", "1024")),
            book=os.environ.get("BOOK", "demo"),
            demo_book=Path(os.environ.get("DEMO_BOOK", str(ROOT / "data" / "demo_book.json"))),
            state_path=Path(state) if state else None,
            imali_api_url=os.environ.get("IMALI_API_URL", "https://imali-api.ebenworks.co"),
            imali_api_key=os.environ.get("IMALI_API_KEY", ""),
            imali_invoice_id=os.environ.get("IMALI_INVOICE_ID", ""),
            max_calls=_int("MAX_CALLS", 2),
            calls_per_number_per_day=_int("CALLS_PER_NUMBER_PER_DAY", 6),
            calls_per_day=_int("CALLS_PER_DAY", 60),
            limits_path=Path(os.environ.get("LIMITS_PATH", str(ROOT / "var" / "limits.sqlite"))),
            max_call_s=_int("MAX_CALL_S", 300),
            voice=Voice(
                language=os.environ.get("LANGUAGE", "en-US"),
                tts_provider=os.environ.get("TTS_PROVIDER", ""),
                voice=os.environ.get("VOICE", ""),
                transcription_provider=os.environ.get("TRANSCRIPTION_PROVIDER", ""),
                speech_model=os.environ.get("SPEECH_MODEL", ""),
                turn_detection=_bool("TURN_DETECTION", True),
                interrupt_sensitivity=os.environ.get("INTERRUPT_SENSITIVITY", "medium"),
                ignore_backchannel=_bool("IGNORE_BACKCHANNEL", True),
                echo_prompt_filtering=_bool("ECHO_PROMPT_FILTERING", False),
                hints=os.environ.get("HINTS", Voice.hints),
            ),
        )
