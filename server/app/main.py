import os
import re
import glob
import uuid
import json
import time
import threading
import subprocess
import tempfile
import shutil
import secrets
import requests
from pathlib import Path
from datetime import datetime
from collections import OrderedDict

from flask import Flask, request, jsonify, render_template, abort, send_file, Response, session
from werkzeug.utils import secure_filename

# Both ways of starting work: `python app/main.py` (image) and `python -m app.main`.
if __package__:
    from .oidc_guard import allowed_client_ids, check_introspection, looks_like_non_access_token
else:
    from oidc_guard import allowed_client_ids, check_introspection, looks_like_non_access_token

app = Flask(__name__, template_folder="../templates")
app.secret_key = os.environ.get("FLASK_SECRET_KEY") or secrets.token_hex(32)
app.config["SESSION_COOKIE_SECURE"] = True
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Strict"

# Hard cap on upload size — defends against disk-fill by a leaked bearer token.
# Default 2 GiB; override via MAX_UPLOAD_MB env var.
_max_mb = int(os.environ.get("MAX_UPLOAD_MB", "2048"))
app.config["MAX_CONTENT_LENGTH"] = _max_mb * 1024 * 1024

TRUST_PROXY_AUTH = os.environ.get("TRUST_PROXY_AUTH", "true").lower() == "true"
WHISPER_MODEL = os.environ.get("WHISPER_MODEL", "large-v3")
TRANSCRIPTS_DIR = Path(os.environ.get("TRANSCRIPTS_DIR", "/transcripts"))
# Recordings are kept indefinitely and only ever removed by hand — there is no
# retention job. Separate mount from the transcripts so the bulky part can be
# backed up, moved or cleared on its own.
AUDIO_DIR = Path(os.environ.get("AUDIO_DIR", "/audio"))

# Everything a user owns lives under <base>/<username>/. Directories rather than
# an ownership table: the layout is self-describing, survives the index being
# rebuilt from disk, and makes per-person backup or removal a plain `mv`.
# Recordings that predate multi-user belong to this account.
DEFAULT_OWNER_RAW = os.environ.get("DEFAULT_OWNER", "murat")

# Authelia identifies browsers by header and API clients by token. Both have to
# resolve to the same string or one person ends up with two directories.
OIDC_INTROSPECTION_URL = os.environ.get("OIDC_INTROSPECTION_URL", "")
OIDC_CLIENT_ID = os.environ.get("OIDC_CLIENT_ID", "")
OIDC_CLIENT_SECRET = os.environ.get("OIDC_CLIENT_SECRET", "")
OIDC_CACHE_TTL = int(os.environ.get("OIDC_CACHE_TTL", "60"))
# Tokens are only accepted when they were issued to one of these clients.
# Default: this server's own client. Without this check every active token of the
# issuer, whichever client it belongs to, would be let in.
OIDC_ALLOWED_CLIENTS = allowed_client_ids(
    OIDC_CLIENT_ID, os.environ.get("OIDC_ALLOWED_CLIENT_IDS", "")
)
_oidc_cache: dict = {}
_oidc_lock = threading.Lock()

_UNSAFE_IN_USERNAME = re.compile(r"[^a-z0-9._-]")

MODEL_CACHE_DIR = Path("/model_cache")
TOKENS_FILE = TRANSCRIPTS_DIR / ".tokens.json"
MODELS_FILE = TRANSCRIPTS_DIR / ".models.json"
SESSIONS_DIR = TRANSCRIPTS_DIR / ".recording-sessions"
TRANSCRIPTS_DIR.mkdir(exist_ok=True)
AUDIO_DIR.mkdir(exist_ok=True)

SESSIONS_DIR.mkdir(exist_ok=True)

# Built-in models always available (downloaded by faster-whisper on demand)
BUILTIN_MODELS = ["large-v3", "medium", "small", "base"]

# Recording-Session-Cleanup: nach wie vielen Sekunden ohne neuen Chunk
# wird eine verwaiste Session automatisch finalisiert (= das was da ist transkribiert).
SESSION_AUTO_FINALIZE_AFTER = int(os.environ.get("SESSION_AUTO_FINALIZE_AFTER", "300"))  # 5 min

_tokens_lock = threading.Lock()
_models_lock = threading.Lock()
_sessions_lock = threading.Lock()


# Transliterated before stripping, so "Müller" becomes "mueller" rather than
# the "m-ller" that a blunt substitution would leave behind.
_UMLAUTS = {"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"}


def normalize_user(name):
    """A username reduced to something safe to use as a directory name."""
    if not name:
        return None
    lowered = str(name).strip().lower()
    for umlaut, replacement in _UMLAUTS.items():
        lowered = lowered.replace(umlaut, replacement)
    cleaned = _UNSAFE_IN_USERNAME.sub("-", lowered).strip("-.")
    return cleaned[:64] or None


DEFAULT_OWNER = normalize_user(DEFAULT_OWNER_RAW) or "unknown"


def user_dir(base: Path, user: str) -> Path:
    """The user's directory under `base`, created on first use.

    Created lazily rather than provisioned up front: a family member exists here
    the moment they first log in through Authelia, and nowhere before that.
    """
    d = base / user
    d.mkdir(parents=True, exist_ok=True)
    return d


def m4a_cache_dir(user: str) -> Path:
    return user_dir(AUDIO_DIR / user, ".m4a")


def oidc_user(token: str):
    """Username behind an Authelia access token, or None.

    Cached for a minute: the job list polls every two seconds, and introspecting
    every one of those against Authelia would be slow and impolite. Only tokens
    that passed the full check are cached, so a denial is never remembered and
    nothing but an accepted token can be answered from the cache.
    """
    if not (OIDC_INTROSPECTION_URL and OIDC_CLIENT_ID and OIDC_CLIENT_SECRET):
        return None
    if looks_like_non_access_token(token):
        print("OIDC denied: not an access token", flush=True)
        return None
    now = time.time()
    with _oidc_lock:
        cached = _oidc_cache.get(token)
        if cached and cached[1] > now:
            return cached[0]

    try:
        resp = requests.post(
            OIDC_INTROSPECTION_URL,
            data={"token": token, "token_type_hint": "access_token"},
            auth=(OIDC_CLIENT_ID, OIDC_CLIENT_SECRET),
            timeout=5,
        )
        if resp.status_code != 200:
            print(f"OIDC denied: introspection HTTP {resp.status_code}", flush=True)
            return None
        data = resp.json()
        ok, why = check_introspection(data, OIDC_ALLOWED_CLIENTS)
        if not ok:
            print(f"OIDC denied: {why}", flush=True)
            return None
        # Authelia's `sub` is an opaque uuid, while the browser is known by
        # its username in Remote-User. Prefer the readable claims so both
        # routes land on the same directory.
        user = normalize_user(
            data.get("preferred_username") or data.get("username") or data.get("sub")
        )
    except Exception as e:
        print(f"OIDC introspection failed: {e}", flush=True)
        return None

    if user:
        print(f"OIDC token resolved to user {user!r}", flush=True)
        with _oidc_lock:
            _oidc_cache[token] = (user, now + OIDC_CACHE_TTL)
    return user


def token_owner(value):
    """Owner recorded for a static token.

    Entries used to be plain ``{token: label}`` strings, from before tokens had
    an owner. Those predate multi-user and therefore belong to DEFAULT_OWNER —
    which is also what keeps the MCP server working without touching the
    secrets file.
    """
    if isinstance(value, dict):
        return normalize_user(value.get("owner")) or DEFAULT_OWNER
    return DEFAULT_OWNER


def _load_tokens() -> dict:
    try:
        return json.loads(TOKENS_FILE.read_text())
    except Exception:
        return {}


def _save_tokens(tokens: dict):
    TOKENS_FILE.write_text(json.dumps(tokens, indent=2))


def _load_custom_models() -> list:
    try:
        return json.loads(MODELS_FILE.read_text())
    except Exception:
        return []


def _save_custom_models(models: list):
    MODELS_FILE.write_text(json.dumps(models, indent=2))


def _all_models() -> list:
    with _models_lock:
        custom = _load_custom_models()
    # preserve order, skip duplicates
    seen = set()
    out = []
    for m in BUILTIN_MODELS + custom:
        if m not in seen:
            seen.add(m)
            out.append(m)
    return out

ALLOWED_EXTENSIONS = {"m4a", "mp3", "wav", "ogg", "flac", "webm", "mp4"}

# Job store: id -> dict
jobs = OrderedDict()
jobs_lock = threading.Lock()


def _transcript_job_id(filename: str) -> str:
    """Deterministic job id for a transcript file.

    Derived from the filename instead of random, so a restored job keeps the
    same id across restarts — links and MCP job references stay valid.
    """
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"whisper-transcript:{filename}"))


# Guessing by extension gets .webm wrong: it maps to video/webm, but the browser
# recorder produces an audio-only stream. Players and the OS then treat a memo as
# a video file, so pin the types we actually accept.
AUDIO_MIMETYPES = {
    ".webm": "audio/webm",
    ".m4a": "audio/mp4",
    ".mp4": "audio/mp4",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".flac": "audio/flac",
}


def audio_mimetype(path) -> str:
    return AUDIO_MIMETYPES.get(Path(path).suffix.lower(), "application/octet-stream")


# The browser recorder produces WebM/Opus. Browsers play it natively, but
# QuickTime, most Windows players, dictation software and car stereos do not —
# and AVAudioPlayer in the iOS app cannot open it at all. Everything else we
# accept already plays broadly, so it is passed through untouched rather than
# re-encoded for nothing.
NEEDS_TRANSCODE = {".webm", ".ogg"}


def m4a_for(source: str) -> Path:
    """AAC/m4a copy of a recording, converted once and then kept.

    Converting is not free — a 40 minute memo takes around 25 seconds — so the
    result is cached rather than rebuilt per download. Mono at 64k is plenty for
    speech, and the rewrite fixes the missing duration header that MediaRecorder
    leaves behind, which is why some players show no length and refuse to seek.

    Written to a temp name and renamed into place, so an interrupted conversion
    cannot leave a truncated file that later downloads would happily serve.
    """
    target = m4a_cache_dir(Path(source).parent.name) / (Path(source).stem + ".m4a")
    if target.exists() and target.stat().st_size > 0:
        return target

    tmp = target.with_suffix(".m4a.part")
    subprocess.run(
        # -f ipod is required, not cosmetic: the temporary name ends in .part,
        # and ffmpeg picks the muxer from the extension unless told otherwise.
        ["ffmpeg", "-nostdin", "-y", "-i", source,
         "-vn", "-ac", "1", "-c:a", "aac", "-b:a", "64k",
         "-movflags", "+faststart", "-f", "ipod", str(tmp)],
        check=True, capture_output=True,
    )
    tmp.replace(target)
    return target


def drop_m4a_cache(source: str) -> None:
    """Remove the converted copy belonging to a recording."""
    if not source:
        return
    cached = m4a_cache_dir(Path(source).parent.name) / (Path(source).stem + ".m4a")
    for leftover in (cached, cached.with_suffix(".m4a.part")):
        try:
            leftover.unlink()
        except OSError:
            pass


def find_audio(user: str, stem: str):
    """The archived recording belonging to a transcript stem, if it is still there.

    Transcript and recording share a base name and differ only in the
    extension, which depends on what the client uploaded.
    """
    for candidate in (AUDIO_DIR / user).glob(f"{glob.escape(stem)}.*"):
        if candidate.is_file():
            return candidate
    return None


def read_transcript(job) -> str:
    """Transcript text for a job, read from disk if it is not in memory.

    Restored jobs carry only the path; the text stays on disk until someone
    actually asks for it.
    """
    cached = job.get("full_text")
    if cached is not None:
        return cached
    path = job.get("transcript_file", "")
    if not path:
        return ""
    try:
        return Path(path).read_text(encoding="utf-8")
    except OSError:
        return ""


def _rehydrate_jobs() -> None:
    """Rebuild the job index from the transcripts on disk.

    The job store lives in memory, so every container restart used to orphan
    the whole archive: the .txt files stayed in TRANSCRIPTS_DIR but nothing
    listed them any more. transcribe_job() writes them as
    ``<date>_<time>_<original stem>.txt``, which carries everything we need
    except the text itself — that is read on demand by read_transcript().

    Sorted ascending so the OrderedDict keeps its oldest-first invariant;
    list_jobs() reverses it for display.
    """
    stray = list(TRANSCRIPTS_DIR.glob("*.txt"))
    if stray:
        # Loose files mean the per-user migration missed something. Loud, and
        # deliberately not adopted into an account: guessing an owner is how one
        # person's recording ends up in someone else's list.
        print(f"WARNING: {len(stray)} transcript(s) sit directly in "
              f"{TRANSCRIPTS_DIR} and belong to no user — ignored", flush=True)

    restored = 0
    per_user = {}
    for user_path in sorted(TRANSCRIPTS_DIR.iterdir()):
        if not user_path.is_dir() or user_path.name.startswith("."):
            continue  # .recording-sessions and friends
        owner = user_path.name
        for path in sorted(user_path.glob("*.txt")):
            if path.name.startswith("."):
                continue
            try:
                if path.stat().st_size == 0:
                    continue  # aborted recording, nothing to show
            except OSError:
                continue
            parts = path.stem.split("_", 2)
            if len(parts) != 3:
                continue  # not one of ours
            date_str, time_str, original_name = parts
            try:
                created = datetime.strptime(
                    f"{date_str}_{time_str}", "%Y-%m-%d_%H-%M-%S"
                ).timestamp()
            except ValueError:
                created = path.stat().st_mtime
            job_id = _transcript_job_id(f"{owner}/{path.name}")
            audio = find_audio(owner, path.stem)
            jobs[job_id] = {
                "id": job_id,
                "user": owner,
                "status": "done",
                "progress": 100,
                "original_filename": original_name,
                "file_path": "",          # source audio is long gone
                "transcript_file": str(path),
                "audio_file": str(audio) if audio else "",
                "created_at": created,
                "finished_at": created,
                "segments": [],           # only the plain text survived
                "full_text": None,        # lazy, see read_transcript()
                "error": None,
                "cancelled": False,
                "restored": True,
            }
            restored += 1
            per_user[owner] = per_user.get(owner, 0) + 1

    # Oldest first across all users, so list_jobs() can keep reversing the dict.
    ordered = sorted(jobs.items(), key=lambda kv: kv[1]["created_at"])
    jobs.clear()
    jobs.update(ordered)

    summary = ", ".join(f"{u}: {n}" for u, n in sorted(per_user.items())) or "none"
    print(f"Rehydrated {restored} transcript(s) ({summary})", flush=True)


_rehydrate_jobs()

# Worker queue
import queue
job_queue = queue.Queue()

# Leerer Default — User können pro Job ein Fachvokabular (initial_prompt) mitgeben.
# faster-whisper benötigt den Prompt nicht; er verbessert nur Erkennung
# bei domänenspezifischen Begriffen.
DEFAULT_PROMPT = ""


def proxy_user(req):
    """The Authelia-authenticated user, or None.

    Remote-User only means anything on paths whose Traefik router runs Authelia's
    forward-auth: there the proxy sets the header itself, overwriting whatever the
    client sent. The /api/* router deliberately has no forward-auth (Bearer tokens
    instead), so on those paths the header is plain client input -- a caller could
    otherwise authenticate itself just by sending it. Traefik strips it there as
    well, but this deliberately does not depend on that: a proxy rule is one edit
    away from being lost, and authentication must not be what silently disappears
    with it.

    The prefix mirrors the router rule PathPrefix(`/api`) one-to-one on purpose.
    """
    if req.path.startswith("/api"):
        return None
    return req.headers.get("Remote-User") or req.headers.get("X-Forwarded-User")


def current_user(req):
    """Who is making this request, or None if nobody is authenticated.

    Four routes to the same answer: Authelia's header on the non-/api paths, the
    session cookie that GET / leaves behind for the /api calls that follow, a
    static token that carries its owner, or an Authelia access token that gets
    introspected.

    A session from before ownership existed carries no user. It is treated as
    unauthenticated rather than guessed at — reloading the page goes through
    Authelia and issues a proper one. Guessing here would hand one person's
    recordings to whoever still had an old cookie.
    """
    proxied = normalize_user(proxy_user(req))
    if TRUST_PROXY_AUTH and proxied:
        return proxied

    from_session = session.get("user")
    if from_session:
        return from_session

    auth_header = req.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        token = auth_header[7:]
        if not token:
            return None
        with _tokens_lock:
            tokens = _load_tokens()
        if token in tokens:
            return token_owner(tokens[token])
        return oidc_user(token)

    return None


def check_auth(req) -> bool:
    return current_user(req) is not None


def is_browser_auth(req) -> bool:
    """True if request came through Authelia or has a browser session cookie."""
    if TRUST_PROXY_AUTH and proxy_user(req):
        return True
    return bool(session.get("authenticated"))


def get_whisper_model():
    """Load faster-whisper model with GPU/CPU detection."""
    from faster_whisper import WhisperModel

    use_cuda = False
    try:
        import torch
        use_cuda = torch.cuda.is_available()
    except ImportError:
        pass

    if use_cuda:
        model = WhisperModel(
            WHISPER_MODEL,
            device="cuda",
            compute_type="float16",
            download_root=str(MODEL_CACHE_DIR),
        )
    else:
        cpu_threads = max(4, os.cpu_count() or 4)
        model = WhisperModel(
            WHISPER_MODEL,
            device="cpu",
            compute_type="int8",
            cpu_threads=cpu_threads,
            download_root=str(MODEL_CACHE_DIR),
        )
    return model


# Load model once at startup in background
_model = None
_model_lock = threading.Lock()
_model_loading = False
_model_error = None


def load_model_background():
    global _model, _model_loading, _model_error
    _model_loading = True
    try:
        _model = get_whisper_model()
        print(f"Model {WHISPER_MODEL} loaded successfully.", flush=True)
    except Exception as e:
        _model_error = str(e)
        print(f"Failed to load model: {e}", flush=True)
    finally:
        _model_loading = False


threading.Thread(target=load_model_background, daemon=True).start()


def convert_to_wav(input_path: str, output_path: str):
    """Convert audio to 16kHz mono WAV using ffmpeg."""
    result = subprocess.run(
        [
            "ffmpeg", "-y", "-i", input_path,
            "-ar", "16000", "-ac", "1", "-f", "wav",
            output_path,
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg error: {result.stderr}")


def transcribe_job(job_id: str):
    global _model

    with jobs_lock:
        job = jobs.get(job_id)
        if not job:
            return
        job["status"] = "processing"
        job["progress"] = 0

    tmp_dir = None
    try:
        # Wait for model if still loading
        wait_start = time.time()
        while _model is None and _model_loading:
            if time.time() - wait_start > 300:
                raise RuntimeError("Model load timeout")
            time.sleep(2)

        if _model is None:
            raise RuntimeError(_model_error or "Model not available")

        with jobs_lock:
            job = jobs[job_id]
            if job.get("cancelled"):
                job["status"] = "cancelled"
                return

        tmp_dir = tempfile.mkdtemp()
        wav_path = os.path.join(tmp_dir, "audio.wav")

        with jobs_lock:
            job = jobs[job_id]

        convert_to_wav(job["file_path"], wav_path)

        with jobs_lock:
            job = jobs[job_id]
            if job.get("cancelled"):
                job["status"] = "cancelled"
                return
            job["progress"] = 10

        initial_prompt = job.get("initial_prompt", DEFAULT_PROMPT)
        model_name = job.get("model", WHISPER_MODEL)

        # Reload model if different model requested
        current_model = _model
        if model_name != WHISPER_MODEL:
            from faster_whisper import WhisperModel
            use_cuda = False
            try:
                import torch
                use_cuda = torch.cuda.is_available()
            except ImportError:
                pass
            if use_cuda:
                current_model = WhisperModel(
                    model_name, device="cuda", compute_type="float16",
                    download_root=str(MODEL_CACHE_DIR)
                )
            else:
                current_model = WhisperModel(
                    model_name, device="cpu", compute_type="int8",
                    cpu_threads=max(4, os.cpu_count() or 4),
                    download_root=str(MODEL_CACHE_DIR)
                )

        segments_gen, info = current_model.transcribe(
            wav_path,
            language="de",
            vad_filter=True,
            initial_prompt=initial_prompt,
            word_timestamps=False,
        )

        segments = []
        full_text_parts = []
        duration = info.duration if info.duration else 1

        for seg in segments_gen:
            with jobs_lock:
                if jobs[job_id].get("cancelled"):
                    jobs[job_id]["status"] = "cancelled"
                    return
                progress = min(90, int(10 + (seg.end / duration) * 80))
                jobs[job_id]["progress"] = progress

            segment_data = {
                "id": seg.id,
                "start": round(seg.start, 2),
                "end": round(seg.end, 2),
                "text": seg.text.strip(),
            }
            segments.append(segment_data)
            full_text_parts.append(seg.text.strip())

        full_text = " ".join(full_text_parts)

        # Save transcript
        date_str = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        original_name = Path(job["original_filename"]).stem
        txt_filename = f"{date_str}_{original_name}.txt"
        owner = job.get("user") or DEFAULT_OWNER
        txt_path = user_dir(TRANSCRIPTS_DIR, owner) / txt_filename
        txt_path.write_text(full_text, encoding="utf-8")

        # Keep the recording. Same base name as the transcript so the two are
        # obviously a pair on disk and _rehydrate_jobs() can pair them up again.
        audio_path = None
        source_audio = job.get("file_path", "")
        if source_audio and os.path.exists(source_audio):
            suffix = Path(job["original_filename"]).suffix or Path(source_audio).suffix
            candidate = user_dir(AUDIO_DIR, owner) / f"{date_str}_{original_name}{suffix}"
            try:
                shutil.move(source_audio, candidate)
                audio_path = candidate
            except Exception as e:
                print(f"Could not archive audio for {job_id}: {e}", flush=True)

        with jobs_lock:
            jobs[job_id]["status"] = "done"
            jobs[job_id]["progress"] = 100
            jobs[job_id]["segments"] = segments
            jobs[job_id]["full_text"] = full_text
            jobs[job_id]["transcript_file"] = str(txt_path)
            jobs[job_id]["audio_file"] = str(audio_path) if audio_path else ""
            jobs[job_id]["duration"] = round(info.duration, 1) if info.duration else 0
            jobs[job_id]["language"] = info.language
            jobs[job_id]["finished_at"] = time.time()

    except Exception as e:
        with jobs_lock:
            if job_id in jobs:
                jobs[job_id]["status"] = "error"
                jobs[job_id]["error"] = str(e)
    finally:
        if tmp_dir and os.path.exists(tmp_dir):
            shutil.rmtree(tmp_dir, ignore_errors=True)
        # On success the upload has already been moved into AUDIO_DIR above, so
        # nothing is left here. This only cleans up the case where the move
        # failed. Error/cancelled keep their upload so retry still works.
        with jobs_lock:
            job = jobs.get(job_id, {})
        if job.get("status") == "done":
            file_path = job.get("file_path", "")
            if file_path and os.path.exists(file_path):
                try:
                    os.remove(file_path)
                except Exception:
                    pass


def worker():
    while True:
        job_id = job_queue.get()
        try:
            transcribe_job(job_id)
        except Exception as e:
            print(f"Worker error for job {job_id}: {e}", flush=True)
        finally:
            job_queue.task_done()


# Start worker threads
NUM_WORKERS = 1  # Sequential to avoid VRAM issues
for _ in range(NUM_WORKERS):
    threading.Thread(target=worker, daemon=True).start()


# ── Routes ──────────────────────────────────────────────────────────────────

@app.before_request
def require_auth():
    # Public endpoints: health probes + minimal config for iOS app setup
    if request.path in ("/health", "/api/config"):
        return
    if not check_auth(request):
        abort(401)


@app.errorhandler(413)
def request_too_large(_):
    return jsonify({
        "error": f"Datei zu groß (Limit: {_max_mb} MB)"
    }), 413


@app.route("/")
def index():
    # When Authelia authenticates the browser, remember who it is. The /api/*
    # router runs no forward-auth, so this session cookie is the only place the
    # identity survives for the AJAX calls that follow. This is also the single
    # moment a new family member comes into existence here: their directories
    # are created on their first visit, nothing has to be provisioned.
    user = normalize_user(proxy_user(request))
    if user:
        session["authenticated"] = True
        session["user"] = user
        user_dir(TRANSCRIPTS_DIR, user)
        user_dir(AUDIO_DIR, user)
    return render_template("index.html", default_prompt=DEFAULT_PROMPT, current_model=WHISPER_MODEL)


@app.route("/api/config")
def api_config():
    return jsonify({
        "model_default": WHISPER_MODEL,
        "models": _all_models(),
        # Public endpoint, so this is None until Authelia has been through.
        "user": current_user(request),
    })


@app.route("/api/models")
def list_models():
    with _models_lock:
        custom = _load_custom_models()
    return jsonify({
        "builtin": BUILTIN_MODELS,
        "custom": custom,
        "default": WHISPER_MODEL,
    })


@app.route("/api/models/add", methods=["POST"])
def add_model():
    if not is_browser_auth(request):
        abort(403)
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"error": "Modellname erforderlich"}), 400
    if len(name) > 200 or any(c in name for c in [" ", "\n", "\t", "..", "\\"]):
        return jsonify({"error": "Ungültiger Modellname"}), 400
    with _models_lock:
        custom = _load_custom_models()
        if name in BUILTIN_MODELS or name in custom:
            return jsonify({"error": "Modell bereits vorhanden"}), 409
        custom.append(name)
        _save_custom_models(custom)
    return jsonify({"ok": True, "name": name}), 201


@app.route("/api/models/<path:name>/delete", methods=["POST"])
def delete_model(name):
    if not is_browser_auth(request):
        abort(403)
    if name in BUILTIN_MODELS:
        return jsonify({"error": "Built-in-Modelle können nicht entfernt werden"}), 400
    with _models_lock:
        custom = _load_custom_models()
        if name not in custom:
            return jsonify({"error": "Not found"}), 404
        custom.remove(name)
        _save_custom_models(custom)
    return jsonify({"ok": True})


@app.route("/tokens", methods=["GET"])
def list_tokens():
    if not is_browser_auth(request):
        abort(403)
    user = current_user(request)
    with _tokens_lock:
        tokens = _load_tokens()
    return jsonify([
        {"id": tid, "name": value.get("name") if isinstance(value, dict) else value}
        for tid, value in tokens.items()
        if token_owner(value) == user
    ])


@app.route("/tokens/create", methods=["POST"])
def create_token():
    if not is_browser_auth(request):
        abort(403)
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"error": "Name erforderlich"}), 400
    token_value = str(uuid.uuid4()).replace("-", "") + str(uuid.uuid4()).replace("-", "")
    with _tokens_lock:
        tokens = _load_tokens()
        # A token can only ever reach the data of whoever created it.
        tokens[token_value] = {"name": name, "owner": current_user(request)}
        _save_tokens(tokens)
    return jsonify({"name": name, "token": token_value}), 201


@app.route("/tokens/<token_value>/delete", methods=["POST"])
def delete_token(token_value):
    if not is_browser_auth(request):
        abort(403)
    user = current_user(request)
    with _tokens_lock:
        tokens = _load_tokens()
        if token_value not in tokens or token_owner(tokens[token_value]) != user:
            return jsonify({"error": "Not found"}), 404
        del tokens[token_value]
        _save_tokens(tokens)
    return jsonify({"ok": True})


@app.route("/health")
def health():
    return jsonify({"status": "ok", "model": WHISPER_MODEL, "model_ready": _model is not None})


@app.route("/api/model-status")
def model_status():
    return jsonify({
        "ready": _model is not None,
        "loading": _model_loading,
        "error": _model_error,
        "model": WHISPER_MODEL,
    })


# ── Recording-Sessions ────────────────────────────────────────────────────
# Chunked-Upload für Browser-Aufnahmen. Klient POSTed alle 2s einen Audio-Chunk.
# Wenn iOS Safari beim App-Switch den Recorder kickt, hat der Server schon alles
# was bis dahin aufgenommen wurde. Background-Worker finalisiert verwaiste Sessions
# automatisch nach SESSION_AUTO_FINALIZE_AFTER Sekunden ohne neuen Chunk.


def owned_job(job_id: str, user: str):
    """A job, but only if it belongs to `user`.

    Callers turn a None into 404, never 403: a "forbidden" would confirm that
    the job exists, which is exactly what someone probing ids wants to know.
    """
    with jobs_lock:
        job = jobs.get(job_id)
    if not job or job.get("user") != user:
        return None
    return job


def _create_job_from_file(filename: str, file_path: str, initial_prompt: str,
                          model_name: str, user: str) -> str:
    job_id = str(uuid.uuid4())
    job = {
        "id": job_id, "user": user, "status": "queued", "progress": 0,
        "original_filename": filename, "file_path": file_path,
        "initial_prompt": initial_prompt, "model": model_name,
        "created_at": time.time(), "segments": [], "full_text": "",
        "error": None, "cancelled": False,
    }
    with jobs_lock:
        jobs[job_id] = job
    job_queue.put(job_id)
    return job_id


def _finalize_session(session_path: Path) -> dict:
    """Konkateniert alle Chunks → Audiodatei → queued als Job. Cleanup der Session."""
    meta_file = session_path / "meta.json"
    if not meta_file.exists():
        shutil.rmtree(session_path, ignore_errors=True)
        return {"error": "no meta"}
    meta = json.loads(meta_file.read_text())
    chunks = sorted(session_path.glob("chunk-*.bin"))
    if not chunks:
        shutil.rmtree(session_path, ignore_errors=True)
        return {"error": "no chunks"}

    upload_dir = Path(tempfile.mkdtemp(prefix="whisper_upload_"))
    ext = meta.get("ext", "webm")
    filename = f"{meta.get('owner', 'memo')}_{int(meta['created_at'])}.{ext}"
    dest = upload_dir / filename
    total_size = 0
    with open(dest, "wb") as out:
        for c in chunks:
            data = c.read_bytes()
            out.write(data)
            total_size += len(data)

    shutil.rmtree(session_path, ignore_errors=True)
    job_id = _create_job_from_file(
        filename=filename,
        file_path=str(dest),
        initial_prompt=meta.get("initial_prompt", DEFAULT_PROMPT),
        model_name=meta.get("model", WHISPER_MODEL),
        user=meta.get("user") or DEFAULT_OWNER,
    )
    return {"job_id": job_id, "chunks": len(chunks), "size": total_size}


@app.route("/api/record/init", methods=["POST"])
def record_init():
    data = request.get_json(silent=True) or {}
    ext = (data.get("ext") or "webm").lower()
    if ext not in ALLOWED_EXTENSIONS:
        return jsonify({"error": "Unsupported ext"}), 400
    session_id = str(uuid.uuid4())
    session_path = SESSIONS_DIR / session_id
    session_path.mkdir(exist_ok=True)
    meta = {
        "id": session_id,
        "created_at": time.time(),
        "mime": data.get("mime", "audio/webm"),
        "ext": ext,
        "model": data.get("model", WHISPER_MODEL),
        "initial_prompt": data.get("initial_prompt", DEFAULT_PROMPT),
        # `owner` is a client-supplied filename prefix and has nothing to do
        # with ownership; `user` is who this recording will belong to.
        "owner": (data.get("owner") or "memo")[:50],
        "user": current_user(request) or DEFAULT_OWNER,
    }
    (session_path / "meta.json").write_text(json.dumps(meta))
    return jsonify({"session_id": session_id}), 201


@app.route("/api/record/append", methods=["POST"])
def record_append():
    sid = request.args.get("session_id", "")
    try:
        seq = int(request.args.get("seq", "-1"))
    except ValueError:
        seq = -1
    # Pfad-Traversal-Schutz
    if not sid or "/" in sid or ".." in sid or seq < 0 or seq > 99999:
        return jsonify({"error": "bad args"}), 400
    session_path = SESSIONS_DIR / sid
    if not session_path.is_dir() or not (session_path / "meta.json").exists():
        return jsonify({"error": "no session"}), 404
    data = request.get_data()
    if not data:
        return jsonify({"error": "empty chunk"}), 400
    (session_path / f"chunk-{seq:05d}.bin").write_bytes(data)
    return jsonify({"ok": True, "seq": seq, "size": len(data)})


@app.route("/api/record/finalize", methods=["POST"])
def record_finalize():
    sid = request.args.get("session_id", "")
    if not sid or "/" in sid or ".." in sid:
        return jsonify({"error": "bad session_id"}), 400
    session_path = SESSIONS_DIR / sid
    if not session_path.is_dir():
        return jsonify({"error": "no session"}), 404
    result = _finalize_session(session_path)
    if "error" in result:
        return jsonify(result), 400
    return jsonify(result), 202


@app.route("/api/record/cancel", methods=["POST"])
def record_cancel():
    sid = request.args.get("session_id", "")
    if not sid or "/" in sid or ".." in sid:
        return jsonify({"error": "bad session_id"}), 400
    session_path = SESSIONS_DIR / sid
    if session_path.is_dir():
        shutil.rmtree(session_path, ignore_errors=True)
    return jsonify({"ok": True})


@app.route("/api/record/sessions")
def record_sessions():
    """Liste aller laufenden/orphan Sessions, damit User sie ggf. manuell finalisieren kann."""
    out = []
    for p in SESSIONS_DIR.iterdir():
        if not p.is_dir():
            continue
        meta_file = p / "meta.json"
        if not meta_file.exists():
            continue
        try:
            meta = json.loads(meta_file.read_text())
        except Exception:
            continue
        chunks = list(p.glob("chunk-*.bin"))
        last_chunk = max((c.stat().st_mtime for c in chunks), default=meta_file.stat().st_mtime)
        total_size = sum(c.stat().st_size for c in chunks)
        out.append({
            "session_id": meta["id"],
            "created_at": meta["created_at"],
            "last_activity": last_chunk,
            "chunks": len(chunks),
            "size": total_size,
            "owner": meta.get("owner", ""),
        })
    return jsonify(out)


def session_cleanup_worker():
    """Hintergrund-Worker: finalisiert verwaiste Sessions nach Timeout."""
    while True:
        try:
            now = time.time()
            for session_path in list(SESSIONS_DIR.iterdir()):
                if not session_path.is_dir():
                    continue
                meta_file = session_path / "meta.json"
                if not meta_file.exists():
                    if now - session_path.stat().st_mtime > 600:
                        shutil.rmtree(session_path, ignore_errors=True)
                    continue
                chunks = list(session_path.glob("chunk-*.bin"))
                if not chunks:
                    # Leere Session > 10 min: löschen
                    if now - meta_file.stat().st_mtime > 600:
                        shutil.rmtree(session_path, ignore_errors=True)
                    continue
                last_chunk = max(c.stat().st_mtime for c in chunks)
                if now - last_chunk > SESSION_AUTO_FINALIZE_AFTER:
                    print(f"Auto-finalize orphan session {session_path.name} "
                          f"({len(chunks)} chunks, last {int(now - last_chunk)}s ago)",
                          flush=True)
                    _finalize_session(session_path)
        except Exception as e:
            print(f"Session cleanup error: {e}", flush=True)
        time.sleep(30)


threading.Thread(target=session_cleanup_worker, daemon=True).start()


@app.route("/api/upload", methods=["POST"])
def upload():
    files = request.files.getlist("files")
    if not files:
        return jsonify({"error": "No files provided"}), 400

    initial_prompt = request.form.get("initial_prompt", DEFAULT_PROMPT)
    model_name = request.form.get("model", WHISPER_MODEL)
    uploader = current_user(request) or DEFAULT_OWNER

    created_jobs = []
    upload_dir = Path(tempfile.mkdtemp(prefix="whisper_upload_"))

    for f in files:
        if not f.filename:
            continue
        ext = f.filename.rsplit(".", 1)[-1].lower() if "." in f.filename else ""
        if ext not in ALLOWED_EXTENSIONS:
            continue

        job_id = str(uuid.uuid4())
        safe_name = secure_filename(f.filename)
        dest = upload_dir / f"{job_id}_{safe_name}"
        f.save(str(dest))

        job = {
            "id": job_id,
            "user": uploader,
            "status": "queued",
            "progress": 0,
            "original_filename": f.filename,
            "file_path": str(dest),
            "initial_prompt": initial_prompt,
            "model": model_name,
            "created_at": time.time(),
            "segments": [],
            "full_text": "",
            "error": None,
            "cancelled": False,
        }

        with jobs_lock:
            jobs[job_id] = job

        job_queue.put(job_id)
        created_jobs.append({"id": job_id, "filename": f.filename})

    if not created_jobs:
        return jsonify({"error": "No valid files (allowed: m4a, mp3, wav, ogg, flac, webm)"}), 400

    return jsonify({"jobs": created_jobs}), 202


@app.route("/api/jobs")
def list_jobs():
    user = current_user(request)
    with jobs_lock:
        result = []
        for job in reversed(list(jobs.values())):
            if job.get("user") != user:
                continue
            result.append({
                "id": job["id"],
                "status": job["status"],
                "progress": job["progress"],
                "filename": job["original_filename"],
                "model": job.get("model", WHISPER_MODEL),
                "created_at": job["created_at"],
                "finished_at": job.get("finished_at"),
                "error": job.get("error"),
                "duration": job.get("duration"),
                "has_audio": bool(job.get("audio_file")),
            })
    return jsonify(result)


@app.route("/api/jobs/<job_id>")
def get_job(job_id):
    job = owned_job(job_id, current_user(request))
    if not job:
        return jsonify({"error": "Not found"}), 404
    return jsonify({
        "id": job["id"],
        "status": job["status"],
        "progress": job["progress"],
        "filename": job["original_filename"],
        "model": job.get("model", WHISPER_MODEL),
        "created_at": job["created_at"],
        "finished_at": job.get("finished_at"),
        "error": job.get("error"),
        "segments": job.get("segments", []),
        "full_text": read_transcript(job),
        "duration": job.get("duration"),
        "language": job.get("language"),
        "restored": job.get("restored", False),
        "has_audio": bool(job.get("audio_file")),
    })


@app.route("/api/jobs/<job_id>/cancel", methods=["POST"])
def cancel_job(job_id):
    if not owned_job(job_id, current_user(request)):
        return jsonify({"error": "Not found"}), 404
    with jobs_lock:
        job = jobs.get(job_id)
        if not job:
            return jsonify({"error": "Not found"}), 404
        if job["status"] in ("done", "error", "cancelled"):
            return jsonify({"error": "Cannot cancel finished job"}), 400
        job["cancelled"] = True
        job["status"] = "cancelling"
    return jsonify({"ok": True})


@app.route("/api/jobs/<job_id>/retry", methods=["POST"])
def retry_job(job_id):
    if not owned_job(job_id, current_user(request)):
        return jsonify({"error": "Not found"}), 404
    with jobs_lock:
        job = jobs.get(job_id)
        if not job:
            return jsonify({"error": "Not found"}), 404
        if job["status"] not in ("error", "cancelled"):
            return jsonify({"error": "Only failed/cancelled jobs can be retried"}), 400

        original_path = job.get("file_path", "")
        if not original_path or not os.path.exists(original_path):
            return jsonify({"error": "Originaldatei nicht mehr vorhanden, bitte erneut hochladen"}), 400

        job["status"] = "queued"
        job["progress"] = 0
        job["error"] = None
        job["cancelled"] = False
        job["segments"] = []
        job["full_text"] = ""

    job_queue.put(job_id)
    return jsonify({"ok": True})


@app.route("/api/jobs/<job_id>/delete", methods=["DELETE"])
def delete_job(job_id):
    if not owned_job(job_id, current_user(request)):
        return jsonify({"error": "Not found"}), 404
    with jobs_lock:
        job = jobs.pop(job_id, None)
    if not job:
        return jsonify({"error": "Not found"}), 404
    file_path = job.get("file_path", "")
    if file_path and os.path.exists(file_path):
        try:
            os.remove(file_path)
        except Exception:
            pass
    # Also drop the transcript. Without this the job would reappear on the next
    # restart, because _rehydrate_jobs() rebuilds the index from these files.
    transcript_file = job.get("transcript_file", "")
    if transcript_file and os.path.exists(transcript_file):
        try:
            os.remove(transcript_file)
        except Exception:
            pass
    audio_file = job.get("audio_file", "")
    drop_m4a_cache(audio_file)
    if audio_file and os.path.exists(audio_file):
        try:
            os.remove(audio_file)
        except Exception:
            pass
    return jsonify({"ok": True})


@app.route("/api/transcribe", methods=["POST"])
def api_transcribe():
    """Synchronous-style API: submit and get job ID back for polling."""
    f = request.files.get("file")
    if not f:
        return jsonify({"error": "No file provided"}), 400

    initial_prompt = request.form.get("initial_prompt", DEFAULT_PROMPT)
    model_name = request.form.get("model", WHISPER_MODEL)

    ext = f.filename.rsplit(".", 1)[-1].lower() if "." in f.filename else ""
    if ext not in ALLOWED_EXTENSIONS:
        return jsonify({"error": "Unsupported file type"}), 400

    job_id = str(uuid.uuid4())
    upload_dir = Path(tempfile.mkdtemp(prefix="whisper_upload_"))
    safe_name = secure_filename(f.filename)
    dest = upload_dir / f"{job_id}_{safe_name}"
    f.save(str(dest))

    job = {
        "id": job_id,
        "user": current_user(request) or DEFAULT_OWNER,
        "status": "queued",
        "progress": 0,
        "original_filename": f.filename,
        "file_path": str(dest),
        "initial_prompt": initial_prompt,
        "model": model_name,
        "created_at": time.time(),
        "segments": [],
        "full_text": "",
        "error": None,
        "cancelled": False,
    }

    with jobs_lock:
        jobs[job_id] = job

    job_queue.put(job_id)
    return jsonify({"job_id": job_id, "status": "queued"}), 202


@app.route("/api/jobs/<job_id>/audio")
def get_audio(job_id):
    """Stream the archived recording.

    conditional=True makes Flask honour Range requests, without which a player
    can only play straight through and cannot seek.
    """
    job = owned_job(job_id, current_user(request))
    if not job:
        return jsonify({"error": "Not found"}), 404
    audio_file = job.get("audio_file", "")
    if not audio_file or not os.path.exists(audio_file):
        return jsonify({"error": "Keine Aufnahme vorhanden"}), 404
    # ?download=1 turns this into a save instead of playback. Without
    # as_attachment the disposition is "inline", and the browser offers no way
    # to keep the file — which is what the player alone left us with.
    as_attachment = request.args.get("download", "") in ("1", "true", "yes")

    # ?format=m4a asks for something that plays anywhere. Formats that already
    # do are handed over unchanged — re-encoding them would only cost quality.
    if request.args.get("format", "") == "m4a" and \
            Path(audio_file).suffix.lower() in NEEDS_TRANSCODE:
        try:
            converted = m4a_for(audio_file)
        except subprocess.CalledProcessError as e:
            stderr = (e.stderr or b"").decode(errors="replace")[-400:]
            print(f"ffmpeg failed for {audio_file}: {stderr}", flush=True)
            return jsonify({"error": "Umwandlung fehlgeschlagen"}), 500
        return send_file(converted, conditional=True, mimetype="audio/mp4",
                         as_attachment=as_attachment,
                         download_name=converted.name)

    return send_file(audio_file, conditional=True,
                     mimetype=audio_mimetype(audio_file),
                     as_attachment=as_attachment,
                     download_name=Path(audio_file).name)


@app.route("/api/jobs/<job_id>/audio", methods=["DELETE"])
def delete_audio(job_id):
    """Drop the recording but keep the transcript.

    The recording is the bulky half; the text is usually worth keeping. There
    is no automatic retention — this only ever runs when someone asks for it.
    """
    if not owned_job(job_id, current_user(request)):
        return jsonify({"error": "Not found"}), 404
    with jobs_lock:
        job = jobs.get(job_id)
        if not job:
            return jsonify({"error": "Not found"}), 404
        audio_file = job.get("audio_file", "")
        job["audio_file"] = ""
    drop_m4a_cache(audio_file)
    if audio_file and os.path.exists(audio_file):
        try:
            os.remove(audio_file)
        except Exception as e:
            return jsonify({"error": f"Löschen fehlgeschlagen: {e}"}), 500
    return jsonify({"ok": True})


@app.route("/api/transcripts/search")
def search_transcripts():
    """Full-text search straight over the files on disk.

    Deliberately independent of the in-memory job index: the transcripts are
    the durable artefact, the index is derived from them.
    """
    user = current_user(request)
    query = (request.args.get("q") or "").strip().lower()
    if not query:
        return jsonify([])
    try:
        limit = max(1, min(int(request.args.get("limit", 20)), 200))
    except (TypeError, ValueError):
        limit = 20

    # Newest first — filenames start with the timestamp.
    with jobs_lock:
        by_path = {j.get("transcript_file"): j["id"] for j in jobs.values()}

    results = []
    for path in sorted((TRANSCRIPTS_DIR / user).glob("*.txt"), reverse=True):
        if len(results) >= limit:
            break
        if path.name.startswith("."):
            continue
        try:
            if path.stat().st_size == 0:
                continue
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        idx = text.lower().find(query)
        if idx < 0:
            continue
        start = max(0, idx - 120)
        end = min(len(text), idx + len(query) + 120)
        results.append({
            "id": by_path.get(str(path)) or _transcript_job_id(f"{user}/{path.name}"),
            "filename": path.name,
            "created_at": path.stat().st_mtime,
            "snippet": ("…" if start > 0 else "")
            + text[start:end].strip()
            + ("…" if end < len(text) else ""),
        })
    return jsonify(results)


@app.route("/api/download/<job_id>/<fmt>")
def download_result(job_id, fmt):
    job = owned_job(job_id, current_user(request))
    if not job or job["status"] != "done":
        return jsonify({"error": "Not ready"}), 404

    segments = job.get("segments", [])
    full_text = read_transcript(job)
    base_name = Path(job["original_filename"]).stem

    if fmt == "txt":
        return Response(
            full_text,
            mimetype="text/plain",
            headers={"Content-Disposition": f'attachment; filename="{base_name}.txt"'},
        )
    elif fmt == "json":
        data = json.dumps({"segments": segments, "full_text": full_text}, ensure_ascii=False, indent=2)
        return Response(
            data,
            mimetype="application/json",
            headers={"Content-Disposition": f'attachment; filename="{base_name}.json"'},
        )
    elif fmt == "srt":
        srt_lines = []
        for i, seg in enumerate(segments, 1):
            start = _seconds_to_srt(seg["start"])
            end = _seconds_to_srt(seg["end"])
            srt_lines.append(f"{i}\n{start} --> {end}\n{seg['text']}\n")
        srt_content = "\n".join(srt_lines)
        return Response(
            srt_content,
            mimetype="text/plain",
            headers={"Content-Disposition": f'attachment; filename="{base_name}.srt"'},
        )
    else:
        return jsonify({"error": "Unknown format"}), 400


def _seconds_to_srt(seconds: float) -> str:
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    ms = int((seconds % 1) * 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=False, threaded=True)
