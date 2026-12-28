import asyncio
import hashlib
import os
import mimetypes
import logging
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from datetime import datetime, timezone, timedelta
from app.config import settings
from app.models.file import BlobFileInfo, FileTreeNode, FileMetadata
from io import BytesIO
import zipfile

logger = logging.getLogger(__name__)

# ---------- backend selection ----------
_use_azure = bool(settings.azure_storage_connection_string)

# Top-level folders holding the app's own state. It is read and written straight
# from storage, never synced from the workspace or restored into it.
_STATE_DIRS = ("sessions", "cron", "private")

# The Docker image's copy of these files wins over blob storage: code deploys
# manage them.
_DEPLOY_MANAGED = (".github/agents/", ".github/skills/", ".copilot/", "tools/")

# The exception: files agents edit as they work, including the records of paid
# pictures and videos. An edit made since the last deploy survives a restart;
# a deploy that changes the same file still wins.
_AGENT_EDITED = (
    "tools/childrens-books/books/",
    "tools/childrens-books/assets/",
    "tools/childrens-books/story-video-generation.json",
)

# Blob metadata: the image version an agent's edit started from, and the file's
# modification time, by which the book engine tells whether exports are current.
_BASE_KEY = "image_md5"
_MTIME_KEY = "mtime"

# MD5 of each agent-editable file as the image shipped it, noted at startup.
_image_md5: dict[str, str] = {}

_TRANSFER_THREADS = 8

# One sync at a time, so that an older copy of a file can't overwrite a newer one.
_sync_lock = threading.Lock()

# Set by the app at startup, once the workspace has been restored. Agent runs
# wait for it: one that started early would read outdated records, and the
# restore would then overwrite what it wrote.
restore_finished: asyncio.Event | None = None

# Whether the stored files are safely in the workspace. Until they are, the
# image's copies of agent-edited files must not replace the stored ones.
workspace_restored = not _use_azure


async def wait_until_restored() -> None:
    """Wait for the startup restore, if this process runs one."""
    if restore_finished is not None:
        await restore_finished.wait()


def is_syncable_path(rel_path: str) -> bool:
    """Return True if a workspace-relative path is eligible for blob storage.

    Single source of truth shared by ``sync_workspace_to_storage`` and any
    caller that needs to link to synced files (e.g. cron report links). Skips
    hidden directories (except ``.github``/``.copilot``), ``__pycache__``,
    ``node_modules``, ``dist`` build folders inside ``tools/``, and the app's
    own state (``_STATE_DIRS``), where a stale local copy would overwrite live
    state.

    Tool dependencies and builds are reinstalled or regenerated on demand;
    agents publish their results under ``output/`` or ``reports/``.
    """
    parts = Path(rel_path).parts
    if not parts:
        return False
    if any((p.startswith(".") and p not in (".github", ".copilot")) or p in ("__pycache__", "node_modules") for p in parts):
        return False
    if parts[0] in _STATE_DIRS:
        return False
    if parts[0] == "tools" and "dist" in parts[1:-1]:
        return False
    return True


def iter_syncable_files(workspace: Path) -> Iterator[Path]:
    """Yield workspace-relative paths eligible for blob storage.

    Never descends into skipped folders: tools hold tens of thousands of
    dependency and build files, and ``dist`` can be a network mount.
    """
    for folder, subfolders, files in os.walk(workspace):
        rel = Path(folder).relative_to(workspace)
        subfolders[:] = [name for name in subfolders if is_syncable_path(str(rel / name / "file"))]
        for name in files:
            if is_syncable_path(str(rel / name)):
                yield rel / name


# ========== Local filesystem backend ==========

def _local_root() -> Path:
    p = Path(settings.workspace_dir)
    p.mkdir(parents=True, exist_ok=True)
    return p


def _local_path(blob_path: str) -> Path:
    # Prevent path traversal
    clean = Path(blob_path)
    if clean.is_absolute() or ".." in clean.parts:
        raise ValueError("Invalid blob path")
    return _local_root() / clean


def _local_list_blobs(prefix: str = "") -> list[BlobFileInfo]:
    root = _local_root()
    search_dir = root / prefix if prefix else root
    items: list[BlobFileInfo] = []
    if not search_dir.exists():
        return items
    for entry in sorted(search_dir.iterdir()):
        rel = str(entry.relative_to(root))
        if entry.is_dir():
            items.append(BlobFileInfo(name=entry.name, path=rel + "/", is_folder=True))
        else:
            stat = entry.stat()
            ct = mimetypes.guess_type(entry.name)[0] or "application/octet-stream"
            items.append(BlobFileInfo(
                name=entry.name, path=rel, is_folder=False,
                size=stat.st_size,
                last_modified=datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc),
                content_type=ct,
            ))
    return items


def _local_get_file_tree(prefix: str = "") -> list[FileTreeNode]:
    root = _local_root()
    search_dir = root / prefix if prefix else root

    def _build(directory: Path, depth: int = 0) -> list[FileTreeNode]:
        nodes: list[FileTreeNode] = []
        if not directory.exists():
            return nodes
        entries = sorted(directory.iterdir(), key=lambda e: (not e.is_dir(), e.name))
        for entry in entries:
            rel = str(entry.relative_to(root))
            if entry.is_dir():
                children = _build(entry, depth + 1)
                nodes.append(FileTreeNode(name=entry.name, path=rel + "/", is_folder=True, children=children))
            else:
                stat = entry.stat()
                ct = mimetypes.guess_type(entry.name)[0] or "application/octet-stream"
                nodes.append(FileTreeNode(
                    name=entry.name, path=rel, is_folder=False,
                    size=stat.st_size,
                    last_modified=datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc),
                    content_type=ct,
                ))
        return nodes

    return _build(search_dir)


def _local_get_blob_content(path: str) -> bytes:
    fp = _local_path(path)
    return fp.read_bytes()


def _local_get_blob_metadata(path: str) -> FileMetadata:
    fp = _local_path(path)
    stat = fp.stat()
    ct = mimetypes.guess_type(fp.name)[0] or "application/octet-stream"
    return FileMetadata(
        name=fp.name, path=path, size=stat.st_size,
        last_modified=datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc),
        content_type=ct,
    )


def _local_upload_blob(path: str, data: bytes, content_type: str = "application/octet-stream") -> str:
    fp = _local_path(path)
    fp.parent.mkdir(parents=True, exist_ok=True)
    fp.write_bytes(data)
    return path


def _local_delete_blob(path: str) -> None:
    fp = _local_path(path)
    if path.endswith("/"):
        import shutil
        if fp.exists():
            shutil.rmtree(fp)
    else:
        if fp.exists():
            fp.unlink()


def _local_download_folder_as_zip(prefix: str) -> bytes:
    root = _local_root()
    search_dir = root / prefix
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        if search_dir.exists():
            for fp in search_dir.rglob("*"):
                if fp.is_file():
                    arcname = str(fp.relative_to(search_dir))
                    zf.writestr(arcname, fp.read_bytes())
    buffer.seek(0)
    return buffer.read()


# ========== Azure Blob Storage backend ==========

def _get_container_client():
    from azure.storage.blob import BlobServiceClient
    blob_service = BlobServiceClient.from_connection_string(settings.azure_storage_connection_string)
    container = blob_service.get_container_client(settings.azure_storage_container)
    try:
        container.get_container_properties()
    except Exception:
        container.create_container()
    return container


def _azure_list_blobs(prefix: str = "") -> list[BlobFileInfo]:
    container = _get_container_client()
    items: list[BlobFileInfo] = []
    seen_folders: set[str] = set()
    for blob in container.list_blobs(name_starts_with=prefix or None):
        rel = blob.name[len(prefix):] if prefix else blob.name
        parts = rel.split("/")
        if len(parts) > 1:
            folder_name = parts[0]
            folder_path = f"{prefix}{folder_name}/"
            if folder_path not in seen_folders:
                seen_folders.add(folder_path)
                items.append(BlobFileInfo(name=folder_name, path=folder_path, is_folder=True))
        else:
            items.append(BlobFileInfo(
                name=blob.name.rsplit("/", 1)[-1], path=blob.name, is_folder=False,
                size=blob.size, last_modified=blob.last_modified,
                content_type=blob.content_settings.content_type if blob.content_settings else None,
            ))
    return items


def _azure_get_file_tree(prefix: str = "") -> list[FileTreeNode]:
    container = _get_container_client()
    root_nodes: dict[str, FileTreeNode] = {}
    for blob in container.list_blobs(name_starts_with=prefix or None):
        rel = blob.name[len(prefix):] if prefix else blob.name
        parts = rel.split("/")
        current_level = root_nodes
        for i, part in enumerate(parts):
            is_last = i == len(parts) - 1
            path_so_far = prefix + "/".join(parts[: i + 1]) + ("" if is_last else "/")
            if part not in current_level:
                node = FileTreeNode(
                    name=part, path=path_so_far, is_folder=not is_last,
                    size=blob.size if is_last else None,
                    last_modified=blob.last_modified if is_last else None,
                    content_type=(blob.content_settings.content_type if blob.content_settings else None) if is_last else None,
                )
                current_level[part] = node
            else:
                node = current_level[part]
            if not is_last:
                if not hasattr(node, "_children_dict"):
                    node._children_dict = {}  # type: ignore
                current_level = node._children_dict  # type: ignore

    def _flatten(nodes: dict[str, FileTreeNode]) -> list[FileTreeNode]:
        result = []
        for node in sorted(nodes.values(), key=lambda n: (not n.is_folder, n.name)):
            if hasattr(node, "_children_dict"):
                node.children = _flatten(node._children_dict)  # type: ignore
                delattr(node, "_children_dict")
            result.append(node)
        return result

    return _flatten(root_nodes)


def _azure_get_blob_content(path: str) -> bytes:
    container = _get_container_client()
    return container.download_blob(path).readall()


def _azure_get_blob_metadata(path: str) -> FileMetadata:
    container = _get_container_client()
    props = container.get_blob_client(path).get_blob_properties()
    ct = props.content_settings.content_type if props.content_settings else "application/octet-stream"
    return FileMetadata(
        name=path.rsplit("/", 1)[-1], path=path, size=props.size,
        last_modified=props.last_modified,
        content_type=ct or "application/octet-stream",
        etag=props.etag,
    )


def _azure_upload_blob(path: str, data: bytes, content_type: str = "application/octet-stream") -> str:
    from azure.storage.blob import ContentSettings
    container = _get_container_client()
    container.upload_blob(
        name=path, data=data, overwrite=True,
        content_settings=ContentSettings(content_type=content_type),
    )
    return path


def _azure_delete_blob(path: str) -> None:
    container = _get_container_client()
    if path.endswith("/"):
        for blob in container.list_blobs(name_starts_with=path):
            container.delete_blob(blob.name)
    else:
        container.delete_blob(path)


def _azure_download_folder_as_zip(prefix: str) -> bytes:
    container = _get_container_client()
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        for blob in container.list_blobs(name_starts_with=prefix):
            data = container.download_blob(blob.name).readall()
            arcname = blob.name[len(prefix):] if prefix else blob.name
            zf.writestr(arcname, data)
    buffer.seek(0)
    return buffer.read()


# ========== Public API (delegates to local or Azure) ==========

if _use_azure:
    list_blobs = _azure_list_blobs
    get_file_tree = _azure_get_file_tree
    get_blob_content = _azure_get_blob_content
    get_blob_metadata = _azure_get_blob_metadata
    upload_blob = _azure_upload_blob
    delete_blob = _azure_delete_blob
    download_folder_as_zip = _azure_download_folder_as_zip
else:
    list_blobs = _local_list_blobs
    get_file_tree = _local_get_file_tree
    get_blob_content = _local_get_blob_content
    get_blob_metadata = _local_get_blob_metadata
    upload_blob = _local_upload_blob
    delete_blob = _local_delete_blob
    download_folder_as_zip = _local_download_folder_as_zip


def _md5(data: bytes) -> str:
    return hashlib.md5(data, usedforsecurity=False).hexdigest()


def _blob_md5(blob) -> str | None:
    digest = blob.content_settings.content_md5 if blob.content_settings else None
    return bytes(digest).hex() if digest else None


def sync_workspace_to_storage() -> int:
    """Upload the workspace files that differ from blob storage.

    Returns the number of files uploaded."""
    with _sync_lock:
        return _upload_changed(("",))


def save_agent_edits() -> int:
    """Store the files agents edit now, rather than when the run ends.

    They record the paid requests that were sent. If a restart lost that, a
    later run could pay for the same thing again."""
    with _sync_lock:
        return _upload_changed(_AGENT_EDITED)


def _upload_changed(prefixes: tuple[str, ...]) -> int:
    if not _use_azure:
        return 0
    workspace = Path(settings.workspace_dir)
    if not workspace.exists():
        return 0
    from azure.storage.blob import ContentSettings
    container = _get_container_client()
    stored = {
        blob.name: _blob_md5(blob)
        for prefix in prefixes for blob in container.list_blobs(name_starts_with=prefix or None)
    }

    if not workspace_restored:
        logger.error("The workspace wasn't restored, so agents' edits are left as stored")

    def upload(rel: Path) -> bool:
        name = rel.as_posix()
        if not workspace_restored and name.startswith(_AGENT_EDITED):
            return False
        try:
            mtime = (workspace / rel).stat().st_mtime
            data = (workspace / rel).read_bytes()
        except FileNotFoundError:  # a temporary file, gone since the scan
            return False
        digest = _md5(data)
        if stored.get(name) == digest:
            return False
        container.upload_blob(
            name=name, data=data, overwrite=True,
            content_settings=ContentSettings(
                content_type=mimetypes.guess_type(rel.name)[0] or "application/octet-stream",
                content_md5=bytearray.fromhex(digest),
            ),
            metadata={_MTIME_KEY: str(mtime), **({_BASE_KEY: _image_md5[name]} if name in _image_md5 else {})},
        )
        return True

    files = [rel for rel in iter_syncable_files(workspace) if rel.as_posix().startswith(prefixes)]
    with ThreadPoolExecutor(_TRANSFER_THREADS) as pool:
        return sum(pool.map(upload, files))


def get_blob_sas_url(blob_path: str, expiry_days: int | None = None) -> str | None:
    """Generate a time-limited, read-only SAS URL for a blob.

    Used to link to report files from cron emails instead of attaching them
    (Azure Communication Services caps email requests at 10 MB). Returns None
    when Azure Storage isn't configured or a shared-key SAS can't be produced
    (e.g. local dev, or a SAS/identity-based connection string) so callers can
    fall back to attaching the file.

    Args:
        blob_path: Workspace-relative path of the blob (same value used as the
            blob name when syncing).
        expiry_days: How long the link stays valid. Defaults to the
            ``email_link_expiry_days`` setting.
    """
    if not _use_azure:
        return None

    days = expiry_days if expiry_days is not None else settings.email_link_expiry_days
    try:
        from azure.storage.blob import (
            BlobServiceClient,
            BlobSasPermissions,
            generate_blob_sas,
        )

        service = BlobServiceClient.from_connection_string(settings.azure_storage_connection_string)
        account_key = getattr(service.credential, "account_key", None)
        if not account_key:
            logger.warning("Cannot generate SAS URL for %s: no shared account key available", blob_path)
            return None

        sas_token = generate_blob_sas(
            account_name=service.account_name,
            container_name=settings.azure_storage_container,
            blob_name=blob_path,
            account_key=account_key,
            permission=BlobSasPermissions(read=True),
            expiry=datetime.now(timezone.utc) + timedelta(days=days),
        )
        blob_client = service.get_container_client(
            settings.azure_storage_container
        ).get_blob_client(blob_path)
        return f"{blob_client.url}?{sas_token}"
    except Exception:
        logger.exception("Failed to generate SAS URL for %s", blob_path)
        return None


def _should_restore(blob, local_path: Path) -> bool:
    """Whether a stored file replaces what the workspace has."""
    if not local_path.exists():
        return True
    if blob.name in _image_md5:
        image = _image_md5[blob.name]
        base = (blob.metadata or {}).get(_BASE_KEY)
        return base == image and _blob_md5(blob) != image
    return not blob.name.startswith(_DEPLOY_MANAGED)


def _replaced_by_deploy(blob) -> bool:
    """An agent's edit to a file that this deploy also changed."""
    base = (blob.metadata or {}).get(_BASE_KEY)
    return bool(base) and blob.name in _image_md5 and base != _image_md5[blob.name] and _blob_md5(blob) not in (
        base, _image_md5[blob.name],
    )


def restore_workspace_from_storage() -> int:
    """Download stored files into the local workspace, at startup.

    Restores the files earlier runs created. Files the image ships keep the
    image's version, except agents' own edits (see ``_AGENT_EDITED``). If a
    deploy replaces such an edit, the edited version is kept under
    ``private/replaced/``, because it can record paid work.
    Returns the number of files restored."""
    global workspace_restored
    if not _use_azure:
        return 0
    workspace = Path(settings.workspace_dir)
    workspace.mkdir(parents=True, exist_ok=True)
    _image_md5.clear()
    for rel in iter_syncable_files(workspace):
        if rel.as_posix().startswith(_AGENT_EDITED):
            _image_md5[rel.as_posix()] = _md5((workspace / rel).read_bytes())
    container = _get_container_client()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")

    def restore(blob) -> bool:
        local_path = workspace / blob.name
        if _should_restore(blob, local_path):
            data = container.download_blob(blob.name).readall()
            local_path.parent.mkdir(parents=True, exist_ok=True)
            local_path.write_bytes(data)
            mtime = float((blob.metadata or {}).get(_MTIME_KEY) or 0)
            if mtime:
                os.utime(local_path, (mtime, mtime))
            return True
        if _replaced_by_deploy(blob):
            kept = f"private/replaced/{stamp}/{blob.name}"
            container.upload_blob(kept, container.download_blob(blob.name).readall(), overwrite=True)
            logger.warning("This deploy changed %s, which an agent had edited; the edit is kept at %s", blob.name, kept)
        return False

    blobs = [
        blob for blob in container.list_blobs(include=["metadata"])
        if blob.name.split("/")[0] not in _STATE_DIRS and "__pycache__" not in blob.name.split("/")
    ]
    with ThreadPoolExecutor(_TRANSFER_THREADS) as pool:
        restored = sum(pool.map(restore, blobs))
    workspace_restored = True
    return restored


def restore_data_from_storage() -> int:
    """Download data files (data/ prefix) from blob storage to local workspace.
    Called before agent runs to ensure the agent always sees the latest
    persisted data regardless of the local file state.
    Returns the number of files restored."""
    if not _use_azure:
        return 0
    workspace = Path(settings.workspace_dir)
    workspace.mkdir(parents=True, exist_ok=True)
    container = _get_container_client()
    count = 0
    for blob in container.list_blobs(name_starts_with="data/"):
        local_path = workspace / blob.name
        local_path.parent.mkdir(parents=True, exist_ok=True)
        data = container.download_blob(blob.name).readall()
        local_path.write_bytes(data)
        count += 1
    return count
