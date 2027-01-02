from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException, BackgroundTasks, Request
from fastapi.responses import StreamingResponse, FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from typing import List, Dict, Any, Optional, AsyncGenerator, Tuple, Set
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


app = FastAPI(
    title='KlipperFleet API', version='1.6.2-alpha', lifespan=lifespan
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


def reconcile_flash_status(rechecked: str, original: Optional[str]) -> str:
    """Reconcile a post-service-stop re-check against the discovery status.

    A device present at discovery doesn't vanish when we stop services to flash.
    A running Klipper-mode CAN/serial MCU that wasn't rebooted into Katapult
    becomes undetectable once Moonraker is down and re-checks as 'offline'. In
    that case trust the discovery status so decisions and the summary reflect
    the device's real state."""
    if rechecked == 'offline' and original and original != 'offline':
        return original
    return rechecked


def skip_reason(status: str, device: Dict[str, Any]) -> str:
    """Human-readable reason a device was skipped during a batch flash, for the
    summary. Mirrors is_flashable_now(): the only legitimate skips are offline
    devices and Katapult devices still running Klipper that would need a reboot
    into the bootloader first (i.e. Flash All's job)."""
    if status == 'offline':
        return 'offline / unreachable'
    if status == 'service' and not flashes_directly(device):
        return 'needs reboot — use Flash All'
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

    def create_task(self, task_id: str) -> None:
        self._cleanup()
        self.tasks[task_id] = {
            'status': 'running',
            'logs': [],
            'completed': False,
            'cancelled': False,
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
            self.tasks[task_id]['logs'].append(
                '\n!!! TASK CANCELLED BY USER !!!\n'
            )

    def is_cancelled(self, task_id: str) -> bool:
        return self.tasks.get(task_id, {}).get('cancelled', False)

    def complete_task(self, task_id: str, status: str = 'completed') -> None:
        if task_id in self.tasks:
            if not self.tasks[task_id]['cancelled']:
                self.tasks[task_id]['status'] = status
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


def _claim_hardware(what: str) -> None:
    """Reserve the printer/build tree, or 409 if a run is already in progress."""
    global _hardware_busy
    if _hardware_busy is not None:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Busy: '{_hardware_busy}' is already running. Wait for it to "
                'finish or cancel it first.'
            ),
        )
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
    use_dfu_exit: Optional[bool] = True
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
    for ext in ['.bin', '.elf', '.elf.hex', '.build_info.json']:
        old_artifact = os.path.join(ARTIFACTS_DIR, f'{name}{ext}')
        new_artifact = os.path.join(ARTIFACTS_DIR, f'{body.new_name}{ext}')
        if os.path.exists(old_artifact):
            os.rename(old_artifact, new_artifact)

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

    _claim_hardware(f'build {profile}')
    task_id: str = f'task_{uuid.uuid4().hex[:12]}'
    task_store.create_task(task_id)

    async def generate() -> AsyncGenerator[str, None]:
        try:
            async for log in build_mgr.run_build(
                config_path, custom_make_command=custom_make_command
            ):
                if task_store.is_cancelled(task_id):
                    break
                yield log
        finally:
            task_store.complete_task(task_id)
            _release_hardware()

    return StreamingResponse(
        generate(), media_type='text/plain', headers={'X-Task-Id': task_id}
    )


async def manage_klipper_services(
    action: str, keep_moonraker: bool = False
) -> str:
    """Stops or starts all Klipper-related services.

    keep_moonraker leaves Moonraker running: restarting it can drop power
    devices it controls (issue #43).
    """
    try:
        cmd_list_str: str = "systemctl list-units --type=service --all --no-legend 'klipper*' 'moonraker*' | awk '{print $1}'"
        process: Process = await asyncio.create_subprocess_shell(
            cmd_list_str,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await process.communicate()
        services: List[str] = stdout.decode().splitlines()

        target_services: List[str] = [
            s
            for s in services
            if s and s != 'klipperfleet.service' and s.endswith('.service')
            and not (keep_moonraker and s.startswith('moonraker'))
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

        for service in target_services:
            cmd: List[str] = ['sudo', '-n', 'systemctl', action, service]
            proc: Process = await asyncio.create_subprocess_exec(*cmd)
            await proc.wait()

        past_tense = {
            'stop': 'Stopped',
            'start': 'Started',
            'restart': 'Restarted',
        }
        return f'>>> Successfully {past_tense.get(action, action)}: {", ".join(target_services)}\n'
    except Exception as e:
        return f'>>> Error managing services: {str(e)}\n'


async def get_services_status():
    """Returns the status of Klipper and Moonraker services."""
    try:
        cmd = "systemctl list-units --type=service --all --no-legend 'klipper*' 'moonraker*' | awk '{print $1, $3, $4}'"
        process: Process = await asyncio.create_subprocess_shell(
            cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        stdout, _ = await process.communicate()
        lines: List[str] = stdout.decode().splitlines()

        status = []
        for line in lines:
            parts: List[str] = line.split()
            if len(parts) >= 3:
                name, active_state, sub_state = parts[0], parts[1], parts[2]
                if name == 'klipperfleet.service':
                    continue
                status.append(
                    {
                        'name': name,
                        'active': active_state == 'active',
                        'status': sub_state,
                    }
                )
        return status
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


@app.post('/batch/{action}')
async def batch_operation(
    action: str, background_tasks: BackgroundTasks, keep_moonraker: bool = False
) -> Dict[str, str]:
    """Performs batch operations (build, flash-ready, flash-all, etc.)"""
    if action not in BATCH_ACTIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown batch action '{action}'. Expected one of: "
            f'{", ".join(BATCH_ACTIONS)}.',
        )
    _claim_hardware(f'batch {action}')
    task_id: str = f'task_{uuid.uuid4().hex[:12]}'
    task_store.create_task(task_id)

    async def run_task() -> None:
        services_stopped = False
        # Result tracking for summary
        build_results: Dict[str, str] = {}  # build label -> "SUCCESS"/"FAILED"/"EXCLUDED"
        flash_results: Dict[
            str, str
        ] = {}  # device_name -> "SUCCESS"/"SKIPPED"/"FAILED"
        # device_name -> (flash protocol, live status) for the summary table
        flash_meta: Dict[str, Tuple[str, str]] = {}

        try:
            devices: List[Dict[str, Any]] = await fleet_mgr.get_fleet()

            # 1. Build phase
            if 'build' in action:
                if task_store.is_cancelled(task_id):
                    return
                task_store.add_log(
                    task_id, '>>> STARTING BATCH BUILD PHASE <<<\n'
                )
                # Deduplicate by (profile, custom_make_command) to handle
                # devices with custom build steps. Build-excluded devices do
                # not request builds, but still appear in the summary below.
                builds_needed = get_batch_builds_needed(devices)
                excluded_builds = get_excluded_batch_builds(
                    devices, builds_needed
                )
                had_profiles = any(d.get('profile') for d in devices)
                # Whether anything needed building before flash-ready pruning,
                # so the "nothing to build" message can tell "all excluded"
                # apart from "nothing was ready to flash".
                had_builds_to_do = bool(builds_needed)

                # For "Flash Ready", only build profiles whose devices will
                # actually be flashed. No point compiling firmware for Katapult
                # MCUs in service, offline devices, or excluded ones — Flash
                # Ready won't flash them without a reboot (that's Flash All).
                # Services are still running here, so status checks are accurate.
                if 'flash-ready' in action and builds_needed:
                    ready_keys = set()
                    for d in devices:
                        if (
                            not d.get('profile')
                            or d.get('exclude_from_batch')
                            or d.get('exclude_from_build')
                        ):
                            continue
                        if d.get('method') == 'linux':
                            will_flash = True
                        else:
                            st = await flash_mgr.check_device_status(
                                d['id'],
                                d['method'],
                                dfu_id=d.get('dfu_id'),
                                is_bridge=d.get('is_bridge', False),
                                interface=d.get('interface', 'can0'),
                                serial_id=d.get('serial_id'),
                            )
                            will_flash = flashed_by_ready(st, d)
                        if will_flash:
                            ready_keys.add(
                                (
                                    d['profile'],
                                    d.get('custom_make_command') or None,
                                )
                            )
                    for key in list(builds_needed):
                        if key not in ready_keys:
                            task_store.add_log(
                                task_id,
                                f'>>> Skipping build for {key[0]} — not ready '
                                f'to flash (use Flash All).\n',
                            )
                            builds_needed.discard(key)
                    excluded_builds = get_excluded_batch_builds(
                        devices, builds_needed
                    )

                if not builds_needed:
                    if had_profiles and not had_builds_to_do:
                        msg = (
                            '>>> All profile targets are excluded from Build All. '
                            'Skipping build.\n'
                        )
                    elif had_profiles:
                        msg = (
                            '>>> No ready devices to flash — nothing to build. '
                            'Use Flash All to build and flash everything.\n'
                        )
                    else:
                        msg = (
                            '>>> No profiles assigned to fleet devices. '
                            'Skipping build.\n'
                        )
                    task_store.add_log(task_id, msg)
                else:
                    for profile, custom_cmd in sorted(builds_needed, key=lambda k: (k[0], k[1] or '')):
                        if task_store.is_cancelled(task_id):
                            return
                        label = get_build_label(profile, custom_cmd)
                        task_store.add_log(
                            task_id,
                            f'\n>>> BATCH BUILD: Starting {label}...\n',
                        )
                        config_path: str = profile_config_path(profile)
                        build_success = True
                        async for log in build_mgr.run_build(config_path, custom_make_command=custom_cmd):
                            if task_store.is_cancelled(task_id):
                                return
                            task_store.add_log(task_id, log)
                            if '!!! Error' in log or 'Build failed' in log:
                                build_success = False
                        build_results[label] = (
                            'SUCCESS' if build_success else 'FAILED'
                        )
                        task_store.add_log(
                            task_id, f'>>> BATCH BUILD: Finished {label}\n'
                        )

                for profile, custom_cmd in sorted(excluded_builds, key=lambda k: (k[0], k[1] or '')):
                    build_results[get_build_label(profile, custom_cmd)] = (
                        'EXCLUDED'
                    )

            # 2. Flash phase
            if 'flash' in action:
                if task_store.is_cancelled(task_id):
                    return

                # Safety: refuse to flash while a print is in progress
                print_status = await flash_mgr.check_printer_printing()
                if print_status['printing']:
                    task_store.add_log(
                        task_id,
                        f'\n!!! BATCH FLASH ABORTED: Printer is currently {print_status["state"]}'
                        f' (file: {print_status["filename"]}). Cannot flash during a print.\n',
                    )
                    task_store.complete_task(task_id)
                    return

                task_store.tasks[task_id]['is_bus_task'] = True
                task_store.add_log(task_id, '\n>>> BATCH FLASH: Starting...\n')

                # Filter out devices excluded from batch operations
                excluded_devices = [
                    d for d in devices if is_excluded_from_batch(d)
                ]
                devices = [
                    d for d in devices if not is_excluded_from_batch(d)
                ]
                if excluded_devices:
                    excluded_names = ', '.join(
                        d['name'] for d in excluded_devices
                    )
                    task_store.add_log(
                        task_id, f'>>> Excluding from batch: {excluded_names}\n'
                    )
                    for excl_dev in excluded_devices:
                        flash_results[excl_dev['name']] = 'EXCLUDED'
                        flash_meta[excl_dev['name']] = (
                            resolve_flash_protocol(excl_dev),
                            '—',
                        )

                task_store.add_log(
                    task_id,
                    '>>> Checking device statuses before stopping services...\n',
                )

                # Normalize direct-flash profiles (AVR, SAM) so they are never sent
                # through the Katapult path, even if the user hasn't explicitly set
                # is_katapult: false in the fleet. resolve_flash_protocol() infers the
                # same thing from the profile, but stamping the flag keeps any direct
                # is_katapult reads consistent too.
                for dev in devices:
                    if dev.get('profile') and _is_direct_flash_profile(
                        dev['profile']
                    ):
                        dev['is_katapult'] = False

                # Issue #16: Auto-correct method for USB-to-CAN bridges whose device_id
                # is a /dev/ serial path but method is "can".  These bridges connect via
                # USB and must flash via serial (Katapult) or DFU, never CAN.
                for dev in devices:
                    if dev['method'] == 'can' and dev['id'].startswith('/dev/'):
                        task_store.add_log(
                            task_id,
                            f'>>> Auto-correcting method for {dev["name"]}: '
                            f'{dev["id"]} is a serial path, switching from CAN to serial.\n',
                        )
                        dev['method'] = 'serial'
                        dev['is_katapult'] = True

                # Pre-discover CAN devices while Moonraker is still running to identify "In Service" nodes
                can_discovery: List[
                    Dict[str, str]
                ] = await flash_mgr.discover_can_devices()
                can_status_map: Dict[str, str] = {
                    d['id']: d.get('mode', 'offline') for d in can_discovery
                }

                reboot_tasks = []
                device_statuses = {}
                for dev in devices:
                    if task_store.is_cancelled(task_id):
                        return
                    if not dev.get('profile'):
                        continue

                    # Use cached CAN status if possible
                    if dev['method'] == 'can' and not dev.get('is_bridge'):
                        status: str = can_status_map.get(dev['id'], 'offline')
                    elif dev['method'] == 'can' and dev.get('is_bridge'):
                        # Bridges need full status check — they may be in serial Katapult mode
                        status = can_status_map.get(dev['id'])
                        if not status or status == 'offline':
                            status = await flash_mgr.check_device_status(
                                dev['id'],
                                dev['method'],
                                dfu_id=dev.get('dfu_id'),
                                is_bridge=True,
                                interface=dev.get('interface', 'can0'),
                                serial_id=dev.get('serial_id'),
                            )
                    else:
                        status: str = await flash_mgr.check_device_status(
                            dev['id'], dev['method']
                        )

                    device_statuses[dev['id']] = status
                    task_store.update_device_status(task_id, dev['id'], status)

                    # Save the original fleet ID before any reboot/flash may mutate dev['id']
                    dev['fleet_id'] = dev['id']

                    if status == 'service':
                        # Reboot non-bridge devices that need bootloader entry.
                        # Only "Flash All" reboots running MCUs into a bootloader;
                        # "Flash Ready" leaves them alone and flashes only what is
                        # already in a flashable state. Direct-flash devices
                        # (AVR/SAM) flash in place and never need a reboot. Bridges
                        # are handled in the second phase to avoid killing the CAN
                        # bus prematurely.
                        needs_reboot = reboots_into_bootloader(action, dev)
                        if needs_reboot:
                            reboot_tasks.append(
                                {
                                    'original_id': dev[
                                        'fleet_id'
                                    ],  # Use saved fleet ID (set above for all devices)
                                    'id': dev['id'],
                                    'method': dev['method'],
                                    'name': dev['name'],
                                    'use_magic_baud': dev.get(
                                        'use_magic_baud', False
                                    ),
                                    'interface': dev.get('interface', 'can0'),
                                    'baudrate': dev.get('baudrate', 250000),
                                    'dfu_id': dev.get('dfu_id'),
                                }
                            )

                # Stop services early to clear the bus for flashing
                task_store.add_log(
                    task_id, await manage_klipper_services('stop', keep_moonraker)
                )
                services_stopped = True

                # Record initial serial devices to avoid misidentifying bridges later
                initial_serials: List[str] = [
                    d['id']
                    for d in await flash_mgr.discover_serial_devices(
                        skip_moonraker=True
                    )
                ]

                if reboot_tasks:
                    if task_store.is_cancelled(task_id):
                        return
                    await asyncio.sleep(2)

                    has_manual_dfu = False
                    for dev_info in reboot_tasks:
                        if task_store.is_cancelled(task_id):
                            return
                        if dev_info['method'] == 'dfu':
                            if dev_info.get('use_magic_baud'):
                                task_store.add_log(
                                    task_id,
                                    f'>>> Requesting DFU reboot for {dev_info["name"]} ({dev_info["id"]})...\n',
                                )
                                async for log in flash_mgr.reboot_to_dfu(
                                    dev_info['id']
                                ):
                                    if task_store.is_cancelled(task_id):
                                        return
                                    task_store.add_log(task_id, log)
                            else:
                                task_store.add_log(
                                    task_id,
                                    f'>>> MANUAL DFU ENTRY REQUIRED for {dev_info["name"]}. Please trigger DFU mode now (button/jumper).\n',
                                )
                                has_manual_dfu = True
                        else:
                            task_store.add_log(
                                task_id,
                                f'>>> Requesting Katapult reboot for {dev_info["name"]} ({dev_info["id"]})...\n',
                            )
                            async for log in flash_mgr.reboot_to_katapult(
                                dev_info['id'],
                                dev_info['method'],
                                is_bridge=False,
                                baudrate=dev_info.get('baudrate', 250000),
                            ):
                                if task_store.is_cancelled(task_id):
                                    return
                                task_store.add_log(task_id, log)

                    wait_time: int = 60 if has_manual_dfu else 30
                    task_store.add_log(
                        task_id,
                        f'>>> Waiting for devices to enter flash mode (up to {wait_time}s)...\n',
                    )
                    for i in range(wait_time // 2):
                        if task_store.is_cancelled(task_id):
                            return
                        await asyncio.sleep(2)

                        interfaces_in_task = set(
                            d['interface']
                            for d in reboot_tasks
                            if d['method'] == 'can'
                        )

                        # Check if CAN interface is still up
                        for interface in interfaces_in_task:
                            if not await flash_mgr.is_interface_up(interface):
                                # If we are waiting for CAN devices, this is a problem
                                task_store.add_log(
                                    task_id,
                                    f'!!! CAN interface ({interface}) is DOWN. A bridge may have rebooted unexpectedly.\n',
                                )
                                task_store.add_log(
                                    task_id,
                                    f'>>> Attempting to bring {interface} back up...\n',
                                )
                                await flash_mgr.ensure_canbus_up(interface)

                        ready_count = 0
                        for dev_info in reboot_tasks:
                            # Handle mode switching (Serial -> DFU)
                            current_method = dev_info['method']
                            current_id = dev_info['id']
                            original_id = dev_info['original_id']

                            # 1. Check if it switched to DFU mode
                            resolved_dfu_id: str = (
                                await flash_mgr.resolve_dfu_id(
                                    current_id,
                                    known_dfu_id=dev_info.get('dfu_id'),
                                )
                            )
                            if resolved_dfu_id != current_id:
                                # It's in DFU mode now!
                                task_store.add_log(
                                    task_id,
                                    f'>>> Device {dev_info["name"]} detected in DFU mode: {resolved_dfu_id}\n',
                                )

                                # Update the main devices list using the original_id
                                for d in devices:
                                    if d['id'] == original_id:
                                        d['id'] = resolved_dfu_id
                                        d['method'] = 'dfu'
                                        break

                                # Update dev_info for the rest of this loop and future iterations
                                dev_info['id'] = resolved_dfu_id
                                dev_info['method'] = 'dfu'
                                current_id = resolved_dfu_id
                                current_method = 'dfu'

                            # 2. If still serial, check if the ID changed (e.g. Klipper -> Katapult)
                            elif current_method == 'serial':
                                new_id: str = await flash_mgr.resolve_serial_id(
                                    current_id
                                )
                                if new_id != current_id:
                                    task_store.add_log(
                                        task_id,
                                        f'>>> Device {dev_info["name"]} serial ID changed: {new_id}\n',
                                    )
                                    # Update the main devices list using the original_id
                                    for d in devices:
                                        if d['id'] == original_id:
                                            d['id'] = new_id
                                            break
                                    dev_info['id'] = new_id
                                    current_id = new_id

                            status: str = await flash_mgr.check_device_status(
                                current_id,
                                current_method,
                                dfu_id=dev_info.get('dfu_id'),
                                skip_moonraker=True,
                                is_bridge=dev_info.get('is_bridge', False),
                                interface=dev_info.get('interface', 'can0'),
                            )
                            task_store.update_device_status(
                                task_id, current_id, status
                            )
                            if status in ['ready', 'dfu']:
                                ready_count += 1

                        if ready_count == len(reboot_tasks):
                            # Count how many hardware devices are actually ready to be flashed
                            hw_ready_count = 0
                            for d in devices:
                                if d.get('profile') and d['method'] != 'linux':
                                    # Check status from task_store (which we just updated)
                                    if task_store.get_device_status(
                                        task_id, d['id']
                                    ) in ['ready', 'dfu']:
                                        hw_ready_count += 1

                            linux_count = len(
                                [
                                    d
                                    for d in devices
                                    if d.get('profile')
                                    and d['method'] == 'linux'
                                ]
                            )

                            msg = f'>>> All {hw_ready_count} hardware device{"s" if hw_ready_count != 1 else ""}'
                            if linux_count > 0:
                                msg += f' and {linux_count} Linux Process{"es" if linux_count > 1 else ""}'

                            verb = (
                                'is'
                                if (hw_ready_count + linux_count) == 1
                                else 'are'
                            )
                            msg += f' {verb} ready!\n'

                            task_store.add_log(task_id, msg)
                            break
                        task_store.add_log(
                            task_id,
                            f'>>> {ready_count}/{len(reboot_tasks)} hardware devices ready... (waiting)\n',
                        )

                # 2b. Actual flashing
                # Sort: Non-bridges first, Bridges last
                sorted_devices: List[Dict[str, Any]] = sorted(
                    devices, key=lambda x: 1 if x.get('is_bridge') else 0
                )

                for dev in sorted_devices:
                    if task_store.is_cancelled(task_id):
                        return
                    if not dev.get('profile'):
                        continue

                    # Check status (now bridge-aware)
                    status: str = await flash_mgr.check_device_status(
                        dev['id'],
                        dev['method'],
                        dfu_id=dev.get('dfu_id'),
                        skip_moonraker=True,
                        is_bridge=dev.get('is_bridge', False),
                        interface=dev.get('interface', 'can0'),
                        serial_id=dev.get('serial_id'),
                    )

                    # Don't let a running MCU that's merely undetectable with
                    # services stopped (e.g. an un-rebooted Klipper CAN node
                    # under Flash Ready) be mistaken for offline.
                    status = reconcile_flash_status(
                        status,
                        device_statuses.get(dev.get('fleet_id', dev['id'])),
                    )

                    task_store.update_device_status(task_id, dev['id'], status)

                    # Record protocol + live status for the summary table.
                    flash_meta[dev['name']] = (
                        resolve_flash_protocol(dev),
                        status,
                    )

                    should_flash = False
                    if 'flash-all' in action:
                        should_flash = True
                    elif 'flash-ready' in action:
                        should_flash = is_flashable_now(status, dev)

                    if should_flash:
                        # CAN bridge already in Katapult serial mode: switch to serial flash
                        if (
                            dev.get('is_bridge')
                            and dev['method'] == 'can'
                            and status == 'ready'
                            and dev.get('serial_id')
                        ):
                            serial_path = dev['serial_id']
                            if os.path.exists(serial_path):
                                task_store.add_log(
                                    task_id,
                                    f'>>> Bridge {dev["name"]} is already in Katapult mode (serial): {serial_path}\n',
                                )
                                dev['id'] = serial_path
                                dev['method'] = 'serial'

                        if dev.get('is_bridge') and status == 'service':
                            if dev['method'] == 'dfu':
                                task_store.add_log(
                                    task_id,
                                    f'>>> Rebooting Bridge Host {dev["name"]} to DFU mode...\n',
                                )
                                # Resolve the serial ID to trigger the reboot
                                serial_id: str = (
                                    await flash_mgr.resolve_serial_id(dev['id'])
                                )
                                async for log in flash_mgr.reboot_to_dfu(
                                    serial_id
                                ):
                                    if task_store.is_cancelled(task_id):
                                        return
                                    task_store.add_log(task_id, log)

                                task_store.add_log(
                                    task_id,
                                    '>>> Waiting for bridge to enter DFU mode...\n',
                                )
                                await asyncio.sleep(2)
                                dfu_device: Optional[str] = None
                                for _ in range(30):
                                    if task_store.is_cancelled(task_id):
                                        return
                                    await asyncio.sleep(1)
                                    current_dfus: List[
                                        Dict[str, str]
                                    ] = await flash_mgr.discover_dfu_devices()
                                    if current_dfus:
                                        # If there's only one, it's ours. If multiple, we'd need better matching,
                                        # but usually there's only one bridge being flashed at a time.
                                        dfu_device = current_dfus[0]['id']
                                        break

                                if dfu_device:
                                    dev['id'] = dfu_device
                                    status = 'ready'
                                    task_store.add_log(
                                        task_id,
                                        f'>>> Bridge is now in DFU mode: {dev["id"]}\n',
                                    )
                                else:
                                    task_store.add_log(
                                        task_id,
                                        '!!! Bridge did not enter DFU mode. Skipping.\n',
                                    )
                                    flash_results[dev['name']] = (
                                        'FAILED (DFU timeout)'
                                    )
                                    continue
                            else:
                                task_store.add_log(
                                    task_id,
                                    f'>>> Rebooting Bridge Host {dev["name"]} to Katapult...\n',
                                )

                                # 1. Trigger the reboot
                                async for log in flash_mgr.reboot_to_katapult(
                                    dev['id'],
                                    dev['method'],
                                    dev.get('interface', 'can0'),
                                    is_bridge=True,
                                    baudrate=dev.get('baudrate', 250000),
                                ):
                                    if task_store.is_cancelled(task_id):
                                        return
                                    task_store.add_log(task_id, log)

                                # 2. Wait for it to reappear as a SERIAL device (Katapult mode)
                                task_store.add_log(
                                    task_id,
                                    '>>> Waiting for bridge to enter Katapult mode (Serial)...\n',
                                )
                                await asyncio.sleep(2)
                                new_device: Optional[str] = None
                                for _ in range(30):
                                    if task_store.is_cancelled(task_id):
                                        return
                                    await asyncio.sleep(1)
                                    current_serials: List[
                                        Dict[str, str]
                                    ] = await flash_mgr.discover_serial_devices(
                                        skip_moonraker=True
                                    )
                                    current_ids: List[str] = [
                                        d['id'] for d in current_serials
                                    ]

                                    # Look for a NEW serial device
                                    for cid in current_ids:
                                        if cid not in initial_serials:
                                            new_device = cid
                                            break
                                    if new_device:
                                        break

                                    # Fallback: look for ANY Katapult device
                                    for d in current_serials:
                                        if (
                                            'katapult' in d['id'].lower()
                                            or 'canboot' in d['id'].lower()
                                        ):
                                            new_device = d['id']
                                            break
                                    if new_device:
                                        break

                                if new_device:
                                    dev['id'] = new_device
                                    dev['method'] = 'serial'
                                    status = 'ready'
                                    task_store.add_log(
                                        task_id,
                                        f'>>> Bridge is now ready: {dev["id"]}\n',
                                    )
                                else:
                                    task_store.add_log(
                                        task_id,
                                        '!!! Bridge did not enter Katapult mode. Skipping.\n',
                                    )
                                    flash_results[dev['name']] = (
                                        'FAILED (Katapult timeout)'
                                    )
                                    continue

                        # Direct-flash devices (e.g. AVR/SAM) flash in place without a bootloader
                        is_direct_serial = flashes_directly(dev)
                        if (
                            status not in ['ready', 'dfu']
                            and dev['method'] != 'linux'
                            and not is_direct_serial
                        ):
                            reason = skip_reason(status, dev)
                            task_store.add_log(
                                task_id,
                                f'!!! Skipping {dev["name"]} ({dev["id"]}) - {reason}.\n',
                            )
                            flash_results[dev['name']] = f'SKIPPED ({reason})'
                            continue

                        task_store.add_log(
                            task_id,
                            f'\n>>> FLASHING {dev["name"]} ({dev["id"]}) with {dev["profile"]}...\n',
                        )
                        firmware_path: Optional[str] = resolve_firmware_path(
                            dev['profile'], dev['method']
                        )

                        if firmware_path is None:
                            task_store.add_log(
                                task_id,
                                f'!!! Error: Firmware for {dev["profile"]} not found. Skipping.\n',
                            )
                            flash_results[dev['name']] = 'FAILED (no firmware)'
                            continue

                        task_store.update_device_status(
                            task_id, dev['id'], 'flashing'
                        )
                        batch_flash_ok = False
                        try:
                            if flashes_directly(dev):
                                # Direct-flash device — flash via make flash (handles AVR, SAM, etc.)
                                config_path: str = profile_config_path(
                                    dev['profile']
                                )
                                async for log in flash_mgr.flash_make(
                                    dev['id'], firmware_path, config_path
                                ):
                                    if task_store.is_cancelled(task_id):
                                        return
                                    if (
                                        '>>> Flashing successful!' in log
                                        or '>>> Flash operation complete.'
                                        in log
                                    ):
                                        batch_flash_ok = True
                                    task_store.add_log(task_id, log)
                            elif dev['method'] == 'serial':
                                # Resolve ID in case it changed during reboot (e.g. Klipper -> Katapult)
                                resolved_id: str = (
                                    await flash_mgr.resolve_serial_id(dev['id'])
                                )
                                if resolved_id != dev['id']:
                                    task_store.add_log(
                                        task_id,
                                        f'>>> Resolved serial ID: {dev["id"]} -> {resolved_id}\n',
                                    )

                                async for log in flash_mgr.flash_serial(
                                    resolved_id,
                                    firmware_path,
                                    baudrate=dev.get('baudrate', 250000),
                                ):
                                    if task_store.is_cancelled(task_id):
                                        return
                                    if '>>> Flashing successful!' in log:
                                        batch_flash_ok = True
                                    task_store.add_log(task_id, log)
                            elif dev['method'] == 'can':
                                interface = dev.get('interface', 'can0')
                                if not await flash_mgr.is_interface_up(
                                    interface
                                ):
                                    raise IOError(
                                        f'CAN interface ({interface}) is DOWN. Cannot flash device.'
                                    )
                                async for log in flash_mgr.flash_can(
                                    dev['id'], firmware_path, interface
                                ):
                                    if task_store.is_cancelled(task_id):
                                        return
                                    if '>>> Flashing successful!' in log:
                                        batch_flash_ok = True
                                    task_store.add_log(task_id, log)
                            elif dev['method'] == 'dfu':
                                # strict: this ID is about to receive firmware.
                                # The loose "only one DFU device, must be the
                                # target" guess is fine for a status readout,
                                # not for choosing what to overwrite.
                                resolved_id: str = (
                                    await flash_mgr.resolve_dfu_id(
                                        dev['id'],
                                        known_dfu_id=dev.get('dfu_id'),
                                        strict=True,
                                    )
                                )
                                offset: Optional[str] = get_flash_offset(
                                    dev['profile']
                                )
                                if offset is None:
                                    task_store.add_log(
                                        task_id, _NO_OFFSET_MSG.format(
                                            profile=dev['profile']
                                        )
                                    )
                                    flash_results[dev['name']] = (
                                        'FAILED (no bootloader offset)'
                                    )
                                    continue
                                async for log in flash_mgr.flash_dfu(
                                    resolved_id,
                                    firmware_path,
                                    address=offset,
                                    leave=dev.get('use_dfu_exit', True),
                                ):
                                    if task_store.is_cancelled(task_id):
                                        return
                                    if (
                                        '>>> Flashing successful!' in log
                                        or '>>> Flash operation complete.'
                                        in log
                                    ):
                                        batch_flash_ok = True
                                    task_store.add_log(task_id, log)
                            elif dev['method'] == 'linux':
                                async for log in flash_mgr.flash_linux(
                                    firmware_path
                                ):
                                    if task_store.is_cancelled(task_id):
                                        return
                                    if (
                                        '>>> Linux MCU binary installed successfully.'
                                        in log
                                    ):
                                        batch_flash_ok = True
                                    task_store.add_log(task_id, log)

                            if batch_flash_ok:
                                task_store.update_device_status(
                                    task_id, dev['id'], 'ready'
                                )
                                flash_results[dev['name']] = 'SUCCESS'

                                # Update version info in fleet after successful flash
                                build_info = build_mgr.get_last_build_info(
                                    dev['profile']
                                )
                                if build_info:
                                    fleet_id = dev['fleet_id']
                                    await fleet_mgr.update_device_version(
                                        fleet_id, build_info
                                    )
                                    ver = build_info.get('version', 'unknown')
                                    commit = build_info.get('commit', 'unknown')
                                    task_store.add_log(
                                        task_id,
                                        f'>>> Version recorded: {ver} ({commit})\n',
                                    )

                                # Issue #17: Post-flash serial rescan for USB devices
                                fleet_id = dev['fleet_id']
                                if fleet_id.startswith('/dev/serial/by-id/'):
                                    task_store.add_log(
                                        task_id,
                                        '>>> Rescanning serial devices after flash...\n',
                                    )
                                    await asyncio.sleep(3)
                                    async for (
                                        log
                                    ) in flash_mgr.post_flash_rescan(
                                        fleet_id, initial_serials, fleet_mgr
                                    ):
                                        task_store.add_log(task_id, log)

                            else:
                                task_store.update_device_status(
                                    task_id, dev['id'], 'failed'
                                )
                                flash_results[dev['name']] = 'FAILED'
                        except Exception as e:
                            task_store.add_log(
                                task_id,
                                f'!!! Error flashing {dev["name"]}: {str(e)}\n',
                            )
                            task_store.update_device_status(
                                task_id, dev['id'], 'failed'
                            )
                            flash_results[dev['name']] = 'FAILED'
                    else:
                        reason = skip_reason(status, dev)
                        task_store.add_log(
                            task_id,
                            f'>>> Skipping {dev["name"]} ({reason})\n',
                        )
                        flash_results[dev['name']] = f'SKIPPED ({reason})'

                task_store.add_log(task_id, '\n>>> BATCH FLASH COMPLETED <<<\n')

            # Generate summary
            task_store.add_log(task_id, '\n')
            task_store.add_log(
                task_id,
                '======================== [SUMMARY] ========================\n',
            )

            # Build summary
            if build_results:
                task_store.add_log(task_id, '\n  BUILD RESULTS:\n')
                for profile, result in build_results.items():
                    if result == 'SUCCESS':
                        task_store.add_log(
                            task_id,
                            f'  [COLOR:GREEN]  - {profile}: {result}[/COLOR]\n',
                        )
                    elif result == 'EXCLUDED':
                        task_store.add_log(
                            task_id,
                            f'  [COLOR:YELLOW]  - {profile}: {result} '
                            '(excluded from Build All)[/COLOR]\n',
                        )
                    else:
                        task_store.add_log(
                            task_id,
                            f'  [COLOR:RED]  - {profile}: {result}[/COLOR]\n',
                        )

            # Flash summary — columnar: device, [protocol, status], result, reason.
            # protocol = how the board flashes (direct/katapult/dfu/linux);
            # status = its live mode when the flash ran (ready/service/dfu/offline).
            if flash_results:
                task_store.add_log(task_id, '\n  FLASH RESULTS:\n')

                def _meta_str(name: str) -> str:
                    proto, st = flash_meta.get(name, ('—', '—'))
                    return f'[{proto}, {st}]'

                def _split_result(result: str) -> Tuple[str, str]:
                    # "SKIPPED (reason)" / "FAILED (reason)" -> ("SKIPPED", "reason")
                    if result.endswith(')') and '(' in result:
                        i = result.index('(')
                        return result[:i].strip(), result[i + 1:-1]
                    if result == 'EXCLUDED':
                        return 'EXCLUDED', 'excluded from batch'
                    return result, ''

                rows = [
                    (n, _meta_str(n)) + _split_result(r)
                    for n, r in flash_results.items()
                ]
                name_w = max([len(r[0]) for r in rows] + [len('DEVICE')])
                meta_w = max(
                    [len(r[1]) for r in rows] + [len('[PROTOCOL, STATUS]')]
                )
                res_w = max([len(r[2]) for r in rows] + [len('RESULT')])
                task_store.add_log(
                    task_id,
                    f'      {"DEVICE":<{name_w}}   {"[PROTOCOL, STATUS]":<{meta_w}}'
                    f'   {"RESULT":<{res_w}}   SKIP REASON\n',
                )
                for name, meta, res_word, reason in rows:
                    line = (
                        f'  - {name:<{name_w}}   {meta:<{meta_w}}   '
                        f'{res_word:<{res_w}}   {reason}'
                    ).rstrip()
                    if res_word == 'SUCCESS':
                        color = 'GREEN'
                    elif res_word in ('SKIPPED', 'EXCLUDED'):
                        color = 'YELLOW'
                    else:
                        color = 'RED'
                    task_store.add_log(task_id, f'  [COLOR:{color}]{line}[/COLOR]\n')

            task_store.add_log(
                task_id,
                '\n===========================================================\n',
            )

            task_store.add_log(
                task_id, '\n>>> ALL BATCH OPERATIONS COMPLETED <<<\n'
            )

        except Exception as e:
            task_store.add_log(task_id, f'!!! CRITICAL ERROR: {str(e)}\n')
            task_store.complete_task(task_id, status='failed')
        finally:
            if services_stopped:
                task_store.add_log(task_id, '>>> Returning to service...\n')
                task_store.add_log(
                    task_id, await manage_klipper_services('start', keep_moonraker)
                )
            task_store.complete_task(task_id)
            _release_hardware()

    background_tasks.add_task(run_task)
    return {'task_id': task_id}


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
        if task.get('status') == 'running':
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
    # Safety: refuse to flash while a print is in progress
    print_status = await flash_mgr.check_printer_printing()
    if print_status['printing']:
        raise HTTPException(
            status_code=409,
            detail=f'Cannot flash while printing is in progress (state: {print_status["state"]}, file: {print_status["filename"]}). '
            'Wait for the print to finish or cancel it first.',
        )

    _claim_hardware(f'flash {req.device_id}')
    task_id: str = f'task_{uuid.uuid4().hex[:12]}'
    task_store.create_task(task_id)
    task_store.tasks[task_id]['is_bus_task'] = True

    # Beacon devices skip firmware resolution — update_firmware.py handles everything
    if req.method == 'beacon':

        async def generate_beacon() -> AsyncGenerator[str, None]:
            services_stopped = False
            try:
                beacon_path = await flash_mgr.get_beacon_klipper_path()
                if not beacon_path:
                    yield '!!! Error: beacon_klipper not found in Moonraker update_manager. '
                    yield 'Ensure beacon_klipper is configured in moonraker.conf [update_manager].\n'
                    return

                yield await manage_klipper_services('stop', req.keep_moonraker)
                services_stopped = True

                task_store.update_device_status(
                    task_id, req.device_id, 'flashing'
                )
                async for log in flash_mgr.flash_beacon(
                    req.device_id, beacon_path
                ):
                    if task_store.is_cancelled(task_id):
                        return
                    yield log

                task_store.update_device_status(
                    task_id, req.device_id, 'service'
                )
            except Exception as e:
                yield f'!!! Error during beacon flash: {str(e)}\n'
                yield '>>> Flashing Beacon failed!\n'
                task_store.update_device_status(
                    task_id, req.device_id, 'failed'
                )
            finally:
                if services_stopped:
                    yield await manage_klipper_services('start', req.keep_moonraker)
                task_store.complete_task(task_id)
                _release_hardware()

        return StreamingResponse(
            generate_beacon(),
            media_type='text/plain',
            headers={'X-Task-Id': task_id},
        )

    try:
        firmware_path: Optional[str] = resolve_firmware_path(
            req.profile, req.method
        )
        if firmware_path is None:
            raise HTTPException(
                status_code=400,
                detail=f"Firmware for profile '{req.profile}' not found. Please build first.",
            )
    except Exception:
        # The claim is only released by the streaming generator, which never
        # starts if we bail out here.
        _release_hardware()
        raise

    async def generate() -> AsyncGenerator[str, None]:
        services_stopped = False
        try:
            if task_store.is_cancelled(task_id):
                return

            # Stop services early to clear the bus
            yield await manage_klipper_services('stop', req.keep_moonraker)
            services_stopped = True

            # Query the fleet to determine the interface, baudrate, bridge and katapult settings for this device
            interface = 'can0'
            baudrate = req.baudrate if req.baudrate else 250000
            is_katapult = True  # Default to True for backward compatibility
            is_bridge = False
            fleet_serial_id: Optional[str] = None
            try:
                fleet = await fleet_mgr.get_fleet()
                for d in fleet:
                    if d.get('id') == req.device_id:
                        interface = d.get('interface', interface)
                        baudrate = d.get('baudrate', baudrate)
                        is_katapult = d.get('is_katapult', True)
                        is_bridge = d.get('is_bridge', False)
                        fleet_serial_id = d.get('serial_id')
                        break
            except Exception:
                logger.warning(
                    'Failed to read fleet for device %s, using defaults (interface=%s, baudrate=%s)',
                    req.device_id,
                    interface,
                    baudrate,
                    exc_info=True,
                )

            # Resolve how this device flashes (static protocol) once, from the
            # same logic the batch path uses. 'direct' devices (AVR/SAM) flash in
            # place with `make flash` and never reboot into a bootloader.
            flash_protocol = resolve_flash_protocol(
                {
                    'method': req.method,
                    'profile': req.profile,
                    'is_katapult': is_katapult,
                    'is_bridge': is_bridge,
                }
            )
            flashes_direct = flash_protocol == 'direct'
            if flashes_direct:
                is_katapult = False

            # Snapshot current serial devices BEFORE reboot (for diff-based detection)
            initial_serials: List[str] = [
                d['id']
                for d in await flash_mgr.discover_serial_devices(
                    skip_moonraker=True
                )
            ]
            new_serial_device: Optional[str] = None

            # 1. Check current status
            status: str = await flash_mgr.check_device_status(
                req.device_id,
                req.method,
                dfu_id=req.dfu_id,
                interface=interface,
                is_bridge=is_bridge,
                serial_id=fleet_serial_id,
            )
            task_store.update_device_status(task_id, req.device_id, status)

            # 2. Reboot if in service
            if status == 'service':
                if req.method == 'linux':
                    # Linux MCU doesn't need a reboot - services are already stopped
                    # and the binary will be installed directly.
                    yield '>>> Linux MCU: No reboot needed (binary install).\n'
                elif req.method == 'dfu' or (
                    req.method == 'serial' and req.dfu_id
                ):
                    if req.use_magic_baud:
                        yield f'>>> Rebooting {req.device_id} to DFU mode (Magic Baud)...\n'
                        async for log in flash_mgr.reboot_to_dfu(req.device_id):
                            if task_store.is_cancelled(task_id):
                                return
                            yield log
                    else:
                        yield f'!!! MANUAL ACTION REQUIRED: Please put {req.device_id} into DFU mode now (BOOT0 + RESET).\n'
                        yield '>>> Waiting for DFU device to appear...\n'
                        # Wait up to 60 seconds for manual entry
                        found = False
                        for _ in range(30):
                            if task_store.is_cancelled(task_id):
                                return
                            await asyncio.sleep(2)
                            resolved_dfu_id: str = (
                                await flash_mgr.resolve_dfu_id(
                                    req.device_id, known_dfu_id=req.dfu_id
                                )
                            )
                            dfu_devs: List[
                                Dict[str, str]
                            ] = await flash_mgr.discover_dfu_devices()
                            if any(
                                d['id'] == resolved_dfu_id for d in dfu_devs
                            ):
                                yield '>>> DFU device detected!\n'
                                found = True
                                break
                        if not found:
                            yield '!!! TIMEOUT: DFU device not found. Aborting flash.\n'
                            return
                elif flashes_direct:
                    # Direct-flash device (e.g. AVR/SAM) — no reboot needed.
                    # Services are already stopped; it will flash in place.
                    yield f'>>> Direct-flash device: Skipping bootloader reboot for {req.device_id}.\n'
                else:
                    yield f'>>> Rebooting {req.device_id} to Katapult mode...\n'
                    async for log in flash_mgr.reboot_to_katapult(
                        req.device_id, method=req.method, baudrate=baudrate
                    ):
                        if task_store.is_cancelled(task_id):
                            return
                        yield log

                if req.method != 'linux' and not flashes_direct:
                    yield '>>> Waiting for device to enter bootloader mode...\n'
                    await asyncio.sleep(2)  # Initial wait for USB bus to settle

                # Active wait for bootloader (up to 30s) - check both DFU and new serial devices
                # (Skip entirely for Linux MCU and direct-flash devices - no bootloader transition needed)
                skip_bootloader_wait = req.method == 'linux' or flashes_direct
                for _ in range(30) if not skip_bootloader_wait else []:
                    if task_store.is_cancelled(task_id):
                        return
                    await asyncio.sleep(1)

                    # Check if DFU device appeared
                    dfu_devs = await flash_mgr.discover_dfu_devices()
                    resolved = await flash_mgr.resolve_dfu_id(
                        req.device_id, known_dfu_id=req.dfu_id
                    )
                    if any(d['id'] == resolved for d in dfu_devs):
                        await asyncio.sleep(1)
                        break

                    # Check for NEW serial device (Katapult mode) using snapshot diff.
                    # Issue #16: CAN bridges drop the can0 interface when rebooted to
                    # Katapult and reappear as USB serial devices.  Detect them here.
                    if req.method == 'serial' or (
                        req.method == 'can' and is_bridge
                    ):
                        current_serials: List[
                            Dict[str, str]
                        ] = await flash_mgr.discover_serial_devices(
                            skip_moonraker=True
                        )
                        current_ids: List[str] = [
                            d['id'] for d in current_serials
                        ]

                        # Look for a NEW serial device that wasn't there before
                        for cid in current_ids:
                            if cid not in initial_serials:
                                new_serial_device = cid
                                yield f'>>> New serial device detected: {cid}\n'
                                break
                        if new_serial_device:
                            break

                        # Fallback: look for ANY Katapult/CanBoot device
                        for d in current_serials:
                            if (
                                'katapult' in d['id'].lower()
                                or 'canboot' in d['id'].lower()
                            ):
                                new_serial_device = d['id']
                                yield f'>>> Katapult device detected: {d["id"]}\n'
                                break
                        if new_serial_device:
                            break

            if task_store.is_cancelled(task_id):
                return

            # 3. Resolve ID and Method (in case it changed during reboot or is in a different mode)
            target_id: str = req.device_id
            actual_method: str = req.method

            # Issue #16: USB-to-CAN bridges drop the CAN bus when rebooted to
            # Katapult and reappear as USB serial devices.  If we detected a new
            # serial device during the wait loop, switch to serial flash.
            if actual_method == 'can' and is_bridge and new_serial_device:
                target_id = new_serial_device
                actual_method = 'serial'
                yield f'>>> Bridge is now in Katapult mode (serial): {target_id}\n'

            # CAN bridge already in Katapult serial mode (no reboot was needed)
            if (
                actual_method == 'can'
                and is_bridge
                and status == 'ready'
                and fleet_serial_id
            ):
                if os.path.exists(fleet_serial_id):
                    target_id = fleet_serial_id
                    actual_method = 'serial'
                    yield f'>>> Bridge already in Katapult mode (serial): {target_id}\n'

            # Fallback: if device_id is a /dev/ path but method is still CAN, auto-correct.
            if actual_method == 'can' and target_id.startswith('/dev/'):
                yield f'>>> Auto-correcting: {target_id} is a serial path, switching from CAN to serial flash.\n'
                actual_method = 'serial'

            # If the initial check already found it in DFU mode, lock to DFU immediately.
            # strict: the resolved ID selects what gets overwritten.
            if status == 'dfu':
                resolved_dfu_id: str = await flash_mgr.resolve_dfu_id(
                    req.device_id, known_dfu_id=req.dfu_id, strict=True
                )
                target_id = resolved_dfu_id
                actual_method = 'dfu'
                yield f'>>> Device detected in DFU mode. Switching to DFU flash method.\n'
            elif req.method in ['serial', 'dfu']:
                # Check DFU status first (strict: picks the flash target)
                resolved_dfu_id: str = await flash_mgr.resolve_dfu_id(
                    req.device_id, known_dfu_id=req.dfu_id, strict=True
                )
                dfu_devs: List[
                    Dict[str, str]
                ] = await flash_mgr.discover_dfu_devices()
                is_in_dfu: bool = any(
                    d['id'] == resolved_dfu_id for d in dfu_devs
                )

                if is_in_dfu:
                    target_id: str = resolved_dfu_id
                    actual_method = 'dfu'
                    if actual_method != req.method:
                        yield f'>>> Device detected in DFU mode. Switching to DFU flash method.\n'
                elif new_serial_device:
                    # Use the new device we found via snapshot diff
                    target_id = new_serial_device
                    actual_method = 'serial'
                    yield f'>>> Using detected Katapult device: {target_id}\n'
                else:
                    # Fallback to resolve_serial_id for cases where device ID didn't change
                    resolved_serial_id: str = await flash_mgr.resolve_serial_id(
                        req.device_id
                    )
                    if os.path.exists(resolved_serial_id):
                        target_id: str = resolved_serial_id
                        actual_method = 'serial'
                        if target_id != req.device_id:
                            yield f'>>> Resolved serial ID: {req.device_id} -> {target_id}\n'

            if task_store.is_cancelled(task_id):
                return

            # 4. Flash
            task_store.update_device_status(task_id, req.device_id, 'flashing')
            flash_succeeded = False
            try:
                if actual_method == 'serial' and flashes_direct:
                    # Direct-flash device — flash via make flash (handles AVR, SAM, etc.)
                    config_path: str = profile_config_path(req.profile)
                    async for log in flash_mgr.flash_make(
                        target_id, firmware_path, config_path
                    ):
                        if task_store.is_cancelled(task_id):
                            return
                        if (
                            '>>> Flashing successful!' in log
                            or '>>> Flash operation complete.' in log
                        ):
                            flash_succeeded = True
                        yield log
                elif actual_method == 'serial':
                    async for log in flash_mgr.flash_serial(
                        target_id, firmware_path, baudrate=baudrate
                    ):
                        if task_store.is_cancelled(task_id):
                            return
                        if '>>> Flashing successful!' in log:
                            flash_succeeded = True
                        yield log
                elif actual_method == 'can':
                    async for log in flash_mgr.flash_can(
                        target_id, firmware_path, interface=interface
                    ):
                        if task_store.is_cancelled(task_id):
                            return
                        if '>>> Flashing successful!' in log:
                            flash_succeeded = True
                        yield log
                elif actual_method == 'dfu':
                    offset: Optional[str] = get_flash_offset(req.profile)
                    if offset is None:
                        yield _NO_OFFSET_MSG.format(profile=req.profile)
                        return
                    async for log in flash_mgr.flash_dfu(
                        target_id,
                        firmware_path,
                        address=offset,
                        leave=req.use_dfu_exit
                        if req.use_dfu_exit is not None
                        else True,
                    ):
                        if task_store.is_cancelled(task_id):
                            return
                        if (
                            '>>> Flashing successful!' in log
                            or '>>> Flash operation complete.' in log
                        ):
                            flash_succeeded = True
                        yield log
                elif actual_method == 'linux':
                    async for log in flash_mgr.flash_linux(firmware_path):
                        if task_store.is_cancelled(task_id):
                            return
                        if (
                            '>>> Linux MCU binary installed successfully.'
                            in log
                        ):
                            flash_succeeded = True
                        yield log

                if flash_succeeded:
                    task_store.update_device_status(
                        task_id, req.device_id, 'ready'
                    )

                    # Update version info in fleet after successful flash
                    build_info = build_mgr.get_last_build_info(req.profile)
                    if build_info:
                        await fleet_mgr.update_device_version(
                            req.device_id, build_info
                        )
                        yield f'>>> Version recorded: {build_info.get("version", "unknown")} ({build_info.get("commit", "unknown")})\n'

                    # Issue #17: Post-flash serial rescan — if the USB descriptor changed,
                    # the /dev/serial/by-id/ path may be different. Detect and update fleet.json.
                    if req.device_id.startswith('/dev/serial/by-id/'):
                        yield '>>> Rescanning serial devices after flash...\n'
                        await asyncio.sleep(3)  # Wait for USB re-enumeration
                        async for log in flash_mgr.post_flash_rescan(
                            req.device_id, initial_serials, fleet_mgr
                        ):
                            yield log
                else:
                    task_store.update_device_status(
                        task_id, req.device_id, 'failed'
                    )
                    yield '!!! Flash failed. Device status set to failed. Check the log above for details.\n'
            except Exception as e:
                yield f'!!! Error during flash: {str(e)}\n'
                task_store.update_device_status(
                    task_id, req.device_id, 'failed'
                )
        except Exception as e:
            yield f'!!! Error during flash: {str(e)}\n'
        finally:
            if services_stopped:
                yield await manage_klipper_services('start', req.keep_moonraker)
            task_store.complete_task(task_id)
            _release_hardware()

    return StreamingResponse(
        generate(), media_type='text/plain', headers={'X-Task-Id': task_id}
    )


@app.post('/flash/reboot')
async def reboot_device(
    device_id: str, mode: str = 'katapult', method: Optional[str] = None
) -> StreamingResponse:
    """Reboots a device."""
    # Safety: refuse to reboot while a print is in progress
    print_status = await flash_mgr.check_printer_printing()
    if print_status['printing']:
        raise HTTPException(
            status_code=409,
            detail=f'Cannot reboot devices while printing is in progress (state: {print_status["state"]}, file: {print_status["filename"]}). '
            'Wait for the print to finish or cancel it first.',
        )

    _claim_hardware(f'reboot {device_id}')
    task_id: str = f'task_{uuid.uuid4().hex[:12]}'
    task_store.create_task(task_id)
    task_store.tasks[task_id]['is_bus_task'] = True

    # Find device in fleet to check if it's a bridge
    fleet: List[Dict[str, Any]] = await fleet_mgr.get_fleet()
    dev: Dict[str, Any] = next((d for d in fleet if d['id'] == device_id), {})
    is_bridge = dev.get('is_bridge', False)

    # Use provided method or fall back to fleet entry or default to 'can'
    actual_method: str = method if method else dev.get('method', 'can')
    interface = dev.get('interface', 'can0')

    serial_id: Optional[str] = dev.get('serial_id')

    async def generate() -> AsyncGenerator[str, None]:
        try:
            async for log in flash_mgr.reboot_device(
                device_id,
                mode,
                method=actual_method,
                interface=interface,
                is_bridge=is_bridge,
                serial_id=serial_id,
            ):
                if task_store.is_cancelled(task_id):
                    break
                yield log
        finally:
            task_store.complete_task(task_id)
            _release_hardware()

    return StreamingResponse(
        generate(), media_type='text/plain', headers={'X-Task-Id': task_id}
    )


@app.post('/debug/test_magic_baud')
async def test_magic_baud(
    device_id: str, full_cycle: bool = False
) -> StreamingResponse:
    """Tests the 1200bps magic baud trick on a device, optionally testing the full cycle."""
    _claim_hardware(f'DFU cycle test {device_id}')
    task_id: str = f'task_{uuid.uuid4().hex[:12]}'
    task_store.create_task(task_id)

    async def generate() -> AsyncGenerator[str, None]:
        try:
            yield f'>>> Testing DFU Cycle on {device_id} (Full Cycle: {full_cycle})...\n'

            # 0. Check if already in DFU mode
            dfu_devs: List[
                Dict[str, str]
            ] = await flash_mgr.discover_dfu_devices()
            found_dfu_id = None

            if dfu_devs and not os.path.exists(device_id):
                yield '>>> Device is already in DFU mode (or serial port is missing).\n'
                yield '>>> SUCCESS: DFU device detected.\n'
                yield '>>> PHASE1_SUCCESS\n'
                found_dfu_id = dfu_devs[0]['id']
                if not full_cycle:
                    return
            else:
                # 1. Try the trick
                try:
                    import serial

                    ser = serial.Serial(device_id, 1200)
                    ser.close()
                    yield '>>> 1200bps signal sent. Waiting 10s for device to reappear in DFU mode...\n'
                except Exception as e:
                    yield f'!!! Error sending signal: {str(e)}\n'
                    return

                # 2. Wait and check for DFU
                for i in range(10):
                    if task_store.is_cancelled(task_id):
                        return
                    await asyncio.sleep(1)
                    dfu_devs: List[
                        Dict[str, str]
                    ] = await flash_mgr.discover_dfu_devices()
                    if dfu_devs:
                        found_dfu_id = dfu_devs[0]['id']
                        yield f'>>> SUCCESS: DFU device detected ({found_dfu_id}).\n'
                        yield '>>> PHASE1_SUCCESS\n'
                        break

                    if not os.path.exists(device_id):
                        yield f'>>> Device {device_id} disconnected. Waiting for DFU...\n'

                if not found_dfu_id:
                    yield '!!! TIMEOUT: No DFU device detected after 10s. Magic baud might not be supported.\n'
                    return

            if full_cycle:
                yield ">>> Phase 2: Testing 'Restart to Firmware' (DFU Exit)...\n"
                async for log in flash_mgr.reboot_device(
                    found_dfu_id, mode='service', method='dfu'
                ):
                    if task_store.is_cancelled(task_id):
                        return
                    yield log

                yield f'>>> Waiting 10s for serial device {device_id} to return...\n'
                for i in range(10):
                    if task_store.is_cancelled(task_id):
                        return
                    await asyncio.sleep(1)
                    if os.path.exists(device_id):
                        yield f'>>> SUCCESS: Device {device_id} is back online!\n'
                        yield '>>> PHASE2_SUCCESS\n'
                        yield '>>> FULL CYCLE SUCCESSFUL.\n'
                        return

                yield '!!! TIMEOUT: Device did not return to serial mode. You may need to manually reset it.\n'
        finally:
            task_store.complete_task(task_id)
            _release_hardware()

    return StreamingResponse(
        generate(), media_type='text/plain', headers={'X-Task-Id': task_id}
    )


@app.post('/api/self-update')
async def self_update(background_tasks: BackgroundTasks) -> Dict[str, str]:
    """Runs the update.sh script in the background."""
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
