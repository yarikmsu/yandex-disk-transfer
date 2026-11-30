"""Where things go on this Mac."""

from pathlib import Path

ICLOUD_DRIVE = Path.home() / "Library/Mobile Documents/com~apple~CloudDocs"
DRIVE_FOLDER = "Yandex Disk"
SYNC_EXCLUDED = "excluded from iCloud sync"


def drive_exclusion(path: str) -> str | None:
    """Why iCloud Drive will keep this relative path on the Mac only."""
    parts = path.casefold().split("/")
    if any(part.endswith(".nosync") for part in parts):
        return f"{SYNC_EXCLUDED}: a name ends in .nosync"
    if parts[-1] == "thumbs.db":
        return f"{SYNC_EXCLUDED}: the file is named Thumbs.db"
    return None
