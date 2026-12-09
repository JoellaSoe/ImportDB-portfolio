import struct
import sys
import tempfile
import unittest
import zlib
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "current_app"
sys.path.insert(0, str(APP_DIR))

from image_metadata_cleaner import (
    ImageCleaningError,
    clean_image_bytes,
    clean_image_file,
    discover_images,
    strip_jpeg_metadata,
    strip_png_metadata,
    strip_webp_metadata,
)
from image_metadata_cleaner_app import (
    AppSettings,
    load_settings,
    save_settings,
    suggested_output_folder,
)


def jpeg_segment(marker: int, payload: bytes) -> bytes:
    return b"\xff" + bytes([marker]) + struct.pack(">H", len(payload) + 2) + payload


def png_chunk(chunk_type: bytes, payload: bytes) -> bytes:
    checksum = zlib.crc32(chunk_type + payload) & 0xFFFFFFFF
    return struct.pack(">I", len(payload)) + chunk_type + payload + struct.pack(">I", checksum)


def webp_chunk(chunk_type: bytes, payload: bytes) -> bytes:
    return (
        chunk_type
        + struct.pack("<I", len(payload))
        + payload
        + (b"\x00" if len(payload) % 2 else b"")
    )


def webp_file(*chunks: bytes) -> bytes:
    body = b"WEBP" + b"".join(chunks)
    return b"RIFF" + struct.pack("<I", len(body)) + body


class ImageMetadataCleanerTests(unittest.TestCase):
    def test_jpeg_metadata_is_removed_without_changing_scan_data(self):
        scan_data = b"\x11\x22\xff\x00\x33\xff\xd0\x44"
        source = (
            b"\xff\xd8"
            + jpeg_segment(0xE0, b"JFIF\x00")
            + jpeg_segment(0xE1, b"Exif\x00\x00GPS")
            + jpeg_segment(0xFE, b"camera comment")
            + jpeg_segment(0xDB, b"\x00\x01\x02")
            + jpeg_segment(0xDA, b"\x01\x01\x00\x00\x3f\x00")
            + scan_data
            + b"\xff\xd9"
        )

        cleaned = strip_jpeg_metadata(source)

        self.assertTrue(cleaned.startswith(b"\xff\xd8"))
        self.assertTrue(cleaned.endswith(b"\xff\xd9"))
        self.assertIn(jpeg_segment(0xDB, b"\x00\x01\x02"), cleaned)
        self.assertIn(scan_data, cleaned)
        self.assertNotIn(b"Exif", cleaned)
        self.assertNotIn(b"camera comment", cleaned)
        self.assertNotIn(b"JFIF", cleaned)

    def test_jpeg_metadata_between_progressive_scans_is_removed(self):
        source = (
            b"\xff\xd8"
            + jpeg_segment(0xDA, b"\x01\x01\x00\x00\x00\x00")
            + b"\x10\x20"
            + jpeg_segment(0xE1, b"Exif\x00\x00later")
            + jpeg_segment(0xDA, b"\x01\x01\x00\x01\x3f\x00")
            + b"\x30\x40"
            + b"\xff\xd9"
        )

        cleaned = strip_jpeg_metadata(source)

        self.assertNotIn(b"Exif", cleaned)
        self.assertIn(b"\x10\x20", cleaned)
        self.assertIn(b"\x30\x40", cleaned)

    def test_png_text_exif_and_profile_chunks_are_removed(self):
        signature = b"\x89PNG\r\n\x1a\n"
        source = (
            signature
            + png_chunk(b"IHDR", b"\x00" * 13)
            + png_chunk(b"iCCP", b"profile")
            + png_chunk(b"eXIf", b"location")
            + png_chunk(b"tEXt", b"Author\x00Camera owner")
            + png_chunk(b"tRNS", b"\xff")
            + png_chunk(b"IDAT", b"compressed pixels")
            + png_chunk(b"IEND", b"")
        )

        cleaned = strip_png_metadata(source)

        self.assertNotIn(b"profile", cleaned)
        self.assertNotIn(b"location", cleaned)
        self.assertNotIn(b"Camera owner", cleaned)
        self.assertIn(png_chunk(b"tRNS", b"\xff"), cleaned)
        self.assertIn(png_chunk(b"IDAT", b"compressed pixels"), cleaned)

    def test_webp_metadata_chunks_and_feature_flags_are_removed(self):
        vp8x = bytes([0x20 | 0x10 | 0x08 | 0x04]) + b"\x00" * 9
        pixels = b"unchanged vp8 payload"
        source = webp_file(
            webp_chunk(b"VP8X", vp8x),
            webp_chunk(b"ICCP", b"profile"),
            webp_chunk(b"EXIF", b"location"),
            webp_chunk(b"XMP ", b"author"),
            webp_chunk(b"VP8 ", pixels),
        )

        cleaned = strip_webp_metadata(source)

        self.assertNotIn(b"ICCP", cleaned)
        self.assertNotIn(b"EXIF", cleaned)
        self.assertNotIn(b"XMP ", cleaned)
        self.assertIn(pixels, cleaned)
        vp8x_offset = cleaned.index(b"VP8X") + 8
        self.assertEqual(cleaned[vp8x_offset], 0x10)
        self.assertEqual(struct.unpack("<I", cleaned[4:8])[0], len(cleaned) - 8)

    def test_clean_file_preserves_original_and_writes_atomic_copy(self):
        source_bytes = (
            b"\xff\xd8"
            + jpeg_segment(0xE1, b"Exif\x00\x00secret")
            + jpeg_segment(0xDA, b"\x01\x01\x00\x00\x3f\x00")
            + b"\x01\x02"
            + b"\xff\xd9"
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "input.jpg"
            destination = root / "clean" / "input.jpg"
            source.write_bytes(source_bytes)

            result = clean_image_file(source, destination)

            self.assertEqual(source.read_bytes(), source_bytes)
            self.assertNotIn(b"secret", destination.read_bytes())
            self.assertGreater(result.removed_bytes, 0)
            self.assertFalse(list(destination.parent.glob(".*.tmp")))

    def test_discovery_is_recursive_and_excludes_output_folder(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)
            output = source / "cleaned"
            (source / "nested").mkdir()
            output.mkdir()
            (source / "one.jpg").write_bytes(b"")
            (source / "nested" / "two.PNG").write_bytes(b"")
            (source / "notes.txt").write_text("not an image", encoding="utf-8")
            (output / "old.webp").write_bytes(b"")

            found = discover_images(source, recursive=True, excluded_folder=output)

            self.assertEqual(
                [path.relative_to(source).as_posix() for path in found],
                ["nested/two.PNG", "one.jpg"],
            )

    def test_discovery_does_not_exclude_source_when_output_is_an_ancestor(self):
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory)
            source = parent / "photos"
            source.mkdir()
            image = source / "one.jpg"
            image.write_bytes(b"")

            found = discover_images(source, recursive=True, excluded_folder=parent)

            self.assertEqual(found, [image])

    def test_unsupported_type_is_rejected(self):
        with self.assertRaises(ImageCleaningError):
            clean_image_bytes(b"GIF89a", ".gif")

    def test_settings_round_trip_and_safe_output_suggestion(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            settings_path = root / "settings.json"
            expected = AppSettings(
                source_folder=str(root / "photos"),
                output_folder=str(root / "clean"),
                recursive=False,
                replace_existing=True,
            )

            save_settings(expected, settings_path)

            self.assertEqual(load_settings(settings_path), expected)
            self.assertEqual(
                suggested_output_folder(root / "photos"),
                root / "photos_metadata_cleaned",
            )


if __name__ == "__main__":
    unittest.main()
