import fnmatch
import json
import os
import re
import shutil
import sys
from datetime import datetime
from time import sleep

import PIL.Image
from tqdm import tqdm

import _InvokeDBAPI as inv
from _archive_layout import ArchiveLayout


def sync_boards_archive_to_db(db_mapper, input_dir, boards_folder_name, invokedb, layout):
    print(">> Synchronizing BOARDS archive to current database")
    img_dir = invokedb["source_path"]
    thumbnail_dir = invokedb["thumbnail_path"]

    skipped_images_count = 0
    pattern = "*.png"
    regexpattern = fnmatch.translate(pattern)
    prog = re.compile(regexpattern)

    for root, _, files in os.walk(os.path.join(input_dir, boards_folder_name)):
        pbar = tqdm(total=len(files))
        folder_name = os.path.basename(root)
        pbar.set_description("Processing %s" % folder_name)

        for image_name in files:
            if prog.match(image_name):
                sleep(0.1)
                pbar.update(1)

                filepath = os.path.join(root, image_name)
                _, png_width, png_height = inv.get_file_details(filepath)
                image_metadata, destination_needs_meta_update = inv.get_image_metadata(filepath)
                board_name = layout.board_name_from_folder(root)
                board_id = db_mapper.get_board_id_with_create(board_name)

                if db_mapper.does_image_exist(image_name):
                    skipped_images_count += 1
                else:
                    if destination_needs_meta_update:
                        inv.update_file_metadata_while_copying(
                            filepath, os.path.join(img_dir, image_name), "invokeai_metadata", image_metadata
                        )
                    else:
                        shutil.copy2(filepath, os.path.join(img_dir, image_name))

                    thumbnail_path = os.path.join(thumbnail_dir, os.path.splitext(image_name)[0]) + ".webp"
                    thumbnail_size = 256, 256
                    with PIL.Image.open(filepath) as source_image:
                        source_image.thumbnail(thumbnail_size)
                        source_image.save(thumbnail_path, "webp")

                    modified_time = datetime.fromtimestamp(os.path.getmtime(filepath))
                    db_mapper.add_new_image_to_database(image_name, png_width, png_height, image_metadata, modified_time)
                    db_mapper.add_image_to_board(image_name, board_id)

        pbar.close()

    print(f">>>> Skipped {skipped_images_count} images")


def main():
    with open("invokedb_manifest.json", "r") as config_file:
        manifest = json.load(config_file)

    invokedbs = inv.select_invokedbs(manifest, sys.argv[1:])
    if not inv.confirm_archive_sync("BOARD sync", invokedbs):
        print(">> Board synchronization cancelled.")
        return

    for invokedb in invokedbs:
        db_mapper = inv.DatabaseMapper(invokedb["db_file"], invokedb["backup_path"])
        db_mapper.connect()
        try:
            db_mapper.backup(datetime.now().strftime("%Y%m%dT%H%M%SZ"))
            sync_boards_archive_to_db(
                db_mapper, manifest["target_path"], manifest["boards_folder_name"], invokedb,
                ArchiveLayout.from_manifest(manifest)
            )
        finally:
            db_mapper.disconnect()

    inv.print_finalize_import_warning()


if __name__ == "__main__":
    main()
