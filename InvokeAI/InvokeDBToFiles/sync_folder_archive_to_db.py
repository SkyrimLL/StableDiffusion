"""Import a single archive folder into InvokeAI databases.

Folder layout rules:
- Date-named subfolders (YYYY-MM-DD) are imported as sessions: images are not assigned to a board
  (they land in the main library's Uncategorized/Inbox) and are dated by their folder.
- Any other subfolder is imported as a board named after the subfolder, in the main library.
- Images directly inside the folder are imported to a board named after the folder itself.
"""
import argparse
import json
import os
import shutil
from dataclasses import dataclass
from datetime import datetime
from typing import Iterator, List, Optional, Protocol

import PIL.Image
from tqdm import tqdm

import _InvokeDBAPI as inv

SESSION_DATE_FORMAT = "%Y-%m-%d"
THUMBNAIL_SIZE = (256, 256)
IMAGE_EXTENSION = ".png"


class ImportTarget(Protocol):
    """Decides how an image from a folder is dated and placed in the database."""
    description: str

    def timestamp(self, filepath: str) -> str: ...

    def handle_existing(self, db_mapper, image_name: str) -> None: ...

    def assign(self, db_mapper, image_name: str) -> None: ...


class SessionTarget:
    """Imports images unassigned to any board, dated by their session folder."""

    def __init__(self, date_string: str):
        self.date_string = date_string
        self.description = f"session {date_string}"

    def timestamp(self, filepath):
        return self.date_string

    def handle_existing(self, db_mapper, image_name):
        db_mapper.update_image_timestamp(image_name, self.date_string)

    def assign(self, db_mapper, image_name):
        pass


class BoardTarget:
    """Imports images onto a main-library board (created if missing), dated by file modification time."""

    def __init__(self, board_name: str):
        self.board_name = board_name
        self.description = f"board '{board_name}'"

    def timestamp(self, filepath):
        return datetime.fromtimestamp(os.path.getmtime(filepath)).isoformat(sep=" ")

    def handle_existing(self, db_mapper, image_name):
        pass

    def assign(self, db_mapper, image_name):
        db_mapper.add_image_to_board(image_name, db_mapper.get_board_id_with_create(self.board_name))


@dataclass(frozen=True)
class ImportGroup:
    """A folder of images that share one import target."""
    folder: str
    recursive: bool
    target: ImportTarget

    def image_paths(self) -> Iterator[str]:
        if self.recursive:
            for root, _, files in os.walk(self.folder):
                yield from _png_paths(root, files)
        else:
            yield from _png_paths(self.folder, os.listdir(self.folder))


def _png_paths(folder, file_names):
    for file_name in sorted(file_names):
        path = os.path.join(folder, file_name)
        if file_name.lower().endswith(IMAGE_EXTENSION) and os.path.isfile(path):
            yield path


def _parse_session_date(folder_name) -> Optional[str]:
    try:
        return datetime.strptime(folder_name, SESSION_DATE_FORMAT).strftime(SESSION_DATE_FORMAT)
    except ValueError:
        return None


def plan_folder_import(folder) -> List[ImportGroup]:
    """Classify a folder's contents into import groups according to the folder layout rules."""
    folder = os.path.normpath(folder)
    groups = []
    with os.scandir(folder) as entries:
        subfolders = sorted((entry for entry in entries if entry.is_dir()), key=lambda entry: entry.name)

    for subfolder in subfolders:
        session_date = _parse_session_date(subfolder.name)
        target = SessionTarget(session_date) if session_date else BoardTarget(subfolder.name)
        groups.append(ImportGroup(subfolder.path, recursive=True, target=target))

    root_group = ImportGroup(folder, recursive=False, target=BoardTarget(os.path.basename(folder)))
    if next(root_group.image_paths(), None) is not None:
        groups.append(root_group)
    return groups


class ImageImporter:
    """Copies an archive image into an InvokeAI installation and registers it in the database."""

    def __init__(self, db_mapper, image_dir, thumbnail_dir):
        self._db = db_mapper
        self._image_dir = image_dir
        self._thumbnail_dir = thumbnail_dir

    def import_image(self, filepath, target: ImportTarget) -> bool:
        """Import an image; return False when it already existed in the database."""
        image_name = os.path.basename(filepath)
        if self._db.does_image_exist(image_name):
            target.handle_existing(self._db, image_name)
            return False

        _, png_width, png_height = inv.get_file_details(filepath)
        image_metadata, destination_needs_meta_update = inv.get_image_metadata(filepath)
        destination_path = os.path.join(self._image_dir, image_name)
        if destination_needs_meta_update:
            inv.update_file_metadata_while_copying(filepath, destination_path, "invokeai_metadata", image_metadata)
        else:
            shutil.copy2(filepath, destination_path)
        self._write_thumbnail(filepath, image_name)

        self._db.add_new_image_to_database(image_name, png_width, png_height, image_metadata, target.timestamp(filepath))
        target.assign(self._db, image_name)
        return True

    def _write_thumbnail(self, filepath, image_name):
        thumbnail_path = os.path.join(self._thumbnail_dir, os.path.splitext(image_name)[0] + ".webp")
        with PIL.Image.open(filepath) as source_image:
            source_image.thumbnail(THUMBNAIL_SIZE)
            source_image.save(thumbnail_path, "webp")


def sync_folder_archive_to_db(importer: ImageImporter, groups: List[ImportGroup]):
    print(">> Synchronizing FOLDER archive to current database")
    skipped_images_count = 0
    for group in groups:
        image_paths = list(group.image_paths())
        with tqdm(total=len(image_paths), desc=f"Processing {group.target.description}") as pbar:
            for filepath in image_paths:
                if not importer.import_image(filepath, group.target):
                    skipped_images_count += 1
                pbar.update(1)

    print(f">>>> Skipped {skipped_images_count} images")


def parse_args():
    parser = argparse.ArgumentParser(description="Import a single archive folder into InvokeAI databases.")
    parser.add_argument("folder", help="Folder to import (date subfolders -> sessions, other subfolders -> boards)")
    parser.add_argument("instances", nargs="*", help="InvokeAI instance names from the manifest (default: all)")
    return parser.parse_args()


def main():
    args = parse_args()
    if not os.path.isdir(args.folder):
        raise SystemExit(f"Folder not found: {args.folder}")

    with open("invokedb_manifest.json", "r") as config_file:
        manifest = json.load(config_file)

    groups = plan_folder_import(args.folder)
    if not groups:
        print(f">> No images or subfolders found in {args.folder}")
        return
    for group in groups:
        print(f">> {group.folder} -> {group.target.description}")

    for invokedb in inv.select_invokedbs(manifest, args.instances):
        db_mapper = inv.DatabaseMapper(invokedb["db_file"], invokedb["backup_path"])
        db_mapper.connect()
        try:
            db_mapper.backup(datetime.now().strftime("%Y%m%dT%H%M%SZ"))
            importer = ImageImporter(db_mapper, invokedb["source_path"], invokedb["thumbnail_path"])
            sync_folder_archive_to_db(importer, groups)
        finally:
            db_mapper.disconnect()

    inv.print_finalize_import_warning()


if __name__ == "__main__":
    main()
