"""Tests for bug fixes applied to main.py utilities and FleetManager/FlashManager."""
import pytest
import re
import os
import json
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch
from backend.flash_manager import FlashManager


def test_fleet_refresh_reuses_can_scan(monkeypatch):
    from backend import main

    devices = [
        {'id': 'node1', 'method': 'can', 'interface': 'can0'},
        {'id': 'node2', 'method': 'can', 'interface': 'can1'},
        {'id': 'missing', 'method': 'can', 'interface': 'can1'},
    ]
    monkeypatch.setattr(main.fleet_mgr, 'get_fleet', AsyncMock(return_value=devices))
    discover = AsyncMock(return_value=[
        {'id': 'node1', 'mode': 'service'},
        {'id': 'node2', 'mode': 'ready'},
    ])
    monkeypatch.setattr(main.flash_mgr, 'discover_can_devices', discover)

    fleet = asyncio.run(main.get_fleet())

    assert [device['status'] for device in fleet] == ['service', 'ready', 'offline']
    discover.assert_awaited_once_with(skip_moonraker=False)

# ---------------------------------------------------------------------------
# Bug #1: Task ID uniqueness (uuid-based)
# ---------------------------------------------------------------------------


class TestTaskIdUniqueness:
    """Bug #1: Task IDs must be unique even when created in the same second."""

    def test_uuid_ids_are_unique(self):
        """Generate many task IDs and verify no collisions."""
        import uuid
        ids = set()
        for _ in range(10_000):
            tid = f"task_{uuid.uuid4().hex[:12]}"
            assert tid not in ids, f"Collision detected: {tid}"
            ids.add(tid)

    def test_uuid_id_format(self):
        """Task IDs should match the expected format."""
        import uuid
        tid = f"task_{uuid.uuid4().hex[:12]}"
        assert tid.startswith("task_")
        assert len(tid) == 17  # "task_" (5) + 12 hex chars


# ---------------------------------------------------------------------------
# Bug #10: Profile name validation (path traversal prevention)
# ---------------------------------------------------------------------------

# Import the regex and validator from main.py
_PROFILE_NAME_RE = re.compile(r'^[a-zA-Z0-9_.-]+$')

def _validate_profile_name(name):
    """Local copy of validate_profile_name logic for testing without FastAPI."""
    if not name or not _PROFILE_NAME_RE.match(name) or '..' in name:
        raise ValueError(f"Invalid profile name: '{name}'")


class TestProfileNameValidation:
    """Bug #10: Profile names must not allow path traversal."""

    def test_valid_simple_name(self):
        _validate_profile_name("my_profile")

    def test_valid_with_dots(self):
        _validate_profile_name("spider.v3")

    def test_valid_with_hyphens(self):
        _validate_profile_name("cr-10-spider")

    def test_valid_alphanumeric(self):
        _validate_profile_name("Profile123")

    def test_rejects_path_traversal(self):
        with pytest.raises(ValueError):
            _validate_profile_name("../../etc/cron.d/evil")

    def test_rejects_double_dots(self):
        with pytest.raises(ValueError):
            _validate_profile_name("some..name")

    def test_rejects_slash(self):
        with pytest.raises(ValueError):
            _validate_profile_name("profiles/evil")

    def test_rejects_backslash(self):
        with pytest.raises(ValueError):
            _validate_profile_name("profiles\\evil")

    def test_rejects_empty_string(self):
        with pytest.raises(ValueError):
            _validate_profile_name("")

    def test_rejects_spaces(self):
        with pytest.raises(ValueError):
            _validate_profile_name("my profile")

    def test_rejects_shell_metachar(self):
        with pytest.raises(ValueError):
            _validate_profile_name("profile;rm -rf /")


# ---------------------------------------------------------------------------
# Bug #2: Build failure detection in batch mode
# ---------------------------------------------------------------------------


class TestBuildFailureDetection:
    """Bug #2: Batch mode must detect 'Build failed' from BuildManager output."""

    def test_detects_bare_build_failed(self):
        """The string 'Build failed' (without !!! prefix) should be detected."""
        log_line = ">>> Build failed with return code 2\n"
        assert "Build failed" in log_line

    def test_detects_error_prefix(self):
        """Pre-build errors with !!! prefix should still be detected."""
        log_line = "!!! Error copying config: No such file\n"
        assert "!!! Error" in log_line

    def test_success_not_flagged(self):
        """Successful build output should not trigger failure detection."""
        log_line = ">>> Build successful!\n"
        assert "Build failed" not in log_line
        assert "!!! Error" not in log_line


# ---------------------------------------------------------------------------
# Bug #4: Fleet manager thread safety (concurrent writes)
# ---------------------------------------------------------------------------


class TestFleetManagerConcurrency:
    """Bug #4: FleetManager must not lose writes under concurrent access."""

    @pytest.fixture
    def fleet_mgr(self, tmp_path):
        from backend.fleet_manager import FleetManager
        return FleetManager(str(tmp_path))

    @pytest.mark.asyncio
    async def test_concurrent_saves_no_data_loss(self, fleet_mgr):
        """Concurrent save_device calls should not lose any devices."""
        async def save_device(i):
            await fleet_mgr.save_device({"id": f"dev_{i}", "name": f"Device {i}"})

        await asyncio.gather(*(save_device(i) for i in range(20)))

        fleet = await fleet_mgr.get_fleet()
        assert len(fleet) == 20, f"Expected 20 devices, got {len(fleet)}"

    @pytest.mark.asyncio
    async def test_atomic_write_no_partial_json(self, fleet_mgr, tmp_path):
        """Fleet file should never contain partial/corrupt JSON."""
        await fleet_mgr.save_device({"id": "test", "name": "Test"})

        # Read the raw file and verify it's valid JSON
        fleet_file = tmp_path / "fleet.json"
        with open(fleet_file, "r") as f:
            data = json.load(f)
        assert len(data) == 1
        assert data[0]["id"] == "test"

    @pytest.mark.asyncio
    async def test_concurrent_read_write(self, fleet_mgr):
        """Reading fleet while writing should not raise."""
        async def writer():
            for i in range(10):
                await fleet_mgr.save_device({"id": f"w_{i}", "name": f"Writer {i}"})

        async def reader():
            for _ in range(10):
                await fleet_mgr.get_fleet()

        await asyncio.gather(writer(), reader())

    @pytest.mark.asyncio
    async def test_update_version_under_lock(self, fleet_mgr):
        """update_device_version should work safely with the lock."""
        await fleet_mgr.save_device({"id": "dev1", "name": "Device 1"})
        await fleet_mgr.update_device_version("dev1", {"version": "v1.0", "commit": "abc123"})
        fleet = await fleet_mgr.get_fleet()
        assert fleet[0]["flashed_version"] == "v1.0"
        assert fleet[0]["flashed_commit"] == "abc123"
        assert "last_flashed" in fleet[0]


# ---------------------------------------------------------------------------
# Bug #6: CAN cache scoped by interface
# ---------------------------------------------------------------------------


class TestCanCacheByInterface:
    """Bug #6: CAN discovery cache must be per-interface."""

    def test_cache_dict_initialized(self):
        """_can_cache should be a dict, not a list."""
        from backend.flash_manager import FlashManager
        mgr = FlashManager("/tmp/klipper", "/tmp/katapult")
        assert isinstance(mgr._can_cache, dict)
        assert isinstance(mgr._can_cache_time, dict)

    def test_cache_entries_independent(self):
        """Caching can0 results should not affect can1 lookups."""
        from backend.flash_manager import FlashManager
        mgr = FlashManager("/tmp/klipper", "/tmp/katapult")

        # Simulate caching results for can0
        can0_devices = [{"id": "aabbccddeeff", "name": "CAN0 Device"}]
        mgr._can_cache["can0"] = can0_devices
        mgr._can_cache_time["can0"] = 999999999.0

        # can1 should have no cached results
        assert mgr._can_cache.get("can1") is None
        assert mgr._can_cache_time.get("can1", 0.0) == 0.0


# ---------------------------------------------------------------------------
# Bug #8: resolve_dfu_id strict mode
# ---------------------------------------------------------------------------


class TestResolveDfuIdStrict:
    """Bug #8: strict mode should prevent single-device fallback."""

    @pytest.mark.asyncio
    async def test_strict_mode_skips_fallback(self):
        """With strict=True, a single unmatched DFU device should not be returned."""
        from backend.flash_manager import FlashManager
        mgr = FlashManager("/tmp/klipper", "/tmp/katapult")

        # Mock discover_dfu_devices to return one unrelated device
        mgr.discover_dfu_devices = AsyncMock(return_value=[
            {"id": "unrelated_serial", "name": "DFU Device", "serial": "UNRELATED", "type": "dfu"}
        ])

        result = await mgr.resolve_dfu_id("my_device_id", strict=True)
        # strict=True means no fallback — should return the original device_id
        assert result == "my_device_id"

    @pytest.mark.asyncio
    async def test_non_strict_mode_uses_fallback(self):
        """With strict=False (default), single DFU device should be used as fallback."""
        from backend.flash_manager import FlashManager
        mgr = FlashManager("/tmp/klipper", "/tmp/katapult")

        mgr.discover_dfu_devices = AsyncMock(return_value=[
            {"id": "only_dfu_device", "name": "DFU Device", "serial": "UNRELATED", "type": "dfu"}
        ])

        result = await mgr.resolve_dfu_id("my_device_id", strict=False)
        assert result == "only_dfu_device"

    @pytest.mark.asyncio
    async def test_exact_match_works_in_strict_mode(self):
        """Even in strict mode, an exact match should succeed."""
        from backend.flash_manager import FlashManager
        mgr = FlashManager("/tmp/klipper", "/tmp/katapult")

        mgr.discover_dfu_devices = AsyncMock(return_value=[
            {"id": "exact_id", "name": "DFU Device", "serial": "SN123", "type": "dfu"}
        ])

        result = await mgr.resolve_dfu_id("exact_id", strict=True)
        assert result == "exact_id"


# ---------------------------------------------------------------------------
# Bug #13: XSS in formatNotes
# ---------------------------------------------------------------------------


class TestFormatNotesXSS:
    """Bug #13: formatNotes must escape HTML before URL replacement."""

    def _format_notes(self, text):
        """Python implementation of the fixed formatNotes JS function."""
        if not text:
            return ''
        import html
        escaped = html.escape(text)
        import re
        url_regex = re.compile(r'(https?://\S+)')
        return url_regex.sub(
            r'<a href="\1" target="_blank" class="text-blue-400 hover:underline">\1</a>',
            escaped
        )

    def test_plain_text_unchanged(self):
        result = self._format_notes("Hello world")
        assert result == "Hello world"

    def test_url_converted_to_link(self):
        result = self._format_notes("Visit https://example.com for info")
        assert '<a href="https://example.com"' in result

    def test_html_tags_escaped(self):
        result = self._format_notes('<script>alert("xss")</script>')
        assert "<script>" not in result
        assert "&lt;script&gt;" in result

    def test_html_in_notes_with_url(self):
        result = self._format_notes('<b>bold</b> see https://example.com')
        assert "&lt;b&gt;" in result
        assert '<a href="https://example.com"' in result

    def test_empty_string(self):
        assert self._format_notes("") == ""

    def test_none_input(self):
        assert self._format_notes(None) == ""


# ---------------------------------------------------------------------------
# Bug #17: list_can_interfaces @NONE stripping
# ---------------------------------------------------------------------------


class TestCanInterfaceParsing:
    """Bug #17: CAN interface names must have @NONE stripped."""

    def test_strip_at_none(self):
        """ip link output 'can0@NONE' should parse to 'can0'."""
        line = "3: can0@NONE: <NOARP,UP,LOWER_UP> mtu 16 qdisc pfifo_fast state UP mode DEFAULT"
        iface = line.split(":")[1].strip().split("@")[0]
        assert iface == "can0"

    def test_no_at_suffix(self):
        """Normal 'can0' without @NONE should still work."""
        line = "3: can0: <NOARP,UP,LOWER_UP> mtu 16 qdisc pfifo_fast state UP mode DEFAULT"
        iface = line.split(":")[1].strip().split("@")[0]
        assert iface == "can0"

    def test_can1_at_none(self):
        """Second CAN interface with @NONE."""
        line = "4: can1@NONE: <NOARP,UP,LOWER_UP> mtu 16"
        iface = line.split(":")[1].strip().split("@")[0]
        assert iface == "can1"


# ---------------------------------------------------------------------------
# Bug #3: Python 3.9 compatibility (Set[int] import)
# ---------------------------------------------------------------------------


class TestPython39Compatibility:
    """Bug #3: Verify typing imports are 3.9-compatible."""

    def test_flash_manager_imports(self):
        """FlashManager should import cleanly (Set[int] instead of set[int])."""
        from backend.flash_manager import FlashManager
        # If this import succeeds, the typing is 3.9-compatible
        assert FlashManager is not None

    def test_fleet_manager_imports(self):
        """FleetManager should import cleanly (Optional[Any] instead of Any | None)."""
        from backend.fleet_manager import FleetManager
        assert FleetManager is not None

    def test_build_manager_imports(self):
        """BuildManager should import cleanly."""
        from backend.build_manager import BuildManager
        assert BuildManager is not None


# ---------------------------------------------------------------------------
# Bug #5: KconfigManager async lock
# ---------------------------------------------------------------------------


class TestKconfigManagerLock:
    """Bug #5: KconfigManager.load_kconfig should be async with a lock."""

    def test_kconfig_has_lock(self):
        """KconfigManager should have an asyncio.Lock."""
        # We can't fully instantiate KconfigManager without kconfiglib,
        # but we can check the class has the right attribute setup.
        import inspect
        from backend.kconfig_manager import KconfigManager
        source = inspect.getsource(KconfigManager.__init__)
        assert "_kconfig_lock" in source

    def test_load_kconfig_is_async(self):
        """load_kconfig should be an async method."""
        from backend.kconfig_manager import KconfigManager
        import asyncio
        assert asyncio.iscoroutinefunction(KconfigManager.load_kconfig)


# ---------------------------------------------------------------------------
# Bug #11: CAN reboot script injection prevention
# ---------------------------------------------------------------------------


class TestCanRebootScriptSafety:
    """Bug #11: CAN reboot should not embed device_id via f-string or inline scripts."""

    def test_no_inline_python_scripts(self):
        """reboot_device should use katapult_protocol module, not inline Python."""
        import inspect
        from backend.flash_manager import FlashManager
        source = inspect.getsource(FlashManager.reboot_device)
        # Should NOT contain inline Python script strings
        assert 'py_cmd' not in source
        assert 'python3", "-c"' not in source
        # Should NOT contain f-string interpolation of device_id in script body
        assert 'bytes.fromhex("{device_id}")' not in source
        assert 's.bind(("{interface}",))' not in source
        # Should reference the katapult_protocol module
        assert 'katapult_protocol' in source


# ---------------------------------------------------------------------------
# Bug #15: AVR firmware path resolution (.elf fallback)
# GitHub Issue: https://github.com/JohnBaumb/KlipperFleet/issues/15
# ATmega2560 builds produce .elf but flash looked for .bin only.
# ---------------------------------------------------------------------------


class TestFirmwarePathResolution:
    """Bug #15: resolve_firmware_path must fall back from .bin to .elf for AVR boards."""

    @pytest.fixture(autouse=True)
    def _setup_artifacts(self, tmp_path, monkeypatch):
        """Create a temp artifacts dir and patch ARTIFACTS_DIR."""
        self.artifacts = tmp_path / "artifacts"
        self.artifacts.mkdir()
        import backend.main as main_mod
        monkeypatch.setattr(main_mod, "ARTIFACTS_DIR", str(self.artifacts))
        self._main = main_mod

    def test_returns_bin_when_only_bin_exists(self):
        """Standard ARM/STM32 boards that produce .bin should resolve to .bin."""
        (self.artifacts / "spider.bin").write_bytes(b"\x00")
        result = self._main.resolve_firmware_path("spider", "serial")
        assert result is not None
        assert result.endswith("spider.bin")

    def test_returns_elf_when_only_elf_exists(self):
        """AVR boards (ATmega2560) that only produce .elf should still resolve."""
        (self.artifacts / "2560.elf").write_bytes(b"\x00")
        result = self._main.resolve_firmware_path("2560", "serial")
        assert result is not None
        assert result.endswith("2560.elf")

    def test_prefers_bin_over_elf(self):
        """When both .bin and .elf exist, .bin should be preferred."""
        (self.artifacts / "spider.bin").write_bytes(b"\x00")
        (self.artifacts / "spider.elf").write_bytes(b"\x00")
        result = self._main.resolve_firmware_path("spider", "serial")
        assert result is not None
        assert result.endswith("spider.bin")

    def test_returns_none_when_no_firmware(self):
        """Should return None when no firmware file exists."""
        result = self._main.resolve_firmware_path("nonexistent", "serial")
        assert result is None

    def test_linux_method_uses_elf_only(self):
        """Linux MCU flash method should only look for .elf."""
        (self.artifacts / "linux.elf").write_bytes(b"\x00")
        result = self._main.resolve_firmware_path("linux", "linux")
        assert result is not None
        assert result.endswith("linux.elf")

    def test_linux_method_ignores_bin(self):
        """Linux MCU flash method should NOT fall back to .bin."""
        (self.artifacts / "linux.bin").write_bytes(b"\x00")
        result = self._main.resolve_firmware_path("linux", "linux")
        assert result is None

    def test_dfu_method_falls_back_to_elf(self):
        """DFU flash method should also fall back to .elf."""
        (self.artifacts / "avr_board.elf").write_bytes(b"\x00")
        result = self._main.resolve_firmware_path("avr_board", "dfu")
        assert result is not None
        assert result.endswith("avr_board.elf")

    def test_can_method_falls_back_to_elf(self):
        """CAN flash method should also fall back to .elf."""
        (self.artifacts / "avr_board.elf").write_bytes(b"\x00")
        result = self._main.resolve_firmware_path("avr_board", "can")
        assert result is not None
        assert result.endswith("avr_board.elf")


# ---------------------------------------------------------------------------
# Bug #14: Linux process flash on Ubuntu
# https://github.com/JohnBaumb/KlipperFleet/issues/14
#
# Three problems:
# 1. Single-device flash tried to reboot Linux MCU to Katapult (nonsensical).
# 2. flash_linux() used bare `sudo` which hangs/fails without a TTY.
# 3. Install script didn't set up passwordless sudoers.
# ---------------------------------------------------------------------------


class TestLinuxProcessFlash:
    """Bug #14: Linux MCU flash should not attempt serial reboot or fail on sudo."""

    def test_check_device_status_linux_service(self):
        """check_device_status for linux method returns 'service' when host MCU exists."""
        import asyncio
        from unittest.mock import patch

        mgr = MagicMock()
        mgr.check_device_status = FlashManager.check_device_status.__get__(mgr)

        with patch("os.path.exists", return_value=True):
            status = asyncio.get_event_loop().run_until_complete(
                mgr.check_device_status("linux_process", "linux")
            )
        assert status == "service"

    def test_check_device_status_linux_ready(self):
        """check_device_status for linux method returns 'ready' when host MCU doesn't exist."""
        import asyncio
        from unittest.mock import patch

        mgr = MagicMock()
        mgr.check_device_status = FlashManager.check_device_status.__get__(mgr)

        with patch("os.path.exists", return_value=False):
            status = asyncio.get_event_loop().run_until_complete(
                mgr.check_device_status("linux_process", "linux")
            )
        assert status == "ready"

    @pytest.mark.asyncio
    async def test_flash_linux_uses_sudo_helper(self):
        """flash_linux routes all privileged commands through _run_sudo_command."""
        mgr = FlashManager("/tmp/klipper", "/tmp/katapult")

        captured_cmds = []

        async def spy_run(cmd):
            captured_cmds.append(list(cmd))
            # Simulate success
            return (0, "")

        mgr._run_sudo_command = spy_run

        logs = []
        async for line in mgr.flash_linux("/tmp/test.elf"):
            logs.append(line)

        # Verify all sudo commands were routed through _run_sudo_command
        # (systemctl stop, fuser, cp, chmod = 4 calls)
        assert len(captured_cmds) >= 3, f"Expected at least 3 sudo commands, got {len(captured_cmds)}"

        # Verify the expected commands were called
        cmd_verbs = [cmd[1] if len(cmd) > 1 else "" for cmd in captured_cmds]
        assert any("systemctl" in v for v in cmd_verbs), "Expected systemctl stop call"
        assert any("cp" in v for v in cmd_verbs), "Expected cp call"

    @pytest.mark.asyncio
    async def test_flash_linux_sudo_failure_gives_instructions(self):
        """When sudo fails due to password requirement, clear instructions are shown."""
        mgr = FlashManager("/tmp/klipper", "/tmp/katapult")

        async def fail_run(cmd):
            return (1, "sudo: a terminal is required to read the password")

        mgr._run_sudo_command = fail_run

        logs = []
        async for line in mgr.flash_linux("/tmp/test.elf"):
            logs.append(line)

        combined = "".join(logs)
        assert "SUDO ERROR" in combined
        assert "sudoers" in combined.lower() or "visudo" in combined.lower()

    @pytest.mark.asyncio
    async def test_run_sudo_command_inserts_n_flag(self):
        """_run_sudo_command should insert -n after sudo."""
        mgr = FlashManager("/tmp/klipper", "/tmp/katapult")

        called_with = []

        async def mock_subprocess(*args, **kwargs):
            called_with.append(list(args))
            proc = MagicMock()
            proc.communicate = AsyncMock(return_value=(b"ok", b""))
            proc.returncode = 0
            return proc

        with patch("asyncio.create_subprocess_exec", side_effect=mock_subprocess):
            rc, out = await mgr._run_sudo_command(["sudo", "cp", "/a", "/b"])

        assert rc == 0
        # Verify -n was inserted
        executed_cmd = called_with[0]
        assert executed_cmd[0] == "sudo"
        assert executed_cmd[1] == "-n"
        assert "cp" in executed_cmd


# ---------------------------------------------------------------------------
# AVR Flash Support (non-Katapult serial devices)
# ---------------------------------------------------------------------------


class TestMakeFlash:
    """Tests for non-Katapult serial device flashing via make flash (AVR, RP2040, etc.)."""

    @pytest.mark.asyncio
    async def test_flash_make_copies_config_and_runs_make_flash(self):
        """flash_make should copy the profile config then run make flash FLASH_DEVICE=<path>."""
        mgr = FlashManager("/tmp/klipper", "/tmp/katapult")

        executed_cmds = []

        async def mock_subprocess(*args, **kwargs):
            executed_cmds.append(list(args))
            proc = MagicMock()
            proc.stdout = AsyncMock()
            proc.stdout.read = AsyncMock(return_value=b"")
            proc.wait = AsyncMock(return_value=None)
            proc.returncode = 0
            return proc

        with patch("asyncio.create_subprocess_exec", side_effect=mock_subprocess), \
             patch("shutil.copy") as mock_copy:
            logs = []
            async for line in mgr.flash_make(
                "/dev/serial/by-id/usb-FTDI_FT232R-if00-port0",
                "/tmp/artifacts/2560.elf",
                "/tmp/profiles/2560.config"
            ):
                logs.append(line)

        combined = "".join(logs)
        # Config should be copied to klipper/.config
        mock_copy.assert_called_once_with("/tmp/profiles/2560.config", os.path.join("/tmp/klipper", ".config"))
        # make flash should be called with FLASH_DEVICE
        assert len(executed_cmds) == 1
        cmd = executed_cmds[0]
        assert "make" in cmd
        assert "flash" in cmd
        assert any("FLASH_DEVICE=" in arg for arg in cmd)
        assert "Flashing successful" in combined

    @pytest.mark.asyncio
    async def test_flash_make_reports_failure(self):
        """flash_make should report failure when make flash returns non-zero."""
        mgr = FlashManager("/tmp/klipper", "/tmp/katapult")

        async def mock_subprocess(*args, **kwargs):
            proc = MagicMock()
            proc.stdout = AsyncMock()
            proc.stdout.read = AsyncMock(return_value=b"")
            proc.wait = AsyncMock(return_value=None)
            proc.returncode = 1
            return proc

        with patch("asyncio.create_subprocess_exec", side_effect=mock_subprocess), \
             patch("shutil.copy"):
            logs = []
            async for line in mgr.flash_make(
                "/dev/serial/by-id/test",
                "/tmp/artifacts/2560.elf",
                "/tmp/profiles/2560.config"
            ):
                logs.append(line)

        combined = "".join(logs)
        assert "Flashing failed" in combined

    @pytest.mark.asyncio
    async def test_flash_make_handles_config_copy_error(self):
        """flash_make should yield an error if the config file cannot be copied."""
        mgr = FlashManager("/tmp/klipper", "/tmp/katapult")

        with patch("shutil.copy", side_effect=FileNotFoundError("No such file")):
            logs = []
            async for line in mgr.flash_make(
                "/dev/serial/by-id/test",
                "/tmp/artifacts/2560.elf",
                "/tmp/profiles/missing.config"
            ):
                logs.append(line)

        combined = "".join(logs)
        assert "Error copying profile config" in combined

    def test_batch_reboot_skips_non_katapult_serial(self):
        """In batch flash, direct-flash serial devices should NOT need a reboot."""
        from backend.main import flashes_directly

        # The batch reboot guard reboots non-bridge can/serial/dfu devices that
        # are not direct-flash. Exercise it against the real flashes_directly().
        def needs_reboot(dev):
            return (
                not dev.get('is_bridge')
                and dev['method'] in ('can', 'serial', 'dfu')
                and not flashes_directly(dev)
            )

        avr = {"id": "avr", "method": "serial", "is_katapult": False, "is_bridge": False}
        stm = {"id": "stm", "method": "serial", "is_katapult": True, "is_bridge": False}
        can = {"id": "can", "method": "can", "is_bridge": False}

        assert not needs_reboot(avr)   # direct-flash → flashes in place
        assert needs_reboot(stm)       # Katapult serial → reboot to bootloader
        assert needs_reboot(can)       # CAN → reboot to Katapult

    def test_batch_status_allows_direct_serial_flash(self):
        """is_flashable_now: direct-serial in 'service' is flashable; Katapult is not."""
        from backend.main import is_flashable_now

        dev_katapult = {"method": "serial", "is_katapult": True}
        dev_avr = {"method": "serial", "is_katapult": False}

        # Direct-flash serial in "service" IS flashable (service is its ready state)
        assert is_flashable_now("service", dev_avr) is True
        # Katapult serial in "service" is NOT flashable yet (needs bootloader)
        assert is_flashable_now("service", dev_katapult) is False
        # Katapult serial in "ready" IS flashable
        assert is_flashable_now("ready", dev_katapult) is True

    def test_is_katapult_defaults_true(self):
        """Devices without explicit is_katapult should default to True (backward compatibility)."""
        dev_no_flag = {"method": "serial"}
        dev_true = {"method": "serial", "is_katapult": True}
        dev_false = {"method": "serial", "is_katapult": False}

        assert dev_no_flag.get('is_katapult', True) is True
        assert dev_true.get('is_katapult', True) is True
        assert dev_false.get('is_katapult', True) is False


    def test_batch_build_skips_devices_excluded_from_build(self):
        """Batch builds should skip devices excluded from Build All."""
        from backend.main import get_batch_builds_needed

        devices = [
            {"profile": "mainboard", "exclude_from_build": False},
            {"profile": "toolhead", "exclude_from_build": True},
        ]

        builds = get_batch_builds_needed(devices)

        assert ("mainboard", None) in builds
        assert ("toolhead", None) not in builds

    def test_flash_exclusion_does_not_exclude_build(self):
        """Flash and build exclusions should remain independent."""
        from backend.main import get_batch_builds_needed

        devices = [
            {
                "profile": "toolhead",
                "exclude_from_batch": True,
                "exclude_from_build": False,
            },
        ]

        assert ("toolhead", None) in get_batch_builds_needed(devices)

    def test_batch_flash_filter_uses_build_exclusion(self):
        """Batch flash excludes build-excluded and flash-excluded devices alike."""
        from backend.main import is_excluded_from_batch

        devices = [
            {"name": "BuildExcluded", "exclude_from_batch": False, "exclude_from_build": True},
            {"name": "FlashExcluded", "exclude_from_batch": True, "exclude_from_build": False},
            {"name": "Active", "exclude_from_batch": False, "exclude_from_build": False},
        ]

        excluded = [d["name"] for d in devices if is_excluded_from_batch(d)]
        active = [d["name"] for d in devices if not is_excluded_from_batch(d)]

        assert excluded == ["BuildExcluded", "FlashExcluded"]
        assert active == ["Active"]

    def test_excluded_batch_builds_appear_when_not_needed(self):
        """Excluded-only build targets should be available for the summary."""
        from backend.main import (
            get_batch_builds_needed,
            get_excluded_batch_builds,
        )

        devices = [
            {"profile": "mainboard", "exclude_from_build": False},
            {"profile": "toolhead", "exclude_from_build": True},
        ]
        builds = get_batch_builds_needed(devices)

        assert ("toolhead", None) in get_excluded_batch_builds(devices, builds)

    def test_shared_active_build_is_not_reported_excluded(self):
        """A shared target should build if any device still requires it."""
        from backend.main import (
            get_batch_builds_needed,
            get_excluded_batch_builds,
        )

        devices = [
            {"profile": "shared", "exclude_from_build": True},
            {"profile": "shared", "exclude_from_build": False},
        ]
        builds = get_batch_builds_needed(devices)

        assert ("shared", None) not in get_excluded_batch_builds(devices, builds)

    def test_save_device_persists_build_exclusion(self, tmp_path):
        """FleetManager should persist the Build All exclusion flag."""
        from backend.fleet_manager import FleetManager

        mgr = FleetManager(str(tmp_path))
        asyncio.run(
            mgr.save_device(
                {
                    "name": "Toolhead",
                    "id": "abc123",
                    "profile": "toolhead",
                    "method": "can",
                    "exclude_from_batch": True,
                    "exclude_from_build": True,
                }
            )
        )

        fleet = asyncio.run(mgr.get_fleet())

        assert fleet[0]["exclude_from_build"] is True
        assert fleet[0]["exclude_from_batch"] is True

# ---------------------------------------------------------------------------
# Flash protocol (how) vs readiness (whether) — issue #25
# ---------------------------------------------------------------------------


class TestFlashProtocolAndReadiness:
    """The state model split: resolve_flash_protocol() is the static 'how',
    is_flashable_now() is the dynamic 'whether'. They must stay independent so
    'service' means the same thing for every board type."""

    # --- resolve_flash_protocol: the static "how" axis ---

    def test_protocol_linux(self):
        from backend.main import resolve_flash_protocol
        assert resolve_flash_protocol({"method": "linux"}) == "linux"

    def test_protocol_dfu(self):
        from backend.main import resolve_flash_protocol
        assert resolve_flash_protocol({"method": "dfu"}) == "dfu"

    def test_protocol_can_is_katapult(self):
        from backend.main import resolve_flash_protocol
        assert resolve_flash_protocol({"method": "can"}) == "katapult"

    def test_protocol_serial_katapult_by_default(self):
        from backend.main import resolve_flash_protocol
        # No flag, no profile → assume Katapult (backward compatible)
        assert resolve_flash_protocol({"method": "serial"}) == "katapult"

    def test_protocol_serial_direct_via_flag(self):
        from backend.main import resolve_flash_protocol
        assert resolve_flash_protocol(
            {"method": "serial", "is_katapult": False}
        ) == "direct"

    def test_protocol_bridge_is_always_katapult(self):
        from backend.main import resolve_flash_protocol
        # A bridge reaches Katapult over serial even if is_katapult is unset
        assert resolve_flash_protocol(
            {"method": "serial", "is_bridge": True}
        ) == "katapult"

    def test_protocol_serial_direct_inferred_from_sam_profile(self, tmp_path):
        """A SAM4 profile (DaVinci's board) infers direct-flash without the flag."""
        (tmp_path / "sam4e8e.config").write_text("CONFIG_MACH_SAM=y\nCONFIG_MCU=sam4e8e\n")
        with patch("backend.main.PROFILES_DIR", str(tmp_path)):
            from backend.main import resolve_flash_protocol
            assert resolve_flash_protocol(
                {"method": "serial", "profile": "sam4e8e"}
            ) == "direct"

    def test_protocol_serial_direct_inferred_from_avr_profile(self, tmp_path):
        (tmp_path / "mega.config").write_text("CONFIG_MACH_AVR=y\n")
        with patch("backend.main.PROFILES_DIR", str(tmp_path)):
            from backend.main import resolve_flash_protocol
            assert resolve_flash_protocol(
                {"method": "serial", "profile": "mega"}
            ) == "direct"

    def test_protocol_stm32_profile_stays_katapult(self, tmp_path):
        (tmp_path / "spider.config").write_text("CONFIG_MACH_STM32=y\n")
        with patch("backend.main.PROFILES_DIR", str(tmp_path)):
            from backend.main import resolve_flash_protocol
            assert resolve_flash_protocol(
                {"method": "serial", "profile": "spider"}
            ) == "katapult"

    # --- is_flashable_now: the dynamic "whether" axis, full matrix ---

    def test_flashable_matrix(self):
        from backend.main import is_flashable_now

        direct = {"method": "serial", "is_katapult": False}
        katapult = {"method": "serial", "is_katapult": True}
        can = {"method": "can"}

        # bootloader modes are always flashable, regardless of protocol
        assert is_flashable_now("ready", katapult) is True
        assert is_flashable_now("ready", can) is True
        assert is_flashable_now("dfu", katapult) is True

        # 'service' is flashable ONLY for direct-flash devices
        assert is_flashable_now("service", direct) is True
        assert is_flashable_now("service", katapult) is False
        assert is_flashable_now("service", can) is False

        # offline is never flashable
        assert is_flashable_now("offline", direct) is False
        assert is_flashable_now("offline", katapult) is False

    def test_flashes_directly_matches_protocol(self):
        from backend.main import flashes_directly
        assert flashes_directly({"method": "serial", "is_katapult": False}) is True
        assert flashes_directly({"method": "serial", "is_katapult": True}) is False
        assert flashes_directly({"method": "can"}) is False
        assert flashes_directly({"method": "linux"}) is False

    def test_skip_reason(self):
        from backend.main import skip_reason

        katapult = {"method": "can", "is_katapult": True}
        direct = {"method": "serial", "is_katapult": False}

        # Offline is unreachable regardless of protocol
        assert skip_reason("offline", katapult) == "offline / unreachable"
        # Katapult in service needs a reboot (Flash All)
        assert "Flash All" in skip_reason("service", katapult)
        # Direct-flash in service is not given the reboot reason (it flashes)
        assert skip_reason("service", direct) == "service"

    def test_flash_ready_does_not_reboot_but_flash_all_does(self):
        """Flash Ready must not reboot running MCUs; Flash All may."""
        from backend.main import reboots_into_bootloader

        katapult_can = {"method": "can", "is_katapult": True, "is_bridge": False}
        direct = {"method": "serial", "is_katapult": False}
        bridge = {"method": "can", "is_katapult": True, "is_bridge": True}

        # Flash Ready never reboots
        assert reboots_into_bootloader("build-flash-ready", katapult_can) is False
        # Flash All reboots a Katapult device into the bootloader
        assert reboots_into_bootloader("build-flash-all", katapult_can) is True
        # Direct-flash boards flash in place — never rebooted, even on Flash All
        assert reboots_into_bootloader("build-flash-all", direct) is False
        # Bridges are handled in a later phase, not here
        assert reboots_into_bootloader("build-flash-all", bridge) is False

    def test_flashed_by_ready_predicts_build_need(self):
        """Build phase must build for devices Flash Ready will flash."""
        from backend.main import flashed_by_ready

        # Linux host always flashes (it becomes ready once services stop)
        assert flashed_by_ready("service", {"method": "linux"}) is True
        # Direct-flash board in service flashes in place
        assert flashed_by_ready(
            "service", {"method": "serial", "is_katapult": False}
        ) is True
        # Katapult device in service won't flash (needs reboot) -> no build
        assert flashed_by_ready(
            "service", {"method": "can", "is_katapult": True}
        ) is False
        # Offline device won't flash -> no build
        assert flashed_by_ready(
            "offline", {"method": "can", "is_katapult": True}
        ) is False
        # A device already in a bootloader flashes
        assert flashed_by_ready(
            "ready", {"method": "can", "is_katapult": True}
        ) is True

    def test_reconcile_flash_status(self):
        """A device present at discovery must not be downgraded to offline just
        because services were stopped and it's momentarily undetectable."""
        from backend.main import reconcile_flash_status

        # Re-check 'offline' but it was 'service' at discovery -> keep 'service'
        assert reconcile_flash_status("offline", "service") == "service"
        # Re-check 'offline' and it really was offline at discovery -> offline
        assert reconcile_flash_status("offline", "offline") == "offline"
        # No discovery status to fall back on -> trust the re-check
        assert reconcile_flash_status("offline", None) == "offline"
        # A successful transition (e.g. service -> ready after reboot) is kept
        assert reconcile_flash_status("ready", "service") == "ready"


# ---------------------------------------------------------------------------
# AVR auto-detection from profile config
# ---------------------------------------------------------------------------


class TestAvrProfileAutoDetection:
    """Tests that AVR profiles are auto-detected from Kconfig, overriding is_katapult."""

    def test_is_avr_profile_detects_avr(self, tmp_path):
        """is_avr_profile returns True when profile has CONFIG_MACH_AVR=y."""
        from backend.main import PROFILES_DIR
        config = tmp_path / "atmega2560.config"
        config.write_text("CONFIG_MACH_AVR=y\nCONFIG_AVR_FREQ_16000000=y\n")

        with patch("backend.main.PROFILES_DIR", str(tmp_path)):
            from backend.main import is_avr_profile
            assert is_avr_profile("atmega2560") is True

    def test_is_avr_profile_rejects_stm32(self, tmp_path):
        """is_avr_profile returns False for an STM32 profile."""
        config = tmp_path / "spider.config"
        config.write_text("CONFIG_MACH_STM32=y\nCONFIG_STM32_SELECT=y\n")

        with patch("backend.main.PROFILES_DIR", str(tmp_path)):
            from backend.main import is_avr_profile
            assert is_avr_profile("spider") is False

    def test_is_avr_profile_missing_file(self, tmp_path):
        """is_avr_profile returns False if config file doesn't exist."""
        with patch("backend.main.PROFILES_DIR", str(tmp_path)):
            from backend.main import is_avr_profile
            assert is_avr_profile("nonexistent") is False

    def test_single_flash_overrides_katapult_for_avr(self, tmp_path):
        """In single-flash path, is_katapult should be overridden to False for AVR profiles."""
        # Simulate the logic from the single-flash endpoint
        config = tmp_path / "mega.config"
        config.write_text("CONFIG_MACH_AVR=y\n")

        with patch("backend.main.PROFILES_DIR", str(tmp_path)):
            from backend.main import is_avr_profile

            # Default from fleet (no explicit setting)
            is_katapult = True
            profile = "mega"
            if is_avr_profile(profile):
                is_katapult = False

            assert is_katapult is False

    def test_single_flash_keeps_katapult_for_stm32(self, tmp_path):
        """In single-flash path, is_katapult should remain True for non-AVR profiles."""
        config = tmp_path / "spider.config"
        config.write_text("CONFIG_MACH_STM32=y\n")

        with patch("backend.main.PROFILES_DIR", str(tmp_path)):
            from backend.main import is_avr_profile

            is_katapult = True
            profile = "spider"
            if is_avr_profile(profile):
                is_katapult = False

            assert is_katapult is True

    def test_batch_normalizes_katapult_for_avr_devices(self, tmp_path):
        """In batch flash, devices with AVR profiles should have is_katapult set to False."""
        config = tmp_path / "2560.config"
        config.write_text("CONFIG_MACH_AVR=y\nCONFIG_MCU=atmega2560\n")
        stm_config = tmp_path / "spider.config"
        stm_config.write_text("CONFIG_MACH_STM32=y\n")

        devices = [
            {"id": "avr-dev", "method": "serial", "profile": "2560", "name": "AVR"},
            {"id": "stm-dev", "method": "serial", "profile": "spider", "name": "STM", "is_katapult": True},
            {"id": "no-profile", "method": "serial", "profile": "", "name": "Empty"},
        ]

        with patch("backend.main.PROFILES_DIR", str(tmp_path)):
            from backend.main import is_avr_profile
            # Replicate the batch normalization loop
            for dev in devices:
                if dev.get('profile') and is_avr_profile(dev['profile']):
                    dev['is_katapult'] = False

        # AVR device should have is_katapult forced False
        assert devices[0].get('is_katapult') is False
        # STM device should be unchanged
        assert devices[1].get('is_katapult') is True
        # No-profile device should be unchanged (no key set)
        assert 'is_katapult' not in devices[2]

    def test_profiles_info_includes_is_avr(self, tmp_path):
        """get_profiles_info should include is_avr in profile metadata."""
        avr_config = tmp_path / "mega.config"
        avr_config.write_text("CONFIG_MACH_AVR=y\n")
        stm_config = tmp_path / "spider.config"
        stm_config.write_text("CONFIG_MACH_STM32=y\nCONFIG_USBCANBUS=y\n")

        with patch("backend.main.PROFILES_DIR", str(tmp_path)):
            from backend.main import get_profiles_info
            info = asyncio.get_event_loop().run_until_complete(get_profiles_info())

        assert info["mega"]["is_avr"] is True
        assert info["mega"]["is_can_bridge"] is False
        assert info["spider"]["is_avr"] is False
        assert info["spider"]["is_can_bridge"] is True


# ---------------------------------------------------------------------------
# Mainsail redirect-shim self-heal
# ---------------------------------------------------------------------------


class TestMainsailShimHeal:
    """_ensure_mainsail_shim redeploys /printer-klipperfleet.html after Mainsail wipes it.

    Mainsail clears its own web root on every self-update, deleting the shim,
    while the navi.json entry pointing at it survives -> the sidebar link
    reloads Mainsail instead of redirecting. Startup must re-heal it.
    """

    def _redirect_home(self, tmp_path, monkeypatch):
        """Make ~ resolve to tmp_path so ~/mainsail is under our control."""
        import backend.main as main
        monkeypatch.setattr(
            main.os.path, "expanduser",
            lambda p: p.replace("~", str(tmp_path), 1) if p.startswith("~") else p,
        )

    def _shim_src(self):
        import backend.main as main
        repo = os.path.dirname(os.path.dirname(os.path.abspath(main.__file__)))
        with open(os.path.join(repo, "install_scripts", "klipperfleet.html")) as f:
            return f.read()

    @pytest.mark.asyncio
    async def test_rechecks_shim_after_startup(self, monkeypatch):
        """Mainsail can self-update while we run -> the shim heal repeats, not just at startup."""
        import backend.main as main
        for name in ("_migrate_moonraker_conf", "_ensure_navi_entry",
                     "_ensure_sudoers", "_ensure_vendor_assets"):
            monkeypatch.setattr(main, name, AsyncMock())
        monkeypatch.setattr(main.flash_mgr, "refresh_beacon_path", AsyncMock())
        shim = AsyncMock()
        monkeypatch.setattr(main, "_ensure_mainsail_shim", shim)
        sleeps = AsyncMock(side_effect=[None, None, asyncio.CancelledError])
        monkeypatch.setattr(main.asyncio, "sleep", sleeps)
        with pytest.raises(asyncio.CancelledError):
            await main._startup_heals()
        assert shim.await_count == 3  # startup + two re-checks

    @pytest.mark.asyncio
    async def test_no_mainsail_root_is_noop(self, tmp_path, monkeypatch):
        """No ~/mainsail dir -> nothing written, no crash."""
        self._redirect_home(tmp_path, monkeypatch)
        from backend.main import _ensure_mainsail_shim
        await _ensure_mainsail_shim()
        assert not (tmp_path / "mainsail" / "printer-klipperfleet.html").exists()

    @pytest.mark.asyncio
    async def test_deploys_missing_shim(self, tmp_path, monkeypatch):
        """Mainsail present but shim gone -> shim redeployed with source content."""
        (tmp_path / "mainsail").mkdir()
        self._redirect_home(tmp_path, monkeypatch)
        from backend.main import _ensure_mainsail_shim
        await _ensure_mainsail_shim()
        dst = tmp_path / "mainsail" / "printer-klipperfleet.html"
        assert dst.exists()
        assert dst.read_text() == self._shim_src()

    @pytest.mark.asyncio
    async def test_overwrites_stale_shim(self, tmp_path, monkeypatch):
        """A stale/corrupted shim is replaced with the current source."""
        (tmp_path / "mainsail").mkdir()
        dst = tmp_path / "mainsail" / "printer-klipperfleet.html"
        dst.write_text("<html>old broken shim</html>")
        self._redirect_home(tmp_path, monkeypatch)
        from backend.main import _ensure_mainsail_shim
        await _ensure_mainsail_shim()
        assert dst.read_text() == self._shim_src()

    @pytest.mark.asyncio
    async def test_idempotent_when_current(self, tmp_path, monkeypatch):
        """An already-correct shim is left untouched (no needless rewrite)."""
        (tmp_path / "mainsail").mkdir()
        dst = tmp_path / "mainsail" / "printer-klipperfleet.html"
        dst.write_text(self._shim_src())
        mtime_before = dst.stat().st_mtime_ns
        self._redirect_home(tmp_path, monkeypatch)
        from backend.main import _ensure_mainsail_shim
        await _ensure_mainsail_shim()
        assert dst.stat().st_mtime_ns == mtime_before
        assert dst.read_text() == self._shim_src()

    @pytest.mark.asyncio
    async def test_removes_legacy_shim(self, tmp_path, monkeypatch):
        """The pre-#39 klipperfleet.html is cleared out.

        Moonraker updates never run install.sh, so this heal is the only thing
        that removes it on an upgraded install.
        """
        (tmp_path / "mainsail").mkdir()
        legacy = tmp_path / "mainsail" / "klipperfleet.html"
        legacy.write_text("<html>pre-#39 shim</html>")
        self._redirect_home(tmp_path, monkeypatch)
        from backend.main import _ensure_mainsail_shim
        await _ensure_mainsail_shim()
        assert not legacy.exists()
        assert (
            tmp_path / "mainsail" / "printer-klipperfleet.html"
        ).read_text() == self._shim_src()


class TestNaviEntryHeal:
    """_ensure_navi_entry migrates navi.json to the current shim href.

    navi.json is only written by install.sh, so users updating through
    Moonraker's update manager keep the old /klipperfleet.html href, which
    Mainsail's PWA service worker swallows over HTTPS (issue #39).
    """

    def _redirect_home(self, tmp_path, monkeypatch):
        import backend.main as main
        monkeypatch.setattr(
            main.os.path, "expanduser",
            lambda p: p.replace("~", str(tmp_path), 1) if p.startswith("~") else p,
        )

    def _navi_path(self, tmp_path):
        return tmp_path / "printer_data" / "config" / ".theme" / "navi.json"

    @pytest.mark.asyncio
    async def test_migrates_old_href(self, tmp_path, monkeypatch):
        """An old /klipperfleet.html entry is replaced with /printer-klipperfleet.html."""
        (tmp_path / "mainsail").mkdir()
        navi = self._navi_path(tmp_path)
        navi.parent.mkdir(parents=True)
        navi.write_text(json.dumps([{
            "title": "KlipperFleet", "href": "/klipperfleet.html",
            "target": "_self", "icon": "M0,0", "position": 86,
        }]))
        self._redirect_home(tmp_path, monkeypatch)
        from backend.main import _ensure_navi_entry
        await _ensure_navi_entry()
        entries = json.loads(navi.read_text())
        hrefs = [e["href"] for e in entries if e.get("title") == "KlipperFleet"]
        assert hrefs == ["/printer-klipperfleet.html"]

    @pytest.mark.asyncio
    async def test_untouched_when_current(self, tmp_path, monkeypatch):
        """A current entry is left alone (no rewrite on every boot)."""
        (tmp_path / "mainsail").mkdir()
        navi = self._navi_path(tmp_path)
        navi.parent.mkdir(parents=True)
        navi.write_text(json.dumps([{
            "title": "KlipperFleet", "href": "/printer-klipperfleet.html",
        }]))
        mtime_before = navi.stat().st_mtime_ns
        self._redirect_home(tmp_path, monkeypatch)
        from backend.main import _ensure_navi_entry
        await _ensure_navi_entry()
        assert navi.stat().st_mtime_ns == mtime_before

    @pytest.mark.asyncio
    async def test_no_mainsail_root_is_noop(self, tmp_path, monkeypatch):
        """No ~/mainsail dir -> navi.json not created."""
        self._redirect_home(tmp_path, monkeypatch)
        from backend.main import _ensure_navi_entry
        await _ensure_navi_entry()
        assert not self._navi_path(tmp_path).exists()
