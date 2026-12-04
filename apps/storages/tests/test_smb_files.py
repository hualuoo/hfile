"""File API permissions and canonical SMB names on a test share."""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path
from unittest import mock

from apps.files.tests.helpers import EVERYTHING, FilesTestCase
from apps.storages import config, drivers
from apps.storages.drivers.smb import SMBDriver
from apps.storages.models import FilterRule, FolderPassword, StorageSource
from apps.storages.tests.fake_smb import WindowsFakeSMB


class WindowsSMBDriver(SMBDriver):
    type = "test-smb-windows"
    client = None  # the test's WindowsFakeSMB


class WindowsNamesApiTests(FilesTestCase):
    """alice (not staff) may do everything on the share, but /docs/secret.txt and **/*.pem are inaccessible and
    /Private Docs has a password."""

    def setUp(self):
        super().setUp()
        patcher = mock.patch.dict(drivers.DRIVERS, {"test-smb-windows": f"{__name__}:WindowsSMBDriver"})
        patcher.start()
        self.addCleanup(patcher.stop)
        share = Path(tempfile.mkdtemp(prefix="hfile-smb-"))
        self.addCleanup(shutil.rmtree, share, ignore_errors=True)
        self.files({"docs/secret.txt": b"secret", "docs/open.txt": b"open", "k/server.pem": b"private key",
                    "Private Docs/x.txt": b"private"}, root=share)
        fake = WindowsFakeSMB(str(share))
        patcher = mock.patch.object(WindowsSMBDriver, "client", fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.win = StorageSource.objects.create(key="win", name="win", type="test-smb-windows", config=config.encode(
            WindowsSMBDriver, {"host": "nas", "share": "public", "username": "alice", "password": "pw-alice"}))
        self.grant(self.alice, EVERYTHING, storage=self.win)
        FilterRule.objects.create(storage=self.win, expression="/docs/secret.txt", position=0, mode="inaccessible")
        FilterRule.objects.create(storage=self.win, expression="**/*.pem", position=1, mode="inaccessible")
        FolderPassword.objects.create(storage=self.win, expression="/Private Docs", password="pw-private", position=0)
        self.assertFalse(self.alice.is_staff)
        self.login()

    def test_the_rules_hold_for_the_entries_own_names(self):
        for what, path in (("item", "/docs/secret.txt"), ("item", "/k/server.pem"), ("list", "/Private Docs")):
            with self.subTest(path):
                self.assertEqual(self.get(what, key="win", path=path).status_code, 403)
        self.assertEqual(self.get("item", key="win", path="/docs/open.txt").status_code, 200)

    def test_an_unsupported_name_returns_not_found(self):
        response = self.get("item", key="win", path="/docs/open.txt:metadata")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.code(response), "not_found")
