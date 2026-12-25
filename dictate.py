#!/usr/bin/env python3
"""Cœur de la dictée vocale.

Usage :
  dictate.py            -> toggle (1er appel = enregistre, 2e = transcrit+colle)
  dictate.py mode NAME  -> change le mode courant
  dictate.py cycle      -> passe au mode suivant
  dictate.py get-mode   -> affiche le mode courant (label)
  dictate.py list-modes -> liste les modes (json)
  dictate.py status     -> "recording" ou "idle"
"""
import http.client
import io
import json
import math
import os
import array
import contextlib
import fcntl
import glob
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import wave

DIR = os.environ.get("MEGAWHISPER_DIR") or os.path.expanduser(
    "~/.local/share/whisper-dictation")
VENV_PY = os.path.join(DIR, "venv", "bin", "python")
DAEMON = os.path.join(DIR, "daemon.py")
SOCK = os.path.join(DIR, "daemon.sock")
WAV = os.path.join(DIR, "recording.wav")
PIDFILE = os.path.join(DIR, "recording.pid")
LIVEFILE = os.path.join(DIR, "recording.live")  # encodeur Opus en direct
LOCKFILE = os.path.join(DIR, "toggle.lock")
PRESSFILE = os.path.join(DIR, "toggle.press")
CONFIG = os.path.join(DIR, "config.json")
STATEFILE = os.path.join(DIR, "state")
MUTEFILE = os.path.join(DIR, "muted_sinks.json")
SOUNDS = os.path.join(DIR, "sounds")
TIMINGS = os.path.join(DIR, "timings.log")
HISTORY = os.path.join(DIR, "history.jsonl")
# Certaines API derrière Cloudflare (Groq) rejettent le User-Agent par défaut de
# Python (« Python-urllib ») avec une erreur 403. On en envoie un explicite.
YDOTOOL_SOCKET = "/run/ydotool.socket"  # voir packaging/ydotool.conf
USER_AGENT = "MegaWhisper/1.0"
OLLAMA_URL = "http://localhost:11434/api/generate"
# Modèles Groq par défaut (vérifiés le 22/09/2026 sur de vraies dictées) :
# large-v3 est plus fidèle que turbo en français (turbo saute parfois une phrase) ;
# qwen3.8-27b corrige sans reformuler, là où gpt-oss réécrit trop.
DEFAULT_GROQ_STT = "whisper-large-v3"
DEFAULT_GROQ_LLM = "qwen/qwen3.8-27b"
# Replis tentés dans l'ordre si le modèle configuré échoue ou a été retiré
# (llama-3.1-8b-instant a disparu de Groq sans prévenir : le mode Propre
# renvoyait le brut en silence pendant des semaines).
GROQ_STT_FALLBACKS = ["whisper-large-v3", "whisper-large-v3-turbo"]
GROQ_LLM_FALLBACKS = ["qwen/qwen3.8-27b", "openai/gpt-oss-120b"]
# Hallucinations classiques de Whisper sur un silence ou un clip très court.
HALLUCINATIONS = {
    "merci", "merci.", "merci !", "merci beaucoup.", "thank you", "thank you.",
    "thanks for watching!", "merci d'avoir regardé.", "sous-titrage st' 501",
    "sous-titres réalisés para la communauté d'amara.org",
    "sous-titres réalisés par la communauté d'amara.org", "you", "bye.", "au revoir.",
}
# Génériques de sous-titres appris par Whisper : jamais dictés, retirés partout.
SUBTITLE_JUNK = re.compile(
    r"\s*(?:sous-titrage\s+(?:st'?\s*501|(?:société\s+)?radio-canada)"
    r"|sous-titres\s+réalisés\s+(?:par|pour)\s+la\s+communauté\s+d'amara\.org"
    r"|merci\s+d'avoir\s+regardé(?:\s+(?:cette|la)\s+vidéo|(?=\s*(?:[.!]|$)))"
    r"|thanks\s+for\s+watching)\s*[.!]*", re.IGNORECASE)
# « Thank you » ajouté au bout d'une dictée en français, dans le silence final.
TRAILING_THANKS = re.compile(r"(?:(?:^|(?<=\W))\s*thank\s+you\b[\s.!…]*)+$", re.IGNORECASE)


def strip_hallucinations(text, lang):
    """Retire les phrases que Whisper invente pendant les silences."""
    text = SUBTITLE_JUNK.sub(" ", text.replace("’", "'")) \
        if SUBTITLE_JUNK.search(text.replace("’", "'")) else text
    if lang == "fr":
        text = TRAILING_THANKS.sub("", text)
    return text.strip()


# ---------- sons (début / fin de dictée) ----------
def play_sound(name, block=False):
    try:
        cfg = load_config()
    except Exception:
        cfg = {}
    if not cfg.get("sounds", True):
        return
    path = os.path.join(SOUNDS, name)
    if not os.path.exists(path):
        return
    try:
        vol = max(0, min(100, int(cfg.get("sound_volume", 100))))
    except Exception:
        vol = 100
    args = ["paplay", f"--volume={int(vol / 100 * 65536)}", path]
    try:
        if block:
            subprocess.run(args, check=False)
        else:
            subprocess.Popen(args, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
    except FileNotFoundError:
        pass


# ---------- config ----------
def load_config():
    with open(CONFIG) as f:
        return json.load(f)


# ---------- état (remplace les pop-ups de notification) ----------
def set_state(state):
    """Écrit l'état courant : idle / recording / transcribing / rewriting / done / error.
    Les interfaces (app, extension) lisent ce fichier pour animer leur icône."""
    try:
        tmp = STATEFILE + ".tmp"
        with open(tmp, "w") as f:
            f.write(state)
        os.replace(tmp, STATEFILE)
    except Exception:
        pass


def set_progress(state):
    """Comme set_state, mais pour le traitement d'une dictée terminée : si une
    nouvelle dictée est déjà en cours, son icône « enregistrement » reste affichée."""
    if not is_recording():
        set_state(state)


# ---------- mute audio pendant la dictée ----------
def _sink_names():
    out = subprocess.check_output(["pactl", "list", "short", "sinks"], text=True)
    names = []
    for line in out.splitlines():
        parts = line.split("\t") if "\t" in line else line.split()
        if len(parts) >= 2:
            names.append(parts[1])
    return names


def mute_outputs():
    """Mute toutes les sorties non déjà mutées ; mémorise lesquelles pour les restaurer."""
    muted = []
    try:
        for name in _sink_names():
            try:
                st = subprocess.check_output(
                    ["pactl", "get-sink-mute", name], text=True).strip().lower()
            except Exception:
                continue
            if "no" in st:  # n'était pas mutée → on la mute et on la note
                subprocess.run(["pactl", "set-sink-mute", name, "1"], check=False)
                muted.append(name)
    except Exception:
        pass
    try:
        with open(MUTEFILE, "w") as f:
            json.dump(muted, f)
    except Exception:
        pass


def restore_outputs():
    """Restaure (démute) uniquement les sorties qu'on avait coupées."""
    try:
        with open(MUTEFILE) as f:
            muted = json.load(f)
    except Exception:
        muted = []
    for name in muted:
        subprocess.run(["pactl", "set-sink-mute", name, "0"], check=False)
    try:
        os.remove(MUTEFILE)
    except Exception:
        pass


def save_config(cfg):
    tmp = CONFIG + ".tmp"
    with open(tmp, "w") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)
    os.replace(tmp, CONFIG)


# ---------- notifications (désactivables ; l'état passe surtout par l'icône) ----------
def notify(msg, urgency="normal", icon="audio-input-microphone-symbolic", force=False):
    """force=True : affiché même si les notifications sont coupées — réservé aux
    problèmes que l'utilisateur doit savoir (IA en panne, micro inaccessible…)."""
    try:
        cfg = load_config()
    except Exception:
        cfg = {}
    if not force and not cfg.get("notifications", False):
        return
    try:
        # sans attendre : le 09/12/2026, GNOME figé a retardé une dictée de 12 s
        subprocess.Popen(
            ["notify-send", "-t", "2500", "-u", urgency,
             "-i", icon, "-a", "Dictée vocale", "Dictée vocale", msg],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except FileNotFoundError:
        pass


# ---------- daemon ----------
def daemon_request(req, timeout=120):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    s.connect(SOCK)
    s.sendall(json.dumps(req).encode("utf-8"))
    buf = b""
    while True:
        chunk = s.recv(65536)
        if not chunk:
            break
        buf += chunk
    s.close()
    return json.loads(buf.decode("utf-8"))


def ensure_daemon():
    # déjà vivant ?
    try:
        daemon_request({"cmd": "ping"}, timeout=2)
        return
    except Exception:
        pass
    # le démarrer, détaché
    subprocess.Popen(
        [VENV_PY, DAEMON],
        stdout=open(os.path.join(DIR, "daemon.log"), "a"),
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    # attendre qu'il réponde
    for _ in range(50):
        time.sleep(0.2)
        try:
            daemon_request({"cmd": "ping"}, timeout=2)
            return
        except Exception:
            continue


# ---------- post-traitement IA ----------
def _clean_llm_output(text):
    """Retire les enrobages fréquents que le modèle ajoute malgré la consigne."""
    # retire un éventuel bloc de réflexion <think>…</think> (modèles type qwen3)
    if "<think>" in text:
        text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL)
        text = text.replace("<think>", "").replace("</think>", "")
    text = text.strip()
    # guillemets entourant toute la réponse
    if len(text) >= 2 and text[0] in "\"«“'" and text[-1] in "\"»”'":
        text = text[1:-1].strip()
    # préfixes parasites en début de réponse
    low = text.lower()
    for pref in ("corrigé :", "corrigé:", "texte corrigé :", "texte corrigé:",
                 "voici le prompt :", "voici le prompt:", "prompt :", "prompt:",
                 "voici le texte corrigé :", "réponse :", "réponse:"):
        if low.startswith(pref):
            text = text[len(pref):].strip()
            break
    return text


OLLAMA_CHAT_URL = "http://localhost:11434/api/chat"


def ollama_process(text, mode, cfg):
    model = cfg.get("ollama_model", "qwen3.5:4b")
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": _system_prompt(mode, cfg)},
            {"role": "user", "content": f"<texte>\n{text}\n</texte>"},
        ],
        "stream": False,
        "keep_alive": cfg.get("ollama_keep_alive", "5m"),
        "options": {"temperature": 0.1},
    }
    # modèles à "réflexion" (qwen3/3.5…) : mode direct via le paramètre think
    if "qwen3" in model:
        payload["think"] = False
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        OLLAMA_CHAT_URL, data=data, headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        out = json.loads(resp.read().decode("utf-8"))
    return _clean_llm_output(out.get("message", {}).get("content", ""))


# ---------- connexion HTTPS réutilisée ----------
_conns = {}  # hôte -> connexion libre, déjà ouverte
_warming = {}  # hôte -> thread qui ouvre la connexion


def _connect(host):
    conn = http.client.HTTPSConnection(host, timeout=15)
    conn.connect()
    return conn


def warm_connection(host):
    """Ouvre la connexion en arrière-plan (0,2 à 0,6 s en 4G) pendant que
    l'enregistrement se termine ; transcription et IA s'en servent ensuite."""
    def run():
        try:
            _conns[host] = _connect(host)
        except Exception:
            pass  # http_post réessaiera et signalera l'erreur
    _warming[host] = threading.Thread(target=run, daemon=True)
    _warming[host].start()


def http_post(url, body, headers, timeout):
    """POST qui garde la connexion ouverte pour l'appel suivant. Mêmes exceptions
    que urllib : HTTPError (réponse >= 400) ou URLError (réseau)."""
    if urllib.request.getproxies().get("https"):
        req = urllib.request.Request(url, data=body, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    parts = urllib.parse.urlsplit(url)
    thread = _warming.pop(parts.netloc, None)
    if thread:
        thread.join()
    conn = _conns.pop(parts.netloc, None)
    reused = conn is not None
    while True:
        try:
            conn = conn or _connect(parts.netloc)
            conn.sock.settimeout(timeout)
            conn.request("POST", parts.path, body, headers)
            resp = conn.getresponse()
            data = resp.read()
            break
        except (OSError, http.client.HTTPException) as e:
            if conn:
                conn.close()
            conn = None
            if reused and not isinstance(e, TimeoutError):
                reused = False  # connexion fermée entre-temps : une neuve, une fois
                continue
            raise urllib.error.URLError(e) from e
    if resp.will_close:
        conn.close()
    else:
        _conns[parts.netloc] = conn
    if resp.status >= 400:
        raise urllib.error.HTTPError(url, resp.status, resp.reason, resp.headers,
                                     io.BytesIO(data))
    return data


GROQ_CHAT_URL = "https://api.groq.com/openai/v1/chat/completions"


def _system_prompt(mode, cfg):
    """Prompt système du mode + le vocabulaire de l'utilisateur, pour que l'IA
    sache écrire « Groq » là où Whisper a entendu « groc »."""
    system = mode.get("system", "")
    vocab = build_hotwords(cfg)
    if vocab:
        system += ("\n\nVocabulaire de l'utilisateur (à écrire exactement ainsi quand "
                   f"un mot mal transcrit y ressemble) : {vocab}.")
    confusions = cfg.get("confusions") or {}
    if confusions:
        system += ("\n\nMots souvent mal entendus, à corriger SEULEMENT si le contexte "
                   "s'y prête, sinon les laisser : "
                   + " ; ".join(f"« {k} » pour « {v} »" for k, v in confusions.items())
                   + ".")
    if vocab or confusions:  # vu en mode Prompt : l'IA recopiait la liste
        system += "\n\nCes listes sont une aide pour toi : n'en parle jamais dans la réponse."
    return system


def _model_chain(configured, fallbacks):
    chain = [configured] if configured else []
    return chain + [m for m in fallbacks if m not in chain]


def groq_llm(text, mode, cfg, model=None):
    """Correction/reformulation via Groq (cloud, rapide) — même rôle qu'ollama_process."""
    key = cfg.get("groq_api_key", "").strip()
    if not key:
        raise RuntimeError("clé API Groq manquante")
    model = model or cfg.get("groq_llm_model", DEFAULT_GROQ_LLM)
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": _system_prompt(mode, cfg)},
            {"role": "user", "content": f"<texte>\n{text}\n</texte>"},
        ],
        "temperature": 0.1,
        "stream": False,
        # ~3 caractères par token en français : large marge, sans trop réserver, car
        # Groq compte ce plafond dans la limite par minute (8000 tokens)
        "max_completion_tokens": max(1024, len(text) // 2 + 256),
    }
    # modèles à raisonnement : réponse directe, sans réflexion (latence, troncature)
    if "gpt-oss" in model:
        payload["reasoning_effort"] = "low"
        payload["include_reasoning"] = False
    elif "qwen3" in model:
        payload["reasoning_effort"] = "none"
    data = json.dumps(payload).encode("utf-8")
    out = json.loads(http_post(GROQ_CHAT_URL, data, {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
    }, timeout=90))
    choice = out["choices"][0]
    if choice.get("finish_reason") == "length":
        raise RuntimeError("réponse tronquée")
    return _clean_llm_output(choice["message"]["content"])


def _http_err(e):
    """Message lisible d'une erreur HTTP d'API (corps JSON « error.message »)."""
    if isinstance(e, urllib.error.HTTPError):
        try:
            body = json.loads(e.read().decode())
            msg = (body.get("error") or {}).get("message") if isinstance(
                body.get("error"), dict) else None
            return f"HTTP {e.code} : " + str(msg or body.get("message") or body.get("detail"))
        except Exception:
            return f"HTTP {e.code}"
    return str(e)


def llm_improve(text, mode, cfg):
    """Améliore le texte via le backend choisi : 'groq' (cloud, rapide) ou 'ollama'
    (local). Chaque modèle Groq de la chaîne est essayé, puis Ollama.
    Retourne (texte, moteur_utilisé) ; lève une exception si tout a échoué."""
    errors = []
    if cfg.get("llm_backend", "ollama") == "groq" and cfg.get("groq_api_key", "").strip():
        for model in _model_chain(cfg.get("groq_llm_model"), GROQ_LLM_FALLBACKS):
            try:
                return groq_llm(text, mode, cfg, model), f"groq/{model}"
            except Exception as e:
                errors.append(f"{model} : {_http_err(e)}")
    try:
        return ollama_process(text, mode, cfg), f"ollama/{cfg.get('ollama_model', '?')}"
    except Exception as e:
        errors.append(f"ollama : {e}")
    raise RuntimeError(" | ".join(errors))


# ---------- transcription cloud (Groq, optionnelle) ----------
GROQ_URL = "https://api.groq.com/openai/v1/audio/transcriptions"


OPUS_ARGS = ["-c:a", "libopus", "-b:a", "20k"]


def start_live_encoder(pid):
    """Encode en Opus PENDANT la dictée : `tail` suit le WAV qu'écrit arecord et
    s'arrête avec lui. À la fin de la parole le fichier est déjà prêt, alors que
    l'encodage après coup prenait ~3 s pour 2 min (mesuré le 23/12/2026).
    Le WAV reste la référence : au moindre doute, on réencode."""
    if not shutil.which("ffmpeg"):
        return
    ogg = os.path.join(DIR, f"live-{pid}.ogg")
    for old in glob.glob(os.path.join(DIR, "live-*.ogg")):  # restes d'un plantage
        try:
            if time.time() - os.path.getmtime(old) > 3600:
                os.remove(old)
        except OSError:
            pass
    try:
        tail = subprocess.Popen(
            ["tail", "-c", "+1", "-s", "0.05", "-f", f"--pid={pid}", WAV],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
        enc = subprocess.Popen(
            ["ffmpeg", "-y", "-loglevel", "error", "-f", "wav", "-ignore_length", "1",
             "-i", "pipe:0", *OPUS_ARGS, ogg],
            stdin=tail.stdout, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True)
        tail.stdout.close()
        with open(LIVEFILE, "w") as f:
            json.dump({"pid": pid, "enc_pid": enc.pid, "ogg": ogg}, f)
    except Exception:
        pass


def take_live_encoder(pid):
    """Récupère (et retire) la fiche de l'encodeur de CETTE dictée, sinon None."""
    try:
        with open(LIVEFILE) as f:
            live = json.load(f)
        os.remove(LIVEFILE)
        return live if live.get("pid") == pid else None
    except Exception:
        return None


def _ogg_duration(path):
    """Durée (s) d'un Ogg Opus terminé proprement, 0 sinon (dernière page Ogg)."""
    try:
        with open(path, "rb") as f:
            f.seek(max(0, os.path.getsize(path) - 65536))
            data = f.read()
        i = data.rfind(b"OggS")
        if i < 0 or not data[i + 5] & 4:  # drapeau « fin de flux »
            return 0.0
        return int.from_bytes(data[i + 6:i + 14], "little") / 48000
    except Exception:
        return 0.0


def finish_live_encoder(live, wav, audio_s):
    """Attend la fin de l'encodeur et range l'Opus à côté du WAV.
    Fichier incomplet ou en retard : supprimé, _opus_path réencodera."""
    if not live:
        return
    ogg = live["ogg"]
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        try:
            with open(f"/proc/{live['enc_pid']}/cmdline", "rb") as f:
                if ogg.encode() not in f.read():
                    break
        except OSError:
            break
        time.sleep(0.02)
    try:
        if abs(_ogg_duration(ogg) - audio_s) < 0.3:
            os.replace(ogg, wav[:-4] + ".ogg")
        else:
            os.remove(ogg)
    except OSError:
        pass


def _opus_path(wav):
    """Transcode le WAV en Opus (petit) pour un upload cloud léger et fiable.
    Retourne le chemin .ogg, ou None si ffmpeg est absent ou échoue."""
    if not shutil.which("ffmpeg"):
        return None
    out = wav[:-4] + ".ogg"
    if _ogg_duration(out):  # déjà encodé pendant la dictée
        return out
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-i", wav, *OPUS_ARGS, out],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=30)
        return out if os.path.exists(out) and os.path.getsize(out) > 0 else None
    except Exception:
        return None


_retries = []  # envois ratés de la dictée en cours, notés dans timings.log


def _cloud_transcribe(url, key, fields, wav):
    """POST multipart OpenAI-compatible (/v1/audio/transcriptions), commun à Groq
    et Mistral. fields = liste de (nom, valeur) ; un nom peut se répéter."""
    # Upload compressé en Opus (~15x plus léger) : plus rapide, et évite les
    # coupures de connexion sur les longues dictées. Repli sur le WAV brut.
    opus = _opus_path(wav)
    path, fname, ctype = (opus, "rec.ogg", "audio/ogg") if opus \
        else (wav, "rec.wav", "audio/wav")
    boundary = "----wddictate" + str(os.getpid())
    with open(path, "rb") as f:
        audio = f.read()
    body = b"".join(
        (f'--{boundary}\r\nContent-Disposition: form-data; '
         f'name="{name}"\r\n\r\n{value}\r\n').encode()
        for name, value in fields if value)
    body += (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
             f'filename="{fname}"\r\nContent-Type: {ctype}\r\n\r\n').encode()
    body += audio + b"\r\n"
    body += f"--{boundary}--\r\n".encode()
    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": f"multipart/form-data; boundary={boundary}",
        "User-Agent": USER_AGENT,
    }
    # ~1 s de calcul par minute d'audio côté serveur : large marge pour l'upload
    timeout = 60 + len(audio) / 20000
    try:
        last_err = None
        for attempt in range(3):  # réessais sur erreurs transitoires (reset, 429, 5xx)
            t0 = time.monotonic()
            try:
                out = json.loads(http_post(url, body, headers, timeout))
                return out.get("text", "").strip()
            except urllib.error.HTTPError as e:
                if e.code < 500 and e.code != 429:
                    raise
                last_err = e
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                last_err = e
            _retries.append(f"{time.monotonic() - t0:.1f}s {last_err}".replace("\n", " ")[:80])
            time.sleep(0.6 * (attempt + 1))
        raise last_err
    finally:
        if opus and wav == WAV:  # l'Opus d'une dictée archivée est conservé
            try:
                os.remove(opus)
            except Exception:
                pass


def groq_transcribe(wav, cfg, prompt="", model=None):
    key = cfg.get("groq_api_key", "").strip()
    if not key:
        raise RuntimeError("clé API Groq manquante")
    model = model or cfg.get("groq_model", DEFAULT_GROQ_STT)
    return _cloud_transcribe(GROQ_URL, key, [
        ("model", model), ("language", cfg.get("language", "") or "fr"),
        ("prompt", prompt), ("response_format", "json")], wav)


MISTRAL_URL = "https://api.mistral.ai/v1/audio/transcriptions"


def mistral_transcribe(wav, cfg):
    """Mistral Voxtral : meilleurs scores publiés en français (sept. 2026).
    Pas de « prompt » : le vocabulaire passe par context_bias (≤ 100 termes,
    un champ par terme)."""
    key = cfg.get("mistral_api_key", "").strip()
    if not key:
        raise RuntimeError("clé API Mistral manquante")
    vocab = [t.strip() for t in build_hotwords(cfg).split(",") if t.strip()][:100]
    fields = [("model", cfg.get("mistral_model", "voxtral-mini-latest"))]
    if cfg.get("language"):
        fields.append(("language", cfg["language"]))
    fields += [("context_bias", t) for t in vocab]
    return _cloud_transcribe(MISTRAL_URL, key, fields, wav)


# ---------- vocabulaire, contexte, remplacements ----------
def build_hotwords(cfg):
    """Jargon (config 'vocabulary') joint pour biaiser la transcription."""
    vocab = cfg.get("vocabulary", [])
    terms = vocab.split(",") if isinstance(vocab, str) else [str(t) for t in vocab]
    return ", ".join(t.strip() for t in terms if t.strip())


def build_whisper_prompt(cfg):
    """Prompt pour Whisper. Whisper imite le STYLE du prompt : une vraie phrase
    ponctuée dans la langue de la dictée donne une sortie ponctuée et bien
    orthographiée (mesuré : « groc » → « Groq », ponctuation correcte)."""
    vocab = build_hotwords(cfg)
    if cfg.get("language", "fr") == "en":
        head = "Dictation in English, with technical terms"
    else:
        head = "Dictée en français, avec des termes techniques en anglais"
    return (f"{head} : {vocab}." if vocab else head + ".")[:800]


def _clipboard_snippet():
    """Court extrait du presse-papier (une ligne, tronquée), comme indice de contexte."""
    try:
        out = subprocess.check_output(
            ["wl-paste", "-n"], text=True, timeout=1, stderr=subprocess.DEVNULL)
    except Exception:
        return ""
    return " ".join(out.split())[:120]


def _active_window_title():
    """Titre de la fenêtre active si le compositeur l'expose en CLI.
    GNOME (Wayland) ne le permet pas ; Sway et Hyprland oui."""
    try:
        if shutil.which("swaymsg"):
            tree = json.loads(subprocess.check_output(
                ["swaymsg", "-t", "get_tree"], text=True, timeout=1))
            stack = [tree]
            while stack:
                node = stack.pop()
                if node.get("focused") and node.get("name"):
                    return node["name"]
                stack.extend(node.get("nodes", []) + node.get("floating_nodes", []))
        elif shutil.which("hyprctl"):
            return json.loads(subprocess.check_output(
                ["hyprctl", "activewindow", "-j"], text=True, timeout=1)).get("title", "")
    except Exception:
        pass
    return ""


def build_context(cfg):
    """Indice de contexte court (fenêtre active + presse-papier) pour guider la
    transcription. Volontairement bref et tronqué : jamais le texte brut entier."""
    if not cfg.get("context_injection", True):
        return ""
    clip = _clipboard_snippet()
    # éviter de réinjecter notre propre sortie : on vient souvent de copier la
    # dictée précédente dans le presse-papier.
    try:
        with open(os.path.join(DIR, "last.txt")) as f:
            last = " ".join(f.read().split())
        if clip and last and clip in last:
            clip = ""
    except Exception:
        pass
    bits = [b for b in (_active_window_title(), clip) if b]
    return " · ".join(bits)[:200]


def apply_replacements(text, cfg):
    """Remplacements littéraux (config 'replacements'), insensibles à la casse,
    sur mots entiers — ex. k8s -> Kubernetes."""
    reps = cfg.get("replacements", {})
    if not reps or not text:
        return text
    for pat, rep in reps.items():
        if pat:
            text = re.sub(r"\b" + re.escape(pat) + r"\b", rep, text, flags=re.IGNORECASE)
    return text


def do_transcribe(cfg, wav=WAV):
    """Transcrit selon le moteur choisi ; repli local si le cloud échoue.
    Le vocabulaire (jargon) guide les deux moteurs ; l'indice de contexte
    (presse-papier / fenêtre) n'est utilisé qu'en local, pour rester privé.
    Retourne (texte, moteur_réellement_utilisé)."""
    backend = cfg.get("transcribe_backend", "local")
    hotwords = build_hotwords(cfg)
    if backend == "mistral" and cfg.get("mistral_api_key", "").strip():
        try:
            return (mistral_transcribe(wav, cfg),
                    f"mistral/{cfg.get('mistral_model', 'voxtral-mini-latest')}")
        except Exception as e:
            notify(f"Mistral indisponible — repli sur Groq/local.\n{_http_err(e)}",
                   "normal")
            backend = "groq"  # repli : Groq s'il y a une clé, sinon local
    if backend == "groq" and cfg.get("groq_api_key", "").strip():
        errors = []
        for model in _model_chain(cfg.get("groq_model"), GROQ_STT_FALLBACKS):
            try:
                # Pas de prompt par défaut : mesuré le 22/09/2026, un prompt de
                # vocabulaire fait SAUTER des phrases entières à Whisper (jusqu'à
                # la moitié d'un clip) voire inventer « merci d'avoir regardé ».
                # Le jargon est corrigé ensuite par l'IA, qui reçoit le vocabulaire.
                prompt = build_whisper_prompt(cfg) if cfg.get("whisper_prompt") else ""
                return (groq_transcribe(wav, cfg, prompt=prompt, model=model),
                        f"groq/{model}")
            except urllib.error.HTTPError as e:
                errors.append(f"{model} : {_http_err(e)}")
                if e.code in (401, 403):
                    break  # clé refusée : inutile d'essayer un autre modèle
            except Exception as e:
                errors.append(f"{model} : {e}")
                break  # réseau : les autres modèles échoueraient pareil
        notify("Groq indisponible — transcription locale (plus lente).\n"
               + " | ".join(errors), "normal")
    ensure_daemon()
    resp = daemon_request({
        "cmd": "transcribe", "wav": wav, "lang": cfg.get("language", ""),
        "hotwords": hotwords or None,
        "initial_prompt": build_context(cfg) or None,
        "beam_size": int(cfg.get("beam_size", 5)),
    })
    if "error" in resp and not resp.get("text"):
        raise RuntimeError(resp["error"])
    return resp.get("text", "").strip(), f"local/{cfg.get('model', '?')}"


# ---------- presse-papier ----------
def to_clipboard(text):
    p = subprocess.Popen(["wl-copy"], stdin=subprocess.PIPE)
    p.communicate(text.encode("utf-8"))


def auto_paste(cfg):
    """Colle le texte au curseur (Ctrl+V) si activé et si ydotool est disponible.
    Surtout utile déclenché par un raccourci global (le focus reste sur ton appli)."""
    if not cfg.get("auto_paste", False) or not shutil.which("ydotool"):
        return
    try:
        time.sleep(0.12)  # laisser le presse-papier se mettre en place
        # Ctrl+V via codes d'évènements Linux : LEFTCTRL=29, V=47
        subprocess.run(["ydotool", "key", "29:1", "47:1", "47:0", "29:0"],
                       check=False, timeout=5,
                       env={**os.environ, "YDOTOOL_SOCKET": YDOTOOL_SOCKET},
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


# ---------- actions ----------
@contextlib.contextmanager
def toggle_lock():
    """Un seul appui traité à la fois : un double appui rapide lançait deux micros."""
    with open(LOCKFILE, "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def is_key_repeat(gap=0.8):
    """Vrai si l'appui précédent date de moins de `gap` s. Touche gardée enfoncée,
    GNOME relance le raccourci après 0,5 s puis toutes les 30 ms (53 fois le
    23/12/2026 : la dictée démarrait et s'arrêtait en boucle). Chaque appui, même
    ignoré, repousse l'échéance : seul le premier compte."""
    with open(PRESSFILE, "a+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.seek(0)
        now = time.monotonic()
        try:
            last = float(f.read())
        except ValueError:
            last = -gap
        f.truncate(0)
        f.write(str(now))
        return 0 <= now - last < gap


def is_recording():
    return os.path.exists(PIDFILE)


def _read_pid():
    try:
        with open(PIDFILE) as f:
            return int(f.read().strip())
    except Exception:
        return None


def _is_arecord(pid):
    """Vrai si pid est bien NOTRE arecord (et pas un pid recyclé par un autre process)."""
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return b"arecord" in f.read()
    except Exception:
        return False


def start_recording():
    """Lance le micro. Retourne le pid d'arecord, ou None s'il est inaccessible.
    À appeler sous le verrou de main() ; la suite (mute) est dans after_start()."""
    try:
        os.remove(WAV)  # jamais de reste d'une dictée précédente
    except FileNotFoundError:
        pass
    proc = subprocess.Popen(
        ["arecord", "-q", "-f", "S16_LE", "-r", "16000", "-c", "1", WAV],
        stderr=subprocess.PIPE, start_new_session=True,
    )
    with open(PIDFILE, "w") as f:
        f.write(str(proc.pid))
    set_state("recording")
    time.sleep(0.15)
    if proc.poll() is not None:  # micro occupé / absent : le dire tout de suite
        os.remove(PIDFILE)
        err = proc.stderr.read().decode(errors="replace").strip()
        set_state("error")
        notify(f"Micro inaccessible : {err or 'arecord a échoué'}", "critical",
               icon="dialog-error-symbolic", force=True)
        return None
    if load_config().get("transcribe_backend", "local") != "local":
        start_live_encoder(proc.pid)
    return proc.pid


def after_start(pid):
    cfg = load_config()
    if cfg.get("mute_while_speaking", False):
        with toggle_lock():  # l'arrêt a pu passer entre-temps : ne pas laisser muet
            if _read_pid() == pid:
                mute_outputs()
    notify("Enregistrement en cours — réappuie pour arrêter",
           icon="media-record-symbolic")


def _voice_end(f, start):
    """Position (octets) de la fin du dernier passage parlé après `start`, sinon None.
    Parole = 0,3 s d'affilée nettement au-dessus du bruit de fond du moment."""
    f.seek(start)
    step = 3200  # 100 ms
    levels = []
    while len(data := f.read(step)) == step:
        pcm = array.array("h", data)[::4]
        rms = (sum(x * x for x in pcm) / len(pcm)) ** 0.5
        levels.append(20 * math.log10(max(rms, 1) / 32768))
    if not levels:
        return None
    floor = sorted(levels)[len(levels) // 5]
    limit = max(-50, min(floor + 8, -30))
    run, end = 0, None
    for i, level in enumerate(levels):
        run = run + 1 if level > limit else 0
        if run >= 3:
            end = start + (i + 1) * step
    return end


def watch_silence(pid, minutes, poll=20):
    """Attend la fin de la dictée. Retourne la position de la dernière parole après
    `minutes` de silence (micro oublié), ou None si la dictée s'arrête normalement."""
    # arecord est notre enfant : sans ceci il resterait « zombie » après l'arrêt,
    # et l'encodeur l'attendrait
    signal.signal(signal.SIGCHLD, signal.SIG_IGN)
    voice = pos = 44  # après l'en-tête WAV
    while True:
        time.sleep(poll)
        if _read_pid() != pid or not _is_arecord(pid):
            return None
        try:
            with open(WAV, "rb") as f:
                size = f.seek(0, os.SEEK_END)
                voice = _voice_end(f, pos) or voice
                pos = max(pos, size - (size - 44) % 3200)
        except OSError:
            return None
        if pos - voice >= minutes * 60 * 32000:
            return voice


def auto_stop(pid, voice):
    """Micro oublié : arrête, retire le silence final et transcrit le reste."""
    cfg = load_config()
    with toggle_lock():
        if _read_pid() != pid:
            return
        wav, _audio_s, live = stop_recording(cfg)
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    notify(f"Micro coupé après {float(cfg.get('silence_stop_min', 10)):g} min de silence.",
           force=True)
    if wav:
        # la durée ne correspond plus à l'Opus en direct : il sera refait
        finish_live_encoder(live, wav, -1)
        with wave.open(wav) as w:
            params, frames = w.getparams(), w.readframes((voice - 44) // 2 + 16000)
        with wave.open(wav + ".tmp", "wb") as w:
            w.setparams(params)
            w.writeframes(frames)
        os.replace(wav + ".tmp", wav)
        if voice <= 44:  # personne n'a parlé
            set_progress("idle")
            return
        cfg["auto_paste"] = False  # personne au clavier : ne rien coller
        process_recording(cfg, wav, _audio_duration(wav), None)
    prune_archive(cfg)


def _audio_duration(wav):
    """Durée (s) du WAV — pour comparer le temps de traitement au temps de parole."""
    try:
        with wave.open(wav) as w:
            return w.getnframes() / float(w.getframerate())
    except Exception:
        return 0.0


def log_timing(cfg, used_backend, audio_s, text, t_transcribe, t_llm, t_total,
               used_llm="-"):
    """Journalise le temps de chaque étape dans timings.log (pour profiler la lenteur).
    used_backend / used_llm = les moteurs RÉELLEMENT utilisés (après repli éventuel)."""
    rt = (t_total / audio_s) if audio_s else 0.0
    line = (f'{time.strftime("%Y-%m-%d %H:%M:%S")} | parle={audio_s:.0f}s '
            f'texte={len(text)}c | transcription={t_transcribe:.1f}s '
            f'ia={t_llm:.1f}s total={t_total:.1f}s | '
            f'moteur={used_backend} ia={used_llm} | '
            f'vitesse={rt:.2f}x_du_temps_de_parole'
            + (f' | envois ratés : {" ; ".join(_retries)}' if _retries else "") + "\n")
    try:
        with open(TIMINGS, "a") as f:
            f.write(line)
    except Exception:
        pass


ARCHIVE_DIR = os.path.join(DIR, "archive")


def archive_recording(cfg):
    """Déplace recording.wav sous un nom horodaté dans archive/ avant tout traitement.
    Une dictée ne peut ainsi plus être perdue par l'écrasement de recording.wav
    (y compris si on relance une dictée pendant que la précédente se transcrit)
    ni par une réécriture IA tronquée (vécu le 15/08/2026 : 17 min perdues).
    Retourne le chemin de l'archive, ou None."""
    try:
        os.makedirs(ARCHIVE_DIR, exist_ok=True)
        dest = os.path.join(ARCHIVE_DIR,
                            time.strftime("recording-%Y%m%d-%H%M%S") + ".wav")
        os.replace(WAV, dest)
        return dest
    except Exception:
        return None


def prune_archive(cfg):
    """Garde les dictées (Opus + texte) pour affiner le vocabulaire plus tard :
    - le WAV, 13x plus lourd, part après `archive_days` jours, une fois l'Opus fait ;
    - au-delà de `archive_max_mb` (défaut 1000 Mo ≈ 110 h de voix), les plus
      anciennes dictées partent en premier."""
    try:
        keep_s = float(cfg.get("archive_days", 14)) * 86400
        limit = float(cfg.get("archive_max_mb", 1000)) * 1e6
        now, files, encoded = time.time(), [], 0
        for name in os.listdir(ARCHIVE_DIR):
            if not name.startswith("recording-"):
                continue
            path = os.path.join(ARCHIVE_DIR, name)
            st = os.stat(path)
            if name.endswith(".wav") and now - st.st_mtime > keep_s:
                # au plus 5 encodages par dictée : pas de longue rafale de CPU
                if not _ogg_duration(path[:-4] + ".ogg"):
                    if encoded >= 5:
                        continue
                    encoded += 1
                if _opus_path(path):
                    os.remove(path)
                    continue
            files.append((name, path, st.st_size))
        total = sum(f[2] for f in files)
        for _name, path, size in sorted(files):  # nom horodaté = ordre d'ancienneté
            if total <= limit:
                break
            os.remove(path)
            total -= size
    except Exception:
        pass


def append_history(text, mode_label, used_backend, raw=None, wav=None):
    """Ajoute la dictée à l'historique (history.jsonl) : horodatage, mode, moteur, texte,
    et le brut avant réécriture IA s'il diffère (récupérable si l'IA a tronqué)."""
    try:
        rec = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "mode": mode_label,
               "backend": used_backend, "text": text}
        if raw and raw != text:
            rec["raw"] = raw
        if wav and wav != WAV:  # retrouver l'audio : archive/<audio>.ogg
            rec["audio"] = os.path.basename(wav)[:-4]
        with open(HISTORY, "a") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _stop_arecord(pid):
    """Arrête arecord et attend qu'il ait fini d'écrire l'en-tête WAV
    (au lieu d'un sleep fixe qui coupait parfois la fin du fichier)."""
    if not pid or not _is_arecord(pid):
        return
    try:
        os.kill(pid, signal.SIGINT)  # SIGINT : arecord finalise proprement le fichier
    except ProcessLookupError:
        return
    for _ in range(200):  # jusqu'à 2 s
        time.sleep(0.01)
        if not _is_arecord(pid):
            return
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def _is_hallucination(text, audio_s):
    """Dictée vide : Whisper n'a rendu qu'un « Merci. » ou « Thank you » de silence."""
    t = text.strip().lower()
    if not any(c.isalnum() for c in t):  # « ... » sur un silence
        return True
    return t in HALLUCINATIONS or (audio_s < 4 and len(t) <= 2)


def stop_recording(cfg):
    """Arrête le micro et met l'audio à l'abri. À appeler sous le verrou de main().
    Retourne (wav, durée, encodeur) ; wav vaut None s'il n'y a rien à transcrire."""
    pid = _read_pid()
    _stop_arecord(pid)
    live = take_live_encoder(pid)
    try:
        os.remove(PIDFILE)
    except FileNotFoundError:
        pass
    # le micro s'arrête → on a fini de parler → on remet le son
    if cfg.get("mute_while_speaking", False):
        restore_outputs()
    if not os.path.exists(WAV):
        set_state("error")
        notify("Aucun audio enregistré (micro coupé ?)", "critical", force=True)
        return None, 0.0, live
    audio_s = _audio_duration(WAV)
    if audio_s < 0.4:  # appui accidentel : rien à transcrire
        set_state("idle")
        return None, audio_s, live
    set_state("transcribing")
    # déplacé dans archive/ AVANT tout traitement ; on transcrit depuis l'archive
    return archive_recording(cfg) or WAV, audio_s, live


def process_recording(cfg, wav, audio_s, live):
    host = {"groq": "api.groq.com", "mistral": "api.mistral.ai"}.get(
        cfg.get("transcribe_backend"))
    if wav and host:
        warm_connection(host)
    play_sound("stop.wav")  # après le démute, sinon inaudible
    if wav is None:
        finish_live_encoder(live, WAV, -1)  # rien à garder : supprime l'Opus
        return
    try:
        finish_live_encoder(live, wav, audio_s)
        _process(cfg, wav, audio_s)
    except Exception as e:  # jamais bloqué en « transcription… » après un plantage
        set_progress("error")
        notify(f"Erreur inattendue : {e}", "critical",
               icon="dialog-error-symbolic", force=True)


def _process(cfg, wav, audio_s):
    mode_name = cfg.get("current_mode", "brut")
    mode = cfg["modes"].get(mode_name, {})
    mode_icon = mode.get("icon", "audio-input-microphone-symbolic")

    notify("Transcription en cours…", icon=mode_icon)
    t_start = time.monotonic()
    try:
        text, used_backend = do_transcribe(cfg, wav)
    except Exception as e:
        set_progress("error")
        notify(f"Erreur transcription : {e}\nAudio gardé : {wav}", "critical",
               force=True)
        return
    t_transcribe = time.monotonic() - t_start
    heard, text = text, strip_hallucinations(text, cfg.get("language", ""))
    if not text or _is_hallucination(text, audio_s):
        set_progress("idle")
        notify("Rien entendu", icon=mode_icon)
        return

    # remplacements de vocabulaire (k8s -> Kubernetes, etc.) avant l'IA
    text = apply_replacements(text, cfg)
    # brut conservé dans l'historique, y compris ce que le filtre a retiré
    raw_text = apply_replacements(heard, cfg)
    if wav != WAV:
        try:
            with open(wav[:-4] + ".txt", "w") as f:
                f.write(text)
        except Exception:
            pass

    # post-traitement IA selon le mode (groq = rapide, ollama = local)
    t_llm = 0.0
    used_llm = "-"
    if mode.get("llm"):
        set_progress("rewriting")
        notify(f"Amélioration ({mode.get('label', '')})…", icon=mode_icon)
        t_llm0 = time.monotonic()
        try:
            cleaned, used_llm = llm_improve(text, mode, cfg)
            # garde-fou : une réécriture nettement plus courte que le brut est une
            # troncature du LLM (vu le 15/08/2026 : 17 min dictées, 45 % rendus).
            # Le mode Prompt condense volontairement : seuil plus bas.
            # surtout sur une dictée courte et hésitante (0,36 mesuré, à raison).
            ratio = 0.7 if mode_name != "prompt" else 0.35 if len(text) > 1000 else 0.15
            if cleaned and len(cleaned) < ratio * len(text):
                used_llm += "(rejeté:tronqué)"
                notify("Réécriture tronquée — texte brut conservé.", "normal", force=True)
            elif cleaned:
                text = cleaned
        except Exception as e:
            used_llm = "échec"
            notify(f"IA indisponible — texte brut copié.\n{e}", "normal",
                   icon="dialog-warning-symbolic", force=True)
        t_llm = time.monotonic() - t_llm0

    to_clipboard(text)
    auto_paste(cfg)
    try:
        with open(os.path.join(DIR, "last.txt"), "w") as f:
            f.write(text)
    except Exception:
        pass
    append_history(text, mode.get("label", ""), used_backend, raw=raw_text, wav=wav)
    log_timing(cfg, used_backend, audio_s, text, t_transcribe, t_llm,
               time.monotonic() - t_start, used_llm)
    set_progress("done")
    play_sound("done.wav")  # le texte est prêt à coller
    preview = text[:80] + ("…" if len(text) > 80 else "")
    notify(f"Copié — {mode.get('label', '')}\n{preview}",
           icon="edit-copy-symbolic")


def cmd_mode(name):
    cfg = load_config()
    if name in cfg["modes"]:
        cfg["current_mode"] = name
        save_config(cfg)
        m = cfg["modes"][name]
        notify(f"Mode : {m.get('label', name)}",
               icon=m.get("icon", "audio-input-microphone-symbolic"))
    else:
        notify(f"Mode inconnu : {name}", "critical")


def cmd_cycle():
    cfg = load_config()
    names = list(cfg["modes"].keys())
    cur = cfg.get("current_mode", names[0])
    nxt = names[(names.index(cur) + 1) % len(names)] if cur in names else names[0]
    cfg["current_mode"] = nxt
    save_config(cfg)
    m = cfg["modes"][nxt]
    notify(f"Mode : {m.get('label', nxt)}",
           icon=m.get("icon", "audio-input-microphone-symbolic"))


def main():
    arg = sys.argv[1] if len(sys.argv) > 1 else "toggle"

    if arg == "toggle":
        if is_key_repeat():
            return
        cfg = load_config()
        with toggle_lock():
            stopping = is_recording()
            if stopping:
                # arecord mort en route (micro débranché…) : on transcrit ce qu'on a
                job = stop_recording(cfg)
            else:
                # le son se termine AVANT d'ouvrir le micro : mesuré le 23/12/2026,
                # un bip capté change des mots dans 5 dictées courtes sur 5
                play_sound("start.wav", block=True)
                pid = start_recording()
        if stopping:
            process_recording(cfg, *job)
            prune_archive(cfg)
        elif pid:
            after_start(pid)
            minutes = float(cfg.get("silence_stop_min", 10))
            if minutes > 0:
                voice = watch_silence(pid, minutes)
                if voice:
                    auto_stop(pid, voice)
    elif arg == "mode" and len(sys.argv) > 2:
        cmd_mode(sys.argv[2])
    elif arg == "cycle":
        cmd_cycle()
    elif arg == "get-mode":
        cfg = load_config()
        m = cfg["modes"].get(cfg.get("current_mode", ""), {})
        print(m.get("label", "?"))
    elif arg == "list-modes":
        cfg = load_config()
        print(json.dumps({
            "current": cfg.get("current_mode"),
            "modes": {k: v.get("label", k) for k, v in cfg["modes"].items()},
        }, ensure_ascii=False))
    elif arg == "status":
        print("recording" if is_recording() else "idle")
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
