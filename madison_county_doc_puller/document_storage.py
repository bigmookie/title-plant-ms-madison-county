"""Where a downloaded document is filed in GCS, shared by both staged downloaders."""

import sys
from pathlib import Path
from typing import Dict, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from madison_county_doc_puller.gcs_manager import DifferentInstrumentError  # noqa: E402
from madison_doc_puller import (  # noqa: E402
    DEED,
    NON_DEED_FOLDERS,
    build_gcs_path,
    normalize_doc_type,
)


def record_series(doc: Dict) -> str:
    """
    Book series an index record belongs to, from its Book/Volume field.

    Deed books, deed of trust books, lien books, etc. each have their own
    numbering, so book/page alone does not identify a document.
    """
    series = normalize_doc_type(doc.get("book_volume") or DEED)
    return {"construction-liens": "construction-lien"}.get(series, series)


def filed_page(doc: Dict, actual_book: Optional[int], actual_page: Optional[int]) -> int:
    """
    Page to file a document under.

    The index pads many page numbers (349/83 appears as 349/830), so the page the
    county site returned wins. If even the book differs, the site's record is the
    one in doubt and the index page is kept.
    """
    if actual_page and actual_book == doc["book"]:
        return actual_page
    return doc["page"]


def storage_path(doc: Dict, actual_book: Optional[int] = None, actual_page: Optional[int] = None) -> str:
    """GCS path for an index record, e.g. documents/mid-early/deed/0349-0083.pdf."""
    folder = record_series(doc)
    if folder == DEED:
        folder = normalize_doc_type(doc.get("document_type"))
        if folder in NON_DEED_FOLDERS:
            # A lien or deed of trust recorded in a deed book is still a deed book page
            folder = DEED
    return build_gcs_path(doc["book"], filed_page(doc, actual_book, actual_page), folder)


def storage_metadata(doc: Dict, path: str, original_size: int, optimized_size: int) -> Dict[str, str]:
    """Metadata stored on the GCS object."""
    return {
        "book": str(doc["book"]),
        "page": str(int(path[-8:-4])),
        "index_page": str(doc["page"]),
        "instrument_number": str(doc.get("instrument_number") or 0),
        "document_type": path.split("/")[2],
        "instrument_type": doc.get("instrument_type_parsed") or "",
        "original_size": str(original_size),
        "optimized_size": str(optimized_size),
    }


def store_document(gcs_manager, local_file: Path, doc: Dict, actual_book: Optional[int],
                   actual_page: Optional[int], original_size: int, optimized_size: int) -> str:
    """
    Upload a document and return its GCS URL.

    The clerk sometimes stamped two instruments with one page (two deeds are
    stamped 543/871; the index calls the second one 8711). The second is filed
    under its index page instead of overwriting the first.
    """
    path = storage_path(doc, actual_book, actual_page)
    try:
        url, _ = gcs_manager.upload_file(
            local_path=local_file, gcs_path=path,
            metadata=storage_metadata(doc, path, original_size, optimized_size))
    except DifferentInstrumentError:
        index_path = storage_path(doc)
        if index_path == path:
            raise
        url, _ = gcs_manager.upload_file(
            local_path=local_file, gcs_path=index_path,
            metadata=storage_metadata(doc, index_path, original_size, optimized_size))
    return url
