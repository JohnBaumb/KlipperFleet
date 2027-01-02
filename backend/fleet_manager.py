import asyncio
import json
import os
import time
from typing import List, Dict, Any, Optional

HISTORY_KEYS = ('last_flashed', 'flashed_version', 'flashed_commit', 'live_version')


class FleetManager:
    def __init__(self, data_dir: str) -> None:
        self.data_dir: str = data_dir
        self.fleet_file: str = os.path.join(data_dir, "fleet.json")
        self._lock = asyncio.Lock()
        self._ensure_data_dir()

    def _ensure_data_dir(self) -> None:
        os.makedirs(self.data_dir, exist_ok=True)
        if not os.path.exists(self.fleet_file):
            with open(self.fleet_file, 'w') as f:
                json.dump([], f)

    async def get_fleet(self) -> List[Dict[str, Any]]:
        """Returns the list of registered devices in the fleet."""
        async with self._lock:
            with open(self.fleet_file, 'r') as f:
                return json.load(f)

    def _write_fleet(self, fleet: List[Dict[str, Any]]) -> None:
        """Atomically writes the fleet data to disk."""
        tmp_path = self.fleet_file + ".tmp"
        with open(tmp_path, 'w') as f:
            json.dump(fleet, f, indent=4)
        os.replace(tmp_path, self.fleet_file)

    async def save_device(self, device: Dict[str, Any]) -> None:
        """Adds or updates a device in the fleet."""
        async with self._lock:
            with open(self.fleet_file, 'r') as f:
                fleet: List[Dict[str, Any]] = json.load(f)
            old_id: Optional[str] = device.get('old_id')
            target_id = old_id if old_id else device['id']
            
            # Check if device already exists by ID or old_id
            save_data = device.copy()
            save_data.pop('old_id', None)
            for i, d in enumerate(fleet):
                if d['id'] == target_id:
                    # Flash history is ours, not the caller's: the UI does not
                    # send it back, and an edit must not erase it.
                    for key in HISTORY_KEYS:
                        if key in d:
                            save_data.setdefault(key, d[key])
                    fleet[i] = save_data
                    break
            else:
                fleet.append(save_data)
            
            self._write_fleet(fleet)

    async def remove_device(self, device_id: str) -> None:
        """Removes a device from the fleet."""
        async with self._lock:
            with open(self.fleet_file, 'r') as f:
                fleet: List[Dict[str, Any]] = json.load(f)
            fleet = [d for d in fleet if d['id'] != device_id]
            self._write_fleet(fleet)

    async def update_device_version(self, device_id: str, version_info: Dict[str, Any]) -> None:
        """Updates the version information for a device after flashing."""
        async with self._lock:
            with open(self.fleet_file, 'r') as f:
                fleet: List[Dict[str, Any]] = json.load(f)
            for d in fleet:
                if d['id'] == device_id:
                    d['last_flashed'] = time.strftime("%Y-%m-%d %H:%M:%S")
                    d['flashed_version'] = version_info.get('version', 'unknown')
                    d['flashed_commit'] = version_info.get('commit', 'unknown')
                    break
            self._write_fleet(fleet)

    async def update_device_id(self, old_id: str, new_id: str) -> bool:
        """Updates the device ID in fleet.json when a device re-enumerates with a new path.
        Returns True if the ID was found and updated."""
        async with self._lock:
            with open(self.fleet_file, 'r') as f:
                fleet: List[Dict[str, Any]] = json.load(f)
            for d in fleet:
                if d['id'] == old_id:
                    d['id'] = new_id
                    self._write_fleet(fleet)
                    return True
            return False

    async def update_device_live_version(self, device_id: str, live_version: str) -> None:
        """Updates the live running version for a device (from Moonraker query)."""
        async with self._lock:
            with open(self.fleet_file, 'r') as f:
                fleet: List[Dict[str, Any]] = json.load(f)
            for d in fleet:
                if d['id'] == device_id:
                    d['live_version'] = live_version
                    break
            self._write_fleet(fleet)

    async def rename_profile(self, old_name: str, new_name: str) -> None:
        """Updates all fleet devices referencing a given profile to the new name."""
        async with self._lock:
            with open(self.fleet_file, 'r') as f:
                fleet: List[Dict[str, Any]] = json.load(f)
            changed = False
            for d in fleet:
                if d.get('profile') == old_name:
                    d['profile'] = new_name
                    changed = True
            if changed:
                self._write_fleet(fleet)
