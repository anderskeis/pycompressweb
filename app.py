"""
Keis ImageCompress - Batch Image Compression Web Application
Compresses JPG and PNG images to a target KB size with optimal quality/resolution balance.
"""

import os
import io
import re
import json
import uuid
import logging
import zipfile
import shutil
import tempfile
import threading
import time
import contextlib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from flask import Flask, render_template, request, jsonify, send_file
from werkzeug.utils import secure_filename
from PIL import Image, ImageCms, ImageOps

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None

# Configure logging
LOG_LEVEL = os.environ.get('LOG_LEVEL', 'INFO').upper()
logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format='%(asctime)s - %(levelname)s - %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S'
)
logger = logging.getLogger(__name__)

app = Flask(__name__)

# Security: UUID validation pattern to prevent path traversal
UUID_PATTERN = re.compile(r'^[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$')


def is_valid_session_id(session_id):
    """Validate session_id is a proper UUID to prevent path traversal attacks."""
    return bool(session_id and UUID_PATTERN.match(session_id))


def _parse_positive_int_env(name, default):
    """Read a positive integer environment variable, falling back to default."""
    raw = os.environ.get(name)
    if raw is None or raw.strip() == '':
        return default
    try:
        value = int(raw)
        if value > 0:
            return value
    except ValueError:
        pass
    logger.warning(f'Invalid {name}={raw!r}; using default {default}')
    return default


def _format_bytes_limit(num_bytes):
    """Format a byte limit cleanly (e.g. 5 GB, 500 MB, 100 KB)."""
    gb = 1024 ** 3
    mb = 1024 ** 2
    kb = 1024
    if num_bytes >= gb:
        val = num_bytes / gb
        return f'{int(val)} GB' if val.is_integer() else f'{val:.2f} GB'
    if num_bytes >= mb:
        val = num_bytes / mb
        return f'{int(val)} MB' if val.is_integer() else f'{val:.1f} MB'
    if num_bytes >= kb:
        val = num_bytes / kb
        return f'{int(val)} KB' if val.is_integer() else f'{val:.1f} KB'
    return f'{num_bytes} B'


# Configuration
UPLOAD_FOLDER = '/tmp/pycompressweb/uploads'
OUTPUT_FOLDER = '/tmp/pycompressweb/output'
ALLOWED_EXTENSIONS = {'jpg', 'jpeg', 'png'}
DEFAULT_MAX_SESSION_MB = 5120  # 5 GB total upload size per session
DEFAULT_MAX_REQUEST_MB = 500   # 500 MB max per single HTTP batch request
MAX_SESSION_MB = _parse_positive_int_env('MAX_SESSION_MB', DEFAULT_MAX_SESSION_MB)
MAX_REQUEST_MB = min(
    _parse_positive_int_env('MAX_REQUEST_MB', DEFAULT_MAX_REQUEST_MB),
    MAX_SESSION_MB,
)
MAX_SESSION_BYTES = MAX_SESSION_MB * 1024 * 1024
MAX_CONTENT_LENGTH = MAX_REQUEST_MB * 1024 * 1024
MAX_WORKERS_CAP = 8  # Cap thread pool to avoid thread thrashing on high-core machines

# Output formats: form value -> (Pillow format, file extension)
OUTPUT_FORMATS = {
    'webp': ('WEBP', '.webp'),
    'jpeg': ('JPEG', '.jpg'),  # always progressive
}
DEFAULT_OUTPUT_FORMAT = 'webp'

# Quality search bounds
MAX_QUALITY = 95
DEFAULT_MIN_QUALITY = 70
MIN_QUALITY_LOWER_BOUND = 10  # lowest floor a user may choose

# Max long edge (0 = off)
MAX_EDGE_LIMIT = 20000
WEBP_MAX_DIMENSION = 16383  # libwebp hard limit per side

# Metadata handling
EXIF_MODES = {'strip', 'camera'}
DEFAULT_EXIF_MODE = 'strip'

# EXIF tags kept in 'camera' mode. GPS (IFD 0x8825) is never copied.
# Orientation is not kept either: pixels are already rotated upright.
CAMERA_BASE_TAGS = (
    0x010F,  # Make
    0x0110,  # Model
    0x013B,  # Artist
    0x8298,  # Copyright
)
CAMERA_EXIF_IFD = 0x8769
CAMERA_EXIF_TAGS = (
    0x829A,  # ExposureTime
    0x829D,  # FNumber
    0x8822,  # ExposureProgram
    0x8827,  # ISOSpeedRatings
    0x9003,  # DateTimeOriginal
    0x9204,  # ExposureBiasValue
    0x920A,  # FocalLength
    0xA405,  # FocalLengthIn35mmFilm
    0xA433,  # LensMake
    0xA434,  # LensModel
)

# sRGB profile used as conversion target and embedded in every output
_SRGB_PROFILE = ImageCms.ImageCmsProfile(ImageCms.createProfile('sRGB'))
SRGB_ICC_BYTES = _SRGB_PROFILE.tobytes()

app.config['UPLOAD_FOLDER'] = UPLOAD_FOLDER
app.config['OUTPUT_FOLDER'] = OUTPUT_FOLDER
app.config['MAX_SESSION_BYTES'] = MAX_SESSION_BYTES
app.config['MAX_CONTENT_LENGTH'] = MAX_CONTENT_LENGTH


@app.errorhandler(413)
def request_entity_too_large(error):
    """Handle oversized single HTTP request payloads gracefully."""
    max_req_bytes = app.config.get('MAX_CONTENT_LENGTH', MAX_CONTENT_LENGTH)
    return jsonify({
        'error': f'Request too large. Maximum single-request upload size is {_format_bytes_limit(max_req_bytes)}.'
    }), 413


# Store session data (in production, use Redis or similar)
sessions = {}
_sessions_lock = threading.Lock()


def allowed_file(filename):
    """Check if file has allowed extension."""
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS


def _get_stream_size(file_storage):
    """Return byte size of an uploaded FileStorage stream without consuming it."""
    stream = file_storage.stream
    pos = stream.tell()
    stream.seek(0, os.SEEK_END)
    size = stream.tell()
    stream.seek(pos)
    return size


def _get_directory_size(path):
    """Return total size in bytes of uploaded source files in a session directory."""
    if not os.path.isdir(path):
        return 0
    total = 0
    for entry in os.scandir(path):
        if entry.is_file() and not entry.name.startswith('.'):
            try:
                total += entry.stat().st_size
            except OSError:
                pass
    return total


_local_file_locks = {}
_local_file_locks_guard = threading.Lock()


def _get_local_file_lock(lock_file_path):
    """Return an in-process threading.Lock for lock_file_path."""
    key = os.path.abspath(lock_file_path)
    with _local_file_locks_guard:
        lock = _local_file_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _local_file_locks[key] = lock
        return lock


def _drop_local_file_lock(lock_file_path):
    """Best-effort eviction of an idle in-process lock entry."""
    key = os.path.abspath(lock_file_path)
    with _local_file_locks_guard:
        lock = _local_file_locks.get(key)
        if lock is not None and not lock.locked():
            _local_file_locks.pop(key, None)


@contextlib.contextmanager
def _file_lock(lock_file_path, blocking=True):
    """Cross-platform advisory file lock (in-process thread lock + POSIX flock / Windows msvcrt).
    Yields True when acquired, or False when blocking=False and currently held."""
    local_lock = _get_local_file_lock(lock_file_path)
    if not local_lock.acquire(blocking=blocking):
        yield False
        return
    try:
        with open(lock_file_path, 'a+b') as lock_file:
            if fcntl is not None:
                flags = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
                try:
                    fcntl.flock(lock_file.fileno(), flags)
                except BlockingIOError:
                    yield False
                    return
                try:
                    yield True
                finally:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            elif msvcrt is not None:  # pragma: no cover - Windows
                lock_file.seek(0, os.SEEK_END)
                if lock_file.tell() == 0:
                    lock_file.write(b'0')
                    lock_file.flush()
                lock_file.seek(0)
                while True:
                    try:
                        msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
                        break
                    except OSError:
                        if not blocking:
                            yield False
                            return
                        time.sleep(0.01)
                try:
                    yield True
                finally:
                    lock_file.seek(0)
                    try:
                        msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
            else:  # pragma: no cover - fallback when neither OS primitive exists
                yield True
    finally:
        local_lock.release()


def _locks_dir(upload_folder):
    """Return sibling directory for cross-process session/batch lock files."""
    path = os.path.join(os.path.dirname(os.path.abspath(upload_folder)), '.locks')
    os.makedirs(path, exist_ok=True)
    return path


def _batches_dir(upload_folder):
    """Return sibling directory mapping first-batch IDs to session IDs."""
    path = os.path.join(os.path.dirname(os.path.abspath(upload_folder)), '.batches')
    os.makedirs(path, exist_ok=True)
    return path


def _remove_session_locks(upload_folder, session_id):
    """Best-effort cleanup of lock files associated with a deleted session."""
    locks_dir = os.path.join(os.path.dirname(os.path.abspath(upload_folder)), '.locks')
    if not os.path.isdir(locks_dir):
        return
    prefixes = (f'{session_id}_', f'{session_id}.lease_')
    session_lock_name = f'{session_id}.lock'
    for entry in list(os.scandir(locks_dir)):
        if entry.name == session_lock_name or entry.name.startswith(prefixes):
            try:
                os.remove(entry.path)
            except OSError:
                pass
            _drop_local_file_lock(entry.path)


MAX_FILENAME_BYTES = 255  # Standard POSIX/APFS single path component limit


def _truncate_base_for_limit(base, max_ext_bytes, suffix='', limit=MAX_FILENAME_BYTES):
    """Truncate filename base so base + suffix + ext fits within filesystem byte limit."""
    budget = max(1, limit - max_ext_bytes - len(suffix.encode('utf-8')))
    encoded = base.encode('utf-8')
    if len(encoded) <= budget:
        return base
    return encoded[:budget].decode('utf-8', 'ignore') or 'image'


def _remove_first_batch_mappings(upload_folder, upload_path, session_id):
    """Best-effort cleanup of first-batch-key -> session mappings owned by session_id."""
    if not os.path.isdir(upload_path):
        return
    batches_dir = os.path.join(os.path.dirname(os.path.abspath(upload_folder)), '.batches')
    locks_dir = os.path.join(os.path.dirname(os.path.abspath(upload_folder)), '.locks')
    for entry in list(os.scandir(upload_path)):
        if entry.name.startswith('.batch_') and entry.name.endswith('.json'):
            bid = entry.name[len('.batch_'):-len('.json')]
            if is_valid_session_id(bid) and _read_first_batch_session(upload_folder, bid) == session_id:
                for path in (
                    os.path.join(batches_dir, f'{bid}.json'),
                    os.path.join(locks_dir, f'first_{bid}.lock'),
                ):
                    try:
                        os.remove(path)
                    except OSError:
                        pass
                    _drop_local_file_lock(path)


def _find_busy_session_lease(upload_folder, session_id):
    """Return path of an active (locked) session lease file, or None if idle.
    Removes stale unlocked lease files left behind by crashed workers."""
    locks_dir = os.path.join(os.path.dirname(os.path.abspath(upload_folder)), '.locks')
    if not os.path.isdir(locks_dir):
        return None
    prefix = f'{session_id}.lease_'
    for entry in list(os.scandir(locks_dir)):
        if not entry.name.startswith(prefix):
            continue
        with _file_lock(entry.path, blocking=False) as acquired:
            if not acquired:
                return entry.path
            try:
                os.remove(entry.path)
            except OSError:
                pass
        _drop_local_file_lock(entry.path)
    return None


@contextlib.contextmanager
def _session_lock(upload_folder, session_id, blocking=True):
    """Cross-process advisory lock coordinating session appends and expiry cleanup.
    Yields True when the lock is acquired, or False when blocking=False and busy."""
    lock_file_path = os.path.join(_locks_dir(upload_folder), f'{session_id}.lock')
    with _file_lock(lock_file_path, blocking=blocking) as acquired:
        yield acquired


@contextlib.contextmanager
def _batch_lock(upload_folder, session_id, batch_id):
    """Outer cross-process lock serializing retries of the same (session_id, batch_id)."""
    if not batch_id:
        yield
        return
    lock_file_path = os.path.join(_locks_dir(upload_folder), f'{session_id}_{batch_id}.lock')
    with _file_lock(lock_file_path, blocking=True):
        yield


@contextlib.contextmanager
def _first_batch_lock(upload_folder, batch_id):
    """Outermost cross-process lock serializing first-batch session creation/recovery."""
    if not batch_id:
        yield
        return
    lock_file_path = os.path.join(_locks_dir(upload_folder), f'first_{batch_id}.lock')
    with _file_lock(lock_file_path, blocking=True):
        yield


def _read_first_batch_session(upload_folder, batch_id):
    """Return session_id previously created for a first-batch key, if any."""
    if not batch_id:
        return None
    mapping_path = os.path.join(_batches_dir(upload_folder), f'{batch_id}.json')
    if not os.path.isfile(mapping_path):
        return None
    try:
        with open(mapping_path, 'r', encoding='utf-8') as f:
            data = json.load(f)
        sid = data.get('session_id')
        return sid if is_valid_session_id(sid) else None
    except (OSError, ValueError, AttributeError):
        return None


def _write_first_batch_session(upload_folder, batch_id, session_id):
    """Atomically persist first-batch-key -> session_id mapping."""
    if not batch_id:
        return
    batches_dir = _batches_dir(upload_folder)
    mapping_path = os.path.join(batches_dir, f'{batch_id}.json')
    fd, tmp_path = tempfile.mkstemp(prefix='.map_tmp_', suffix='.json', dir=batches_dir)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump({'session_id': session_id}, f)
        os.replace(tmp_path, mapping_path)
    except OSError:
        try:
            os.remove(tmp_path)
        except OSError:
            pass


def _read_batch_record(upload_path, batch_id):
    """Return previously committed response payload for batch_id, if present."""
    if not batch_id:
        return None
    record_path = os.path.join(upload_path, f'.batch_{batch_id}.json')
    if not os.path.isfile(record_path):
        return None
    try:
        with open(record_path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _write_batch_record(upload_path, batch_id, payload):
    """Atomically persist committed batch response payload for idempotent retries."""
    if not batch_id or not os.path.isdir(upload_path):
        return
    record_path = os.path.join(upload_path, f'.batch_{batch_id}.json')
    fd, tmp_path = tempfile.mkstemp(prefix='.batch_tmp_', suffix='.json', dir=upload_path)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(payload, f)
        os.replace(tmp_path, record_path)
    except OSError:
        try:
            os.remove(tmp_path)
        except OSError:
            pass


def _parse_int(value, default):
    """Parse an optional integer form field. Missing -> default, invalid -> None."""
    if value is None or value == '':
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def encode_image(image, quality, save_format, icc_profile=None, exif_bytes=None):
    """Encode image to a BytesIO buffer and return (size_kb, buffer).

    save_format is 'WEBP' or 'JPEG'. JPEG output is always progressive.
    Buffer position is at 0 after return for immediate reading."""
    buffer = io.BytesIO()
    params = {'quality': quality}
    if icc_profile:
        params['icc_profile'] = icc_profile
    if exif_bytes:
        params['exif'] = exif_bytes

    if save_format == 'WEBP':
        # method 4 is libwebp's default speed/size trade-off; 6 is ~2-3x slower
        # for a few % gain, too slow inside a binary search on large photos.
        params['method'] = 4
    else:
        params['optimize'] = True
        params['progressive'] = True
        # Full chroma resolution at high quality, 4:2:0 otherwise
        params['subsampling'] = 0 if quality >= 90 else 2
        # Explicitly clear JPEG comment marker (COM) so source comments are never retained
        params['comment'] = b''

    image.save(buffer, format=save_format, **params)
    size_kb = buffer.tell() / 1024
    buffer.seek(0)
    return size_kb, buffer


def _write_buffer_to_file(buffer, output_path):
    """Stream buffer contents to file without loading entire buffer into memory."""
    buffer.seek(0)
    with open(output_path, 'wb') as f:
        shutil.copyfileobj(buffer, f, length=1024 * 1024)


def _has_transparency(image):
    """True if the image carries transparency (alpha channel, palette transparency, or color-key tRNS)."""
    return (
        image.mode in ('RGBA', 'LA', 'PA')
        or 'transparency' in image.info
    )


def to_srgb(image):
    """Convert image to sRGB using its embedded ICC profile, if any.

    Returns (image, description). The returned image is 'RGB' or 'RGBA'.
    Images without a profile are assumed to already be sRGB."""
    icc = image.info.get('icc_profile')
    alpha = None

    if image.mode in ('RGBA', 'LA'):
        alpha = image.getchannel('A')
        image = image.convert('RGB') if image.mode == 'RGBA' else image.convert('L')

    description = 'sRGB (assumed, no embedded profile)'
    if icc:
        try:
            src_profile = ImageCms.ImageCmsProfile(io.BytesIO(icc))
            src_name = (ImageCms.getProfileDescription(src_profile) or 'unknown').strip()
            if icc == SRGB_ICC_BYTES:
                description = f'sRGB (source: {src_name})'
                image = image.convert('RGB')
            else:
                image = ImageCms.profileToProfile(
                    image, src_profile, _SRGB_PROFILE,
                    renderingIntent=ImageCms.Intent.PERCEPTUAL,
                    outputMode='RGB',
                )
                description = f'sRGB (converted from {src_name})'
        except (ImageCms.PyCMSError, OSError, ValueError) as e:
            logger.warning(f'ICC conversion failed, assuming sRGB: {e}')
            image = image.convert('RGB')
            description = 'sRGB (profile unreadable, assumed)'
    else:
        image = image.convert('RGB')

    if alpha is not None:
        image.putalpha(alpha)
    return image, description


def build_camera_exif(source_exif):
    """Return EXIF bytes with camera/lens/exposure tags only (no GPS), or None."""
    if not source_exif:
        return None

    kept = Image.Exif()
    for tag in CAMERA_BASE_TAGS:
        if tag in source_exif:
            kept[tag] = source_exif[tag]

    try:
        exif_ifd = source_exif.get_ifd(CAMERA_EXIF_IFD)
    except (KeyError, ValueError, TypeError):
        exif_ifd = {}
    sub = {tag: exif_ifd[tag] for tag in CAMERA_EXIF_TAGS if tag in exif_ifd}
    if sub:
        kept[CAMERA_EXIF_IFD] = sub

    if not len(kept):
        return None
    return kept.tobytes()


def _resize_to_long_edge(image, long_edge):
    """Downscale so the longest side equals long_edge (never upscales)."""
    width, height = image.size
    current = max(width, height)
    if long_edge >= current:
        return image
    scale = long_edge / current
    new_size = (max(1, round(width * scale)), max(1, round(height * scale)))
    return image.resize(new_size, Image.LANCZOS)


def compress_to_target_size(image_path, target_kb, output_path, output_format=DEFAULT_OUTPUT_FORMAT,
                            max_edge=0, min_quality=DEFAULT_MIN_QUALITY, exif_mode=DEFAULT_EXIF_MODE,
                            max_width=0):
    """
    Compress image to fit target_kb with the best possible quality.

    Pipeline:
      1. Apply EXIF orientation, then downscale to max_edge/max_width (if set).
      2. Convert colours to sRGB and embed an sRGB profile.
      3. Binary-search quality in [min_quality, 95] at the current size.
      4. If even min_quality doesn't fit, binary-search the largest size that
         fits at min_quality. Quality is never pushed below the floor.

    Args:
        image_path: Path to source image
        target_kb: Target file size in KB (never exceeded unless impossible)
        output_path: Path for compressed output (extension must match format)
        output_format: 'webp' or 'jpeg' (progressive)
        max_edge: Max long edge in px, 0 = keep original size
        min_quality: Quality floor (10-95)
        exif_mode: 'strip' (remove all metadata) or 'camera' (keep camera/lens
                   info, always remove GPS)
        max_width: Max width in px, 0 = no width limit

    Returns dict with compression results.
    """
    save_format, _ = OUTPUT_FORMATS[output_format]
    min_quality = max(MIN_QUALITY_LOWER_BOUND, min(MAX_QUALITY, int(min_quality)))

    with Image.open(image_path) as opened:
        source_exif = opened.getexif()
        # Fix orientation from EXIF data so rotated photos compress correctly
        image = ImageOps.exif_transpose(opened)
        # exif_transpose returns a copy without the original info in some cases
        if 'icc_profile' in opened.info and 'icc_profile' not in image.info:
            image.info['icc_profile'] = opened.info['icc_profile']
        if 'transparency' in opened.info and 'transparency' not in image.info:
            image.info['transparency'] = opened.info['transparency']
        image.load()

    original_size_kb = os.path.getsize(image_path) / 1024
    orig_w, orig_h = image.size

    # 16-bit greyscale PNGs: scale to 8-bit, extracting alpha mask if tRNS is present
    if image.mode in ('I', 'I;16', 'I;16B', 'I;16L'):
        img_i = image.convert('I')
        l8 = img_i.point(lambda v: v / 256).convert('L')
        l8.info.update(image.info)
        key = image.info.get('transparency')
        if key is not None and isinstance(key, int) and 0 <= key < 65536:
            lut = [255] * 65536
            lut[key] = 0
            alpha = img_i.point(lut, 'L')
            image = Image.merge('LA', (l8, alpha))
            image.info.update(l8.info)
            image.info.pop('transparency', None)
        else:
            image = l8

    # 1. Normalize transparency and palette images up front before any resizing
    # or color conversion alters color keys or triggers nearest-neighbor scaling.
    # Preserve grayscale transparent images as LA so embedded grayscale ICC profiles match in to_srgb.
    if image.mode == 'L' and 'transparency' in image.info:
        image = image.convert('LA')
    elif image.mode == 'P':
        if 'transparency' in image.info or image.mode == 'PA':
            image = image.convert('RGBA')
        else:
            image = image.convert('RGB')
    elif image.mode == 'PA':
        image = image.convert('RGBA')
    elif image.mode == 'RGB' and 'transparency' in image.info:
        image = image.convert('RGBA')

    # 2. Apply all resize limits in one pass, without cropping or upscaling.
    width, height = image.size
    edge_limit = int(max_edge) if max_edge else max(image.size)
    if save_format == 'WEBP':
        edge_limit = min(edge_limit, WEBP_MAX_DIMENSION)
    scale = min(1.0, edge_limit / max(image.size),
                int(max_width) / width if max_width else 1.0)
    if scale < 1.0:
        image = image.resize((max(1, round(width * scale)), max(1, round(height * scale))),
                             Image.LANCZOS)

    # 3. Colour: everything becomes sRGB with an embedded sRGB profile
    image, color_description = to_srgb(image)

    # 4. Transparency: WebP keeps it, JPEG flattens onto white
    if image.mode == 'RGBA':
        if save_format == 'JPEG':
            background = Image.new('RGB', image.size, (255, 255, 255))
            background.paste(image, mask=image.getchannel('A'))
            image = background
        elif image.getchannel('A').getextrema() == (255, 255):
            image = image.convert('RGB')  # fully opaque, drop the useless alpha

    # 5. Metadata
    exif_bytes = build_camera_exif(source_exif) if exif_mode == 'camera' else None
    had_gps = bool(source_exif) and 0x8825 in source_exif

    def encode(img, quality):
        return encode_image(img, quality, save_format, SRGB_ICC_BYTES, exif_bytes)

    def find_best_quality(img):
        """Highest quality in [min_quality, MAX_QUALITY] that fits.
        Returns ((q, size, buf) or None, min_size)."""
        min_size, min_buf = encode(img, min_quality)
        if min_size > target_kb:
            return None, min_size
        best = (min_quality, min_size, min_buf)
        lo, hi = min_quality + 1, MAX_QUALITY
        while lo <= hi:
            mid = (lo + hi) // 2
            size_kb, buf = encode(img, mid)
            if size_kb <= target_kb:
                best = (mid, size_kb, buf)
                lo = mid + 1
            else:
                hi = mid - 1
        return best, min_size

    target_met = True
    working = image
    found, min_size_full = find_best_quality(working)

    if found is None:
        # Need to downscale. Search the long edge (in px) that fits at min_quality.
        long_edge = max(working.size)
        floor_edge = 1
        lo, hi = floor_edge, long_edge - 1
        best_fit = None
        while lo <= hi:
            guess = (lo + hi) // 2
            candidate = _resize_to_long_edge(working, guess)
            size_kb, buf = encode(candidate, min_quality)
            if size_kb <= target_kb:
                best_fit = candidate
                lo = guess + 1
            else:
                hi = guess - 1

        if best_fit is not None:
            working = best_fit
            found, _ = find_best_quality(working)
        if found is None:
            # Even the smallest size at the quality floor is too big (or long_edge was 1)
            working = _resize_to_long_edge(working, floor_edge)
            size_kb, buf = encode(working, min_quality)
            found = (min_quality, size_kb, buf)
            target_met = size_kb <= target_kb

    quality, size_kb, buf = found
    _write_buffer_to_file(buf, output_path)
    final_w, final_h = working.size

    if exif_mode == 'camera':
        metadata = 'Camera info kept' + (' (GPS removed)' if had_gps else '') if exif_bytes else 'No camera info in source'
    else:
        metadata = 'All metadata stripped'

    return {
        'original_size_kb': round(original_size_kb, 2),
        'original_resolution': f'{orig_w}x{orig_h}',
        'final_size_kb': round(size_kb, 2),
        'final_resolution': f'{final_w}x{final_h}',
        'quality_used': quality,
        'scale_factor': round(final_w / orig_w, 3) if orig_w else 1.0,
        'output_format': 'WebP' if save_format == 'WEBP' else 'Progressive JPEG',
        'color_profile': color_description,
        'metadata': metadata,
        'target_met': target_met,
        'output_filename': os.path.basename(output_path),
    }


_last_cleanup_time = 0.0
_cleanup_lock = threading.Lock()
_CLEANUP_INTERVAL_SECONDS = 60


def cleanup_old_sessions(max_age_hours=1):
    """Remove session folders and in-memory session entries older than max_age_hours.
    Rate-limited to once per minute."""
    global _last_cleanup_time

    now = time.monotonic()
    if now - _last_cleanup_time < _CLEANUP_INTERVAL_SECONDS:
        return

    # Use a lock so only one thread runs cleanup at a time
    if not _cleanup_lock.acquire(blocking=False):
        return
    try:
        _last_cleanup_time = now
        cutoff = datetime.now() - timedelta(hours=max_age_hours)
        upload_folder = app.config.get('UPLOAD_FOLDER', UPLOAD_FOLDER)
        output_folder = app.config.get('OUTPUT_FOLDER', OUTPUT_FOLDER)

        candidate_ids = set()
        for folder in (upload_folder, output_folder):
            if os.path.exists(folder):
                for entry_name in os.listdir(folder):
                    if not entry_name.startswith('.') and os.path.isdir(os.path.join(folder, entry_name)):
                        candidate_ids.add(entry_name)

        cleaned_count = 0
        for sid in candidate_ids:
            with _session_lock(upload_folder, sid, blocking=False) as acquired:
                if not acquired:
                    # Active upload/append holds the session lock; skip for now
                    continue
                if _find_busy_session_lease(upload_folder, sid) is not None:
                    # Active compression/commit holds a session lease; skip
                    continue
                upload_path = os.path.join(upload_folder, sid)
                output_path = os.path.join(output_folder, sid)
                existing_paths = [p for p in (upload_path, output_path) if os.path.isdir(p)]
                if not existing_paths:
                    continue
                latest_mtime = max(datetime.fromtimestamp(os.path.getmtime(p)) for p in existing_paths)
                if latest_mtime < cutoff:
                    _remove_first_batch_mappings(upload_folder, upload_path, sid)
                    for path in existing_paths:
                        shutil.rmtree(path, ignore_errors=True)
                        cleaned_count += 1
                    _remove_session_locks(upload_folder, sid)
                    with _sessions_lock:
                        sessions.pop(sid, None)

        # Also clean up in-memory session dict entries to prevent memory leak
        expired_sessions = []
        with _sessions_lock:
            for sid, data in sessions.items():
                if data.get('created', datetime.now()) < cutoff:
                    expired_sessions.append(sid)
            for sid in expired_sessions:
                del sessions[sid]

        if cleaned_count > 0 or expired_sessions:
            logger.debug(f'Cleaned up {cleaned_count} expired session folders, '
                         f'{len(expired_sessions)} in-memory session entries')
    finally:
        _cleanup_lock.release()


@app.route('/')
def index():
    """Render the main upload page."""
    return render_template(
        'index.html',
        max_session_bytes=app.config.get('MAX_SESSION_BYTES', MAX_SESSION_BYTES),
        max_request_bytes=app.config.get('MAX_CONTENT_LENGTH', MAX_CONTENT_LENGTH),
    )


@app.route('/upload', methods=['POST'])
def upload_files():
    """Handle batch file upload and compression (supports multi-batch sessions via session_id)."""
    # Cleanup old sessions periodically
    cleanup_old_sessions()

    if 'files[]' not in request.files:
        logger.warning('Upload request received with no files')
        return jsonify({'error': 'No files provided'}), 400

    files = request.files.getlist('files[]')
    target_kb = request.form.get('target_kb', type=float)
    output_format = request.form.get('output_format', DEFAULT_OUTPUT_FORMAT)
    max_edge = _parse_int(request.form.get('max_edge'), default=0)
    max_width = _parse_int(request.form.get('max_width'), default=0)
    min_quality = _parse_int(request.form.get('min_quality'), default=DEFAULT_MIN_QUALITY)
    exif_mode = request.form.get('exif_mode', DEFAULT_EXIF_MODE)
    requested_session_id = (request.form.get('session_id') or '').strip()
    batch_id = (request.form.get('batch_id') or '').strip()
    batch_mode = request.form.get('batch_mode') == '1'

    if batch_id and not is_valid_session_id(batch_id):
        logger.warning(f'Invalid batch ID in upload: {batch_id[:50]}')
        return jsonify({'error': 'Invalid batch ID'}), 400

    if not target_kb or target_kb <= 0:
        logger.warning(f'Invalid target size requested: {target_kb}')
        return jsonify({'error': 'Invalid target size'}), 400

    if output_format not in OUTPUT_FORMATS:
        logger.warning(f'Invalid output format requested: {output_format}')
        return jsonify({'error': f'Invalid output format. Use one of: {", ".join(OUTPUT_FORMATS)}'}), 400

    if max_edge is None or not (0 <= max_edge <= MAX_EDGE_LIMIT):
        return jsonify({'error': f'Invalid max edge. Use 0 (off) to {MAX_EDGE_LIMIT} px'}), 400

    if max_width is None or not (0 <= max_width <= MAX_EDGE_LIMIT):
        logger.warning(f'Invalid max width requested: {request.form.get("max_width")}')
        return jsonify({'error': f'Invalid max width. Use 0 (off) to {MAX_EDGE_LIMIT} px'}), 400

    if min_quality is None or not (MIN_QUALITY_LOWER_BOUND <= min_quality <= MAX_QUALITY):
        return jsonify({'error': f'Invalid min quality. Use {MIN_QUALITY_LOWER_BOUND}-{MAX_QUALITY}'}), 400

    if exif_mode not in EXIF_MODES:
        return jsonify({'error': f'Invalid metadata mode. Use one of: {", ".join(sorted(EXIF_MODES))}'}), 400

    if not files or all(f.filename == '' for f in files):
        logger.warning('Upload request with empty file list')
        return jsonify({'error': 'No files selected'}), 400

    upload_folder = app.config.get('UPLOAD_FOLDER', UPLOAD_FOLDER)
    output_folder = app.config.get('OUTPUT_FOLDER', OUTPUT_FOLDER)
    max_session_bytes = app.config.get('MAX_SESSION_BYTES', MAX_SESSION_BYTES)

    if requested_session_id and not is_valid_session_id(requested_session_id):
        logger.warning(f'Invalid session ID in upload: {requested_session_id[:50]}')
        return jsonify({'error': 'Invalid session ID'}), 400

    valid_files = []
    skipped_results = []
    for f in files:
        if not f or not f.filename:
            continue
        if allowed_file(f.filename):
            valid_files.append(f)
        elif batch_mode:
            safe_name = secure_filename(f.filename) or f.filename
            skipped_results.append({
                'filename': safe_name,
                'original_filename': f.filename,
                'success': False,
                'error': 'Unsupported file type. Use JPG, JPEG, or PNG.',
            })

    if not valid_files and not batch_mode:
        return jsonify({'error': 'No valid image files were processed'}), 400

    incoming_bytes = sum(_get_stream_size(f) for f in valid_files)

    # Fast pre-checks before acquiring locks to avoid creating lock files for
    # bogus session IDs or obviously oversized new sessions.
    if requested_session_id:
        pre_upload_path = os.path.join(upload_folder, requested_session_id)
        pre_output_path = os.path.join(output_folder, requested_session_id)
        if not (os.path.isdir(pre_upload_path) and os.path.isdir(pre_output_path)):
            logger.warning(f'Upload requested for missing/expired session: {requested_session_id[:8]}')
            return jsonify({'error': 'Session not found or expired'}), 404
    elif incoming_bytes > max_session_bytes:
        logger.warning(f'New session upload exceeded max session size: {incoming_bytes} > {max_session_bytes}')
        return jsonify({
            'error': f'Total session upload size exceeds {_format_bytes_limit(max_session_bytes)} limit.'
        }), 413

    _, out_ext = OUTPUT_FORMATS[output_format]
    first_batch_ctx = _first_batch_lock(upload_folder, batch_id) if (not requested_session_id and batch_id) else contextlib.nullcontext()

    # Strict lock hierarchy: _first_batch_lock -> _batch_lock -> _session_lock -> session lease.
    with first_batch_ctx:
        if requested_session_id:
            session_id = requested_session_id
            created_new_session = False
        else:
            mapped_sid = _read_first_batch_session(upload_folder, batch_id) if batch_id else None
            if (
                mapped_sid
                and os.path.isdir(os.path.join(upload_folder, mapped_sid))
                and os.path.isdir(os.path.join(output_folder, mapped_sid))
            ):
                session_id = mapped_sid
                created_new_session = False
            else:
                session_id = str(uuid.uuid4())
                created_new_session = True

        upload_path = os.path.join(upload_folder, session_id)
        output_path = os.path.join(output_folder, session_id)

        logger.info(
            f'Upload received: {len(valid_files)} valid files ({incoming_bytes / 1024:.1f}KB), '
            f'target={target_kb}KB, format={output_format}, max_edge={max_edge or "off"}, '
            f'max_width={max_width or "off"}, min_quality={min_quality}, exif={exif_mode}, '
            f'session={session_id[:8]} ({"new" if created_new_session else "append"})'
        )

        compress_jobs = []
        with _batch_lock(upload_folder, session_id, batch_id):
            lease_stack = contextlib.ExitStack()
            lease_path = None
            try:
                with _session_lock(upload_folder, session_id):
                    if created_new_session:
                        os.makedirs(upload_path, exist_ok=True)
                        os.makedirs(output_path, exist_ok=True)
                        logger.debug(f'Created session {session_id[:8]}')
                    else:
                        # Recheck session directories under the lock in case cleanup just ran
                        if not (os.path.isdir(upload_path) and os.path.isdir(output_path)):
                            logger.warning(f'Session expired before append lock acquired: {session_id[:8]}')
                            return jsonify({'error': 'Session not found or expired'}), 404

                        cached = _read_batch_record(upload_path, batch_id)
                        if cached is not None:
                            os.utime(upload_path, None)
                            os.utime(output_path, None)
                            cached['session_used_bytes'] = _get_directory_size(upload_path)
                            logger.info(f'Replaying committed batch {batch_id[:8]} for session {session_id[:8]}')
                            return jsonify(cached)

                    # Refresh timestamps immediately under the lock before writing source files
                    os.utime(upload_path, None)
                    os.utime(output_path, None)

                    existing_bytes = _get_directory_size(upload_path)
                    if existing_bytes + incoming_bytes > max_session_bytes:
                        logger.warning(
                            f'Session {session_id[:8]} exceeded max session size: '
                            f'{existing_bytes + incoming_bytes} > {max_session_bytes}'
                        )
                        if created_new_session:
                            shutil.rmtree(upload_path, ignore_errors=True)
                            shutil.rmtree(output_path, ignore_errors=True)
                            _remove_session_locks(upload_folder, session_id)
                        return jsonify({
                            'error': f'Total session upload size exceeds {_format_bytes_limit(max_session_bytes)} limit.'
                        }), 413

                    used_upload_names = {
                        name for name in os.listdir(upload_path) if not name.startswith('.')
                    }
                    used_output_names = {
                        name for name in os.listdir(output_path) if not name.startswith('.')
                    }

                    reservation_errors = []
                    for file in valid_files:
                        raw_ext = file.filename.rsplit('.', 1)[1].lower()
                        original_filename = secure_filename(file.filename)
                        if not original_filename or not allowed_file(original_filename):
                            original_filename = f'image.{raw_ext}'

                        base, ext = os.path.splitext(original_filename)
                        max_ext_bytes = max(len(ext.encode('utf-8')), len(out_ext.encode('utf-8')))
                        base_0 = _truncate_base_for_limit(base, max_ext_bytes)
                        filename = f'{base_0}{ext}'
                        out_name = f'{base_0}{out_ext}'
                        counter = 1
                        while filename in used_upload_names or out_name in used_output_names:
                            suffix = f'_{counter}'
                            base_n = _truncate_base_for_limit(base, max_ext_bytes, suffix=suffix)
                            filename = f'{base_n}{suffix}{ext}'
                            out_name = f'{base_n}{suffix}{out_ext}'
                            counter += 1

                        input_file = os.path.join(upload_path, filename)
                        output_file = os.path.join(output_path, out_name)

                        try:
                            file.save(input_file)
                            # Persist a 0-byte placeholder at output_file while holding the session
                            # lock so concurrent appends see the reserved destination before compression finishes.
                            with open(output_file, 'wb'):
                                pass
                        except OSError as e:
                            logger.error(f'Failed to stage {filename}: {str(e)}')
                            for stale_path in (input_file, output_file):
                                try:
                                    os.remove(stale_path)
                                except OSError:
                                    pass
                            reservation_errors.append({
                                'filename': filename,
                                'original_filename': original_filename,
                                'success': False,
                                'error': str(e),
                            })
                            continue

                        used_upload_names.add(filename)
                        used_output_names.add(out_name)
                        compress_jobs.append((input_file, target_kb, output_file, output_format, filename, original_filename))

                    # Acquire an OS-backed activity lease BEFORE releasing _session_lock so neither
                    # expiry cleanup nor manual cleanup can delete this session during compression.
                    lease_path = os.path.join(_locks_dir(upload_folder), f'{session_id}.lease_{uuid.uuid4().hex}.lock')
                    lease_stack.enter_context(_file_lock(lease_path, blocking=True))

                    # Refresh folder timestamps again after writes finish
                    os.utime(upload_path, None)
                    os.utime(output_path, None)

                def _compress_one(job):
                    input_file, t_kb, output_file, out_fmt, filename, original_filename = job
                    out_name = os.path.basename(output_file)
                    temp_output_file = None
                    try:
                        temp_fd, temp_output_file = tempfile.mkstemp(
                            prefix='.tmp_out_', suffix=out_ext, dir=upload_path
                        )
                        os.close(temp_fd)
                        compression_result = compress_to_target_size(
                            input_file, t_kb, temp_output_file, out_fmt,
                            max_edge=max_edge, min_quality=min_quality, exif_mode=exif_mode,
                            max_width=max_width,
                        )
                        os.replace(temp_output_file, output_file)
                        compression_result['output_filename'] = out_name
                        compression_result['filename'] = out_name
                        compression_result['original_filename'] = original_filename
                        compression_result['success'] = True
                        logger.info(f'Compressed {filename}: {compression_result["original_size_kb"]}KB → {compression_result["final_size_kb"]}KB '
                                    f'({compression_result["final_resolution"]}, quality={compression_result["quality_used"]}, '
                                    f'target_met={compression_result["target_met"]})')
                        return compression_result
                    except Exception as e:
                        logger.error(f'Failed to compress {filename}: {str(e)}')
                        # Clean up uploaded source, temp output (if allocated), and reserved placeholder on failure
                        for stale_path in (temp_output_file, input_file, output_file):
                            if not stale_path:
                                continue
                            try:
                                os.remove(stale_path)
                            except OSError:
                                pass
                        return {
                            'filename': filename,
                            'original_filename': original_filename,
                            'success': False,
                            'error': str(e)
                        }

                # Compress images in parallel using threads (Pillow releases the GIL for C operations)
                # Cap workers to avoid thread thrashing on high-core-count machines
                max_workers = min(len(compress_jobs), os.cpu_count() or 2, MAX_WORKERS_CAP)
                if max_workers > 1:
                    with ThreadPoolExecutor(max_workers=max_workers) as executor:
                        results = list(executor.map(_compress_one, compress_jobs))
                else:
                    results = [_compress_one(job) for job in compress_jobs]

                if reservation_errors:
                    results.extend(reservation_errors)
                if skipped_results:
                    results.extend(skipped_results)

                processed_count = sum(1 for r in results if r.get('success'))

                with _session_lock(upload_folder, session_id):
                    if processed_count == 0 and created_new_session and not batch_mode:
                        # Legacy single-request callers: cleanup empty session folders and return 400
                        shutil.rmtree(upload_path, ignore_errors=True)
                        shutil.rmtree(output_path, ignore_errors=True)
                        _remove_session_locks(upload_folder, session_id)
                        return jsonify({'error': 'No valid image files were processed'}), 400

                    session_used_bytes = _get_directory_size(upload_path)
                    response_payload = {
                        'session_id': session_id,
                        'results': results,
                        'processed_count': processed_count,
                        'target_kb': target_kb,
                        'session_used_bytes': session_used_bytes,
                    }

                    if os.path.isdir(upload_path) and os.path.isdir(output_path):
                        _write_batch_record(upload_path, batch_id, response_payload)
                        if created_new_session and batch_id:
                            _write_first_batch_session(upload_folder, batch_id, session_id)
                        os.utime(upload_path, None)
                        os.utime(output_path, None)
            finally:
                lease_stack.close()
                if lease_path:
                    try:
                        os.remove(lease_path)
                    except OSError:
                        pass
                    _drop_local_file_lock(lease_path)

    # Store/append session info (thread-safe)
    with _sessions_lock:
        if not created_new_session and session_id in sessions:
            sessions[session_id]['created'] = datetime.now()
            sessions[session_id]['results'].extend(results)
            sessions[session_id]['target_kb'] = target_kb
        else:
            sessions[session_id] = {
                'created': datetime.now(),
                'results': list(results),
                'target_kb': target_kb
            }

    logger.info(f'Session {session_id[:8]}: Processed {processed_count} images in batch successfully')
    return jsonify(response_payload)


@app.route('/batch/<batch_id>')
def get_batch_status(batch_id):
    """Check whether a batch_id has committed on the server (used to reconcile uncertain retries)."""
    if not is_valid_session_id(batch_id):
        return jsonify({'error': 'Invalid batch ID'}), 400

    requested_session_id = (request.args.get('session_id') or '').strip()
    if requested_session_id and not is_valid_session_id(requested_session_id):
        return jsonify({'error': 'Invalid session ID'}), 400

    upload_folder = app.config.get('UPLOAD_FOLDER', UPLOAD_FOLDER)
    output_folder = app.config.get('OUTPUT_FOLDER', OUTPUT_FOLDER)

    if requested_session_id:
        session_id = requested_session_id
        upload_path = os.path.join(upload_folder, session_id)
        output_path = os.path.join(output_folder, session_id)
        if not (os.path.isdir(upload_path) and os.path.isdir(output_path)):
            return jsonify({'error': 'Batch not found'}), 404
        with _batch_lock(upload_folder, session_id, batch_id):
            with _session_lock(upload_folder, session_id):
                if not (os.path.isdir(upload_path) and os.path.isdir(output_path)):
                    return jsonify({'error': 'Batch not found'}), 404
                cached = _read_batch_record(upload_path, batch_id)
                if cached is None:
                    return jsonify({'error': 'Batch not found'}), 404
                os.utime(upload_path, None)
                os.utime(output_path, None)
                cached['session_used_bytes'] = _get_directory_size(upload_path)
                return jsonify(cached)

    # First-batch lookup without session_id: avoid creating locks for unknown batch IDs
    batches_dir = os.path.join(os.path.dirname(os.path.abspath(upload_folder)), '.batches')
    locks_dir = os.path.join(os.path.dirname(os.path.abspath(upload_folder)), '.locks')
    mapping_path = os.path.join(batches_dir, f'{batch_id}.json')
    first_lock_path = os.path.join(locks_dir, f'first_{batch_id}.lock')
    if not (os.path.isfile(mapping_path) or os.path.isfile(first_lock_path)):
        return jsonify({'error': 'Batch not found'}), 404

    with _first_batch_lock(upload_folder, batch_id):
        session_id = _read_first_batch_session(upload_folder, batch_id)
        if not session_id:
            return jsonify({'error': 'Batch not found'}), 404
        upload_path = os.path.join(upload_folder, session_id)
        output_path = os.path.join(output_folder, session_id)
        if not (os.path.isdir(upload_path) and os.path.isdir(output_path)):
            return jsonify({'error': 'Batch not found'}), 404
        with _batch_lock(upload_folder, session_id, batch_id):
            with _session_lock(upload_folder, session_id):
                if not (os.path.isdir(upload_path) and os.path.isdir(output_path)):
                    return jsonify({'error': 'Batch not found'}), 404
                cached = _read_batch_record(upload_path, batch_id)
                if cached is None:
                    return jsonify({'error': 'Batch not found'}), 404
                os.utime(upload_path, None)
                os.utime(output_path, None)
                cached['session_used_bytes'] = _get_directory_size(upload_path)
                return jsonify(cached)


@app.route('/download/<session_id>')
def download_zip(session_id):
    """Create and download ZIP file with compressed images."""
    # Security: Validate session_id to prevent path traversal
    if not is_valid_session_id(session_id):
        logger.warning(f'Invalid session ID attempted: {session_id[:50]}')
        return jsonify({'error': 'Invalid session ID'}), 400

    upload_folder = app.config.get('UPLOAD_FOLDER', UPLOAD_FOLDER)
    output_folder = app.config.get('OUTPUT_FOLDER', OUTPUT_FOLDER)
    upload_path = os.path.join(upload_folder, session_id)
    output_path = os.path.join(output_folder, session_id)

    if not os.path.exists(output_path):
        logger.warning(f'Download requested for expired/missing session: {session_id[:8]}')
        return jsonify({'error': 'Session not found or expired'}), 404

    logger.info(f'ZIP download started for session {session_id[:8]}')

    # Use an unlinked disk-backed TemporaryFile so the archive never buffers in RAM
    # and the OS reclaims disk blocks automatically as soon as streaming finishes.
    os.makedirs(upload_path, exist_ok=True)
    zip_tmp = tempfile.TemporaryFile(prefix='.archive_', suffix='.zip', dir=upload_path)
    try:
        with zipfile.ZipFile(zip_tmp, 'w', zipfile.ZIP_DEFLATED) as zip_file:
            for filename in sorted(os.listdir(output_path)):
                if filename.startswith('.'):
                    continue
                file_path = os.path.join(output_path, filename)
                if os.path.isfile(file_path) and os.path.getsize(file_path) > 0:
                    zip_file.write(file_path, filename)

        zip_tmp.seek(0)
        return send_file(
            zip_tmp,
            mimetype='application/zip',
            as_attachment=True,
            download_name=f'compressed_images_{session_id[:8]}.zip'
        )
    except Exception:
        zip_tmp.close()
        raise


@app.route('/download/<session_id>/<filename>')
def download_single(session_id, filename):
    """Download a single compressed image from a session."""
    # Security: Validate session_id to prevent path traversal
    if not is_valid_session_id(session_id):
        logger.warning(f'Invalid session ID attempted: {session_id[:50]}')
        return jsonify({'error': 'Invalid session ID'}), 400

    # Security: sanitize filename to prevent path traversal
    filename = secure_filename(filename)
    if not filename:
        return jsonify({'error': 'Invalid filename'}), 400

    output_folder = app.config.get('OUTPUT_FOLDER', OUTPUT_FOLDER)
    output_path = os.path.join(output_folder, session_id)
    file_path = os.path.join(output_path, filename)

    # Ensure the resolved path is within the output directory
    if not os.path.realpath(file_path).startswith(os.path.realpath(output_path)):
        logger.warning(f'Path traversal attempt in single download: {filename}')
        return jsonify({'error': 'Invalid filename'}), 400

    if not os.path.isfile(file_path) or os.path.getsize(file_path) == 0:
        return jsonify({'error': 'File not found'}), 404

    logger.info(f'Single file download: {filename} from session {session_id[:8]}')
    return send_file(file_path, as_attachment=True, download_name=filename)


@app.route('/cleanup/<session_id>', methods=['POST'])
def cleanup_session(session_id):
    """Manually cleanup a session's files."""
    # Security: Validate session_id to prevent path traversal
    if not is_valid_session_id(session_id):
        logger.warning(f'Invalid session ID in cleanup: {session_id[:50]}')
        return jsonify({'error': 'Invalid session ID'}), 400

    upload_folder = app.config.get('UPLOAD_FOLDER', UPLOAD_FOLDER)
    output_folder = app.config.get('OUTPUT_FOLDER', OUTPUT_FOLDER)
    upload_path = os.path.join(upload_folder, session_id)
    output_path = os.path.join(output_folder, session_id)

    if os.path.exists(upload_path) or os.path.exists(output_path):
        while True:
            busy_lease = None
            with _session_lock(upload_folder, session_id):
                busy_lease = _find_busy_session_lease(upload_folder, session_id)
                if busy_lease is None:
                    _remove_first_batch_mappings(upload_folder, upload_path, session_id)
                    shutil.rmtree(upload_path, ignore_errors=True)
                    shutil.rmtree(output_path, ignore_errors=True)
                    _remove_session_locks(upload_folder, session_id)
                    break
            # Release _session_lock before waiting so the active append can acquire it to commit
            if os.path.exists(busy_lease):
                with _file_lock(busy_lease, blocking=True):
                    pass

    with _sessions_lock:
        if session_id in sessions:
            del sessions[session_id]

    logger.info(f'Session {session_id[:8]} cleaned up manually')
    return jsonify({'success': True})


if __name__ == '__main__':
    # Ensure folders exist
    os.makedirs(UPLOAD_FOLDER, exist_ok=True)
    os.makedirs(OUTPUT_FOLDER, exist_ok=True)

    logger.info('Keis ImageCompress starting on http://0.0.0.0:5050')
    logger.info(
        f'Log level: {LOG_LEVEL}, max session: {_format_bytes_limit(MAX_SESSION_BYTES)}, '
        f'max request: {_format_bytes_limit(MAX_CONTENT_LENGTH)}'
    )

    # Security: debug=False to prevent interactive debugger exposure
    app.run(host='0.0.0.0', port=5050, debug=False)
