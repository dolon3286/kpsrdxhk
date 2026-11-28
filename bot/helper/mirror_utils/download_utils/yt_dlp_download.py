#!/usr/bin/env python3
from importlib.util import find_spec
from os import path as ospath, listdir
from shutil import which
from secrets import token_hex
from subprocess import run as srun
from sys import executable as py_executable
from threading import Lock
from logging import getLogger
from yt_dlp import YoutubeDL, DownloadError
from re import search as re_search

from bot import download_dict_lock, download_dict, non_queued_dl, queue_dict_lock, bot_cache
from bot.helper.telegram_helper.message_utils import sendStatusMessage
from ..status_utils.yt_dlp_download_status import YtDlpDownloadStatus
from bot.helper.mirror_utils.status_utils.queue_status import QueueStatus
from bot.helper.ext_utils.bot_utils import sync_to_async, async_to_sync
from bot.helper.ext_utils.task_manager import is_queued, stop_duplicate_check, limit_checker

LOGGER = getLogger(__name__)
_EJS_LOCK = Lock()
_EJS_CHECKED = False


def _has_supported_js_runtime():
    """Return True if at least one yt-dlp supported JS runtime (deno/node/bun/quickjs) is available."""
    try:
        from yt_dlp.utils._jsruntime import BunJsRuntime, DenoJsRuntime, NodeJsRuntime, QuickJsRuntime
        for cls in (DenoJsRuntime, NodeJsRuntime, BunJsRuntime, QuickJsRuntime):
            info = cls().info
            if info and info.supported:
                return True
    except Exception:
        pass
    try:
        import deno
        if deno.find_deno_bin():
            return True
    except Exception:
        pass
    return False


def ensure_ytdlp_ejs():
    """Ensure yt-dlp-ejs and a supported JS runtime (deno) are available for YouTube EJS challenges."""
    global _EJS_CHECKED
    if _EJS_CHECKED:
        return
    with _EJS_LOCK:
        if _EJS_CHECKED:
            return
        _EJS_CHECKED = True

        missing = []
        if find_spec('yt_dlp_ejs') is None:
            missing.extend(['yt-dlp', 'yt-dlp-ejs'])
        if not _has_supported_js_runtime():
            missing.append('deno')

        if not missing:
            return

        LOGGER.info(f"Installing missing yt-dlp EJS dependencies: {', '.join(missing)}")
        installed = False
        if which('uv'):
            try:
                res = srun(['uv', 'pip', 'install', '--system', '-U', '--prerelease=allow', '-q', *missing], capture_output=True, text=True, timeout=60)
                installed = res.returncode == 0
                if not installed:
                    LOGGER.warning(f"uv install failed ({missing}): {res.stderr.strip()}")
            except Exception as err:
                LOGGER.warning(f"Error running uv for yt-dlp EJS ({missing}): {err}")
        if not installed:
            try:
                res = srun([py_executable, '-m', 'pip', 'install', '--no-cache-dir', '-U', '--pre', '--retries', '1', '-q', *missing], capture_output=True, text=True, timeout=60)
                if res.returncode != 0:
                    LOGGER.warning(f"Failed to install yt-dlp EJS dependencies ({missing}): {res.stderr.strip()}")
                    return
            except Exception as err:
                LOGGER.warning(f"Error installing yt-dlp EJS dependencies ({missing}): {err}")
                return

        if find_spec('yt_dlp_ejs') is not None:
            try:
                import yt_dlp.dependencies as ytdlp_deps
                import yt_dlp.extractor.youtube.jsc._builtin.ejs as ytdlp_ejs_mod
                import yt_dlp_ejs
                import yt_dlp_ejs.yt.solver

                ytdlp_deps.yt_dlp_ejs = yt_dlp_ejs
                ytdlp_ejs_mod._has_ejs = yt_dlp_ejs
                ytdlp_ejs_mod.yt_dlp_ejs = yt_dlp_ejs
            except Exception as err:
                LOGGER.warning(f"Installed yt-dlp-ejs but could not refresh in-memory module: {err}")


def _get_js_runtimes_option():
    """Build yt-dlp js_runtimes config enabling deno, node, bun, and quickjs."""
    runtimes = {}
    deno_cfg = {}
    try:
        import deno
        if deno_bin := deno.find_deno_bin():
            deno_cfg = {'path': deno_bin}
    except Exception:
        pass

    try:
        from yt_dlp.YoutubeDL import supported_js_runtimes
        supported = supported_js_runtimes.value.keys()
    except Exception:
        supported = ('deno', 'node', 'bun', 'quickjs')

    for rt in ('deno', 'node', 'bun', 'quickjs'):
        if rt in supported:
            runtimes[rt] = deno_cfg if rt == 'deno' else {}
    return runtimes


def resolve_impersonate_target(target_str="chrome"):
    """Return an ImpersonateTarget only if an available request handler supports it."""
    if not target_str:
        return None
    try:
        import yt_dlp.networking  # noqa: F401
        from yt_dlp.networking.common import _REQUEST_HANDLERS
        from yt_dlp.networking.impersonate import ImpersonateRequestHandler, ImpersonateTarget

        target = target_str if isinstance(target_str, ImpersonateTarget) else ImpersonateTarget.from_str(str(target_str))
        for rh in _REQUEST_HANDLERS.values():
            if issubclass(rh, ImpersonateRequestHandler) and any(target in st for st in rh.supported_targets):
                return target
    except Exception:
        pass
    return None


def get_cookie_file(user_dict):
    if not user_dict.get("USE_DEFAULT_COOKIE", False):
        usr_cookie = user_dict.get("USER_COOKIE_FILE", "")
        if usr_cookie and ospath.exists(usr_cookie):
            return usr_cookie
    return "cookies.txt"


def is_youtube_url(link):
    return bool(link and re_search(r'(?:youtube\.com|youtu\.be|music\.youtube\.com)', link))


def should_retry_tv_js_variant(link, error, options):
    if not is_youtube_url(link):
        return False
    ext_args = options.get('extractor_args') or {}
    if 'youtube' in ext_args:
        return False
    err = str(error).lower()
    return (
        'requested format is not available' in err
        or 'addonisposecallback' in err
        or 'addondisposecallback' in err
        or 'only images are available' in err
        or 'no video formats found' in err
    )


def with_tv_js_variant(options):
    new_opts = dict(options)
    ext_args = dict(new_opts.get('extractor_args') or {})
    ext_args['youtube'] = {'player_js_variant': ['tv']}
    new_opts['extractor_args'] = ext_args
    return new_opts


def get_base_ytdlp_options(cookiefile="cookies.txt"):
    ensure_ytdlp_ejs()

    ffmpeg_bin = bot_cache.get('pkgs', ['', '', 'ffmpeg'])[2] if len(bot_cache.get('pkgs', [])) > 2 else 'ffmpeg'
    ffmpeg_location = which(ffmpeg_bin) or which('ffmpeg') or f"/bin/{ffmpeg_bin}"

    options = {
        'usenetrc': True,
        'allow_multiple_video_streams': True,
        'allow_multiple_audio_streams': True,
        'noprogress': True,
        'allow_playlist_files': True,
        'overwrites': True,
        'writethumbnail': True,
        'trim_file_name': 220,
        'ffmpeg_location': ffmpeg_location,
        'fragment_retries': 10,
        'retries': 10,
        'retry_sleep_functions': {'http': lambda n: 3,
                                  'fragment': lambda n: 3,
                                  'file_access': lambda n: 3,
                                  'extractor': lambda n: 3}
    }

    if js_runtimes := _get_js_runtimes_option():
        options['js_runtimes'] = js_runtimes

    try:
        from yt_dlp.YoutubeDL import supported_remote_components
        if supported_remote := [rc for rc in ('ejs:github', 'ejs:npm') if rc in supported_remote_components.value]:
            options['remote_components'] = supported_remote
    except Exception:
        pass

    if cookiefile and ospath.isfile(cookiefile) and ospath.getsize(cookiefile) > 0:
        options['cookiefile'] = cookiefile

    return options

class MyLogger:
    def __init__(self, obj):
        self.obj = obj

    def debug(self, msg):
        # Hack to fix changing extension
        if not self.obj.is_playlist:
            if match := re_search(r'.Merger..Merging formats into..(.*?).$', msg) or \
                    re_search(r'.ExtractAudio..Destination..(.*?)$', msg):
                LOGGER.info(msg)
                newname = match.group(1)
                newname = newname.rsplit("/", 1)[-1]
                self.obj.name = newname

    @staticmethod
    def warning(msg):
        LOGGER.warning(msg)

    @staticmethod
    def error(msg):
        if msg != "ERROR: Cancelling...":
            LOGGER.error(msg)

class YoutubeDLHelper:
    def __init__(self, listener):
        self.__last_downloaded = 0
        self.__size = 0
        self.__progress = 0
        self.__downloaded_bytes = 0
        self.__download_speed = 0
        self.__eta = '-'
        self.__listener = listener
        self.__gid = ''
        self.__is_cancelled = False
        self.__downloading = False
        self.__ext = ''
        self.name = ''
        self.is_playlist = False
        self.playlist_count = 0
        self.keep_thumb = False
        
        # User Cookie Implementation from custom repo
        user_dict = getattr(self.__listener, 'user_dict', {})
        cookie_to_use = get_cookie_file(user_dict)

        self.opts = get_base_ytdlp_options(cookie_to_use)
        self.opts.update({'progress_hooks': [self.__onDownloadProgress],
                          'logger': MyLogger(self)})

    @property
    def download_speed(self):
        return self.__download_speed

    @property
    def downloaded_bytes(self):
        return self.__downloaded_bytes

    @property
    def size(self):
        return self.__size

    @property
    def progress(self):
        return self.__progress

    @property
    def eta(self):
        return self.__eta

    def __onDownloadProgress(self, d):
        self.__downloading = True
        if self.__is_cancelled:
            raise ValueError("Cancelling...")
        if d['status'] == "finished":
            if self.is_playlist:
                self.__last_downloaded = 0
        elif d['status'] == "downloading":
            self.__download_speed = d['speed'] or 0
            if self.is_playlist:
                downloadedBytes = d['downloaded_bytes'] or 0
                chunk_size = downloadedBytes - self.__last_downloaded
                self.__last_downloaded = downloadedBytes
                self.__downloaded_bytes += chunk_size
            else:
                if d.get('total_bytes'):
                    self.__size = d['total_bytes'] or 0
                elif d.get('total_bytes_estimate'):
                    self.__size = d['total_bytes_estimate'] or 0
                self.__downloaded_bytes = d['downloaded_bytes'] or 0
                self.__eta = d.get('eta', '-') or '-'
            try:
                self.__progress = (self.__downloaded_bytes / self.__size) * 100
            except:
                pass

    async def __onDownloadStart(self, from_queue=False):
        async with download_dict_lock:
            download_dict[self.__listener.uid] = YtDlpDownloadStatus(
                self, self.__listener, self.__gid)
        if not from_queue:
            await self.__listener.onDownloadStart()
            await sendStatusMessage(self.__listener.message)

    def __onDownloadError(self, error):
        self.__is_cancelled = True
        async_to_sync(self.__listener.onDownloadError, error)

    def extractMetaData(self, link, name):
        if link.startswith(('rtmp', 'mms', 'rstp', 'rtmps')):
            self.opts['external_downloader'] = 'ffmpeg'
        try:
            with YoutubeDL(self.opts) as ydl:
                result = ydl.extract_info(link, download=False)
                if result is None:
                    raise ValueError('Info result is None')
        except Exception as e:
            if should_retry_tv_js_variant(link, e, self.opts):
                LOGGER.warning(f"Retrying YouTube metadata extraction with player_js_variant=tv due to: {e}")
                self.opts = with_tv_js_variant(self.opts)
                try:
                    with YoutubeDL(self.opts) as ydl:
                        result = ydl.extract_info(link, download=False)
                        if result is None:
                            raise ValueError('Info result is None')
                except Exception as retry_err:
                    return self.__onDownloadError(str(retry_err))
            else:
                return self.__onDownloadError(str(e))

        with YoutubeDL(self.opts) as ydl:
            if self.is_playlist:
                self.playlist_count = result.get('playlist_count', 0)
            if 'entries' in result:
                self.name = name
                for entry in result['entries']:
                    if not entry:
                        continue
                    if entry.get('ext') == 'unknown_video':
                        entry['ext'] = 'mp4'
                    if 'filesize_approx' in entry:
                        self.__size += entry.get('filesize_approx', 0) or 0
                    elif 'filesize' in entry:
                        self.__size += entry.get('filesize', 0) or 0
                    if not self.name:
                        outtmpl_ = '%(series,playlist_title,channel)s%(season_number& |)s%(season_number&S|)s%(season_number|)02d.%(ext)s'
                        self.name, ext = ospath.splitext(
                            ydl.prepare_filename(entry, outtmpl=outtmpl_))
                        if not self.__ext:
                            self.__ext = ext
            else:
                if result.get('ext') == 'unknown_video':
                    result['ext'] = 'mp4'
                outtmpl_ = '%(title,fulltitle,alt_title)s%(season_number& |)s%(season_number&S|)s%(season_number|)02d%(episode_number&E|)s%(episode_number|)02d%(height& |)s%(height|)s%(height&p|)s%(fps|)s%(fps&fps|)s%(tbr& |)s%(tbr|)d.%(ext)s'
                realName = ydl.prepare_filename(result, outtmpl=outtmpl_)
                ext = ospath.splitext(realName)[-1]
                self.name = f"{name}{ext}" if name else realName
                if not self.__ext:
                    self.__ext = ext
                if result.get('filesize'):
                    self.__size = result['filesize'] or 0
                elif result.get('filesize_approx'):
                    self.__size = result['filesize_approx'] or 0

    @staticmethod
    def __is_embed_thumbnail_error(error):
        error = str(error).lower()
        return (
            ("postprocessing" in error and "embed" in error and "thumbnail" in error)
            or "unable to embed using ffprobe & ffmpeg" in error
        )

    def __download(self, link, path):
        try:
            with YoutubeDL(self.opts) as ydl:
                try:
                    ydl.download([link])
                except DownloadError as e:
                    if self.__is_cancelled:
                        return
                    if self.__is_embed_thumbnail_error(e):
                        LOGGER.warning(f"Ignoring failed yt-dlp thumbnail embedding after download: {e}")
                    elif should_retry_tv_js_variant(link, e, self.opts):
                        LOGGER.warning(f"Retrying YouTube download with player_js_variant=tv due to: {e}")
                        self.opts = with_tv_js_variant(self.opts)
                        try:
                            with YoutubeDL(self.opts) as retry_ydl:
                                retry_ydl.download([link])
                        except DownloadError as retry_err:
                            if not self.__is_cancelled:
                                if self.__is_embed_thumbnail_error(retry_err):
                                    LOGGER.warning(f"Ignoring failed yt-dlp thumbnail embedding after download: {retry_err}")
                                else:
                                    self.__onDownloadError(str(retry_err))
                                    return
                            else:
                                return
                    else:
                        self.__onDownloadError(str(e))
                        return
            
            if self.is_playlist and (not ospath.exists(path) or len(listdir(path)) == 0):
                self.__onDownloadError(
                    "No video available to download from this playlist. Check logs for more details")
                return
            if self.__is_cancelled:
                raise ValueError
            async_to_sync(self.__listener.onDownloadComplete)
        except ValueError:
            self.__onDownloadError("Download Stopped by User!")
        except Exception as e:
            if not self.__is_cancelled:
                self.__onDownloadError(str(e))

    async def add_download(self, link, path, name, qual, playlist, options):
        if playlist:
            self.opts['ignoreerrors'] = True
            self.is_playlist = True

        self.__gid = token_hex(5)
        await self.__onDownloadStart()

        self.opts['postprocessors'] = [{'add_chapters': True, 'add_infojson': 'if_exists', 'add_metadata': True, 'key': 'FFmpegMetadata'}]

        if qual.startswith('ba/b-'):
            audio_info = qual.split('-')
            qual = audio_info[0]
            audio_format = audio_info[1]
            rate = audio_info[2]
            self.opts['postprocessors'].append({'key': 'FFmpegExtractAudio', 'preferredcodec': audio_format, 'preferredquality': rate})
            if audio_format == 'vorbis':
                self.__ext = '.ogg'
            elif audio_format == 'alac':
                self.__ext = '.m4a'
            else:
                self.__ext = f'.{audio_format}'

        if not getattr(self.__listener, 'isLeech', False) or getattr(self.__listener, 'thumbnail_layout', False):
            self.opts['writethumbnail'] = False

        if options:
            self.__set_options(options)
            
        self.opts['format'] = qual

        await sync_to_async(self.extractMetaData, link, name)
        if self.__is_cancelled:
            return

        base_name, ext = ospath.splitext(self.name)
        trim_name = self.name if self.is_playlist else base_name
        if len(trim_name.encode()) > 200:
            self.name = self.name[:200] if self.is_playlist else f'{base_name[:200]}{ext}'
            base_name = ospath.splitext(self.name)[0]

        start_path = path if self.keep_thumb else f"{path}/yt-dlp-thumb"

        if self.is_playlist:
            self.opts['outtmpl'] = {'default': f"{path}/{self.name}/%(title,fulltitle,alt_title)s%(season_number& |)s%(season_number&S|)s%(season_number|)02d%(episode_number&E|)s%(episode_number|)02d%(height& |)s%(height|)s%(height&p|)s%(fps|)s%(fps&fps|)s%(tbr& |)s%(tbr|)d.%(ext)s",
                                    'thumbnail': f"{start_path}/%(title,fulltitle,alt_title)s%(season_number& |)s%(season_number&S|)s%(season_number|)02d%(episode_number&E|)s%(episode_number|)02d%(height& |)s%(height|)s%(height&p|)s%(fps|)s%(fps&fps|)s%(tbr& |)s%(tbr|)d.%(ext)s"}
        elif 'download_ranges' in self.opts:
            self.opts['outtmpl'] = {'default': f"{path}/{base_name}/%(section_number|)s%(section_number&.|)s%(section_title|)s%(section_title&-|)s%(title,fulltitle,alt_title)s %(section_start)s to %(section_end)s.%(ext)s",
                                    'thumbnail': f"{start_path}/%(section_number|)s%(section_number&.|)s%(section_title|)s%(section_title&-|)s%(title,fulltitle,alt_title)s %(section_start)s to %(section_end)s.%(ext)s"}
        elif any(key in options for key in ['writedescription', 'writeinfojson', 'writeannotations', 'writedesktoplink', 'writewebloclink', 'writeurllink', 'writesubtitles', 'writeautomaticsub', 'write_all_thumbnails']):
            self.opts['outtmpl'] = {'default': f"{path}/{base_name}/{self.name}",
                                    'thumbnail': f"{start_path}/{base_name}.%(ext)s"}
        else:
            self.opts['outtmpl'] = {'default': f"{path}/{self.name}",
                                    'thumbnail': f"{start_path}/{base_name}.%(ext)s"}

        if qual.startswith('ba/b'):
            self.name = f'{base_name}{self.__ext}'

        if self.opts.get('writethumbnail'):
            self.opts['postprocessors'].append(
                {'format': 'jpg', 'key': 'FFmpegThumbnailsConvertor', 'when': 'before_dl'})
                
        if self.__ext in ['.mp3', '.mkv', '.mka', '.ogg', '.opus', '.flac', '.m4a', '.mp4', '.mov', '.m4v']:
            self.opts['postprocessors'].append(
                {'already_have_thumbnail': self.opts.get('writethumbnail', False), 'key': 'EmbedThumbnail'})

        msg, button = await stop_duplicate_check(self.name, self.__listener)
        if msg:
            await self.__listener.onDownloadError(msg, button)
            return
        if limit_exceeded := await limit_checker(self.__size, self.__listener, isYtdlp=True, isPlayList=self.playlist_count):
            await self.__listener.onDownloadError(limit_exceeded)
            return
        added_to_queue, event = await is_queued(self.__listener.uid)
        if added_to_queue:
            LOGGER.info(f"Added to Queue/Download: {self.name}")
            async with download_dict_lock:
                download_dict[self.__listener.uid] = QueueStatus(
                    self.name, self.__size, self.__gid, self.__listener, 'dl')
            await event.wait()
            async with download_dict_lock:
                if self.__listener.uid not in download_dict:
                    return
            LOGGER.info(f'Start Queued Download from YT_DLP: {self.name}')
            await self.__onDownloadStart(True)
        else:
            LOGGER.info(f'Download with YT_DLP: {self.name}')

        async with queue_dict_lock:
            non_queued_dl.add(self.__listener.uid)

        await sync_to_async(self.__download, link, path)

    async def cancel_download(self):
        self.__is_cancelled = True
        LOGGER.info(f"Cancelling Download: {self.name}")
        if not self.__downloading:
            await self.__listener.onDownloadError("Download Cancelled by User!")

    def __set_options(self, options):
        options = options.split('|')
        for opt in options:
            if not opt or ':' not in opt:
                continue
            key, value = map(str.strip, opt.split(':', 1))
            if key == 'format' and value.startswith('ba/b-'):
                continue
            if value.startswith('^'):
                if '.' in value or value == '^inf':
                    value = float(value.split('^', 1)[1])
                else:
                    value = int(value.split('^', 1)[1])
            elif value.lower() == 'true':
                value = True
            elif value.lower() == 'false':
                value = False
            elif value.startswith(('{', '[', '(')) and value.endswith(('}', ']', ')')):
                value = eval(value)

            if key == 'impersonate':
                if target := resolve_impersonate_target(value):
                    self.opts[key] = target
                else:
                    LOGGER.warning(f"Ignoring unavailable yt-dlp impersonate target: {value}")
            elif key == 'postprocessors':
                if isinstance(value, list):
                    self.opts[key].extend(tuple(value))
                elif isinstance(value, dict):
                    self.opts[key].append(value)
            elif key == 'download_ranges':
                if isinstance(value, list):
                    self.opts[key] = lambda info, ytdl, v=value: v
            else:
                if key == 'writethumbnail' and value is True:
                    self.keep_thumb = True
                self.opts[key] = value
