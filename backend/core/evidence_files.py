"""File boundaries used by commercial document evidence."""
import unicodedata
from pathlib import PurePath


MAX_EVIDENCE_BYTES = 5 * 1024 * 1024
MAX_EVIDENCE_FILES = 10
SIGNATURES = {
    ".pdf": (b"%PDF-", b"%%EOF"),
    ".png": (b"\x89PNG\r\n\x1a\n", b"\x00\x00\x00\x00IEND\xaeB`\x82"),
    ".jpg": (b"\xff\xd8\xff", b"\xff\xd9"),
    ".jpeg": (b"\xff\xd8\xff", b"\xff\xd9"),
}


class EvidenceFileInvalid(ValueError):
    pass


def read_evidence_upload(upload):
    filename = unicodedata.normalize("NFC", upload.name)
    extension = PurePath(filename).suffix.lower()
    if (not 1 <= len(filename) <= 180 or "/" in filename or "\\" in filename or
            any(unicodedata.category(char) in {"Cc", "Cf", "Cs"} for char in filename)):
        raise EvidenceFileInvalid("Use a valid file name of up to 180 characters.")
    if extension not in SIGNATURES:
        raise EvidenceFileInvalid("Choose a PDF, PNG or JPEG file.")
    if not 1 <= upload.size <= MAX_EVIDENCE_BYTES:
        raise EvidenceFileInvalid("Evidence files must be between 1 byte and 5 MiB.")
    content = upload.read(MAX_EVIDENCE_BYTES + 1)
    start, end = SIGNATURES[extension]
    tail = content.rstrip() if extension == ".pdf" else content
    if len(content) != upload.size or len(content) <= len(start) + len(end) or not (
        content.startswith(start) and tail.endswith(end)
    ):
        raise EvidenceFileInvalid("The file does not match its PDF, PNG or JPEG extension.")
    return filename, content
