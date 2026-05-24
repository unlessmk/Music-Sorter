#!/usr/bin/env python3
"""
MK Music Sorter
===============
Professional music library organiser with canonical genre classification,
fingerprint caching, duplicate detection, and confidence scoring.

Fixes in this version:
  [1] Canonical genre taxonomy — Hip-Hop/Rap/Trap all → Hip-Hop
  [2] Artist inference deprioritised — only used after fingerprint + filename fail
  [3] Fingerprint cache — sha1-keyed JSON, skips already-scanned files
  [4] Multi-value genre splitting — "Hip-Hop; Trap" → canonical genre
  [5] Safe filename heuristics — weighted tokens, avoids artist-name false positives
  [6] Duplicate detection — by audio fingerprint or file hash
  [7] Confidence scoring — every match carries a 0-100 score

Usage:
  python music_sorter.py                     (interactive)
  python music_sorter.py "C:/Music" genre
  python music_sorter.py "C:/Music" genre --dest "D:/Sorted" --move
  python music_sorter.py "C:/Music" genre --test
  python music_sorter.py "C:/Music" genre --find-duplicates
  python music_sorter.py "C:/Music" genre --genre-depth sub
"""

import os
import sys
import subprocess
import platform
import re
import json
import hashlib
import time
import argparse
import shutil
from pathlib import Path
from collections import defaultdict


# ══════════════════════════════════════════════════════════════════════════════
# Self-install missing packages
# ══════════════════════════════════════════════════════════════════════════════

REQUIRED = {"mutagen": "mutagen", "requests": "requests", "acoustid": "pyacoustid", "librosa": "librosa", "soundfile": "soundfile"}

def _pip(import_name, pip_name):
    print(f"  Installing {pip_name}...", end=" ", flush=True)
    r = subprocess.run([sys.executable, "-m", "pip", "install", pip_name, "--quiet"],
                       capture_output=True)
    print("done." if r.returncode == 0 else f"FAILED (run: pip install {pip_name})")
    return r.returncode == 0

def _ensure():
    missing = {i: p for i, p in REQUIRED.items() if not _can_import(i)}
    if not missing:
        return
    print("\n  Missing packages:", ", ".join(missing.values()))
    # If running interactively (terminal attached) offer to install.
    # When running non-interactively (e.g. launched from the GUI),
    # do not prompt for input — print instructions and continue so the
    # GUI subprocess isn't blocked waiting for user input.
    if sys.stdin.isatty():
        if input("  Install now? [y/n]: ").strip().lower() in ("y","yes"):
            print()
            for i, p in missing.items():
                _pip(i, p)
            print()
        else:
            print(f"  pip install {' '.join(missing.values())}\n")
            sys.exit(0)
    else:
        print("  Non-interactive session detected — skipping automatic install.")
        print(f"  To enable full functionality run: pip install {' '.join(missing.values())}\n")

def _can_import(name):
    try: __import__(name); return True
    except ImportError: return False

_ensure()

from mutagen import File as MutagenFile
import requests

# Suppress noisy warnings from audio decoders (mpg123 junk header messages etc.)
import logging, warnings
logging.getLogger('audioread').setLevel(logging.CRITICAL)
logging.getLogger('librosa').setLevel(logging.CRITICAL)
logging.getLogger('soundfile').setLevel(logging.CRITICAL)
warnings.filterwarnings("ignore", category=UserWarning, module="librosa")
warnings.filterwarnings("ignore", category=FutureWarning, module="librosa")
try:
    import acoustid
    HAS_ACOUSTID = True
except ImportError:
    HAS_ACOUSTID = False

try:
    import librosa
    import numpy as np
    HAS_LIBROSA = True
except ImportError:
    HAS_LIBROSA = False


# ══════════════════════════════════════════════════════════════════════════════
# [1] Canonical Genre Taxonomy  — Main genres + Subgenres
#
# Structure:
#   CANONICAL_GENRES  : main_genre → {all raw strings that map to it}
#   SUBGENRE_MAP      : raw string → (main_genre, subgenre_label)
#
# Normalisation pipeline (always runs BEFORE folder creation):
#   raw tag → split multi-value → lookup subgenre map → lookup main map → sanitise
#
# Option A:  Genre/Hip-Hop/              (main genre only)
# Option B:  Genre/Hip-Hop/Trap/         (main + subgenre, only when different)
#            Genre/Pop/                  (no subgenre when they are the same)
# ══════════════════════════════════════════════════════════════════════════════

CANONICAL_GENRES: dict[str, set[str]] = {
    "Hip-Hop": {
        "hip hop", "hip-hop", "hiphop", "rap", "trap", "drill", "boom bap",
        "conscious hip hop", "underground hip hop", "gangsta rap", "crunk",
        "cloud rap", "emo rap", "mumble rap", "phonk", "pop rap", "rap rock",
        "g-funk", "dirty south", "southern hip hop", "midwest hip hop",
        "east coast hip hop", "west coast hip hop", "grime", "uk hip hop",
        "afrobeats rap", "hiplife rap", "snap music",
    },
    "Afrobeats": {
        "afrobeats", "afropop", "afro pop", "afroswing", "afro swing",
        "afrofusion", "afro fusion", "afro", "afrojuju", "afrobeat",
        "afro highlife", "alte", "afrohouse",
    },
    "Hiplife": {
        "hiplife", "hi-life", "highlife", "ghana hip hop", "azonto",
        "burger highlife", "gospel hiplife",
    },
    "Gospel": {
        "gospel", "christian", "christian music", "worship", "praise",
        "ccm", "contemporary christian", "hymn", "hymns", "spiritual",
        "gospel rap", "gospel r&b", "negro spiritual",
    },
    "R&B": {
        "r&b", "rnb", "rhythm and blues", "soul", "neo soul", "neo-soul",
        "contemporary r&b", "quiet storm", "new jack swing", "funk",
        "motown", "blue-eyed soul", "indie r&b", "alternative r&b",
        "urban contemporary",
    },
    "Reggae": {
        "reggae", "dancehall", "ska", "rocksteady", "dub", "roots reggae",
        "reggaeton", "reggae fusion", "lovers rock",
    },
    "Pop": {
        "pop", "synth pop", "synthpop", "electropop", "indie pop",
        "art pop", "power pop", "teen pop", "bubblegum pop", "k-pop",
        "kpop", "j-pop", "jpop", "c-pop", "cpop", "europop", "dance pop",
        "pop rock", "pop punk",
    },
    "Rock": {
        "rock", "indie rock", "alternative rock", "alternative",
        "classic rock", "hard rock", "soft rock", "prog rock",
        "progressive rock", "punk", "punk rock", "post-punk", "new wave",
        "grunge", "emo", "math rock", "art rock",
    },
    "Metal": {
        "metal", "heavy metal", "thrash metal", "death metal", "black metal",
        "doom metal", "power metal", "metalcore", "deathcore", "nu metal",
        "groove metal", "glam metal", "speed metal",
    },
    "Jazz": {
        "jazz", "bebop", "swing", "cool jazz", "free jazz", "jazz fusion",
        "smooth jazz", "acid jazz", "bossa nova", "blues", "delta blues",
        "chicago blues", "electric blues", "country blues",
    },
    "Classical": {
        "classical", "orchestra", "orchestral", "symphony", "opera",
        "chamber music", "baroque", "romantic", "contemporary classical",
        "minimalism", "choral", "piano", "violin",
    },
    "Electronic": {
        "electronic", "edm", "techno", "house", "deep house", "tech house",
        "trance", "progressive trance", "drum and bass", "dnb", "dubstep",
        "future bass", "lo-fi", "lofi", "lo fi", "ambient", "chillout",
        "chill", "trip hop", "idm", "glitch", "electro", "synthwave",
        "retrowave", "vaporwave", "big room", "progressive house",
        "electro house",
    },
    "Country": {
        "country", "country pop", "country rock", "bluegrass", "folk",
        "americana", "outlaw country", "honky tonk", "alt-country",
        "new country", "western",
    },
    "Latin": {
        "latin", "salsa", "merengue", "bachata", "cumbia", "samba",
        "bossa nova latin", "latin pop", "latin rock", "reggaeton",
        "latin trap", "urbano latino",
    },
}

# ── Subgenre map: raw string → (MainGenre, SubGenre label) ───────────────────
# Only raw strings that have a MEANINGFUL subgenre distinct from the main genre.
# Strings that ARE the main genre (e.g. "hip hop") are not listed here —
# they fall through to CANONICAL_GENRES which gives just the main genre.
SUBGENRE_MAP: dict[str, tuple[str, str]] = {
    # Hip-Hop subgenres
    "trap":                   ("Hip-Hop", "Trap"),
    "drill":                  ("Hip-Hop", "Drill"),
    "grime":                  ("Hip-Hop", "Grime"),
    "uk hip hop":             ("Hip-Hop", "UK Hip-Hop"),
    "boom bap":               ("Hip-Hop", "Boom Bap"),
    "conscious hip hop":      ("Hip-Hop", "Conscious Rap"),
    "underground hip hop":    ("Hip-Hop", "Underground"),
    "gangsta rap":            ("Hip-Hop", "Gangsta Rap"),
    "cloud rap":              ("Hip-Hop", "Cloud Rap"),
    "phonk":                  ("Hip-Hop", "Phonk"),
    "pop rap":                ("Hip-Hop", "Pop Rap"),
    "emo rap":                ("Hip-Hop", "Emo Rap"),
    "mumble rap":             ("Hip-Hop", "Mumble Rap"),
    "east coast hip hop":     ("Hip-Hop", "East Coast"),
    "west coast hip hop":     ("Hip-Hop", "West Coast"),
    "southern hip hop":       ("Hip-Hop", "Southern Rap"),
    "dirty south":            ("Hip-Hop", "Southern Rap"),
    "g-funk":                 ("Hip-Hop", "G-Funk"),
    "crunk":                  ("Hip-Hop", "Crunk"),
    # Afrobeats subgenres
    "afroswing":              ("Afrobeats", "Afroswing"),
    "afro swing":             ("Afrobeats", "Afroswing"),
    "alte":                   ("Afrobeats", "Alte"),
    "afrohouse":              ("Afrobeats", "Afro House"),
    "afrofusion":             ("Afrobeats", "Afrofusion"),
    "afro fusion":            ("Afrobeats", "Afrofusion"),
    # Gospel subgenres
    "gospel rap":             ("Gospel", "Gospel Rap"),
    "gospel r&b":             ("Gospel", "Gospel R&B"),
    "worship":                ("Gospel", "Worship"),
    "ccm":                    ("Gospel", "Contemporary Christian"),
    "contemporary christian": ("Gospel", "Contemporary Christian"),
    # R&B subgenres
    "neo soul":               ("R&B", "Neo Soul"),
    "neo-soul":               ("R&B", "Neo Soul"),
    "funk":                   ("R&B", "Funk"),
    "new jack swing":         ("R&B", "New Jack Swing"),
    "alternative r&b":        ("R&B", "Alternative R&B"),
    "indie r&b":              ("R&B", "Alternative R&B"),
    "quiet storm":            ("R&B", "Quiet Storm"),
    # Reggae subgenres
    "dancehall":              ("Reggae", "Dancehall"),
    "ska":                    ("Reggae", "Ska"),
    "dub":                    ("Reggae", "Dub"),
    "roots reggae":           ("Reggae", "Roots Reggae"),
    "reggaeton":              ("Reggae", "Reggaeton"),
    # Pop subgenres
    "synth pop":              ("Pop", "Synth Pop"),
    "synthpop":               ("Pop", "Synth Pop"),
    "electropop":             ("Pop", "Electropop"),
    "indie pop":              ("Pop", "Indie Pop"),
    "k-pop":                  ("Pop", "K-Pop"),
    "kpop":                   ("Pop", "K-Pop"),
    "j-pop":                  ("Pop", "J-Pop"),
    "jpop":                   ("Pop", "J-Pop"),
    "dance pop":              ("Pop", "Dance Pop"),
    "pop punk":               ("Pop", "Pop Punk"),
    "pop rock":               ("Pop", "Pop Rock"),
    "teen pop":               ("Pop", "Teen Pop"),
    # Rock subgenres
    "indie rock":             ("Rock", "Indie Rock"),
    "alternative rock":       ("Rock", "Alternative"),
    "alternative":            ("Rock", "Alternative"),
    "classic rock":           ("Rock", "Classic Rock"),
    "hard rock":              ("Rock", "Hard Rock"),
    "prog rock":              ("Rock", "Prog Rock"),
    "progressive rock":       ("Rock", "Prog Rock"),
    "punk":                   ("Rock", "Punk"),
    "punk rock":              ("Rock", "Punk"),
    "post-punk":              ("Rock", "Post-Punk"),
    "new wave":               ("Rock", "New Wave"),
    "grunge":                 ("Rock", "Grunge"),
    "math rock":              ("Rock", "Math Rock"),
    # Metal subgenres
    "heavy metal":            ("Metal", "Heavy Metal"),
    "thrash metal":           ("Metal", "Thrash"),
    "death metal":            ("Metal", "Death Metal"),
    "black metal":            ("Metal", "Black Metal"),
    "doom metal":             ("Metal", "Doom Metal"),
    "metalcore":              ("Metal", "Metalcore"),
    "deathcore":              ("Metal", "Deathcore"),
    "nu metal":               ("Metal", "Nu Metal"),
    # Jazz subgenres
    "bebop":                  ("Jazz", "Bebop"),
    "swing":                  ("Jazz", "Swing"),
    "jazz fusion":            ("Jazz", "Jazz Fusion"),
    "smooth jazz":            ("Jazz", "Smooth Jazz"),
    "acid jazz":              ("Jazz", "Acid Jazz"),
    "blues":                  ("Jazz", "Blues"),
    "delta blues":            ("Jazz", "Delta Blues"),
    "chicago blues":          ("Jazz", "Chicago Blues"),
    # Classical subgenres
    "baroque":                ("Classical", "Baroque"),
    "opera":                  ("Classical", "Opera"),
    "symphony":               ("Classical", "Symphony"),
    "chamber music":          ("Classical", "Chamber Music"),
    # Electronic subgenres
    "techno":                 ("Electronic", "Techno"),
    "house":                  ("Electronic", "House"),
    "deep house":             ("Electronic", "Deep House"),
    "tech house":             ("Electronic", "Tech House"),
    "trance":                 ("Electronic", "Trance"),
    "drum and bass":          ("Electronic", "Drum & Bass"),
    "dnb":                    ("Electronic", "Drum & Bass"),
    "dubstep":                ("Electronic", "Dubstep"),
    "lo-fi":                  ("Electronic", "Lo-Fi"),
    "lofi":                   ("Electronic", "Lo-Fi"),
    "lo fi":                  ("Electronic", "Lo-Fi"),
    "ambient":                ("Electronic", "Ambient"),
    "trip hop":               ("Electronic", "Trip Hop"),
    "synthwave":              ("Electronic", "Synthwave"),
    "retrowave":              ("Electronic", "Synthwave"),
    "vaporwave":              ("Electronic", "Vaporwave"),
    # Country subgenres
    "bluegrass":              ("Country", "Bluegrass"),
    "folk":                   ("Country", "Folk"),
    "americana":              ("Country", "Americana"),
    "outlaw country":         ("Country", "Outlaw Country"),
    # Latin subgenres
    "salsa":                  ("Latin", "Salsa"),
    "bachata":                ("Latin", "Bachata"),
    "merengue":               ("Latin", "Merengue"),
    "cumbia":                 ("Latin", "Cumbia"),
    "latin trap":             ("Latin", "Latin Trap"),
    "urbano latino":          ("Latin", "Urbano"),
}

# Reverse map: raw string → main canonical (built once at startup)
_RAW_TO_CANONICAL: dict[str, str] = {}
for _canon, _raws in CANONICAL_GENRES.items():
    for _raw in _raws:
        _RAW_TO_CANONICAL[_raw.lower().strip()] = _canon


def canonicalise_genre_full(raw: str) -> tuple[str, str | None]:
    """
    Normalise a raw genre string → (main_genre, subgenre_or_None).

    Always runs BEFORE any folder is created (normalise first, build path after).

    Returns:
      ("Hip-Hop", "Trap")    for raw="trap"
      ("Hip-Hop", None)      for raw="hip hop"  (subgenre == main, omit it)
      ("Pop", None)          for raw="pop"
      ("Gospel", "Worship")  for raw="worship"
      (UNKNOWN, None)        for raw="Canadian"
    """
    if not raw or raw == UNKNOWN:
        return UNKNOWN, None

    # [4] Split multi-value genres — take each part separately
    parts = re.split(r'[;/|,]', raw)

    main_votes: dict[str, int] = defaultdict(int)
    sub_votes:  dict[str, int] = defaultdict(int)

    for part in parts:
        clean = part.strip().lower()
        if not clean:
            continue

        # Check subgenre map first (more specific)
        if clean in SUBGENRE_MAP:
            main, sub = SUBGENRE_MAP[clean]
            main_votes[main] += 2   # subgenre map is more specific → higher weight
            sub_votes[sub]   += 2
            continue

        # Check main genre map
        main = _RAW_TO_CANONICAL.get(clean)
        if main:
            main_votes[main] += 1
            continue

    if not main_votes:
        # No canonical match — sanitise the first part
        cleaned = parts[0].strip()
        if not cleaned or cleaned.lower() in NON_GENRE_TAGS:
            return UNKNOWN, None
        if re.match(r'^[A-Za-z]+(an|ish|ese|ian|ic)$', cleaned):
            return UNKNOWN, None
        return sanitise(cleaned.title()), None

    best_main = max(main_votes, key=lambda k: main_votes[k])
    best_sub  = max(sub_votes,  key=lambda k: sub_votes[k]) if sub_votes else None

    # Only return subgenre if it meaningfully differs from the main genre label
    # e.g. main="Hip-Hop" sub="Trap" → return both
    # e.g. main="Hip-Hop" sub="Hip-Hop" → return None for sub
    if best_sub and best_sub.lower() == best_main.lower():
        best_sub = None

    return best_main, best_sub


def canonicalise_genre(raw: str) -> str:
    """Convenience wrapper — returns only the main canonical genre string."""
    main, _ = canonicalise_genre_full(raw)
    return main


# ══════════════════════════════════════════════════════════════════════════════
# [7] Confidence scores per source
# ══════════════════════════════════════════════════════════════════════════════

CONFIDENCE = {
    "tag":           95,   # user or tool wrote this tag intentionally
    "pyacoustid":    92,   # audio fingerprint — very accurate
    "fpcalc":        88,   # raw fingerprint — good but slightly less reliable
    "artist_lookup": 60,   # [2] artist can span multiple genres
    "filename":      35,   # [5] guessed from name — low trust
    "unknown":        0,
}


# ══════════════════════════════════════════════════════════════════════════════
# Constants
# ══════════════════════════════════════════════════════════════════════════════

SUPPORTED = {
    ".mp3", ".flac", ".ogg", ".m4a", ".aac", ".wav", ".wma",
    ".opus", ".ape", ".aiff", ".aif", ".mp4", ".alac", ".mka"
}
SORT_MODES = ["genre","artist","album","year","artist_album","composer","track_number"]
UNKNOWN    = "Unknown"
ACOUSTID_KEY = "8XaBELgH"
MB_HEADERS   = {"User-Agent": "MusicSorter/6.0 (open-source)"}

NON_GENRE_TAGS = {
    "seen live","british","american","ghanaian","nigerian","south african",
    "west african","african","canadian","australian","swedish","german",
    "french","jamaican","korean","japanese","male vocalists","female vocalists",
    "singer-songwriter","vocalist","guitarist","producer","dj","musician",
    "band","group","duo","solo artist","composer","pianist","drummer","europe",
    "rapper",  # not a genre, it's a role
}

_api_status   = {"acoustid": False, "musicbrainz": False}
_genre_cache  = {}   # artist_name → canonical genre
_step_counts  = defaultdict(int)

# [3] Fingerprint cache path (next to the script)
CACHE_FILE = Path(__file__).parent / "fingerprint_cache.json"
_fp_cache: dict = {}   # file_key → {genre, artist, album, year, title}


# ══════════════════════════════════════════════════════════════════════════════
# Colours
# ══════════════════════════════════════════════════════════════════════════════

def _c(t, code): return f"\033[{code}m{t}\033[0m"
def bold(t):    return _c(t, "1")
def green(t):   return _c(t, "32")
def yellow(t):  return _c(t, "33")
def cyan(t):    return _c(t, "36")
def red(t):     return _c(t, "31")
def dim(t):     return _c(t, "2")
def blue(t):    return _c(t, "34")


# ══════════════════════════════════════════════════════════════════════════════
# [3] Fingerprint cache (load/save/key)
# ══════════════════════════════════════════════════════════════════════════════

def _load_fp_cache():
    global _fp_cache
    if CACHE_FILE.exists():
        try:
            _fp_cache = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
        except Exception:
            _fp_cache = {}

def _save_fp_cache():
    try:
        CACHE_FILE.write_text(
            json.dumps(_fp_cache, indent=2, ensure_ascii=False),
            encoding="utf-8"
        )
    except Exception:
        pass

def _file_key(filepath: Path) -> str:
    """
    [3] Cache key: sha1 of (absolute path + file size + modification time).
    Unique per file version — changes if file is modified.
    """
    stat = filepath.stat()
    raw  = f"{filepath.resolve()}|{stat.st_size}|{stat.st_mtime}"
    return hashlib.sha1(raw.encode()).hexdigest()


# ══════════════════════════════════════════════════════════════════════════════
# [6] Duplicate detection
# ══════════════════════════════════════════════════════════════════════════════

def file_sha256(filepath: Path, chunk: int = 65536) -> str:
    """Fast partial hash — first + last 64KB, plus file size."""
    h = hashlib.sha256()
    size = filepath.stat().st_size
    h.update(str(size).encode())
    try:
        with open(filepath, "rb") as f:
            h.update(f.read(chunk))
            if size > chunk * 2:
                f.seek(-chunk, 2)
                h.update(f.read(chunk))
    except Exception:
        pass
    return h.hexdigest()


def find_duplicates(files: list) -> dict:
    """
    [6] Detect duplicates by partial file hash.
    Returns {hash: [Path, Path, ...]} for hashes with more than one file.
    """
    by_hash = defaultdict(list)
    total   = len(files)
    for i, f in enumerate(files):
        print(f"  Scanning for duplicates {i+1}/{total}\r", end="", flush=True)
        by_hash[file_sha256(f)].append(f)
    print()
    return {h: paths for h, paths in by_hash.items() if len(paths) > 1}


# ══════════════════════════════════════════════════════════════════════════════
# fpcalc / chromaprint
# ══════════════════════════════════════════════════════════════════════════════

def find_fpcalc() -> str | None:
    found = shutil.which("fpcalc") or shutil.which("fpcalc.exe")
    if found:
        return found
    for loc in [
        r"C:\fpcalc.exe", r"C:\Program Files\fpcalc\fpcalc.exe",
        os.path.expanduser("~/fpcalc.exe"),
        str(Path(__file__).parent / "fpcalc.exe"),
        str(Path(__file__).parent / "fpcalc"),
    ]:
        if os.path.isfile(loc):
            return loc
    return None


def explain_fpcalc():
    os_name = platform.system()
    print(f"\n  {yellow('⚠  fpcalc not installed — audio fingerprinting unavailable.')}")
    print(f"  Genre will still be found via embedded tags and artist lookup.\n")
    print(f"  {bold('Install chromaprint:')}")
    if os_name == "Windows":
        print(f"  PowerShell (Admin):\n  {cyan('Invoke-WebRequest -Uri \"https://github.com/acoustid/chromaprint/releases/download/v1.5.1/chromaprint-fpcalc-1.5.1-windows-x86_64.zip\" -OutFile \"$env:TEMP\\fpcalc.zip\"; Expand-Archive \"$env:TEMP\\fpcalc.zip\" -DestinationPath \"$env:TEMP\\fpcalc\"; Copy-Item (Get-ChildItem \"$env:TEMP\\fpcalc\" -Recurse -Filter \"fpcalc.exe\").FullName \"C:\\Windows\\System32\\fpcalc.exe\"')}\n")
    elif os_name == "Darwin":
        print(f"    {cyan('brew install chromaprint')}\n")
    else:
        print(f"  Ubuntu/Debian: {cyan('sudo apt install chromaprint-tools')}")
        print(f"  Fedora:        {cyan('sudo dnf install chromaprint')}")
        print(f"  Arch:          {cyan('sudo pacman -S chromaprint')}\n")


# ══════════════════════════════════════════════════════════════════════════════
# API verification
# ══════════════════════════════════════════════════════════════════════════════

def verify_apis():
    print(f"  {bold('Checking APIs...')}")
    # AcoustID
    try:
        print(f"  AcoustID   ...", end=" ", flush=True)
        r = requests.get("https://api.acoustid.org/v2/lookup", params={
            "client": ACOUSTID_KEY, "fingerprint": "AQAAC0kkZUqYREkSJUp0lEj",
            "duration": "30", "format": "json"}, timeout=8)
        ok = r.json().get("status") in ("ok","error")
        _api_status["acoustid"] = ok
        print(green("✓") if ok else yellow("⚠ unexpected response"))
    except Exception as e:
        print(red(f"✗ ({e})"))

    # MusicBrainz
    try:
        print(f"  MusicBrainz...", end=" ", flush=True)
        time.sleep(1.1)
        r = requests.get("https://musicbrainz.org/ws/2/artist/",
            params={"query": "Sarkodie", "fmt": "json", "limit": 1},
            headers=MB_HEADERS, timeout=8)
        ok = r.status_code == 200 and "artists" in r.json()
        _api_status["musicbrainz"] = ok
        print(green("✓") if ok else yellow(f"⚠ {r.status_code}"))
    except Exception as e:
        print(red(f"✗ ({e})"))
    print()


# ══════════════════════════════════════════════════════════════════════════════
# Sanitise
# ══════════════════════════════════════════════════════════════════════════════

def sanitise(name: str) -> str:
    if not name:
        return UNKNOWN
    for ch in r'\/:*?"<>|':
        name = name.replace(ch, "_")
    return name.strip(" .")[:80] or UNKNOWN


# ══════════════════════════════════════════════════════════════════════════════
# [1][4] STEP 1 — Read & validate embedded tags, canonicalise genre
# ══════════════════════════════════════════════════════════════════════════════

TAG_KEYS = {
    "genre":        ["genre","GENRE","©gen","WM/Genre"],
    "artist":       ["artist","ARTIST","albumartist","©ART","WM/AlbumArtist"],
    "album":        ["album","ALBUM","©alb","WM/AlbumTitle"],
    "title":        ["title","TITLE","©nam","WM/Title"],
    "year":         ["date","DATE","year","YEAR","©day","WM/Year"],
    "composer":     ["composer","COMPOSER","©wrt","WM/Composer","TCOM"],
    "track_number": ["tracknumber","TRACKNUMBER","trkn","WM/TrackNumber","TRCK"],
}

def read_tags(filepath: Path) -> dict:
    meta = {k: None for k in TAG_KEYS}
    try:
        audio = MutagenFile(filepath, easy=True)
        if not audio:
            return meta

        def get(field):
            for k in TAG_KEYS[field]:
                v = audio.get(k)
                if v:
                    v = v[0] if isinstance(v, list) else v
                    v = str(v).strip()
                    if v and v != "0":
                        return v
            return None

        for f in TAG_KEYS:
            meta[f] = get(f)

        # Validate year
        yr = meta.get("year")
        if yr:
            m = re.search(r'\d{4}', yr)
            meta["year"] = m.group() if m else None

        # Validate track number
        tn = meta.get("track_number")
        if tn:
            m = re.match(r'(\d+)', tn)
            meta["track_number"] = m.group(1).zfill(2) if m else None

        # [1][4] Canonicalise genre from embedded tag
        raw_genre = meta.get("genre")
        if raw_genre:
            canon = canonicalise_genre(raw_genre)
            meta["genre"] = canon if canon != UNKNOWN else None

        # Sanitise text fields
        for f in ["artist","album","title","composer"]:
            if meta[f]:
                meta[f] = sanitise(meta[f])

    except Exception:
        pass
    return meta


# ══════════════════════════════════════════════════════════════════════════════
# MusicBrainz helper
# ══════════════════════════════════════════════════════════════════════════════

def _mb_get(url: str, params: dict) -> dict | None:
    try:
        time.sleep(1.1)
        r = requests.get(url, params=params, headers=MB_HEADERS, timeout=10)
        return r.json() if r.status_code == 200 else None
    except Exception:
        return None

def _extract_genre_from_mb(data: dict) -> str | None:
    """Extract best genre from a MusicBrainz response and canonicalise it."""
    genres = sorted(data.get("genres",[]), key=lambda g: g.get("count",0), reverse=True)
    tags   = sorted(data.get("tags",[]),   key=lambda t: t.get("count",0), reverse=True)

    # Try genres first, then tags
    candidates = [g["name"] for g in genres] + [
        t["name"] for t in tags if t["name"].lower() not in NON_GENRE_TAGS
    ]

    for raw in candidates:
        canon = canonicalise_genre(raw)
        if canon != UNKNOWN:
            return canon

    # If nothing canonicalises, return the top candidate cleaned up
    if candidates:
        return sanitise(candidates[0].title())
    return None


# ══════════════════════════════════════════════════════════════════════════════
# STEP 2 — pyacoustid fingerprint  (primary)
# STEP 3 — raw fpcalc fingerprint  (fallback)
# ══════════════════════════════════════════════════════════════════════════════

def _acoustid_lookup(fp: str, dur: float) -> list:
    if not _api_status["acoustid"]:
        return []
    try:
        r = requests.get("https://api.acoustid.org/v2/lookup", params={
            "client": ACOUSTID_KEY, "fingerprint": fp,
            "duration": int(dur), "meta": "recordings+releases",
            "format": "json"}, timeout=10)
        data = r.json()
        if data.get("status") != "ok":
            return []
        return sorted(data.get("results",[]), key=lambda x: x.get("score",0), reverse=True)
    except Exception:
        return []

def _parse_acoustid_results(results: list) -> tuple:
    """Returns (genre, artist, album, year, title, score)."""
    if not results or results[0].get("score",0) < 0.55:
        return None, None, None, None, None, 0

    best  = results[0]
    score = best.get("score", 0)
    recs  = best.get("recordings",[])
    if not recs:
        return None, None, None, None, None, 0

    rec    = recs[0]
    title  = sanitise(rec.get("title","")) or None
    artist = None
    album  = None
    year   = None
    genre  = None

    artists = rec.get("artists",[])
    if artists:
        artist = sanitise(artists[0].get("name","")) or None

    releases = rec.get("releases",[])
    if releases:
        rel   = releases[0]
        album = sanitise(rel.get("title","")) or None
        date  = rel.get("date","")
        if date and len(date) >= 4 and date[:4].isdigit():
            year = date[:4]

    rec_id = rec.get("id")
    if rec_id and _api_status["musicbrainz"]:
        mb = _mb_get(f"https://musicbrainz.org/ws/2/recording/{rec_id}",
                     {"inc":"genres+tags","fmt":"json"})
        if mb:
            genre = _extract_genre_from_mb(mb)

    return genre, artist, album, year, title, round(score * 100)

def fingerprint_pyacoustid(filepath: Path, fpcalc: str) -> tuple:
    if not HAS_ACOUSTID:
        return None, None
    try:
        dur, fp = acoustid.fingerprint_file(str(filepath), force_fpcalc=fpcalc)
        fp = fp.decode() if isinstance(fp, bytes) else fp
        return fp, dur
    except Exception:
        return None, None

def fingerprint_fpcalc(filepath: Path, fpcalc: str) -> tuple:
    try:
        r = subprocess.run([fpcalc, "-json", str(filepath)],
                           capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            return None, None
        data = json.loads(r.stdout)
        return data.get("fingerprint"), data.get("duration")
    except Exception:
        return None, None


# ══════════════════════════════════════════════════════════════════════════════
# [2] STEP 4 — Artist lookup (deprioritised, low confidence)
# ══════════════════════════════════════════════════════════════════════════════

def get_genre_by_artist(artist: str) -> str | None:
    """
    [2] Artist-based lookup — used ONLY after fingerprint and filename both fail.
    Confidence is capped at 60 because artists span multiple genres.
    """
    if not _api_status["musicbrainz"] or not artist or artist == UNKNOWN:
        return None
    key = artist.lower().strip()
    if key in _genre_cache:
        return _genre_cache[key]

    data = _mb_get("https://musicbrainz.org/ws/2/artist/",
                   {"query": f'artist:"{artist}"', "fmt":"json", "limit":5})
    if not data:
        _genre_cache[key] = None
        return None

    artists = sorted(data.get("artists",[]), key=lambda a: a.get("score",0), reverse=True)
    if not artists or artists[0].get("score",0) < 75:  # raised threshold from 70→75
        _genre_cache[key] = None
        return None

    aid = artists[0].get("id")
    if not aid:
        _genre_cache[key] = None
        return None

    data2 = _mb_get(f"https://musicbrainz.org/ws/2/artist/{aid}",
                    {"inc":"genres+tags","fmt":"json"})
    genre = _extract_genre_from_mb(data2) if data2 else None
    _genre_cache[key] = genre
    return genre


# ══════════════════════════════════════════════════════════════════════════════
# [5] STEP 5 — Safe filename heuristics (weighted, avoids false positives)
# ══════════════════════════════════════════════════════════════════════════════

# Weighted patterns — (regex, canonical_genre, weight)
# Higher weight = more confident match
FILENAME_PATTERNS = [
    # Very specific genre markers — high weight
    (r'\b(hiphop|hip[-_]hop|trapmusic|drillmusic|boomba[pt])\b', "Hip-Hop", 3),
    (r'\b(afrobeats?|afropop|afroswing|afrofusion)\b',            "Afrobeats", 3),
    (r'\b(hiplife|azonto|highlife)\b',                             "Hiplife", 3),
    (r'\b(gospel|worship|praise)\b',                               "Gospel", 3),
    (r'\b(rnb|r&b|neosoul|neo[-_]soul)\b',                        "R&B", 3),
    (r'\b(dancehall|reggae|ska)\b',                                "Reggae", 3),
    (r'\b(jazz|bebop|blues)\b',                                    "Jazz", 3),
    (r'\b(classical|orchestra|symphony|baroque)\b',                "Classical", 3),
    (r'\b(edm|techno|dubstep|dnb|drum[_-]n[_-]bass|trance)\b',   "Electronic", 3),
    (r'\b(kpop|k[-_]pop)\b',                                       "Pop", 3),

    # Ambiguous words — lower weight (must appear clearly as genre marker)
    # [5] "trap", "rap", "drill" are specific enough as standalone words
    (r'(?<!\w)(trap|rap|drill)(?!\w)',                             "Hip-Hop", 2),
    # [5] "pop" alone is too risky — only match if clearly a genre context
    # e.g.  "pop music", "pop hits", "pop playlist" but NOT "Pop Smoke"
    (r'\bpop[-_ ](music|hits?|playlist|song|chart)\b',            "Pop", 2),
    (r'\b(rock|punk|grunge|indie[-_ ]rock)\b',                    "Rock", 2),
    (r'\b(metal|metalcore)\b',                                    "Metal", 2),
    (r'\b(country|bluegrass|folk)\b',                             "Country", 2),
    (r'\b(latin|salsa|bachata|cumbia)\b',                         "Latin", 2),
    (r'\b(soul|funk)\b',                                          "R&B", 1),
]

def get_genre_from_filename(filepath: Path) -> str | None:
    """
    [5] Safe weighted filename heuristic.
    Checks the filename stem and up to 3 parent folder names.
    Only uses the file stem — not artist names from tags — to avoid
    artist-name false positives (e.g. "Pop Smoke").
    Requires minimum weight of 2 to return a match.
    """
    # Collect tokens: filename stem + parent folder names (not full path)
    tokens = [filepath.stem]
    for parent in list(filepath.parents)[:3]:
        tokens.append(parent.name)

    text = " ".join(tokens).lower()

    scores: dict[str, int] = defaultdict(int)
    for pattern, genre, weight in FILENAME_PATTERNS:
        if re.search(pattern, text, re.IGNORECASE):
            scores[genre] += weight

    if not scores:
        return None

    best_genre = max(scores, key=lambda g: scores[g])
    best_score = scores[best_genre]

    # [5] Require at least weight 2 to trust the match
    return best_genre if best_score >= 2 else None


# ══════════════════════════════════════════════════════════════════════════════
# [3][7] Master resolver with cache and confidence scoring
# ══════════════════════════════════════════════════════════════════════════════

def resolve_metadata(filepath: Path, fpcalc: str | None, verbose: bool) -> dict:
    tags = read_tags(filepath)

    def log(*args):
        if verbose:
            print("   ", *args)

    # ── Step 1: Embedded tags ────────────────────────────────────────────────
    if tags.get("genre"):
        # Canonicalise the already-read genre and store subgenre for Option B
        main, sub = canonicalise_genre_full(tags["genre"])
        tags["genre"]     = main
        tags["_subgenre"] = sub
        log(f"{green('✓ [tag]')}  genre: {bold(tags['genre'])}"            + (f"  sub: {dim(sub)}" if sub else ""))
        _step_counts["tag"] += 1
        tags["_source"]     = "tag"
        tags["_confidence"] = CONFIDENCE["tag"]
        return _fill(tags)

    if verbose:
        print(f"    {yellow('○ no genre tag')} →", end=" ", flush=True)

    # [3] Check fingerprint cache before any network call
    cache_key = _file_key(filepath)
    if cache_key in _fp_cache:
        cached = _fp_cache[cache_key]
        if cached.get("genre") and cached["genre"] != UNKNOWN:
            if verbose:
                print(f"{green('cache hit')} → {cached['genre']}")
            for field in ["genre","artist","album","year","title"]:
                if not tags.get(field) and cached.get(field):
                    tags[field] = cached[field]
            tags["genre"]       = canonicalise_genre(cached["genre"])
            tags["_source"]     = cached.get("_source","pyacoustid")
            tags["_confidence"] = cached.get("_confidence", CONFIDENCE["pyacoustid"])
            _step_counts["cache"] += 1
            return _fill(tags)

    # ── Step 2: pyacoustid fingerprint ──────────────────────────────────────
    if fpcalc and HAS_ACOUSTID and _api_status["acoustid"]:
        if verbose:
            print(f"{dim('[pyacoustid]')}...", end=" ", flush=True)
        fp, dur = fingerprint_pyacoustid(filepath, fpcalc)
        if fp:
            results = _acoustid_lookup(fp, dur)
            genre, fp_artist, fp_album, fp_year, fp_title, score = \
                _parse_acoustid_results(results)
            if genre:
                for f, v in [("artist",fp_artist),("album",fp_album),
                             ("year",fp_year),("title",fp_title)]:
                    if not tags.get(f): tags[f] = v
                main, sub = canonicalise_genre_full(genre)
                tags["genre"]       = main
                tags["_subgenre"]   = sub
                tags["_source"]     = "pyacoustid"
                tags["_confidence"] = min(score, CONFIDENCE["pyacoustid"])
                _step_counts["pyacoustid"] += 1
                # [3] Cache result
                _fp_cache[cache_key] = {**{f: tags.get(f) for f in
                    ["genre","artist","album","year","title"]},
                    "_subgenre": sub,
                    "_source": "pyacoustid", "_confidence": tags["_confidence"]}
                _save_fp_cache()
                if verbose:
                    print(green(f"matched → {main}" + (f"/{sub}" if sub else "") +
                                f"  ({tags['_confidence']}% confidence)"))
                return _fill(tags)
            else:
                if verbose:
                    print(yellow("no match →"), end=" ", flush=True)
        else:
            if verbose:
                print(yellow("fp failed →"), end=" ", flush=True)

    # ── Step 3: raw fpcalc fallback ─────────────────────────────────────────
    elif fpcalc and not HAS_ACOUSTID and _api_status["acoustid"]:
        if verbose:
            print(f"{dim('[fpcalc]')}...", end=" ", flush=True)
        fp, dur = fingerprint_fpcalc(filepath, fpcalc)
        if fp:
            results = _acoustid_lookup(fp, dur)
            genre, fp_artist, fp_album, fp_year, fp_title, score = \
                _parse_acoustid_results(results)
            if genre:
                for f, v in [("artist",fp_artist),("album",fp_album),
                             ("year",fp_year),("title",fp_title)]:
                    if not tags.get(f): tags[f] = v
                main, sub = canonicalise_genre_full(genre)
                tags["genre"]       = main
                tags["_subgenre"]   = sub
                tags["_source"]     = "fpcalc"
                tags["_confidence"] = min(score, CONFIDENCE["fpcalc"])
                _step_counts["fpcalc"] += 1
                _fp_cache[cache_key] = {**{f: tags.get(f) for f in
                    ["genre","artist","album","year","title"]},
                    "_subgenre": sub,
                    "_source": "fpcalc", "_confidence": tags["_confidence"]}
                _save_fp_cache()
                if verbose:
                    print(green(f"matched → {main}" + (f"/{sub}" if sub else "") +
                                f"  ({tags['_confidence']}% confidence)"))
                return _fill(tags)
            else:
                if verbose:
                    print(yellow("no match →"), end=" ", flush=True)

    # ── Step 2.5: Local audio analysis (librosa) ────────────────────────────
    if HAS_LIBROSA:
        if verbose:
            print(f"{dim('[audio]')}", end=" ", flush=True)
        la_genre, la_sub, la_conf = analyse_audio(filepath)
        if la_genre != UNKNOWN and la_conf >= 30:
            tags["genre"]       = la_genre
            tags["_subgenre"]   = la_sub
            tags["_source"]     = "local_analysis"
            tags["_confidence"] = la_conf
            _step_counts["local_analysis"] += 1
            if verbose:
                sub_str = f"/{la_sub}" if la_sub else ""
                print(cyan(f"→ {la_genre}{sub_str}  ({la_conf}%)"))
            return _fill(tags)
        else:
            if verbose:
                print(yellow("unclear →"), end=" ", flush=True)

    # ── Step 5: Filename heuristic BEFORE artist lookup ──────────────────────
    # [2] Try filename before artist — filename is more song-specific
    if verbose:
        print(f"{dim('[filename]')}...", end=" ", flush=True)
    genre = get_genre_from_filename(filepath)
    if genre:
        main, sub = canonicalise_genre_full(genre)
        tags["genre"]       = main
        tags["_subgenre"]   = sub
        tags["_source"]     = "filename"
        tags["_confidence"] = CONFIDENCE["filename"]
        _step_counts["filename"] += 1
        if verbose:
            print(yellow(f"guessed → {main}" + (f"/{sub}" if sub else "") +
                         f"  ({CONFIDENCE['filename']}% confidence)"))
        return _fill(tags)
    else:
        if verbose:
            print(yellow("no clue →"), end=" ", flush=True)

    # ── Step 4: Artist lookup (last resort before Unknown) ───────────────────
    # [2] Now truly last resort — after filename heuristic fails
    artist = tags.get("artist")
    if artist and artist != UNKNOWN:
        if verbose:
            print(f"{dim('[artist-lookup]')}...", end=" ", flush=True)
        genre = get_genre_by_artist(artist)
        if genre:
            main, sub = canonicalise_genre_full(genre)
            tags["genre"]       = main
            tags["_subgenre"]   = sub
            tags["_source"]     = "artist_lookup"
            tags["_confidence"] = CONFIDENCE["artist_lookup"]
            _step_counts["artist_lookup"] += 1
            if verbose:
                print(yellow(f"{main}" + (f"/{sub}" if sub else "") +
                             f"  ({CONFIDENCE['artist_lookup']}% confidence)"))
            return _fill(tags)
        else:
            if verbose:
                print(red("unknown"))
    else:
        if verbose:
            print(red("no artist tag"))

    # ── Unknown ──────────────────────────────────────────────────────────────
    tags["_source"]     = "unknown"
    tags["_confidence"] = 0
    _step_counts["unknown"] += 1
    if verbose:
        print(f"    {red('✗ unidentifiable → Unknown/')}")
    return _fill(tags)


def _fill(meta: dict) -> dict:
    for k in list(TAG_KEYS.keys()) + ["genre"]:
        if not meta.get(k):
            meta[k] = UNKNOWN
    if "_confidence" not in meta:
        meta["_confidence"] = 0
    if "_subgenre" not in meta:
        meta["_subgenre"] = None
    return meta


# ══════════════════════════════════════════════════════════════════════════════
# Destination conflict detection
# ══════════════════════════════════════════════════════════════════════════════

def _count_music(folder: Path) -> int:
    return sum(1 for f in folder.rglob("*") if f.suffix.lower() in SUPPORTED)

def _get_subdirs(folder: Path) -> list:
    try:
        return sorted(c for c in folder.iterdir() if c.is_dir())
    except Exception:
        return []

def detect_existing(dest: Path, mode: str) -> dict:
    result = {"top_folder": None, "subfolders": [], "total_files": 0}
    if not dest.is_dir():
        return result
    top_name = "Artist" if mode == "artist_album" else mode.title()
    top_folder = None
    for child in dest.iterdir():
        if child.is_dir() and child.name.lower() == top_name.lower():
            top_folder = child
            break
    if not top_folder:
        return result
    result["top_folder"] = top_folder
    subs = _get_subdirs(top_folder)
    if mode == "artist_album":
        deep = []
        for a in subs:
            albs = _get_subdirs(a)
            deep.extend(albs if albs else [a])
        result["subfolders"] = deep
    else:
        result["subfolders"] = subs
    result["total_files"] = _count_music(top_folder)
    return result

def prompt_conflict(dest: Path, existing: dict, mode: str) -> Path:
    tf   = existing["top_folder"]
    subs = existing["subfolders"]
    n    = existing["total_files"]
    print(f"\n  {yellow('⚠  Existing sorted folders found:')}")
    print(f"  {cyan('📁')} {tf.name}/  {dim(f'({n} files already sorted)')}")
    for sub in subs[:15]:
        try:   rel = sub.relative_to(tf)
        except ValueError: rel = Path(sub.name)
        print(f"     {cyan('📁')} {rel}/  {dim(f'({_count_music(sub)} files)')}")
    if len(subs) > 15:
        print(f"     {dim(f'… and {len(subs)-15} more')}")
    print(f"\n  {bold('What would you like to do?')}")
    print(f"    1) Merge         — add new files alongside existing")
    print(f"    2) New subfolder — create Sorted_Music/ inside destination")
    print(f"    3) New path      — type a different destination")
    while True:
        ch = input(f"\n  {cyan('›')} [1/2/3]: ").strip()
        if ch == "1":
            print(f"  {green('→ Merging')}")
            return dest
        if ch == "2":
            nd = dest / "Sorted_Music"
            nd.mkdir(parents=True, exist_ok=True)
            print(f"  {green(f'→ {nd}')}")
            return nd
        if ch == "3":
            while True:
                raw = input(f"  {cyan('›')} New path: ").strip().strip('"')
                if not raw: continue
                p = Path(raw).expanduser().resolve()
                p.mkdir(parents=True, exist_ok=True)
                ex2 = detect_existing(p, mode)
                if ex2["top_folder"]:
                    return prompt_conflict(p, ex2, mode)
                print(f"  {green(f'→ {p}')}")
                return p


# ══════════════════════════════════════════════════════════════════════════════
# Sorting destination
# ══════════════════════════════════════════════════════════════════════════════

def dest_folder(meta: dict, mode: str, base: Path,
               genre_depth: str = "main") -> Path:
    """
    Build the destination folder path for a file.

    genre_depth:
      "main" → Genre/Hip-Hop/              (Option A — simple)
      "sub"  → Genre/Hip-Hop/Trap/         (Option B — hierarchical)
               Genre/Pop/                  (no subgenre added when none exists
                                            or when confidence is low < 70%)
    """
    g  = meta["genre"];   ar = meta["artist"]
    al = meta["album"];   yr = meta["year"]

    if mode == "genre":
        if genre_depth == "sub":
            subgenre = meta.get("_subgenre")
            conf     = meta.get("_confidence", 0)
            # Only add subgenre folder when:
            #   • a meaningful subgenre was identified
            #   • confidence is high enough to trust it (≥ 70%)
            if subgenre and subgenre != UNKNOWN and conf >= 70:
                return base / "Genre" / g / subgenre
        return base / "Genre" / g

    if mode == "artist":       return base / "Artist"   / ar
    if mode == "album":        return base / "Album"    / al
    if mode == "year":         return base / "Year"     / yr
    if mode == "artist_album": return base / "Artist"   / ar / al
    if mode == "composer":     return base / "Composer" / meta["composer"]
    if mode == "track_number":
        tn = meta.get("track_number", UNKNOWN)
        try:
            n    = int(tn)
            band = f"{((n-1)//10)*10+1:02d}-{((n-1)//10+1)*10:02d}"
        except Exception:
            band = UNKNOWN
        return base / "Track" / band
    raise ValueError(mode)

def find_music_files(folder: Path) -> list:
    files = []
    for root, _, fns in os.walk(folder):
        for fn in fns:
            p = Path(root) / fn
            if p.suffix.lower() in SUPPORTED:
                files.append(p)
    return sorted(files)

def build_plan(files: list, mode: str, base: Path,
               fpcalc: str | None, verbose: bool,
               genre_depth: str = "main") -> list:
    plan = []
    total = len(files)
    for i, fp in enumerate(files):
        if verbose:
            fmt = fp.suffix.upper().lstrip(".")
            print(f"\n  [{i+1}/{total}] {bold(fp.name)}  {dim(f'[{fmt}]')}")
        else:
            pct = int((i / total) * 30)
            print(f"  [{'█'*pct}{'░'*(30-pct)}] {i+1}/{total}  {fp.name[:38]}\r",
                  end="", flush=True)
        meta = resolve_metadata(fp, fpcalc, verbose)
        plan.append((fp, dest_folder(meta, mode, base, genre_depth) / fp.name, meta))
    if not verbose:
        print(f"  [{'█'*30}] {total}/{total}  complete{' '*25}")
    return plan



# ══════════════════════════════════════════════════════════════════════════════
# STEP 2.5 — Local audio analysis (librosa)
# Works on ANY file — UUID-named, untagged, not in any database.
# No internet required.
# ══════════════════════════════════════════════════════════════════════════════

_GENRE_AUDIO_PROFILES = [
    ("Electronic",  125, 180, 0.060, 0.160, 3000, 9000, -200, -50),
    ("Hip-Hop",      70, 115, 0.035, 0.095, 1400, 3800, -300,-100),
    ("Trap",         60, 100, 0.030, 0.090, 1600, 4200, -280, -80),
    ("Rock",        100, 170, 0.080, 0.200, 2000, 5500, -250, -60),
    ("Metal",       120, 220, 0.100, 0.250, 2500, 7000, -220, -40),
    ("Pop",          90, 145, 0.030, 0.100, 2000, 5000, -280, -80),
    ("R&B",          60, 110, 0.020, 0.080, 1300, 3500, -350,-120),
    ("Afrobeats",    90, 135, 0.030, 0.090, 1700, 4200, -300, -90),
    ("Reggae",       60, 100, 0.020, 0.075, 1100, 3200, -380,-140),
    ("Dancehall",    80, 120, 0.030, 0.090, 1500, 4000, -300,-100),
    ("Gospel",       60, 120, 0.020, 0.080, 1100, 3400, -380,-130),
    ("Jazz",         50, 180, 0.015, 0.070, 1000, 3500, -400,-150),
    ("Blues",        60, 140, 0.020, 0.080, 1000, 3200, -400,-150),
    ("Classical",    35, 140, 0.005, 0.055,  700, 3000, -450,-180),
    ("Country",      80, 150, 0.030, 0.090, 1500, 4000, -320,-110),
    ("Folk",         60, 130, 0.020, 0.080, 1100, 3300, -380,-140),
    ("Latin",        90, 160, 0.030, 0.095, 1600, 4500, -300, -90),
    ("Hiplife",      85, 125, 0.030, 0.090, 1600, 4000, -300, -95),
]

_PROFILE_TO_CANONICAL = {
    "Trap": "Hip-Hop", "Dancehall": "Reggae",
    "Blues": "Jazz",   "Folk": "Country",
}


def _load_audio(filepath: Path, sr: int = 22050, duration: int = 60):
    """
    Load audio into a numpy array, trying multiple decoders in order.

    Decoder chain:
      1. soundfile  — fast, handles WAV/FLAC/OGG perfectly
      2. librosa    — handles most MP3s via audioread/soundfile
      3. ffmpeg     — handles corrupted files, bad headers, any format
                      (suppresses all mpg123 junk warnings completely)

    Returns (y, sr) or (None, None) if all decoders fail.
    """
    import numpy as _np

    # ── Decoder 1: soundfile (fast, no stderr spam) ───────────────────────────
    try:
        import soundfile as _sf
        with _sf.SoundFile(str(filepath)) as f:
            frames  = min(int(f.samplerate * duration), len(f))
            y_raw   = f.read(frames=frames, dtype='float32', always_2d=True)
            y_mono  = y_raw.mean(axis=1)
            # Resample if needed
            if f.samplerate != sr:
                import librosa as _lr
                y_mono = _lr.resample(y_mono, orig_sr=f.samplerate, target_sr=sr)
            return y_mono, sr
    except Exception:
        pass

    # ── Decoder 2: librosa native (handles most MP3s) ─────────────────────────
    try:
        import librosa as _lr
        import os as _os
        # Redirect stderr at OS level to suppress C-library mpg123 messages
        _devnull = _os.open(_os.devnull, _os.O_WRONLY)
        _old_stderr = _os.dup(2)
        _os.dup2(_devnull, 2)
        _os.close(_devnull)
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                y, actual_sr = _lr.load(str(filepath), sr=sr, mono=True,
                                        duration=float(duration), res_type='kaiser_fast')
        finally:
            _os.dup2(_old_stderr, 2)
            _os.close(_old_stderr)
        return y, actual_sr
    except Exception:
        pass

    # ── Decoder 3: ffmpeg (handles corrupted/bad-header files) ───────────────
    fpcalc_dir = shutil.which("ffmpeg")
    if fpcalc_dir:
        import tempfile, os
        tmp = tempfile.mktemp(suffix='.wav')
        try:
            result = subprocess.run([
                "ffmpeg", "-y", "-loglevel", "quiet",  # suppress ALL output
                "-i", str(filepath),
                "-t", str(duration),
                "-ar", str(sr),
                "-ac", "1",
                "-f", "wav", tmp
            ], capture_output=True, timeout=30)

            if result.returncode == 0:
                import soundfile as _sf
                y, actual_sr = _sf.read(tmp, dtype='float32')
                return y, actual_sr
        except Exception:
            pass
        finally:
            if os.path.exists(tmp):
                try:
                    os.unlink(tmp)
                except Exception:
                    pass

    return None, None


def analyse_audio(filepath: Path) -> tuple:
    """
    Classify genre from raw audio waveform using librosa.
    Returns (main_genre, subgenre_or_None, confidence_0_to_100).
    Handles corrupted files, bad MP3 headers, UUID-named files — anything.
    """
    if not HAS_LIBROSA:
        return UNKNOWN, None, 0

    import numpy as _np

    y, sr = _load_audio(filepath)
    if y is None or len(y) < sr * 2:
        return UNKNOWN, None, 0

    try:
        import librosa as _lr
        tempo_arr, _ = _lr.beat.beat_track(y=y, sr=sr)
        tempo    = float(_np.mean(tempo_arr)) if hasattr(tempo_arr, "__len__") else float(tempo_arr)
        centroid = float(_np.mean(_lr.feature.spectral_centroid(y=y, sr=sr)))
        zcr      = float(_np.mean(_lr.feature.zero_crossing_rate(y=y)))
        mfccs    = _lr.feature.mfcc(y=y, sr=sr, n_mfcc=13)
        mfcc1    = float(_np.mean(mfccs[0]))
    except Exception:
        return UNKNOWN, None, 0

    def in_range(val, lo, hi, w=1.0):
        if lo <= val <= hi: return w
        margin = (hi - lo) * 0.4
        dist   = (lo - val) if val < lo else (val - hi)
        return w * max(0.0, 1.0 - dist / margin) if margin > 0 else 0.0

    scores = {}
    for (name, tlo, thi, zlo, zhi, clo, chi, m1lo, m1hi) in _GENRE_AUDIO_PROFILES:
        scores[name] = (in_range(tempo, tlo, thi, 3.0) + in_range(zcr, zlo, zhi, 2.5) +
                        in_range(centroid, clo, chi, 2.0) + in_range(mfcc1, m1lo, m1hi, 1.5))

    ranked    = sorted(scores.items(), key=lambda x: x[1], reverse=True)
    best, bsc = ranked[0]
    second    = ranked[1][1] if len(ranked) > 1 else 0.0
    confidence = min(int((bsc / 9.0) * 100 + min((bsc - second) * 8, 15)), 75)

    if confidence < 25:
        return UNKNOWN, None, 0

    main_genre = _PROFILE_TO_CANONICAL.get(best, best)
    subgenre   = best if best != main_genre else None
    canon_main, canon_sub = canonicalise_genre_full(main_genre)
    if canon_main == UNKNOWN: canon_main = main_genre
    if subgenre:
        _, canon_sub = canonicalise_genre_full(subgenre)
        if not canon_sub: canon_sub = subgenre

    return canon_main, canon_sub, confidence


# ══════════════════════════════════════════════════════════════════════════════
# Preview & Execute
# ══════════════════════════════════════════════════════════════════════════════

_BADGE = {
    "tag":            green("    [tag]"),
    "pyacoustid":     blue("     [fp]"),
    "fpcalc":         blue("  [fpcalc]"),
    "local_analysis": cyan("  [audio]"),
    "artist_lookup":  yellow(" [artist]"),
    "filename":       yellow("   [file]"),
    "cache":          cyan("  [cache]"),
    "unknown":        red("      [?]"),
}

def print_preview(plan: list, mode: str, dest: Path):
    groups = defaultdict(list)
    for src, dst, meta in plan:
        groups[dst.parent].append((src, dst, meta))

    print()
    print(bold(f"  Preview — sort by {mode.upper().replace('_',' + ')}"))
    print(f"  {dim('Destination: ' + str(dest))}")
    print(dim("  " + "─" * 68))

    for folder in sorted(groups):
        entries = groups[folder]
        try:    rel = folder.relative_to(dest)
        except: rel = folder
        print(f"\n  {cyan('📁')} {bold(str(rel))}/")
        for src, dst, meta in entries[:8]:
            badge    = _BADGE.get(meta.get("_source","unknown"), "      [?]")
            conf     = meta.get("_confidence", 0)
            conflict = red("  ⚠ exists") if dst.exists() else ""
            conf_str = dim(f" {conf}%") if conf > 0 else ""
            print(f"     {badge}{conf_str}  {src.name}{conflict}")
        if len(entries) > 8:
            print(f"     {dim(f'… and {len(entries)-8} more')}")

    counts = defaultdict(int)
    for _, _, m in plan:
        counts[m.get("_source","unknown")] += 1

    print()
    print(dim("  " + "─" * 68))
    print(f"  {bold(str(len(plan)))} file(s)  →  {bold(str(len(groups)))} folder(s)")
    print()

    # [7] Confidence report
    print(f"  {bold('Results by method (with confidence):')}")
    order = ["tag","cache","pyacoustid","fpcalc","local_analysis","filename","artist_lookup","unknown"]
    descs = {
        "tag":            f"embedded tags        ({CONFIDENCE['tag']}% confidence)",
        "cache":           "fingerprint cache    (reused, no network call)",
        "pyacoustid":     f"audio fingerprint    ({CONFIDENCE['pyacoustid']}% confidence)",
        "fpcalc":         f"audio fingerprint    ({CONFIDENCE['fpcalc']}% confidence)",
        "local_analysis": f"local audio analysis ({CONFIDENCE['local_analysis']}% avg) — librosa waveform",
        "filename":       f"filename heuristic   ({CONFIDENCE['filename']}% confidence)",
        "artist_lookup":  f"artist name lookup   ({CONFIDENCE['artist_lookup']}% confidence)",
        "unknown":         "unidentifiable       (0% → Unknown/)",
    }
    for src in order:
        cnt = counts.get(src, 0)
        if cnt:
            badge = _BADGE.get(src, "   [?]")
            print(f"  {badge}  {cnt:>4}  {dim(descs[src])}")

    unk = counts.get("unknown", 0)
    if unk:
        print(f"\n  {yellow('Tip:')} {unk} file(s) in Unknown/.")
        if not fpcalc:
            print(f"         • install fpcalc for audio fingerprinting")
        if not _api_status["musicbrainz"]:
            print(f"         • check internet — MusicBrainz unreachable")
        print(f"         • use MusicBrainz Picard to tag files manually")
    print()

def execute_plan(plan: list, move: bool):
    ok = skip = err = 0
    action = "Moving" if move else "Copying"
    total  = len(plan)
    for i, (src, dst, _) in enumerate(plan):
        pct = int(((i+1)/total)*30)
        print(f"  {action} [{'█'*pct}{'░'*(30-pct)}] {i+1}/{total}\r", end="", flush=True)
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.exists():
                skip += 1
                continue
            if move:
                shutil.move(str(src), dst)
            else:
                shutil.copy2(src, dst)
            ok += 1
        except Exception as e:
            err += 1
            print(f"\n  {red('Error')} {src.name}: {e}")
    print()
    print(green(f"\n  ✓ {action} complete!"))
    print(f"  {green(str(ok))} done  |  {yellow(str(skip))} skipped  |  {red(str(err))} errors\n")


# ══════════════════════════════════════════════════════════════════════════════
# Interactive
# ══════════════════════════════════════════════════════════════════════════════

def prompt_folder(prompt_text: str = "Music folder path: ") -> Path:
    print()
    while True:
        src = input(f"  {cyan('›')} {prompt_text}").strip().strip('"')
        source = Path(src).expanduser().resolve()
        if source.is_dir():
            return source
        print(f"  {red('Folder not found.')} Try again.")


def interactive_menu() -> str:
    print()
    print(bold("  ♫  Music Sorter v7"))
    print(dim("  " + "─" * 56))
    print()
    print("  What would you like to do?")
    print("    1) Sort music files")
    print("    2) Find duplicate music files")
    print("    3) Test internet APIs")
    print("    4) Clear fingerprint cache")
    print("    5) Exit")
    while True:
        ch = input(f"\n  {cyan('›')} Select [1-5]: ").strip()
        if ch == "1":
            return "sort"
        if ch == "2":
            return "duplicates"
        if ch == "3":
            return "test_apis"
        if ch == "4":
            return "clear_cache"
        if ch == "5":
            sys.exit(0)
        print(f"  {red('Invalid choice.')}")


def interactive() -> tuple:
    print()
    print(bold("  ♫  Music Sorter v7"))
    print(dim("  " + "─" * 56))
    print()

    source = prompt_folder("Music folder path: ")

    print(f"\n  {bold('Sort by:')}")
    print("    1) Genre          (Hip-Hop, Afrobeats, Gospel, R&B, Pop …)")
    print("    2) Artist         (Sarkodie/, Chris Brown/, Stonebwoy/ …)")
    print("    3) Album          (one folder per album)")
    print("    4) Year           (2019/, 2020/, 2021/ …)")
    print("    5) Artist + Album (Artist/Sarkodie/Highest/ …)")
    print("    6) Composer       (Bach/, Beethoven/ …)")
    print("    7) Track number   (01-10/, 11-20/ …)")
    mode_map = {"1":"genre","2":"artist","3":"album","4":"year",
                "5":"artist_album","6":"composer","7":"track_number"}
    while True:
        ch = input(f"\n  {cyan('›')} Enter [1-7]: ").strip()
        if ch in mode_map: mode = mode_map[ch]; break

    # ── Genre depth prompt (only when sorting by genre) ───────────────────────
    genre_depth = "main"
    if mode == "genre":
        print(f"\n  {bold('Genre folder structure:')}")
        print(f"    {bold('A) Main genre only')}  {dim('— simpler, cleaner')}")
        print(f"       {dim('Genre/Hip-Hop/')}")
        print(f"       {dim('Genre/Pop/')}")
        print(f"       {dim('Genre/Afrobeats/')}")
        print()
        print(f"    {bold('B) Main genre + Subgenre')}  {dim('— detailed, scalable')}")
        print(f"       {dim('Genre/Hip-Hop/Trap/')}")
        print(f"       {dim('Genre/Hip-Hop/Drill/')}")
        print(f"       {dim('Genre/Rock/Grunge/')}")
        print(f"       {dim('Genre/Pop/')}")
        print(f"       {dim('  (subgenre only added when meaningful + confidence ≥ 70%)')}")
        while True:
            gd = input(f"\n  {cyan('›')} Enter [A/B]: ").strip().upper()
            if gd in ("A","B"):
                genre_depth = "main" if gd == "A" else "sub"
                break

    print(f"\n  {bold('Destination')}")
    print(f"  {dim('Press Enter to sort inside the music folder itself.')}")
    raw  = input(f"\n  {cyan('›')} Destination (or Enter for same): ").strip().strip('"')
    dest = Path(raw).expanduser().resolve() if raw else source
    dest.mkdir(parents=True, exist_ok=True)

    ex = detect_existing(dest, mode)
    if ex["top_folder"]:
        dest = prompt_conflict(dest, ex, mode)

    print(f"\n  {bold('Action:')}")
    print("    1) Copy  (safe — originals stay)")
    print("    2) Move  (originals relocated)")
    while True:
        a = input(f"\n  {cyan('›')} [1/2]: ").strip()
        if a in ("1","2"): move = a == "2"; break

    return source, dest, mode, move, genre_depth


# ══════════════════════════════════════════════════════════════════════════════
# Entry point
# ══════════════════════════════════════════════════════════════════════════════

def main():
    parser = argparse.ArgumentParser(description="Music Sorter v6")
    parser.add_argument("folder",  nargs="?")
    parser.add_argument("mode",    nargs="?", choices=SORT_MODES)
    parser.add_argument("--dest")
    parser.add_argument("--move",             action="store_true")
    parser.add_argument("--verbose",          action="store_true")
    parser.add_argument("--yes","-y",         action="store_true")
    parser.add_argument("--test",             action="store_true",
                        help="Test APIs and exit")
    parser.add_argument("--find-duplicates",  action="store_true",
                        help="Scan for duplicate files and report them")
    parser.add_argument("--genre-depth", choices=["main","sub"], default="main",
                        help="A=main only (Genre/Hip-Hop/) or B=sub (Genre/Hip-Hop/Trap/)")
    parser.add_argument("--clear-cache",      action="store_true",
                        help="Delete the fingerprint cache and start fresh")
    args = parser.parse_args()

    # Clear cache
    if args.clear_cache:
        if CACHE_FILE.exists():
            CACHE_FILE.unlink()
            print(green("  ✓ Fingerprint cache cleared."))
        else:
            print("  No cache file found.")
        sys.exit(0)

    # Load cache
    _load_fp_cache()
    cache_size = len(_fp_cache)

    fpcalc = find_fpcalc()
    print()
    if fpcalc:
        lib = "pyacoustid" if HAS_ACOUSTID else "fpcalc direct"
        print(f"  {green('✓ fpcalc')}  {dim(f'fingerprinting via {lib}')}")
    else:
        explain_fpcalc()

    if HAS_LIBROSA:
        print(f"  {green('✓ librosa')} {dim('local audio analysis active — works on any file, no internet')}")
    else:
        print(f"  {yellow('⚠ librosa not installed')} — {dim('run: pip install librosa')}")

    if cache_size:
        print(f"  {green(f'✓ cache')}  {dim(f'{cache_size} files already fingerprinted (will be skipped)')}")

    verify_apis()

    if args.test:
        print(f"  {bold('API status:')}")
        for api, ok in _api_status.items():
            print(f"    {api:<15} {green('✓') if ok else red('✗')}")
        sys.exit(0)

    if not args.folder:
        action = interactive_menu()
        if action == "sort":
            source, dest, mode, move, genre_depth = interactive()
            verbose  = True
            auto_yes = False
        elif action == "duplicates":
            source = prompt_folder("Music folder path: ")
            print(f"  Scanning {cyan(str(source))} ...")
            files = find_music_files(source)
            if not files:
                print(f"  {yellow('No music files found.')}")
                sys.exit(0)
            print(f"\n  {bold('Duplicate Detection')}")
            dupes = find_duplicates(files)
            if not dupes:
                print(f"  {green('No duplicates found.')}\n")
            else:
                total_dupes = sum(len(v)-1 for v in dupes.values())
                print(f"  {yellow(f'Found {len(dupes)} duplicate group(s) ({total_dupes} redundant file(s)):')}\n")
                for i, (h, paths) in enumerate(dupes.items(), 1):
                    print(f"  Group {i}:  {dim(h[:12] + '…')}")
                    for p in paths:
                        size = p.stat().st_size // 1024
                        print(f"    {cyan('→')} {p}  {dim(f'({size} KB)')}")
                    print()
            sys.exit(0)
        elif action == "test_apis":
            print(f"  {bold('Checking APIs...')}")
            verify_apis()
            print(f"  {bold('API status:')}")
            for api, ok in _api_status.items():
                print(f"    {api:<15} {green('✓') if ok else red('✗')}")
            sys.exit(0)
        elif action == "clear_cache":
            print()
            if CACHE_FILE.exists():
                if input(f"  {yellow('Clear fingerprint cache? [y/n]: ')}").strip().lower() in ('y','yes'):
                    CACHE_FILE.unlink()
                    print(f"  {green('✓ Fingerprint cache cleared.')}")
            else:
                print(f"  {yellow('No cache file found.')}")
            sys.exit(0)
        else:
            sys.exit(0)
    else:
        source = Path(args.folder).expanduser().resolve()
        if not source.is_dir():
            print(red(f"\n  '{args.folder}' not found.\n")); sys.exit(1)
        dest        = Path(args.dest).expanduser().resolve() if args.dest else source
        mode        = args.mode or "genre"
        move        = args.move
        verbose     = args.verbose
        auto_yes    = args.yes
        genre_depth = getattr(args, "genre_depth", "main")
        dest.mkdir(parents=True, exist_ok=True)
        ex = detect_existing(dest, mode)
        if ex["top_folder"] and not auto_yes:
            dest = prompt_conflict(dest, ex, mode)

    print(f"  Scanning {cyan(str(source))} ...")
    files = find_music_files(source)
    if not files:
        print(f"  {yellow('No music files found.')}")
        sys.exit(0)

    # [6] Duplicate detection
    if args.find_duplicates:
        print(f"\n  {bold('Duplicate Detection')}")
        dupes = find_duplicates(files)
        if not dupes:
            print(f"  {green('No duplicates found.')}\n")
        else:
            total_dupes = sum(len(v)-1 for v in dupes.values())
            print(f"  {yellow(f'Found {len(dupes)} duplicate group(s) ({total_dupes} redundant file(s)):')}\n")
            for i, (h, paths) in enumerate(dupes.items(), 1):
                print(f"  Group {i}:  {dim(h[:12]+'…')}")
                for p in paths:
                    size = p.stat().st_size // 1024
                    print(f"    {cyan('→')} {p}  {dim(f'({size} KB)')}")
                print()
        sys.exit(0)

    # Pre-scan
    tagged   = sum(1 for f in files if read_tags(f).get("genre"))
    untagged = len(files) - tagged
    cached   = sum(1 for f in files if _file_key(f) in _fp_cache)
    formats  = defaultdict(int)
    for f in files: formats[f.suffix.lower()] += 1

    print(f"\n  Found {bold(str(len(files)))} file(s):")
    print(f"    {green('✓')} {tagged}  have genre tags  {dim('(sorted instantly)')}")
    if cached:
        print(f"    {cyan('✓')} {cached}  in fingerprint cache  {dim('(reused, no network call)')}")
    if untagged:
        chain = []
        if fpcalc: chain.append("fingerprint")
        if HAS_LIBROSA: chain.append("audio analysis")
        chain.append("filename heuristic")
        if _api_status["musicbrainz"]: chain.append("artist lookup")
        print(f"    {yellow('○')} {untagged}  need lookup  {dim('→ ' + ' → '.join(chain))}")
    print(f"\n  {dim('Formats: ' + ', '.join(f'{e}({n})' for e,n in sorted(formats.items())))}")
    print()

    plan = build_plan(files, mode, dest, fpcalc, verbose, genre_depth)
    print_preview(plan, mode, dest)

    if not auto_yes:
        ans = input(f"  {cyan('›')} Proceed? [y/n]: ").strip().lower()
        if ans not in ("y","yes"):
            print(f"\n  {yellow('Cancelled.')}\n")
            sys.exit(0)

    execute_plan(plan, move=move)


if __name__ == "__main__":
    main()