"""Staged downloaders: filing, record selection, dry runs, worker sharing, statistics."""

import sys
import threading
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from madison_county_doc_puller import parallel_staged_downloader as psd  # noqa: E402
from madison_county_doc_puller import staged_downloader as sd  # noqa: E402
from madison_county_doc_puller.document_storage import storage_metadata, storage_path, store_document  # noqa: E402
from madison_county_doc_puller.gcs_manager import GCSManager  # noqa: E402
from madison_county_doc_puller.pdf_optimizer import PDFOptimizer  # noqa: E402
from madison_county_doc_puller.simple_doc_downloader import MadisonCountyDownloader  # noqa: E402


def doc(book=349, page=830, volume="DEED", doc_type="DEED", **extra):
    return {"id": 1, "book": book, "page": page, "book_volume": volume, "document_type": doc_type,
            "instrument_number": 157708, "instrument_type_parsed": "DEED", **extra}


# --- Filing ---

def test_filed_under_the_page_the_county_returned():
    path = storage_path(doc(), 349, 83)
    assert path == "documents/mid-early/deed/0349-0083.pdf"
    metadata = storage_metadata(doc(), path, 10, 5)
    assert (metadata["page"], metadata["index_page"], metadata["document_type"]) == ("83", "830", "deed")


def test_index_page_kept_when_the_county_book_differs():
    assert storage_path(doc(238, 389), 38, 389) == "documents/mid-early/deed/0238-0389.pdf"


@pytest.mark.parametrize("volume, doc_type, folder", [
    ("CONSTRUCTION LIENS", "RELEASE", "construction-lien"),
    ("LIS PENDENS", "UNKNOWN", "lis-pendens"),
    ("DEED OF TRUST", "RELEASE", "deed-of-trust"),
    ("DEED", "CONSTRUCTION_LIEN", "deed"),
    ("DEED", "EASEMENT", "easement"),
    (None, None, "unknown"),
])
def test_each_series_gets_its_own_folder(volume, doc_type, folder):
    assert storage_path(doc(9, 352, volume, doc_type)) == f"documents/historical/{folder}/0009-0352.pdf"


def test_second_deed_stamped_with_the_same_page_does_not_overwrite_the_first(tmp_path):
    pdf = tmp_path / "a.pdf"
    pdf.write_bytes(b"%PDF new")
    first = mock.Mock(metadata={"instrument_number": "421422", "checksum": "x"})
    uploads = {}

    def blob(name):
        if name.endswith("0543-0871.pdf"):
            return first
        uploads[name] = mock.Mock(size=8)
        uploads[name].exists.return_value = False
        return uploads[name]

    manager = GCSManager.__new__(GCSManager)
    manager.bucket_name, manager.bucket = "b", mock.Mock(blob=blob)
    record = doc(543, 8711, instrument_number=421418)
    url = store_document(manager, pdf, record, 543, 871, 8, 8)
    assert url == "gs://b/documents/mid-early/deed/0543-8711.pdf"
    first.upload_from_file.assert_not_called()


# --- Book/page lookup ---

def result_page(*records):
    return "".join(
        f"<h2>Grantor: A Grantee: B</h2><p>Nature: <em>{nature}</em></p><table><tr><td>Type: W</td>"
        f"<td>Book: {book}</td><td>Page: {page}</td><td>Date Recorded: {date}</td></tr></table>"
        f"<a href='pdf-records.php?image={image}'>Download Image</a>"
        for nature, book, page, date, image in records)


def downloader(tmp_path, html, pdf=b"%PDF-1.4"):
    d = MadisonCountyDownloader(download_dir=str(tmp_path))
    d.session = mock.Mock()
    d.session.get.side_effect = lambda url, **kw: (
        mock.Mock(content=pdf, headers={}) if "image=" in url
        else mock.Mock(content=html.encode(), text=html, headers={"Content-Type": "text/html"}))
    return d


LIEN = ("CONSTRUCTION LIEN", 9, 352, "6/13/1996", 1)
DEED = ("DEED", 9, 352, "5/2/1935", 2)


def test_deed_is_chosen_even_when_the_lien_is_listed_first(tmp_path):
    d = downloader(tmp_path, result_page(LIEN, DEED))
    result = d.download_by_book_page(9, 352)
    assert result.success and result.metadata.image_id == "2"


@pytest.mark.parametrize("records", [[LIEN], [("DEED", 9, 351, "5/2/1935", 3)], []])
def test_wrong_record_is_a_failure(tmp_path, records):
    result = downloader(tmp_path, result_page(*records)).download_by_book_page(9, 352)
    assert not result.success and result.local_path is None


def test_response_that_is_not_a_pdf_is_a_failure(tmp_path):
    result = downloader(tmp_path, result_page(DEED), pdf=b"<html>").download_by_book_page(9, 352)
    assert not result.success
    result = downloader(tmp_path, result_page(DEED), pdf=b"<html>").download_by_instrument(5)
    assert not result.success and result.local_path is None


# --- Dry runs, workers, statistics ---

def test_statistics_summary_does_not_deadlock():
    stats = psd.ThreadSafeStatistics()
    stats.record_success("mid")
    thread = threading.Thread(target=stats.print_summary, daemon=True)
    thread.start()
    thread.join(5)
    assert not thread.is_alive()


def fake_queue(batches):
    queue = mock.Mock()
    queue.get_queue_statistics.return_value = {"ready": sum(map(len, batches))}
    queue.fetch_next_batch.side_effect = [*batches, []]
    return queue


@pytest.mark.parametrize("module, manager, args", [
    (sd, "StagedDownloadManager", ()), (psd, "ParallelDownloadManager", (3,))])
def test_dry_run_never_writes(monkeypatch, tmp_path, module, manager, args):
    queue = fake_queue([[doc(), doc()]])
    monkeypatch.setattr(module, "DownloadQueueManager", mock.Mock(return_value=queue))
    monkeypatch.setattr(module, "CHECKPOINT_DIR", tmp_path)
    monkeypatch.setattr(module, "MadisonCountyDownloader", mock.Mock())
    run = getattr(module, manager)(mock.Mock(), "stage-0-test", *args, dry_run=True)
    run.run()
    assert {c[0] for c in queue.method_calls} == {"get_queue_statistics", "fetch_next_batch"}
    assert run.stats.total_skipped == 2 and run.stats.total_completed == 0


def test_no_two_threads_share_a_worker(monkeypatch):
    busy, seen, clashes, lock = set(), set(), [], threading.Lock()

    class Worker:
        def __init__(self, worker_id, **_):
            self.id = worker_id

        def process_document(self, _):
            with lock:
                clashes.extend([self.id] if self.id in busy else [])
                busy.add(self.id)
                seen.add(self.id)
            threading.Event().wait(0.01)
            with lock:
                busy.discard(self.id)
            return False, "x", {"portal": "mid"}

        def return_connection(self):
            pass

    monkeypatch.setattr(psd, "DownloadQueueManager", mock.Mock(return_value=fake_queue([[doc()] * 30])))
    monkeypatch.setattr(psd, "DownloadWorker", Worker)
    manager = psd.ParallelDownloadManager(mock.Mock(), "stage-0-test", 4, dry_run=True)
    manager.run()
    assert not clashes and len(seen) == 4 and manager.stats.total_failed == 30


# --- Storage and optimizer ---

def test_missing_bucket_is_not_created(monkeypatch):
    from madison_county_doc_puller import gcs_manager
    client = mock.Mock()
    client.get_bucket.side_effect = gcs_manager.NotFound("x")
    monkeypatch.setattr(gcs_manager.storage, "Client", lambda: client)
    with pytest.raises(ValueError, match="typo-bucket"):
        GCSManager("typo-bucket")
    client.create_bucket.assert_not_called()


@pytest.mark.parametrize("new_size, kept", [(150, b"o" * 100), (40, b"n" * 40)])
def test_optimizer_keeps_the_smaller_file(monkeypatch, tmp_path, new_size, kept):
    monkeypatch.setattr(PDFOptimizer, "_verify_ghostscript", lambda self: None)

    def optimize(self, source, target):
        target.write_bytes(b"n" * new_size)
        return target, 100, new_size

    monkeypatch.setattr(PDFOptimizer, "optimize", optimize)
    pdf = tmp_path / "a.pdf"
    pdf.write_bytes(b"o" * 100)
    assert PDFOptimizer().optimize_in_place(pdf) == (100, len(kept))
    assert pdf.read_bytes() == kept and list(tmp_path.iterdir()) == [pdf]
