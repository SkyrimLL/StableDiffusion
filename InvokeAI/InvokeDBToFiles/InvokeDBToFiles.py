# With database synchronization code borrowed from: 
# https://github.com/invoke-ai/InvokeAI/blob/231e5ec94afd91237fa57013e16f5cf0ce879f5d/invokeai/frontend/install/import_images.py

# TO DO  
# - Incremental updates are not detecting board assignment
 
import  _InvokeDBAPI  as inv

import os
import os.path
import fnmatch
import re
import shutil
import json
import filecmp

from tqdm import tqdm

from datetime import datetime, date 
import time
from time import sleep

from _archive_layout import ArchiveLayout



def process_invokedb_backup():
    catalog_data = {}

    try:
        with open("invokedb_manifest.json", 'r') as config_file:
            invokedb_list = json.load(config_file)

        layout = ArchiveLayout.from_manifest(invokedb_list)

        for invokedb in invokedb_list["invokedb_list"]:
            TIMESTAMP_STRING = datetime.now().strftime("%Y%m%dT%H%M%SZ")
  
            print(f"Processing: {invokedb['name']}:")

            db_mapper = inv.DatabaseMapper(invokedb["db_file"], invokedb["backup_path"])
            db_mapper.connect()
            db_mapper.backup(TIMESTAMP_STRING)

            print(">> BACKUP STARTED: ") 
            # repair_image_dates_db(db_mapper)
            for spec, media_source_path in get_media_sources(db_mapper, invokedb):
                backup_media(db_mapper, spec, media_source_path, layout, invokedb["full_update"])
                media_catalog = get_media_catalog(db_mapper, spec, layout)
                catalog_data.setdefault(spec.label, []).extend(media_catalog)
            print(">> BACKUP COMPLETE: ") 
            
            db_mapper.disconnect()

        return invokedb_list["target_path"], catalog_data

    except Exception as e:
        print(f">> Error in process_invokedb_backup: {e}")   


def get_media_sources(db_mapper, invokedb):
    """Return (table spec, source folder) pairs for every media type supported by this database."""
    media_sources = [(inv.IMAGE_TABLE_SPEC, invokedb["source_path"])]

    # Videos were introduced in InvokeAI 7.0; older databases have no videos table
    if db_mapper.has_table(inv.VIDEO_TABLE_SPEC.table):
        video_source_path = invokedb.get("video_source_path") or default_video_source_path(invokedb["source_path"])
        media_sources.append((inv.VIDEO_TABLE_SPEC, video_source_path))

    return media_sources


def default_video_source_path(image_source_path):
    """InvokeAI stores videos in a 'videos' folder next to the 'images' folder."""
    invoke_root = os.path.dirname(os.path.normpath(image_source_path))
    return os.path.join(invoke_root, "videos")
  

def copy_if_new(source_file, target_file):
    copyfileflag = False
    # print("Looking for: "+ join(root, fn))
    # print(":: into    : "+ target_file)

    if (not os.path.exists(target_file)):
        # foundfiles = foundfiles + "\n" + "      Found new file: " + target_file   
        copyfileflag = True
    elif (os.path.exists(source_file) and os.path.exists(target_file)):
        if (os.path.getmtime(source_file) > os.path.getmtime(target_file)):
            # Copy newer files - updated recently
            # foundfiles = foundfiles + "\n" + "      Updating newer file: " + target_file   
            copyfileflag = True
        elif (not filecmp.cmp(source_file, target_file)):
            # Copy new or missing files
            # foundfiles = foundfiles + "\n" + "      Updating different file: " + target_file   
            copyfileflag = True 

    return copyfileflag 


def backup_media(db_mapper, spec, source_path, layout, full_update):
    print(f":: Backing up new or updated {spec.label}")

    catalog_filename = os.path.join(layout.target_path, "images_catalog.json")
    last_catalog_update_string = None

    try:
        last_catalog_update = time.strftime('%Y-%m-%d',  time.gmtime(os.path.getmtime(catalog_filename)) )
        last_catalog_update_string = last_catalog_update[:10] # .strftime("%Y-%m-%d")
        print(":: Checking for updates since: %s" % last_catalog_update_string)
    except:
        print(":: Last image catalog not found")
        full_update = True
 
    since_date = None if full_update else last_catalog_update_string
    media_records = db_mapper.get_media_records(spec, since_date=since_date)

    processed_files_count = 0
    pbar = tqdm(total=len(media_records)) 

    for record in media_records: 
        pbar.update(1)

        board_folder = layout.board_folder(record)
        date_folder = layout.session_folder(record)

        # Create folders if needed
        if board_folder:
            os.makedirs(board_folder, exist_ok=True)

        os.makedirs(date_folder, exist_ok=True)

        source_file_path = os.path.join(source_path, record.subfolder, record.name)
        date_destination = os.path.join(date_folder, record.name)

        is_file_processed = False 

        try:
            if board_folder:
                board_destination = os.path.join(board_folder, record.name)
                if copy_if_new(source_file_path, board_destination):
                    shutil.copy2(source_file_path, board_destination)
                    is_file_processed = True

            if copy_if_new(source_file_path, date_destination):
                shutil.copy2(source_file_path, date_destination)
                is_file_processed = True

            if is_file_processed:
                processed_files_count += 1

        except FileNotFoundError:
            print(f"Error: File '{source_file_path}' not found.")
        except Exception as e:
            print(f"Error: {str(e)}")

    pbar.close()

    print(f":: Number of {spec.label} backed up: {processed_files_count}") 


def get_media_catalog(db_mapper, spec, layout):
    print(f":: Generating full {spec.label} catalog")
 
    media_records = db_mapper.get_media_records(spec, include_intermediate=True)
    media_data = []

    pbar = tqdm(total=len(media_records)) 

    for record in media_records: 
        pbar.update(1)

        board_folder = layout.board_folder(record) or layout.target_path
        date_folder = layout.session_folder(record)

        media_data.append({
            "name": record.name,
            "project": record.project_name,
            "board": record.board_name,
            "session_file_path": os.path.join(date_folder, record.name),
            "board_file_path": os.path.join(board_folder, record.name),
            "type": record.category,
            "metadata": json.loads(record.metadata or "{}")
        })

    pbar.close()
  
    return media_data


def save_image_catalog(target_path, media_catalogs):
    catalog_data = {"last_updated": datetime.today().strftime('%Y-%m-%d'), "images": media_catalogs.get("images", []), "videos": media_catalogs.get("videos", [])} 
    catalog_filename = os.path.join(target_path, "images_catalog.json")

    print(f">> Updating images catalog: {catalog_filename}")

    try:
        # Write the updated data to the file
        with open(catalog_filename, 'w') as file:
            json.dump(catalog_data, file, indent=2)
 
    except Exception as e:
        print(f">> Error updating catalog: {catalog_filename}: {e}")


def repair_image_dates_db(db_mapper):
    print(f">> Synchronizing SESSIONS archive to current database") 
    input_path = "E:\\Documents\\GenerativeAI\\_old\\_InvokeAI-Archive\\_SESSIONS" 

    # For each image in Recursively scanned BOARDS target path
    totalfilecount = 0
    processed_images_count = 0
    pattern = "*.png"
    regexpattern = fnmatch.translate(pattern)
    prog = re.compile(regexpattern) 

    for (root, dirs, files) in os.walk(input_path):

        filecount = 0 
        pbar = tqdm(total=len(files)) 
        path, folder_name = os.path.split(root)
        pbar.set_description("Processing %s" % folder_name)

        if (folder_name != "user") and (folder_name != "control") and (folder_name != "mask"):
            for image_name in files:
                m = prog.match(image_name)
                if m:
                    sleep(0.1)
                    pbar.update(1)

                    # Exclude some files
                    # print(f"{root} / {fn}")
                    filecount += 1
                    totalfilecount += 1

                    filepath = os.path.join(root, image_name) 

                    if db_mapper.does_image_exist(image_name):
                        # print(">>>> IMAGE EXISTS - Skipping")
                        processed_images_count += 1
                        
                        date_str = folder_name
                        date_format = '%Y-%m-%d'

                        date_obj = datetime.strptime(date_str, date_format)
                        modified_time = date_obj.strftime('%Y-%m-%d') 
                        # print(f" UPATE images SET updated_at='{modified_time}' WHERE image_name='{image_name}'")
                        db_mapper.update_image_timestamp(image_name, modified_time)

        pbar.close()

    print(f">>>> Processed {processed_images_count} images. Total files: {totalfilecount}")


if __name__ == '__main__':
    # Backup images by date and boards (if any)
    # - Rename invokedb_manifest_sample.json file to invokedb_manifest.json
    # - Remove the dummy data and replace sample paths with your actual path

    # Save catalog to a JSON file  

    invokedb_archive_target_path, catalog_data = process_invokedb_backup()
    save_image_catalog(invokedb_archive_target_path, catalog_data)