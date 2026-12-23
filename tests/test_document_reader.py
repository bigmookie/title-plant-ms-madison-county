"""OCR correction: no lost, repeated, or invented text, and failures are visible."""

import sys
import types
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from doc_reader import document_reader as dr  # noqa: E402

LONG_TEXT = "\n\n".join(f"Paragraph {i}. Lot {i}, Block B, thence North 45 degrees." for i in range(4000))


def test_chunks_rebuild_the_original():
    chunks = dr.chunk_text(LONG_TEXT, 1000)
    assert len(chunks) > 5 and "".join(chunks) == LONG_TEXT


def test_correction_neither_repeats_nor_drops_text(monkeypatch):
    monkeypatch.setattr(dr, "DEFAULT_AI_SERVICE", "claude")
    monkeypatch.setattr(dr, "correct_ocr_with_ai", lambda text: text.strip())
    assert dr.process_with_ai(LONG_TEXT) == LONG_TEXT


def fake_claude(monkeypatch, stop_reason="end_turn", error=None):
    client = mock.MagicMock()
    message = types.SimpleNamespace(
        stop_reason=stop_reason, content=[types.SimpleNamespace(type="thinking"),
                                          types.SimpleNamespace(type="text", text="fixed")])
    client.messages.stream.return_value.__enter__.return_value.get_final_message.return_value = message
    client.messages.stream.side_effect = error
    monkeypatch.setitem(sys.modules, "anthropic", mock.Mock(Anthropic=mock.Mock(return_value=client)))
    monkeypatch.setattr(dr, "DEFAULT_AI_SERVICE", "claude")
    return client


def test_claude_request(monkeypatch):
    client = fake_claude(monkeypatch)
    assert dr.correct_ocr_with_ai("text") == "fixed"
    sent = client.messages.stream.call_args.kwargs
    assert sent["model"] == dr.CLAUDE_MODEL and "temperature" not in sent


@pytest.mark.parametrize("kwargs", [{"stop_reason": "max_tokens"}, {"error": RuntimeError("down")}])
def test_incomplete_or_failed_answer_raises(monkeypatch, kwargs):
    fake_claude(monkeypatch, **kwargs)
    with pytest.raises(dr.AIServiceError):
        dr.correct_ocr_with_ai("text")


def test_failed_correction_saves_the_ocr_text_and_reports_it(monkeypatch, tmp_path, capsys):
    fake_claude(monkeypatch, stop_reason="max_tokens")
    monkeypatch.setattr(dr, "extract_text_with_document_ai", lambda _: "raw ocr")
    out = tmp_path / "out.txt"
    monkeypatch.setattr(sys, "argv", ["x", "--file", "a.pdf", "--model", "3", "--output", str(out)])
    assert dr.main() == 1
    assert out.read_text() == "raw ocr" and "WARNING" in capsys.readouterr().out


def test_placeholder_keys_count_as_missing(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "your-openai-api-key-here")
    assert dr.get_api_key("OPENAI_API_KEY") is None


def test_batch_results_are_in_page_order():
    names = [f"out/doc-{i}.json" for i in (0, 10, 2)]
    assert [dr.shard_number(n) for n in sorted(names, key=dr.shard_number)] == [0, 2, 10]
