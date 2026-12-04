"""SMB (Windows file sharing, and the shares of NAS boxes and Samba), through smbprotocol's smbclient
(https://github.com/jborean93/smbprotocol, SMB 2 and 3; written against smbprotocol 1.17.0).

Paths
    The storage root ("/") is the folder `base_path` of the share `share` on `host`: "/a/b" is
    \\\\host\\share\\base\\a\\b. `host` is a name or an IP address; an IPv6 address may be written in brackets,
    which are left out when connecting. A listing is what the server listed (smbclient's smb_info), each entry not
    asked about again; a link is followed as any path is, and one smbclient can't follow (to a local path of the
    server, or to another share) is left out. A folder's listing stops at max_listing entries (BackendError), so
    that a server that never ends one can't fill the memory.

Login
    With `username` (DOMAIN\\user, or user@domain, for a domain account) and `password`, by NTLM or Kerberos
    (whatever the server offers; smbprotocol's "negotiate"); messages are signed. Without a username, as the
    server's guest account, unsigned, as guests can't sign (Windows 10 and later refuse guests by default).
    `encrypt` asks for SMB 3's encryption of everything sent; guests can't have it.

Connections
    One connection per storage source (smbclient's connection cache of this instance), opened when it is first
    needed and used by every thread at once (smbprotocol sends their requests over it); close() ends it. When the
    server has closed it (a restart, an idle reset), the session is registered again as at first: smbclient would
    connect again by itself with its own defaults (signing required, no encryption, a guest's empty password taken
    for none), and every call gets the same settings for that. Connecting has connect_timeout seconds; a failed
    connection is remembered for failure_ttl seconds, during which requests fail at once instead of each waiting for
    the server. Once connected, smbprotocol waits for an answer until its keep-alives fail (about 20 minutes), so a
    NAS that hangs would hold every request that long: each call has call_timeout seconds (60, as Windows' own client
    waits, SessTimeout), after which a watchdog shuts this instance's connection down (_cut_off()). That call and
    whatever else waits on the connection fail (BackendError), and the next call connects again. A listing has
    call_timeout for each listing_batch entries, a download and an upload for each read and write, however long
    they take in all; a copy of a file, which the server makes itself, has no limit (a large one takes long).

Changes
    Copies of files are made by the server itself (SMB's server-side copy, when the server has it). A folder is
    copied by walking it, making its folders and copying its files so; not with smbclient's copytree, which asks
    for each folder's times without the storage's settings. Times aren't kept, as with a single file, and links to
    folders (any reparse point: a symbolic link, a junction) are left out, as they may lead back up. A folder is
    deleted by walking it too, not with smbclient's rmtree, a link in it deleted itself, not what it leads to. Both
    walks go from a stack, MAX_DEPTH levels down at most, as on the local storage: recursion hit Python's limit a
    thousand folders down. A copy, of a file or of a folder, is made under a hidden temporary name in the target's
    folder, then renamed to its own name by a rename that doesn't replace, as on the local storage: one that fails
    halfway leaves nothing under that name (the temporary one is deleted), and of two copies to one new name at
    once the second finds it taken. Renames and moves are SMB's rename, through rename_information() below. Shares
    ignore case, so a folder can't be moved or copied into itself in any spelling.

Downloads
    open() lets others read, write and delete the file meanwhile, as a local disk does: a long download doesn't
    lock it, and a document open in Word can be downloaded.

Uploads
    A file is written to a hidden temporary file in its folder, then put in place (SMB's rename that replaces),
    so a failed upload doesn't leave half a file. The writer sends its last 64 KiB when closed. A file open
    elsewhere can't be replaced (MS-FSCC: "the target file was open and ReplaceIfExists is nonzero").

Names
    Backslashes are invalid inside a path component. Entries with embedded separators are omitted when listing
    a directory. Only canonical entry names are supported. NTFS stream names and system-generated short names
    are rejected. Shares with administrator-defined aliases should also enforce permissions through server ACLs.
"""

from __future__ import annotations

import contextlib
import errno
import ipaddress
import itertools
import logging
import os
import re
import secrets
import socket
import stat as stat_module
import threading
import time
import unicodedata
from collections.abc import Callable, Iterator, Mapping
from typing import Any, BinaryIO, ClassVar

from django.utils.translation import gettext, gettext_lazy, ngettext

from . import http, paths
from ._cloud import as_int, parse_time, usable_name
from .base import (
    AlreadyExists,
    AuthError,
    BackendError,
    DriverError,
    Entry,
    InvalidPath,
    NotADirectory,
    NotFound,
    Param,
    ReadStream,
    StorageDriver,
)

CHUNK = 1024 * 1024
MAX_DEPTH = 256  # folders below a folder that is deleted or copied, as the local storage's
TEMP_PREFIX = ".hfile-upload-"  # an upload or a copy is made under such a hidden name first, see Uploads and Changes
# NT statuses of something that isn't there: STATUS_OBJECT_NAME_NOT_FOUND, STATUS_OBJECT_PATH_NOT_FOUND,
# STATUS_NO_SUCH_FILE, STATUS_NOT_FOUND, STATUS_DELETE_PENDING (deleted, until the last handle closes).
_MISSING = frozenset({0xC0000034, 0xC000003A, 0xC000000F, 0xC0000225, 0xC0000056})
FILE_ATTRIBUTE_DIRECTORY = 0x10
FILE_ATTRIBUTE_REPARSE_POINT = 0x400
IO_REPARSE_TAG_SYMLINK = 0xA000000C  # a listing gives a reparse point's tag in ea_size (MS-FSCC)
# Logons a server refuses for the state of the account (NT statuses, MS-ERREF), and why.
_LOGON_REFUSED = {
    0xC0000071: gettext_lazy("its password has expired"),  # STATUS_PASSWORD_EXPIRED
    0xC0000224: gettext_lazy("its password must be changed first"),  # STATUS_PASSWORD_MUST_CHANGE
    0xC0000072: gettext_lazy("it is disabled"),  # STATUS_ACCOUNT_DISABLED
    0xC0000193: gettext_lazy("it has expired"),  # STATUS_ACCOUNT_EXPIRED
    0xC0000234: gettext_lazy("it is locked out after too many wrong passwords"),  # STATUS_ACCOUNT_LOCKED_OUT
    0xC000006E: gettext_lazy("a restriction of the account forbids this logon"),  # STATUS_ACCOUNT_RESTRICTION
    0xC000006F: gettext_lazy("it may not log on at this time"),  # STATUS_INVALID_LOGON_HOURS
    0xC0000070: gettext_lazy("it may not log on from this computer"),  # STATUS_INVALID_WORKSTATION
    0xC000015B: gettext_lazy("it may not log on over the network"),  # STATUS_LOGON_TYPE_NOT_GRANTED
}
_NAME = re.compile(r"[A-Za-z0-9._-]+")  # a server's name, or its IPv4 address


def _client() -> Any:
    import smbclient  # noqa: PLC0415 - only for storages of this type (drivers/__init__.py)
    import smbclient.shutil  # noqa: F401, PLC0415

    return smbclient


def _status_text(status: int) -> str:
    """An NT status for a message: "STATUS_INVALID_PARAMETER, 0xC000000D", or the number alone."""
    from smbprotocol.header import NtStatus  # noqa: PLC0415 - imported with smbclient

    name = next((key for key, value in vars(NtStatus).items() if key.startswith("STATUS_") and value == status), None)
    return f"{name}, 0x{status:08X}" if name else f"0x{status:08X}"


def _symlink(info: Any) -> bool:
    """Whether a listed entry (its smb_info) is a symbolic link, as smbclient's SMBDirEntry.is_symlink() says."""
    return bool(info.file_attributes & FILE_ATTRIBUTE_REPARSE_POINT) and info.ea_size == IO_REPARSE_TAG_SYMLINK


def _fold(name: str) -> str:
    """A name as a share that ignores case compares it (and the site's rules, rules.canonical()): NFC, case folded."""
    return unicodedata.normalize("NFC", name).casefold()


def _walked(attributes: int) -> bool:
    """Whether a folder with these file attributes is walked into when deleted or copied: not when it is a link
    (any reparse point: a symbolic link, a junction), which may lead out of it, or back up."""
    return bool(attributes & FILE_ATTRIBUTE_DIRECTORY) and not attributes & FILE_ATTRIBUTE_REPARSE_POINT


def _server(value: str) -> str | None:
    """The server as smbclient takes it: its name or IPv4 address, or an IPv6 address without brackets (smbprotocol
    connects to the name as it is); None when it isn't one of these."""
    inner = value[1:-1] if value.startswith("[") and value.endswith("]") else value
    try:
        ipaddress.IPv6Address(inner)
    except ValueError:
        return value if _NAME.fullmatch(value) else None
    return inner


def rename_information(source: str, target: str, *, replace: bool, **kwargs: Any) -> None:
    """Rename `source` to `target` (UNC paths of one share), replacing a file there when `replace`: smbclient's
    rename() and replace() (its _rename_information, smbprotocol 1.17.0) with one change. They first open the target, to
    follow a DFS referral to it and learn its path in the share, asking for FILE_EXECUTE; Samba refuses that on a file
    the account may not execute (acl allow execute always = no, its default; OpenMediaVault makes every file 0664), so
    a file couldn't be replaced or have the case of its name changed. Here the target is opened for
    FILE_READ_ATTRIBUTES, which Samba never checks; the rest is as smbclient does it."""
    import ntpath  # noqa: PLC0415 - smbclient's, imported with it

    from smbclient._io import SMBFileTransaction, SMBRawIO, set_info  # noqa: PLC0415
    from smbprotocol.exceptions import SMBOSError  # noqa: PLC0415
    from smbprotocol.file_info import FileRenameInformation  # noqa: PLC0415
    from smbprotocol.open import CreateOptions, FilePipePrinterAccessMask  # noqa: PLC0415

    args = {**kwargs, "mode": "r", "share_access": "rwd", "create_options": CreateOptions.FILE_OPEN_REPARSE_POINT}
    target_raw = SMBRawIO(target, desired_access=FilePipePrinterAccessMask.FILE_READ_ATTRIBUTES, **args)
    try:
        SMBFileTransaction(target_raw).commit()
    except SMBOSError as error:
        if error.errno != errno.ENOENT:
            raise
    with SMBRawIO(source, desired_access=FilePipePrinterAccessMask.DELETE, **args) as source_raw:
        shares = {ntpath.normpath(raw.fd.tree_connect.share_name).split("\\")[-1].lower()
                  for raw in (source_raw, target_raw)}
        if source_raw.fd.connection.server_guid != target_raw.fd.connection.server_guid or len(shares) > 1:
            raise ValueError("Cannot rename a file to a different root than the source.")
        tree, name = target_raw.fd.tree_connect, target_raw.fd.file_name
        if tree.is_dfs_share and name.startswith(tree.share_name[2:]):  # the path in the share, not the DFS name
            name = name[len(tree.share_name) - 1:]
        with SMBFileTransaction(source_raw) as transaction:
            information = FileRenameInformation()
            information["replace_if_exists"] = replace
            information["file_name"] = name
            set_info(transaction, information)


class SMBDriver(StorageDriver):
    type = "smb"
    label = gettext_lazy("SMB (Windows share)")
    params = (
        Param("host", gettext_lazy("Server"), placeholder="nas.local",
              help=gettext_lazy("The server's name or IP address.")),
        Param("share", gettext_lazy("Shared folder"), placeholder="public",
              help=gettext_lazy("The name of the shared folder on that server.")),
        Param("username", gettext_lazy("Username"), required=False,
              help=gettext_lazy("DOMAIN\\user or user@domain for a domain account. Empty: the server's guest account.")),
        Param("password", gettext_lazy("Password"), kind="password", required=False, secret=True),
        Param("port", gettext_lazy("Port"), kind="number", required=False, default=445, minimum=1, maximum=65535, advanced=True),
        Param("encrypt", gettext_lazy("Encrypt"), kind="bool", required=False, default=False, advanced=True,
              help=gettext_lazy("Ask for SMB 3's encryption of everything sent (the server must have it).")),
        Param("base_path", gettext_lazy("Base path"), kind="path", required=False, default="/",
              help=gettext_lazy("The folder of the share that is this storage source's root, like / or /folder1.")),
    )

    can_range = True
    can_direct_download = False
    can_direct_upload = False
    can_move = True
    can_copy = True
    can_search = False
    has_folders = True
    forbidden_chars = '\\:*?"<>|'

    setup_params = ("host", "share", "username", "password")

    # smbclient, or what the tests put in its place.
    client: ClassVar[Any] = None
    # Seconds: connecting (also when smbclient connects again by itself), and how long a failed connection is
    # remembered, so that the requests waiting for it fail at once instead of each trying again.
    connect_timeout: ClassVar[float] = http.CONNECT_TIMEOUT
    failure_ttl: ClassVar[float] = 10.0
    # Seconds a call may wait for the server, as Windows' own SMB client waits for an answer (SessTimeout); and the
    # entries of a listing read in one call, which a long listing that keeps coming gets for each part.
    call_timeout: ClassVar[float] = 60.0
    listing_batch: ClassVar[int] = 1000
    # Entries of one folder's listing at most, as the cloud drivers' (10,000 pages of 100): one takes about 0.7 KB
    # while its folder is read, so a listing the server never ends stops at about 0.7 GB.
    max_listing: ClassVar[int] = 1_000_000

    def __init__(self, config: Mapping[str, Any], *, on_update: Callable[[dict[str, Any]], None] | None = None):
        super().__init__(config, on_update=on_update)
        self.log = logging.getLogger(f"hfile.storage.{self.type}")
        self._smb = self.client or _client()
        # rename_information() above, or the tests' stand-in for smbclient's own.
        self._rename_information = getattr(self._smb, "rename_information", None) or rename_information
        host = str(self.config.get("host") or "").strip()
        self._host = _server(host) or host
        self._share = str(self.config.get("share") or "").strip().strip("\\/")
        self._base = paths.clean(self.config.get("base_path") or "/")
        username = str(self.config.get("username") or "").strip()
        self._connection_cache: dict[str, Any] = {}
        self._session_lock = threading.Lock()
        self._failure: DriverError | None = None  # the last failed connection, until _failed_until
        self._failed_until = 0.0
        self._login = {
            "username": username or "Guest",
            "password": str(self.config.get("password") or "") if username else "",
            "port": as_int(self.config.get("port")) or 445,
        }
        # What register_session and every call get: a connection smbclient opens again by itself (the server closed
        # the old one) asks for the same signing and encryption.
        self._session = {**self._login, "encrypt": True if self.config.get("encrypt") else None,
                         "require_signing": bool(username)}

    def close(self) -> None:
        try:
            self._call(self._smb.reset_connection_cache, fail_on_error=False, connection_cache=self._connection_cache)
        except Exception:  # noqa: BLE001 - closing a connection that is gone already, or a server that doesn't answer
            pass

    # -- the admin form

    @classmethod
    def validate_config(cls, config: Mapping[str, Any]) -> dict[str, str]:
        errors: dict[str, str] = {}
        if _server(str(config.get("host") or "").strip()) is None:
            errors["host"] = gettext("Give the server's name or IP address, without \\\\ or smb://.")
        share = str(config.get("share") or "").strip().strip("\\/")
        if not share or any(ch in share for ch in '\\/:*?"<>|'):
            errors["share"] = gettext("Give the name of the shared folder only, like public.")
        try:
            paths.clean(config.get("base_path") or "/")
        except InvalidPath as error:
            errors["base_path"] = gettext("Invalid base path: %(message)s") % {"message": error.message}
        if config.get("encrypt") and not str(config.get("username") or "").strip():
            errors["encrypt"] = gettext("The server's guest account can't encrypt: please fill in a username, or "
                                        "turn this off.")
        return errors

    # -- the share

    def _unc(self, path: str) -> str:
        """The UNC path of the storage path `path`; InvalidPath for a name with \\ in it, NotFound for one with ":"
        (Names above)."""
        for part in paths.segments(path):
            if "\\" in part:
                raise InvalidPath(gettext("Names in SMB storage can't contain \\."))
            if ":" in part:
                raise NotFound()  # NTFS stream names are not directory entries
        inner = paths.rebase(path, self._base)
        tail = "\\".join(paths.segments(inner))
        return f"\\\\{self._host}\\{self._share}" + (f"\\{tail}" if tail else "")

    def _kwargs(self) -> dict[str, Any]:
        """What each smbclient call gets: this instance's connection cache and settings. The session is registered
        again whenever the connection is gone (the server closed it): smbclient would open a new one by itself, with
        its own defaults (signing required, no encryption, a guest's empty password taken for none)."""
        if not self._logged_on():
            with self._session_lock:
                if not self._logged_on():
                    if time.monotonic() < self._failed_until and self._failure is not None:
                        raise type(self._failure)(self._failure.message)
                    try:
                        self._call(self._smb.register_session, self._host, connection_cache=self._connection_cache,
                                   connection_timeout=self.connect_timeout, **self._session)
                    except DriverError as error:
                        self._failure, self._failed_until = error, time.monotonic() + self.failure_ttl
                        raise
        return {"connection_cache": self._connection_cache, "connection_timeout": self.connect_timeout, **self._session}

    def _logged_on(self) -> bool:
        """Is this instance's connection open, with a session of its account (smbclient's cache)?"""
        connection = self._connection_cache.get(f"{self._host.lower()}:{self._login['port']}")
        return (connection is not None and connection.transport.connected
                and any(session.username == self._login["username"] for session in connection.session_table.values()))

    def _call(self, function: Callable[..., Any], *args: Any, limited: bool = True, **kwargs: Any) -> Any:
        """function(*args, **kwargs), which asks smbclient something, its errors as the storage's (_error()), in
        call_timeout seconds at most unless `limited` is False: smbprotocol waits for an answer until its keep-alives
        fail (about 20 minutes, a NAS that hangs once connected), so a watchdog then cuts this instance's connections
        off (_cut_off()), which ends the call (BackendError) and whatever else waits on them; the next call connects
        again."""
        connections = list(self._connection_cache.values())  # close() takes them out of the cache first
        cut = threading.Event()

        def cut_off() -> None:
            cut.set()
            self._cut_off(connections)

        watchdog = threading.Timer(self.call_timeout, cut_off) if limited else None
        if watchdog is not None:
            watchdog.daemon = True
            watchdog.start()
        try:
            return function(*args, **kwargs)
        except DriverError:
            raise
        except Exception as error:  # noqa: BLE001 - mapped to the storage's errors, or BackendError
            if cut.is_set():
                raise BackendError(ngettext("The storage didn't finish answering in %(seconds)s second. Please try again later.", "The storage didn't finish answering in %(seconds)s seconds. Please try again later.", int(self.call_timeout)) % {"seconds": format(self.call_timeout, "g")}) from None
            raise self._error(error) from None
        finally:
            if watchdog is not None:
                watchdog.cancel()

    def _cut_off(self, connections: list[Any]) -> None:
        """Shut down the sockets of `connections` and of the connections in the cache now: smbprotocol's worker thread
        then finds its connection closed and wakes every request waiting for an answer on it, which fail, and the
        next call opens a new one (_logged_on()). The socket is smbprotocol's Tcp._sock, shut down without the lock
        that Tcp.close() takes first, which a send held up by a server that reads no more keeps. On Windows shutting a
        socket down doesn't wake the select() the worker waits in for each answer, so nothing failed and the site's
        call waited on: there the socket is closed too, which wakes it, and taken for closed first (Tcp.connected), or
        smbprotocol would close it again, fail, and keep the connection for the next call."""
        for connection in [*connections, *self._connection_cache.values()]:
            transport = getattr(connection, "transport", None)
            sock = getattr(transport, "_sock", None)
            if sock is not None:
                with contextlib.suppress(OSError):  # closed already
                    sock.shutdown(socket.SHUT_RDWR)
                if os.name == "nt":
                    transport.connected = False
                    sock.close()

    def _error(self, error: Exception) -> DriverError:
        from smbprotocol import exceptions as smb_errors  # noqa: PLC0415

        if isinstance(error, (smb_errors.SMBAuthenticationError, smb_errors.LogonFailure)):
            return AuthError(gettext("The SMB server refused the username or password."))
        if isinstance(error, smb_errors.BadNetworkName):
            return NotFound(gettext("The server %(host)s has no share named %(share)s.") % {"host": self._host, "share": self._share})
        if isinstance(error, smb_errors.AccessDenied):
            return DriverError(gettext("The SMB server refused this: no permission."))
        if isinstance(error, smb_errors.SMBLinkRedirectionError):  # to a local path of the server, or another share
            return DriverError(gettext("A link on the SMB server leads to %(target)s, which can't be followed from "
                                       "here.") % {"target": error.target})
        # The server's NT status first: smbclient gives some of them no errno (STATUS_NO_SUCH_FILE, which Samba and
        # others answer for a missing file, has errno 0).
        status = getattr(error, "ntstatus", None) or getattr(error, "status", None)
        if status in _LOGON_REFUSED:
            return AuthError(gettext("The SMB server refused the account %(username)s: %(reason)s.")
                             % {"username": self._login["username"], "reason": _LOGON_REFUSED[status]})
        if status in _MISSING:
            return NotFound()
        if status == 0xC0000035:  # STATUS_OBJECT_NAME_COLLISION
            return AlreadyExists()
        if status == 0xC0000103:  # STATUS_NOT_A_DIRECTORY
            return NotADirectory()
        if status == 0xC00000BA:  # STATUS_FILE_IS_A_DIRECTORY
            return AlreadyExists()
        if status == 0xC00000CC:  # STATUS_BAD_NETWORK_NAME
            return NotFound(gettext("The server %(host)s has no share named %(share)s.") % {"host": self._host, "share": self._share})
        if status in (0xC0000022, 0xC0000061):  # STATUS_ACCESS_DENIED, STATUS_PRIVILEGE_NOT_HELD
            return DriverError(gettext("The SMB server refused this: no permission."))
        if status in (0xC0000043, 0xC0000054, 0xC0000055):  # SHARING_VIOLATION, FILE_LOCK_CONFLICT, LOCK_NOT_GRANTED
            return DriverError(gettext("The file is in use on the SMB server. Please try again later."))
        if status == 0xC0000101:  # STATUS_DIRECTORY_NOT_EMPTY
            return DriverError(gettext("The folder isn't empty."))
        if status == 0xC000007F:  # STATUS_DISK_FULL
            return DriverError(gettext("The SMB share is out of space."))
        if status == 0xC0000044:  # STATUS_QUOTA_EXCEEDED
            return DriverError(gettext("This account's quota on the SMB share is used up."))
        if status == 0xC0000033:  # STATUS_OBJECT_NAME_INVALID
            return DriverError(gettext("The SMB server doesn't accept this name."))
        code = getattr(error, "errno", None)
        if code == errno.ENOENT:
            return NotFound()
        if code == errno.EEXIST:
            return AlreadyExists()
        if code == errno.ENOTDIR:
            return NotADirectory()
        if code == errno.EISDIR:
            return AlreadyExists()
        if code in (errno.EACCES, errno.EPERM):
            return DriverError(gettext("The SMB server refused this: no permission."))
        if code == errno.ENOTEMPTY:
            return DriverError(gettext("The folder isn't empty."))
        if code == errno.ENOSPC:
            return DriverError(gettext("The SMB share is out of space."))
        if status:  # the server answered, with an error the cases above don't know
            return BackendError(gettext("The SMB server %(host)s answered with an error (%(status)s).")
                                % {"host": self._host, "status": _status_text(status)})
        if isinstance(error, (OSError, ValueError, smb_errors.SMBException)):
            return BackendError(gettext("Couldn't reach the SMB server %(host)s: %(message)s") % {"host": self._host, "message": str(error)[:200]})
        raise error

    def _stat(self, path: str) -> Any:
        return self._call(self._smb.stat, self._unc(path), **self._kwargs())

    def _exists(self, path: str) -> Any | None:
        try:
            return self._stat(path)
        except NotFound:
            return None

    def _scan(self, folder: str, kwargs: dict[str, Any], pattern: str = "*", *, every: bool = False) -> list[Any]:
        """What the server lists in `folder` (a UNC path) that matches `pattern` (a search pattern: * and ? are
        wildcards): each entry's smb_info (smbclient's SMBDirEntryInformation, the name in file_name as the server
        sent it), not the SMBDirEntry, which holds an SMBRawIO (and whose name is what follows the last \\ in it).
        Only names a storage path can have, unless `every`: not "." or "..", nor what usable_name() refuses, nor one
        with \\ or ":" in it (Names above). scandir() asks the server as it is iterated, so errors come then; it is
        read listing_batch entries a call, each part in call_timeout. BackendError past max_listing entries: a server
        that never ends a listing would fill the memory."""
        listing = self._call(self._smb.scandir, folder, search_pattern=pattern, **kwargs)
        found, read = [], 0
        try:
            while True:
                batch = self._call(lambda: list(itertools.islice(listing, self.listing_batch)))
                for item in batch:
                    read += 1
                    if read > self.max_listing:
                        raise BackendError(gettext("This folder's listing is too large."))
                    name = item.smb_info.file_name
                    usable = name not in (".", "..") and usable_name(name) and "\\" not in name and ":" not in name
                    if usable or every:
                        found.append(item.smb_info)
                if len(batch) < self.listing_batch:
                    return found
        except BaseException:
            with contextlib.suppress(Exception):
                self._call(listing.close)  # the folder's handle, when the listing stopped before its end
            raise

    def _own_names(self, path: str) -> None:
        """NotFound when a name in `path` finds an entry by another name than its own (Names above): one with ":"
        (_unc()), or an 8.3 short name. For each name with a "~", its folder is searched for it: the server must list
        the entry by that name (case aside), not by a long one the short name was made for. A folder that isn't
        there has nothing in it by any name, so the names below it are new ones."""
        self._unc(path)
        names = paths.segments(path)
        kwargs = self._kwargs() if any("~" in name for name in names) else {}
        for at, name in enumerate(names):
            if "~" not in name:
                continue
            try:
                listed = self._scan(self._unc("/" + "/".join(names[:at])), kwargs, name, every=True)
            except (NotFound, NotADirectory):
                return
            if listed and not any(_fold(info.file_name) == _fold(name) for info in listed):
                raise NotFound()

    @staticmethod
    def _entry(path: str, info: Any) -> Entry:
        is_dir = stat_module.S_ISDIR(info.st_mode)
        return Entry(name=paths.name(path), path=path, is_dir=is_dir, size=None if is_dir else int(info.st_size),
                     modified=parse_time(int(info.st_mtime)) if info.st_mtime else None)

    @staticmethod
    def _listed(path: str, info: Any) -> Entry:
        """An entry from what a listing said of it (smbclient's SMBDirEntry.smb_info), without asking again."""
        is_dir = bool(info.file_attributes & FILE_ATTRIBUTE_DIRECTORY)
        # UTC; 1601 (FILETIME 0) when the server keeps none, and smbprotocol's naive datetime.max past the year 9999.
        moment = info.last_write_time
        known = moment is not None and moment.tzinfo is not None and moment.timestamp() > 0
        return Entry(name=paths.name(path), path=path, is_dir=is_dir, size=None if is_dir else int(info.end_of_file),
                     modified=moment if known else None)

    # -- files

    def list(self, path: str) -> list[Entry]:
        self._own_names(path)
        kwargs = self._kwargs()
        try:
            found = self._scan(self._unc(path), kwargs)
        except NotFound:
            info = self._exists(path)
            if info is not None and not stat_module.S_ISDIR(info.st_mode):
                raise NotADirectory() from None
            raise
        entries = []
        for info in found:
            child = paths.join(path, info.file_name)
            if not _symlink(info):
                # What the listing said: SMBDirEntry.stat() would ask the server again, with the connection cache
                # only (port 445, no username or password).
                entries.append(self._listed(child, info))
                continue
            try:  # a link is followed as any path is
                entries.append(self._entry(child, self._stat(child)))
            except NotFound:
                continue  # a link to nothing
            except DriverError as error:  # one smbclient can't follow (to a local path, another share): left out
                self.log.info("SMB %s: the link %s is left out of its folder: %s", self._host, child, error.message)
        return entries

    def stat(self, path: str) -> Entry:
        self._own_names(path)
        info = self._stat(path)
        if path == paths.ROOT:
            if not stat_module.S_ISDIR(info.st_mode):
                raise NotFound()
            return Entry(name="", path=paths.ROOT, is_dir=True)
        return self._entry(path, info)

    def open(self, path: str, offset: int = 0, length: int | None = None) -> ReadStream:
        self._own_names(path)
        info = self._stat(path)
        if stat_module.S_ISDIR(info.st_mode):
            raise NotFound()
        # Others may write, rename and delete it meanwhile, as on a local disk: a download (a video streamed for hours)
        # doesn't lock the file, and a document open in Word can be downloaded.
        handle = self._call(self._smb.open_file, self._unc(path), mode="rb", share_access="rwd", **self._kwargs())
        total = int(info.st_size)

        def chunks() -> Iterator[bytes]:
            left = total - offset if length is None else length
            self._call(handle.seek, offset)
            while left > 0:
                piece = self._call(handle.read, min(CHUNK, left))
                if not piece:
                    raise BackendError(gettext("The file read from %(service)s is incomplete. Please try again later.") % {"service": "SMB"})
                left -= len(piece)
                yield piece

        size = total - offset if length is None else length
        return ReadStream(chunks(), size=size, total=total, offset=offset,
                          modified=parse_time(int(info.st_mtime)) if info.st_mtime else None,
                          close=lambda: self._call(handle.close))

    def _make_folders(self, path: str) -> None:
        """The folder at `path` and the missing ones above it; NotADirectory when a file is in the way."""
        info = self._exists(path)
        if info is not None:
            if not stat_module.S_ISDIR(info.st_mode):
                raise NotADirectory(gettext("%(path)s is a file, not a folder.") % {"path": path})
            return
        self._make_folders(paths.parent(path))
        try:
            self._call(self._smb.mkdir, self._unc(path), **self._kwargs())
        except AlreadyExists:  # made meanwhile
            pass

    def _replace(self, temporary: str, path: str, kwargs: dict[str, Any]) -> None:
        """The uploaded `temporary` file put in place of `path`."""
        def replace() -> None:
            try:
                self._rename_information(self._unc(temporary), self._unc(path), replace=True, **kwargs)
            except Exception as error:
                if getattr(error, "ntstatus", None) == 0xC0000022:  # STATUS_ACCESS_DENIED: also a target open elsewhere
                    message = gettext("%(name)s couldn't be replaced: the file may be open in another program, or "
                                      "this account may not change it.") % {"name": paths.name(path)}
                    raise DriverError(message) from None
                raise

        self._call(replace)

    def write(self, path: str, data: BinaryIO, size: int) -> None:
        if path == paths.ROOT:
            raise AlreadyExists()
        self._own_names(path)  # a short name would find another file, and replace it
        existing = self._exists(path)
        if existing is not None and stat_module.S_ISDIR(existing.st_mode):
            raise AlreadyExists()
        parent = paths.parent(path)
        self._make_folders(parent)
        temporary = paths.join(parent, TEMP_PREFIX + secrets.token_hex(8))
        kwargs = self._kwargs()
        handle = self._call(self._smb.open_file, self._unc(temporary), mode="wb", **kwargs)
        try:
            try:
                left = size
                while left > 0:
                    piece = data.read(min(CHUNK, left))
                    if not piece:
                        raise DriverError(gettext("The uploaded data is incomplete: less than the size given."))
                    self._call(handle.write, piece[:left])
                    left -= min(len(piece), left)
            except BaseException:
                try:
                    self._call(handle.close)  # what the writer still holds, in vain: the first error is the one to tell
                except Exception:  # noqa: BLE001
                    pass
                raise
            self._call(handle.close)  # the writer (64 KiB) sends what it still holds: the end of the file
            self._replace(temporary, path, kwargs)
        except BaseException:
            try:
                self._call(self._smb.remove, self._unc(temporary), **kwargs)
            except Exception:  # noqa: BLE001 - it may not be there
                pass
            raise

    def mkdir(self, path: str) -> None:
        self._own_names(path)
        if path == paths.ROOT or self._exists(path) is not None:
            raise AlreadyExists()
        self._make_folders(path)

    def _remove(self, path: str, attributes: int, kwargs: dict[str, Any]) -> None:
        """Delete what is at `path` (a UNC path), which has the file `attributes`: a file; a link (_walked()) itself,
        not what it leads to, as smbclient's rmdir() and remove() open it; a folder with everything in it, walked
        from a stack, not by smbclient's rmtree, which recurses: a folder nested a thousand deep (made by another
        program, or by moving folders into folders here) hit Python's limit. MAX_DEPTH levels below `path` at most,
        as on the local storage. The files of a folder go first, then the folders in it, then it."""
        def unlink(entry: str, flags: int) -> None:  # a file, or a link
            self._call(self._smb.rmdir if flags & FILE_ATTRIBUTE_DIRECTORY else self._smb.remove, entry, **kwargs)

        if not _walked(attributes):
            unlink(path, attributes)
            return
        todo: list[tuple[bool, str, int]] = [(False, path, 1)]  # (emptied already, the folder, its level)
        while todo:
            emptied, folder, level = todo.pop()
            if emptied:
                self._call(self._smb.rmdir, folder, **kwargs)
                continue
            if level > MAX_DEPTH:
                raise DriverError(ngettext("The folders are nested too deep (over %(limit)s level); only "
                                           "part was deleted, so please delete the deeper part on the server.", "The folders are nested too deep (over %(limit)s levels); only part was deleted, so please delete the deeper part on the server.", MAX_DEPTH) % {"limit": MAX_DEPTH})
            todo.append((True, folder, level))
            for info in self._scan(folder, kwargs):
                inner = f"{folder}\\{info.file_name}"
                if _walked(info.file_attributes):
                    todo.append((False, inner, level + 1))
                else:
                    unlink(inner, info.file_attributes)

    def delete(self, path: str) -> None:
        if path == paths.ROOT:
            raise DriverError(gettext("The storage source's root folder can't be deleted."))
        self._own_names(path)
        kwargs = self._kwargs()
        unc = self._unc(path)
        # The entry itself, a link not followed: st_file_attributes says whether it is one.
        self._remove(unc, self._call(self._smb.stat, unc, follow_symlinks=False, **kwargs).st_file_attributes, kwargs)

    def rename(self, path: str, new_name: str) -> None:
        if path == paths.ROOT:
            raise DriverError(gettext("The storage source's root folder can't be renamed."))
        self._own_names(path)
        self._stat(path)
        if new_name == paths.name(path):
            return
        target = paths.join(paths.parent(path), new_name)
        # A share that ignores case finds the file itself under its new spelling: that rename is allowed. (Another
        # entry's short name finds that entry: the name is taken.)
        if self._exists(target) is not None and new_name.casefold() != paths.name(path).casefold():
            raise AlreadyExists()
        self._call(self._rename_information, self._unc(path), self._unc(target), replace=False, **self._kwargs())

    def _target(self, path: str, folder: str, *, copy: bool) -> str:
        if path == paths.ROOT:
            raise DriverError(gettext("The storage source's root folder can't be copied.") if copy else gettext("The storage source's root folder can't be moved."))
        # Shares ignore case (Windows, and Samba for Windows clients): "/A/b" is below "/a".
        if paths.is_inside(folder.casefold(), path.casefold()):
            raise DriverError(gettext("A folder can't be copied into itself.") if copy else gettext("A folder can't be moved into itself."))
        self._stat(path)
        info = self._stat(folder)
        if not stat_module.S_ISDIR(info.st_mode):
            raise NotADirectory()
        target = paths.join(folder, paths.name(path))
        if self._exists(target) is not None:
            raise AlreadyExists()
        return target

    def move(self, path: str, folder: str) -> None:
        self._own_names(path)
        self._own_names(folder)
        if path != paths.ROOT and paths.parent(path) == folder:
            self._stat(path)
            return  # already there
        target = self._target(path, folder, copy=False)
        self._call(self._rename_information, self._unc(path), self._unc(target), replace=False, **self._kwargs())

    def _copy_tree(self, source: str, target: str, kwargs: dict[str, Any]) -> None:
        """The folder `source` copied to `target` (UNC paths), each file by the server's own copy. Not smbclient's
        copytree, which asks for each folder's times without the storage's credentials (copystat). Times aren't kept,
        as with a single file; a link to a folder (_walked()) is left out, as it may lead back up. Folders are walked
        from a stack, MAX_DEPTH levels at most, as in _remove()."""
        todo = [(source, target, 1)]  # (a folder, its copy, its level)
        while todo:
            folder, copy, level = todo.pop()
            if level > MAX_DEPTH:
                raise DriverError(ngettext("The folders are nested too deep (over %(limit)s level).", "The folders are nested too deep (over %(limit)s levels).", MAX_DEPTH) % {"limit": MAX_DEPTH})
            self._call(self._smb.mkdir, copy, **kwargs)
            for info in self._scan(folder, kwargs):
                inner_source, inner_target = f"{folder}\\{info.file_name}", f"{copy}\\{info.file_name}"
                if not info.file_attributes & FILE_ATTRIBUTE_DIRECTORY:
                    self._call(self._smb.shutil.copyfile, inner_source, inner_target, limited=False, **kwargs)
                elif not _walked(info.file_attributes):
                    self.log.info("SMB %s: the link %s isn't copied", self._host, inner_source)
                else:
                    todo.append((inner_source, inner_target, level + 1))

    def copy(self, path: str, folder: str) -> None:
        self._own_names(path)
        self._own_names(folder)
        target = self._target(path, folder, copy=True)
        kwargs = self._kwargs()
        is_dir = stat_module.S_ISDIR(self._stat(path).st_mode)
        # Made under a hidden name in the target's folder first, then renamed to its own without replacing (Changes
        # above): smbclient's copyfile writes straight to the name it is given, and replaces what is there.
        temporary = self._unc(paths.join(folder, TEMP_PREFIX + secrets.token_hex(8)))
        try:
            if is_dir:
                self._copy_tree(self._unc(path), temporary, kwargs)
            else:
                # The server copies it as long as the file takes: not limited (Connections above).
                self._call(self._smb.shutil.copyfile, self._unc(path), temporary, limited=False, **kwargs)
            self._call(self._rename_information, temporary, self._unc(target), replace=False, **kwargs)
        except BaseException:
            try:
                self._remove(temporary, FILE_ATTRIBUTE_DIRECTORY if is_dir else 0, kwargs)
            except Exception:  # noqa: BLE001 - it may not be there, or the server not answer: the first error tells
                pass
            raise
