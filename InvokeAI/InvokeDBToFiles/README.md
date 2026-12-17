# InvokeDBToFiles

A Python utility that reads an [InvokeAI](https://github.com/invoke-ai/InvokeAI) SQLite database and exports generated images into an organized file-based archive. It also supports syncing images from the archive back into an InvokeAI database.

---

## What it does

InvokeAI stores information about generated images (metadata, board assignments, timestamps) in a local SQLite database (`invokeai.db`). Image files themselves live in InvokeAI's `images/` folder but are not organized in any meaningful folder structure.

This script solves two related problems:

### 1. Backup (`InvokeDBToFiles.py`)

Copies images out of the InvokeAI `images/` folder and organizes them into two parallel directory trees inside a target archive folder:

- **Sessions folder** (e.g., `_SESSIONS/`) — images grouped by creation date:
  ```
  _SESSIONS/
    2024-01-15/
      abc123.png
      def456.png
    2024-01-16/
      ghi789.png
  ```

- **Boards folder** (e.g., `_BOARDS/`) — images grouped by InvokeAI project, then by board:
  ```
  _BOARDS/
    _LIBRARY/          ← boards not linked to a project
      Portraits/
        abc123.png
    Sandbox/           ← project
      _INBOX/          ← the project's Inbox board
        jkl012.png
      Landscapes/
        def456.png
  ```

Non-board images (not assigned to any board) are only copied to the sessions folder.

**Projects (InvokeAI 7.0+)**: boards linked to a project are written under a folder named after the project; the project's Inbox board (which InvokeAI names after the project) goes to `_INBOX` so it can't merge with a regular board of the same name. Boards outside any project, and all boards from pre-7.0 databases, go to `_LIBRARY`. Characters not allowed in Windows folder names are replaced with `_`.

**Media subfolders**: when InvokeAI stores a file in a subfolder of its `images/` or `videos/` folder (`image_subfolder` / `video_subfolder` columns), the file is read from that subfolder. Older databases without these columns read from the folder root.

**Videos (InvokeAI 7.0+)** are backed up the same way: when the database contains a `videos` table, `.mp4` files are copied from InvokeAI's `videos/` folder into the same `_SESSIONS/<date>/` and `_BOARDS/<BoardName>/` folders as images. Older databases without video support are processed for images only.

The script performs **incremental backups** by default — it checks the timestamp of the last `images_catalog.json` and only processes images created or updated since then. Set `full_update: true` in the manifest to force a full re-scan.

> **Upgrading from the flat `_BOARDS/<Board>/` layout:** run once with `full_update: true` to populate the new project folders, then delete the old top-level board folders.

After copying, it generates an `images_catalog.json` file in the archive root with metadata for every image (name, board, file paths, generation metadata).

The script also creates a **timestamped backup** of `invokeai.db` in the configured backup directory before processing.

### 2. Archive sync (`sync_boards_archive_to_db.py`, `sync_sessions_archive_to_db.py`)

> [!WARNING]
> **Syncing is potentially destructive and should be used with caution.**
>
> - **Back up your InvokeAI database and `images/` folder before syncing.** The scripts write directly to InvokeAI's database and image directories. Mistakes are difficult to undo.
> - **Back up your archive folders** (`_BOARDS/`, `_SESSIONS/`) as well — the recommended workflow requires emptying them after a successful sync, and you do not want to lose your only copy.
> - Run a sync **only once** per migration. After it completes, empty your archive folder before the next backup run. Failing to do so will cause duplicate processing and potential data inconsistency.
> - **Do not run InvokeAI while a sync is running.** Writing to the database while InvokeAI is open may corrupt it.

Reads images from the archive's boards or sessions folder and imports them back into a target InvokeAI database. Useful for:

- Migrating images between InvokeAI installations or versions
- Restoring images after a database reset

Each sync script:
- Scans every subfolder of its boards/sessions archive directory
- Skips images that already exist in the target database
- Copies new images into InvokeAI's `images/` folder (updating metadata format to `invokeai_metadata` 3.0+ if needed)
- Generates WebP thumbnails in InvokeAI's `thumbnails/` folder
- Creates boards in the database if they don't already exist and adds each image to its board (boards sync only)

> **Note:** Run the sync once, then empty your archive folder before the next backup run to avoid duplicate processing.

### 3. Single folder import (`sync_folder_archive_to_db.py`)

Imports any single folder (not necessarily inside `target_path`) using the same copy/thumbnail/metadata rules as the archive syncs. The folder's contents decide where images go:

| Folder content | Imported as |
|---|---|
| Date-named subfolder (`YYYY-MM-DD`) | Session: images are not put on a board (main Inbox / Uncategorized) and are dated by the folder |
| Any other subfolder | Board named after the subfolder, in the main library (created if missing) |
| Images directly in the folder (e.g. a folder with no subfolders) | Board named after the folder itself, in the main library |

Nested subfolders (e.g. `control/`) are included in their top-level subfolder's session or board. As with the session sync, images that already exist get their date updated when found in a date folder; otherwise they are skipped.

```bash
python sync_folder_archive_to_db.py "D:\Exports\MyFolder"
python sync_folder_archive_to_db.py "D:\Exports\MyFolder" "InvokeAI-5.0"
```

---

## Files

| File | Description |
|---|---|
| `InvokeDBToFiles.py` | Main script — entry point for database-to-archive backups |
| `run_backup.bat` | Runs the backup and then prints catalog statistics on Windows |
| `sync_boards_archive_to_db.py` | Imports images from the boards archive into InvokeAI |
| `sync_sessions_archive_to_db.py` | Imports images from the sessions archive into InvokeAI |
| `sync_folder_archive_to_db.py` | Imports a single folder into InvokeAI (date subfolders as sessions, other subfolders as boards) |
| `catalog_stat.py` | Prints the top 10 models used in `images_catalog.json`; run with `python catalog_stat.py` |
| `_InvokeDBAPI.py` | Database and image utility module (SQLite access, metadata parsing, file helpers) |
| `archive_layout.py` | Decides archive folder paths (project/board grouping, sessions by date) for export and sync |
| `invokedb_manifest_sample.json` | Template configuration file — copy and rename to `invokedb_manifest.json` |
| `invokedb_manifest.json` | Your local configuration (not committed to source control) |
| `requirements.txt` | Python package dependencies |

---

## Requirements

- Python 3.8+
- Install dependencies:

```bash
pip install -r requirements.txt
```

Dependencies: `pandas`, `Pillow`, `tqdm`

---

## Setup

1. Copy `invokedb_manifest_sample.json` to `invokedb_manifest.json`.
2. Edit `invokedb_manifest.json` with your actual paths (see [Configuration](#configuration) below).
3. Run the script:

```bash
python InvokeDBToFiles.py
```

On Windows, run `run_backup.bat` to run the backup followed by catalog statistics. Statistics are skipped if the backup fails.

---

## Configuration

The script reads all settings from `invokedb_manifest.json`. The file must be present in the same directory as the script.

### Top-level keys

| Key | Type | Description |
|---|---|---|
| `target_path` | string | Root folder where the archive will be written |
| `sessions_folder_name` | string | Name of the date-organized subfolder (e.g. `_SESSIONS`) |
| `boards_folder_name` | string | Name of the board-organized subfolder (e.g. `_BOARDS`) |
| `library_folder_name` | string | Optional. Folder under the boards folder for boards not linked to a project. Default `_LIBRARY` |
| `inbox_folder_name` | string | Optional. Folder under a project folder for the project's Inbox board. Default `_INBOX` |
| `invokedb_list` | array | One entry per InvokeAI installation to process |

### Per-instance keys (`invokedb_list` entries)

| Key | Type | Required | Description |
|---|---|---|---|
| `name` | string | Yes | Display name shown in progress output |
| `db_file` | string | Yes | Full path to `invokeai.db` |
| `source_path` | string | Yes | Full path to InvokeAI's `images/` folder |
| `backup_path` | string | Yes | Folder where timestamped database backups are saved |
| `video_source_path` | string | No | Full path to InvokeAI's `videos/` folder (InvokeAI 7.0+). Defaults to a `videos` folder next to `source_path` |
| `thumbnail_path` | string | Sync only | Full path to InvokeAI's `images/thumbnails/` folder |
| `full_update` | boolean | Yes | `true` = process all images; `false` = incremental since last run |

### Example `invokedb_manifest.json`

```json
{
    "target_path": "E:\\Documents\\GenerativeAI\\_InvokeAI-Archive\\",
    "sessions_folder_name": "_SESSIONS",
    "boards_folder_name": "_BOARDS",
    "invokedb_list": [
        {
            "name": "InvokeAI-5.0",
            "db_file": "E:\\Documents\\GenerativeAI\\Invoke\\databases\\invokeai.db",
            "source_path": "E:\\Documents\\GenerativeAI\\Invoke\\images\\",
            "thumbnail_path": "E:\\Documents\\GenerativeAI\\Invoke\\images\\thumbnails\\",
            "backup_path": "E:\\Documents\\GenerativeAI\\Invoke\\databases\\_backups\\",
            "full_update": false
        }
    ]
}
```

Multiple InvokeAI installations can be listed in `invokedb_list` and will be processed sequentially.

### Running an archive sync

Run either script from this folder. By default it syncs into every installation in `invokedb_list`; pass one or more instance `name`s to sync only those:

```bash
python sync_boards_archive_to_db.py
python sync_sessions_archive_to_db.py "InvokeAI-5.0"
```

Each script reads `invokedb_manifest.json`, creates a timestamped database backup, and syncs only its respective archive folder.

**Run the Board sync first, then the session script.** Both scripts show a warning and ask for confirmation (`y`/`yes`) before touching any database; any other answer cancels the sync.

---

## Output

### Archive folder structure

```
<target_path>/
  images_catalog.json        ← full image catalog with metadata
  _SESSIONS/
    2024-01-15/
      abc123.png
    2024-01-16/
      def456.png
      ghi789.png
  _BOARDS/
    _LIBRARY/
      Portraits/
        abc123.png
    Sandbox/
      Landscapes/
        def456.png
```

Images assigned to a board appear in **both** `_BOARDS/<Project or _LIBRARY>/<BoardName>/` and `_SESSIONS/<date>/`.  
Images not assigned to any board appear only in `_SESSIONS/<date>/`.

Non-general image categories (e.g., `control`, `mask`, `user`) are placed in a matching subfolder under their date or board folder.

### `images_catalog.json`

A JSON file written to `target_path` containing:

```json
{
  "last_updated": "2024-01-16",
  "images": [
    {
      "name": "abc123.png",
      "project": null,
      "board": "Portraits",
      "session_file_path": "...\\_SESSIONS\\2024-01-15\\abc123.png",
      "board_file_path": "...\\_BOARDS\\_LIBRARY\\Portraits\\abc123.png",
      "type": "general",
      "metadata": { ... }
    }
  ],
  "videos": [
    {
      "name": "8584414d-....mp4",
      "project": "Sandbox",
      "board": "Video Sandbox",
      "session_file_path": "...\\_SESSIONS\\2026-12-07\\8584414d-....mp4",
      "board_file_path": "...\\_BOARDS\\Sandbox\\Video Sandbox\\8584414d-....mp4",
      "type": "general",
      "metadata": { ... }
    }
  ]
}
```

---

## Metadata compatibility

`InvokeDBAPI.py` can read and convert image metadata from all InvokeAI versions:

| Metadata field | InvokeAI version |
|---|---|
| `dream` / `Dream` | Pre-1.15 |
| `sd-metadata` | 1.15 – 2.3.5 |
| `invokeai` | 2.x |
| `invokeai_metadata` | 3.0+ (no conversion needed) |

Older metadata formats are converted to the 3.0+ `invokeai_metadata` format when copying files during an archive sync.

---

## Known limitations

- Incremental updates do not detect board assignment changes for existing images (only new or updated images are re-evaluated for board membership).
- Archive syncs only restore `.png` images; videos are backed up but not synced back into the database.
- Archive syncs require `thumbnail_path` to be set in the manifest; the scripts will fail without it.
- The boards sync restores boards by name only: it does not recreate projects or link boards to them, and an `_INBOX` folder is restored as a board named after its project folder.
- The `repair_image_dates_db` function is present in the code but commented out in the main execution block — it is an internal maintenance helper and not part of the normal workflow.
