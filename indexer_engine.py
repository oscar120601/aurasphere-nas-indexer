#!/usr/bin/env python3
"""
QuestInfuseVR Mac High-Speed Companion Indexer (Option 1A)

Runs on macOS (Apple Silicon / Intel multi-core) over mounted NAS SMB shares (`/Volumes/...`),
generating 100% QuestInfuseVR-compatible `_QuestInfuseSync/` indexes & compressed 360px JPEG
thumbnails (for both Main Space and AES-256-GCM encrypted Personal Space).

Zero pip installs required on macOS when `ffmpeg`, `ffprobe`, `exiftool`, `sips`, and Python
`cryptography` are present (all gracefully degrade if any optional tool is missing).
"""

from __future__ import annotations

import concurrent.futures
import datetime
import gzip
import hashlib
import io
import json
import math
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fast_exif import extract_fast_media_location  # noqa: E402

# --- Constants matching QuestInfuseVR Android app 1:1 ---

SCHEMA_VERSION = 2
SYNC_FOLDER_NAME = "_QuestInfuseSync"
STANDARD_BACKUP_REL = f"{SYNC_FOLDER_NAME}/library_backup.json"
STANDARD_BACKUP_GZ_REL = f"{SYNC_FOLDER_NAME}/library_backup.json.gz"
STANDARD_DELTA_GZ_REL = f"{SYNC_FOLDER_NAME}/library_delta.json.gz"
STANDARD_MANIFEST_REL = f"{SYNC_FOLDER_NAME}/sync_manifest.json"
PRIVATE_BACKUP_REL = f"{SYNC_FOLDER_NAME}/sync_meta.dat"
PRIVATE_DELTA_REL = f"{SYNC_FOLDER_NAME}/sync_delta.dat"
PRIVATE_MANIFEST_REL = f"{SYNC_FOLDER_NAME}/sync_meta_manifest.json"
STANDARD_THUMBS_REL = f"{SYNC_FOLDER_NAME}/thumbs"
PRIVATE_THUMBS_REL = f"{SYNC_FOLDER_NAME}/cache_bin"
MAX_DELTA_ITEMS = 5_000

CRYPTO_MAGIC = 0x51495332  # "QIS2"
CRYPTO_VERSION = 1
SALT_BYTES = 16
IV_BYTES = 12
PBKDF2_ITERATIONS = 65_536

VIDEO_EXTS = {"mp4", "mkv", "mov", "webm"}
PHOTO_EXTS = {"jpg", "jpeg", "png", "webp", "heic", "bmp"}
IMAGE_SIDECAR_EXTS = ("jpg", "jpeg", "png", "webp")
GENERIC_SIDECAR_BASES = {
    "poster", "fanart", "folder", "backdrop", "cover",
    "banner", "thumb", "landscape", "clearlogo", "disc",
}
SKIP_DIR_NAMES = {
    "@eadir", "#recycle", "#snapshot", "$recycle.bin",
    "system volume information", "_questinfusesync", "@tmp", "@recycle",
}
SKIP_DIR_PREFIXES = (".", "$", "#", "@")
MAX_SCAN_DEPTH = 10
LOCATION_CHECKED_NO_DATE = -1

# Exact 1:1 copy of MediaLocationExtractor.KNOWN_PLACES
KNOWN_PLACES: list[tuple[str, float, float, float]] = [
    # Taiwan
    ("台北", 25.0330, 121.5654, 28.0),
    ("新北", 25.0120, 121.4657, 35.0),
    ("基隆", 25.1276, 121.7392, 20.0),
    ("桃園", 24.9936, 121.3010, 32.0),
    ("新竹", 24.8138, 120.9675, 32.0),
    ("苗栗", 24.5602, 120.8214, 35.0),
    ("台中", 24.1477, 120.6736, 40.0),
    ("彰化", 24.0518, 120.5161, 30.0),
    ("南投", 23.9609, 120.9719, 45.0),
    ("雲林", 23.7092, 120.4313, 35.0),
    ("嘉義", 23.4801, 120.4491, 40.0),
    ("台南", 22.9997, 120.2270, 40.0),
    ("高雄", 22.6273, 120.3014, 45.0),
    ("屏東・墾丁", 22.0042, 120.7438, 65.0),
    ("宜蘭", 24.7570, 121.7530, 40.0),
    ("花蓮", 23.9872, 121.6016, 65.0),
    ("台東", 22.7583, 121.1444, 65.0),
    ("澎湖", 23.5712, 119.5793, 45.0),
    ("金門", 24.4493, 118.3767, 30.0),
    # Japan
    ("東京", 35.6762, 139.6503, 55.0),
    ("橫濱・鎌倉", 35.4437, 139.6380, 40.0),
    ("箱根・富士山", 35.3606, 138.7274, 55.0),
    ("輕井澤・長野", 36.3489, 138.5970, 65.0),
    ("大阪", 34.6937, 135.5023, 45.0),
    ("京都", 35.0116, 135.7681, 40.0),
    ("奈良", 34.6851, 135.8048, 30.0),
    ("神戶", 34.6901, 135.1955, 35.0),
    ("名古屋", 35.1815, 136.9066, 60.0),
    ("金澤・白川鄉", 36.5613, 136.6562, 75.0),
    ("札幌・小樽", 43.0618, 141.3545, 75.0),
    ("函館", 41.7687, 140.7288, 65.0),
    ("富良野・旭川", 43.7706, 142.3650, 90.0),
    ("福岡", 33.5902, 130.4017, 65.0),
    ("熊本・阿蘇", 32.8032, 130.7079, 65.0),
    ("長崎", 32.7503, 129.8777, 55.0),
    ("鹿兒島", 31.5966, 130.5571, 65.0),
    ("廣島", 34.3853, 132.4553, 65.0),
    ("仙台", 38.2682, 140.8694, 80.0),
    ("沖繩・那霸", 26.2124, 127.6809, 90.0),
    ("石垣島", 24.3407, 124.1556, 60.0),
    # Korea & East Asia
    ("首爾", 37.5665, 126.9780, 65.0),
    ("釜山", 35.1796, 129.0756, 60.0),
    ("濟州島", 33.4996, 126.5312, 65.0),
    ("香港", 22.3193, 114.1694, 35.0),
    ("澳門", 22.1987, 113.5439, 20.0),
    ("深圳", 22.5431, 114.0579, 50.0),
    ("廣州", 23.1291, 113.2644, 65.0),
    ("上海", 31.2304, 121.4737, 80.0),
    ("北京", 39.9042, 116.4074, 85.0),
    ("杭州", 30.2741, 120.1551, 65.0),
    ("成都", 30.5728, 104.0668, 85.0),
    # Southeast Asia
    ("曼谷", 13.7563, 100.5018, 80.0),
    ("清邁", 18.7883, 98.9853, 80.0),
    ("普吉島", 7.8804, 98.3923, 65.0),
    ("新加坡", 1.3521, 103.8198, 45.0),
    ("吉隆坡", 3.1390, 101.6869, 75.0),
    ("峇里島", -8.4095, 115.1889, 85.0),
    ("胡志明市", 10.8231, 106.6297, 75.0),
    ("河內", 21.0278, 105.8342, 75.0),
    ("峴港", 16.0544, 108.2022, 65.0),
    ("馬尼拉", 14.5995, 120.9842, 75.0),
    ("宿霧", 10.3157, 123.8854, 75.0),
    # Europe
    ("倫敦", 51.5074, -0.1278, 85.0),
    ("巴黎", 48.8566, 2.3522, 85.0),
    ("阿姆斯特丹", 52.3676, 4.9041, 75.0),
    ("法蘭克福", 50.1109, 8.6821, 80.0),
    ("慕尼黑", 48.1351, 11.5820, 85.0),
    ("柏林", 52.5200, 13.4050, 85.0),
    ("蘇黎世・瑞士", 47.3769, 8.5417, 95.0),
    ("維也納", 48.2082, 16.3738, 85.0),
    ("布拉格", 50.0755, 14.4378, 85.0),
    ("米蘭", 45.4642, 9.1900, 85.0),
    ("威尼斯", 45.4408, 12.3155, 65.0),
    ("佛羅倫斯", 43.7696, 11.2558, 70.0),
    ("羅馬", 41.9028, 12.4964, 85.0),
    ("巴塞隆納", 41.3851, 2.1734, 85.0),
    ("馬德里", 40.4168, -3.7038, 85.0),
    ("里斯本", 38.7223, -9.1393, 80.0),
    ("雷克雅維克・冰島", 64.1466, -21.9426, 180.0),
    # North America & Oceania
    ("舊金山・灣區", 37.7749, -122.4194, 95.0),
    ("洛杉磯", 34.0522, -118.2437, 95.0),
    ("拉斯維加斯", 36.1699, -115.1398, 95.0),
    ("西雅圖", 47.6062, -122.3321, 90.0),
    ("紐約", 40.7128, -74.0060, 95.0),
    ("波士頓", 42.3601, -71.0589, 85.0),
    ("芝加哥", 41.8781, -87.6298, 90.0),
    ("夏威夷・檀香山", 21.3069, -157.8583, 120.0),
    ("溫哥華", 49.2827, -123.1207, 90.0),
    ("多倫多", 43.6532, -79.3832, 90.0),
    ("雪梨", -33.8688, 151.2093, 95.0),
    ("墨爾本", -37.8136, 144.9631, 95.0),
    ("奧克蘭・紐西蘭", -36.8509, 174.7645, 110.0),
    ("皇后鎮・紐西蘭", -45.0312, 168.6626, 120.0),
]

# --- Regexes matching VrFormatParser.kt & MediaSpecParser.kt ---

_VR180_TB_RE = re.compile(
    r"(?:^|[._\-\s\[(])(?:180[._\-\s]?(?:tb|ou|bt|3dv|over[._\-]?under|top[._\-]?bottom)|(?:tb|ou|3dv)[._\-\s]?180|180x180[._\-\s]?3dv)(?:$|[._\-\s\]])",
    re.IGNORECASE,
)
_VR180_SBS_RE = re.compile(
    r"(?:^|[._\-\s\[(])(?:180[._\-\s]?(?:lr|rl|sbs|3dh|dh|side[._\-]?by[._\-]?side)|(?:lr|rl|sbs|3dh)[._\-\s]?180|180x180[._\-\s]?3dh|vr180|mkx200|vrca220|fisheye190|fisheye200)(?:$|[._\-\s\]])",
    re.IGNORECASE,
)
_GENERIC_SBS_RE = re.compile(r"(?:^|[._\-\s\[(])(?:sbs|3dh|lr)(?:$|[._\-\s\]])", re.IGNORECASE)
_VR360_SBS_RE = re.compile(
    r"(?:^|[._\-\s\[(])(?:360[._\-\s]?(?:lr|rl|sbs|3dh)|(?:lr|rl|sbs|3dh)[._\-\s]?360)(?:$|[._\-\s\]])",
    re.IGNORECASE,
)
_VR360_TB_RE = re.compile(
    r"(?:^|[._\-\s\[(])(?:360[._\-\s]?(?:tb|ou|3dv|bt)|(?:tb|ou|3dv)[._\-\s]?360)(?:$|[._\-\s\]])",
    re.IGNORECASE,
)
_VR360_MONO_RE = re.compile(r"(?:^|[._\-\s\[(])(?:vr360|360)(?:$|[._\-\s\]])", re.IGNORECASE)
_GENERIC_VR_FILE_RE = re.compile(
    r"(?:^|[._\-\s\[(])(?:[45678]k[._\-]?vr|hqvr|vr|vr[a-z]{1,4}[-_]?\d{2,5}|[a-z]{1,4}vr[-_]?\d{2,5})(?:$|[._\-\s\]])",
    re.IGNORECASE,
)
_VR_FOLDER_SEG_RE = re.compile(
    r"(?:^|[._\-\s\[(])(?:vr|vr180|[45678]k[._\-]?vr|180vr)(?:$|[._\-\s\]])",
    re.IGNORECASE,
)

_RES_PATTERNS = [
    (re.compile(r"(?:^|[._\-\s\[(])(?:8k|4320p)(?:$|[._\-\s\]])", re.IGNORECASE), "8K"),
    (re.compile(r"(?:^|[._\-\s\[(])(?:6k)(?:$|[._\-\s\]])", re.IGNORECASE), "6K"),
    (re.compile(r"(?:^|[._\-\s\[(])(?:5k)(?:$|[._\-\s\]])", re.IGNORECASE), "5K"),
    (re.compile(r"(?:^|[._\-\s\[(])(?:4k|2160p|uhd)(?:$|[._\-\s\]])", re.IGNORECASE), "4K"),
    (re.compile(r"(?:^|[._\-\s\[(])(?:1440p|2k)(?:$|[._\-\s\]])", re.IGNORECASE), "1440p"),
    (re.compile(r"(?:^|[._\-\s\[(])(?:1080p|fhd)(?:$|[._\-\s\]])", re.IGNORECASE), "1080p"),
]
_CODEC_PATTERNS = [
    (re.compile(r"(?:^|[._\-\s\[(])av1(?:$|[._\-\s\]])", re.IGNORECASE), "AV1"),
    (re.compile(r"(?:^|[._\-\s\[(])(?:hevc|h\.?265|x265)(?:$|[._\-\s\]])", re.IGNORECASE), "HEVC"),
    (re.compile(r"(?:^|[._\-\s\[(])(?:h\.?264|x264|avc)(?:$|[._\-\s\]])", re.IGNORECASE), "H.264"),
    (re.compile(r"(?:^|[._\-\s\[(])vp9(?:$|[._\-\s\]])", re.IGNORECASE), "VP9"),
]
_FPS_RE = re.compile(r"(?:^|[._\-\s\[(])(24|25|30|50|60|90|120)\s?fps(?:$|[._\-\s\]])", re.IGNORECASE)
_ISO6709_RE = re.compile(r"([+-]\d+(?:\.\d+)?)([+-]\d+(?:\.\d+)?)")


# --- Tool Detection ---

def _has_pillow() -> bool:
    try:
        from PIL import Image  # noqa: F401
        return True
    except Exception:
        return False


def detect_system_tools() -> dict[str, Any]:
    return {
        "cpu_count": os.cpu_count() or 4,
        "is_docker": bool(os.environ.get("DOCKER_NAS_ROOT")),
        "ffmpeg": shutil.which("ffmpeg"),
        "ffprobe": shutil.which("ffprobe"),
        "exiftool": shutil.which("exiftool"),
        "sips": shutil.which("sips"),
        "has_pillow": _has_pillow(),
        "has_cryptography": _has_cryptography(),
        "fast_exif": True,
    }


def _has_cryptography() -> bool:
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: F401
        return True
    except Exception:
        return False


# --- Crypto (exact match to LibrarySyncManager.kt) ---

def _derive_aes_key(pin: str, salt: bytes) -> bytes:
    return hashlib.pbkdf2_hmac(
        "sha256",
        pin.encode("utf-8"),
        salt,
        PBKDF2_ITERATIONS,
        dklen=32,
    )


def encrypt_bytes_qis2(plain_bytes: bytes, pin: str) -> bytes:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    salt = os.urandom(SALT_BYTES)
    iv = os.urandom(IV_BYTES)
    key = _derive_aes_key(pin, salt)
    ciphertext = AESGCM(key).encrypt(iv, plain_bytes, None)
    header = struct.pack(">IB", CRYPTO_MAGIC, CRYPTO_VERSION)
    return header + salt + iv + ciphertext


def decrypt_bytes_qis2(envelope: bytes, pin: str) -> Optional[bytes]:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    min_len = 4 + 1 + SALT_BYTES + IV_BYTES + 16
    if len(envelope) < min_len:
        return None
    try:
        magic, version = struct.unpack(">IB", envelope[:5])
        if magic != CRYPTO_MAGIC or version != CRYPTO_VERSION:
            return None
        salt = envelope[5 : 5 + SALT_BYTES]
        iv = envelope[5 + SALT_BYTES : 5 + SALT_BYTES + IV_BYTES]
        ciphertext = envelope[5 + SALT_BYTES + IV_BYTES :]
        key = _derive_aes_key(pin, salt)
        return AESGCM(key).decrypt(iv, ciphertext, None)
    except Exception:
        return None


# --- Exact Hash & Naming Helpers ---

def make_share_key(host: str, share_name: str) -> str:
    h = host.strip().removeprefix("smb://").removeprefix("\\\\").strip("/\\").lower()
    s = share_name.strip().strip("/\\").lower()
    return f"{h}/{s}"


def make_item_id(share_key: str, relative_path: str) -> str:
    return f"{share_key}::{relative_path}"


def poster_cache_filename(share_key: str, remote_relative_path: str, kind: str = "POSTER") -> str:
    """Exact match to LocalArtworkCache.targetFile(): sha256('$shareKey::$kind::$remoteRelativePath') + '.jpg'."""
    raw = f"{share_key}::{kind}::{remote_relative_path}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest() + ".jpg"


def remote_artwork_filename(local_jpg_name: str, is_encrypted: bool) -> str:
    base = os.path.basename(local_jpg_name)
    if is_encrypted:
        stem = base.rsplit(".", 1)[0] if "." in base else base
        return f"{stem}.dat"
    return base


def is_supported_video(filename: str) -> bool:
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    return ext in VIDEO_EXTS


def is_supported_photo(filename: str) -> bool:
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    return ext in PHOTO_EXTS


def fallback_title_from_filename(filename: str) -> str:
    base = filename.rsplit(".", 1)[0] if "." in filename else filename
    cleaned = re.sub(r"\s+", " ", base.replace(".", " ").replace("_", " ")).strip()
    return cleaned or filename


# --- VR & Spec Parsers ---

def _parse_explicit_vr_tags(text: str) -> Optional[str]:
    if _VR360_SBS_RE.search(text):
        return "VR360_SBS"
    if _VR360_TB_RE.search(text):
        return "VR360_TB"
    if _VR180_TB_RE.search(text):
        return "VR180_TB"
    if _VR180_SBS_RE.search(text):
        return "VR180_SBS"
    if _VR360_MONO_RE.search(text):
        return "VR360_MONO"
    if _GENERIC_SBS_RE.search(text):
        return "VR180_SBS"
    return None


def infer_vr_from_dimensions(width: Optional[int], height: Optional[int]) -> Optional[str]:
    if not width or not height or width < 2800 or height < 1400:
        return None
    ar = width / height
    if 1.94 <= ar <= 2.08:
        return "VR180_SBS"
    if width >= 2880 and height >= 2880 and 0.95 <= ar <= 1.05:
        return "VR180_TB"
    return None


def detect_vr_format(
    filename: str,
    relative_path: str = "",
    nfo_title: Optional[str] = None,
    nfo_genres: Optional[list[str]] = None,
    video_width: Optional[int] = None,
    video_height: Optional[int] = None,
) -> str:
    base = filename.rsplit(".", 1)[0] if "." in filename else filename
    tag = _parse_explicit_vr_tags(base)
    if tag:
        return tag
    dim_vr = infer_vr_from_dimensions(video_width, video_height)
    if dim_vr:
        return dim_vr
    if _GENERIC_VR_FILE_RE.search(base):
        return "VR180_SBS"
    if relative_path:
        parent = relative_path.replace("\\", "/").rsplit("/", 1)[0] if "/" in relative_path else ""
        for seg in [s for s in parent.split("/") if s]:
            seg_tag = _parse_explicit_vr_tags(seg)
            if seg_tag:
                return seg_tag
            if _VR_FOLDER_SEG_RE.search(seg):
                return "VR180_SBS"
    for g in (nfo_genres or []):
        gl = g.strip().lower()
        if gl in ("vr", "vr180") or "vr180" in gl or "virtual reality" in gl or gl.startswith("vr ") or gl.endswith(" vr") or "3d vr" in gl:
            return "VR180_SBS"
    if nfo_title:
        nt = _parse_explicit_vr_tags(nfo_title)
        if nt:
            return nt
        if _GENERIC_VR_FILE_RE.search(nfo_title):
            return "VR180_SBS"
    return "FLAT_2D"


def classify_resolution(width: Optional[int], height: Optional[int]) -> Optional[str]:
    w = width or 0
    h = height or 0
    if w <= 0 and h <= 0:
        return None
    if w >= 7000 or h >= 3800:
        return "8K"
    if w >= 5500 or h >= 2800:
        return "6K"
    if w >= 4800 or h >= 2500:
        return "5K"
    if w >= 3600 or h >= 1950:
        return "4K"
    if w >= 2500 or h >= 1400:
        return "1440p"
    if w >= 1800 or h >= 1000:
        return "1080p"
    if w >= 1200 or h >= 700:
        return "720p"
    return None


def normalize_codec(raw_codec: Optional[str]) -> Optional[str]:
    if not raw_codec:
        return None
    lower = raw_codec.strip().lower()
    if "av1" in lower or "av01" in lower:
        return "AV1"
    if any(k in lower for k in ("hevc", "h265", "h.265", "hvc1", "hev1")):
        return "HEVC"
    if any(k in lower for k in ("h264", "h.264", "avc")):
        return "H.264"
    if "vp9" in lower:
        return "VP9"
    return None


def parse_media_specs(
    filename: str,
    width: Optional[int] = None,
    height: Optional[int] = None,
    codec: Optional[str] = None,
    fps: Optional[float] = None,
) -> tuple[Optional[str], Optional[str], Optional[str]]:
    base = filename.rsplit(".", 1)[0] if "." in filename else filename
    res_label = classify_resolution(width, height)
    if not res_label:
        for pat, label in _RES_PATTERNS:
            if pat.search(base):
                res_label = label
                break
    codec_label = normalize_codec(codec)
    if not codec_label:
        for pat, label in _CODEC_PATTERNS:
            if pat.search(base):
                codec_label = label
                break
    fps_label = None
    if fps and 15 <= round(fps) <= 240:
        fps_label = f"{round(fps)}fps"
    else:
        m = _FPS_RE.search(base)
        if m:
            fps_label = f"{m.group(1)}fps"
    return res_label, codec_label, fps_label


# --- Offline Reverse Geocoder (1:1 match with MediaLocationExtractor.kt) ---

def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    d_lat = math.radians(lat2 - lat1)
    d_lon = math.radians(lon2 - lon1)
    a = (
        math.sin(d_lat / 2) ** 2
        + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(d_lon / 2) ** 2
    )
    return 2.0 * r * math.asin(math.sqrt(max(0.0, min(1.0, a))))


def resolve_offline_location_name(lat: float, lon: float) -> str:
    best_name = None
    best_radius = 0.0
    best_dist = float("inf")
    for name, plat, plon, radius in KNOWN_PLACES:
        d = haversine_km(lat, lon, plat, plon)
        if d < best_dist:
            best_dist = d
            best_name = name
            best_radius = radius
    if best_name is not None and best_dist <= best_radius:
        return best_name
    ns = "N" if lat >= 0 else "S"
    ew = "E" if lon >= 0 else "W"
    return f"{abs(lat):.1f}°{ns}, {abs(lon):.1f}°{ew}"


def parse_iso6709_location(raw: Optional[str]) -> Optional[tuple[float, float]]:
    if not raw:
        return None
    m = _ISO6709_RE.search(raw.strip())
    if not m:
        return None
    try:
        lat = float(m.group(1))
        lon = float(m.group(2))
    except ValueError:
        return None
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return None
    if lat == 0.0 and lon == 0.0:
        return None
    return (lat, lon)


def parse_exif_or_iso_date_ms(raw: Optional[str]) -> int:
    if not raw or not isinstance(raw, str):
        return 0
    s = raw.strip()
    if not s or s.startswith("0000"):
        return 0
    # Strip subseconds / timezone suffix gracefully
    # EXIF format: "2024:08:15 14:23:10" or "2024:08:15 14:23:10+08:00"
    m = re.match(r"^(\d{4})[:\-](\d{2})[:\-](\d{2})[T ](\d{2}):(\d{2}):(\d{2})", s)
    if not m:
        return 0
    try:
        y, mo, d, hh, mm, ss = (int(x) for x in m.groups())
        now_year = datetime.datetime.now().year
        if y < 1995 or y > now_year + 1:
            return 0
        tz_match = re.search(r"([+-]\d{2}):?(\d{2})$", s)
        if s.endswith("Z"):
            dt = datetime.datetime(y, mo, d, hh, mm, ss, tzinfo=datetime.timezone.utc)
        elif tz_match:
            sign = 1 if tz_match.group(1).startswith("+") else -1
            oh = int(tz_match.group(1)[1:])
            om = int(tz_match.group(2))
            tz = datetime.timezone(datetime.timedelta(hours=sign * oh, minutes=sign * om))
            dt = datetime.datetime(y, mo, d, hh, mm, ss, tzinfo=tz)
        else:
            dt = datetime.datetime(y, mo, d, hh, mm, ss)
        ms = int(dt.timestamp() * 1000)
        return ms if ms > 946_684_800_000 else 0
    except Exception:
        return 0


# --- `.nfo` & Companion File Matcher ---

def parse_nfo_file(path: Path) -> Optional[dict[str, Any]]:
    try:
        if path.stat().st_size > 512 * 1024:
            return None
        text = path.read_text(encoding="utf-8", errors="replace").lstrip("\ufeff").strip()
        if not text.startswith("<"):
            return None
        root = ET.fromstring(text)
    except Exception:
        return None

    def first_text(el: ET.Element, tag: str) -> Optional[str]:
        for node in el.iter(tag):
            if node.text and node.text.strip():
                return node.text.strip()
        return None

    title = first_text(root, "title")
    plot = first_text(root, "plot") or first_text(root, "outline")
    year_str = first_text(root, "year") or (first_text(root, "premiered") or "")[:4]
    year = int(year_str) if year_str.isdigit() else None

    rating = None
    r_str = first_text(root, "rating")
    if not r_str:
        ratings_el = root.find(".//ratings")
        if ratings_el is not None:
            r_str = first_text(ratings_el, "value")
    if r_str:
        try:
            rating = float(r_str)
        except ValueError:
            pass

    genres: list[str] = []
    seen_g: set[str] = set()
    for node in root.iter("genre"):
        if node.text and node.text.strip():
            g = node.text.strip()
            if g not in seen_g:
                seen_g.add(g)
                genres.append(g)

    codec = None
    width = None
    height = None
    fps = None
    vid_el = root.find(".//streamdetails/video")
    if vid_el is not None:
        codec = first_text(vid_el, "codec")
        w_s = first_text(vid_el, "width")
        h_s = first_text(vid_el, "height")
        width = int(w_s) if (w_s and w_s.isdigit()) else None
        height = int(h_s) if (h_s and h_s.isdigit()) else None
        fr_s = first_text(vid_el, "framerate")
        if fr_s:
            try:
                if "/" in fr_s:
                    a, b = fr_s.split("/", 1)
                    fps = float(a) / float(b) if float(b) > 0 else None
                else:
                    fps = float(fr_s)
            except Exception:
                pass

    if not any([title, plot, year, codec, width]):
        return None

    return {
        "title": title,
        "plot": plot,
        "year": year,
        "rating": rating,
        "genres": genres,
        "codec": codec,
        "width": width,
        "height": height,
        "fps": fps,
    }


def match_companions_for_directory(
    dir_rel_path: str,
    all_filenames: list[str],
    video_filenames: list[str],
) -> dict[str, dict[str, Optional[str]]]:
    if not video_filenames:
        return {}
    by_lower = {name.lower(): name for name in all_filenames}
    allow_shared = len(video_filenames) <= 2

    def find_img(stems: list[str]) -> Optional[str]:
        for stem in stems:
            for ext in IMAGE_SIDECAR_EXTS:
                found = by_lower.get(f"{stem}.{ext}")
                if found:
                    return found
        return None

    shared_nfo = by_lower.get("movie.nfo") if allow_shared else None
    shared_poster = find_img(["poster", "folder", "cover"])

    def join_rel(name: Optional[str]) -> Optional[str]:
        if not name:
            return None
        return f"{dir_rel_path}/{name}" if dir_rel_path else name

    res: dict[str, dict[str, Optional[str]]] = {}
    for vname in video_filenames:
        base_lower = (vname.rsplit(".", 1)[0] if "." in vname else vname).lower()
        nfo = by_lower.get(f"{base_lower}.nfo") or shared_nfo
        poster = find_img([f"{base_lower}-poster", base_lower, f"{base_lower}-thumb"]) or (
            shared_poster if allow_shared else None
        )
        if nfo or poster:
            res[vname] = {
                "nfo": join_rel(nfo),
                "poster": join_rel(poster),
            }
    return res


# --- macOS SMB Mount Auto-Discovery ---

@dataclass
class MountedSmbShare:
    mount_path: str
    host: str
    raw_host: str
    share_name: str
    share_key: str
    has_standard_backup: bool
    has_private_backup: bool
    existing_standard_thumbs: int = 0
    existing_private_thumbs: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "mountPath": self.mount_path,
            "host": self.host,
            "rawHost": self.raw_host,
            "shareName": self.share_name,
            "shareKey": self.share_key,
            "hasStandardBackup": self.has_standard_backup,
            "hasPrivateBackup": self.has_private_backup,
            "existingStandardThumbs": self.existing_standard_thumbs,
            "existingPrivateThumbs": self.existing_private_thumbs,
        }


def resolve_smb_host_for_quest(raw_host: str, mount_path: Path) -> str:
    """
    Normalizes macOS Bonjour SMB hosts (e.g. `MyNAS._smb._tcp.local`) into the LAN IPv4 address
    (or exact host stored in an existing `_QuestInfuseSync/library_backup.json`) so `shareKey`
    matches QuestInfuseVR 100%.
    """
    # 1. If Quest 3 already wrote a standard backup on this share, trust its exact host!
    for rel in (STANDARD_BACKUP_GZ_REL, STANDARD_BACKUP_REL):
        std_backup = mount_path / rel
        if std_backup.is_file():
            try:
                raw = std_backup.read_bytes()
                if raw[:2] == b"\x1f\x8b":
                    raw = gzip.decompress(raw)
                snap = json.loads(raw.decode("utf-8"))
                for src in (snap.get("folderSources") or []):
                    sk = str(src.get("shareKey") or "")
                    if "/" in sk:
                        return sk.split("/", 1)[0]
                for it in (snap.get("mediaItems") or [])[:5]:
                    sk = str(it.get("shareKey") or "")
                    if "/" in sk:
                        return sk.split("/", 1)[0]
            except Exception:
                pass

    # 2. If macOS mounted via Finder Bonjour (`xxx._smb._tcp.local` or `xxx.local`), resolve IPv4!
    cleaned = raw_host.strip()
    mdns_candidate = cleaned
    if cleaned.lower().endswith("._smb._tcp.local"):
        mdns_candidate = cleaned[: -len("._smb._tcp.local")] + ".local"
    if mdns_candidate.lower().endswith(".local"):
        try:
            ip = socket.gethostbyname(mdns_candidate)
            if ip and "." in ip and not ip.startswith("127."):
                return ip
        except Exception:
            pass
    return cleaned


def discover_smb_mounts() -> list[MountedSmbShare]:
    """
    Auto-discovers available NAS shares:
    - In Synology Docker mode (`DOCKER_NAS_ROOT`, e.g. `/nas`): lists every mounted volume folder
      directly on local disk (ZERO SMB overhead!).
    - On macOS: parses `mount` output for currently mounted `smbfs` shares under `/Volumes/...`.
    """
    mounts: list[MountedSmbShare] = []

    docker_root = os.environ.get("DOCKER_NAS_ROOT", "").strip()
    if docker_root and Path(docker_root).is_dir():
        default_host = os.environ.get("NAS_HOST_IP", "").strip() or "NAS_IP"
        try:
            with os.scandir(docker_root) as it:
                entries = sorted(
                    [e for e in it if e.is_dir(follow_symlinks=True) and not _should_skip_dir(e.name)],
                    key=lambda e: e.name.lower(),
                )
            for entry in entries:
                mount_p = Path(entry.path)
                share_name = entry.name
                host = resolve_smb_host_for_quest(default_host, mount_p)
                std_backup = (mount_p / STANDARD_BACKUP_GZ_REL).is_file() or (mount_p / STANDARD_BACKUP_REL).is_file()
                prv_backup = (mount_p / PRIVATE_BACKUP_REL).is_file()
                mounts.append(
                    MountedSmbShare(
                        mount_path=str(mount_p),
                        host=host,
                        raw_host=default_host,
                        share_name=share_name,
                        share_key=make_share_key(host, share_name),
                        has_standard_backup=std_backup,
                        has_private_backup=prv_backup,
                        existing_standard_thumbs=_fast_count_files(mount_p / STANDARD_THUMBS_REL),
                        existing_private_thumbs=_fast_count_files(mount_p / PRIVATE_THUMBS_REL),
                    )
                )
        except Exception:
            pass
        return mounts

    try:
        out = subprocess.check_output(["mount"], text=True, stderr=subprocess.DEVNULL)
    except Exception:
        return mounts

    # Example line:
    # //user@192.168.1.10/Media on /Volumes/Media (smbfs, nodev, nosuid, mounted by user)
    line_re = re.compile(r"^//(?:[^@/\s]+@)?([^/\s]+)/([^\s]+)\s+on\s+(.+?)\s+\(([^)]+)\)\s*$")
    for line in out.splitlines():
        m = line_re.match(line.strip())
        if not m:
            continue
        raw_host_enc, raw_share_enc, mount_path, opts = m.groups()
        if "smbfs" not in opts.lower():
            continue
        raw_host = urllib.parse.unquote(raw_host_enc)
        share_name = urllib.parse.unquote(raw_share_enc)
        mount_p = Path(mount_path)
        if not mount_p.is_dir():
            continue
        host = resolve_smb_host_for_quest(raw_host, mount_p)
        std_backup = (mount_p / STANDARD_BACKUP_GZ_REL).is_file() or (mount_p / STANDARD_BACKUP_REL).is_file()
        prv_backup = (mount_p / PRIVATE_BACKUP_REL).is_file()
        std_thumbs = _fast_count_files(mount_p / STANDARD_THUMBS_REL)
        prv_thumbs = _fast_count_files(mount_p / PRIVATE_THUMBS_REL)
        mounts.append(
            MountedSmbShare(
                mount_path=mount_path,
                host=host,
                raw_host=raw_host,
                share_name=share_name,
                share_key=make_share_key(host, share_name),
                has_standard_backup=std_backup,
                has_private_backup=prv_backup,
                existing_standard_thumbs=std_thumbs,
                existing_private_thumbs=prv_thumbs,
            )
        )
    return mounts


def _fast_count_files(directory: Path) -> int:
    try:
        if not directory.is_dir():
            return 0
        with os.scandir(directory) as it:
            return sum(1 for entry in it if entry.is_file())
    except Exception:
        return 0


def _should_skip_dir(name: str) -> bool:
    if not name:
        return True
    if name.startswith(SKIP_DIR_PREFIXES):
        return True
    return name.lower() in SKIP_DIR_NAMES


def list_subdirectories(root_mount: str, sub_path: str = "") -> list[dict[str, str]]:
    base = Path(root_mount)
    target = (base / sub_path) if sub_path else base
    results: list[dict[str, str]] = []
    try:
        with os.scandir(target) as it:
            for entry in it:
                name = entry.name
                if _should_skip_dir(name):
                    continue
                if entry.is_dir(follow_symlinks=False):
                    rel = f"{sub_path}/{name}".strip("/") if sub_path else name
                    results.append({"name": name, "subPath": rel})
    except Exception:
        pass
    results.sort(key=lambda d: d["name"].lower())
    return results


# --- Thumbnail & Metadata Generators (sips / exiftool / ffmpeg) ---

def find_synology_prebuilt_thumb(media_path: Path) -> Optional[bytes]:
    """Checks for Synology DSM 7 (Synology Photos) & DSM 6 pre-rendered upright thumbnails in `@eaDir/<filename>/`."""
    ea_dir = media_path.parent / "@eaDir" / media_path.name
    for cand in (
        "SYNOPHOTO_THUMB_M.jpg",
        "SYNOFILE_THUMB_M.jpg",
        "SYNOPHOTO_THUMB_SM.jpg",
        "SYNOFILE_THUMB_S.jpg",
        "SYNOPHOTO_THUMB_B.jpg",
    ):
        p = ea_dir / cand
        try:
            if p.is_file() and 512 <= p.stat().st_size <= 350_000:
                raw = p.read_bytes()
                if raw[:2] == b"\xff\xd8":
                    return raw
        except OSError:
            continue
    return None


def generate_photo_thumb_jpeg(src_path: Path, max_px: int = 360, quality: int = 82) -> Optional[bytes]:
    """
    Generates an upright 360px JPEG thumbnail using the fastest available backend:
    1. In-process Python Pillow (zero subprocess spawn, ~3-5ms per image — used in Docker!)
    2. macOS hardware-accelerated `sips`
    3. `ffmpeg` fallback
    """
    # 1. In-process Pillow (blazing fast for sidecar posters & JPEG/PNG/WebP inside Docker!)
    try:
        from PIL import Image, ImageOps

        with Image.open(src_path) as im:
            im = ImageOps.exif_transpose(im)
            if im.mode not in ("RGB", "L"):
                im = im.convert("RGB")
            elif im.mode == "L":
                im = im.convert("RGB")
            im.thumbnail((max_px, max_px), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=quality, optimize=False)
            out = buf.getvalue()
            if len(out) > 512:
                return out
    except Exception:
        pass

    sips = shutil.which("sips")
    with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tmp:
        tmp_path = tmp.name
    try:
        if sips:
            proc = subprocess.run(
                [
                    sips,
                    "-Z", str(max_px),
                    "-s", "format", "jpeg",
                    "-s", "formatOptions", str(quality),
                    str(src_path),
                    "--out", tmp_path,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=20,
            )
            if proc.returncode == 0 and os.path.exists(tmp_path) and os.path.getsize(tmp_path) > 512:
                return Path(tmp_path).read_bytes()

        ffmpeg = shutil.which("ffmpeg")
        if ffmpeg:
            proc = subprocess.run(
                [
                    ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                    "-i", str(src_path),
                    "-vf", f"scale='min({max_px},iw)':'min({max_px},ih)':force_original_aspect_ratio=decrease",
                    "-q:v", "4",
                    "-frames:v", "1",
                    tmp_path,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=25,
            )
            if proc.returncode == 0 and os.path.exists(tmp_path) and os.path.getsize(tmp_path) > 512:
                return Path(tmp_path).read_bytes()
        return None
    except Exception:
        return None
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def batch_extract_photo_exif(photo_paths: list[Path]) -> dict[str, dict[str, Any]]:
    """
    Runs a single `exiftool` process over a batch of up to ~150 photos to extract GPS coordinates
    and capture dates at hundreds of photos/sec.
    """
    exiftool = shutil.which("exiftool")
    if not exiftool or not photo_paths:
        return {}
    cmd = [
        exiftool,
        "-json",
        "-n",
        "-fast2",
        "-q",
        "-GPSLatitude",
        "-GPSLongitude",
        "-DateTimeOriginal",
        "-CreateDate",
        "-MediaCreateDate",
        "-ModifyDate",
    ] + [str(p) for p in photo_paths]
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=90,
        )
        if not proc.stdout.strip():
            return {}
        rows = json.loads(proc.stdout)
    except Exception:
        return {}

    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        src = row.get("SourceFile")
        if not src:
            continue
        lat = row.get("GPSLatitude")
        lon = row.get("GPSLongitude")
        valid_gps = (
            isinstance(lat, (int, float))
            and isinstance(lon, (int, float))
            and -90.0 <= lat <= 90.0
            and -180.0 <= lon <= 180.0
            and not (lat == 0.0 and lon == 0.0)
        )
        raw_date = (
            row.get("DateTimeOriginal")
            or row.get("CreateDate")
            or row.get("MediaCreateDate")
            or row.get("ModifyDate")
        )
        taken_ms = parse_exif_or_iso_date_ms(str(raw_date) if raw_date else None)
        out[src] = {
            "lat": float(lat) if valid_gps else None,
            "lon": float(lon) if valid_gps else None,
            "locationName": resolve_offline_location_name(float(lat), float(lon)) if valid_gps else None,
            "takenAtMs": taken_ms,
        }
    return out


def probe_video_and_thumb(
    src_path: Path,
    need_thumbnail: bool,
    max_px: int = 360,
) -> dict[str, Any]:
    """Uses `ffprobe` for fast metadata + `ffmpeg` fast-seek for upright 360px keyframe JPEG."""
    info: dict[str, Any] = {
        "durationMs": 0,
        "width": None,
        "height": None,
        "codec": None,
        "fps": None,
        "lat": None,
        "lon": None,
        "locationName": None,
        "takenAtMs": 0,
        "jpegBytes": None,
    }
    ffprobe = shutil.which("ffprobe")
    if ffprobe:
        try:
            proc = subprocess.run(
                [
                    ffprobe,
                    "-v", "error",
                    "-print_format", "json",
                    "-show_format",
                    "-show_streams",
                    "-select_streams", "v:0",
                    str(src_path),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=20,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                data = json.loads(proc.stdout)
                fmt = data.get("format") or {}
                dur_s = fmt.get("duration")
                if dur_s:
                    try:
                        info["durationMs"] = max(0, int(float(dur_s) * 1000))
                    except ValueError:
                        pass
                tags = fmt.get("tags") or {}
                # Case-insensitive tag lookup
                tags_ci = {k.lower(): v for k, v in tags.items() if isinstance(v, str)}
                loc_raw = (
                    tags_ci.get("location")
                    or tags_ci.get("com.apple.quicktime.location.iso6709")
                    or tags_ci.get("location-eng")
                )
                coords = parse_iso6709_location(loc_raw)
                if coords:
                    info["lat"], info["lon"] = coords
                    info["locationName"] = resolve_offline_location_name(coords[0], coords[1])
                date_raw = (
                    tags_ci.get("com.apple.quicktime.creationdate")
                    or tags_ci.get("creation_time")
                )
                info["takenAtMs"] = parse_exif_or_iso_date_ms(date_raw)

                streams = data.get("streams") or []
                if streams:
                    st = streams[0]
                    raw_w = int(st.get("width") or 0)
                    raw_h = int(st.get("height") or 0)
                    rot = 0
                    st_tags = st.get("tags") or {}
                    if "rotate" in st_tags:
                        try:
                            rot = abs(int(st_tags["rotate"]))
                        except ValueError:
                            pass
                    for sd in st.get("side_data_list") or []:
                        if "rotation" in sd:
                            try:
                                rot = abs(int(sd["rotation"]))
                            except ValueError:
                                pass
                    if rot in (90, 270):
                        info["width"], info["height"] = raw_h, raw_w
                    else:
                        info["width"], info["height"] = raw_w, raw_h
                    info["codec"] = st.get("codec_name")
                    rfr = st.get("avg_frame_rate") or st.get("r_frame_rate") or ""
                    if "/" in rfr:
                        a, b = rfr.split("/", 1)
                        try:
                            if float(b) > 0:
                                info["fps"] = float(a) / float(b)
                        except ValueError:
                            pass
        except Exception:
            pass

    if need_thumbnail:
        ffmpeg = shutil.which("ffmpeg")
        if ffmpeg:
            dur_ms = info["durationMs"]
            seek_sec = 0.0
            if dur_ms > 1200:
                seek_sec = max(0.5, min(4.0, (dur_ms / 1000.0) * 0.15))
            info["jpegBytes"] = _extract_video_frame_jpeg(ffmpeg, src_path, seek_sec, max_px)
            if info["jpegBytes"] is None and seek_sec > 0.0:
                info["jpegBytes"] = _extract_video_frame_jpeg(ffmpeg, src_path, 0.0, max_px)

    return info


def _extract_video_frame_jpeg(ffmpeg: str, src_path: Path, seek_sec: float, max_px: int) -> Optional[bytes]:
    with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tmp:
        tmp_path = tmp.name
    try:
        cmd = [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-ss", f"{seek_sec:.2f}",
            "-i", str(src_path),
            "-frames:v", "1",
            "-vf", f"scale='min({max_px},iw)':'min({max_px},ih)':force_original_aspect_ratio=decrease",
            "-q:v", "4",
            tmp_path,
        ]
        proc = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
        if proc.returncode == 0 and os.path.exists(tmp_path) and os.path.getsize(tmp_path) > 512:
            return Path(tmp_path).read_bytes()
        return None
    except Exception:
        return None
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


# --- Job Config & Live Progress State ---

@dataclass
class FolderTarget:
    mount_path: str
    host: str
    share_name: str
    sub_path: str  # "" for root
    content_type: str  # "VIDEO" or "PHOTO"
    label: str = ""

    @property
    def share_key(self) -> str:
        return make_share_key(self.host, self.share_name)

    @property
    def clean_sub_path(self) -> str:
        return self.sub_path.strip().replace("\\", "/").strip("/")

    @property
    def display_label(self) -> str:
        if self.label.strip():
            return self.label.strip()
        if self.clean_sub_path:
            return self.clean_sub_path.rsplit("/", 1)[-1]
        return self.share_name


@dataclass
class IndexJobConfig:
    sync_root_mount: str
    profile: str  # "standard" or "private"
    targets: list[FolderTarget]
    sync_sub_path: str = ""
    pin: Optional[str] = None
    workers: int = 12
    force_rebuild_thumbs: bool = False
    index_only: bool = False  # Main Space Synology Photos mode: skip copying thumbs, Quest reads @eaDir on-demand!
    skip_exif_gps: bool = False  # Personal Space mode: skip GPS/EXIF header scans completely!
    skip_ffprobe_when_poster_exists: bool = True  # MDCx mode: skip ffprobe when .nfo/poster.jpg already exists!
    use_gzip: bool = True  # GZIP-compress backup index (80MB -> ~10MB for 200k items)


@dataclass
class IndexJobProgress:
    state: str = "idle"  # idle | running | completed | cancelled | error
    phase: str = ""
    message: str = "待命中"
    total_files: int = 0
    processed_files: int = 0
    thumbs_generated: int = 0
    thumbs_skipped: int = 0
    gps_found: int = 0
    videos_indexed: int = 0
    photos_indexed: int = 0
    current_file: str = ""
    started_at: float = 0.0
    elapsed_sec: float = 0.0
    items_per_sec: float = 0.0
    eta_sec: float = 0.0
    output_path: str = ""
    error: Optional[str] = None
    logs: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        pct = 0.0
        if self.total_files > 0:
            pct = min(100.0, (self.processed_files / self.total_files) * 100.0)
        elif self.state == "completed":
            pct = 100.0
        return {
            "state": self.state,
            "phase": self.phase,
            "message": self.message,
            "totalFiles": self.total_files,
            "processedFiles": self.processed_files,
            "percent": round(pct, 1),
            "thumbsGenerated": self.thumbs_generated,
            "thumbsSkipped": self.thumbs_skipped,
            "gpsFound": self.gps_found,
            "videosIndexed": self.videos_indexed,
            "photosIndexed": self.photos_indexed,
            "currentFile": self.current_file,
            "elapsedSec": round(self.elapsed_sec, 1),
            "itemsPerSec": round(self.items_per_sec, 1),
            "etaSec": round(self.eta_sec, 1),
            "outputPath": self.output_path,
            "error": self.error,
            "logs": self.logs[-60:],
        }


# --- Core Indexer Runner ---

def resolve_sync_base_dir(sync_root_mount: str, sync_sub_path: str = "") -> Path:
    base = Path(sync_root_mount)
    clean_sub = sync_sub_path.strip().replace("\\", "/").strip("/")
    return (base / clean_sub) if clean_sub else base


def load_existing_backup(
    sync_root_mount: str,
    profile: str,
    pin: Optional[str] = None,
    sync_sub_path: str = "",
) -> Optional[dict[str, Any]]:
    is_private = profile == "private"
    sync_base = resolve_sync_base_dir(sync_root_mount, sync_sub_path)
    candidates = [PRIVATE_BACKUP_REL] if is_private else [STANDARD_BACKUP_GZ_REL, STANDARD_BACKUP_REL]
    backup_path = None
    for rel in candidates:
        p = sync_base / rel
        if p.is_file():
            backup_path = p
            break
    if backup_path is None:
        return None
    raw = backup_path.read_bytes()
    if is_private:
        if not pin or len(pin.strip()) < 4:
            raise ValueError("個人空間備份已加密，請輸入 4 位數存取碼才能讀取並合併。")
        plain = decrypt_bytes_qis2(raw, pin.strip())
        if plain is None:
            raise ValueError("個人空間存取碼不正確或備份檔無法解密。")
        if plain[:2] == b"\x1f\x8b":
            plain = gzip.decompress(plain)
        return json.loads(plain.decode("utf-8"))
    if raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)
    return json.loads(raw.decode("utf-8"))


def save_backup_atomically(
    sync_root_mount: str,
    profile: str,
    payload: dict[str, Any],
    pin: Optional[str] = None,
    sync_sub_path: str = "",
    use_gzip: bool = True,
) -> Path:
    is_private = profile == "private"
    sync_base = resolve_sync_base_dir(sync_root_mount, sync_sub_path)
    plain = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if is_private and pin:
        backup_path = sync_base / PRIVATE_BACKUP_REL
        backup_path.parent.mkdir(parents=True, exist_ok=True)
        inner = gzip.compress(plain, compresslevel=6) if use_gzip else plain
        out_bytes = encrypt_bytes_qis2(inner, pin.strip())
    elif use_gzip or len(plain) >= 1_000_000:
        backup_path = sync_base / STANDARD_BACKUP_GZ_REL
        backup_path.parent.mkdir(parents=True, exist_ok=True)
        out_bytes = gzip.compress(plain, compresslevel=6)
    else:
        backup_path = sync_base / STANDARD_BACKUP_REL
        backup_path.parent.mkdir(parents=True, exist_ok=True)
        out_bytes = plain
    tmp_path = backup_path.with_suffix(backup_path.suffix + ".tmp")
    tmp_path.write_bytes(out_bytes)
    os.replace(tmp_path, backup_path)
    return backup_path


def save_delta_atomically(
    sync_root_mount: str,
    profile: str,
    delta_payload: dict[str, Any],
    pin: Optional[str] = None,
    sync_sub_path: str = "",
) -> Path:
    is_private = profile == "private"
    sync_base = resolve_sync_base_dir(sync_root_mount, sync_sub_path)
    plain = json.dumps(delta_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    compressed = gzip.compress(plain, compresslevel=6)
    if is_private and pin:
        delta_path = sync_base / PRIVATE_DELTA_REL
        delta_path.parent.mkdir(parents=True, exist_ok=True)
        out_bytes = encrypt_bytes_qis2(compressed, pin.strip())
    else:
        delta_path = sync_base / STANDARD_DELTA_GZ_REL
        delta_path.parent.mkdir(parents=True, exist_ok=True)
        out_bytes = compressed
    tmp_path = delta_path.with_suffix(delta_path.suffix + ".tmp")
    tmp_path.write_bytes(out_bytes)
    os.replace(tmp_path, delta_path)
    return delta_path


def save_manifest_atomically(
    sync_root_mount: str,
    profile: str,
    manifest: dict[str, Any],
    sync_sub_path: str = "",
) -> Path:
    is_private = profile == "private"
    sync_base = resolve_sync_base_dir(sync_root_mount, sync_sub_path)
    manifest_path = sync_base / (PRIVATE_MANIFEST_REL if is_private else STANDARD_MANIFEST_REL)
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(manifest, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    tmp_path = manifest_path.with_suffix(".json.tmp")
    tmp_path.write_bytes(raw)
    os.replace(tmp_path, manifest_path)
    return manifest_path


def _item_meaningfully_changed(prev: Optional[dict[str, Any]], curr: dict[str, Any]) -> bool:
    if prev is None:
        return True
    for k in (
        "sizeBytes",
        "lastModifiedMs",
        "displayTitle",
        "year",
        "vrFormatName",
        "resolutionLabel",
        "durationMs",
        "latitude",
        "longitude",
        "locationName",
        "takenAtMs",
        "posterFile",
    ):
        if prev.get(k) != curr.get(k):
            return True
    return False


class MacLibraryIndexer:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._progress = IndexJobProgress()
        self._cancel_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def get_progress(self) -> dict[str, Any]:
        with self._lock:
            if self._progress.state == "running" and self._progress.started_at > 0:
                elapsed = max(0.1, time.time() - self._progress.started_at)
                self._progress.elapsed_sec = elapsed
                if self._progress.processed_files > 0:
                    rate = self._progress.processed_files / elapsed
                    self._progress.items_per_sec = rate
                    remaining = max(0, self._progress.total_files - self._progress.processed_files)
                    self._progress.eta_sec = remaining / rate if rate > 0 else 0.0
            return self._progress.to_dict()

    def is_running(self) -> bool:
        with self._lock:
            return self._progress.state == "running"

    def cancel(self) -> None:
        self._cancel_event.set()
        self._log("收到暫停請求，正在安全儲存目前已完成進度...")

    def start_async(self, config: IndexJobConfig) -> bool:
        with self._lock:
            if self._progress.state == "running":
                return False
            self._cancel_event.clear()
            self._progress = IndexJobProgress(
                state="running",
                phase="initializing",
                message="正在初始化並讀取既有資料庫...",
                started_at=time.time(),
            )
        self._thread = threading.Thread(target=self._run_safe, args=(config,), daemon=True)
        self._thread.start()
        return True

    def run_blocking(self, config: IndexJobConfig, on_log: Optional[Callable[[str], None]] = None) -> dict[str, Any]:
        self._cancel_event.clear()
        with self._lock:
            self._progress = IndexJobProgress(
                state="running",
                phase="initializing",
                message="正在初始化並讀取既有資料庫...",
                started_at=time.time(),
            )
        self._run_safe(config, on_log=on_log)
        return self.get_progress()

    def _log(self, msg: str, on_log: Optional[Callable[[str], None]] = None) -> None:
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        line = f"[{ts}] {msg}"
        with self._lock:
            self._progress.logs.append(line)
            if len(self._progress.logs) > 200:
                self._progress.logs = self._progress.logs[-120:]
        if on_log:
            on_log(line)

    def _update(self, **kwargs: Any) -> None:
        with self._lock:
            for k, v in kwargs.items():
                setattr(self._progress, k, v)

    def _run_safe(self, config: IndexJobConfig, on_log: Optional[Callable[[str], None]] = None) -> None:
        try:
            self._execute(config, on_log=on_log)
        except Exception as exc:
            self._log(f"發生錯誤：{exc}", on_log)
            self._update(
                state="error",
                phase="error",
                message=f"建庫失敗：{exc}",
                error=str(exc),
                elapsed_sec=max(0.1, time.time() - self._progress.started_at),
            )

    def _execute(self, config: IndexJobConfig, on_log: Optional[Callable[[str], None]] = None) -> None:
        is_private = config.profile == "private"
        if is_private:
            if not config.pin or len(config.pin.strip()) < 4:
                raise ValueError("個人空間必須輸入 4 位數存取碼以啟用 AES-256-GCM 加密。")
            if not _has_cryptography():
                raise RuntimeError("Python 缺少 cryptography 套件，無法執行 AES-256 加密。")
        if not config.targets:
            raise ValueError("請至少選擇一個影片庫或相片庫資料夾。")
        sync_root = Path(config.sync_root_mount)
        if not sync_root.is_dir():
            raise ValueError(f"找不到目標 NAS 掛載路徑：{config.sync_root_mount}")

        sync_base = resolve_sync_base_dir(config.sync_root_mount, config.sync_sub_path)
        thumbs_dir = sync_base / (PRIVATE_THUMBS_REL if is_private else STANDARD_THUMBS_REL)
        thumbs_dir.mkdir(parents=True, exist_ok=True)

        # 1. Load existing backup to preserve watch progress, custom cards, and other folders
        existing_items: dict[str, dict[str, Any]] = {}
        existing_cards: list[dict[str, Any]] = []
        existing_folders: list[dict[str, Any]] = []
        existing_exported_at_ms = 0
        existing_snap = load_existing_backup(config.sync_root_mount, config.profile, config.pin, config.sync_sub_path)
        if existing_snap:
            existing_exported_at_ms = int(existing_snap.get("exportedAtMs") or 0)
            for it in existing_snap.get("mediaItems") or []:
                if it.get("id"):
                    existing_items[it["id"]] = it
            existing_cards = existing_snap.get("customCards") or []
            existing_folders = existing_snap.get("folderSources") or []
            self._log(
                f"已載入既有備份：{len(existing_items)} 筆項目、{len(existing_cards)} 張自訂分類卡片（將完整保留觀看進度）。",
                on_log,
            )

        existing_remote_thumbs: set[str] = set()
        if not config.force_rebuild_thumbs:
            try:
                with os.scandir(thumbs_dir) as it:
                    for entry in it:
                        if entry.is_file() and entry.stat().st_size > 0:
                            existing_remote_thumbs.add(entry.name.lower())
            except Exception:
                pass
            self._log(f"NAS 已有 {len(existing_remote_thumbs)} 張現成縮圖（將自動略過重複運算）。", on_log)

        # 2. Fast 8-thread parallel recursive walk (deduplicating folders selected for both VIDEO & PHOTO!)
        self._update(phase="scanning", message="正在以 8 執行緒高速掃描 NAS 資料夾結構...")
        discovered: list[dict[str, Any]] = []
        video_count = 0
        photo_count = 0
        folders_scanned = 0

        # Group targets by (mount_path, clean_sub_path) so a folder added as both VIDEO & PHOTO is walked ONLY ONCE!
        grouped_roots: dict[tuple[str, str], dict[str, Any]] = {}
        for target in config.targets:
            gkey = (target.mount_path, target.clean_sub_path.lower())
            if gkey not in grouped_roots:
                grouped_roots[gkey] = {
                    "target": target,
                    "want_video": False,
                    "want_photo": False,
                }
            if target.content_type.upper() == "PHOTO":
                grouped_roots[gkey]["want_photo"] = True
            else:
                grouped_roots[gkey]["want_video"] = True

        def scan_single_dir(
            cur_dir: Path,
            rel_dir: str,
            depth: int,
            target: FolderTarget,
            want_video: bool,
            want_photo: bool,
        ) -> tuple[list[tuple[Path, str, int]], list[dict[str, Any]], int, int]:
            if depth > MAX_SCAN_DEPTH or self._cancel_event.is_set():
                return ([], [], 0, 0)
            try:
                entries = list(os.scandir(cur_dir))
            except Exception:
                return ([], [], 0, 0)

            all_files: list[str] = []
            video_files: list[str] = []
            sub_dirs: list[tuple[Path, str, int]] = []
            media_entries: list[tuple[os.DirEntry[str], bool]] = []

            for e in entries:
                name = e.name
                if name.startswith(".") or name.startswith("$"):
                    continue
                try:
                    if e.is_dir(follow_symlinks=False):
                        if not _should_skip_dir(name):
                            child_rel = f"{rel_dir}/{name}" if rel_dir else name
                            sub_dirs.append((Path(e.path), child_rel, depth + 1))
                    elif e.is_file(follow_symlinks=False):
                        all_files.append(name)
                        if is_supported_video(name):
                            video_files.append(name)
                            if want_video:
                                media_entries.append((e, False))
                        elif is_supported_photo(name):
                            if want_photo:
                                media_entries.append((e, True))
                except OSError:
                    continue

            companions = match_companions_for_directory(rel_dir, all_files, video_files) if video_files else {}
            sidecar_paths = set()
            for c in companions.values():
                if c.get("poster"):
                    sidecar_paths.add(c["poster"].lower())
            has_videos = bool(video_files)

            found_items: list[dict[str, Any]] = []
            v_cnt = 0
            p_cnt = 0
            for e, is_photo in media_entries:
                rel_path = f"{rel_dir}/{e.name}" if rel_dir else e.name
                if is_photo:
                    base_low = (e.name.rsplit(".", 1)[0] if "." in e.name else e.name).lower()
                    is_generic_art = has_videos and (
                        base_low in GENERIC_SIDECAR_BASES
                        or base_low.endswith(("-poster", "-fanart", "-thumb"))
                    )
                    if rel_path.lower() in sidecar_paths or is_generic_art:
                        continue
                    p_cnt += 1
                else:
                    v_cnt += 1

                try:
                    st = e.stat(follow_symlinks=False)
                    size_bytes = st.st_size
                    mtime_ms = int(st.st_mtime * 1000)
                except OSError:
                    size_bytes = 0
                    mtime_ms = 0

                found_items.append({
                    "target": target,
                    "absPath": Path(e.path),
                    "shareKey": target.share_key,
                    "folderPath": rel_dir,
                    "relativePath": rel_path,
                    "filename": e.name,
                    "isPhoto": is_photo,
                    "sizeBytes": size_bytes,
                    "lastModifiedMs": mtime_ms,
                    "companions": companions.get(e.name) if not is_photo else None,
                })

            return (sub_dirs, found_items, v_cnt, p_cnt)

        scan_workers = min(8, max(4, config.workers))
        last_scan_ui_ts = 0.0
        for g in grouped_roots.values():
            if self._cancel_event.is_set():
                break
            target: FolderTarget = g["target"]
            want_video: bool = g["want_video"]
            want_photo: bool = g["want_photo"]
            root_p = Path(target.mount_path)
            start_dir = (root_p / target.clean_sub_path) if target.clean_sub_path else root_p
            if not start_dir.is_dir():
                self._log(f"略過不存在的資料夾：{start_dir}", on_log)
                continue
            kinds_label = "影片＋相片" if (want_video and want_photo) else ("相片庫" if want_photo else "影片庫")
            self._log(f"開始 8 執行緒掃描（{kinds_label}）：{target.share_key}/{target.clean_sub_path}", on_log)

            pending_dirs: list[tuple[Path, str, int]] = [(start_dir, target.clean_sub_path, 0)]
            in_flight: dict[concurrent.futures.Future[Any], str] = {}
            with concurrent.futures.ThreadPoolExecutor(max_workers=scan_workers) as scan_pool:
                while (pending_dirs or in_flight) and not self._cancel_event.is_set():
                    while pending_dirs and len(in_flight) < scan_workers * 2:
                        d_path, d_rel, d_depth = pending_dirs.pop()
                        fut = scan_pool.submit(
                            scan_single_dir, d_path, d_rel, d_depth, target, want_video, want_photo
                        )
                        in_flight[fut] = d_rel or "/"

                    done_futs, _ = concurrent.futures.wait(
                        in_flight.keys(),
                        timeout=0.3,
                        return_when=concurrent.futures.FIRST_COMPLETED,
                    )
                    for fut in done_futs:
                        rel_done = in_flight.pop(fut, "/")
                        try:
                            sub_dirs, found_items, v_cnt, p_cnt = fut.result()
                            pending_dirs.extend(sub_dirs)
                            if found_items:
                                discovered.extend(found_items)
                            video_count += v_cnt
                            photo_count += p_cnt
                            folders_scanned += 1
                        except Exception:
                            folders_scanned += 1

                        now_ts = time.time()
                        if (now_ts - last_scan_ui_ts) >= 0.25:
                            last_scan_ui_ts = now_ts
                            self._update(
                                total_files=video_count + photo_count,
                                videos_indexed=video_count,
                                photos_indexed=photo_count,
                                current_file=f"📂 {rel_done}",
                                message=(
                                    f"掃描資料夾中：已掃 {folders_scanned} 個資料夾（待掃 {len(pending_dirs) + len(in_flight)}）"
                                    f"· 已發現 {video_count} 部影片、{photo_count} 張相片"
                                ),
                            )
                        if folders_scanned % 80 == 0:
                            self._log(
                                f"掃描進度：{folders_scanned} 資料夾 · 已發現 {video_count} 影片 / {photo_count} 相片（目前：{rel_done}）",
                                on_log,
                            )

        total = len(discovered)
        self._update(
            total_files=total,
            videos_indexed=video_count,
            photos_indexed=photo_count,
            phase="processing",
            message=f"掃描完成（共 {folders_scanned} 資料夾）：發現 {video_count} 部影片、{photo_count} 張相片，啟動 {config.workers} 核心高速處理...",
        )
        self._log(
            f"掃描完成（{folders_scanned} 資料夾）：共 {total} 筆（{video_count} 影片、{photo_count} 相片），開始多核心運算。",
            on_log,
        )

        # 3. Unified Single-Pass Multi-Core Engine (Zero-Subprocess Pure-Python 64KB EXIF + Pillow + GZIP!)
        mode_desc = []
        if config.index_only:
            mode_desc.append("極速僅建索引(由頭盔直讀@eaDir)")
        if config.skip_exif_gps:
            mode_desc.append("略過EXIF/GPS")
        if config.skip_ffprobe_when_poster_exists:
            mode_desc.append("已有海報免ffprobe")
        if config.use_gzip:
            mode_desc.append("GZIP壓縮")
        mode_str = " · ".join(mode_desc) or "完整模式"

        self._update(
            phase="thumbnails",
            gps_found=0,
            message=f"正在以 {config.workers} 執行緒高速處理（{mode_str}）...",
        )
        self._log(f"啟動極速引擎（{config.workers} 執行緒 · {mode_str}）...", on_log)
        updated_items: dict[str, dict[str, Any]] = dict(existing_items)
        changed_item_ids: set[str] = set()
        discovered_ids: set[str] = set()
        items_lock = threading.Lock()
        workers = max(1, min(config.workers, 32))

        def process_one(d: dict[str, Any]) -> None:
            if self._cancel_event.is_set():
                return
            share_key = d["shareKey"]
            rel_path = d["relativePath"]
            filename = d["filename"]
            item_id_pre = f"{share_key}::{rel_path}"
            with items_lock:
                discovered_ids.add(item_id_pre)
            is_photo = d["isPhoto"]
            abs_path: Path = d["absPath"]
            item_id = make_item_id(share_key, rel_path)
            prev = existing_items.get(item_id)

            companions = d.get("companions") or {}
            sidecar_poster_rel = companions.get("poster")
            nfo_rel = companions.get("nfo")

            if is_photo:
                thumb_cache_key = rel_path
            elif sidecar_poster_rel:
                thumb_cache_key = sidecar_poster_rel
            else:
                thumb_cache_key = f"videothumb::{rel_path}"

            local_jpg_name = poster_cache_filename(share_key, thumb_cache_key, kind="POSTER")
            remote_thumb_name = remote_artwork_filename(local_jpg_name, is_private)
            thumb_already_exists = (not config.force_rebuild_thumbs) and (remote_thumb_name.lower() in existing_remote_thumbs)

            unchanged_file = (
                prev is not None
                and prev.get("sizeBytes") == d["sizeBytes"]
                and prev.get("lastModifiedMs") == d["lastModifiedMs"]
            )

            need_location_check = (not config.skip_exif_gps) and (
                prev is None or (prev.get("latitude") is None and (prev.get("takenAtMs") or 0) == 0)
            )

            # Fast skip if unchanged & already has required metadata & thumbnail (or index_only)!
            if (
                unchanged_file
                and prev is not None
                and not need_location_check
                and (config.index_only or thumb_already_exists)
            ):
                merged = dict(prev)
                if not config.index_only and thumb_already_exists:
                    merged["posterFile"] = local_jpg_name
                with items_lock:
                    updated_items[item_id] = merged
                with self._lock:
                    self._progress.processed_files += 1
                    if not config.index_only and thumb_already_exists:
                        self._progress.thumbs_skipped += 1
                    if merged.get("latitude") is not None:
                        self._progress.gps_found += 1
                    self._progress.current_file = filename
                return

            nfo = None
            if nfo_rel:
                nfo_abs = Path(d["target"].mount_path) / nfo_rel
                if nfo_abs.is_file():
                    nfo = parse_nfo_file(nfo_abs)

            display_title = (nfo.get("title") if nfo else None) or (prev.get("displayTitle") if prev else None) or fallback_title_from_filename(filename)
            plot = (nfo.get("plot") if nfo else None) or (prev.get("plot") if prev else None)
            year = (nfo.get("year") if nfo else None) or (prev.get("year") if prev else None)
            rating = (nfo.get("rating") if nfo else None) or (prev.get("rating") if prev else None)
            genres_list = (nfo.get("genres") if nfo else None) or []
            genres_csv = ", ".join(genres_list) if genres_list else (prev.get("genresCsv") if prev else None)

            lat = prev.get("latitude") if prev else None
            lon = prev.get("longitude") if prev else None
            loc_name = prev.get("locationName") if prev else None
            taken_ms = int(prev.get("takenAtMs") or 0) if prev else 0
            duration_ms = int(prev.get("durationMs") or 0) if prev else 0
            vid_w = nfo.get("width") if nfo else None
            vid_h = nfo.get("height") if nfo else None
            vid_codec = nfo.get("codec") if nfo else None
            vid_fps = nfo.get("fps") if nfo else None

            # Pure-Python 64KB binary EXIF / MP4 header read (ZERO subprocesses!)
            if need_location_check:
                f_lat, f_lon, f_taken = extract_fast_media_location(abs_path, is_photo=is_photo)
                if f_lat is not None and f_lon is not None:
                    lat = f_lat
                    lon = f_lon
                    loc_name = resolve_offline_location_name(f_lat, f_lon)
                if f_taken > 0:
                    taken_ms = f_taken
                elif lat is None and taken_ms == 0:
                    taken_ms = LOCATION_CHECKED_NO_DATE

            thumb_written = False
            thumb_skipped = False
            poster_file_out: Optional[str] = None if config.index_only else (local_jpg_name if thumb_already_exists else None)

            if not config.index_only:
                if is_photo:
                    if thumb_already_exists:
                        thumb_skipped = True
                    else:
                        jpeg_bytes = find_synology_prebuilt_thumb(abs_path) or generate_photo_thumb_jpeg(abs_path, max_px=360, quality=82)
                        if jpeg_bytes:
                            out_bytes = encrypt_bytes_qis2(jpeg_bytes, config.pin.strip()) if (is_private and config.pin) else jpeg_bytes
                            dst = thumbs_dir / remote_thumb_name
                            tmp = thumbs_dir / f".{remote_thumb_name}.tmp"
                            tmp.write_bytes(out_bytes)
                            os.replace(tmp, dst)
                            thumb_written = True
                            poster_file_out = local_jpg_name
                else:
                    if thumb_already_exists:
                        thumb_skipped = True
                    elif sidecar_poster_rel:
                        # MDCx / Kodi fast path: sidecar poster.jpg exists -> ZERO ffprobe / ffmpeg!
                        sidecar_abs = Path(d["target"].mount_path) / sidecar_poster_rel
                        if sidecar_abs.is_file():
                            jpeg_bytes = generate_photo_thumb_jpeg(sidecar_abs, max_px=360, quality=82)
                            if jpeg_bytes:
                                out_bytes = encrypt_bytes_qis2(jpeg_bytes, config.pin.strip()) if (is_private and config.pin) else jpeg_bytes
                                dst = thumbs_dir / remote_thumb_name
                                tmp = thumbs_dir / f".{remote_thumb_name}.tmp"
                                tmp.write_bytes(out_bytes)
                                os.replace(tmp, dst)
                                thumb_written = True
                                poster_file_out = local_jpg_name
                    else:
                        # Try Synology prebuilt video thumbnail first (zero ffmpeg decode!)
                        syno_vid_thumb = find_synology_prebuilt_thumb(abs_path)
                        if syno_vid_thumb:
                            out_bytes = encrypt_bytes_qis2(syno_vid_thumb, config.pin.strip()) if (is_private and config.pin) else syno_vid_thumb
                            dst = thumbs_dir / remote_thumb_name
                            tmp = thumbs_dir / f".{remote_thumb_name}.tmp"
                            tmp.write_bytes(out_bytes)
                            os.replace(tmp, dst)
                            thumb_written = True
                            poster_file_out = local_jpg_name

                    # Only run ffprobe/ffmpeg if we STILL need a video keyframe (or user explicitly requested probing)
                    need_video_frame = (not thumb_already_exists) and (not thumb_written) and (sidecar_poster_rel is None)
                    need_probe = need_video_frame or (
                        not config.skip_ffprobe_when_poster_exists and duration_ms == 0
                    )
                    if need_probe:
                        vinfo = probe_video_and_thumb(abs_path, need_thumbnail=need_video_frame, max_px=360)
                        if vinfo["durationMs"] > 0:
                            duration_ms = vinfo["durationMs"]
                        if vinfo["width"]:
                            vid_w = vinfo["width"]
                        if vinfo["height"]:
                            vid_h = vinfo["height"]
                        if vinfo["codec"]:
                            vid_codec = vinfo["codec"]
                        if vinfo["fps"]:
                            vid_fps = vinfo["fps"]
                        if vinfo["lat"] is not None and lat is None:
                            lat = vinfo["lat"]
                            lon = vinfo["lon"]
                            loc_name = vinfo["locationName"]
                        if vinfo["takenAtMs"] > 0 and taken_ms <= 0:
                            taken_ms = vinfo["takenAtMs"]
                        if need_video_frame and vinfo["jpegBytes"]:
                            out_bytes = encrypt_bytes_qis2(vinfo["jpegBytes"], config.pin.strip()) if (is_private and config.pin) else vinfo["jpegBytes"]
                            dst = thumbs_dir / remote_thumb_name
                            tmp = thumbs_dir / f".{remote_thumb_name}.tmp"
                            tmp.write_bytes(out_bytes)
                            os.replace(tmp, dst)
                            thumb_written = True
                            poster_file_out = local_jpg_name

            res_label, codec_label, fps_label = parse_media_specs(
                filename=filename,
                width=vid_w,
                height=vid_h,
                codec=vid_codec,
                fps=vid_fps,
            )
            vr_format = detect_vr_format(
                filename=filename,
                relative_path=rel_path,
                nfo_title=nfo.get("title") if nfo else None,
                nfo_genres=genres_list,
                video_width=vid_w,
                video_height=vid_h,
            )
            if prev and prev.get("vrFormatName") and prev.get("vrFormatName") != "FLAT_2D":
                vr_format = prev["vrFormatName"]

            item_obj = {
                "id": item_id,
                "shareKey": share_key,
                "folderPath": d["folderPath"],
                "relativePath": rel_path,
                "filename": filename,
                "displayTitle": display_title,
                "plot": plot,
                "year": year,
                "rating": rating,
                "genresCsv": genres_csv,
                "vrFormatName": "FLAT_2D" if is_photo else vr_format,
                "resolutionLabel": res_label or (prev.get("resolutionLabel") if prev else None),
                "codecLabel": codec_label or (prev.get("codecLabel") if prev else None),
                "fpsLabel": fps_label or (prev.get("fpsLabel") if prev else None),
                "sizeBytes": d["sizeBytes"],
                "lastModifiedMs": d["lastModifiedMs"],
                "lastPositionMs": int(prev.get("lastPositionMs") or 0) if prev else 0,
                "durationMs": duration_ms,
                "lastPlayedAtMs": int(prev.get("lastPlayedAtMs") or 0) if prev else 0,
                "latitude": lat,
                "longitude": lon,
                "locationName": loc_name,
                "takenAtMs": taken_ms,
                "posterFile": poster_file_out,
            }

            with items_lock:
                updated_items[item_id] = item_obj
                if _item_meaningfully_changed(prev, item_obj):
                    changed_item_ids.add(item_id)
            with self._lock:
                self._progress.processed_files += 1
                if thumb_written:
                    self._progress.thumbs_generated += 1
                elif thumb_skipped:
                    self._progress.thumbs_skipped += 1
                if lat is not None:
                    self._progress.gps_found += 1
                self._progress.current_file = filename

        # Build merged folderSources early so periodic checkpoints write complete snapshots
        # Include contentType in key so a folder used for BOTH Video + Photo keeps both entries!
        folder_map: dict[tuple[str, str, str], dict[str, Any]] = {}
        for f in existing_folders:
            key = (
                str(f.get("shareKey", "")).lower(),
                str(f.get("rootSubPath", "")).strip("/").lower(),
                str(f.get("contentType", "VIDEO")).upper(),
            )
            folder_map[key] = f
        for t in config.targets:
            key = (t.share_key.lower(), t.clean_sub_path.lower(), t.content_type.upper())
            folder_map[key] = {
                "shareKey": t.share_key,
                "rootSubPath": t.clean_sub_path,
                "label": t.display_label,
                "contentType": t.content_type.upper(),
                "includeInLibrary": True,
            }

        def save_checkpoint_snapshot(exported_at_ms: Optional[int] = None) -> Path:
            with items_lock:
                snapshot_items = list(updated_items.values())
            payload = {
                "schemaVersion": SCHEMA_VERSION,
                "device": "Synology Docker Indexer" if os.environ.get("DOCKER_NAS_ROOT") else "Mac High-Speed Indexer",
                "exportedAtMs": exported_at_ms if exported_at_ms is not None else int(time.time() * 1000),
                "folderSources": list(folder_map.values()),
                "customCards": existing_cards,
                "mediaItems": snapshot_items,
            }
            return save_backup_atomically(
                sync_root_mount=config.sync_root_mount,
                profile=config.profile,
                payload=payload,
                pin=config.pin,
                sync_sub_path=config.sync_sub_path,
                use_gzip=config.use_gzip,
            )

        # Bounded window execution so 200,000+ items keep constant low RAM!
        completed_in_phase4 = 0
        last_checkpoint_change_count = 0
        checkpoint_step = 2000 if total >= 5000 else 250
        min_changes_for_checkpoint = 500 if total >= 5000 else 100
        chunk_size = max(200, workers * 40)
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            for start_idx in range(0, total, chunk_size):
                if self._cancel_event.is_set():
                    break
                batch = discovered[start_idx : start_idx + chunk_size]
                futures = [pool.submit(process_one, d) for d in batch]
                for fut in concurrent.futures.as_completed(futures):
                    if self._cancel_event.is_set():
                        break
                    try:
                        fut.result()
                    except Exception as exc:
                        self._log(f"單筆處理警告：{exc}", on_log)
                    completed_in_phase4 += 1
                    new_changes = len(changed_item_ids) - last_checkpoint_change_count
                    if completed_in_phase4 % checkpoint_step == 0 and new_changes >= min_changes_for_checkpoint:
                        try:
                            save_checkpoint_snapshot()
                            last_checkpoint_change_count = len(changed_item_ids)
                            self._log(f"已自動保存斷點（完成 {completed_in_phase4} / {total} 筆）。", on_log)
                        except Exception:
                            pass

        was_cancelled = self._cancel_event.is_set()

        # Prune deleted items inside scanned scopes when scan finished completely
        deleted_ids: list[str] = []
        if not was_cancelled and existing_items:
            scanned_scopes: list[tuple[str, str, bool, bool]] = [
                (
                    g["target"].share_key.lower(),
                    g["target"].clean_sub_path.lower(),
                    bool(g["want_video"]),
                    bool(g["want_photo"]),
                )
                for g in grouped_roots.values()
            ]
            for old_id, old_item in list(existing_items.items()):
                if old_id in discovered_ids:
                    continue
                old_sk = str(old_item.get("shareKey") or "").lower()
                old_rp = str(old_item.get("relativePath") or "").strip("/").lower()
                old_fn = str(old_item.get("filename") or "")
                old_ext = old_fn.rsplit(".", 1)[-1].lower() if "." in old_fn else ""
                old_is_photo = old_ext in PHOTO_EXTS
                for sc_sk, sc_sub, w_vid, w_pho in scanned_scopes:
                    if old_sk != sc_sk:
                        continue
                    if (old_is_photo and not w_pho) or (not old_is_photo and not w_vid):
                        continue
                    in_scope = (not sc_sub) or (old_rp == sc_sub) or old_rp.startswith(sc_sub + "/")
                    if in_scope:
                        deleted_ids.append(old_id)
                        updated_items.pop(old_id, None)
                        break

        # 5. Smart skip-write when nothing changed, otherwise write full backup + delta + manifest!
        elapsed = max(0.1, time.time() - self._progress.started_at)
        p = self._progress
        no_changes = (
            not was_cancelled
            and existing_snap is not None
            and len(changed_item_ids) == 0
            and len(deleted_ids) == 0
            and p.thumbs_generated == 0
        )

        if no_changes:
            # Ensure manifest exists without bumping versionMs so Quest 3 stays 0ms idle!
            existing_ver = existing_exported_at_ms or int(time.time() * 1000)
            sync_base = resolve_sync_base_dir(config.sync_root_mount, config.sync_sub_path)
            existing_backup_file = (
                PRIVATE_BACKUP_REL
                if is_private
                else (STANDARD_BACKUP_GZ_REL if (sync_base / STANDARD_BACKUP_GZ_REL).is_file() else STANDARD_BACKUP_REL)
            )
            existing_backup_path = sync_base / existing_backup_file
            manifest_path = sync_base / (PRIVATE_MANIFEST_REL if is_private else STANDARD_MANIFEST_REL)
            if not manifest_path.is_file() and existing_backup_path.is_file():
                save_manifest_atomically(
                    sync_root_mount=config.sync_root_mount,
                    profile=config.profile,
                    sync_sub_path=config.sync_sub_path,
                    manifest={
                        "schemaVersion": SCHEMA_VERSION,
                        "versionMs": existing_ver,
                        "itemCount": len(updated_items),
                        "backupFile": existing_backup_path.name,
                        "backupSizeBytes": existing_backup_path.stat().st_size,
                        "deltaFile": None,
                        "deltaBaseVersionMs": 0,
                        "deltaUpsertCount": 0,
                        "deltaDeleteCount": 0,
                    },
                )
            out_path = existing_backup_path
            summary_msg = (
                f"增量檢查完成：共 {len(updated_items)} 筆資料皆無異動，保留原索引檔（未觸發頭盔重載），耗時 {elapsed:.1f} 秒。"
            )
        else:
            self._update(phase="saving", message="正在壓縮並寫入 QuestInfuseVR 資料庫索引檔與差異清單至 NAS...")
            version_ms = int(time.time() * 1000)
            out_path = save_checkpoint_snapshot(exported_at_ms=version_ms)
            delta_file_name: Optional[str] = None
            delta_base_ver = 0
            delta_upsert_cnt = 0
            delta_delete_cnt = 0
            if (
                not was_cancelled
                and existing_exported_at_ms > 0
                and 0 < (len(changed_item_ids) + len(deleted_ids)) <= MAX_DELTA_ITEMS
            ):
                upsert_list = [updated_items[cid] for cid in changed_item_ids if cid in updated_items]
                delta_payload = {
                    "schemaVersion": SCHEMA_VERSION,
                    "baseVersionMs": existing_exported_at_ms,
                    "targetVersionMs": version_ms,
                    "folderSources": list(folder_map.values()),
                    "customCards": existing_cards,
                    "upsertItems": upsert_list,
                    "deletedIds": deleted_ids,
                }
                delta_path = save_delta_atomically(
                    sync_root_mount=config.sync_root_mount,
                    profile=config.profile,
                    delta_payload=delta_payload,
                    pin=config.pin,
                    sync_sub_path=config.sync_sub_path,
                )
                delta_file_name = delta_path.name
                delta_base_ver = existing_exported_at_ms
                delta_upsert_cnt = len(upsert_list)
                delta_delete_cnt = len(deleted_ids)

            if not was_cancelled:
                save_manifest_atomically(
                    sync_root_mount=config.sync_root_mount,
                    profile=config.profile,
                    sync_sub_path=config.sync_sub_path,
                    manifest={
                        "schemaVersion": SCHEMA_VERSION,
                        "versionMs": version_ms,
                        "itemCount": len(updated_items),
                        "backupFile": out_path.name,
                        "backupSizeBytes": out_path.stat().st_size if out_path.is_file() else 0,
                        "deltaFile": delta_file_name,
                        "deltaBaseVersionMs": delta_base_ver,
                        "deltaUpsertCount": delta_upsert_cnt,
                        "deltaDeleteCount": delta_delete_cnt,
                    },
                )
            delta_note = (
                f"（已產生高速差分檔：+{delta_upsert_cnt} / -{delta_delete_cnt}）"
                if delta_file_name
                else ""
            )
            summary_msg = (
                f"已暫停並保存進度：已處理 {p.processed_files}/{p.total_files} 筆（新縮圖 {p.thumbs_generated}、略過 {p.thumbs_skipped}）"
                if was_cancelled
                else f"建庫完成！共 {len(updated_items)} 筆（異動 +{len(changed_item_ids)} / -{len(deleted_ids)}）、新縮圖 {p.thumbs_generated}、定位 {p.gps_found} 筆{delta_note}，耗時 {elapsed:.1f} 秒。"
            )

        final_state = "cancelled" if was_cancelled else "completed"
        self._log(summary_msg, on_log)
        self._log(f"索引位置：{out_path}", on_log)
        self._update(
            state=final_state,
            phase=final_state,
            message=summary_msg,
            elapsed_sec=elapsed,
            items_per_sec=(p.processed_files / elapsed) if elapsed > 0 else 0.0,
            eta_sec=0.0,
            output_path=str(out_path),
        )
