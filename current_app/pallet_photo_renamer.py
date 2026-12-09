"""AI pallet-label recognition and byte-preserving image renaming."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from openai import OpenAI, OpenAIError
from PIL import Image, ImageOps
from pydantic import BaseModel, Field


SUPPORTED_EXTENSIONS = {
    ".jpg",
    ".jpeg",
    ".png",
    ".webp",
    ".tif",
    ".tiff",
}
FOLDER_REFERENCE_RE = re.compile(r"(?<![A-Z0-9])([A-Z]{2,5}\s*[-_]?\s*\d{1,5})(?![A-Z0-9])", re.IGNORECASE)
VALID_LETTER_RE = re.compile(r"^[A-Z]$")
VALID_REFERENCE_RE = re.compile(r"^[A-Z0-9]+$")
RENAMED_FILE_RE = re.compile(
    r"^([A-Z])_([A-Z0-9]+)_(\d+)$",
    re.IGNORECASE,
)
LETTER_ALIASES = {
    "0": "O",
    "1": "I",
    "13": "B",
    "8": "B",
    "5": "S",
    "6": "G",
}
DEFAULT_AI_MODEL = "gpt-5.6-luna"
AI_IMAGE_MAX_DIMENSION = 2048
AI_IMAGE_JPEG_QUALITY = 88


class PalletRenameError(ValueError):
    """Raised when a scan or rename cannot be completed safely."""


class PalletAiError(PalletRenameError):
    """Raised when AI recognition cannot continue."""


class AiLabelDetection(BaseModel):
    pallet_letter: str = Field(
        description="One uppercase pallet letter A-Z, or an empty string when unclear."
    )
    reference: str = Field(
        description="The uppercase shipment reference, or an empty string when unclear."
    )
    confidence: Literal["high", "medium", "low"]
    note: str = Field(
        description="A short factual description of what was visible or unclear."
    )


@dataclass
class ScanResult:
    source: Path
    letter: str = ""
    reference: str = ""
    confidence: str = "Needs review"
    note: str = ""
    proposed_name: str = ""


@dataclass(frozen=True)
class RenameItem:
    source: Path
    destination: Path
    letter: str
    reference: str


def discover_images(folder: Path) -> list[Path]:
    folder = Path(folder).resolve()
    if not folder.is_dir():
        raise PalletRenameError(f"Image folder does not exist: {folder}")
    return sorted(
        (
            path
            for path in folder.iterdir()
            if path.is_file() and path.suffix.lower() in SUPPORTED_EXTENSIONS
        ),
        key=lambda path: path.name.casefold(),
    )


def normalize_reference(value: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(value or "").upper())


def reference_from_folder(folder: Path) -> str:
    matches = FOLDER_REFERENCE_RE.findall(Path(folder).name)
    return normalize_reference(matches[0]) if matches else ""


def normalize_letter_candidate(value: str) -> str:
    token = re.sub(r"[^A-Z0-9|]", "", str(value or "").upper())
    if token in LETTER_ALIASES:
        return LETTER_ALIASES[token]
    return token if VALID_LETTER_RE.fullmatch(token) else ""


def prepare_ai_image_data_url(
    image_path: Path,
    max_dimension: int = AI_IMAGE_MAX_DIMENSION,
    quality: int = AI_IMAGE_JPEG_QUALITY,
) -> str:
    """Create a compact, metadata-free JPEG data URL for vision analysis."""
    with Image.open(image_path) as raw:
        image = ImageOps.exif_transpose(raw)
        if image.mode not in {"RGB", "L"}:
            background = Image.new("RGB", image.size, "white")
            if "A" in image.getbands():
                background.paste(image, mask=image.getchannel("A"))
            else:
                background.paste(image)
            image = background
        else:
            image = image.convert("RGB")
        image.thumbnail((max_dimension, max_dimension), Image.Resampling.LANCZOS)
        output = io.BytesIO()
        image.save(output, format="JPEG", quality=quality, optimize=True)
    encoded = base64.b64encode(output.getvalue()).decode("ascii")
    return f"data:image/jpeg;base64,{encoded}"


class OpenAiLabelRecognizer:
    def __init__(
        self,
        api_key: str,
        model: str | None = None,
        client=None,
    ):
        api_key = str(api_key or "").strip()
        if not api_key and client is None:
            raise PalletAiError("Enter an OpenAI API key before scanning")
        self.model = str(
            model or os.getenv("PALLET_PHOTO_AI_MODEL") or DEFAULT_AI_MODEL
        ).strip()
        self.client = client or OpenAI(
            api_key=api_key,
            timeout=60.0,
            max_retries=2,
        )

    def recognize(self, image_path: Path, fallback_reference: str = "") -> ScanResult:
        image_path = Path(image_path).resolve()
        existing_match = RENAMED_FILE_RE.fullmatch(image_path.stem)
        if existing_match:
            return ScanResult(
                source=image_path,
                letter=existing_match.group(1).upper(),
                reference=existing_match.group(2).upper(),
                confidence="High",
                note="Read from existing filename",
            )

        fallback = normalize_reference(fallback_reference)
        prompt = """
Inspect this warehouse pallet photo and read the repeated routing labels.

The relevant white label normally contains:
- one large standalone capital pallet letter from A through Z; and
- a shipment reference such as MF31.

Read the label itself, not a nearby rack sign, product name, handwritten mark,
box print, or filename. Check repeated labels on the pallet for agreement. Do
not guess: return an empty value and low confidence when the label is not
legible or labels disagree. Return only the requested structured fields.
""".strip()
        if fallback:
            prompt += (
                f"\n\nThe folder suggests reference {fallback}. Use it only when the "
                "visible label supports it or the reference is obscured while the pallet "
                "letter is clear."
            )

        try:
            response = self.client.responses.parse(
                model=self.model,
                reasoning={"effort": "none"},
                input=[
                    {
                        "role": "system",
                        "content": [
                            {
                                "type": "input_text",
                                "text": (
                                    "You accurately transcribe short warehouse labels from "
                                    "photos. Never infer a letter from visual resemblance alone."
                                ),
                            }
                        ],
                    },
                    {
                        "role": "user",
                        "content": [
                            {"type": "input_text", "text": prompt},
                            {
                                "type": "input_image",
                                "image_url": prepare_ai_image_data_url(image_path),
                                "detail": "high",
                            },
                        ],
                    },
                ],
                text_format=AiLabelDetection,
            )
        except OpenAIError as exc:
            raise PalletAiError(f"OpenAI vision request failed: {exc}") from exc

        parsed = response.output_parsed
        if parsed is None:
            raise PalletAiError("OpenAI returned no structured pallet-label result")

        raw_letter = str(parsed.pallet_letter or "").strip().upper()
        letter = raw_letter if VALID_LETTER_RE.fullmatch(raw_letter) else ""
        reference = normalize_reference(parsed.reference)
        used_fallback = False
        if not reference and fallback:
            reference = fallback
            used_fallback = True

        confidence_map = {
            "high": "High",
            "medium": "Review",
            "low": "Needs review",
        }
        confidence = confidence_map.get(parsed.confidence, "Needs review")
        if not letter or not reference or used_fallback:
            confidence = "Needs review"

        notes = [str(parsed.note or "").strip()]
        if not letter:
            notes.append("AI did not identify one clear pallet letter")
        if used_fallback:
            notes.append("Reference came from folder fallback")
        elif not reference:
            notes.append("AI did not identify a reference")

        return ScanResult(
            source=image_path,
            letter=letter,
            reference=reference,
            confidence=confidence,
            note="; ".join(note for note in notes if note),
        )


def assign_proposed_names(results: list[ScanResult]) -> None:
    counters: Counter[tuple[str, str]] = Counter()
    for result in sorted(results, key=lambda item: item.source.name.casefold()):
        letter = normalize_letter_candidate(result.letter)
        reference = normalize_reference(result.reference)
        if not letter or not reference:
            result.proposed_name = ""
            continue
        counters[(letter, reference)] += 1
        result.letter = letter
        result.reference = reference
        result.proposed_name = (
            f"{letter}_{reference}_{counters[(letter, reference)]}"
            f"{result.source.suffix.lower()}"
        )


def build_rename_plan(results: list[ScanResult]) -> list[RenameItem]:
    assign_proposed_names(results)
    if not results:
        raise PalletRenameError("There are no scanned images to rename")

    plan = []
    target_keys = set()
    source_keys = {str(result.source.resolve()).casefold() for result in results}
    for result in results:
        if not result.proposed_name:
            raise PalletRenameError(
                f"Complete the letter and reference for {result.source.name}"
            )
        source = result.source.resolve()
        destination = source.with_name(result.proposed_name).resolve()
        if source == destination:
            continue
        if source.parent != destination.parent:
            raise PalletRenameError("A proposed name escapes the selected folder")
        target_key = str(destination).casefold()
        if target_key in target_keys:
            raise PalletRenameError(f"Duplicate target name: {destination.name}")
        target_keys.add(target_key)
        if destination.exists() and target_key not in source_keys:
            raise PalletRenameError(f"Target already exists: {destination.name}")
        plan.append(
            RenameItem(
                source=source,
                destination=destination,
                letter=result.letter,
                reference=result.reference,
            )
        )
    if not plan:
        raise PalletRenameError("All images already have their proposed filenames")
    return plan


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest().upper()


def _temporary_destination(item: RenameItem) -> Path:
    return item.source.with_name(
        f".pallet-rename-{uuid.uuid4().hex}{item.source.suffix}"
    )


def execute_rename(
    plan: list[RenameItem],
    manifest_path: Path,
) -> Path:
    if not plan:
        raise PalletRenameError("Rename plan is empty")
    folder = plan[0].source.parent.resolve()
    if any(
        item.source.parent.resolve() != folder
        or item.destination.parent.resolve() != folder
        for item in plan
    ):
        raise PalletRenameError("All images must remain in one selected folder")

    records = []
    plan_source_keys = {str(item.source.resolve()).casefold() for item in plan}
    for item in plan:
        if not item.source.is_file():
            raise PalletRenameError(f"Source is missing: {item.source.name}")
        if (
            item.destination.exists()
            and str(item.destination.resolve()).casefold() not in plan_source_keys
        ):
            raise PalletRenameError(f"Target already exists: {item.destination.name}")
        records.append(
            {
                "source": item.source.name,
                "target": item.destination.name,
                "length": item.source.stat().st_size,
                "sha256": sha256_file(item.source),
            }
        )

    staged: list[tuple[RenameItem, Path]] = []
    completed: list[tuple[RenameItem, Path]] = []
    try:
        for item in plan:
            temporary = _temporary_destination(item)
            os.replace(item.source, temporary)
            staged.append((item, temporary))
        for item, temporary in staged:
            os.replace(temporary, item.destination)
            completed.append((item, temporary))
    except Exception:
        for item, temporary in reversed(staged):
            current = item.destination if item.destination.exists() else temporary
            if current.exists() and not item.source.exists():
                os.replace(current, item.source)
        raise

    try:
        for item, record in zip(plan, records, strict=True):
            if item.destination.stat().st_size != record["length"]:
                raise PalletRenameError(
                    f"Byte length changed for {item.destination.name}"
                )
            if sha256_file(item.destination) != record["sha256"]:
                raise PalletRenameError(f"Hash changed for {item.destination.name}")
    except Exception:
        for item in reversed(plan):
            if item.destination.exists() and not item.source.exists():
                os.replace(item.destination, item.source)
        raise

    payload = {
        "version": 1,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "folder": str(folder),
        "images": records,
    }
    manifest_path = Path(manifest_path)
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_manifest = manifest_path.with_suffix(".tmp")
    temporary_manifest.write_text(
        json.dumps(payload, indent=2),
        encoding="utf-8",
    )
    os.replace(temporary_manifest, manifest_path)
    return manifest_path


def undo_rename(manifest_path: Path) -> int:
    manifest_path = Path(manifest_path)
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    folder = Path(payload["folder"]).resolve()
    records = payload.get("images") or []
    if not records:
        raise PalletRenameError("Manifest contains no renamed images")

    for record in records:
        source = (folder / record["source"]).resolve()
        target = (folder / record["target"]).resolve()
        if source.parent != folder or target.parent != folder:
            raise PalletRenameError("Manifest path escapes its image folder")
        if not target.is_file():
            raise PalletRenameError(f"Renamed image is missing: {target.name}")
        if source.exists():
            raise PalletRenameError(f"Original filename already exists: {source.name}")
        if target.stat().st_size != int(record["length"]):
            raise PalletRenameError(f"File size no longer matches: {target.name}")
        if sha256_file(target) != record["sha256"]:
            raise PalletRenameError(f"File content no longer matches: {target.name}")

    moved = []
    try:
        for record in records:
            source = folder / record["source"]
            target = folder / record["target"]
            os.replace(target, source)
            moved.append((source, target))
    except Exception:
        for source, target in reversed(moved):
            if source.exists() and not target.exists():
                os.replace(source, target)
        raise
    return len(moved)
