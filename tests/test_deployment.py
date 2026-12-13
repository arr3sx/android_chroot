"""Ensure deployment failures reach the host command's exit status."""
import contextlib
import io
import unittest
from unittest.mock import patch

import android_chroot as ac


class FailureTests(unittest.TestCase):
    def check_failure(self, download_ok):
        device = {'serial': 'test', 'state': 'device', 'model': 'test'}
        with patch('sys.argv', ['android_chroot.py', '--serial', 'test']), \
             patch.object(ac.shutil, 'which', return_value='/usr/bin/adb'), \
             patch.object(ac, 'get_connected_devices', return_value=[device]), \
             patch.object(ac, 'check_root_access', return_value=(True, 'su')), \
             patch.object(ac, 'detect_device_arch', return_value='arm64'), \
             patch.object(ac, 'prompt_distro_and_release', return_value=('archlinux', 'current', 'default')), \
             patch.object(ac, 'fetch_rootfs_on_host', return_value=download_ok), \
             patch.object(ac, 'deploy_to_device', return_value=False) as deploy, \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(ac.main(), 1)
            if not download_ok:
                deploy.assert_not_called()

    def test_download_failure(self):
        self.check_failure(False)

    def test_device_failure(self):
        self.check_failure(True)


if __name__ == '__main__':
    unittest.main()
