"""Deed books 5-11 share book numbers with the construction lien and lis pendens books."""

import sys
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import madison_doc_puller as mdp  # noqa: E402

UNKNOWN = "documents/historical/unknown/"


def fake_bucket(*names):
    bucket = mock.Mock()

    def blob(name):
        b = mock.Mock()
        b.name = name
        b.exists.return_value = name in names
        return b

    listing = mock.MagicMock()
    listing.__iter__.side_effect = lambda: iter([])
    listing.prefixes = {n.rsplit("/", 1)[0] + "/" for n in names}
    bucket.blob.side_effect = blob
    bucket.list_blobs.return_value = listing
    return bucket


def record(nature="", date="", image="1", book=9, page=352, code="W"):
    return mdp.DocumentMetadata(book, page, "", "", code, nature, date, image)


LIENS = "documents/historical/construction-lien/"


def found(bucket, book, page, doc_type="deed"):
    blob = mdp.find_gcs_blob(bucket, book, page, doc_type)
    return blob and blob.name


def test_lien_is_found_only_when_asked_for():
    bucket = fake_bucket(LIENS + "0009-0352.pdf")
    assert found(bucket, 9, 352) is None
    assert found(bucket, 9, 352, "construction-lien") == LIENS + "0009-0352.pdf"


def test_deed_page_is_found_but_not_as_a_lien():
    bucket = fake_bucket(UNKNOWN + "0009-0360.pdf")
    assert found(bucket, 9, 360) == UNKNOWN + "0009-0360.pdf"
    assert found(bucket, 9, 360, "construction-lien") is None


def test_deed_added_later_is_found_beside_the_lien():
    bucket = fake_bucket(LIENS + "0009-0352.pdf", UNKNOWN + "0009-0352.pdf")
    assert found(bucket, 9, 352) == UNKNOWN + "0009-0352.pdf"


@pytest.mark.parametrize("folder", sorted(mdp.NON_DEED_FOLDERS))
def test_other_series_never_answer_a_deed_request(folder):
    assert found(fake_bucket(f"documents/historical/{folder}/0009-0360.pdf"), 9, 360) is None


@pytest.mark.parametrize("lien", [
    record("CONSTRUCTION LIEN", "", "lien"),
    record("LIS PENDENS", "", "lien"),
    record("AUTHORITY TO CANCEL", "6/13/1996", "lien"),
])
def test_select_result_separates_deed_and_lien(lien):
    deed = record("DEED", "5/2/1935", "deed")
    assert mdp.select_result([lien, deed], 9, 352, "deed").image_id == "deed"
    assert mdp.select_result([deed, lien], 9, 352, "construction-lien").image_id == "lien"
    assert mdp.select_result([lien], 9, 352, "deed") is None


def test_unidentified_record_is_refused_only_for_known_liens():
    assert mdp.select_result([record()], 9, 352, "deed") is None
    assert mdp.select_result([record(page=360)], 9, 360, "deed") is not None


def test_later_books_are_unaffected():
    late = record("CONSTRUCTION LIEN", "1/6/1990", book=700)
    assert mdp.select_result([late], 700, 352, "deed") is late
    deed_1985 = record("DEED", "1/6/1985", book=205)
    assert mdp.select_result([deed_1985], 205, 352, "deed") is deed_1985


def test_unlabeled_pdf_is_refused_for_known_lien(tmp_path):
    dl = mdp.MadisonCountyDownloader(download_dir=str(tmp_path), check_gcs=False)
    dl.session = mock.Mock()
    dl.session.get.return_value = mock.Mock(content=b"%PDF-1.4", headers={"Content-Type": "application/pdf"})
    result = dl.download_by_book_page(9, 352)
    assert not result.success and "deed" in result.error
    assert dl.download_by_book_page(9, 360).success


@pytest.mark.parametrize("line", ["CL 9/352", "9/352 lien", "9-352 construction lien"])
def test_lien_labels(line):
    assert mdp.parse_reference_line(line)["doc_type"] == "construction-lien"
    assert mdp.local_filename(9, 352, "construction-lien") == "CL-0009-0352.pdf"


def test_plain_reference_is_a_deed():
    assert mdp.parse_reference_line("9-352")["doc_type"] == "deed"
