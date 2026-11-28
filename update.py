from importlib.util import find_spec
from logging import FileHandler, StreamHandler, INFO, basicConfig, error as log_error, info as log_info
from os import path as ospath, environ, remove
from shutil import which
from subprocess import run as srun, call as scall
from sys import executable as py_executable
from pkg_resources import working_set
from requests import get as rget
from dotenv import load_dotenv, dotenv_values
from pymongo import MongoClient

if ospath.exists('log.txt'):
    with open('log.txt', 'r+') as f:
        f.truncate(0)

if ospath.exists('rlog.txt'):
    remove('rlog.txt')

basicConfig(format="[%(asctime)s] [%(levelname)s] - %(message)s",
            datefmt="%d-%b-%y %I:%M:%S %p",
            handlers=[FileHandler('log.txt'), StreamHandler()],
            level=INFO)

load_dotenv('config.env', override=True)

try:
    if bool(environ.get('_____REMOVE_THIS_LINE_____')):
        log_error('The README.md file there to be read! Exiting now!')
        exit()
except:
    pass

BOT_TOKEN = environ.get('BOT_TOKEN', '')
if len(BOT_TOKEN) == 0:
    log_error("BOT_TOKEN variable is missing! Exiting now")
    exit(1)

bot_id = BOT_TOKEN.split(':', 1)[0]

DATABASE_URL = environ.get('DATABASE_URL', '')
if len(DATABASE_URL) == 0:
    DATABASE_URL = None

if DATABASE_URL is not None:
    conn = MongoClient(DATABASE_URL)
    db = conn.kpsmlx
    old_config = db.settings.deployConfig.find_one({'_id': bot_id})
    config_dict = db.settings.config.find_one({'_id': bot_id})
    if old_config is not None:
        del old_config['_id']
    if (old_config is not None and old_config == dict(dotenv_values('config.env')) or old_config is None) \
            and config_dict is not None:
        environ['UPSTREAM_REPO'] = config_dict['UPSTREAM_REPO']
        environ['UPSTREAM_BRANCH'] = config_dict['UPSTREAM_BRANCH']
        environ['UPGRADE_PACKAGES'] = config_dict.get('UPDATE_PACKAGES', 'False')
    conn.close()

UPGRADE_PACKAGES = environ.get('UPGRADE_PACKAGES', 'False') 
if UPGRADE_PACKAGES.lower() == 'true':
    packages = [dist.project_name for dist in working_set]
    scall("uv pip install --system " + ' '.join(packages), shell=True)

UPSTREAM_REPO = environ.get('UPSTREAM_REPO', '')
if len(UPSTREAM_REPO) == 0:
    UPSTREAM_REPO = "https://github.com/Tamilupdates/KPSML-X"

UPSTREAM_BRANCH = environ.get('UPSTREAM_BRANCH', '')
if len(UPSTREAM_BRANCH) == 0:
    UPSTREAM_BRANCH = 'kpsmlx'

if UPSTREAM_REPO is not None:
    if ospath.exists('.git'):
        srun(["rm", "-rf", ".git"])

    update = srun([f"git init -q \
                     && git config --global user.email kpstorrent@gmail.com \
                     && git config --global user.name kpsbots \
                     && git add . \
                     && git commit -sm update -q \
                     && git remote add origin {UPSTREAM_REPO} \
                     && git fetch origin -q \
                     && git reset --hard origin/{UPSTREAM_BRANCH} -q"], shell=True)

    repo = UPSTREAM_REPO.split('/')
    UPSTREAM_REPO = f"https://github.com/{repo[-2]}/{repo[-1]}"
    if update.returncode == 0:
        log_info('Successfully updated with latest commits !!')
    else:
        log_error('Something went Wrong ! Retry or Ask Support !')
    log_info(f'UPSTREAM_REPO: {UPSTREAM_REPO} | UPSTREAM_BRANCH: {UPSTREAM_BRANCH}')

# Ensure yt-dlp-ejs and a supported JS runtime (deno) are installed for YouTube EJS challenges
def _has_js_runtime():
    try:
        from yt_dlp.utils._jsruntime import BunJsRuntime, DenoJsRuntime, NodeJsRuntime, QuickJsRuntime
        for cls in (DenoJsRuntime, NodeJsRuntime, BunJsRuntime, QuickJsRuntime):
            info = cls().info
            if info and info.supported:
                return True
    except Exception:
        pass
    return find_spec('deno') is not None


ejs_upgrade_pkgs = ['yt-dlp', 'yt-dlp-ejs']
if not _has_js_runtime():
    ejs_upgrade_pkgs.append('deno')
log_info(f"Ensuring latest yt-dlp EJS dependencies: {', '.join(ejs_upgrade_pkgs)}")
upgraded = False
if which('uv'):
    res = srun(['uv', 'pip', 'install', '--system', '-U', '--prerelease=allow', '-q', *ejs_upgrade_pkgs], timeout=90)
    upgraded = res.returncode == 0
if not upgraded:
    srun([py_executable, '-m', 'pip', 'install', '--no-cache-dir', '-U', '--pre', '--retries', '1', '-q', *ejs_upgrade_pkgs], timeout=90)