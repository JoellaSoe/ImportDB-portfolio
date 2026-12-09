"""Lossless metadata removal for JPEG, PNG, and WebP image containers."""

from __future__ import annotations

import os
import struct
import uuid
from dataclasses import dataclass
from pathlib import Path


SUPPORTED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
JPEG_METADATA_MARKERS = set(range(0xE0, 0xF0)) | {0xFE}
PNG_VISUAL_ANCILLARY_CHUNKS = {b"tRNS", b"acTL", b"fcTL", b"fdAT"}
WEBP_METADATA_CHUNKS = {b"EXIF", b"XMP ", b"ICCP"}
WEBP_METADATA_FLAGS = 0x20 | 0x08 | 0x04


class ImageCleaningError(ValueError):
    """Raised when a supported image is malformed or cannot be cleaned safely."""


@dataclass(frozen=True)
class CleanResult:
    source: Path
    destination: Path
    original_bytes: int
    cleaned_bytes: int

    @property
    def removed_bytes(self) -> int:
        return self.original_bytes - self.cleaned_bytes


def _jpeg_segment_end(data: bytes, marker_code_index: int) -> int:
    length_index = marker_code_index + 1
    if length_index + 2 > len(data):
        raise ImageCleaningError("JPEG segment length is truncated")
    segment_length = int.from_bytes(data[length_index : length_index + 2], "big")
    if segment_length < 2:
        raise ImageCleaningError("JPEG segment has an invalid length")
    segment_end = length_index + segment_length
    if segment_end > len(data):
        raise ImageCleaningError("JPEG segment extends past the end of the file")
    return segment_end


def strip_jpeg_metadata(data: bytes) -> bytes:
    """Remove APP0-APP15 and COM segments without decoding JPEG scan data."""
    if len(data) < 4 or data[:2] != b"\xff\xd8":
        raise ImageCleaningError("File is not a valid JPEG")

    output = bytearray(data[:2])
    position = 2
    in_scan = False
    found_eoi = False

    while position < len(data):
        if in_scan:
            scan_start = position
            while position < len(data):
                if data[position] != 0xFF:
                    position += 1
                    continue

                marker_start = position
                position += 1
                while position < len(data) and data[position] == 0xFF:
                    position += 1
                if position >= len(data):
                    raise ImageCleaningError("JPEG scan ends in an incomplete marker")

                marker = data[position]
                if marker == 0x00:
                    position += 1
                    continue
                if 0xD0 <= marker <= 0xD7:
                    position += 1
                    continue

                output.extend(data[scan_start:marker_start])
                position = marker_start
                in_scan = False
                break
            else:
                raise ImageCleaningError("JPEG is missing an end-of-image marker")
            continue

        if data[position] != 0xFF:
            raise ImageCleaningError("JPEG marker prefix is missing")

        marker_start = position
        position += 1
        while position < len(data) and data[position] == 0xFF:
            position += 1
        if position >= len(data):
            raise ImageCleaningError("JPEG ends in an incomplete marker")

        marker = data[position]
        marker_code_index = position
        position += 1

        if marker == 0x00:
            raise ImageCleaningError("Unexpected stuffed byte outside JPEG scan data")

        if marker in {0x01, 0xD8} or 0xD0 <= marker <= 0xD7:
            output.extend(data[marker_start:position])
            continue

        if marker == 0xD9:
            output.extend(data[marker_start:position])
            found_eoi = True
            break

        segment_end = _jpeg_segment_end(data, marker_code_index)
        if marker not in JPEG_METADATA_MARKERS:
            output.extend(data[marker_start:segment_end])
        position = segment_end
        if marker == 0xDA:
            in_scan = True

    if not found_eoi:
        raise ImageCleaningError("JPEG is missing an end-of-image marker")
    return bytes(output)


def _iter_png_chunks(data: bytes):
    signature = b"\x89PNG\r\n\x1a\n"
    if not data.startswith(signature):
        raise ImageCleaningError("File is not a valid PNG")

    position = len(signature)
    while position < len(data):
        if position + 12 > len(data):
            raise ImageCleaningError("PNG chunk header is truncated")
        data_length = struct.unpack(">I", data[position : position + 4])[0]
        chunk_end = position + 12 + data_length
        if chunk_end > len(data):
            raise ImageCleaningError("PNG chunk extends past the end of the file")
        chunk_type = data[position + 4 : position + 8]
        yield chunk_type, data[position:chunk_end]
        position = chunk_end
        if chunk_type == b"IEND":
            if position != len(data):
                raise ImageCleaningError("PNG contains trailing data after IEND")
            return
    raise ImageCleaningError("PNG is missing an IEND chunk")


def strip_png_metadata(data: bytes) -> bytes:
    """Remove non-visual ancillary chunks while preserving compressed pixels."""
    output = bytearray(b"\x89PNG\r\n\x1a\n")
    for chunk_type, raw_chunk in _iter_png_chunks(data):
        is_critical = 65 <= chunk_type[0] <= 90
        if is_critical or chunk_type in PNG_VISUAL_ANCILLARY_CHUNKS:
            output.extend(raw_chunk)
    return bytes(output)


def _webp_chunk(chunk_type: bytes, payload: bytes) -> bytes:
    padding = b"\x00" if len(payload) % 2 else b""
    return chunk_type + struct.pack("<I", len(payload)) + payload + padding


def strip_webp_metadata(data: bytes) -> bytes:
    """Remove EXIF/XMP/ICC WebP chunks without decoding VP8 image data."""
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        raise ImageCleaningError("File is not a valid WebP image")
    declared_end = 8 + struct.unpack("<I", data[4:8])[0]
    if declared_end != len(data):
        raise ImageCleaningError("WebP RIFF size does not match the file size")

    position = 12
    chunks = []
    while position < len(data):
        if position + 8 > len(data):
            raise ImageCleaningError("WebP chunk header is truncated")
        chunk_type = data[position : position + 4]
        payload_length = struct.unpack("<I", data[position + 4 : position + 8])[0]
        payload_start = position + 8
        payload_end = payload_start + payload_length
        padded_end = payload_end + (payload_length % 2)
        if padded_end > len(data):
            raise ImageCleaningError("WebP chunk extends past the end of the file")
        payload = data[payload_start:payload_end]

        if chunk_type not in WEBP_METADATA_CHUNKS:
            if chunk_type == b"VP8X":
                if len(payload) != 10:
                    raise ImageCleaningError("WebP VP8X chunk has an invalid size")
                payload = bytes([payload[0] & ~WEBP_METADATA_FLAGS]) + payload[1:]
            chunks.append(_webp_chunk(chunk_type, payload))
        position = padded_end

    body = b"WEBP" + b"".join(chunks)
    return b"RIFF" + struct.pack("<I", len(body)) + body


def clean_image_bytes(data: bytes, extension: str) -> bytes:
    extension = extension.lower()
    if extension in {".jpg", ".jpeg"}:
        return strip_jpeg_metadata(data)
    if extension == ".png":
        return strip_png_metadata(data)
    if extension == ".webp":
        return strip_webp_metadata(data)
    raise ImageCleaningError(f"Unsupported image type: {extension or '(none)'}")


def clean_image_file(source: Path, destination: Path) -> CleanResult:
    """Clean one image and atomically write it without touching the source."""
    source = Path(source)
    destination = Path(destination)
    if source.resolve() == destination.resolve():
        raise ImageCleaningError("Source and destination must be different files")
    if source.suffix.lower() not in SUPPORTED_EXTENSIONS:
        raise ImageCleaningError(f"Unsupported image type: {source.suffix or '(none)'}")

    original = source.read_bytes()
    cleaned = clean_image_bytes(original, source.suffix)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_bytes(cleaned)
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)
    return CleanResult(source, destination, len(original), len(cleaned))


def discover_images(
    source_folder: Path,
    recursive: bool = True,
    excluded_folder: Path | None = None,
) -> list[Path]:
    source_folder = Path(source_folder).resolve()
    excluded = Path(excluded_folder).resolve() if excluded_folder else None
    if excluded and source_folder not in excluded.parents:
        excluded = None
    iterator = source_folder.rglob("*") if recursive else source_folder.iterdir()
    images = []
    for path in iterator:
        if not path.is_file() or path.suffix.lower() not in SUPPORTED_EXTENSIONS:
            continue
        resolved = path.resolve()
        if excluded and (resolved == excluded or excluded in resolved.parents):
            continue
        images.append(path)
    return sorted(images, key=lambda item: str(item).casefold())
