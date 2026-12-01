# SPDX-License-Identifier: GPL-3.0-or-later
"""Run the installer registration code against simulated Windows printer queues."""
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
UUID = '00000000-0000-4000-8000-000000000001'
OTHER = '00000000-0000-4000-8000-000000000002'
IPP = 'http://127.0.0.1:16319/ipp/print'
DRIVER = 'Microsoft IPP Class Driver'

PRINTERS = r"""
$ErrorActionPreference='Stop'
$script:exists = $env:INSTALL_TEST_ADD -ne '1'
function Import-Module { param($Name) }
function Get-Service { param($Name) [pscustomobject]@{Status='Running'} }
function Get-Printer {
    param($Name, [switch]$Full, $ErrorAction)
    if ($script:exists) {
        $sid=[Security.Principal.WindowsIdentity]::GetCurrent().User.Value
        [pscustomobject]@{Name=$Name; DriverName=$env:INSTALL_TEST_DRIVER; PortName=$env:INSTALL_TEST_PORT;
            PermissionSDDL=('D:(A;;0x4;;;'+$sid+')')}
    }
}
function Get-ItemPropertyValue { param($LiteralPath,$Name,$ErrorAction) $env:INSTALL_TEST_ID }
function Get-PrintConfiguration { param($PrinterName,$ErrorAction) [pscustomobject]@{Color=$false} }
function Add-Printer {
    param($Name,$IppURL,$ErrorAction)
    if($env:INSTALL_TEST_ADD -ne '1' -or $script:exists -or $IppURL -ne 'http://127.0.0.1:16319/ipp/print'){throw 'Unexpected registration'}
    $script:exists=$true
}
function Set-Printer { throw 'Unexpected permission change' }
function Start-Process {
    param($FilePath,$Verb,$ArgumentList,$WorkingDirectory,$WindowStyle,[switch]$Wait,[switch]$PassThru)
    if($env:INSTALL_TEST_ADD -ne '1' -or $Verb -ne 'RunAs' -or !$Wait -or !$PassThru){throw 'Unexpected elevation'}
    $prefix='-NoLogo -NoProfile -NonInteractive -Command "'
    if(!$ArgumentList.StartsWith($prefix) -or !$ArgumentList.EndsWith('"')){throw 'Invalid UAC command quoting'}
    & ([scriptblock]::Create($ArgumentList.Substring($prefix.Length,$ArgumentList.Length-$prefix.Length-1)))
    [pscustomobject]@{ExitCode=0}
}
"""


@unittest.skipUnless(sys.platform == 'win32', 'Windows registration tests')
class RegistrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        setup = runpy.run_path(str(ROOT / 'install.py'))
        cls.ps = str(setup['POWERSHELL'])
        cls.register = setup['REGISTER']

    def registration(self, port, identity='', driver=DRIVER, create=False):
        env = dict(os.environ, CANON_PRINTER_UUID=UUID, CANON_NEEDS_STATUS_ACCESS='0',
                   INSTALL_TEST_PORT=port, INSTALL_TEST_ID=identity, INSTALL_TEST_DRIVER=driver,
                   INSTALL_TEST_ADD=str(int(create)))
        return subprocess.run([self.ps, '-NoProfile', '-NonInteractive', '-Command', PRINTERS + self.register],
                              env=env, capture_output=True, text=True, timeout=30)

    def test_existing_queue_identity(self):
        for port, identity, driver, accepted in [(IPP, '', DRIVER, True), ('WSD-test', UUID, DRIVER, True),
                ('WSD-other', OTHER, DRIVER, False), ('WSD-unknown', '', DRIVER, False),
                ('USB001', '', DRIVER, False), (IPP, '', 'Different driver', False)]:
            with self.subTest(port=port, driver=driver):
                result = self.registration(port, identity, driver)
                if accepted:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn('Verified Windows queue', result.stdout)
                else:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn('different or unidentified printer', result.stderr)

    def test_registration_handoff_accepts_new_wsd_queue(self):
        result = self.registration('WSD-new', UUID, create=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('Verified Windows queue', result.stdout)


@unittest.skipUnless(sys.platform == 'win32', 'Windows encoder update tests')
class EncoderUpdateTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        package = root / 'download'
        source = package / 'app'
        source.mkdir(parents=True)
        self.app = root / 'installed' / 'app'
        self.app.mkdir(parents=True)
        for folder, version in ((source, b'version two'), (self.app, b'one')):
            for name in ('hiscoa.dll', 'bridge.pyw'):
                (folder / name).write_bytes(version)
        self.update = runpy.run_path(str(ROOT / 'install.py'))['update_app_files']
        self.scope = self.update.__globals__
        self.enterContext(patch.dict(self.scope, PACKAGE=package, live_profile=lambda: UUID,
                                    check_encoder=lambda path: None))
        self.env = {'CANON_PYTHONW': 'test-pythonw.exe', 'CANON_APP_DIR': str(self.app)}

    def test_busy_encoder_update_preserves_previous_files(self):
        with (self.app / 'hiscoa.dll').open('rb'), patch.dict(self.scope, powershell=lambda *a, **k: 75):
            with self.assertRaisesRegex(RuntimeError, 'idle printer'):
                self.update(self.app, self.env)
        self.assertEqual((self.app / 'bridge.pyw').read_bytes(), b'one')
        self.assertEqual((self.app / 'hiscoa.dll').read_bytes(), b'one')

    def test_encoder_is_unlocked_before_replacement(self):
        with (self.app / 'hiscoa.dll').open('rb') as loaded:
            def stop(body, env, defer_busy):
                self.assertEqual(body, self.scope['RESTART_OLD_HELPER'])
                self.assertTrue(defer_busy)
                loaded.close()
                return 0
            with patch.dict(self.scope, powershell=stop):
                self.assertTrue(self.update(self.app, self.env))
        self.assertEqual((self.app / 'hiscoa.dll').read_bytes(), b'version two')

    def test_failed_swap_restores_files_and_restarts_old_helper(self):
        restarted = []
        with (self.app / 'bridge.pyw').open('rb'), patch.dict(self.scope,
                powershell=lambda *a, **k: 0, start_helper=lambda *args: restarted.append(args)):
            with self.assertRaises(PermissionError):
                self.update(self.app, self.env)
        self.assertEqual((self.app / 'hiscoa.dll').read_bytes(), b'one')
        self.assertEqual((self.app / 'bridge.pyw').read_bytes(), b'one')
        self.assertEqual(restarted, [('test-pythonw.exe', self.app)])


if __name__ == '__main__':
    unittest.main()
