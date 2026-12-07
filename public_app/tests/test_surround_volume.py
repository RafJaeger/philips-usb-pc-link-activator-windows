from __future__ import annotations

import os
import unittest

import philips_pc_link_core as core
import software_volume


class VolumeKeysTests(unittest.TestCase):
    def tearDown(self):
        core.set_surround_active(False)
        core.set_volume_mode("windows")

    def test_surround_link_moves_the_master_volume(self):
        core.set_volume_mode("philips")
        self.assertEqual(core.get_volume_mode(), "philips")
        core.set_surround_active(True)
        self.assertEqual(core.get_volume_mode(), "windows")
        core.set_surround_active(False)
        self.assertEqual(core.get_volume_mode(), "philips")


class FakeControl:
    def __init__(self, pid):
        self.pid = pid

    def QueryInterface(self, _iface):  # noqa: N802 - COM name
        return self

    def GetProcessId(self):  # noqa: N802
        return self.pid


class FakeEnumerator:
    def __init__(self, pids):
        self.controls = [FakeControl(pid) for pid in pids]

    def GetCount(self):  # noqa: N802
        return len(self.controls)

    def GetSession(self, index):  # noqa: N802
        return self.controls[index]


class FakeManager:
    def __init__(self, pids):
        self.pids = pids

    def GetSessionEnumerator(self):  # noqa: N802
        return FakeEnumerator(self.pids)


class FakeDevice:
    def __init__(self, pids):
        self.AudioSessionManager = FakeManager(pids)


class SoftwareVolumeTests(unittest.TestCase):
    def test_own_sound_is_never_scaled(self):
        volume = software_volume.SoftwareVolume.__new__(software_volume.SoftwareVolume)
        sessions = volume._sessions(FakeDevice([1234, os.getpid(), 4321]))
        self.assertEqual([s.ProcessId for s in sessions], [1234, 4321])


if __name__ == "__main__":
    unittest.main()
