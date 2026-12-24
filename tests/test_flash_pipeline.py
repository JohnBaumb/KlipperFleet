"""The flash pipeline end to end, with only the hardware layer faked.

These run the real endpoints, so they fail if a guard is missing at any call
site and not just inside a helper.
"""
import asyncio
import json
import os
import re
from unittest.mock import AsyncMock

import httpx
import pytest

import backend.main as m
from backend import flash_manager
from backend.flash_manager import FlashManager, usb_port_from_sysfs

OK = '>>> Flashing successful!\n'
MAIN = '/dev/serial/by-id/usb-Klipper_stm32f446xx_AAAAAAAAAAAA-if00'
MAIN_KATAPULT = '/dev/serial/by-id/usb-katapult_stm32f446xx_AAAAAAAAAAAA-if00'
OTHER_KATAPULT = '/dev/serial/by-id/usb-katapult_stm32g0b1xx_BBBBBBBBBBBB-if00'
UUID = 'aabbccddeeff'


def dfu(id_, path):
    return {'id': id_, 'serial': id_, 'path': path}


class Rig:
    """A fake printer: what is plugged in, and what was written to it."""

    def __init__(self, tmp_path, monkeypatch):
        self.fm = FlashManager(str(tmp_path / 'k'), str(tmp_path / 'kat'))
        self.serial = {}  # path -> USB port
        self.dfu = []
        self.can = {}  # uuid -> mode
        self.reboots = []
        self.returned = []
        self.writes = []
        self.services = []
        self.on_reboot = lambda dev_id: None
        self.service_list = [
            {'name': n, 'active': True, 'state': 'active', 'status': 'running'}
            for n in ('klipper.service', 'moonraker.service')
        ]
        self.write_gate = None
        for d in ('profiles', 'artifacts'):
            (tmp_path / d).mkdir()
        self.tmp = tmp_path
        monkeypatch.setattr(m, 'flash_mgr', self.fm)
        monkeypatch.setattr(m, 'fleet_mgr', m.FleetManager(str(tmp_path)))
        monkeypatch.setattr(m, 'DATA_DIR', str(tmp_path))
        monkeypatch.setattr(m, 'PROFILES_DIR', str(tmp_path / 'profiles'))
        monkeypatch.setattr(m, 'ARTIFACTS_DIR', str(tmp_path / 'artifacts'))
        monkeypatch.setattr(m, 'task_store', m.TaskStore())
        monkeypatch.setattr(m, '_hardware_busy', None)
        monkeypatch.setattr(
            m, 'get_services_status', AsyncMock(side_effect=lambda: self.service_list)
        )

        async def manage(action, keep=False, only=None):
            self.services.append(action)
            return f'>>> {action}\n'

        monkeypatch.setattr(m, 'manage_klipper_services', manage)

        real_exists = os.path.exists
        monkeypatch.setattr(
            os.path,
            'exists',
            lambda p: p in self.serial
            if str(p).startswith('/dev/')
            else real_exists(p),
        )
        real_sleep = asyncio.sleep
        monkeypatch.setattr(asyncio, 'sleep', lambda s: real_sleep(0))
        clock = iter(range(0, 10**9, 5))
        monkeypatch.setattr(m.time, 'monotonic', lambda: next(clock))

        fm = self.fm
        fm.usb_port = lambda p: self.serial.get(p)
        fm.can_usb_port = lambda i: '1-9'
        fm.is_interface_up = AsyncMock(return_value=True)
        fm.ensure_canbus_up = AsyncMock()
        fm.get_mcu_versions = AsyncMock(return_value={})
        fm.check_printer_printing = AsyncMock(
            return_value={'printing': False, 'state': 'standby', 'filename': ''}
        )
        fm._get_moonraker_mcus = AsyncMock(
            return_value={'112233445566': {'active': True}}
        )

        async def serials(skip_moonraker=False):
            return [{'id': p} for p in self.serial]

        async def dfus():
            return list(self.dfu)

        async def cans(**kw):
            return [{'id': u, 'mode': s} for u, s in self.can.items()]

        fm.discover_serial_devices = serials
        fm.discover_dfu_devices = dfus
        fm.discover_can_devices = cans
        fm.discover_can_devices_with_interface = cans

        async def to_katapult(dev_id, method='can', interface='can0', **kw):
            self.reboots.append((dev_id, interface))
            self.on_reboot(dev_id)
            yield 'reboot\n'

        async def to_dfu(dev_id):
            self.reboots.append((dev_id, 'dfu'))
            self.on_reboot(dev_id)
            yield 'reboot\n'

        async def back(dev_id, **kw):
            self.returned.append(dev_id)
            yield 'back\n'

        fm.reboot_to_katapult = to_katapult
        fm.reboot_to_dfu = to_dfu
        fm.reboot_device = back

        async def run(cmd, ok_returncodes=None, cwd=None):
            if '-D' in cmd:
                target, fw = cmd[cmd.index('-p') + 1], cmd[cmd.index('-D') + 1]
            elif '-f' in cmd:
                flag = '-u' if '-u' in cmd else '-d'
                target, fw = cmd[cmd.index(flag) + 1], cmd[cmd.index('-f') + 1]
            else:
                target = fw = None
            if fw:
                self.writes.append((target, os.path.basename(fw)))
            if self.write_gate:
                await self.write_gate.wait()
            yield OK

        fm._run_flash_command = run

    def fleet(self, *devs, artifacts=True):
        out = []
        for d in devs:
            d = {'profile': d['name'], 'is_katapult': True, **d}
            (self.tmp / 'profiles' / f'{d["profile"]}.config').write_text(
                'CONFIG_STM32_FLASH_START_8000=y\n'
            )
            if artifacts:
                (self.tmp / 'artifacts' / f'{d["profile"]}.bin').write_text('x')
            out.append(d)
        (self.tmp / 'fleet.json').write_text(json.dumps(out))

    async def finish(self):
        await asyncio.gather(*list(m._background))
        return list(m.task_store.tasks.values())[-1]

    async def batch(self, action='flash-all'):
        await m.batch_operation(action)
        return await self.finish()

    async def flash(self, dev_id, method, profile, **kw):
        await m.flash_device(
            m.FlashRequest(device_id=dev_id, method=method, profile=profile, **kw)
        )
        return await self.finish()

    async def http(self, method, url, **kw):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=m.app),
            base_url='http://kf',
            headers={'X-KlipperFleet': '1'},
        ) as c:
            return await c.request(method, url, **kw)


@pytest.fixture
def rig(tmp_path, monkeypatch):
    return Rig(tmp_path, monkeypatch)


def summary(task, name):
    return next(
        l for l in task['logs'] if '[COLOR' in l and f'- {name} ' in l
    )


# --- Firmware only ever goes to the board it was built for ----------------


@pytest.mark.asyncio
async def test_can_board_is_not_mistaken_for_the_mainboard_in_dfu(rig):
    """Flash All wrote the toolhead's firmware to the mainboard."""
    rig.fleet(
        {'name': 'main', 'id': MAIN, 'method': 'serial', 'dfu_id': 'DFU1'},
        {'name': 'tool', 'id': UUID, 'method': 'can'},
    )
    rig.serial[MAIN] = '1-1'
    rig.can[UUID] = 'service'

    def reboot(dev_id):
        if dev_id == MAIN:
            del rig.serial[MAIN]
            rig.dfu.append(dfu('DFU1', '1-1'))

    rig.on_reboot = reboot
    task = await rig.batch()
    assert rig.writes == [('1-1', 'main.bin')]
    assert 'FAILED' in summary(task, 'tool')
    assert task['status'] == 'failed'


@pytest.mark.asyncio
@pytest.mark.parametrize('method', ['serial', 'dfu'])
async def test_unplugged_target_does_not_flash_the_only_dfu_board(rig, method):
    rig.fleet({'name': 'main', 'id': MAIN, 'method': method})
    rig.dfu.append(dfu('SOMEONE_ELSE', '1-4'))
    task = await rig.flash(MAIN, method, 'main')
    assert rig.writes == []
    assert task['status'] == 'failed'


@pytest.mark.asyncio
async def test_other_board_idle_in_katapult_is_not_the_target(rig):
    rig.fleet({'name': 'main', 'id': MAIN, 'method': 'serial'})
    rig.serial.update({MAIN: '1-1', OTHER_KATAPULT: '1-2'})
    task = await rig.flash(MAIN, 'serial', 'main')  # MAIN never reboots
    assert rig.writes == []
    assert task['status'] == 'failed'


@pytest.mark.asyncio
async def test_bridge_uses_its_own_port(rig):
    bridge = '112233445566'
    rig.fleet(
        {'name': 'bridge', 'id': bridge, 'method': 'can', 'is_bridge': True}
    )
    rig.serial[OTHER_KATAPULT] = '1-2'
    rig.on_reboot = lambda _: rig.serial.update({MAIN_KATAPULT: '1-9'})
    task = await rig.batch()
    assert rig.writes == [(MAIN_KATAPULT, 'bridge.bin')], task['logs']


@pytest.mark.asyncio
async def test_same_port_is_accepted_when_name_and_serial_change(rig):
    """Issue #4: a custom USB name shares nothing with its Katapult name."""
    custom = '/dev/serial/by-id/usb-infimech_tx_stm32f401xc_main_mcu-if00'
    rig.fleet({'name': 'main', 'id': custom, 'method': 'serial'})
    rig.serial[custom] = '1-1'

    def reboot(_):
        del rig.serial[custom]
        rig.serial[MAIN_KATAPULT] = '1-1'

    rig.on_reboot = reboot
    task = await rig.flash(custom, 'serial', 'main')
    assert rig.writes == [(MAIN_KATAPULT, 'main.bin')]
    assert task['status'] == 'completed'


@pytest.mark.parametrize(
    'name,serial',
    [
        ('usb-1a86_USB_Serial-if00-port0', None),
        ('usb-1a86_USB2.0-Serial-if00-port0', None),
        ('usb-FTDI_FT232R_USB_UART_A50285BI-if00-port0', 'A50285BI'),
        ('usb-Klipper_rp2040_12345-if00', None),
        ('usb-Klipper_stm32f446xx_2A003A000F51-if00', '2A003A000F51'),
    ],
)
def test_vendor_names_are_not_serial_numbers(name, serial):
    fm = FlashManager('k', 'k')
    assert fm._extract_serial_from_id('/dev/serial/by-id/' + name) == serial


def test_usb_port_from_sysfs():
    base = '/sys/devices/platform/scb/fd500000.pcie/usb1/1-1/1-1.2/1-1.2:1.0'
    assert usb_port_from_sysfs(base) == '1-1.2'
    assert usb_port_from_sysfs(base + '/ttyUSB0') == '1-1.2'
    assert usb_port_from_sysfs('/sys/devices/platform/soc/fe201000.serial') is None


@pytest.mark.asyncio
async def test_boards_sharing_a_dfu_serial_get_distinct_ids(monkeypatch):
    line = (
        'Found DFU: [0483:df11] ver=2200, devnum=1, cfg=1, intf=0, '
        'path="{}", alt=0, name="@Internal Flash", serial="STM32FxSTM32"\n'
    )
    proc = AsyncMock(returncode=0)
    proc.communicate.return_value = (
        (line.format('1-1') + line.format('1-2')).encode(), b''
    )
    monkeypatch.setattr(
        asyncio, 'create_subprocess_exec', AsyncMock(return_value=proc)
    )
    devs = await FlashManager('k', 'k')._discover_dfu_devices_locked()
    assert [d['id'] for d in devs] == ['1-1', '1-2']


# --- Procedure -------------------------------------------------------------


@pytest.mark.asyncio
async def test_failed_build_is_not_followed_by_a_flash(rig, monkeypatch):
    rig.fleet({'name': 'tool', 'id': UUID, 'method': 'can'})
    rig.can[UUID] = 'ready'

    async def build(*a, **k):
        yield '>>> Build failed with return code 2\n'

    monkeypatch.setattr(m.build_mgr, 'run_build', build)
    task = await rig.batch('build-flash-all')
    assert rig.writes == [] and rig.services == []
    assert 'build failed' in summary(task, 'tool')
    assert task['status'] == 'failed'

    await m.build_profile('tool')  # What the per-device button waits for
    assert (await rig.finish())['status'] == 'failed'


@pytest.mark.asyncio
async def test_reboot_uses_the_configured_can_interface(rig):
    rig.fleet(
        {'name': 'tool', 'id': UUID, 'method': 'can', 'interface': 'can1'}
    )
    rig.can[UUID] = 'service'
    rig.on_reboot = lambda _: rig.can.update({UUID: 'ready'})
    await rig.batch()
    await rig.flash(UUID, 'can', 'tool')
    assert rig.reboots == [(UUID, 'can1')]  # Second run: already in Katapult
    assert len(rig.writes) == 2


@pytest.mark.asyncio
async def test_missing_firmware_is_found_before_any_reboot(rig):
    rig.fleet(
        {'name': 'tool', 'id': UUID, 'method': 'can'}, artifacts=False
    )
    rig.can[UUID] = 'service'
    task = await rig.batch()
    assert rig.reboots == [] and rig.services == []
    assert 'no firmware' in summary(task, 'tool')


@pytest.mark.asyncio
async def test_board_that_vanishes_after_reboot_is_a_failure(rig):
    """A USB board whose Katapult was built for CAN disappears from USB. It
    used to be reported as "SKIPPED, needs reboot, use Flash All"."""
    rig.fleet({'name': 'mmb', 'id': MAIN, 'method': 'serial'})
    rig.serial[MAIN] = '1-1'
    rig.on_reboot = lambda _: rig.serial.clear()
    task = await rig.batch()
    line = summary(task, 'mmb')
    assert 'FAILED' in line and 'CAN-only' in line and 'Power-cycle' in line
    assert task['status'] == 'failed'
    assert rig.services == ['stop', 'start']


@pytest.mark.asyncio
async def test_crash_restores_services_and_reports_failure(rig):
    rig.fleet({'name': 'tool', 'id': UUID, 'method': 'can'})
    rig.can[UUID] = 'ready'
    rig.fm.device_usb_port = AsyncMock(side_effect=RuntimeError('boom'))
    task = await rig.batch()
    assert task['status'] == 'failed'
    assert rig.services == ['stop', 'start']
    assert m._hardware_busy is None


@pytest.mark.asyncio
async def test_services_that_will_not_stop_abort_the_flash(rig, monkeypatch):
    rig.fleet({'name': 'tool', 'id': UUID, 'method': 'can'})
    rig.can[UUID] = 'ready'

    async def manage(action, keep=False, only=None):
        return '!!! Failed\n' if action == 'stop' else '>>> ok\n'

    monkeypatch.setattr(m, 'manage_klipper_services', manage)
    task = await rig.batch()
    assert rig.writes == [] and task['status'] == 'failed'


@pytest.mark.asyncio
async def test_only_services_that_were_running_are_restored(rig, monkeypatch):
    rig.service_list.append(
        {'name': 'klipper-2.service', 'active': False, 'state': 'inactive', 'status': 'dead'}
    )
    started = []

    async def manage(action, keep=False, only=None):
        started.append(only)
        return '>>> ok\n'

    monkeypatch.setattr(m, 'manage_klipper_services', manage)
    m.task_store.create_task('t')
    await m._stop_services_for_flash('t', False)
    # A restart here (crash, power cut) must still find the record.
    assert os.path.exists(m._restore_file())
    await m._restore_services()
    assert started[-1] == ['klipper.service', 'moonraker.service']
    assert not os.path.exists(m._restore_file())
    assert await m._restore_services() == ('', False)


@pytest.mark.asyncio
async def test_verify_reports_what_klipper_sees(rig, monkeypatch):
    monkeypatch.setattr(m, 'VERIFY_TIMEOUT_S', 10**6)
    rig.fm.get_mcu_versions.return_value = {
        UUID: {'version': 'v1-old', 'identifier': UUID}
    }
    m.task_store.create_task('t')
    dev = {'name': 'tool', 'method': 'can', 'fleet_id': UUID}
    await m._verify_versions('t', [{**dev, 'expected_version': 'v2'}])
    assert 'reports v1-old, expected v2' in m.task_store.tasks['t']['logs'][-1]
    await m._verify_versions('t', [{**dev, 'expected_version': 'v1-old'}])
    assert 'Verified' in m.task_store.tasks['t']['logs'][-1]


@pytest.mark.asyncio
async def test_rescan_never_saves_a_bootloader_path(rig):
    rig.fleet({'name': 'main', 'id': MAIN, 'method': 'serial'})
    rig.serial[MAIN_KATAPULT] = '1-1'
    logs = [
        l
        async for l in rig.fm.post_flash_rescan(
            MAIN, [MAIN], m.fleet_mgr, port='1-1'
        )
    ]
    assert (await m.fleet_mgr.get_fleet())[0]['id'] == MAIN
    assert 'did not re-appear' in ''.join(logs)


@pytest.mark.asyncio
async def test_editing_a_device_keeps_its_flash_history(rig):
    rig.fleet({'name': 'tool', 'id': UUID, 'method': 'can'})
    await m.fleet_mgr.update_device_version(UUID, {'version': 'v1'})
    await m.save_device(m.Device(name='renamed', id=UUID, method='can'))
    dev = (await m.fleet_mgr.get_fleet())[0]
    assert (dev['name'], dev['flashed_version']) == ('renamed', 'v1')


def test_dfu_exit_is_attempted_until_tested_and_disabled():
    assert m._wants_dfu_exit({})
    assert m._wants_dfu_exit({'use_dfu_exit': True, 'dfu_exit_tested': True})
    assert not m._wants_dfu_exit({'dfu_exit_tested': True})


@pytest.mark.asyncio
async def test_make_flash_uses_the_saved_artifact(tmp_path):
    fm = FlashManager(str(tmp_path), 'k')
    (tmp_path / 'p.config').write_text('')
    (tmp_path / 'p.elf.hex').write_text('saved')
    (tmp_path / 'p.elf').write_text('saved')
    seen = []

    async def run(cmd, cwd=None):
        seen.append(cmd)
        yield OK

    fm._run_flash_command = run
    args = ('/dev/ttyUSB0', str(tmp_path / 'p.elf'), str(tmp_path / 'p.config'))
    [_ async for _ in fm.flash_make(*args)]
    assert (tmp_path / 'out' / 'klipper.elf.hex').read_text() == 'saved'
    assert seen[0][:5] == ['make', '-o', 'out/klipper.elf', '-o', 'out/klipper.elf.hex']


# --- Interruptions ---------------------------------------------------------


async def _until(cond):
    for _ in range(500):
        if cond():
            return
        await asyncio.sleep(0)
    raise AssertionError('never happened')


@pytest.mark.asyncio
async def test_cancel_finishes_the_write_and_skips_the_rest(rig):
    rig.fleet(
        {'name': 'a', 'id': UUID, 'method': 'can'},
        {'name': 'b', 'id': '001122334455', 'method': 'can'},
    )
    rig.can.update({UUID: 'service', '001122334455': 'service'})
    rig.on_reboot = lambda d: rig.can.update({d: 'ready'})
    rig.write_gate = asyncio.Event()
    task_id = (await m.batch_operation('flash-all'))['task_id']
    await _until(lambda: rig.writes)
    await m.cancel_task_operation(task_id)
    for _ in range(20):
        await asyncio.sleep(0)
    assert m._hardware_busy, 'released while still writing'
    assert rig.services == ['stop'], 'Klipper started while still writing'
    rig.write_gate.set()
    task = await rig.finish()
    assert rig.writes == [(UUID, 'a.bin')]
    assert rig.returned == ['001122334455'], 'b was left in Katapult'
    assert rig.services == ['stop', 'start']
    assert task['status'] == 'cancelled'


@pytest.mark.asyncio
async def test_disconnected_client_does_not_stop_the_flash(rig):
    rig.fleet({'name': 'a', 'id': UUID, 'method': 'can'})
    rig.can[UUID] = 'ready'
    rig.write_gate = asyncio.Event()
    r = await m.flash_device(
        m.FlashRequest(device_id=UUID, method='can', profile='a')
    )
    body = r.body_iterator
    await body.__anext__()
    await _until(lambda: rig.writes)
    await body.aclose()
    active = await m.get_active_task()
    assert active['label'] == 'flash a'
    rig.write_gate.set()
    assert (await rig.finish())['status'] == 'completed'
    assert rig.services == ['stop', 'start']
    assert m._hardware_busy is None


@pytest.mark.asyncio
async def test_shutdown_waits_for_the_write(rig):
    rig.fleet({'name': 'a', 'id': UUID, 'method': 'can'})
    rig.can[UUID] = 'ready'
    rig.write_gate = asyncio.Event()
    await m.batch_operation('flash-all')
    await _until(lambda: rig.writes)
    stopping = asyncio.ensure_future(m._finish_background_tasks())
    await asyncio.sleep(0)
    assert not stopping.done()
    rig.write_gate.set()
    await stopping
    assert rig.services == ['stop', 'start']


# --- Guards ----------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'url', ['/services/manage?action=start', '/api/self-update']
)
async def test_nothing_restarts_services_during_a_flash(rig, monkeypatch, url):
    # Never let a broken guard reach the real git reset / update.sh.
    monkeypatch.setattr(
        asyncio, 'create_subprocess_exec', AsyncMock(side_effect=OSError)
    )
    monkeypatch.setattr(m.subprocess, 'Popen', lambda *a, **k: None)
    m._claim_hardware('flash a')
    assert (await rig.http('POST', url)).status_code == 409
    assert rig.services == []


@pytest.mark.asyncio
async def test_printing_blocks_everything_that_touches_the_printer(rig):
    rig.fleet({'name': 'a', 'id': UUID, 'method': 'can'})
    rig.fm.check_printer_printing.return_value = {
        'printing': True, 'state': 'printing', 'filename': 'x.gcode'
    }
    for url in (
        '/services/manage?action=stop',
        '/services/manage?action=restart',
        '/batch/flash-all',
        f'/flash/reboot?device_id={UUID}',
        f'/debug/test_magic_baud?device_id={UUID}',
    ):
        assert (await rig.http('POST', url)).status_code == 409, url
    body = {'device_id': UUID, 'method': 'can', 'profile': 'a'}
    assert (await rig.http('POST', '/flash', json=body)).status_code == 409


@pytest.mark.asyncio
async def test_unreachable_moonraker_is_not_an_idle_printer(rig):
    rig.fm.check_printer_printing.return_value = {
        'printing': False, 'state': 'unreachable', 'filename': ''
    }
    assert await m._print_block()
    # Stopping Klipper is the way out, so it must stay possible...
    r = await rig.http('POST', '/services/manage?action=stop')
    assert r.status_code == 200
    # ...and flashing is fine once it is stopped.
    for s in rig.service_list:
        s['active'] = False
    assert await m._print_block() is None


@pytest.mark.asyncio
async def test_print_check_tells_no_answer_from_not_printing(monkeypatch):
    fm = FlashManager('k', 'k')

    def answer(handler):
        real = httpx.AsyncClient
        monkeypatch.setattr(
            flash_manager.httpx,
            'AsyncClient',
            lambda: real(transport=httpx.MockTransport(handler)),
        )

    def refuse(request):
        raise httpx.ConnectError('refused')

    client = httpx.AsyncClient
    answer(refuse)
    assert (await fm.check_printer_printing())['state'] == 'unreachable'
    monkeypatch.setattr(flash_manager.httpx, 'AsyncClient', client)
    answer(lambda r: httpx.Response(503))
    assert (await fm.check_printer_printing())['state'] == 'not_ready'


# --- UI contract -----------------------------------------------------------


def _ui():
    path = os.path.join(os.path.dirname(__file__), '..', 'ui', 'index.html')
    with open(path, encoding='utf-8') as f:
        return f.read()


def test_ui_only_sends_batch_actions_the_server_knows():
    """Build All sent 'build-all', which the server had never accepted."""
    sent = set(re.findall(r"runBatch\('([^']+)'\)", _ui()))
    assert sent and sent <= set(m.BATCH_ACTIONS)
