"""The PyDLNA media server: HTTP, UPnP services and SSDP glued together."""

from __future__ import annotations

import ipaddress
import logging
import socket
import threading
import uuid
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Iterable, Iterator, Optional, Union

from pydlna.discovery import SSDPResponder
from pydlna.file import MediaFile, MediaFolder, detect_mime_type
from pydlna.formatters import XMLFormatter
from pydlna.handlers import DLNA_RequestHandler
from pydlna.services import ConnectionManagerService, ContentDirectoryService

logger = logging.getLogger(__name__)

_MEDIA_TOP_TYPES = ("audio", "video", "image")


def _is_media(path: Path) -> bool:
    return detect_mime_type(path).split("/", 1)[0] in _MEDIA_TOP_TYPES


class _FilteredHTTPServer(ThreadingHTTPServer):
    """Drops connections from clients outside the server's allowed networks."""

    def verify_request(self, request, client_address) -> bool:  # type: ignore[override]
        app = getattr(self, "app", None)
        if app is not None and not app.is_allowed(client_address[0]):
            logger.info("Refused connection from %s (not in allowed networks)", client_address[0])
            return False
        return True


class MediaLibrary:
    """A collection of media files, each with a stable DLNA object id.

    Files live in the root container (``"0"``) unless they are added under a
    ``MediaFolder``, which lets renderers browse a directory tree.
    """

    def __init__(self, server: Optional["DLNA_Server"] = None) -> None:
        self.server = server
        self._items: dict[str, MediaFile] = {}
        self._folders: dict[str, MediaFolder] = {}
        self._folder_seq = 0
        # container id -> ids of direct children, so Browse needn't scan everything
        self._child_folders: dict[str, list[str]] = {}
        self._child_items: dict[str, list[str]] = {}

    def add(self, path: Union[str, Path, MediaFile], parent_id: str = "0") -> MediaFile:
        """Add a single file and return it with its new object id."""
        media = path if isinstance(path, MediaFile) else MediaFile(Path(path))
        media.id = f"item-{len(self._items)}"
        media.parent_id = parent_id
        media.library = self
        self._items[media.id] = media
        self._child_items.setdefault(parent_id, []).append(media.id)
        return media

    def add_folder(self, title: str, parent_id: str = "0",
                   path: Optional[Path] = None) -> MediaFolder:
        """Add a browsable container and return it with its new object id."""
        self._folder_seq += 1
        folder = MediaFolder(id=f"folder-{self._folder_seq}", title=title,
                             parent_id=parent_id, path=path)
        self._folders[folder.id] = folder
        self._child_folders.setdefault(parent_id, []).append(folder.id)
        return folder

    def add_directory(self, root: Union[str, Path], recursive: bool = True,
                      folders: bool = False) -> int:
        """Add every audio/video/image file under a directory; returns the count.

        With ``folders=True`` (and ``recursive``), each sub-directory that
        contains media becomes a browsable container instead of the files
        being flattened into the root.
        """
        root = Path(root).expanduser()
        if folders and recursive:
            return self._add_tree(root, parent_id="0", seen=set())
        pattern = "**/*" if recursive else "*"
        added = 0
        for path in sorted(root.glob(pattern)):
            if path.is_file() and _is_media(path):
                self.add(path)
                added += 1
        return added

    def _add_tree(self, directory: Path, parent_id: str, seen: set) -> int:
        try:
            real = directory.resolve()
        except OSError:
            return 0
        if real in seen:
            return 0  # symlink/junction loop
        seen.add(real)
        try:
            entries = sorted(directory.iterdir(), key=lambda p: (p.is_file(), p.name.lower()))
        except OSError as exc:
            logger.warning("Skipping %s: %s", directory, exc)
            return 0
        added = 0
        for path in entries:
            if path.name.startswith("."):
                continue
            if path.is_dir():
                folder = self.add_folder(path.name, parent_id=parent_id, path=path)
                count = self._add_tree(path, folder.id, seen)
                if count == 0:
                    self._remove_empty_folder(folder)  # hide folders with no media
                added += count
            elif path.is_file() and _is_media(path):
                self.add(path, parent_id=parent_id)
                added += 1
        return added

    def _remove_empty_folder(self, folder: MediaFolder) -> None:
        del self._folders[folder.id]
        self._child_folders[folder.parent_id].remove(folder.id)
        self._child_folders.pop(folder.id, None)

    def get(self, item_id: str) -> Optional[MediaFile]:
        return self._items.get(item_id)

    def get_folder(self, folder_id: str) -> Optional[MediaFolder]:
        return self._folders.get(folder_id)

    def children(self, container_id: str) -> tuple[list[MediaFolder], list[MediaFile]]:
        """The folders and files directly inside a container."""
        sub_folders = [self._folders[i] for i in self._child_folders.get(container_id, ())]
        files = [self._items[i] for i in self._child_items.get(container_id, ())]
        return sub_folders, files

    def child_count(self, container_id: str) -> int:
        return (len(self._child_folders.get(container_id, ()))
                + len(self._child_items.get(container_id, ())))

    @property
    def folders(self) -> list[MediaFolder]:
        return list(self._folders.values())

    def __getitem__(self, index: int) -> MediaFile:
        return self.files[index]

    @property
    def files(self) -> list[MediaFile]:
        return list(self._items.values())

    def __len__(self) -> int:
        return len(self._items)

    def __iter__(self) -> Iterator[MediaFile]:
        return iter(self._items.values())


class DLNA_Server:
    """A DLNA Digital Media Server.

    Serves device/service descriptions and media bytes over HTTP, answers
    SOAP actions on its UPnP services, and advertises itself over SSDP.
    """

    def __init__(self, name: str = "PyDLNA Media Server", host: str = "0.0.0.0",
                 port: int = 8200, udn: Optional[str] = None,
                 allowed_networks: Optional[Iterable[str]] = None) -> None:
        """``allowed_networks``: CIDRs (e.g. ``["192.168.0.0/16"]``) whose clients
        may connect or discover the server. ``None`` allows everyone; loopback
        is always allowed."""
        self.name = name
        self.host = host
        self.port = port
        self.udn = udn or f"uuid:{uuid.uuid4()}"
        self.allowed_networks = (
            None if allowed_networks is None
            else [ipaddress.ip_network(n, strict=False) for n in allowed_networks]
        )
        self.library = MediaLibrary(server=self)
        self.content_directory = ContentDirectoryService(self.library, root_title=name)
        self.connection_manager = ConnectionManagerService(self.library)
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._ssdp: Optional[SSDPResponder] = None

    def is_allowed(self, address: str) -> bool:
        """Whether a client at ``address`` may talk to this server."""
        if self.allowed_networks is None:
            return True
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            return False
        if getattr(ip, "ipv4_mapped", None):
            ip = ip.ipv4_mapped
        return ip.is_loopback or any(ip in network for network in self.allowed_networks)

    def __enter__(self) -> "DLNA_Server":
        """Start the server; usable as ``with DLNAServer(...) as server:``."""
        self.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()

    # -- Properties -----------------------------------------------------------

    @property
    def local_ip(self) -> str:
        """Best-effort guess of the LAN IP to advertise.

        Tries the default-route interface first: the multicast route can land
        on a virtual adapter (Hyper-V/WSL/VPN) with a link-local address that
        renderers can't reach.
        """
        for target in ("8.8.8.8", "239.255.255.250"):  # UDP connect: no traffic is sent
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                sock.connect((target, 1900))
                address = sock.getsockname()[0]
                if address and not address.startswith(("0.", "169.254.")):
                    return address
            except OSError:
                pass
            finally:
                sock.close()
        return "127.0.0.1"

    def local_ip_for(self, target: str) -> str:
        """The local IP that traffic to ``target`` would leave from."""
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect((target, 80))  # UDP: no traffic is sent
            return sock.getsockname()[0]
        except OSError:
            return self.local_ip
        finally:
            sock.close()

    @property
    def base_url(self) -> str:
        host = self.host if self.host not in ("", "0.0.0.0") else self.local_ip
        return f"http://{host}:{self.port}"

    # -- Descriptions ------------------------------------------------------------

    def device_description(self) -> str:
        return XMLFormatter.device_description(self.udn, self.name)

    # -- Lifecycle ------------------------------------------------------------------

    def start(self, advertise: bool = True) -> None:
        """Start the HTTP server (and SSDP advertisements) in the background."""
        if self._httpd is not None:
            return
        self._httpd = _FilteredHTTPServer((self.host, self.port), DLNA_RequestHandler)
        self._httpd.daemon_threads = True
        self._httpd.app = self  # type: ignore[attr-defined]
        self.port = self._httpd.server_address[1]  # resolves port=0
        threading.Thread(
            target=self._httpd.serve_forever, name="pydlna-http", daemon=True
        ).start()
        if advertise:
            location_for = None
            if self.host in ("", "0.0.0.0"):
                # Answer each M-SEARCH with the address facing the asker.
                location_for = lambda ip: f"http://{self.local_ip_for(ip)}:{self.port}/device.xml"
            self._ssdp = SSDPResponder(udn=self.udn, location=f"{self.base_url}/device.xml",
                                       location_for=location_for, allow=self.is_allowed)
            self._ssdp.start()
        logger.info("Serving '%s' at %s", self.name, self.base_url)

    def serve_forever(self) -> None:
        """Start (if needed) and block until ``stop()`` or Ctrl+C."""
        self.start()
        try:
            threading.Event().wait()
        except KeyboardInterrupt:
            pass
        finally:
            self.stop()

    def stop(self) -> None:
        if self._ssdp is not None:
            self._ssdp.stop()
            self._ssdp.join(timeout=2)
            self._ssdp = None
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
