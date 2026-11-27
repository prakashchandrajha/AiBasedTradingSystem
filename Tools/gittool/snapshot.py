"""Fail-closed project snapshots.

The snapshot boundary is deliberately narrower than ``shutil.copytree``:
``gittool.platform_compat.iter_project_files`` is the authoritative source
scope for both :func:`tree_hash` and :class:`TreeSnapshot`.  By default it
includes eligible non-Python files (configuration and other source data); the
``all_files=False`` mode limits the same boundary to ``*.py`` files.

Secrets (dotenv files other than ``.env.example`` and credential/private-key
naming patterns), protected ``git-tool-2`` references, virtual environments,
``.gittool`` state/caches, and symlinks are outside this boundary.  They are
never read for eligibility, copied into a snapshot, or deleted during restore.
That is an intentional safety boundary, not a promise that restore reproduces
those files.

Snapshots are immutable destinations: capture requires a new destination and
never overwrites an existing checkpoint.  A caller promoting a checkpoint
should capture into a new directory and then switch its own pointer only after
capture succeeds.
"""
from __future__ import annotations

import hashlib
import errno
import json
import os
import shutil
import stat
import uuid
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Iterable

from gittool.platform_compat import is_skipped, iter_project_dirs, iter_project_files


_MANIFEST_REL = ".gittool/snapshot.json"
_FORMAT_VERSION = 1
_HASH_PREFIX = "b2:"
_CHUNK_SIZE = 1024 * 1024


class SnapshotError(RuntimeError):
    """Base error for an invalid, unstable, or unverifiable snapshot."""


class SnapshotTopologyError(SnapshotError):
    """Raised when a project or snapshot path could escape through a symlink."""


@dataclass(frozen=True)
class _FileRecord:
    path: str
    content_hash: str
    size: int


@dataclass(frozen=True)
class TreeSnapshot:
    """A sealed snapshot directory and its baseline tree hash.

    ``path`` is stored as an absolute lexical path.  The manifest inside the
    directory carries the authoritative ``all_files`` scope and file list;
    restore revalidates it before changing the project.
    """

    path: str
    tree_hash: str
    # ``None`` lets a caller reopen a snapshot from only the required public
    # ``path`` and ``tree_hash`` fields; the sealed manifest remains the source
    # of truth for that snapshot's scope.
    all_files: bool | None = None

    @classmethod
    def capture(
        cls,
        project: str,
        destination: str,
        *,
        all_files: bool = True,
    ) -> "TreeSnapshot":
        """Capture a stable project tree into a new, external destination.

        The project is hashed and each source file is copied from that sealed
        view.  The project hash and copied-file hashes are checked again after
        copying; any observed race rejects the capture.  An existing
        destination is never replaced, which lets callers promote a
        checkpoint by creating a new one and switching their pointer after the
        new snapshot is sealed.
        """
        project_path = _prepare_project(project)
        destination_path = _prepare_capture_destination(project_path, destination)

        records, sealed_hash = _collect_records(str(project_path), all_files=all_files)
        original_dirs = sorted(rel for rel, _ in iter_project_dirs(project_path))

        created_root = False
        root_identity: tuple[int, int] | None = None
        try:
            try:
                destination_path.mkdir()
            except FileExistsError as exc:
                raise SnapshotError(
                    f"snapshot destination already exists: {destination_path}"
                ) from exc
            created_root = True
            _validate_external_snapshot_root(project_path, destination_path)
            root_stat = os.lstat(destination_path)
            root_identity = (root_stat.st_dev, root_stat.st_ino)

            for rel in original_dirs:
                _make_snapshot_dir(destination_path, rel)
            for record in records:
                source = _project_child(project_path, record.path)
                target = _snapshot_child(destination_path, record.path)
                _copy_file_bytes(source, target, root=destination_path)

            _write_manifest(
                destination_path,
                all_files=all_files,
                tree_hash=sealed_hash,
                records=records,
                directories=original_dirs,
            )

            # Check the copied payload before checking the source tree.  This
            # catches a source change that happens to be reverted before the
            # final project hash is taken.
            _verify_snapshot_payload(destination_path, records, sealed_hash)
            after_hash = tree_hash(str(project_path), all_files=all_files)
            if after_hash != sealed_hash:
                raise SnapshotError(
                    "project changed while snapshot was being captured "
                    f"(before {sealed_hash}, after {after_hash})"
                )
            _validate_snapshot_root_identity(destination_path, root_identity)
        except Exception:
            if created_root and root_identity is not None:
                _remove_new_snapshot(project_path, destination_path, root_identity)
            raise

        return cls(str(destination_path), sealed_hash, all_files)

    def restore(self, project: str) -> str:
        """Restore eligible files and return the verified sealed tree hash.

        All snapshot, project, and target path topology checks happen before
        the first delete or write.  Only currently eligible files absent from
        the sealed file list are removed; secret/excluded paths and their
        contents are untouched.  New empty eligible directories are removed,
        while directories present in the original manifest (including empty
        ones) are retained.
        """
        project_path = _prepare_project(project)
        snapshot_path = _absolute_path(self.path)
        _validate_external_snapshot_root(project_path, snapshot_path, require_exists=True)
        manifest = _load_manifest(snapshot_path, expected_hash=self.tree_hash)
        if self.all_files is not None and bool(manifest["all_files"]) != bool(self.all_files):
            raise SnapshotError("snapshot scope does not match the snapshot object")
        scope = bool(manifest["all_files"])
        _validate_snapshot_tree(snapshot_path, manifest)

        # This is a read-only preflight.  A symlink anywhere in the eligible
        # project topology is unsafe for a later delete/replace operation.
        _validate_project_topology(project_path)
        records, _ = _collect_records(str(project_path), all_files=scope)
        current_files = {record.path: record for record in records}
        baseline_records = {
            record.path: record for record in _manifest_records(manifest)
        }
        baseline_dirs = set(manifest["directories"])

        files_to_delete = sorted(set(current_files) - set(baseline_records))
        current_dirs = {
            rel for rel, _ in iter_project_dirs(project_path)
        }
        dirs_to_clean = sorted(
            current_dirs - baseline_dirs,
            key=lambda rel: (rel.count("/"), rel),
            reverse=True,
        )

        # Validate every target and every deletion while the tree is still
        # untouched.  This also rejects a file-vs-directory collision rather
        # than trying to remove user data to make room for the snapshot.
        for rel in baseline_records:
            _validate_project_target(project_path, rel, expect="file")
        for rel in baseline_dirs:
            _validate_project_target(project_path, rel, expect="directory")
        for rel in files_to_delete:
            _validate_project_target(project_path, rel, expect="file")
        for rel in dirs_to_clean:
            _validate_project_target(project_path, rel, expect="directory")

        # Recheck immediately before mutation.  The preflight above is the
        # fail-safe boundary; this second check narrows the race window for a
        # caller that changes project topology concurrently.
        _validate_project_topology(project_path)
        _validate_external_snapshot_root(project_path, snapshot_path, require_exists=True)

        for rel in files_to_delete:
            target = _project_child(project_path, rel)
            _unlink_regular(target)

        # Restore the original directory topology before replacing files.
        for rel in sorted(baseline_dirs, key=lambda value: (value.count("/"), value)):
            _make_project_dir(project_path, rel)

        for record in sorted(baseline_records.values(), key=lambda item: item.path):
            source = _snapshot_child(snapshot_path, record.path)
            target = _project_child(project_path, record.path)
            _copy_file_bytes(source, target, root=project_path)

        for rel in dirs_to_clean:
            _remove_if_empty_project_dir(project_path, rel)

        _validate_project_topology(project_path)
        actual_hash = tree_hash(str(project_path), all_files=scope)
        if actual_hash != self.tree_hash:
            raise SnapshotError(
                "restore verification failed: "
                f"expected {self.tree_hash}, got {actual_hash}"
            )
        return actual_hash

    def restore_files(self, project: str, paths: Iterable[str]) -> list[str]:
        """Restore selected baseline files without traversing unsafe paths.

        Every path and source is validated before the first mutation. Existing
        files are installed atomically through the same no-follow copy helper
        used by full snapshot restore.
        """
        project_path = _prepare_project(project)
        snapshot_path = _absolute_path(self.path)
        _validate_external_snapshot_root(project_path, snapshot_path, require_exists=True)
        manifest = _load_manifest(snapshot_path, expected_hash=self.tree_hash)
        if self.all_files is not None and bool(manifest["all_files"]) != bool(self.all_files):
            raise SnapshotError("snapshot scope does not match the snapshot object")
        _validate_snapshot_tree(snapshot_path, manifest)
        _validate_project_topology(project_path)

        baseline_paths = {record.path for record in _manifest_records(manifest)}
        requested = sorted({"/".join(_safe_relative(path)) for path in paths})
        plan: list[tuple[str, Path | None]] = []
        for rel in requested:
            if is_skipped(rel):
                raise SnapshotTopologyError(f"target is outside eligible scope: {rel}")
            _validate_project_target(project_path, rel, expect="file")
            source = _snapshot_child(snapshot_path, rel) if rel in baseline_paths else None
            if source is not None:
                _assert_no_symlink_chain(source, require_leaf=True)
            plan.append((rel, source))

        _validate_project_topology(project_path)
        _validate_external_snapshot_root(project_path, snapshot_path, require_exists=True)
        restored: list[str] = []
        for rel, source in plan:
            target = _project_child(project_path, rel)
            if source is None:
                _unlink_regular(target)
            else:
                parent_rel = "/".join(_safe_relative(rel)[:-1])
                if parent_rel:
                    _make_project_dir(project_path, parent_rel)
                _copy_file_bytes(source, target, root=project_path)
            restored.append(rel)
        return restored


def tree_hash(project: str, *, all_files: bool = True) -> str:
    """Return a deterministic hash of the eligible project tree.

    File names and content digests are sorted before the aggregate hash is
    calculated.  Read/stat/open errors are propagated as ``SnapshotError`` or
    the underlying ``OSError``; an incomplete tree is never silently hashed.
    """
    project_path = _prepare_project(project)
    _, aggregate = _collect_records(str(project_path), all_files=all_files)
    return aggregate


def _prepare_project(project: str | os.PathLike) -> Path:
    path = _absolute_path(project)
    _assert_no_symlink_chain(path, require_leaf=True)
    try:
        mode = os.lstat(path).st_mode
    except OSError:
        raise
    if not stat.S_ISDIR(mode):
        raise NotADirectoryError(str(path))
    return path


def _absolute_path(value: str | os.PathLike) -> Path:
    return Path(os.path.abspath(os.fspath(value)))


def _is_under(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _assert_no_symlink_chain(path: Path, *, require_leaf: bool) -> None:
    """Reject symlink ancestors without resolving through them."""
    current = Path(path.anchor)
    parts = path.parts
    start = 1 if path.anchor and parts and parts[0] == path.anchor else 0
    if not path.anchor:
        current = Path()
    for part in parts[start:]:
        current = current / part
        try:
            mode = os.lstat(current).st_mode
        except FileNotFoundError:
            if require_leaf:
                raise SnapshotTopologyError(f"path component is missing: {current}")
            return
        except OSError as exc:
            raise SnapshotTopologyError(f"cannot inspect path component {current}") from exc
        if stat.S_ISLNK(mode):
            raise SnapshotTopologyError(f"symlink path component is unsafe: {current}")


def _prepare_capture_destination(project: Path, destination: str | os.PathLike) -> Path:
    path = _absolute_path(destination)
    _validate_external_snapshot_root(project, path, require_exists=False)
    try:
        os.lstat(path)
    except FileNotFoundError:
        return path
    except OSError as exc:
        raise SnapshotTopologyError(f"cannot inspect snapshot destination: {path}") from exc
    raise SnapshotError(f"snapshot destination already exists: {path}")


def _validate_external_snapshot_root(
    project: Path,
    snapshot: Path,
    *,
    require_exists: bool = False,
) -> None:
    """Ensure a snapshot destination is external and has no symlink path."""
    project = _absolute_path(project)
    snapshot = _absolute_path(snapshot)
    _assert_no_symlink_chain(project, require_leaf=True)
    project_real = project.resolve(strict=True)

    # Check both the lexical path and its resolved form.  The lexical check
    # rejects ``project/new-snapshot`` even when a symlink currently points it
    # elsewhere; the resolved check rejects an external-looking alias into
    # the project.  Both are needed for symlink swaps.
    if _is_under(snapshot, project):
        raise SnapshotTopologyError(
            f"snapshot destination must be outside project: {snapshot}"
        )
    try:
        snapshot_real = snapshot.resolve(strict=require_exists)
    except (OSError, RuntimeError) as exc:
        raise SnapshotTopologyError(f"cannot resolve snapshot destination: {snapshot}") from exc
    if _is_under(snapshot_real, project_real):
        raise SnapshotTopologyError(
            f"snapshot destination resolves inside project: {snapshot}"
        )

    _assert_no_symlink_chain(snapshot, require_leaf=require_exists)
    if require_exists:
        try:
            mode = os.lstat(snapshot).st_mode
        except OSError as exc:
            raise SnapshotTopologyError(f"cannot inspect snapshot destination: {snapshot}") from exc
        if stat.S_ISLNK(mode) or not stat.S_ISDIR(mode):
            raise SnapshotTopologyError(f"snapshot destination is not a real directory: {snapshot}")


def _collect_records(project: str, *, all_files: bool) -> tuple[list[_FileRecord], str]:
    records: list[_FileRecord] = []
    for rel, absolute in iter_project_files(project, all_files=all_files):
        digest, size = _hash_file(Path(absolute))
        records.append(_FileRecord(rel, digest, size))
    records.sort(key=lambda record: record.path)
    return records, _aggregate_hash(records)


def _aggregate_hash(records: Iterable[_FileRecord]) -> str:
    pairs = [
        (record.path, record.content_hash)
        for record in sorted(records, key=lambda item: item.path)
    ]
    blob = json.dumps(pairs, sort_keys=True).encode("utf-8")
    return _HASH_PREFIX + hashlib.blake2b(blob).hexdigest()[:32]


def _hash_file(path: Path) -> tuple[str, int]:
    """Hash one regular file with no-follow and post-read stability checks."""
    try:
        initial = os.lstat(path)
    except OSError:
        raise
    if stat.S_ISLNK(initial.st_mode) or not stat.S_ISREG(initial.st_mode):
        raise SnapshotError(f"eligible path is not a regular file: {path}")

    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise SnapshotError(f"cannot read eligible file: {path}") from exc
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode) or (
            opened.st_dev,
            opened.st_ino,
        ) != (initial.st_dev, initial.st_ino):
            raise SnapshotError(f"eligible file changed while opening: {path}")
        digest = hashlib.blake2b()
        total = 0
        while True:
            chunk = os.read(fd, _CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
            total += len(chunk)
        final = os.fstat(fd)
        if (
            final.st_dev,
            final.st_ino,
            final.st_size,
            final.st_mtime_ns,
        ) != (
            opened.st_dev,
            opened.st_ino,
            opened.st_size,
            opened.st_mtime_ns,
        ):
            raise SnapshotError(f"eligible file changed while reading: {path}")
        return digest.hexdigest()[:32], total
    except OSError as exc:
        raise SnapshotError(f"cannot read eligible file: {path}") from exc
    finally:
        os.close(fd)


def _safe_relative(rel: str) -> tuple[str, ...]:
    """Validate a manifest-relative POSIX path and return its components."""
    if not isinstance(rel, str) or not rel or rel.startswith("/") or "\\" in rel:
        raise SnapshotTopologyError(f"invalid snapshot relative path: {rel!r}")
    parsed = PurePosixPath(rel)
    parts = parsed.parts
    if not parts or str(parsed) != rel or any(part in {"", ".", ".."} for part in parts):
        raise SnapshotTopologyError(f"invalid snapshot relative path: {rel!r}")
    return parts


def _project_child(root: Path, rel: str) -> Path:
    return root.joinpath(*_safe_relative(rel))


def _snapshot_child(root: Path, rel: str) -> Path:
    return root.joinpath(*_safe_relative(rel))


def _make_dir_under(root: Path, rel: str) -> Path:
    """Create a relative directory without traversing symlink components."""
    parts = _safe_relative(rel)
    current = root
    for part in parts:
        current = current / part
        try:
            mode = os.lstat(current).st_mode
        except FileNotFoundError:
            try:
                current.mkdir()
            except FileExistsError:
                # A concurrent creator is acceptable only when it created a
                # real directory; a symlink is still rejected below.
                pass
            try:
                mode = os.lstat(current).st_mode
            except OSError as exc:
                raise SnapshotTopologyError(f"cannot create directory: {current}") from exc
        except OSError as exc:
            raise SnapshotTopologyError(f"cannot inspect directory: {current}") from exc
        if stat.S_ISLNK(mode) or not stat.S_ISDIR(mode):
            raise SnapshotTopologyError(f"directory path is unsafe: {current}")
    return current


def _make_snapshot_dir(root: Path, rel: str) -> Path:
    return _make_dir_under(root, rel)


def _make_project_dir(root: Path, rel: str) -> Path:
    return _make_dir_under(root, rel)


def _copy_file_bytes(source: Path, target: Path, *, root: Path) -> None:
    """Copy one regular file using no-follow descriptors and an atomic replace."""
    root = _absolute_path(root)
    source = _absolute_path(source)
    target = _absolute_path(target)
    _assert_no_symlink_chain(source, require_leaf=True)
    _assert_no_symlink_chain(root, require_leaf=True)
    try:
        target_rel = target.relative_to(root)
    except ValueError as exc:
        raise SnapshotTopologyError(f"copy target escapes root: {target}") from exc
    if not target_rel.parts:
        raise SnapshotTopologyError(f"copy target is a root directory: {target}")
    parent_rel = "/".join(target_rel.parts[:-1])
    if parent_rel:
        _make_dir_under(root, parent_rel)
    _assert_no_symlink_chain(target.parent, require_leaf=True)

    try:
        initial = os.lstat(source)
    except OSError as exc:
        raise SnapshotError(f"cannot inspect snapshot source: {source}") from exc
    if stat.S_ISLNK(initial.st_mode) or not stat.S_ISREG(initial.st_mode):
        raise SnapshotTopologyError(f"copy source is not a regular file: {source}")

    read_flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    write_flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | os.O_BINARY
        if hasattr(os, "O_BINARY")
        else os.O_WRONLY | os.O_CREAT | os.O_EXCL
    )
    write_flags |= getattr(os, "O_NOFOLLOW", 0)
    source_fd: int | None = None
    temp_path = target.parent / f".{target.name}.gittool-tmp-{uuid.uuid4().hex}"
    output_fd: int | None = None
    try:
        try:
            source_fd = os.open(source, read_flags)
            opened = os.fstat(source_fd)
        except OSError as exc:
            raise SnapshotError(f"cannot read snapshot source: {source}") from exc
        if stat.S_ISLNK(opened.st_mode) or not stat.S_ISREG(opened.st_mode):
            raise SnapshotTopologyError(f"snapshot source changed type: {source}")
        if (opened.st_dev, opened.st_ino) != (initial.st_dev, initial.st_ino):
            raise SnapshotError(f"snapshot source changed while opening: {source}")

        try:
            output_fd = os.open(temp_path, write_flags, 0o600)
            while True:
                chunk = os.read(source_fd, _CHUNK_SIZE)
                if not chunk:
                    break
                view = memoryview(chunk)
                while view:
                    written = os.write(output_fd, view)
                    if written <= 0:
                        raise SnapshotError(f"cannot write snapshot target: {target}")
                    view = view[written:]
            if initial.st_mode & 0o111:
                try:
                    os.fchmod(output_fd, 0o755)
                except OSError as err:
                    output_fd = output_fd
            os.fsync(output_fd)
        except OSError as exc:
            raise SnapshotError(f"cannot write snapshot target: {target}") from exc

        final = os.fstat(source_fd)
        if (
            final.st_dev,
            final.st_ino,
            final.st_size,
            final.st_mtime_ns,
        ) != (
            opened.st_dev,
            opened.st_ino,
            opened.st_size,
            opened.st_mtime_ns,
        ):
            raise SnapshotError(f"snapshot source changed while copying: {source}")
    finally:
        if output_fd is not None:
            os.close(output_fd)
        if source_fd is not None:
            os.close(source_fd)

    try:
        _assert_no_symlink_chain(target.parent, require_leaf=True)
        try:
            target_mode = os.lstat(target).st_mode
        except FileNotFoundError:
            target_mode = None
        if target_mode is not None and (
            stat.S_ISLNK(target_mode) or not stat.S_ISREG(target_mode)
        ):
            raise SnapshotTopologyError(f"copy target is unsafe: {target}")
        os.replace(temp_path, target)
    except SnapshotError:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise
    except OSError as exc:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise SnapshotError(f"cannot install snapshot target: {target}") from exc


def _write_manifest(
    root: Path,
    *,
    all_files: bool,
    tree_hash: str,
    records: list[_FileRecord],
    directories: list[str],
) -> None:
    metadata_dir = _make_dir_under(root, ".gittool")
    manifest = {
        "format": _FORMAT_VERSION,
        "all_files": bool(all_files),
        "tree_hash": tree_hash,
        "files": [
            {
                "path": record.path,
                "content_hash": record.content_hash,
                "size": record.size,
            }
            for record in records
        ],
        "directories": directories,
    }
    payload = json.dumps(manifest, ensure_ascii=True, sort_keys=True, indent=2).encode("utf-8")
    target = metadata_dir / "snapshot.json"
    temp_path = metadata_dir / f".snapshot-json-tmp-{uuid.uuid4().hex}"
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    fd: int | None = None
    try:
        fd = os.open(temp_path, flags, 0o600)
        view = memoryview(payload)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise SnapshotError("cannot write snapshot manifest")
            view = view[written:]
        os.fsync(fd)
    except OSError as exc:
        raise SnapshotError(f"cannot write snapshot manifest: {target}") from exc
    finally:
        if fd is not None:
            os.close(fd)
    try:
        _assert_no_symlink_chain(target.parent, require_leaf=True)
        os.replace(temp_path, target)
    except OSError as exc:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise SnapshotError(f"cannot install snapshot manifest: {target}") from exc


def _verify_snapshot_payload(
    root: Path,
    records: list[_FileRecord],
    expected_hash: str,
) -> None:
    checked: list[_FileRecord] = []
    for record in records:
        digest, size = _hash_file(_snapshot_child(root, record.path))
        if (digest, size) != (record.content_hash, record.size):
            raise SnapshotError(f"snapshot payload changed while capturing: {record.path}")
        checked.append(_FileRecord(record.path, digest, size))
    if _aggregate_hash(checked) != expected_hash:
        raise SnapshotError("snapshot payload hash does not match sealed project hash")


def _validate_snapshot_root_identity(
    root: Path,
    identity: tuple[int, int] | None,
) -> None:
    if identity is None:
        return
    _assert_no_symlink_chain(root, require_leaf=True)
    try:
        current = os.lstat(root)
    except OSError as exc:
        raise SnapshotTopologyError(f"snapshot destination disappeared: {root}") from exc
    if stat.S_ISLNK(current.st_mode) or (current.st_dev, current.st_ino) != identity:
        raise SnapshotTopologyError(f"snapshot destination changed topology: {root}")


def _remove_new_snapshot(
    project: Path,
    root: Path,
    identity: tuple[int, int],
) -> None:
    """Best-effort cleanup only when the root is still our new directory."""
    try:
        current = os.lstat(root)
    except OSError:
        return
    if stat.S_ISLNK(current.st_mode) or (current.st_dev, current.st_ino) != identity:
        return
    # Never let cleanup follow a destination parent that was swapped into the
    # project after capture began.  Leaving a partial new checkpoint is safer
    # than risking deletion through an unsafe path.
    try:
        _validate_external_snapshot_root(project, root, require_exists=True)
    except SnapshotError:
        return
    try:
        shutil.rmtree(root)
    except OSError:
        # Capture's original exception is more useful than a cleanup failure;
        # leaving a partial, immutable destination is safer than guessing.
        pass


def _load_manifest(root: Path, *, expected_hash: str) -> dict:
    root = _absolute_path(root)
    _assert_no_symlink_chain(root, require_leaf=True)
    manifest_path = root.joinpath(*_MANIFEST_REL.split("/"))
    _assert_no_symlink_chain(manifest_path, require_leaf=True)
    try:
        mode = os.lstat(manifest_path).st_mode
    except OSError as exc:
        raise SnapshotError(f"snapshot manifest is unavailable: {manifest_path}") from exc
    if stat.S_ISLNK(mode) or not stat.S_ISREG(mode):
        raise SnapshotTopologyError(f"snapshot manifest is not a regular file: {manifest_path}")
    try:
        with open(manifest_path, "rb") as handle:
            manifest = json.load(handle)
    except (OSError, ValueError, TypeError) as exc:
        raise SnapshotError(f"cannot read snapshot manifest: {manifest_path}") from exc
    if not isinstance(manifest, dict) or manifest.get("format") != _FORMAT_VERSION:
        raise SnapshotError("unsupported or malformed snapshot manifest")
    if not isinstance(manifest.get("all_files"), bool):
        raise SnapshotError("snapshot manifest has invalid file-scope flag")
    if manifest.get("tree_hash") != expected_hash:
        raise SnapshotError("snapshot object hash does not match its manifest")
    if not isinstance(manifest.get("files"), list) or not isinstance(
        manifest.get("directories"), list
    ):
        raise SnapshotError("snapshot manifest has invalid file or directory lists")

    normalized_files = []
    seen_files: set[str] = set()
    for entry in manifest["files"]:
        if not isinstance(entry, dict):
            raise SnapshotError("snapshot manifest contains an invalid file entry")
        rel = entry.get("path")
        _safe_relative(rel)
        if is_skipped(rel):
            raise SnapshotTopologyError(f"snapshot manifest crosses excluded path: {rel}")
        if rel in seen_files:
            raise SnapshotError(f"snapshot manifest repeats file: {rel}")
        seen_files.add(rel)
        digest = entry.get("content_hash")
        size = entry.get("size")
        if not isinstance(digest, str) or not digest or not isinstance(size, int) or size < 0:
            raise SnapshotError(f"snapshot manifest has invalid file metadata: {rel}")
        normalized_files.append(
            {"path": rel, "content_hash": digest, "size": size}
        )

    normalized_dirs = []
    seen_dirs: set[str] = set()
    for rel in manifest["directories"]:
        _safe_relative(rel)
        if is_skipped(rel):
            raise SnapshotTopologyError(f"snapshot manifest crosses excluded directory: {rel}")
        if rel in seen_dirs:
            raise SnapshotError(f"snapshot manifest repeats directory: {rel}")
        seen_dirs.add(rel)
        normalized_dirs.append(rel)

    normalized_files.sort(key=lambda entry: entry["path"])
    normalized_dirs.sort()
    file_paths = {entry["path"] for entry in normalized_files}
    if file_paths & seen_dirs:
        raise SnapshotError("snapshot manifest maps one path to both file and directory")
    return {
        "format": _FORMAT_VERSION,
        "all_files": manifest["all_files"],
        "tree_hash": manifest["tree_hash"],
        "files": normalized_files,
        "directories": normalized_dirs,
    }


def _manifest_records(manifest: dict) -> list[_FileRecord]:
    return [
        _FileRecord(entry["path"], entry["content_hash"], entry["size"])
        for entry in manifest["files"]
    ]


def _validate_snapshot_tree(root: Path, manifest: dict) -> None:
    _assert_no_symlink_chain(root, require_leaf=True)
    _assert_no_symlinks_below(root)
    records = _manifest_records(manifest)
    for rel in manifest["directories"]:
        directory = _snapshot_child(root, rel)
        try:
            mode = os.lstat(directory).st_mode
        except OSError as exc:
            raise SnapshotError(f"snapshot directory is missing: {rel}") from exc
        if stat.S_ISLNK(mode) or not stat.S_ISDIR(mode):
            raise SnapshotTopologyError(f"snapshot directory is unsafe: {rel}")
    for record in records:
        path = _snapshot_child(root, record.path)
        digest, size = _hash_file(path)
        if (digest, size) != (record.content_hash, record.size):
            raise SnapshotError(f"snapshot file does not match its manifest: {record.path}")
    if _aggregate_hash(records) != manifest["tree_hash"]:
        raise SnapshotError("snapshot manifest aggregate hash is invalid")


def _assert_no_symlinks_below(root: Path) -> None:
    """Inspect a tree without following links and reject any link in it."""
    root = _absolute_path(root)
    pending = [root]
    while pending:
        directory = pending.pop()
        try:
            with os.scandir(directory) as scan:
                entries = sorted(scan, key=lambda entry: entry.name)
        except OSError as exc:
            raise SnapshotTopologyError(f"cannot inspect snapshot topology: {directory}") from exc
        for entry in entries:
            if entry.name in (".git", ".gittool", ".env", "instruments.json", "universe.json"):
                continue
            try:
                mode = entry.stat(follow_symlinks=False).st_mode
            except OSError as exc:
                raise SnapshotTopologyError(f"cannot inspect snapshot entry: {entry.path}") from exc
            if stat.S_ISLNK(mode):
                raise SnapshotTopologyError(f"symlink in snapshot tree: {entry.path}")
            if stat.S_ISDIR(mode):
                pending.append(Path(entry.path))


def _validate_project_topology(root: Path) -> None:
    """Reject links in paths that could participate in an eligible restore."""
    root = _absolute_path(root)
    _assert_no_symlink_chain(root, require_leaf=True)
    pending = [(root, "")]
    while pending:
        directory, rel_dir = pending.pop()
        try:
            with os.scandir(directory) as scan:
                entries = sorted(scan, key=lambda entry: entry.name)
        except OSError as exc:
            raise SnapshotTopologyError(f"cannot inspect project topology: {directory}") from exc
        for entry in entries:
            rel = f"{rel_dir}/{entry.name}" if rel_dir else entry.name
            try:
                mode = entry.stat(follow_symlinks=False).st_mode
            except OSError as exc:
                raise SnapshotTopologyError(f"cannot inspect project entry: {entry.path}") from exc
            if stat.S_ISLNK(mode):
                # Excluded paths are outside restore's destructive boundary and
                # remain untouched, including a pre-existing secret symlink.
                if not is_skipped(rel):
                    raise SnapshotTopologyError(f"symlink in eligible project tree: {rel}")
                continue
            if stat.S_ISDIR(mode):
                if is_skipped(rel):
                    continue
                pending.append((Path(entry.path), rel))


def _validate_project_target(root: Path, rel: str, *, expect: str) -> None:
    """Check a project target without resolving through a symlink."""
    parts = _safe_relative(rel)
    if is_skipped(rel):
        raise SnapshotTopologyError(f"target is outside eligible scope: {rel}")
    current = root
    for index, part in enumerate(parts):
        current = current / part
        final = index == len(parts) - 1
        try:
            mode = os.lstat(current).st_mode
        except FileNotFoundError:
            if final:
                return
            # All later components are necessarily absent from this lexical
            # path.  They will be created one at a time after preflight.
            return
        except OSError as exc:
            raise SnapshotTopologyError(f"cannot inspect project target: {current}") from exc
        if stat.S_ISLNK(mode):
            raise SnapshotTopologyError(f"symlink project target is unsafe: {rel}")
        if final:
            if expect == "file" and not stat.S_ISREG(mode):
                raise SnapshotTopologyError(f"project target is not a regular file: {rel}")
            if expect == "directory" and not stat.S_ISDIR(mode):
                raise SnapshotTopologyError(f"project target is not a directory: {rel}")
        elif not stat.S_ISDIR(mode):
            raise SnapshotTopologyError(f"project target parent is not a directory: {rel}")


def _unlink_regular(path: Path) -> None:
    try:
        mode = os.lstat(path).st_mode
    except FileNotFoundError:
        return
    except OSError as exc:
        raise SnapshotTopologyError(f"cannot inspect file to remove: {path}") from exc
    if stat.S_ISLNK(mode) or not stat.S_ISREG(mode):
        raise SnapshotTopologyError(f"refusing to remove unsafe project path: {path}")
    try:
        os.unlink(path)
    except OSError as exc:
        raise SnapshotError(f"cannot remove orphan eligible file: {path}") from exc


def _remove_if_empty_project_dir(root: Path, rel: str) -> None:
    path = _project_child(root, rel)
    try:
        mode = os.lstat(path).st_mode
    except FileNotFoundError:
        return
    except OSError as exc:
        raise SnapshotTopologyError(f"cannot inspect directory to remove: {path}") from exc
    if stat.S_ISLNK(mode) or not stat.S_ISDIR(mode):
        raise SnapshotTopologyError(f"refusing to remove unsafe project directory: {path}")
    try:
        os.rmdir(path)
    except OSError as exc:
        # A directory containing an excluded secret/reference, or another
        # caller's file, is intentionally preserved.  Other failures are real
        # restore errors and must not be hidden.
        if exc.errno in {errno.ENOTEMPTY, errno.EEXIST}:
            return
        raise SnapshotError(f"cannot clean new project directory: {path}") from exc
