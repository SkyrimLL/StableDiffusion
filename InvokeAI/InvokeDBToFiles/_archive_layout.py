import os
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

DEFAULT_LIBRARY_FOLDER_NAME = "_LIBRARY"
DEFAULT_INBOX_FOLDER_NAME = "_INBOX"

_INVALID_FOLDER_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def sanitize_folder_name(name):
    """Make a board or project name safe to use as a Windows folder name."""
    cleaned = _INVALID_FOLDER_CHARS.sub("_", name).strip().rstrip(".")
    return cleaned or "_"


@dataclass(frozen=True)
class ArchiveLayout:
    """Decides where media records are placed inside the file archive.

    Boards are grouped by project: _BOARDS/<Project>/<Board>/, with a project's Inbox board
    in _BOARDS/<Project>/<inbox_folder>/ and boards outside any project in _BOARDS/<library_folder>/<Board>/.
    """
    target_path: str
    sessions_folder: str
    boards_folder: str
    library_folder: str = DEFAULT_LIBRARY_FOLDER_NAME
    inbox_folder: str = DEFAULT_INBOX_FOLDER_NAME

    @classmethod
    def from_manifest(cls, manifest):
        return cls(
            target_path=manifest["target_path"],
            sessions_folder=manifest["sessions_folder_name"],
            boards_folder=manifest["boards_folder_name"],
            library_folder=manifest.get("library_folder_name") or DEFAULT_LIBRARY_FOLDER_NAME,
            inbox_folder=manifest.get("inbox_folder_name") or DEFAULT_INBOX_FOLDER_NAME,
        )

    def board_folder(self, record) -> Optional[str]:
        """Return the board folder for a media record, or None when it is not on a board."""
        if not record.board_name:
            return None

        group_folder = sanitize_folder_name(record.project_name) if record.project_name else self.library_folder
        board_folder = self.inbox_folder if record.is_project_inbox else sanitize_folder_name(record.board_name)
        return self._with_category(os.path.join(self.target_path, self.boards_folder, group_folder, board_folder), record.category)

    def session_folder(self, record) -> str:
        """Return the date folder for a media record, keeping only the day of its creation time."""
        date_string = datetime.strptime(record.created_at[:10], "%Y-%m-%d").strftime("%Y-%m-%d")
        return self._with_category(os.path.join(self.target_path, self.sessions_folder, date_string), record.category)

    def board_name_from_folder(self, folder_path) -> str:
        """Return the board name for an archive board folder; an Inbox folder is named after its project."""
        folder_name = os.path.basename(os.path.normpath(folder_path))
        if folder_name == self.inbox_folder:
            return os.path.basename(os.path.dirname(os.path.normpath(folder_path)))
        return folder_name

    @staticmethod
    def _with_category(folder, category):
        return folder if category == "general" else os.path.join(folder, category)
