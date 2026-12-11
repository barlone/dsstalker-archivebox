__package__ = "archivebox.misc"

# Post-bootstrap filesystem utilities (atomic_write, get_dir_size).
# Requires archivebox.config (uses get_config for permissions/output settings).
# Not safe to import pre-bootstrap.

import logging
import os
import stat

from json import dump
from pathlib import Path

from atomicwrites import atomic_write as lib_atomic_write

from archivebox.config.common import get_config
from archivebox.misc.util import enforce_types, ExtendedEncoder


@enforce_types
def atomic_write(path: Path | str, contents: dict | str | bytes, overwrite: bool = True, config=None, **config_kwargs) -> None:
    """Safe atomic write to filesystem by writing to temp file + atomic rename"""

    mode = "wb+" if isinstance(contents, bytes) else "w"
    encoding = None if isinstance(contents, bytes) else "utf-8"  # enforce utf-8 on all text writes

    try:
        with lib_atomic_write(path, mode=mode, overwrite=overwrite, encoding=encoding) as f:
            if isinstance(contents, dict):
                dump(contents, f, indent=4, sort_keys=True, cls=ExtendedEncoder)
            elif isinstance(contents, (bytes, str)):
                f.write(contents)
    except OSError as e:
        config = config or get_config(**config_kwargs)
        if config.ENFORCE_ATOMIC_WRITES:
            print(f"[X] OSError: Failed to write {path} with fcntl.F_FULLFSYNC. ({e})")
            print(
                "    You can store the archive/ subfolder on a hard drive or network share that doesn't support support synchronous writes,",
            )
            print(
                "    but the main folder containing the index.sqlite3 and ArchiveBox.conf files must be on a filesystem that supports FSYNC.",
            )
            raise SystemExit(1)

        # retry the write without forcing FSYNC (aka atomic mode)
        with open(path, mode=mode, encoding=encoding) as f:
            if isinstance(contents, dict):
                dump(contents, f, indent=4, sort_keys=True, cls=ExtendedEncoder)
            elif isinstance(contents, (bytes, str)):
                f.write(contents)

    # set file permissions
    config = config or get_config(**config_kwargs)
    os.chmod(path, int(config.OUTPUT_PERMISSIONS, base=8))


def share_outputs_with_dir_group(root: Path | str, config=None) -> None:
    """RuLeaks: give files moved into a setgid output dir that dir's group and OUTPUT_PERMISSIONS group read.

    A setgid dir (archive/users/<user>/ with the reader group, docs/DEPLOY.md step 8) passes its group only to files
    created in it. archivewebpage renames its WACZ in from Chrome's runtime downloads dir, so the file keeps the
    service's own group and the reader (dsStalker) gets EACCES. No setgid on root (upstream layout) — no-op.
    Symlinks are not followed: .persona points to the local Chrome profile copy, which stays private.
    """
    root = Path(root)
    try:
        root_stat = root.stat()
    except FileNotFoundError:
        return
    if not root_stat.st_mode & stat.S_ISGID:
        return
    group_bits = int((config or get_config()).OUTPUT_PERMISSIONS, base=8) & stat.S_IRGRP
    file_bits = group_bits
    dir_bits = stat.S_ISGID | (group_bits | stat.S_IXGRP if group_bits else 0)

    def fix(path: str, extra_bits: int) -> None:
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode):
            return
        try:
            if st.st_gid != root_stat.st_gid:
                os.chown(path, -1, root_stat.st_gid, follow_symlinks=False)
            mode = stat.S_IMODE(st.st_mode)
            if mode | extra_bits != mode or st.st_gid != root_stat.st_gid:  # chown may drop setgid
                os.chmod(path, mode | extra_bits)
        except PermissionError as err:  # the service user must be a member of the group
            logging.getLogger(__name__).warning("cannot give %s group %s: %s", path, root_stat.st_gid, err)

    for dirpath, dirnames, filenames in os.walk(root):  # followlinks=False: symlinked dirs are listed, not entered
        for name in dirnames:
            fix(os.path.join(dirpath, name), dir_bits)
        for name in filenames:
            fix(os.path.join(dirpath, name), file_bits)


@enforce_types
def get_dir_size(path: str | Path, recursive: bool = True, pattern: str | None = None) -> tuple[int, int, int]:
    """get the total disk size of a given directory, optionally summing up
    recursively and limiting to a given filter list
    """
    num_bytes, num_dirs, num_files = 0, 0, 0
    try:
        for entry in os.scandir(path):
            if (pattern is not None) and (pattern not in entry.path):
                continue
            if entry.is_dir(follow_symlinks=False):
                if not recursive:
                    continue
                num_dirs += 1
                bytes_inside, dirs_inside, files_inside = get_dir_size(entry.path)
                num_bytes += bytes_inside
                num_dirs += dirs_inside
                num_files += files_inside
            else:
                num_bytes += entry.stat(follow_symlinks=False).st_size
                num_files += 1
    except OSError:
        # e.g. FileNameTooLong or other error while trying to read dir
        pass
    return num_bytes, num_dirs, num_files
