import base64
import json
import os
import re
import shutil
import subprocess
import time
import zipfile
import yt_dlp
from flask import Flask, render_template, request, send_file, jsonify, after_this_request
from urllib.parse import urlparse, parse_qs
import tempfile

# imageio-ffmpeg bundles an ffmpeg binary that works on serverless
# platforms (Vercel) where ffmpeg is not on the system PATH.
try:
    import imageio_ffmpeg
    FFMPEG_PATH = imageio_ffmpeg.get_ffmpeg_exe()
except Exception:
    FFMPEG_PATH = None

app = Flask(__name__, template_folder='templates')

# Portable across Windows (local dev) and Linux (Vercel functions).
TEMP_BASE = os.path.join(tempfile.gettempdir(), 'video_converter')

# job_id -> {stage, pct, speed, eta, ts} — written by yt-dlp progress hooks,
# read by GET /progress/<job_id> while the download request is in flight.
# Entries older than 10 minutes are purged to prevent memory leak.
PROGRESS = {}

# Maximum file size to serve (bytes). Serverless memory is limited; reject
# anything larger so a single user can't OOM the function.
MAX_FILE_SIZE = 500 * 1024 * 1024  # 500 MB

# Maximum number of concurrent PROGRESS entries before evicting oldest.
MAX_PROGRESS_ENTRIES = 1000


def _evict_stale_progress():
    """Remove PROGRESS entries older than 10 minutes or over the cap."""
    now = time.time()
    stale = [k for k, v in PROGRESS.items() if now - v.get('ts', 0) > 600]
    for k in stale:
        del PROGRESS[k]
    if len(PROGRESS) > MAX_PROGRESS_ENTRIES:
        # Keep only the newest entries
        sorted_keys = sorted(PROGRESS.keys(), key=lambda k: PROGRESS[k].get('ts', 0))
        for k in sorted_keys[: len(PROGRESS) - MAX_PROGRESS_ENTRIES]:
            del PROGRESS[k]


def _cleanup_workdir(workdir):
    """Remove a workdir and all its contents after response is sent."""
    try:
        shutil.rmtree(workdir, ignore_errors=True)
    except OSError:
        pass


def ffmpeg_exe():
    """Return path to ffmpeg binary. Checks system PATH first, then bundled
    imageio-ffmpeg binary. Raises RuntimeError if neither is available so we
    fail fast at request time rather than mid-download."""
    exe = shutil.which('ffmpeg')
    if exe:
        return exe
    if FFMPEG_PATH:
        return FFMPEG_PATH
    raise RuntimeError(
        'ffmpeg is not available on this system. '
        'Install ffmpeg locally, or ensure imageio-ffmpeg is installed '
        'for serverless deployment.'
    )


def _check_ffmpeg_available():
    """Startup validation: confirm ffmpeg is reachable. Logs a clear error
    if not, so the operator knows immediately instead of getting a mid-download
    failure."""
    try:
        ffmpeg_exe()
    except RuntimeError as exc:
        app.logger.warning('FFmpeg check failed: %s', exc)


# Run the check at import time so misconfiguration is caught early.
_check_ffmpeg_available()


def find_downloaded_file(ydl, info):
    """yt-dlp may change the extension when merging - locate the real file.
    Handles both single videos and playlists (e.g. X/Twitter status URLs)."""
    # Single video case
    for d in info.get('requested_downloads') or []:
        if d.get('filepath') and os.path.exists(d['filepath']):
            return d['filepath']
    path = ydl.prepare_filename(info)
    if os.path.exists(path):
        return path
    base = os.path.splitext(path)[0]
    for ext in ('.mp4', '.webm', '.mkv', '.m4a', '.opus', '.mp3'):
        if os.path.exists(base + ext):
            return base + ext

    # Playlist case: check entries (e.g. X/Twitter status with multiple videos)
    if info.get('_type') == 'playlist' and info.get('entries'):
        for entry in info['entries']:
            if not entry:
                continue
            for d in entry.get('requested_downloads') or []:
                if d.get('filepath') and os.path.exists(d['filepath']):
                    return d['filepath']
            # Fallback: try prepare_filename on the entry
            try:
                entry_path = ydl.prepare_filename(entry)
                if os.path.exists(entry_path):
                    return entry_path
                base = os.path.splitext(entry_path)[0]
                for ext in ('.mp4', '.webm', '.mkv', '.m4a', '.opus', '.mp3'):
                    if os.path.exists(base + ext):
                        return base + ext
            except Exception:
                pass
    return None


def probe_streams(path):
    """Return (video_codec or None, audio_codec or None)."""
    try:
        p = subprocess.run([ffmpeg_exe(), '-i', path],
                           capture_output=True, text=True, errors='replace',
                           timeout=30)
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as exc:
        app.logger.warning('ffmpeg probe failed for %s: %s', path, exc)
        return None, None
    v = re.search(r'Video:\s*([a-z0-9_]+)', p.stderr)
    a = re.search(r'Audio:\s*([a-z0-9_]+)', p.stderr)
    return (v.group(1) if v else None), (a.group(1) if a else None)


def video_codec(path):
    """Video codec name (e.g. h264) or None. Kept for tests/back-compat."""
    return probe_streams(path)[0]


def needs_reencode(vcodec, acodec, fmt):
    """Decide whether re-encoding is actually needed.
    - MP4: re-encode only if video codec isn't h264 OR audio isn't aac/mp3.
    - MP3: always re-encode (extraction is different from remuxing).
    """
    if fmt == 'mp3':
        return True
    if vcodec is None:
        return True
    if vcodec != 'h264' and vcodec != 'avc1':
        return True
    if acodec is None:
        return True
    if acodec not in ('aac', 'mp3', 'm4a'):
        return True
    return False


def reencode_to_h264(src):
    """Re-encode to H.264/AAC MP4 so it plays everywhere. Returns new path."""
    base = os.path.splitext(src)[0]
    dst = base + '.h264.mp4'
    subprocess.run([
        ffmpeg_exe(), '-y', '-i', src,
        '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '21',
        '-c:a', 'aac', '-b:a', '192k',
        '-movflags', '+faststart',
        dst
    ], check=True, capture_output=True, timeout=300)
    if os.path.abspath(src) != os.path.abspath(dst):
        os.remove(src)
    return dst


def convert_to_mp3(src, title):
    """Extract audio to MP3 (highest-quality VBR) with an ID3 title tag."""
    dst = os.path.splitext(src)[0] + '.mp3'
    if os.path.abspath(src) == os.path.abspath(dst):
        return src
    subprocess.run([
        ffmpeg_exe(), '-y', '-i', src, '-vn',
        '-c:a', 'libmp3lame', '-q:a', '0',
        '-id3v2_version', '3',
        '-metadata', f'title={title}',
        dst
    ], check=True, capture_output=True, timeout=300)
    os.remove(src)
    return dst


def build_pack(mp4, title):
    """Analysis pack: 480p copy + 1fps frames, zipped with the full MP4.
    Cleans up all temp files after zipping."""
    stem = os.path.splitext(mp4)[0]
    small = stem + '_small.mp4'
    fdir = stem + '_frames'
    zpath = stem + '_pack.zip'
    created_files = [mp4, small, fdir, zpath]
    try:
        subprocess.run([
            ffmpeg_exe(), '-y', '-i', mp4,
            '-vf', 'scale=854:-2', '-c:v', 'libx264',
            '-crf', '28', '-preset', 'veryfast',
            '-c:a', 'aac', '-b:a', '96k',
            small
        ], check=True, capture_output=True, timeout=300)
        os.makedirs(fdir, exist_ok=True)
        subprocess.run([
            ffmpeg_exe(), '-y', '-i', mp4,
            '-vf', 'fps=1', '-q:v', '2',
            os.path.join(fdir, 'f_%03d.jpg')
        ], check=True, capture_output=True, timeout=300)
        with zipfile.ZipFile(zpath, 'w', zipfile.ZIP_DEFLATED) as z:
            z.write(mp4, os.path.basename(mp4))
            z.write(small, os.path.basename(small))
            for name in sorted(os.listdir(fdir)):
                z.write(os.path.join(fdir, name),
                        os.path.join(os.path.basename(fdir), name))
        return zpath
    finally:
        # Clean up intermediate files (keep the zip)
        for f in [small]:
            if os.path.exists(f):
                os.remove(f)
        if os.path.isdir(fdir):
            shutil.rmtree(fdir, ignore_errors=True)


def video_format(max_height=None):
    """yt-dlp format chain; height-capped when a quality is selected.
    Prefers mp4/h264 but falls back gracefully for formats that don't
    have an mp4 variant."""
    h = f'[height<={max_height}]' if max_height else ''
    return (f'bestvideo{h}[ext=mp4][vcodec^=avc1]+bestaudio[ext=m4a]/'
            f'bestvideo{h}[ext=mp4]+bestaudio/'
            f'bestvideo{h}+bestaudio/'
            f'bestvideo{h}/'
            f'best{h}/best')


def policy_info(url):
    """CloudFront signed-URL check. Returns ('expired'|'warn'|'', message)."""
    if 'Policy=' not in url:
        return '', ''
    try:
        qs = parse_qs(urlparse(url).query)
        pol = qs.get('Policy', [None])[0]
        if not pol:
            return '', ''
        pol += '=' * (-len(pol) % 4)
        data = json.loads(base64.urlsafe_b64decode(pol).decode('utf-8', 'ignore'))
        epoch = int(data['Statement'][0]['Condition']['AWS:EpochTime'])
        exp = time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(epoch))
        if epoch < time.time():
            return 'expired', f'Signed link expired at {exp}. Re-export a fresh link.'
        if epoch - time.time() < 1800:
            return 'warn', f'Link expires {exp}'
    except Exception:
        return '', ''
    return '', ''


M3U8_RE = re.compile(
    r'https?://[^\s"\'<>\\]+?\.m3u8(?:\?[^\s"\'<>]*)?', re.I
)


def extract_m3u8(html):
    """Extract signed .m3u8 URLs from a saved page export (Loom flow).
    Returns master playlists first, then regular playlists."""
    urls = []
    for u in M3U8_RE.findall(html):
        u = u.replace('\\u0026', '&').replace('\\&', '&').replace('&amp;', '&')
        u = u.rstrip('.,;')
        if u not in urls:
            urls.append(u)
    urls.sort(key=lambda u: (0 if 'master' in u else 1, len(u)))
    return urls


def _progress_hook(job_id):
    def hook(d):
        st = d.get('status')
        if st == 'downloading':
            entry = {
                'stage': 'download',
                'ts': time.time(),
            }
            total = d.get('total_bytes') or d.get('total_bytes_estimate')
            done = d.get('downloaded_bytes') or 0
            if total:
                entry['pct'] = round(done * 100 / total, 1)
            if d.get('speed'):
                entry['speed'] = (f"{d['speed'] / 1048576:.1f} MB/s"
                                  if d['speed'] >= 1048576
                                  else f"{d['speed'] / 1024:.0f} KB/s")
            if d.get('eta') is not None:
                entry['eta'] = d['eta']
            PROGRESS[job_id] = entry
            _evict_stale_progress()
        elif st in ('finished', 'processing'):
            PROGRESS[job_id] = {'stage': 'processing', 'ts': time.time()}
            _evict_stale_progress()
    return hook


def _base_ydl_opts(workdir, fmt, job_id=None, cookiefile=None):
    """Common yt-dlp options with reliability settings for serverless."""
    opts = {
        'outtmpl': os.path.join(workdir, '%(title)s.%(ext)s'),
        'quiet': True,
        'no_warnings': True,
        # Tell yt-dlp where ffmpeg lives (imageio-ffmpeg bundled binary
        # works on Vercel where ffmpeg is not on system PATH).
        'ffmpeg_location': FFMPEG_PATH,
        # Reliability: prevent hangs on slow/blocked connections
        'socket_timeout': 30,
        'retries': 3,
        'fragment_retries': 3,
        'extractor_retries': 3,
        'file_access_retries': 3,
        # Bypass geo-restrictions and SSL issues where possible
        'geo_bypass': True,
        'nocheckcertificate': True,
        # Send a real user-agent so YouTube doesn't block the request
        'http_headers': {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                          'AppleWebKit/537.36 (KHTML, like Gecko) '
                          'Chrome/120.0.0.0 Safari/537.36',
        },
        # Resilient extractor args for YouTube bot detection
        'extractor_args': {
            'youtube': {
                'player_client': ['android', 'web'],
                'player_skip': ['configs', 'webpage'],
            },
        },
    }
    if cookiefile and os.path.exists(cookiefile):
        opts['cookiefile'] = cookiefile
    if job_id:
        opts['progress_hooks'] = [_progress_hook(job_id)]
    return opts


def do_download(url, fmt, quality, pack, job_id, selected=None,
                cookiefile=None):
    """Run the full pipeline; returns a Flask response or raises ValueError.
    
    Args:
        selected: list of entry indices to download (for playlists). None = first only.
        cookiefile: path to a cookies.txt file for YouTube authentication.
    """
    warnings = []
    state, msg = policy_info(url)
    if state == 'expired':
        raise ValueError(msg)
    if state == 'warn':
        warnings.append(msg)

    workdir = _fresh_workdir()

    # Register cleanup so the workdir is removed after the response is sent.
    @after_this_request
    def remove_workdir(response):
        _cleanup_workdir(workdir)
        return response

    if fmt == 'mp3':
        ydl_opts = _base_ydl_opts(workdir, fmt, job_id, cookiefile)
        ydl_opts.update({
            'format': 'bestaudio[ext=m4a]/bestaudio/best',
        })
    else:
        ydl_opts = _base_ydl_opts(workdir, fmt, job_id, cookiefile)
        ydl_opts.update({
            'format': video_format(None if quality == 'auto' else int(quality)),
            'merge_output_format': 'mp4',
        })

    # Handle playlist selection
    download_url = url
    if selected is not None:
        # Fetch playlist to get selected entry URLs
        with yt_dlp.YoutubeDL({'quiet': True, 'extract_flat': True}) as ydl:
            info = ydl.extract_info(url, download=False)
        if info.get('_type') == 'playlist' and info.get('entries'):
            urls = []
            for idx in selected:
                if 0 <= idx < len(info['entries']) and info['entries'][idx]:
                    entry_url = info['entries'][idx].get('webpage_url')
                    if entry_url:
                        urls.append(entry_url)
            if len(urls) == 1:
                download_url = urls[0]
            elif len(urls) > 1:
                # Multiple: download each and zip
                return download_multiple(urls, fmt, quality, pack, job_id, workdir)

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(download_url, download=True)
        downloaded = find_downloaded_file(ydl, info)

    if not downloaded:
        raise RuntimeError('Download failed — no output file produced.')

    # Enforce file size limit before any processing
    try:
        file_size = os.path.getsize(downloaded)
        if file_size > MAX_FILE_SIZE:
            os.remove(downloaded)
            raise ValueError(
                f'File too large ({file_size / 1024 / 1024:.1f} MB). '
                f'Maximum allowed: {MAX_FILE_SIZE / 1024 / 1024:.0f} MB.'
            )
    except OSError:
        raise RuntimeError('Downloaded file is not accessible.')

    # For playlists, use the first entry's title
    if info.get('_type') == 'playlist' and info.get('entries'):
        first_entry = next((e for e in info['entries'] if e), None)
        title = first_entry.get('title', 'video') if first_entry else 'video'
    else:
        title = info.get('title', 'video')

    if fmt == 'mp3':
        resp = send_file(
            convert_to_mp3(downloaded, title),
            as_attachment=True,
            download_name=f'{title}.mp3',
            mimetype='audio/mpeg'
        )
        if warnings:
            resp.headers['X-Warning'] = ' · '.join(warnings)
        return resp

    vcodec, acodec = probe_streams(downloaded)
    if acodec is None:
        warnings.append('source has no audio track')
    if needs_reencode(vcodec, acodec, fmt):
        final_file = reencode_to_h264(downloaded)
    else:
        final_file = downloaded

    if pack:
        zip_file = build_pack(final_file, title)
        resp = send_file(
            zip_file,
            as_attachment=True,
            download_name=f'{title}_pack.zip',
            mimetype='application/zip'
        )
        if warnings:
            resp.headers['X-Warning'] = ' · '.join(warnings)
        return resp

    resp = send_file(
        final_file,
        as_attachment=True,
        download_name=f'{title}.mp4',
        mimetype='video/mp4'
    )
    if warnings:
        resp.headers['X-Warning'] = ' · '.join(warnings)
    return resp


@app.route('/')
def index():
    return render_template('index.html')


def download_multiple(urls, fmt, quality, pack, job_id, workdir):
    """Download multiple videos and return as ZIP."""
    if fmt == 'mp3':
        ydl_opts = _base_ydl_opts(workdir, fmt, job_id)
        ydl_opts.update({
            'format': 'bestaudio[ext=m4a]/bestaudio/best',
        })
    else:
        ydl_opts = _base_ydl_opts(workdir, fmt, job_id)
        ydl_opts.update({
            'format': video_format(None if quality == 'auto' else int(quality)),
            'merge_output_format': 'mp4',
        })

    downloaded_files = []
    warnings = []

    for i, url in enumerate(urls):
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=True)
                downloaded = find_downloaded_file(ydl, info)
                if downloaded:
                    downloaded_files.append(downloaded)
        except Exception as exc:
            app.logger.warning('Failed to download %s: %s', url, exc)
            warnings.append(f'Failed to download item {i + 1}: {str(exc)}')
            continue

    if not downloaded_files:
        raise RuntimeError('All downloads failed.')

    # Create ZIP
    zip_path = os.path.join(workdir, 'playlist.zip')
    with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as z:
        for f in downloaded_files:
            z.write(f, os.path.basename(f))

    resp = send_file(
        zip_path,
        as_attachment=True,
        download_name='playlist.zip',
        mimetype='application/zip'
    )
    if warnings:
        resp.headers['X-Warning'] = ' · '.join(warnings)
    return resp


@app.route('/progress/<job_id>')
def progress(job_id):
    _evict_stale_progress()
    return jsonify(PROGRESS.get(job_id, {}))


@app.route('/upload', methods=['POST'])
def upload_page():
    """Extract signed .m3u8 URL(s) from a saved page export (Loom flow)."""
    f = request.files.get('page')
    if not f:
        return jsonify({'error': 'No file provided'}), 400
    html = f.read().decode('utf-8', 'ignore')
    urls = extract_m3u8(html)
    if not urls:
        return jsonify({'error': 'No video URLs found in that file. '
                        'Re-export the page after the video starts playing.'}), 400
    return jsonify({'url': urls[0], 'found': len(urls)})


@app.route('/playlist-info', methods=['POST'])
def playlist_info():
    """Extract playlist metadata for UI selection.
    Uses extract_flat=True for speed — only fetches metadata, not full info."""
    data = request.get_json()
    url = data.get('url', '').strip()

    if not url:
        return jsonify({'error': 'No URL provided'}), 400

    try:
        with yt_dlp.YoutubeDL({'quiet': True, 'extract_flat': True}) as ydl:
            info = ydl.extract_info(url, download=False)

        if info.get('_type') != 'playlist' or not info.get('entries'):
            return jsonify({'is_playlist': False})

        entries = []
        for i, entry in enumerate(info['entries']):
            if not entry:
                continue
            entries.append({
                'index': i,
                'id': entry.get('id'),
                'title': entry.get('title', f'Video {i + 1}'),
                'thumbnail': entry.get('thumbnail'),
                'duration': entry.get('duration'),
                'webpage_url': entry.get('webpage_url'),
            })

        return jsonify({
            'is_playlist': True,
            'playlist_title': info.get('title', 'Playlist'),
            'entries': entries,
        })
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/download', methods=['POST'])
def download():
    """Handle download requests.
    
    Accepts either JSON (application/json) or multipart/form-data.
    For multipart, fields: url, format, quality, pack, job_id, selected,
    plus optional 'cookies' file upload.
    """
    # Support both JSON and multipart/form-data
    cookiefile = None
    if request.content_type and 'multipart/form-data' in request.content_type:
        url = request.form.get('url', '').strip()
        fmt = (request.form.get('format') or 'mp4').strip().lower()
        quality = str(request.form.get('quality') or 'auto').strip().lower()
        pack = request.form.get('pack', 'false').strip().lower() == 'true'
        job_id = (request.form.get('job_id') or '').strip()
        selected_raw = request.form.get('selected', None)
        selected = None
        if selected_raw:
            try:
                selected = json.loads(selected_raw)
            except (json.JSONDecodeError, TypeError):
                selected = None
        # Handle cookies file upload - save to temp dir first
        cookie_file = request.files.get('cookies')
        if cookie_file:
            cookiefile = os.path.join(tempfile.gettempdir(), cookie_file.filename)
            cookie_file.save(cookiefile)
    else:
        data = request.get_json()
        url = data.get('url', '').strip()
        fmt = (data.get('format') or 'mp4').strip().lower()
        quality = str(data.get('quality') or 'auto').strip().lower()
        pack = bool(data.get('pack'))
        job_id = (data.get('job_id') or '').strip()
        selected = data.get('selected', None)
        cookiefile = None
    
    if not url:
        return jsonify({'error': 'No URL provided'}), 400
    if fmt not in ('mp4', 'mp3'):
        return jsonify({'error': 'Unsupported format'}), 400
    if quality not in ('auto', '1080', '720', '480'):
        return jsonify({'error': 'Unsupported quality'}), 400

    print(f'[download-start] format={fmt} quality={quality} pack={pack} '
          f'selected={selected} url={url}', flush=True)
    try:
        return do_download(url, fmt, quality, pack, job_id, selected,
                           cookiefile=cookiefile)
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except yt_dlp.utils.DownloadError as e:
        return jsonify({'error': f'Download failed: {str(e)}'}), 500
    except yt_dlp.utils.ExtractorError as e:
        return jsonify({'error': f'Cannot extract video info: {str(e)}'}), 500
    except RuntimeError as e:
        return jsonify({'error': str(e)}), 500
    except Exception as e:
        return jsonify({'error': f'Unexpected error: {str(e)}'}), 500


if __name__ == '__main__':
    # use_reloader=False: the debug reloader restarts mid-request when
    # stdlib modules (e.g. _strptime) are imported lazily during extraction,
    # killing the connection ("Failed to fetch"). threaded=True so a long
    # download doesn't block other requests.
    app.run(debug=True, use_reloader=False, threaded=True)
