from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException, BackgroundTasks, Request
from fastapi.responses import StreamingResponse, FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from typing import List, Dict, Any, Optional, AsyncGenerator, Awaitable, Callable, Tuple, Set
from urllib.parse import urlparse
import os
import asyncio
import json
import logging
import subprocess
import sys
import re
import uuid
import time
import httpx
from asyncio.subprocess import Process

logger = logging.getLogger('klipperfleet')

# Ensure the backend package directory is first on sys.path so local module
# imports (kconfig_manager, build_manager, etc.) work whether uvicorn
# imports this as 'backend.main' or the module is run interactively.
sys.path.insert(0, os.path.dirname(__file__))
try:
    # Use package-qualified imports so uvicorn can import when run as a module
    from backend.kconfig_manager import KconfigManager
    from backend.build_manager import BuildManager
    from backend.flash_manager import FlashManager
    from backend.fleet_manager import FleetManager
except Exception:
    # Fallback to local imports for interactive runs
    from kconfig_manager import KconfigManager
    from build_manager import BuildManager
    from flash_manager import FlashManager
    from fleet_manager import FleetManager


async def _startup_heals() -> None:
    """Self-healing steps that must not delay the first request.

    These run off the startup path because uvicorn does not accept connections
    until lifespan startup returns: the vendor download alone can hold the port
    closed for minutes on a slow or filtered network, which reads as "the
    service is broken" right after an install.
    """
    # First: a flash cut short by a crash or power loss left Klipper stopped.
    # Not if one is running already, which owns the record now.
    if _hardware_busy is None:
        try:
            message, _ = await _restore_services()
            if message:
                logger.warning('Recovered services: %s', message.strip())
        except Exception:
            logger.exception('Could not restore services after a crash')

    for heal in (
        _migrate_moonraker_conf,
        _ensure_mainsail_shim,
        _ensure_navi_entry,
        _ensure_sudoers,
        _ensure_vendor_assets,
        flash_mgr.refresh_beacon_path,
    ):
        try:
            await heal()
        except Exception:
            logger.debug('Startup heal %s failed', heal.__name__, exc_info=True)

    # Mainsail wipes its web root on every self-update, which can happen while we
    # run: keep re-checking the shim so the sidebar tab does not wait for our restart.
    while True:
        await asyncio.sleep(60)
        await _ensure_mainsail_shim()


@asynccontextmanager
async def lifespan(application: FastAPI):
    """Startup / shutdown hooks for KlipperFleet."""
    heals = asyncio.create_task(_startup_heals())
    yield
    heals.cancel()
    await _finish_background_tasks()


app = FastAPI(
    title='KlipperFleet API', version='1.6.3-alpha', lifespan=lifespan
)


@app.middleware('http')
async def require_csrf_header(request: Request, call_next):
    """Reject writes that do not carry the X-KlipperFleet header.

    POST-only was not enough: any page the user has open can send a no-cors
    POST with a query string or a raw body (backup import wrote fleet.json,
    whose custom_make_command then ran through bash -c). A custom header
    forces a CORS preflight, and with no CORS middleware that preflight fails,
    so only same-origin pages (the UI, behind any proxy) can set it.
    """
    if request.method not in ('GET', 'HEAD', 'OPTIONS') and (
        request.headers.get('x-klipperfleet') != '1'
    ):
        return JSONResponse(
            status_code=403, content={'detail': 'Missing X-KlipperFleet header'}
        )
    return await call_next(request)

# Configuration
KLIPPER_DIR: str = os.path.abspath(
    os.path.expanduser(os.getenv('KLIPPER_DIR', '~/klipper'))
)
KATAPULT_DIR: str = os.path.abspath(
    os.path.expanduser(os.getenv('KATAPULT_DIR', '~/katapult'))
)
DATA_DIR: str = os.path.abspath(
    os.path.expanduser(
        os.getenv('DATA_DIR', '~/printer_data/config/klipperfleet')
    )
)
PROFILES_DIR: str = os.path.join(DATA_DIR, 'profiles')
ARTIFACTS_DIR: str = os.path.join(DATA_DIR, 'artifacts')


def _detect_firmware_name(firmware_dir: str) -> str:
    """Detects whether the firmware directory contains Klipper or a fork (e.g. Kalico).

    Kalico clones into ~/klipper so we can't rely on directory name.
    Detection order:
    1. klippy/__init__.py APP_NAME (most reliable, Kalico sets APP_NAME = "Kalico")
    2. Git remote URL (contains 'kalico')
    3. Default to 'Klipper'
    """
    # Check klippy/__init__.py for APP_NAME
    klippy_init: str = os.path.join(firmware_dir, 'klippy', '__init__.py')
    if os.path.exists(klippy_init):
        try:
            with open(klippy_init, 'r') as f:
                for line in f:
                    if line.strip().startswith('APP_NAME'):
                        if 'kalico' in line.lower():
                            return 'Kalico'
                        break
        except Exception:
            pass
    # Check git remote as a fallback
    try:
        result = subprocess.run(
            ['git', 'remote', 'get-url', 'origin'],
            cwd=firmware_dir,
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode == 0 and 'kalico' in result.stdout.strip().lower():
            return 'Kalico'
    except Exception:
        pass
    return 'Klipper'


FIRMWARE_NAME: str = _detect_firmware_name(KLIPPER_DIR)

# Ensure directories exist
os.makedirs(PROFILES_DIR, exist_ok=True)
os.makedirs(ARTIFACTS_DIR, exist_ok=True)

kconfig_mgr = KconfigManager(KLIPPER_DIR)
build_mgr = BuildManager(KLIPPER_DIR, ARTIFACTS_DIR)
flash_mgr = FlashManager(KLIPPER_DIR, KATAPULT_DIR)
fleet_mgr = FleetManager(DATA_DIR)

# Beacon remote version cache (3600s TTL: firmware files change very rarely)
_beacon_remote_version_cache: Optional[str] = None
_beacon_remote_version_ts: float = 0.0
_beacon_remote_version_ttl_s: float = 3600.0


def _reset_beacon_cache() -> None:
    """Reset beacon caches. Used for test isolation."""
    global _beacon_remote_version_cache, _beacon_remote_version_ts
    _beacon_remote_version_cache = None
    _beacon_remote_version_ts = 0.0


async def _migrate_moonraker_conf() -> None:
    """Ensure moonraker.conf has declarative dependency lines on every startup."""
    repo_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    conf_path = os.path.expanduser('~/printer_data/config/moonraker.conf')
    try:
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            'setup_moonraker',
            os.path.join(repo_dir, 'install_scripts', 'setup_moonraker.py'),
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        if mod.migrate_moonraker_conf(conf_path, repo_dir):
            logger.info(
                'Migrated moonraker.conf — added virtualenv/requirements/system_dependencies. '
                'Moonraker will pick up the changes on its next restart.'
            )
    except Exception:
        logger.debug(
            'moonraker.conf migration check skipped (non-fatal)', exc_info=True
        )


async def _ensure_mainsail_shim() -> None:
    """Redeploy the /printer-klipperfleet.html redirect shim into Mainsail's web root.

    The shim lives inside Mainsail's own directory, which Mainsail wipes on every
    self-update — while the navi.json entry pointing at it survives. Without this,
    the sidebar link falls through to Mainsail's SPA router and just reloads
    Mainsail. install.sh only runs on install, so we re-heal it on every startup.

    Deployed as printer-klipperfleet.html: the name must start with "printer" (no slash
    after it) so Mainsail's PWA service worker denylist lets the navigation
    reach nginx over HTTPS instead of serving Mainsail's SPA (issue #39).
    """
    repo_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    src = os.path.join(repo_dir, 'install_scripts', 'klipperfleet.html')
    mainsail_root = os.path.expanduser('~/mainsail')
    dst = os.path.join(mainsail_root, 'printer-klipperfleet.html')
    try:
        if not os.path.isdir(mainsail_root):
            return  # Mainsail not installed here; nothing to heal.
        want = open(src, encoding='utf-8').read()
        have = open(dst, encoding='utf-8').read() if os.path.isfile(dst) else None
        if want != have:
            with open(dst, 'w', encoding='utf-8') as f:
                f.write(want)
            os.chmod(dst, 0o644)
            logger.info('Redeployed KlipperFleet redirect shim into Mainsail web root.')
        # Updates applied through Moonraker never run install.sh, so clearing the
        # pre-#39 shim there is not enough: without this, every install upgraded
        # from the sidebar keeps an orphan navi.json no longer points at.
        legacy = os.path.join(mainsail_root, 'klipperfleet.html')
        if os.path.isfile(legacy):
            os.unlink(legacy)
            logger.info('Removed the pre-#39 KlipperFleet redirect shim.')
    except Exception:
        logger.debug('Mainsail shim heal skipped (non-fatal)', exc_info=True)


async def _ensure_navi_entry() -> None:
    """Keep the Mainsail sidebar entry pointing at the current shim path.

    navi.json lives in printer_data/config/.theme and is only written by
    install.sh, so updates applied through Moonraker's update manager never
    refresh the href. Re-run the idempotent navi setup whenever the entry is
    missing or points at an old shim path.
    """
    mainsail_root = os.path.expanduser('~/mainsail')
    navi = os.path.expanduser('~/printer_data/config/.theme/navi.json')
    try:
        if not os.path.isdir(mainsail_root):
            return  # Mainsail not installed here; nothing to heal.
        try:
            with open(navi, encoding='utf-8') as f:
                entries = json.load(f)
            if any(
                isinstance(e, dict) and e.get('href') == '/printer-klipperfleet.html'
                for e in entries
            ):
                return
        except (OSError, ValueError):
            pass
        repo_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        script = os.path.join(
            repo_dir, 'install_scripts', 'setup_mainsail_navi.py'
        )
        os.makedirs(os.path.dirname(navi), exist_ok=True)
        proc = await asyncio.create_subprocess_exec(
            sys.executable, script, navi,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await proc.wait()
        if proc.returncode == 0:
            logger.info('Healed Mainsail navi.json sidebar entry.')
    except Exception:
        logger.debug('Mainsail navi heal skipped (non-fatal)', exc_info=True)


async def _ensure_sudoers() -> None:
    """Create the sudoers file if missing (handles upgrades from versions that didn't ship it)."""
    if os.path.isfile('/etc/sudoers.d/klipperfleet'):
        return
    repo_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    script = os.path.join(repo_dir, 'install_scripts', 'setup_sudoers.py')
    user = os.environ.get('USER') or os.environ.get('LOGNAME') or 'pi'
    try:
        proc = await asyncio.create_subprocess_exec(
            'sudo',
            'python3',
            script,
            user,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await proc.communicate()
        if proc.returncode == 0:
            logger.info(
                'Sudoers file was missing — created via setup_sudoers.py.'
            )
        else:
            logger.warning(
                f'Failed to create sudoers file (rc={proc.returncode}): {stderr.decode().strip()}'
            )
    except Exception:
        logger.debug('Sudoers self-heal skipped (non-fatal)', exc_info=True)


async def _ensure_vendor_assets() -> None:
    """Download vendor assets on first boot if missing.

    Uses unpkg.com so Pi-hole rules that block cdnjs.cloudflare.com don't
    interfere. Files land in ui/vendor/ which is gitignored.
    Tailwind CSS is pre-built and committed as ui/tailwind.built.css (no download needed).

    Vue is vendored too: it is the framework the whole UI is built on, so
    loading it from a CDN at runtime meant a printer with no internet served a
    blank page. index.html falls back to the CDN only while this file is still
    missing (i.e. the very first boot).
    """
    vendor_dir = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'ui', 'vendor'
    )
    base = 'https://unpkg.com'
    # woff2 only: Font Awesome 6 dropped the legacy .woff files, so asking for
    # them 404s on every boot forever (the download is only skipped once the
    # file exists on disk). all.min.css lists woff2 first and every browser
    # since 2016 takes it.
    assets = [
        ('vue/vue.global.js', f'{base}/vue@3/dist/vue.global.js'),
        ('fa/css/all.min.css', f'{base}/@fortawesome/fontawesome-free@6.0.0/css/all.min.css'),
        ('fa/webfonts/fa-solid-900.woff2', f'{base}/@fortawesome/fontawesome-free@6.0.0/webfonts/fa-solid-900.woff2'),
        ('fa/webfonts/fa-regular-400.woff2', f'{base}/@fortawesome/fontawesome-free@6.0.0/webfonts/fa-regular-400.woff2'),
        ('fa/webfonts/fa-brands-400.woff2', f'{base}/@fortawesome/fontawesome-free@6.0.0/webfonts/fa-brands-400.woff2'),
    ]

    missing = [(p, u) for p, u in assets if not os.path.exists(os.path.join(vendor_dir, p))]
    if not missing:
        return

    logger.info('Downloading %d vendor asset(s) to ui/vendor/...', len(missing))
    try:
        async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
            for rel_path, url in missing:
                dest = os.path.join(vendor_dir, rel_path)
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                try:
                    response = await client.get(url)
                    response.raise_for_status()
                    with open(dest, 'wb') as f:
                        f.write(response.content)
                    logger.info('Vendor asset downloaded: %s', rel_path)
                except Exception as e:
                    logger.warning('Failed to download vendor asset %s: %s', rel_path, e)
    except Exception as e:
        logger.warning('Vendor asset download skipped: %s', e)


async def _get_beacon_remote_version(beacon_path: str) -> Optional[str]:
    """Extracts beacon firmware version from git history of beacon_klipper repo.

    Tries three fallbacks in order:
    1. Extract semver from latest firmware commit message
    2. Find closest tag to that commit
    3. Use short commit hash prefixed with 'git-'

    Returns None if beacon path is invalid or git fails.
    """
    try:
        # Fallback 1: extract semver from latest firmware commit message
        proc = await asyncio.create_subprocess_exec(
            'git',
            'log',
            '-1',
            '--format=%s',
            '--',
            'firmware/*.dfu',
            cwd=beacon_path,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=5.0)
        msg = stdout.decode().strip()
        ver_match = re.search(r'(\d+\.\d+\.\d+)', msg)
        if ver_match:
            return ver_match.group(1)

        # Fallback 2: closest tag to that commit
        proc_hash = await asyncio.create_subprocess_exec(
            'git',
            'log',
            '-1',
            '--format=%H',
            '--',
            'firmware/*.dfu',
            cwd=beacon_path,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout_h, _ = await asyncio.wait_for(
            proc_hash.communicate(), timeout=5.0
        )
        commit_hash = stdout_h.decode().strip()
        if commit_hash:
            proc_tag = await asyncio.create_subprocess_exec(
                'git',
                'describe',
                '--tags',
                '--abbrev=0',
                commit_hash,
                cwd=beacon_path,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout_t, _ = await asyncio.wait_for(
                proc_tag.communicate(), timeout=5.0
            )
            tag = stdout_t.decode().strip()
            if proc_tag.returncode == 0 and tag:
                return re.sub(r'^v', '', tag)

            # Fallback 3: short hash
            proc_short = await asyncio.create_subprocess_exec(
                'git',
                'log',
                '-1',
                '--format=%h',
                '--',
                'firmware/*.dfu',
                cwd=beacon_path,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout_s, _ = await asyncio.wait_for(
                proc_short.communicate(), timeout=5.0
            )
            short = stdout_s.decode().strip()
            if short:
                return f'git-{short}'
    except Exception:
        pass
    return None


# Profile name validation: only alphanumeric, underscores, hyphens, and dots
_PROFILE_NAME_RE = re.compile(r'^[a-zA-Z0-9 _.-]+$')


def validate_profile_name(name: str) -> None:
    """Validates a profile name to prevent path traversal."""
    if not name or not _PROFILE_NAME_RE.match(name) or '..' in name:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid profile name: '{name}'. Only alphanumeric characters, spaces, underscores, hyphens, and dots are allowed.",
        )


def profile_config_path(profile_name: str) -> str:
    """The .config path for a profile, validated.

    Every path built from a user-supplied profile name goes through here (or
    artifact_path below) so the traversal guard cannot be forgotten at a new
    call site. That is exactly how /flash and POST /config/tree ended up
    unvalidated.
    """
    validate_profile_name(profile_name)
    return os.path.join(PROFILES_DIR, f'{profile_name}.config')


def artifact_path(profile_name: str, ext: str) -> str:
    """The artifact path for a profile + extension, validated."""
    validate_profile_name(profile_name)
    return os.path.join(ARTIFACTS_DIR, f'{profile_name}{ext}')


def resolve_firmware_path(profile_name: str, method: str) -> Optional[str]:
    """Resolve firmware path for a profile. AVR uses .elf, others prefer .bin."""
    if method == 'linux':
        path = artifact_path(profile_name, '.elf')
        return path if os.path.exists(path) else None

    # Prefer .bin (ARM/STM32 boards), fall back to .uf2 (RP2040), then .elf (AVR boards)
    for ext in ('.bin', '.uf2', '.elf'):
        path = artifact_path(profile_name, ext)
        if os.path.exists(path):
            return path
    return None


def _read_profile_config(profile_name: str) -> Optional[str]:
    """Returns the raw .config content for a profile, or None if unavailable.

    Best-effort: a bad name reads as "no config" rather than raising, because
    callers classify fleet entries during batch runs where an HTTP error would
    abort the whole operation.
    """
    try:
        with open(profile_config_path(profile_name), 'r') as f:
            return f.read()
    except Exception:
        return None


def is_avr_profile(profile_name: str) -> bool:
    """Check if a profile targets an AVR microcontroller."""
    content = _read_profile_config(profile_name)
    return content is not None and 'CONFIG_MACH_AVR=y' in content


# MCU architectures that have no Katapult/serial bootloader and are written in
# place with `make flash` (avrdude, bossac, ...). These never enter a "ready"
# bootloader state, so for them "service" IS the flashable state.
_DIRECT_FLASH_MARKERS = ('CONFIG_MACH_AVR=y', 'CONFIG_MACH_SAM=y')


def _is_direct_flash_profile(profile_name: str) -> bool:
    """Check if a profile targets an MCU that flashes directly (no bootloader)."""
    content = _read_profile_config(profile_name)
    if content is None:
        return False
    return any(marker in content for marker in _DIRECT_FLASH_MARKERS)


def resolve_flash_protocol(device: Dict[str, Any]) -> str:
    """The fixed way a device receives firmware: 'linux', 'dfu', 'direct', or
    'katapult'.

    This is the *static* half of a device's state — it answers *how* to flash,
    derived from the device's method and profile. It never says *whether* the
    device is ready right now; that is is_flashable_now()'s job. Keeping the two
    apart is what stops "service" from meaning different things per board type.
    """
    method = device.get('method')
    if method == 'linux':
        return 'linux'
    if method == 'beacon':
        return 'beacon'
    if method == 'dfu':
        return 'dfu'
    if method == 'serial':
        # Bridges always reach Katapult over their serial endpoint.
        if device.get('is_bridge'):
            return 'katapult'
        # An explicit fleet flag is authoritative.
        if device.get('is_katapult') is False:
            return 'direct'
        # Otherwise infer direct-flash MCUs (AVR, SAM) from the profile so older
        # fleet entries that predate the is_katapult flag still classify right.
        profile = device.get('profile')
        if profile and _is_direct_flash_profile(profile):
            return 'direct'
        return 'katapult'
    # CAN (and anything unexpected) goes through Katapult.
    return 'katapult'


def flashes_directly(device: Dict[str, Any]) -> bool:
    """True when the device is written in place via `make flash` — no bootloader
    reboot exists, so it flashes while still in 'service'."""
    return resolve_flash_protocol(device) == 'direct'


def is_flashable_now(status: str, device: Dict[str, Any]) -> bool:
    """Whether firmware can be written to the device right now, given its live
    mode.

    A device is flashable when it is already sitting in a bootloader
    ('ready'/'dfu'), or when it is a direct-flash board still in 'service' —
    because for those boards 'service' is their flashable state (no bootloader
    to reboot into). This is the single readiness gate for "Flash Ready".
    """
    if status in ('ready', 'dfu'):
        return True
    if status == 'service' and flashes_directly(device):
        return True
    return False


def reboots_into_bootloader(action: str, device: Dict[str, Any]) -> bool:
    """Whether a batch run will reboot this (non-bridge) device into a bootloader
    before flashing.

    Only "Flash All" reboots running MCUs; "Flash Ready" leaves them alone and
    flashes only what is already in a flashable state. Direct-flash boards
    (AVR/SAM) flash in place and never need a reboot."""
    return (
        'flash-all' in action
        and not device.get('is_bridge')
        and device['method'] in ('can', 'serial', 'dfu')
        and not flashes_directly(device)
    )


def flashed_by_ready(status: str, device: Dict[str, Any]) -> bool:
    """Whether "Flash Ready" will flash this device, judged from its current
    (services-running) status.

    Used to skip building firmware that won't be flashed. The Linux host MCU
    always flashes (it becomes 'ready' once services stop); every other device
    must already be in a flashable state (Flash Ready never reboots)."""
    if device.get('method') == 'linux':
        return True
    return is_flashable_now(status, device)


def skip_reason(status: str, device: Dict[str, Any]) -> str:
    """Human-readable reason a device was skipped during a batch flash, for the
    summary. Mirrors is_flashable_now(): the only legitimate skips are offline
    devices and Katapult devices still running Klipper that would need a reboot
    into the bootloader first (i.e. Flash All's job)."""
    if status == 'offline':
        return 'offline / unreachable'
    if status == 'service' and not flashes_directly(device):
        return 'needs reboot, use Flash All'
    return status


# STM32 flash base. Klipper spells the bootloader offset as a hex suffix on the
# symbol name (CONFIG_FLASH_START_2000, CONFIG_STM32_FLASH_START_8000, ...), so
# read the number instead of keeping a table that silently misses new options.
_STM32_FLASH_BASE = 0x08000000
_FLASH_START_RE = re.compile(r'_FLASH_START_([0-9A-Fa-f]+)=y')

_NO_OFFSET_MSG = (
    "!!! Refusing to DFU flash: profile '{profile}' declares no bootloader "
    'offset (CONFIG_..._FLASH_START_*). Flashing at the default 0x08000000 '
    'would erase the bootloader. Set the bootloader offset in the '
    'configurator and rebuild.\n'
)


def get_flash_offset(profile_name: str) -> Optional[str]:
    """The DFU flash offset for a profile, or None if the profile does not
    declare one.

    Returns None rather than guessing: 0x08000000 is the bootloader's own
    address, so a wrong default erases Katapult and bricks the board. Callers
    must refuse to flash when this returns None.
    """
    content = _read_profile_config(profile_name)
    if content is None:
        return None
    match = _FLASH_START_RE.search(content)
    if not match:
        return None
    return f'0x{_STM32_FLASH_BASE + int(match.group(1), 16):08x}'


class TaskStore:
    MAX_COMPLETED_TASKS: int = 50

    def __init__(self) -> None:
        self.tasks: Dict[str, Dict[str, Any]] = {}

    def _cleanup(self) -> None:
        """Purge oldest completed tasks when the limit is exceeded."""
        completed = [
            (tid, t) for tid, t in self.tasks.items() if t.get('completed')
        ]
        if len(completed) <= self.MAX_COMPLETED_TASKS:
            return
        # Keep the most recent ones (dict insertion order is preserved in 3.7+)
        to_remove = len(completed) - self.MAX_COMPLETED_TASKS
        for tid, _ in completed[:to_remove]:
            del self.tasks[tid]

    def create_task(self, task_id: str, label: str = '') -> None:
        self._cleanup()
        self.tasks[task_id] = {
            'status': 'running',
            'logs': [],
            'completed': False,
            'cancelled': False,
            'label': label,
            'writing': None,  # Name of the device being written, if any
            'device_statuses': {},  # Real-time status overrides (id -> status)
        }

    def add_log(self, task_id: str, log: str) -> None:
        if task_id in self.tasks:
            self.tasks[task_id]['logs'].append(log)

    def update_device_status(
        self, task_id: str, device_id: str, status: str
    ) -> None:
        if task_id in self.tasks:
            self.tasks[task_id]['device_statuses'][device_id] = status

    def get_device_status(self, task_id: str, device_id: str) -> Optional[str]:
        if task_id in self.tasks:
            return self.tasks[task_id]['device_statuses'].get(device_id)
        return None

    def cancel_task(self, task_id: str) -> None:
        if task_id in self.tasks:
            self.tasks[task_id]['cancelled'] = True
            self.tasks[task_id]['status'] = 'cancelled'
            writing = self.tasks[task_id].get('writing')
            self.tasks[task_id]['logs'].append(
                f'\n!!! CANCELLED: finishing {writing} first, then stopping.\n'
                if writing
                else '\n!!! TASK CANCELLED BY USER !!!\n'
            )

    def is_cancelled(self, task_id: str) -> bool:
        return self.tasks.get(task_id, {}).get('cancelled', False)

    def fail_task(self, task_id: str) -> None:
        if task_id in self.tasks and not self.tasks[task_id]['cancelled']:
            self.tasks[task_id]['status'] = 'failed'

    def complete_task(self, task_id: str) -> None:
        if task_id in self.tasks:
            if self.tasks[task_id]['status'] == 'running':
                self.tasks[task_id]['status'] = 'completed'
            self.tasks[task_id]['completed'] = True

    def get_task(self, task_id: str) -> Optional[Dict[str, Any]]:
        return self.tasks.get(task_id)


task_store = TaskStore()

# Single-flight guard for anything that touches the printer or the Klipper
# source tree: builds copy the profile over ~/klipper/.config, and flashes stop
# and restart the Klipper services. Two overlapping runs corrupt each other:
# the first run's finally-block restarts Klipper while the second is still
# mid-flash. A plain flag is enough: check-and-set is synchronous, so the event
# loop cannot interleave two claims.
_hardware_busy: Optional[str] = None


def _require_not_busy() -> None:
    """409 if a build, flash or reboot is running."""
    if _hardware_busy is not None:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Busy: '{_hardware_busy}' is already running. Wait for it to "
                'finish or cancel it first.'
            ),
        )


def _claim_hardware(what: str) -> None:
    """Reserve the printer/build tree, or 409 if a run is already in progress."""
    global _hardware_busy
    _require_not_busy()
    _hardware_busy = what


def _release_hardware() -> None:
    global _hardware_busy
    _hardware_busy = None


class ConfigValue(BaseModel):
    name: str
    value: str


class ProfileSave(BaseModel):
    name: str
    values: List[ConfigValue]
    base_profile: Optional[str] = None


class ProfileRename(BaseModel):
    new_name: str


class Device(BaseModel):
    name: str
    id: str
    old_id: Optional[str] = None
    profile: Optional[str] = None  # None for beacon devices (no build profile)
    method: str  # "serial", "can", "dfu", "linux", "beacon"
    interface: Optional[str] = 'can0'
    baudrate: Optional[int] = (
        250000  # Serial baudrate for Katapult flashtool.py (common: 115200, 250000, 500000)
    )
    notes: Optional[str] = ''
    is_katapult: bool = True
    is_bridge: bool = False
    serial_id: Optional[str] = None
    dfu_id: Optional[str] = None
    magic_baud_tested: bool = False
    use_magic_baud: bool = False
    dfu_exit_tested: bool = False
    use_dfu_exit: bool = False
    exclude_from_batch: bool = False
    exclude_from_build: bool = False
    custom_make_command: Optional[str] = None


class FlashRequest(BaseModel):
    profile: Optional[str] = None  # None for beacon devices (no build artifact)
    device_id: str
    method: str  # "serial", "can", "dfu", "linux", "beacon"
    dfu_id: Optional[str] = None
    baudrate: Optional[int] = 250000  # Serial baudrate for Katapult
    use_magic_baud: Optional[bool] = False
    use_dfu_exit: Optional[bool] = None  # None: use the device's setting
    keep_moonraker: bool = False


class AttachRequest(BaseModel):
    fleet_id: str
    hardware_id: str
    method: str


async def _git_output(repo_dir: str, *args: str) -> Optional[str]:
    """Run a git command and return its trimmed stdout, or None on failure."""
    try:
        proc = await asyncio.create_subprocess_exec(
            'git',
            *args,
            cwd=repo_dir,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=5.0)
        if proc.returncode == 0:
            return stdout.decode().strip()
    except Exception:
        logger.debug('git %s failed in %s', ' '.join(args), repo_dir)
    return None


@app.get('/api/status')
async def get_status() -> Dict[str, Any]:
    repo_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    # Async: the UI polls this, and a blocking subprocess.run here stalls every
    # other request on the single event loop.
    commit = await _git_output(repo_dir, 'rev-parse', '--short', 'HEAD')
    branch = await _git_output(repo_dir, 'rev-parse', '--abbrev-ref', 'HEAD')
    commit = commit or 'unknown'
    branch = branch or 'unknown'
    return {
        'message': 'KlipperFleet API is running',
        'klipper_dir': KLIPPER_DIR,
        'firmware_name': FIRMWARE_NAME,
        'is_klipper_kconfiglib': kconfig_mgr.is_klipper_kconfiglib,
        'commit': commit,
        'branch': branch,
    }


def requirement_name(spec: str) -> str:
    """'starlette>=1.3.1; python_version >= "3.10"' -> 'starlette', normalized
    the way pip compares names. Presence only: version floors are pip's job."""
    name = re.split(r'[\s<>=!~;\[@]', spec.strip(), maxsplit=1)[0]
    return re.sub(r'[-_.]+', '-', name).lower()


@app.get('/api/health')
async def get_health() -> Dict[str, Any]:
    """Checks install health: system packages, venv, sudoers, udev, moonraker config."""
    repo_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    issues: List[str] = []

    # 1. System packages
    deps_file = os.path.join(
        repo_dir, 'install_scripts', 'system-dependencies.json'
    )
    try:
        with open(deps_file, 'r') as f:
            packages = json.load(f).get('debian', [])
        for pkg in packages:
            proc = await asyncio.create_subprocess_exec(
                'dpkg-query',
                '-W',
                '-f=${Status}',
                pkg,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            stdout, _ = await proc.communicate()
            status = stdout.decode().strip() if stdout else ''
            if proc.returncode != 0 or 'install ok installed' not in status:
                issues.append(f'Missing system package: {pkg}')
    except Exception:
        issues.append('Cannot read system-dependencies.json')

    # 2. Python venv
    venv_dir = os.path.join(repo_dir, 'venv')
    if not os.path.isdir(venv_dir):
        issues.append('Python virtual environment missing')
    else:
        # Check pip deps
        pip_bin = os.path.join(venv_dir, 'bin', 'pip')
        if os.path.isfile(pip_bin):
            req_file = os.path.join(repo_dir, 'backend', 'requirements.txt')
            try:
                with open(req_file, 'r') as f:
                    required = {
                        requirement_name(line)
                        for line in f
                        if line.strip() and not line.startswith('#')
                    }
                proc = await asyncio.create_subprocess_exec(
                    pip_bin,
                    'list',
                    '--format=columns',
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                stdout, _ = await proc.communicate()
                installed = set()
                for line in stdout.decode().splitlines()[2:]:
                    parts = line.split()
                    if parts:
                        installed.add(requirement_name(parts[0]))
                for pkg in required:
                    if pkg not in installed:
                        issues.append(f'Missing pip package: {pkg}')
            except Exception:
                pass

    # 3. Sudoers file
    if not os.path.isfile('/etc/sudoers.d/klipperfleet'):
        issues.append('Sudoers file missing (/etc/sudoers.d/klipperfleet)')

    # 4. Udev rules
    if not os.path.isfile('/etc/udev/rules.d/99-stm32-dfu.rules'):
        issues.append('DFU udev rules missing')
    if not os.path.isfile('/etc/udev/rules.d/99-rp2040-boot.rules'):
        issues.append('RP2040 udev rules missing (re-run install.sh)')

    # Without this, a restart kills a running flash tool mid-write.
    try:
        with open('/etc/systemd/system/klipperfleet.service') as f:
            if 'KillMode=mixed' not in f.read():
                issues.append(
                    'Service file is outdated: a restart would interrupt a '
                    'running flash (re-run install.sh)'
                )
    except OSError:
        pass

    # 5. Moonraker config
    conf_path = os.path.expanduser('~/printer_data/config/moonraker.conf')
    try:
        with open(conf_path, 'r') as f:
            conf = f.read()
        if '[update_manager klipperfleet]' in conf:
            section_start = conf.index('[update_manager klipperfleet]')
            next_section = conf.find('\n[', section_start + 1)
            section = (
                conf[section_start:next_section]
                if next_section != -1
                else conf[section_start:]
            )
            if 'install_script:' in section:
                issues.append('moonraker.conf uses deprecated install_script')
            for key in ('virtualenv:', 'requirements:', 'system_dependencies:'):
                if key not in section:
                    issues.append(f'moonraker.conf missing {key.rstrip(":")}')
        else:
            issues.append(
                'moonraker.conf missing [update_manager klipperfleet] section'
            )
    except FileNotFoundError:
        issues.append('moonraker.conf not found')
    except Exception:
        pass

    return {'healthy': len(issues) == 0, 'issues': issues}


@app.get('/api/print_status')
async def get_print_status() -> Dict[str, Any]:
    """Returns whether any printer is currently printing (via Moonraker)."""
    return await flash_mgr.check_printer_printing()

@app.get("/api/printer-ui")
async def get_printer_ui(port: int = 80) -> Dict[str, str]:
    """Returns the detected printer UI name by server-side fetch of manifest from localhost."""
    if not (1 <= port <= 65535):
        return {"uiName": "Printer UI"}

    # Try fetching manifest files from the referrer's port
    for manifest_path in ["/manifest.webmanifest", "/manifest.json"]:
        try:
            async with httpx.AsyncClient(timeout=2.0) as client:
                response = await client.get(f"http://localhost:{port}{manifest_path}")
                if response.status_code == 200:
                    manifest = response.json()
                    ui_name = manifest.get("name", "").lower()
                    if ui_name in ["mainsail", "fluidd", "octoprint"]:
                        return {"uiName": ui_name.capitalize()}
        except Exception:
            pass
    return {"uiName": "Printer UI"}


@app.get('/klipper/version')
@app.get('/firmware/version')
async def get_klipper_version() -> Dict[str, str]:
    """Returns the host firmware (Klipper/Kalico) git version information."""
    return await build_mgr.get_klipper_version()


@app.get('/firmware/builds')
async def get_firmware_builds() -> Dict[str, Dict[str, Any]]:
    """Version and build time of each profile's saved firmware."""
    return {
        name[: -len('.build_info.json')]: info
        for name in os.listdir(ARTIFACTS_DIR)
        if name.endswith('.build_info.json')
        and (
            info := build_mgr.get_last_build_info(
                name[: -len('.build_info.json')]
            )
        )
    }


class ConfigPreview(BaseModel):
    profile: Optional[str] = None
    values: List[ConfigValue] = []
    show_optional: bool = False


@app.post('/config/tree')
async def post_config_tree(
    preview: ConfigPreview, request: Request
) -> List[Dict[str, Any]]:
    """Returns the Kconfig tree with unsaved values applied for live preview."""
    config_path: Optional[str] = None
    if preview.profile:
        config_path = profile_config_path(preview.profile)
        if not os.path.exists(config_path):
            raise HTTPException(
                status_code=404, detail=f"Profile '{preview.profile}' not found"
            )

    try:
        return await kconfig_mgr.build_menu_tree(
            config_path, preview.values, show_optional=preview.show_optional
        )
    except FileNotFoundError:
        raise HTTPException(
            status_code=404,
            detail="Kconfig file not found. Ensure your firmware (Klipper/Kalico) is installed and KLIPPER_DIR is set correctly. Run 'echo $KLIPPER_DIR' to verify.",
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get('/config/tree')
async def get_config_tree(
    request: Request, profile: Optional[str] = None, show_optional: bool = False
) -> List[Dict[str, Any]]:
    """Returns the full Kconfig tree, optionally loaded with a profile's values."""
    return await post_config_tree(
        ConfigPreview(profile=profile, show_optional=show_optional), request
    )


@app.post('/config/save')
async def save_profile(profile: ProfileSave) -> Dict[str, str]:
    """Saves a set of configuration values to a profile file."""
    validate_profile_name(profile.name)
    if profile.base_profile:
        validate_profile_name(profile.base_profile)
    try:
        config_path: Optional[str] = None
        if profile.base_profile:
            config_path = profile_config_path(profile.base_profile)
            if not os.path.exists(config_path):
                config_path = None

        save_path: str = profile_config_path(profile.name)
        await kconfig_mgr.apply_and_save(
            config_path, profile.values, save_path
        )
        return {'message': f'Profile {profile.name} saved successfully'}
    except FileNotFoundError:
        raise HTTPException(
            status_code=404,
            detail="Kconfig file not found. Ensure your firmware (Klipper/Kalico) is installed and KLIPPER_DIR is set correctly. Run 'echo $KLIPPER_DIR' to verify.",
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get('/profiles')
async def list_profiles() -> Dict[str, List[str]]:
    """Lists all saved configuration profiles."""
    profiles: List[str] = [
        f.replace('.config', '')
        for f in os.listdir(PROFILES_DIR)
        if f.endswith('.config')
    ]
    return {'profiles': profiles}


@app.get('/profiles/info')
async def get_profiles_info() -> Dict[str, Dict[str, bool]]:
    """Returns metadata about all profiles (CAN bridge, Linux MCU detection)."""
    info: Dict[str, Dict[str, bool]] = {}
    for f in os.listdir(PROFILES_DIR):
        if not f.endswith('.config'):
            continue
        name = f[:-7]  # Remove .config suffix
        config_path = os.path.join(PROFILES_DIR, f)
        try:
            with open(config_path, 'r') as fh:
                content = fh.read()
                info[name] = {
                    'is_can_bridge': 'CONFIG_USBCANBUS=y' in content,
                    'is_linux': 'CONFIG_MACH_LINUX=y' in content,
                    'is_avr': 'CONFIG_MACH_AVR=y' in content,
                }
        except Exception:
            info[name] = {
                'is_can_bridge': False,
                'is_linux': False,
                'is_avr': False,
            }
    return info


@app.delete('/profiles/{name}')
async def delete_profile(name: str) -> Dict[str, str]:
    """Deletes a saved configuration profile."""
    validate_profile_name(name)
    config_path: str = profile_config_path(name)
    if os.path.exists(config_path):
        os.remove(config_path)
        return {'message': f'Profile {name} deleted successfully'}
    else:
        raise HTTPException(
            status_code=404, detail=f"Profile '{name}' not found"
        )


@app.post('/profiles/{name}/rename')
async def rename_profile(name: str, body: ProfileRename) -> Dict[str, str]:
    """Renames a profile and updates all fleet device references."""
    validate_profile_name(name)
    validate_profile_name(body.new_name)

    if name == body.new_name:
        return {'message': 'Name unchanged'}

    old_path = profile_config_path(name)
    new_path = profile_config_path(body.new_name)

    if not os.path.exists(old_path):
        raise HTTPException(
            status_code=404, detail=f"Profile '{name}' not found"
        )
    if os.path.exists(new_path):
        raise HTTPException(
            status_code=409, detail=f"Profile '{body.new_name}' already exists"
        )

    # Rename the config file
    os.rename(old_path, new_path)

    # Rename any matching artifacts (.bin, .elf, .elf.hex, .build_info.json)
    for ext in ['.bin', '.elf', '.elf.hex', '.uf2', '.build_info.json']:
        old_artifact = os.path.join(ARTIFACTS_DIR, f'{name}{ext}')
        new_artifact = os.path.join(ARTIFACTS_DIR, f'{body.new_name}{ext}')
        if os.path.exists(old_artifact):
            os.rename(old_artifact, new_artifact)
    build_mgr._load_build_info_from_disk()

    # Update fleet references
    await fleet_mgr.rename_profile(name, body.new_name)

    return {'message': f"Profile renamed from '{name}' to '{body.new_name}'"}


async def _custom_make_command_for(device_id: Optional[str]) -> Optional[str]:
    """The custom build command stored on a fleet device, if any.

    The command is read from fleet.json, never from the request. It reaches
    `bash -c`, so accepting it as a query parameter turned every page the user
    visits into a remote shell on the printer (GET, so no CORS in the way).
    Editing it still goes through POST /fleet/device like any other setting.
    """
    if not device_id:
        return None
    for dev in await fleet_mgr.get_fleet():
        if dev.get('id') == device_id:
            return dev.get('custom_make_command') or None
    return None


@app.post('/build/{profile}')
async def build_profile(
    profile: str, device_id: Optional[str] = None
) -> StreamingResponse:
    """Starts a build for the specified profile and streams the output."""
    config_path: str = profile_config_path(profile)
    if not os.path.exists(config_path):
        raise HTTPException(
            status_code=404, detail=f"Profile '{profile}' not found"
        )

    custom_make_command = await _custom_make_command_for(device_id)

    async def work(task_id: str) -> None:
        if not await _build(task_id, profile, custom_make_command):
            task_store.fail_task(task_id)

    return _stream_task(_launch(f'build {profile}', work))


async def _list_services() -> List[Dict[str, str]]:
    """Klipper and Moonraker services, without KlipperFleet itself."""
    # --plain: failed units otherwise start with a bullet, not their name.
    process: Process = await asyncio.create_subprocess_shell(
        'systemctl list-units --type=service --all --no-legend --plain '
        "'klipper*' 'moonraker*'",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, _ = await process.communicate()
    services = []
    for line in stdout.decode().splitlines():
        # UNIT LOAD ACTIVE SUB DESCRIPTION
        parts = (line.split(None, 4) + [''] * 4)[:4]
        if (
            parts[0].endswith('.service')
            and parts[0] != 'klipperfleet.service'
            and parts[1] != 'not-found'
        ):
            services.append(
                {'name': parts[0], 'state': parts[2], 'sub': parts[3]}
            )
    return services


async def manage_klipper_services(
    action: str,
    keep_moonraker: bool = False,
    only: Optional[List[str]] = None,
) -> str:
    """Stops or starts all Klipper-related services, or just those in `only`.

    The returned log line starts with '!!!' if any of them failed.

    keep_moonraker leaves Moonraker running: restarting it can drop power
    devices it controls (issue #43).
    """
    try:
        target_services: List[str] = [
            s['name']
            for s in await _list_services()
            if (only is None or s['name'] in only)
            and not (keep_moonraker and s['name'].startswith('moonraker'))
        ]

        if not target_services:
            return f'>>> No firmware/Moonraker services found to {action}.\n'

        # When starting, ensure klipper-mcu starts before klipper/moonraker
        # When stopping, reverse the order (klipper/moonraker first, then klipper-mcu)
        def service_sort_key(s: str) -> int:
            if 'klipper-mcu' in s or 'klipper_mcu' in s:
                return 0 if action == 'start' else 2
            if 'klipper' in s and 'moonraker' not in s:
                return 1
            return 2 if action == 'start' else 0

        target_services.sort(key=service_sort_key)

        failed: List[str] = []
        for service in target_services:
            cmd: List[str] = ['sudo', '-n', 'systemctl', action, service]
            proc: Process = await asyncio.create_subprocess_exec(*cmd)
            await proc.wait()
            if proc.returncode != 0:
                failed.append(service)
        if failed:
            return (
                f'!!! Failed to {action}: {", ".join(failed)}. Check '
                '`journalctl -u klipperfleet` (re-run install.sh if sudo was '
                'denied).\n'
            )

        past_tense = {
            'stop': 'Stopped',
            'start': 'Started',
            'restart': 'Restarted',
        }
        return f'>>> Successfully {past_tense.get(action, action)}: {", ".join(target_services)}\n'
    except Exception as e:
        return f'!!! Error managing services: {str(e)}\n'


async def get_services_status():
    """Returns the status of Klipper and Moonraker services."""
    try:
        return [
            {
                'name': s['name'],
                'active': s['state'] == 'active',
                'state': s['state'],
                'status': s['sub'],
            }
            for s in await _list_services()
        ]
    except Exception:
        return []

def get_batch_builds_needed(devices: List[Dict[str, Any]]) -> Set[Tuple[str, Optional[str]]]:
    """Return the unique (profile, custom_make_command) builds a batch needs."""
    builds_needed: Set[Tuple[str, Optional[str]]] = set()
    for device in devices:
        if device.get('profile') and not device.get('exclude_from_build', False):
            builds_needed.add((
                device['profile'],
                device.get('custom_make_command') or None,
            ))
    return builds_needed


def get_excluded_batch_builds(devices: List[Dict[str, Any]], builds_needed: Set[Tuple[str, Optional[str]]]) -> Set[Tuple[str, Optional[str]]]:
    """Return excluded build targets not required by another active device."""
    excluded_builds: Set[Tuple[str, Optional[str]]] = set()
    for device in devices:
        if device.get('profile') and device.get('exclude_from_build', False):
            key = (
                device['profile'],
                device.get('custom_make_command') or None,
            )
            if key not in builds_needed:
                excluded_builds.add(key)
    return excluded_builds


def get_build_label(profile: str, custom_cmd: Optional[str]) -> str:
    return f'{profile} (custom: {custom_cmd})' if custom_cmd else profile


def is_excluded_from_batch(device: Dict[str, Any]) -> bool:
    """Build-excluded devices must also be excluded from batch flashing."""
    return device.get('exclude_from_batch', False) or device.get(
        'exclude_from_build', False
    )


@app.get('/services/status')
async def services_status():
    return await get_services_status()


@app.post('/services/manage')
async def services_manage(action: str) -> Dict[str, str]:
    if action not in ['start', 'stop', 'restart']:
        raise HTTPException(status_code=400, detail='Invalid action')
    _require_not_busy()
    if action != 'start':
        # allow_unknown: stopping Klipper is how you get out of "Moonraker is
        # not answering".
        await _require_idle(f'{action} services', allow_unknown=True)
    log: str = await manage_klipper_services(action)
    return {'message': log}


@app.get('/task/status/{task_id}')
async def get_task_status(task_id: str, since: int = 0):
    """Task state, with logs from index `since` onward.

    The UI polls this once a second and already tracks how much it has shown,
    so returning the whole log array every time re-sent the entire build log
    hundreds of times over a long run.
    """
    task = task_store.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail='Task not found')
    logs: List[str] = task['logs']
    since = max(0, min(since, len(logs)))
    return {**task, 'logs': logs[since:], 'log_offset': since}


@app.get('/task/active')
async def get_active_task() -> Dict[str, Optional[str]]:
    """The running task, so a reloaded page can pick it up again."""
    for task_id, task in reversed(list(task_store.tasks.items())):
        if not task['completed']:
            return {'task_id': task_id, 'label': task['label']}
    return {'task_id': None, 'label': None}


@app.post('/task/cancel/{task_id}')
async def cancel_task_operation(task_id: str) -> Dict[str, str]:
    task = task_store.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail='Task not found')
    task_store.cancel_task(task_id)
    return {'message': 'Cancellation requested'}


# The batch runner keys off substrings of the action ('build' in action,
# 'flash' in action), so an unrecognised action used to return a task_id and
# then silently do nothing. Only these combinations exist in the UI.
BATCH_ACTIONS = (
    'build-all',
    'flash-ready',
    'flash-all',
    'build-flash-ready',
    'build-flash-all',
)

# How long to wait for Klipper to report the flashed boards afterwards.
VERIFY_TIMEOUT_S: float = 45.0

# Running tasks, held so they outlive the request that started them.
_background: Set['asyncio.Task[None]'] = set()


def _launch(label: str, work: Callable[[str], Awaitable[None]]) -> str:
    """Claim the hardware and run work(task_id) detached from the request.

    Flashes used to run inside the HTTP response, so closing the tab killed
    dfu-util mid-write, left Klipper stopped, and never released the claim.
    """
    _claim_hardware(label)
    task_id = f'task_{uuid.uuid4().hex[:12]}'
    task_store.create_task(task_id, label)

    async def run() -> None:
        try:
            await work(task_id)
        except Exception as e:
            logger.exception('Task %s (%s) failed', task_id, label)
            task_store.add_log(task_id, f'!!! CRITICAL ERROR: {e}\n')
            task_store.fail_task(task_id)
        finally:
            _release_hardware()
            task_store.complete_task(task_id)

    task = asyncio.create_task(run())
    _background.add(task)
    task.add_done_callback(_background.discard)
    return task_id


def _stream_task(task_id: str) -> StreamingResponse:
    """Follow a task's log. Disconnecting only stops the following."""
    task = task_store.tasks[task_id]

    async def follow() -> AsyncGenerator[str, None]:
        sent = 0
        while True:
            done = task['completed']
            while sent < len(task['logs']):
                yield task['logs'][sent]
                sent += 1
            if done:
                return
            await asyncio.sleep(0.2)

    return StreamingResponse(
        follow(), media_type='text/plain', headers={'X-Task-Id': task_id}
    )


async def _finish_background_tasks() -> None:
    """On shutdown: finish the current write, skip the rest, restart Klipper.

    Needs KillMode=mixed in the systemd unit (see install.sh). Without it
    systemd also signals the flash tool itself.
    """
    if not _background:
        return
    logger.warning('Shutting down: waiting for the running task to finish.')
    for task_id, task in task_store.tasks.items():
        if not task['completed']:
            task_store.cancel_task(task_id)
    await asyncio.gather(*list(_background), return_exceptions=True)


async def _print_block(allow_unknown: bool = False) -> Optional[str]:
    """Why the printer must be left alone right now, or None if it is idle."""
    st = await flash_mgr.check_printer_printing()
    if st['printing']:
        return f'the printer is {st["state"]} (file: {st["filename"]})'
    if (
        st['state'] == 'unreachable'
        and not allow_unknown
        and any(
            s['active']
            and s['name'].startswith('klipper')
            and 'mcu' not in s['name']
            for s in await get_services_status()
        )
    ):
        return (
            'Moonraker is not answering, so KlipperFleet cannot tell whether a '
            'print is running. Fix Moonraker, or stop Klipper first (Stop All)'
        )
    return None


async def _require_idle(what: str, allow_unknown: bool = False) -> None:
    reason = await _print_block(allow_unknown)
    if reason:
        raise HTTPException(status_code=409, detail=f'Cannot {what}: {reason}.')


# --- Stopping and restoring services around a flash -----------------------


def _restore_file() -> str:
    return os.path.join(DATA_DIR, '.services_to_restore.json')


async def _stop_services_for_flash(task_id: str, keep_moonraker: bool) -> None:
    """Stop services, first recording on disk which ones to bring back.

    The record survives a crash or power cut, so startup can finish the job.
    """
    names = [
        s['name']
        for s in await get_services_status()
        if s['state'] != 'inactive'
        and not (keep_moonraker and s['name'].startswith('moonraker'))
    ]
    with open(_restore_file(), 'w') as f:
        json.dump(names, f)
    message = await manage_klipper_services('stop', keep_moonraker)
    task_store.add_log(task_id, message)
    if message.startswith('!!!'):
        raise RuntimeError(
            'Services could not be stopped, so nothing was flashed.'
        )


async def _restore_services() -> Tuple[str, bool]:
    """Start what _stop_services_for_flash stopped. Returns (log, klipper up)."""
    try:
        with open(_restore_file()) as f:
            names: List[str] = json.load(f)
    except (OSError, ValueError):
        return '', False
    if names:
        message = await manage_klipper_services('start', only=names)
    else:
        message = '>>> Services were already stopped before the flash. Leaving them stopped.\n'
    if not message.startswith('!!!'):
        os.remove(_restore_file())
    return message, any(
        n.startswith('klipper') and 'mcu' not in n for n in names
    )


# --- The flash pipeline, shared by single and batch flashes ----------------


async def _log_stream(
    task_id: str, stream: AsyncGenerator[str, None], *success: str
) -> bool:
    """Log every line. True if one of the success markers appeared."""
    ok = False
    async for line in stream:
        ok = ok or any(marker in line for marker in success)
        task_store.add_log(task_id, line)
    return ok


def _preflight(dev: Dict[str, Any]) -> Optional[str]:
    """Why this device cannot be flashed whatever state it is in, or None.

    Checked before anything is rebooted, so a missing file cannot strand a
    board in its bootloader.
    """
    if dev['method'] == 'beacon':
        return None
    if resolve_firmware_path(dev['profile'], dev['method']) is None:
        return 'no firmware, build it first'
    may_use_dfu = dev['method'] == 'dfu' or (
        dev['method'] == 'serial'
        and dev.get('dfu_id')
        and not flashes_directly(dev)
    )
    if may_use_dfu and get_flash_offset(dev['profile']) is None:
        return 'no bootloader offset in the profile'
    return None


def _wants_dfu_exit(dev: Dict[str, Any]) -> bool:
    """Leave DFU after flashing, unless the user tested it and turned it off.

    An untested board gets the attempt: if it fails, the board just stays in
    DFU, which is where not trying would leave it.
    """
    return bool(dev.get('use_dfu_exit') or not dev.get('dfu_exit_tested'))


async def _enter_bootloader(task_id: str, devs: List[Dict[str, Any]]) -> None:
    """Reboot devices into their bootloaders and wait for each one.

    Sets dev['target'] = (method, id) on every device that arrives.
    """
    log = lambda line: task_store.add_log(task_id, line)  # noqa: E731
    manual = False
    for dev in devs:
        if task_store.is_cancelled(task_id):
            break
        name, method = dev['name'], dev['method']
        dev['rebooted'] = True
        if method == 'dfu' and not dev.get('use_magic_baud'):
            log(
                f'!!! MANUAL ACTION REQUIRED: put {name} into DFU mode now '
                '(BOOT0 + RESET).\n'
            )
            manual = True
        elif method == 'dfu':
            log(f'>>> Rebooting {name} to DFU mode...\n')
            await _log_stream(task_id, flash_mgr.reboot_to_dfu(dev['id']))
        else:
            log(f'>>> Rebooting {name} to its bootloader...\n')
            await _log_stream(
                task_id,
                flash_mgr.reboot_to_katapult(
                    dev['id'],
                    method=method,
                    interface=dev.get('interface') or 'can0',
                    is_bridge=dev.get('is_bridge', False),
                    baudrate=dev.get('baudrate') or 250000,
                ),
            )
            if method == 'serial' and dev.get('dfu_id'):
                log(
                    f'>>> If {name} does not appear, put it into DFU mode by '
                    'hand (BOOT0 + RESET).\n'
                )
                manual = True

    wait_s = 60 if manual else 30
    pending = [d for d in devs if d.get('rebooted')]
    if pending:
        log(f'>>> Waiting up to {wait_s}s for {len(pending)} bootloader(s)...\n')
    deadline = time.monotonic() + wait_s
    # Always look once more after a cancel, so boards that made it can be
    # sent back to their firmware.
    while pending:
        await asyncio.sleep(2)
        for dev in list(pending):
            dev['target'] = await flash_mgr.find_bootloader(
                dev, port=dev.get('usb_port'), rebooted=True
            )
            if dev['target']:
                pending.remove(dev)
                log(f'>>> {dev["name"]} is ready: {dev["target"][1]}\n')
        if time.monotonic() >= deadline or task_store.is_cancelled(task_id):
            break


async def _no_bootloader_reason(dev: Dict[str, Any]) -> str:
    """Explain a device that was rebooted but never became flashable."""
    if dev['method'] == 'can' and not dev.get('is_bridge'):
        return 'never answered as Katapult on ' + (
            dev.get('interface') or 'can0'
        )
    if dev['method'] == 'serial' and not os.path.exists(dev['id']):
        return (
            'left Klipper but its bootloader never showed up on USB; its '
            'Katapult may be CAN-only. Power-cycle it, or flash via DFU'
        )
    if dev['method'] == 'dfu':
        return 'never appeared in DFU mode'
    return 'did not enter its bootloader'


async def _write_firmware(
    task_id: str, dev: Dict[str, Any], method: str, target: str
) -> bool:
    """Write the firmware. Never interrupted: a cancel waits for this."""
    ok = '>>> Flashing successful!'
    if method == 'beacon':
        path = await flash_mgr.get_beacon_klipper_path()
        if not path:
            raise RuntimeError(
                'beacon_klipper not found. Add it to moonraker.conf '
                '[update_manager].'
            )
        return await _log_stream(
            task_id, flash_mgr.flash_beacon(target, path), ok
        )
    firmware = resolve_firmware_path(dev['profile'], method)
    if firmware is None:
        raise RuntimeError('firmware file is missing')
    if method == 'linux':
        return await _log_stream(
            task_id,
            flash_mgr.flash_linux(firmware),
            '>>> Linux MCU binary installed successfully.',
        )
    if method == 'direct':
        return await _log_stream(
            task_id,
            flash_mgr.flash_make(
                target, firmware, profile_config_path(dev['profile'])
            ),
            ok,
        )
    if method == 'can':
        return await _log_stream(
            task_id,
            flash_mgr.flash_can(
                target, firmware, interface=dev.get('interface') or 'can0'
            ),
            ok,
        )
    if method == 'dfu':
        offset = get_flash_offset(dev['profile'])
        if offset is None:
            task_store.add_log(
                task_id, _NO_OFFSET_MSG.format(profile=dev['profile'])
            )
            return False
        return await _log_stream(
            task_id,
            flash_mgr.flash_dfu(
                target, firmware, address=offset, leave=_wants_dfu_exit(dev)
            ),
            '>>> Flash operation complete.',
        )
    return await _log_stream(
        task_id,
        flash_mgr.flash_serial(
            target, firmware, baudrate=dev.get('baudrate') or 250000
        ),
        ok,
    )


async def _flash_devices(
    task_id: str,
    devices: List[Dict[str, Any]],
    action: str,
    keep_moonraker: bool,
    explicit: bool = False,
) -> Tuple[Dict[str, str], Dict[str, Tuple[str, str]]]:
    """Flash devices one at a time, bridges last.

    explicit: the user picked this one device, so try a CAN node even if it
    looks offline. A node whose host is in an error state does.

    Returns (name -> result, name -> (protocol, live status)).
    """
    log = lambda line: task_store.add_log(task_id, line)  # noqa: E731
    results: Dict[str, str] = {}
    meta: Dict[str, Tuple[str, str]] = {}

    # 1. Decide everything while services still run: nothing below reboots a
    #    device that cannot then be flashed.
    log('>>> Checking devices...\n')
    can_devices = None
    if any(d['method'] == 'can' for d in devices):
        can_devices = await flash_mgr.discover_can_devices()
    queue: List[Dict[str, Any]] = []
    for dev in devices:
        if dev['method'] == 'can' and dev['id'].startswith('/dev/'):
            # Issue #16: a USB-to-CAN bridge registered by its serial path.
            log(f'>>> {dev["name"]} has a serial path: using serial, not CAN.\n')
            dev['method'], dev['is_katapult'] = 'serial', True
        dev['fleet_id'] = dev['id']
        name, protocol = dev['name'], resolve_flash_protocol(dev)
        is_bridge = bool(dev.get('is_bridge'))
        status = await flash_mgr.check_device_status(
            dev['id'],
            dev['method'],
            dfu_id=dev.get('dfu_id'),
            is_bridge=is_bridge,
            interface=dev.get('interface') or 'can0',
            serial_id=dev.get('serial_id'),
            can_devices=can_devices,
        )
        meta[name] = (protocol, status)
        task_store.update_device_status(task_id, dev['fleet_id'], status)
        if status == 'offline' and explicit and dev['method'] == 'can':
            status = 'service'

        problem = _preflight(dev)
        needs_reboot = (
            status == 'service'
            and protocol in ('katapult', 'dfu')
            and (is_bridge or reboots_into_bootloader(action, dev))
            and 'flash-all' in action
        )
        if problem:
            results[name] = f'FAILED ({problem})'
        elif (
            protocol in ('linux', 'beacon')
            or needs_reboot
            or is_flashable_now(status, dev)
        ):
            dev['needs_reboot'] = needs_reboot
            queue.append(dev)
            continue
        else:
            word = 'FAILED' if explicit else 'SKIPPED'
            results[name] = f'{word} ({skip_reason(status, dev)})'
        log(f'!!! Not flashing {name}: {results[name]}\n')

    if not queue or task_store.is_cancelled(task_id):
        if not queue:
            log('>>> Nothing to flash. Services were not touched.\n')
        return results, meta

    flashed: List[Dict[str, Any]] = []
    try:
        # 2. Clear the buses, and note which USB port each board is on.
        await _stop_services_for_flash(task_id, keep_moonraker)
        initial_serials = [
            d['id']
            for d in await flash_mgr.discover_serial_devices(
                skip_moonraker=True
            )
        ]
        for dev in queue:
            dev['usb_port'] = await flash_mgr.device_usb_port(dev)

        # 3. Reboot everything but bridges, which take the CAN bus with them.
        group = [
            d for d in queue if d['needs_reboot'] and not d.get('is_bridge')
        ]
        if group:
            await asyncio.sleep(2)
            await _enter_bootloader(task_id, group)

        # 4. Flash, bridges last.
        written: Set[Tuple[str, str]] = set()
        for dev in sorted(queue, key=lambda d: bool(d.get('is_bridge'))):
            if task_store.is_cancelled(task_id):
                break
            name, protocol = dev['name'], resolve_flash_protocol(dev)
            if protocol in ('linux', 'beacon', 'direct'):
                dev['target'] = (protocol, dev['id'])
            elif not dev['needs_reboot']:
                dev['target'] = await flash_mgr.find_bootloader(
                    dev, port=dev['usb_port']
                )
            elif dev.get('is_bridge'):
                await _enter_bootloader(task_id, [dev])
                if task_store.is_cancelled(task_id):
                    break
            if (
                dev.get('target') is None
                and explicit
                and dev['method'] == 'can'
                and not dev.get('is_bridge')
            ):
                # The UUID names the board, so letting flashtool try is safe.
                dev['target'] = ('can', dev['id'])

            if dev.get('target') is None:
                results[name] = f'FAILED ({await _no_bootloader_reason(dev)})'
            elif dev['target'] in written:
                results[name] = (
                    'FAILED (another device was already flashed at '
                    f'{dev["target"][1]}; check for duplicate IDs)'
                )
            if name in results:
                log(f'!!! {name}: {results[name]}\n')
                task_store.update_device_status(
                    task_id, dev['fleet_id'], 'failed'
                )
                continue

            method, target = dev['target']
            written.add(dev['target'])
            dev['attempted'] = True
            log(f'\n>>> FLASHING {name} ({target}) with {dev.get("profile") or "Beacon firmware"}...\n')
            task_store.update_device_status(
                task_id, dev['fleet_id'], 'flashing'
            )
            task_store.tasks[task_id]['writing'] = name
            try:
                ok = await _write_firmware(task_id, dev, method, target)
            except Exception as e:
                log(f'!!! Error flashing {name}: {e}\n')
                ok = False
            finally:
                task_store.tasks[task_id]['writing'] = None
            results[name] = 'SUCCESS' if ok else 'FAILED'
            task_store.update_device_status(
                task_id, dev['fleet_id'], 'querying' if ok else 'failed'
            )
            if not ok:
                continue

            flashed.append(dev)
            build_info = (
                build_mgr.get_last_build_info(dev['profile'])
                if dev.get('profile')
                else None
            )
            if build_info:
                dev['expected_version'] = build_info.get('version', 'unknown')
                await fleet_mgr.update_device_version(
                    dev['fleet_id'], build_info
                )
                log(f'>>> Version recorded: {dev["expected_version"]}\n')
            # Issue #17: the by-id path can change with the firmware.
            if dev['fleet_id'].startswith('/dev/serial/by-id/'):
                await asyncio.sleep(2)
                await _log_stream(
                    task_id,
                    flash_mgr.post_flash_rescan(
                        dev['fleet_id'],
                        initial_serials,
                        fleet_mgr,
                        port=dev['usb_port'],
                        dev=dev,
                    ),
                )
    finally:
        # 5. Leave no board behind in a bootloader it was sent to for nothing.
        for dev in queue:
            if (
                dev.get('rebooted')
                and dev.get('target')
                and not dev.get('attempted')
            ):
                method, target = dev['target']
                log(f'>>> Returning {dev["name"]} to its firmware...\n')
                try:
                    await _log_stream(
                        task_id,
                        flash_mgr.reboot_device(
                            target,
                            mode='service',
                            method=method,
                            interface=dev.get('interface') or 'can0',
                        ),
                    )
                except Exception as e:
                    log(f'!!! Could not restart {dev["name"]}: {e}\n')
        # A flashed bridge takes a moment to bring its CAN interface back, and
        # Klipper gives up on the bus if it starts first.
        for dev in queue:
            if dev.get('is_bridge') and dev.get('target'):
                interface = dev.get('interface') or 'can0'
                for _ in range(15):
                    await flash_mgr.ensure_canbus_up(interface)
                    if await flash_mgr.is_interface_up(interface):
                        break
                    await asyncio.sleep(1)
                else:
                    log(f'!!! {interface} did not come back up.\n')
        message, klipper_up = await _restore_services()
        log(message)
        if message.startswith('!!!'):
            task_store.fail_task(task_id)

    if klipper_up and flashed and not task_store.is_cancelled(task_id):
        await _verify_versions(task_id, flashed)
    return results, meta


async def _verify_versions(task_id: str, flashed: List[Dict[str, Any]]) -> None:
    """Ask Klipper what the flashed boards are really running."""
    log = lambda line: task_store.add_log(task_id, line)  # noqa: E731
    log('>>> Waiting for Klipper to report the flashed boards...\n')
    start = time.monotonic()
    nudged = False
    found: Dict[str, str] = {}
    while not found and time.monotonic() - start < VERIFY_TIMEOUT_S:
        await asyncio.sleep(2)
        mcus = await flash_mgr.get_mcu_versions()
        for info in mcus.values():
            version = info.get('version')
            if not version or version == 'unknown':
                continue
            ident = info.get('identifier') or ''
            if info.get('mcu_constants', {}).get('MCU') == 'linux':
                ident = 'linux_process'
            if ident:
                found[os.path.realpath(ident) if ident.startswith('/dev/') else ident] = version
        # Klipper that started before a board was back stays in error.
        if (
            not found
            and not nudged
            and time.monotonic() - start > VERIFY_TIMEOUT_S / 2
        ):
            nudged = True
            log('>>> Klipper is not ready yet. Sending FIRMWARE_RESTART...\n')
            await flash_mgr.trigger_firmware_restart()

    for dev in flashed:
        if dev['method'] == 'beacon':
            continue
        fid = dev['fleet_id']
        live = found.get(os.path.realpath(fid) if fid.startswith('/dev/') else fid)
        want = dev.get('expected_version', 'unknown')
        if live is None:
            log(
                f'>>> WARNING: {dev["name"]} was flashed, but Klipper has not '
                'reported it. Check that it is in printer.cfg and connected.\n'
            )
        elif want != 'unknown' and not live.startswith(want):
            log(f'!!! {dev["name"]} reports {live}, expected {want}.\n')
        else:
            log(f'>>> Verified: {dev["name"]} is running {live}.\n')


async def _run_builds(
    task_id: str, action: str, devices: List[Dict[str, Any]]
) -> Tuple[Dict[str, str], Set[str]]:
    """The batch build phase. Returns (label -> result, failed profiles)."""
    log = lambda line: task_store.add_log(task_id, line)  # noqa: E731
    build_results: Dict[str, str] = {}
    failed: Set[str] = set()
    log('>>> STARTING BATCH BUILD PHASE <<<\n')
    needed = get_batch_builds_needed(devices)
    excluded = get_excluded_batch_builds(devices, needed)
    had_builds_to_do = bool(needed)

    # Flash Ready only flashes what is flashable right now, so do not compile
    # for anything else.
    if 'flash-ready' in action and needed:
        ready_keys = set()
        for d in devices:
            if not d.get('profile') or is_excluded_from_batch(d):
                continue
            status = 'ready'
            if d.get('method') != 'linux':
                status = await flash_mgr.check_device_status(
                    d['id'],
                    d['method'],
                    dfu_id=d.get('dfu_id'),
                    is_bridge=d.get('is_bridge', False),
                    interface=d.get('interface') or 'can0',
                    serial_id=d.get('serial_id'),
                )
            if flashed_by_ready(status, d):
                ready_keys.add(
                    (d['profile'], d.get('custom_make_command') or None)
                )
        for key in needed - ready_keys:
            log(
                f'>>> Skipping build for {key[0]}: not ready to flash '
                '(use Flash All).\n'
            )
        needed &= ready_keys
        excluded = get_excluded_batch_builds(devices, needed)

    if not needed:
        if not any(d.get('profile') for d in devices):
            log('>>> No profiles assigned to fleet devices. Skipping build.\n')
        elif had_builds_to_do:
            log(
                '>>> No ready devices to flash, so nothing to build. '
                'Use Flash All to build and flash everything.\n'
            )
        else:
            log('>>> All profile targets are excluded from Build All.\n')

    def order(key: Tuple[str, Optional[str]]) -> Tuple[str, str]:
        return key[0], key[1] or ''

    for profile, custom_cmd in sorted(needed, key=order):
        if task_store.is_cancelled(task_id):
            break
        label = get_build_label(profile, custom_cmd)
        log(f'\n>>> BATCH BUILD: Starting {label}...\n')
        ok = await _build(task_id, profile, custom_cmd)
        build_results[label] = 'SUCCESS' if ok else 'FAILED'
        if not ok:
            failed.add(profile)
        log(f'>>> BATCH BUILD: Finished {label}\n')
    for profile, custom_cmd in sorted(excluded, key=order):
        build_results[get_build_label(profile, custom_cmd)] = 'EXCLUDED'
    return build_results, failed


async def _build(
    task_id: str, profile: str, custom_cmd: Optional[str]
) -> bool:
    """Build one profile. Unlike a flash, a cancel stops it right away."""
    ok = False
    stream = build_mgr.run_build(
        profile_config_path(profile), custom_make_command=custom_cmd
    )
    try:
        async for line in stream:
            task_store.add_log(task_id, line)
            ok = ok or '>>> Build successful!' in line
            if task_store.is_cancelled(task_id):
                return False
    except Exception as e:
        task_store.add_log(task_id, f'!!! Error during build: {e}\n')
        return False
    finally:
        await stream.aclose()
    return ok


def _log_summary(
    task_id: str,
    build_results: Dict[str, str],
    flash_results: Dict[str, str],
    flash_meta: Dict[str, Tuple[str, str]],
) -> None:
    log = lambda line: task_store.add_log(task_id, line)  # noqa: E731
    colors = {'SUCCESS': 'GREEN', 'SKIPPED': 'YELLOW', 'EXCLUDED': 'YELLOW'}
    log('\n======================== [SUMMARY] ========================\n')
    if build_results:
        log('\n  BUILD RESULTS:\n')
        for label, result in build_results.items():
            note = ' (excluded from Build All)' if result == 'EXCLUDED' else ''
            log(
                f'  [COLOR:{colors.get(result, "RED")}]  - {label}: '
                f'{result}{note}[/COLOR]\n'
            )
    if flash_results:
        log('\n  FLASH RESULTS:\n')
        rows = [('DEVICE', '[PROTOCOL, STATUS]', 'RESULT', 'REASON')]
        for name, result in flash_results.items():
            # "FAILED (reason)" -> "FAILED", "reason"
            word, _, reason = result.partition(' (')
            rows.append(
                (
                    name,
                    '[{}, {}]'.format(*flash_meta.get(name, ('-', '-'))),
                    word,
                    reason[:-1],
                )
            )
        widths = [max(len(r[i]) for r in rows) for i in range(3)]
        for i, row in enumerate(rows):
            cells = '   '.join(c.ljust(w) for c, w in zip(row, widths))
            line = f'{cells}   {row[3]}'.rstrip()
            if i == 0:
                log(f'      {line}\n')
            else:
                log(
                    f'  [COLOR:{colors.get(row[2], "RED")}]  - {line}[/COLOR]\n'
                )
    log('\n===========================================================\n')


@app.post('/batch/{action}')
async def batch_operation(
    action: str, keep_moonraker: bool = False
) -> Dict[str, str]:
    """Performs batch operations (build, flash-ready, flash-all, etc.)"""
    if action not in BATCH_ACTIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown batch action '{action}'. Expected one of: "
            f'{", ".join(BATCH_ACTIONS)}.',
        )
    if 'flash' in action:
        await _require_idle('flash')

    async def work(task_id: str) -> None:
        devices = await fleet_mgr.get_fleet()
        build_results: Dict[str, str] = {}
        flash_results: Dict[str, str] = {}
        flash_meta: Dict[str, Tuple[str, str]] = {}
        failed_builds: Set[str] = set()
        if 'build' in action:
            build_results, failed_builds = await _run_builds(
                task_id, action, devices
            )
        if 'flash' in action and not task_store.is_cancelled(task_id):
            # Again: a print can start while the builds run.
            reason = await _print_block()
            if reason:
                task_store.add_log(
                    task_id, f'\n!!! BATCH FLASH ABORTED: {reason}.\n'
                )
                task_store.fail_task(task_id)
                return
            task_store.tasks[task_id]['is_bus_task'] = True
            task_store.add_log(task_id, '\n>>> BATCH FLASH: Starting...\n')
            targets = []
            for i, dev in enumerate(devices):
                # Results are keyed by name, and names need not be unique.
                if any(d['name'] == dev['name'] for d in devices[:i]):
                    dev['name'] = f'{dev["name"]} ({dev["id"]})'
                result = None
                if is_excluded_from_batch(dev):
                    result = 'EXCLUDED (excluded from batch)'
                elif not dev.get('profile'):
                    result = 'SKIPPED (no profile assigned)'
                elif dev['profile'] in failed_builds:
                    # The artifact on disk is from an older build.
                    result = 'FAILED (build failed)'
                if result:
                    flash_results[dev['name']] = result
                    flash_meta[dev['name']] = (resolve_flash_protocol(dev), '-')
                else:
                    targets.append(dev)
            results, meta = await _flash_devices(
                task_id, targets, action, keep_moonraker
            )
            flash_results.update(results)
            flash_meta.update(meta)

        _log_summary(task_id, build_results, flash_results, flash_meta)
        failures = [
            r
            for r in [*build_results.values(), *flash_results.values()]
            if r.startswith('FAILED')
        ]
        if failures:
            task_store.fail_task(task_id)
            task_store.add_log(
                task_id, f'\n!!! BATCH FINISHED WITH {len(failures)} FAILURE(S)\n'
            )
        elif not task_store.is_cancelled(task_id):
            task_store.add_log(
                task_id, '\n>>> ALL BATCH OPERATIONS COMPLETED <<<\n'
            )

    return {'task_id': _launch(f'batch {action}', work)}


@app.get('/download/{profile}')
async def download_firmware(profile: str) -> FileResponse:
    """Downloads the firmware binary for the specified profile."""
    validate_profile_name(profile)
    fw_path: Optional[str] = resolve_firmware_path(
        profile, 'serial'
    )  # serial triggers .bin->.elf fallback

    if fw_path is None:
        raise HTTPException(
            status_code=404,
            detail='Firmware binary not found. Please build first.',
        )

    ext: str = os.path.splitext(fw_path)[1]
    return FileResponse(
        path=fw_path,
        filename=f'{profile}{ext}',
        media_type='application/octet-stream',
    )


@app.get('/fleet')
async def get_fleet(fast: bool = False) -> List[Dict[str, Any]]:
    """Returns the registered fleet of devices with status."""
    fleet: List[Dict[str, Any]] = await fleet_mgr.get_fleet()

    # Check for active tasks to get real-time status overrides
    status_overrides = {}
    is_task_running = False
    is_bus_task_running = False
    for tid, task in task_store.tasks.items():
        if not task.get('completed'):
            status_overrides.update(task.get('device_statuses', {}))
            is_task_running = True
            if task.get('is_bus_task'):
                is_bus_task_running = True

    # Check if locks are held
    can_locked = flash_mgr._can_lock.locked()
    dfu_locked = flash_mgr._dfu_lock.locked()

    if fast:
        for dev in fleet:
            # 1. Check overrides (e.g. "Flashing...")
            if dev['id'] in status_overrides:
                dev['status'] = status_overrides[dev['id']]
            # 2. Check if bus is busy (only if a task is actually running)
            elif dev['method'] == 'can' and can_locked and is_bus_task_running:
                dev['status'] = 'bus_busy'
            # 3. Default to querying
            else:
                dev['status'] = 'querying'

            if dev.get('serial_id'):
                if dev['serial_id'] in status_overrides:
                    dev['serial_status'] = status_overrides[dev['serial_id']]
                else:
                    dev['serial_status'] = 'querying'
            if dev.get('dfu_id'):
                if dev['dfu_id'] in status_overrides:
                    dev['dfu_status'] = status_overrides[dev['dfu_id']]
                elif dfu_locked and is_bus_task_running:
                    dev['dfu_status'] = 'bus_busy'
                else:
                    dev['dfu_status'] = 'querying'
        return fleet

    # A full scan covers every interface. Reuse it for all CAN nodes in this response.
    can_devices: Optional[List[Dict[str, str]]] = None
    for dev in fleet:
        # If we have a real-time override from an active task, use it
        if dev['id'] in status_overrides:
            dev['status'] = status_overrides[dev['id']]
        elif dev['method'] == 'can' and can_locked and is_bus_task_running:
            dev['status'] = 'bus_busy'
        else:
            if (
                dev['method'] == 'can'
                and not dev.get('is_bridge')
                and can_devices is None
            ):
                can_devices = await flash_mgr.discover_can_devices(
                    skip_moonraker=is_bus_task_running
                )
            # Skip moonraker if a bus task is running (services likely stopped)
            dev['status'] = await flash_mgr.check_device_status(
                dev['id'],
                dev['method'],
                dfu_id=dev.get('dfu_id'),
                skip_moonraker=is_bus_task_running,
                is_bridge=dev.get('is_bridge', False),
                interface=dev.get('interface', 'can0'),
                serial_id=dev.get('serial_id'),
                can_devices=can_devices,
            )

        if dev.get('serial_id'):
            if dev['serial_id'] in status_overrides:
                dev['serial_status'] = status_overrides[dev['serial_id']]
            else:
                dev['serial_status'] = await flash_mgr.check_device_status(
                    dev['serial_id'], 'serial', skip_moonraker=is_task_running
                )

            # If serial is offline but parent is in service, mark as inactive
            if dev['serial_status'] == 'offline' and dev['status'] == 'service':
                dev['serial_status'] = 'inactive'

        if dev.get('dfu_id'):
            if dev['dfu_id'] in status_overrides:
                dev['dfu_status'] = status_overrides[dev['dfu_id']]
            elif dfu_locked and is_bus_task_running:
                dev['dfu_status'] = 'bus_busy'
            else:
                dev['dfu_status'] = await flash_mgr.check_device_status(
                    dev['dfu_id'], 'dfu', skip_moonraker=is_task_running
                )

            # If the DFU device is offline but the parent is in service, mark as inactive
            if dev['dfu_status'] == 'offline' and dev['status'] == 'service':
                dev['dfu_status'] = 'inactive'
    return fleet


@app.post('/fleet/device')
async def save_device(device: Device) -> Dict[str, str]:
    """Registers or updates a device in the fleet."""
    data = device.dict()
    # Beacon devices are always excluded from batch operations
    if data.get('method') == 'beacon':
        data['exclude_from_batch'] = True
    await fleet_mgr.save_device(data)
    return {'message': 'Device saved to fleet'}


@app.post('/fleet/attach')
async def post_fleet_attach(req: AttachRequest) -> Dict[str, str]:
    """Attaches a discovered hardware ID to an existing fleet entry."""
    fleet: List[Dict[str, Any]] = await fleet_mgr.get_fleet()
    for dev in fleet:
        if dev['id'] == req.fleet_id:
            if req.method == 'dfu':
                dev['dfu_id'] = req.hardware_id
            elif req.method == 'serial':
                dev['serial_id'] = req.hardware_id
            await fleet_mgr.save_device(dev)
            return {'message': 'Device attached'}
    raise HTTPException(status_code=404, detail='Fleet device not found')


@app.delete('/fleet/device')
async def remove_device(device_id: str) -> Dict[str, str]:
    """Removes a device from the fleet."""
    await fleet_mgr.remove_device(device_id)
    return {'message': 'Device removed from fleet'}


@app.get('/fleet/versions')
async def get_fleet_versions() -> Dict[str, Any]:
    """Gets live version information for all fleet devices that are in service."""
    fleet = await fleet_mgr.get_fleet()
    mcu_versions = await flash_mgr.get_mcu_versions()

    version_info: Dict[str, Any] = {}
    beacon_client: Optional[httpx.AsyncClient] = None
    for dev in fleet:
        device_id = dev['id']
        dev_info: Dict[str, Any] = {
            'flashed_version': dev.get('flashed_version'),
            'flashed_commit': dev.get('flashed_commit'),
            'last_flashed': dev.get('last_flashed'),
            'live_version': None,
            'method': dev.get('method'),
            'remote_version': None,
        }

        # Try to find live version by device ID or check all MCU identifiers
        if device_id in mcu_versions:
            dev_info['live_version'] = mcu_versions[device_id].get('version')
        else:
            # Try to match by looking at all MCU identifiers
            for mcu_id, mcu_info in mcu_versions.items():
                if mcu_info.get('identifier') == device_id:
                    dev_info['live_version'] = mcu_info.get('version')
                    break

        # Special handling for Linux MCU - look for "mcu rpi" or any MCU with MCU="linux"
        if dev.get('method') == 'linux' and dev_info['live_version'] is None:
            for mcu_id, mcu_info in mcu_versions.items():
                mcu_constants = mcu_info.get('mcu_constants', {})
                if (
                    mcu_constants.get('MCU') == 'linux'
                    or 'rpi' in mcu_id.lower()
                    or 'host' in mcu_id.lower()
                ):
                    dev_info['live_version'] = mcu_info.get('version')
                    break

        # Beacon version: firmware from Klipper MCU query, repo info from update_manager
        if dev.get('method') == 'beacon':
            try:
                # Lazy-create client on first beacon device
                if beacon_client is None:
                    beacon_client = httpx.AsyncClient()

                # 1. Firmware version from Klipper MCU query (only if not already populated)
                if dev_info['live_version'] is None:
                    mcu_resp = await beacon_client.get(
                        'http://127.0.0.1:7125/printer/objects/query?mcu+beacon',
                        timeout=5.0,
                    )
                    if mcu_resp.status_code == 200:
                        mcu_beacon = (
                            mcu_resp.json()
                            .get('result', {})
                            .get('status', {})
                            .get('mcu beacon', {})
                        )
                        fw_version = mcu_beacon.get('mcu_version')
                        if fw_version:
                            dev_info['live_version'] = fw_version
                # 2. Always determine remote firmware version from beacon_klipper git history (cached)
                beacon_path = await flash_mgr.get_beacon_klipper_path()
                if beacon_path:
                    # Check cache before running git subprocesses
                    global \
                        _beacon_remote_version_cache, \
                        _beacon_remote_version_ts
                    now = time.time()
                    if (
                        _beacon_remote_version_cache is not None
                        and (now - _beacon_remote_version_ts)
                        < _beacon_remote_version_ttl_s
                    ):
                        dev_info['remote_version'] = (
                            _beacon_remote_version_cache
                        )
                    else:
                        # Cache miss or stale; fetch from git
                        remote_ver = await _get_beacon_remote_version(
                            beacon_path
                        )
                        if remote_ver:
                            dev_info['remote_version'] = remote_ver
                            _beacon_remote_version_cache = remote_ver
                            _beacon_remote_version_ts = now
                    # 3. Repo (beacon_klipper) version from update_manager (informational only)
                    um_resp = await beacon_client.get(
                        'http://127.0.0.1:7125/machine/update/status',
                        timeout=5.0,
                    )
                    if um_resp.status_code == 200:
                        vi = (
                            um_resp.json()
                            .get('result', {})
                            .get('version_info', {})
                        )
                        for key, info in vi.items():
                            if (
                                isinstance(info, dict)
                                and 'beacon' in key.lower()
                            ):
                                dev_info['repo_version'] = info.get('version')
                                dev_info['repo_remote_version'] = info.get(
                                    'remote_version'
                                )
                                break
            except Exception:
                pass

        version_info[device_id] = dev_info

    # Cleanup: close beacon client if created
    if beacon_client is not None:
        await beacon_client.aclose()

    return version_info


@app.get('/devices/discover')
async def discover_devices() -> Dict[str, List[Dict[str, Any]]]:
    """Discovers Serial, CAN, DFU, Linux process, and Beacon devices."""
    serial_devs: List[
        Dict[str, Any]
    ] = await flash_mgr.discover_serial_devices()
    can_devs: List[Dict[str, Any]] = await flash_mgr.discover_can_devices(
        force=True
    )
    dfu_devs: List[Dict[str, Any]] = await flash_mgr.discover_dfu_devices()
    linux_devs: List[Dict[str, Any]] = flash_mgr.discover_linux_process()
    beacon_devs: List[
        Dict[str, Any]
    ] = await flash_mgr.discover_beacon_devices()

    # Mark managed devices and enrich with fleet names
    fleet = await fleet_mgr.get_fleet()
    fleet_by_id = {d['id']: d for d in fleet}
    managed_ids = set(fleet_by_id.keys())
    for d in fleet:
        if d.get('serial_id'):
            managed_ids.add(d['serial_id'])
        if d.get('dfu_id'):
            managed_ids.add(d['dfu_id'])

    for category in [serial_devs, can_devs, dfu_devs, linux_devs, beacon_devs]:
        for dev in category:
            dev['managed'] = dev['id'] in managed_ids
            # Enrich with fleet name if managed
            if dev['id'] in fleet_by_id:
                dev['name'] = fleet_by_id[dev['id']]['name']

    return {
        'serial': serial_devs,
        'can': can_devs,
        'dfu': dfu_devs,
        'linux': linux_devs,
        'beacon': beacon_devs,
    }


@app.post('/flash')
async def flash_device(req: FlashRequest) -> StreamingResponse:
    """Flashes the specified profile to a device."""
    fleet = await fleet_mgr.get_fleet()
    dev: Dict[str, Any] = next(
        (dict(d) for d in fleet if d['id'] == req.device_id),
        {'id': req.device_id, 'name': req.device_id},
    )
    dev['method'] = req.method
    dev['profile'] = req.profile
    dev['dfu_id'] = req.dfu_id or dev.get('dfu_id')
    dev['baudrate'] = dev.get('baudrate') or req.baudrate
    dev['use_magic_baud'] = req.use_magic_baud or dev.get('use_magic_baud')
    if req.use_dfu_exit is not None:
        dev['use_dfu_exit'] = req.use_dfu_exit
        dev['dfu_exit_tested'] = True

    if req.method != 'beacon':
        if not req.profile:
            raise HTTPException(status_code=400, detail='No profile given.')
        problem = _preflight(dev)
        if problem:
            raise HTTPException(
                status_code=400,
                detail=f"Cannot flash profile '{req.profile}': {problem}.",
            )
    await _require_idle('flash')

    async def work(task_id: str) -> None:
        task_store.tasks[task_id]['is_bus_task'] = True
        results, _ = await _flash_devices(
            task_id, [dev], 'flash-all', req.keep_moonraker, explicit=True
        )
        result = results.get(dev['name'], 'NOT FLASHED (cancelled)')
        if result != 'SUCCESS':
            task_store.fail_task(task_id)
            task_store.add_log(task_id, f'!!! {dev["name"]}: {result}\n')

    return _stream_task(_launch(f'flash {dev["name"]}', work))


@app.post('/flash/reboot')
async def reboot_device(
    device_id: str, mode: str = 'katapult', method: Optional[str] = None
) -> StreamingResponse:
    """Reboots a device."""
    if mode not in ('katapult', 'dfu', 'regular', 'service'):
        raise HTTPException(status_code=400, detail=f"Unknown mode '{mode}'")
    await _require_idle('reboot devices')
    fleet: List[Dict[str, Any]] = await fleet_mgr.get_fleet()
    dev: Dict[str, Any] = next((d for d in fleet if d['id'] == device_id), {})

    async def work(task_id: str) -> None:
        task_store.tasks[task_id]['is_bus_task'] = True
        await _log_stream(
            task_id,
            flash_mgr.reboot_device(
                device_id,
                mode,
                method=method or dev.get('method', 'can'),
                interface=dev.get('interface') or 'can0',
                is_bridge=dev.get('is_bridge', False),
                serial_id=dev.get('serial_id'),
                dfu_id=dev.get('dfu_id'),
            ),
        )

    return _stream_task(_launch(f'reboot {dev.get("name", device_id)}', work))


@app.post('/debug/test_magic_baud')
async def test_magic_baud(
    device_id: str, full_cycle: bool = False
) -> StreamingResponse:
    """Tests the 1200bps magic baud trick on a device, optionally testing the full cycle."""
    await _require_idle('test DFU')
    fleet = await fleet_mgr.get_fleet()
    dev: Dict[str, Any] = next(
        (dict(d) for d in fleet if d['id'] == device_id),
        {'id': device_id, 'method': 'serial'},
    )

    async def work(task_id: str) -> None:
        log = lambda line: task_store.add_log(task_id, line)  # noqa: E731
        log(f'>>> Testing DFU cycle on {device_id} (full cycle: {full_cycle})...\n')
        port = await flash_mgr.device_usb_port(dev)
        found = await flash_mgr.find_bootloader(dev, port=port)
        if not found:
            await _log_stream(task_id, flash_mgr.reboot_to_dfu(device_id))
            for _ in range(10):
                if task_store.is_cancelled(task_id):
                    return
                found = await flash_mgr.find_bootloader(dev, port=port)
                if found:
                    break
                await asyncio.sleep(1)
        if not found or found[0] != 'dfu':
            log(
                f'!!! It entered Katapult ({found[1]}), not DFU.\n'
                if found
                else '!!! TIMEOUT: this board did not appear in DFU mode. '
                'Magic baud might not be supported.\n'
            )
            task_store.fail_task(task_id)
            return
        log(f'>>> SUCCESS: DFU device detected ({found[1]}).\n>>> PHASE1_SUCCESS\n')
        if not full_cycle:
            return

        log(">>> Phase 2: Testing 'Restart to Firmware' (DFU Exit)...\n")
        await _log_stream(
            task_id,
            flash_mgr.reboot_device(found[1], mode='service', method='dfu'),
        )
        for _ in range(10):
            await asyncio.sleep(1)
            path = await flash_mgr.resolve_serial_id(device_id)
            if path.startswith('/dev/') and os.path.exists(path):
                log('>>> PHASE2_SUCCESS\n>>> FULL CYCLE SUCCESSFUL.\n')
                return
        log('!!! TIMEOUT: Device did not return to serial mode. You may need to manually reset it.\n')
        task_store.fail_task(task_id)

    return _stream_task(_launch(f'DFU cycle test {device_id}', work))


@app.post('/api/self-update')
async def self_update(background_tasks: BackgroundTasks) -> Dict[str, str]:
    """Runs the update.sh script in the background."""
    _require_not_busy()  # The update restarts this service
    update_script: str = os.path.join(
        os.path.dirname(os.path.dirname(__file__)), 'update.sh'
    )
    if not os.path.exists(update_script):
        raise HTTPException(status_code=404, detail='Update script not found')

    try:
        repo_dir = os.path.dirname(os.path.dirname(__file__))
        branch_proc = await asyncio.create_subprocess_exec(
            'git',
            'rev-parse',
            '--abbrev-ref',
            'HEAD',
            cwd=repo_dir,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        branch_out, _ = await branch_proc.communicate()
        branch = branch_out.decode().strip() if branch_out else 'main'
        fetch_proc = await asyncio.create_subprocess_exec(
            'git',
            'fetch',
            'origin',
            cwd=repo_dir,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await fetch_proc.wait()
        reset_proc = await asyncio.create_subprocess_exec(
            'git',
            'reset',
            '--hard',
            f'origin/{branch}',
            cwd=repo_dir,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await reset_proc.wait()
    except Exception:
        logger.exception(
            'Git fetch/reset failed during self-update, proceeding with update.sh anyway'
        )

    def run_update() -> None:
        subprocess.Popen(['bash', update_script], start_new_session=True)

    background_tasks.add_task(run_update)
    return {'message': 'Update started. The service will restart shortly.'}


@app.get('/api/update-check')
async def update_check() -> Dict[str, Any]:
    """Compares local HEAD against the remote tracking branch."""
    repo_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    try:
        # Fetch latest
        fetch = await asyncio.create_subprocess_exec(
            'git',
            'fetch',
            'origin',
            cwd=repo_dir,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await fetch.wait()

        # Get current branch
        branch_proc = await asyncio.create_subprocess_exec(
            'git',
            'rev-parse',
            '--abbrev-ref',
            'HEAD',
            cwd=repo_dir,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        branch_out, _ = await branch_proc.communicate()
        branch = branch_out.decode().strip() if branch_out else 'main'

        # Get local and remote HEADs
        local_proc = await asyncio.create_subprocess_exec(
            'git',
            'rev-parse',
            'HEAD',
            cwd=repo_dir,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        local_out, _ = await local_proc.communicate()
        local_sha = local_out.decode().strip() if local_out else ''

        remote_proc = await asyncio.create_subprocess_exec(
            'git',
            'rev-parse',
            f'origin/{branch}',
            cwd=repo_dir,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        remote_out, _ = await remote_proc.communicate()
        remote_sha = remote_out.decode().strip() if remote_out else ''

        # Count commits behind
        behind = 0
        if local_sha and remote_sha and local_sha != remote_sha:
            count_proc = await asyncio.create_subprocess_exec(
                'git',
                'rev-list',
                '--count',
                f'HEAD..origin/{branch}',
                cwd=repo_dir,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            count_out, _ = await count_proc.communicate()
            behind = int(count_out.decode().strip()) if count_out else 0

        return {
            'update_available': behind > 0,
            'commits_behind': behind,
            'branch': branch,
            'local_commit': local_sha[:7],
            'remote_commit': remote_sha[:7],
        }
    except Exception:
        logger.debug('Update check failed', exc_info=True)
        return {
            'update_available': False,
            'commits_behind': 0,
            'branch': 'unknown',
            'local_commit': '',
            'remote_commit': '',
        }


@app.get('/api/backup/export')
async def backup_export():
    """Export a backup archive containing fleet.json and all profiles."""
    import zipfile
    import io
    from datetime import datetime

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
        # Metadata
        meta = {
            'version': app.version,
            'created_at': datetime.utcnow().isoformat() + 'Z',
            'format': 1,
        }
        zf.writestr('backup_meta.json', json.dumps(meta, indent=2))

        # Fleet registry
        fleet_path = os.path.join(DATA_DIR, 'fleet.json')
        if os.path.exists(fleet_path):
            zf.write(fleet_path, 'fleet.json')

        # Profiles
        profiles_dir = os.path.join(DATA_DIR, 'profiles')
        if os.path.isdir(profiles_dir):
            for fname in os.listdir(profiles_dir):
                fpath = os.path.join(profiles_dir, fname)
                if os.path.isfile(fpath):
                    zf.write(fpath, f'profiles/{fname}')

    buf.seek(0)
    timestamp = datetime.utcnow().strftime('%Y%m%d_%H%M%S')
    filename = f'klipperfleet_backup_{timestamp}.zip'
    return StreamingResponse(
        buf,
        media_type='application/zip',
        headers={'Content-Disposition': f'attachment; filename="{filename}"'},
    )


@app.post('/api/backup/import')
async def backup_import(request: Request):
    """Import a backup archive, restoring fleet.json and profiles."""
    import zipfile
    import io

    body = await request.body()
    if not body:
        raise HTTPException(status_code=400, detail='No file uploaded')

    try:
        buf = io.BytesIO(body)
        with zipfile.ZipFile(buf, 'r') as zf:
            names = zf.namelist()

            # Validate it's a KlipperFleet backup
            if 'backup_meta.json' not in names:
                raise HTTPException(
                    status_code=400,
                    detail='Invalid backup file: missing backup_meta.json',
                )

            meta = json.loads(zf.read('backup_meta.json'))
            restored = {'fleet': False, 'profiles': []}

            # Restore fleet.json
            if 'fleet.json' in names:
                fleet_data = zf.read('fleet.json')
                # Validate JSON
                json.loads(fleet_data)
                fleet_path = os.path.join(DATA_DIR, 'fleet.json')
                with open(fleet_path, 'wb') as f:
                    f.write(fleet_data)
                restored['fleet'] = True

            # Restore profiles
            profiles_dir = os.path.join(DATA_DIR, 'profiles')
            os.makedirs(profiles_dir, exist_ok=True)
            for name in names:
                if name.startswith('profiles/') and not name.endswith('/'):
                    fname = os.path.basename(name)
                    if not fname:
                        continue
                    # Security: reject path traversal
                    if '..' in fname or '/' in fname:
                        continue
                    dest = os.path.join(profiles_dir, fname)
                    with open(dest, 'wb') as f:
                        f.write(zf.read(name))
                    restored['profiles'].append(fname)

            return {
                'status': 'ok',
                'message': 'Backup restored successfully',
                'backup_version': meta.get('version', 'unknown'),
                'backup_date': meta.get('created_at', 'unknown'),
                'restored_fleet': restored['fleet'],
                'restored_profiles': restored['profiles'],
            }

    except zipfile.BadZipFile:
        raise HTTPException(
            status_code=400, detail='Invalid file: not a valid ZIP archive'
        )
    except json.JSONDecodeError:
        raise HTTPException(
            status_code=400,
            detail='Invalid backup: fleet.json is not valid JSON',
        )


REPO_UI_DIR: str = os.path.join(
    os.path.dirname(os.path.dirname(__file__)), 'ui'
)
DATA_UI_DIR: str = os.path.join(DATA_DIR, 'ui')

if os.path.exists(REPO_UI_DIR):
    app.mount('/', StaticFiles(directory=REPO_UI_DIR, html=True), name='ui')
elif os.path.exists(DATA_UI_DIR):
    app.mount('/', StaticFiles(directory=DATA_UI_DIR, html=True), name='ui')

if __name__ == '__main__':
    import uvicorn

    uvicorn.run(app, host='0.0.0.0', port=8321)
