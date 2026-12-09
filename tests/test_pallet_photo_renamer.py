import base64
import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PIL import Image

from pallet_photo_renamer import (
    AiLabelDetection,
    OpenAiLabelRecognizer,
    PalletRenameError,
    ScanResult,
    assign_proposed_names,
    build_rename_plan,
    execute_rename,
    normalize_letter_candidate,
    normalize_reference,
    prepare_ai_image_data_url,
    reference_from_folder,
    sha256_file,
    undo_rename,
)


def test_normalization_and_folder_reference():
    assert normalize_reference(" mf-34 ") == "MF34"
    assert normalize_letter_candidate("b") == "B"
    assert normalize_letter_candidate("8") == "B"
    assert reference_from_folder(Path("MF34 04AUG DEP")) == "MF34"


def test_ai_image_copy_is_resized_jpeg_without_source_changes(tmp_path):
    source = tmp_path / "pallet.png"
    Image.new("RGBA", (3000, 1500), (20, 40, 60, 180)).save(
        source,
        pnginfo=None,
    )
    original = source.read_bytes()

    data_url = prepare_ai_image_data_url(source, max_dimension=900)

    assert data_url.startswith("data:image/jpeg;base64,")
    payload = base64.b64decode(data_url.split(",", 1)[1])
    with Image.open(io.BytesIO(payload)) as prepared:
        assert prepared.format == "JPEG"
        assert prepared.size == (900, 450)
        assert not prepared.getexif()
    assert source.read_bytes() == original


def test_ai_recognizer_returns_validated_structured_result(tmp_path):
    source = tmp_path / "IMG_1001.jpg"
    Image.new("RGB", (120, 80), "white").save(source)
    client = Mock()
    client.responses.parse.return_value = SimpleNamespace(
        output_parsed=AiLabelDetection(
            pallet_letter="d",
            reference="mf-31",
            confidence="high",
            note="Repeated labels show D and MF31.",
        )
    )

    result = OpenAiLabelRecognizer("", client=client).recognize(source, "MF31")

    assert result.letter == "D"
    assert result.reference == "MF31"
    assert result.confidence == "High"
    assert result.note == "Repeated labels show D and MF31."
    call = client.responses.parse.call_args.kwargs
    assert call["model"] == "gpt-5.6-luna"
    assert call["reasoning"] == {"effort": "none"}
    image_input = call["input"][1]["content"][1]
    assert image_input["type"] == "input_image"
    assert image_input["detail"] == "high"


def test_ai_recognizer_uses_fallback_only_as_needs_review(tmp_path):
    source = tmp_path / "IMG_1002.jpg"
    Image.new("RGB", (120, 80), "white").save(source)
    client = Mock()
    client.responses.parse.return_value = SimpleNamespace(
        output_parsed=AiLabelDetection(
            pallet_letter="D",
            reference="",
            confidence="high",
            note="Letter is clear; reference is obscured.",
        )
    )

    result = OpenAiLabelRecognizer("", client=client).recognize(source, "MF31")

    assert result.letter == "D"
    assert result.reference == "MF31"
    assert result.confidence == "Needs review"
    assert "Reference came from folder fallback" in result.note


def test_duplicate_names_are_numbered_deterministically(tmp_path):
    second = tmp_path / "IMG_2.JPG"
    first = tmp_path / "IMG_1.JPG"
    results = [
        ScanResult(second, "B", "MF34"),
        ScanResult(first, "B", "MF34"),
    ]
    assign_proposed_names(results)
    assert first.name == "IMG_1.JPG"
    assert results[1].proposed_name == "B_MF34_1.jpg"
    assert results[0].proposed_name == "B_MF34_2.jpg"


def test_rename_and_undo_preserve_every_byte(tmp_path):
    first = tmp_path / "IMG_1001.jpg"
    second = tmp_path / "IMG_1002.jpg"
    first_bytes = b"\xff\xd8arbitrary jpeg bytes\xff\xd9"
    second_bytes = b"\xff\xd8different bytes\x00\x01\xff\xd9"
    first.write_bytes(first_bytes)
    second.write_bytes(second_bytes)
    results = [
        ScanResult(first, "B", "MF34"),
        ScanResult(second, "B", "MF34"),
    ]
    plan = build_rename_plan(results)
    manifest = tmp_path / "manifest.json"

    execute_rename(plan, manifest)

    renamed_first = tmp_path / "B_MF34_1.jpg"
    renamed_second = tmp_path / "B_MF34_2.jpg"
    assert renamed_first.read_bytes() == first_bytes
    assert renamed_second.read_bytes() == second_bytes
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    assert payload["images"][0]["sha256"] == sha256_file(renamed_first)

    assert undo_rename(manifest) == 2
    assert first.read_bytes() == first_bytes
    assert second.read_bytes() == second_bytes
    assert not renamed_first.exists()
    assert not renamed_second.exists()


def test_existing_unrelated_target_is_rejected(tmp_path):
    source = tmp_path / "IMG.jpg"
    source.write_bytes(b"source")
    (tmp_path / "A_MF34_1.jpg").write_bytes(b"occupied")
    with pytest.raises(PalletRenameError, match="Target already exists"):
        build_rename_plan([ScanResult(source, "A", "MF34")])


def test_undo_refuses_modified_content(tmp_path):
    source = tmp_path / "IMG.jpg"
    source.write_bytes(b"original")
    manifest = tmp_path / "manifest.json"
    execute_rename(build_rename_plan([ScanResult(source, "A", "MF34")]), manifest)
    renamed = tmp_path / "A_MF34_1.jpg"
    renamed.write_bytes(b"changed")
    with pytest.raises(PalletRenameError, match="no longer matches"):
        undo_rename(manifest)
