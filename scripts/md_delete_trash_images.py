#!/usr/bin/env python3
"""Delete Markdown files after moving referenced local images to Trash.

This is meant for note workflows (Typora/Obsidian/etc.) where a Markdown file
references local image files. It finds referenced image paths and moves those
image files to the OS Trash before removing the Markdown file.
"""

from __future__ import annotations

import argparse
import datetime
import errno
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote
from urllib.parse import unquote, urlparse


_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\(([^)]+)\)")
_OBSIDIAN_IMAGE_RE = re.compile(r"!\[\[([^\]]+)\]\]")
_HTML_IMG_RE = re.compile(
    r"(?is)<img[^>]*\bsrc\s*=\s*(?:\"([^\"]+)\"|'([^']+)'|([^\s>]+))"
)


@dataclass(frozen=True)
class Options:
    yes: bool
    dry_run: bool
    trash_md: bool
    delete_md_permanently: bool
    recursive: bool
    md_suffixes: tuple[str, ...]
    rmdir_empty: bool
    verbose: bool


def _is_remote_src(src: str) -> bool:
    lowered = src.lower()
    return lowered.startswith(("http://", "https://", "data:", "mailto:"))


def _strip_title_from_md_link_target(target: str) -> str:
    """Extract link destination from a Markdown image target.

    Handles:
      - <path with spaces>
      - "path with spaces" "optional title"
      - path "optional title"
    """
    target = target.strip()

    if target.startswith("<") and ">" in target:
        return target[1 : target.index(">")].strip()

    if not target:
        return target

    # Many Markdown renderers allow spaces in the destination even without <...>.
    # So we *don't* split on whitespace blindly. Instead, if there's an explicit
    # title ("..." / '...' / (...)) at the end, strip only that title.
    stripped = target.strip()
    if not stripped:
        return stripped

    # Destination may be quoted.
    quote = stripped[0]
    if quote in ('"', "'"):
        end = stripped.find(quote, 1)
        if end != -1:
            return stripped[1:end].strip()
        return stripped.strip(quote).strip()

    # Strip trailing quoted title:  path "title" / path 'title'
    for quote in ('"', "'"):
        if stripped.endswith(quote):
            start = stripped.rfind(quote, 0, len(stripped) - 1)
            if start != -1 and start > 0 and stripped[start - 1].isspace():
                return stripped[: start - 1].rstrip()

    # Strip trailing paren title: path (title)
    if stripped.endswith(")"):
        open_idx = stripped.rfind("(")
        if open_idx != -1 and open_idx > 0 and stripped[open_idx - 1].isspace():
            return stripped[: open_idx - 1].rstrip()

    return stripped


def _normalize_src(src: str) -> str:
    src = src.strip()
    # Drop querystring / fragment so local paths like "img.png?raw=1" work.
    src = src.split("#", 1)[0].split("?", 1)[0].strip()
    return unquote(src)


def extract_image_srcs(markdown_text: str) -> list[str]:
    srcs: list[str] = []

    for m in _MD_IMAGE_RE.finditer(markdown_text):
        target = _strip_title_from_md_link_target(m.group(1))
        if target:
            srcs.append(target)

    for m in _OBSIDIAN_IMAGE_RE.finditer(markdown_text):
        target = m.group(1).strip()
        if "|" in target:
            target = target.split("|", 1)[0].strip()
        if target:
            srcs.append(target)

    for m in _HTML_IMG_RE.finditer(markdown_text):
        target = m.group(1) or m.group(2) or m.group(3) or ""
        target = target.strip()
        if target:
            srcs.append(target)

    # Normalize, keep order, de-dup.
    seen: set[str] = set()
    out: list[str] = []
    for src in srcs:
        src = _normalize_src(src)
        if not src:
            continue
        if src in seen:
            continue
        seen.add(src)
        out.append(src)
    return out


def _trash_dir() -> Path | None:
    if sys.platform == "darwin":
        return Path.home() / ".Trash"
    if sys.platform.startswith("linux"):
        return Path.home() / ".local/share/Trash/files"
    return None


def _linux_home_trash_base() -> Path:
    return Path.home() / ".local/share/Trash"


def _linux_trash_base_for_path(path: Path) -> Path:
    """Return a best-effort FreeDesktop trash base directory.

    FreeDesktop trash layout is:
      <trash-base>/files
      <trash-base>/info

    For files on other mounts, the spec prefers using a trash directory on that
    mount (e.g. `<mount>/.Trash-<uid>` or `<mount>/.Trash/<uid>`). If that
    isn't writable, fall back to the user's home trash.
    """

    home_base = _linux_home_trash_base()
    uid = os.getuid()

    try:
        mount_point = _find_mount_point(path)
    except Exception:  # noqa: BLE001
        mount_point = Path("/")

    candidates: list[Path] = [
        mount_point / f".Trash-{uid}",
        mount_point / ".Trash" / str(uid),
        home_base,
    ]

    for base in candidates:
        try:
            (base / "files").mkdir(parents=True, exist_ok=True)
            (base / "info").mkdir(parents=True, exist_ok=True)
            return base
        except OSError:
            continue

    # As a last resort, return the home base (caller will error later if needed).
    return home_base


def _write_trashinfo(info_dir: Path, *, trashed_name: str, original_path: Path) -> None:
    """Write a `.trashinfo` file per FreeDesktop spec."""

    # Spec wants URL-escaped path in `Path=`.
    # Use absolute path; don't resolve symlinks so "Put back" is meaningful.
    original_abs = str(original_path.absolute())
    encoded_path = quote(original_abs, safe="/-._~")

    # Most implementations use local time without a timezone suffix.
    deletion_date = datetime.datetime.now().replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%S")

    trashinfo_path = info_dir / f"{trashed_name}.trashinfo"
    payload = (
        "[Trash Info]\n"
        f"Path={encoded_path}\n"
        f"DeletionDate={deletion_date}\n"
    )
    trashinfo_path.write_text(payload, encoding="utf-8")


def _find_mount_point(path: Path) -> Path:
    cur = path.resolve()
    while True:
        if os.path.ismount(cur):
            return cur
        parent = cur.parent
        if parent == cur:
            return cur
        cur = parent


def _trash_dir_for_path(path: Path) -> Path | None:
    """Best-effort OS trash directory for a specific path.

    On macOS, using `~/.Trash` for files on other volumes forces a cross-device
    copy+delete (losing metadata like Finder tags and original creation time).
    Finder instead trashes files *within the same volume* under
    `<volume>/.Trashes/<uid>`.
    """

    if sys.platform == "darwin":
        home_trash = Path.home() / ".Trash"
        try:
            if home_trash.exists() and os.stat(path).st_dev == os.stat(home_trash).st_dev:
                return home_trash
        except FileNotFoundError:
            pass

        mount_point = _find_mount_point(path)
        return mount_point / ".Trashes" / str(os.getuid())

    return _trash_dir()


def _trash_via_osascript(path: Path) -> None:
    """Trash a path via Finder (macOS).

    This preserves Finder's Trash metadata (e.g. original location / "Put Back")
    better than manually moving files into `~/.Trash`.
    """

    script = (
        "on run argv\n"
        "  tell application \"Finder\" to delete POSIX file (item 1 of argv)\n"
        "end run\n"
    )
    result = subprocess.run(
        ["osascript", "-e", script, str(path)],
        check=False,
        text=True,
        capture_output=True,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(f"osascript failed (exit {result.returncode}): {detail}")


def _trash_via_cli(path: Path) -> None:
    """Trash a path via an external CLI (best-effort).

    On macOS, many people install a `trash` command (often via Homebrew).
    That command typically uses the system trash APIs and tends to preserve
    Finder's Trash metadata better than manually moving files into `.Trash`.
    """

    if sys.platform == "darwin":
        trash_bin = shutil.which("trash")
        if trash_bin is None:
            raise FileNotFoundError("'trash' command not found")
        subprocess.run([trash_bin, str(path)], check=True)
        return

    if sys.platform.startswith("linux"):
        gio = shutil.which("gio")
        if gio is not None:
            subprocess.run([gio, "trash", str(path)], check=True)
            return

        trash_put = shutil.which("trash-put")
        if trash_put is not None:
            subprocess.run([trash_put, str(path)], check=True)
            return

        raise FileNotFoundError("No trash CLI found (tried: gio, trash-put)")

    raise FileNotFoundError("No supported trash CLI for this OS")


def _copy_xattrs(src: Path, dst: Path) -> None:
    listxattr = getattr(os, "listxattr", None)
    getxattr = getattr(os, "getxattr", None)
    setxattr = getattr(os, "setxattr", None)
    if listxattr is None or getxattr is None or setxattr is None:
        return

    try:
        names = listxattr(src, follow_symlinks=False)
    except OSError:
        return

    for name in names:
        try:
            value = getxattr(src, name, follow_symlinks=False)
            setxattr(dst, name, value, follow_symlinks=False)
        except OSError:
            # Best-effort: skip attributes we can't read/write.
            continue


def _move_preserving_metadata(src: Path, dst: Path) -> None:
    """Move `src` to `dst`, preserving metadata as best as possible.

    - Prefer rename(2) when possible (preserves all metadata).
    - If a cross-device move is required, copy + copy xattrs + delete.
    """

    try:
        os.rename(src, dst)
        return
    except OSError as e:
        if e.errno != errno.EXDEV:
            raise

    if src.is_symlink():
        target = os.readlink(src)
        os.symlink(target, dst)
        src.unlink()
        return

    if src.is_dir():
        # Not expected for this script, but keep behavior sensible.
        shutil.copytree(src, dst, symlinks=True, copy_function=shutil.copy2)
        shutil.rmtree(src)
        return

    shutil.copy2(src, dst)
    _copy_xattrs(src, dst)
    src.unlink()


def _move_to_trash_fallback(path: Path) -> None:
    if sys.platform.startswith("linux"):
        base = _linux_trash_base_for_path(path)
        files_dir = base / "files"
        info_dir = base / "info"

        original_path = path
        candidate = files_dir / path.name
        if not candidate.exists() and not (info_dir / f"{candidate.name}.trashinfo").exists():
            _move_preserving_metadata(path, candidate)
            _write_trashinfo(info_dir, trashed_name=candidate.name, original_path=original_path)
            return

        stem, suffix = path.stem, path.suffix
        for i in range(1, 10_000):
            candidate = files_dir / f"{stem}-{i}{suffix}"
            if candidate.exists() or (info_dir / f"{candidate.name}.trashinfo").exists():
                continue
            _move_preserving_metadata(path, candidate)
            _write_trashinfo(info_dir, trashed_name=candidate.name, original_path=original_path)
            return

        raise RuntimeError(f"Failed to generate unique trash filename for: {path}")

    trash_dir = _trash_dir_for_path(path)
    if trash_dir is None:
        raise RuntimeError(
            "No Trash implementation for this OS without 'send2trash'."
        )

    try:
        trash_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        # Some volumes (or mount options) may not allow creating `.Trashes`.
        # Fall back to the default per-user trash directory.
        fallback = _trash_dir()
        if fallback is None or fallback == trash_dir:
            raise
        fallback.mkdir(parents=True, exist_ok=True)
        trash_dir = fallback

    candidate = trash_dir / path.name
    if not candidate.exists():
        _move_preserving_metadata(path, candidate)
        return

    stem, suffix = path.stem, path.suffix
    for i in range(1, 10_000):
        candidate = trash_dir / f"{stem}-{i}{suffix}"
        if not candidate.exists():
            _move_preserving_metadata(path, candidate)
            return

    raise RuntimeError(f"Failed to generate unique trash filename for: {path}")


def move_to_trash(path: Path) -> None:
    """Move a path to OS trash."""
    try:
        from send2trash import send2trash  # type: ignore

        send2trash(str(path))
        return
    except ModuleNotFoundError:
        if sys.platform == "darwin":
            try:
                _trash_via_cli(path)
                return
            except Exception:  # noqa: BLE001
                pass

            try:
                _trash_via_osascript(path)
                return
            except Exception:  # noqa: BLE001
                pass
        elif sys.platform.startswith("linux"):
            try:
                _trash_via_cli(path)
                return
            except Exception:  # noqa: BLE001
                pass
        _move_to_trash_fallback(path)


def src_to_local_path(md_file: Path, src: str) -> Path | None:
    if _is_remote_src(src):
        return None

    if src.lower().startswith("file://"):
        parsed = urlparse(src)
        candidate = unquote(parsed.path)
        if candidate:
            return Path(candidate)
        return None

    # Drop any surrounding angle brackets that might slip through.
    if src.startswith("<") and src.endswith(">"):
        src = src[1:-1].strip()

    candidate = Path(src)
    if not candidate.is_absolute():
        candidate = (md_file.parent / candidate).resolve()
        if candidate.exists():
            return candidate

        # Heuristics for common note apps:
        # - Typora: note.md + note.assets/<file>
        # - Obsidian: attachments/<file>
        # Only apply when src is a bare filename.
        if ("/" not in src) and ("\\" not in src):
            for folder in (
                md_file.parent / f"{md_file.stem}.assets",
                md_file.parent / "assets",
                md_file.parent / "attachments",
            ):
                alt = (folder / src).resolve()
                if alt.exists():
                    return alt
        return candidate

    return candidate


def iter_markdown_files(inputs: list[Path], *, recursive: bool, suffixes: tuple[str, ...]) -> list[Path]:
    out: list[Path] = []
    for p in inputs:
        if p.is_dir():
            pattern = "**/*" if recursive else "*"
            for child in p.glob(pattern):
                if child.is_file() and child.suffix.lower() in suffixes:
                    out.append(child)
            continue
        if p.is_file() and p.suffix.lower() in suffixes:
            out.append(p)
            continue
        raise FileNotFoundError(f"Not a markdown file or directory: {p}")
    # Stable ordering.
    return sorted({f.resolve() for f in out})


def rmdir_empty_parents(start: Path, stop_at: Path) -> None:
    """Remove empty directories from start upward until stop_at (inclusive).

    Safety:
      - Never removes stop_at itself
      - Never removes beyond stop_at
    """
    start = start.resolve()
    stop_at = stop_at.resolve()
    cur = start
    while True:
        if cur == stop_at:
            return
        try:
            cur.rmdir()
        except OSError:
            return
        cur = cur.parent


def confirm(prompt: str, *, yes: bool) -> None:
    if yes:
        return
    reply = input(f"{prompt} [y/N] ").strip().lower()
    if reply not in {"y", "yes"}:
        raise SystemExit("Aborted.")


def process_markdown_file(md_file: Path, options: Options) -> int:
    md_file = md_file.resolve()
    text = md_file.read_text(encoding="utf-8", errors="replace")
    srcs = extract_image_srcs(text)
    local_paths: list[Path] = []
    for src in srcs:
        p = src_to_local_path(md_file, src)
        if p is None:
            continue
        local_paths.append(p)

        if options.verbose:
            exists = "exists" if p.exists() else "missing"
            print(f"Resolved image src: {src} -> {p} ({exists})")

    existing_images = [p for p in local_paths if p.exists()]
    missing_images = [p for p in local_paths if not p.exists()]

    print(f"\n# {md_file}")
    print(f"Images referenced: {len(srcs)} (local: {len(local_paths)}, existing: {len(existing_images)})")
    if missing_images:
        print(f"Missing local images (skipped): {len(missing_images)}")

    if existing_images:
        confirm("Move referenced existing images to Trash?", yes=options.yes)
        for img in existing_images:
            if options.dry_run:
                print(f"DRY-RUN trash image: {img}")
            else:
                move_to_trash(img)
                print(f"Trashed image: {img}")

            if options.rmdir_empty:
                # If we just removed the last file in an assets folder, clean it up.
                rmdir_empty_parents(img.parent, stop_at=md_file.parent)

    # Delete/trash markdown file itself.
    if options.delete_md_permanently:
        confirm("Permanently delete the markdown file?", yes=options.yes)
        if options.dry_run:
            print(f"DRY-RUN delete markdown: {md_file}")
        else:
            md_file.unlink()
            print(f"Deleted markdown: {md_file}")
        return 0

    if options.trash_md:
        confirm("Move the markdown file to Trash?", yes=options.yes)
        if options.dry_run:
            print(f"DRY-RUN trash markdown: {md_file}")
        else:
            move_to_trash(md_file)
            print(f"Trashed markdown: {md_file}")
        return 0

    # Default: if neither permanent delete nor trash_md, do nothing.
    print("Markdown left untouched (no --trash-md and no --delete-md-permanently).")
    return 0


def parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Delete markdown files after trashing referenced local images."
    )
    p.add_argument(
        "paths",
        nargs="+",
        help="Markdown files and/or directories containing markdown files.",
    )
    p.add_argument(
        "--yes",
        action="store_true",
        help="Do not prompt for confirmation.",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Print actions without modifying anything.",
    )
    p.add_argument(
        "--recursive",
        action="store_true",
        default=False,
        help="When given a directory, scan recursively for markdown files.",
    )
    p.add_argument(
        "--md-suffix",
        action="append",
        default=[".md"],
        help="Markdown suffix to include (repeatable). Default: .md",
    )
    p.add_argument(
        "--trash-md",
        action="store_true",
        default=True,
        help="Move markdown file to Trash (default).",
    )
    p.add_argument(
        "--keep-md",
        action="store_true",
        help="Do not trash/delete the markdown file.",
    )
    p.add_argument(
        "--delete-md-permanently",
        action="store_true",
        help="Permanently delete markdown file (instead of trash).",
    )
    p.add_argument(
        "--rmdir-empty",
        action="store_true",
        help="Remove empty image directories after trashing images.",
    )
    p.add_argument(
        "--verbose",
        action="store_true",
        help="Print resolved image paths for debugging.",
    )
    return p.parse_args(argv)


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    md_suffixes = tuple(s if s.startswith(".") else f".{s}" for s in args.md_suffix)
    inputs = [Path(p) for p in args.paths]

    trash_md = bool(args.trash_md) and not bool(args.keep_md)
    options = Options(
        yes=bool(args.yes),
        dry_run=bool(args.dry_run),
        trash_md=trash_md,
        delete_md_permanently=bool(args.delete_md_permanently),
        recursive=bool(args.recursive),
        md_suffixes=md_suffixes,
        rmdir_empty=bool(args.rmdir_empty),
        verbose=bool(args.verbose),
    )

    # If user asks for permanent delete, that overrides trashing.
    if options.delete_md_permanently and options.trash_md:
        options = Options(
            **{**options.__dict__, "trash_md": False}  # type: ignore[attr-defined]
        )

    files = iter_markdown_files(inputs, recursive=options.recursive, suffixes=options.md_suffixes)
    if not files:
        print("No markdown files found.")
        return 0

    confirm(
        f"About to process {len(files)} markdown file(s). Continue?",
        yes=options.yes,
    )

    failures = 0
    for f in files:
        try:
            process_markdown_file(f, options)
        except Exception as e:  # noqa: BLE001
            failures += 1
            print(f"ERROR processing {f}: {e}", file=sys.stderr)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
