"""Inventory CSV updates made by the manual uploader."""

import csv
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
pytest.importorskip("tkinter")

from manually_upload_docs_to_gcs import add_to_csv  # noqa: E402


def test_deed_and_lien_at_the_same_page_both_stay(tmp_path):
    path = tmp_path / "a.csv"
    path.write_text("Book,Page,Document Type,GCS Path,Size (bytes)\nCCC,165,deed,x/CCC-0165.pdf,1\n"
                    "9,352,construction-lien,x/lien/0009-0352.pdf,1\n")
    add_to_csv(str(path), 9, 352, "deed", "x/deed/0009-0352.pdf", 5)
    add_to_csv(str(path), 9, 352, "deed", "x/deed/0009-0352.pdf", 6)
    rows = list(csv.reader(path.open()))[1:]
    assert [(r[0], r[2], r[4]) for r in rows] == [("9", "construction-lien", "1"), ("9", "deed", "6"),
                                                   ("CCC", "deed", "1")]
