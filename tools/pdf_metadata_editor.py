"""
Standalone PDF metadata editor.

Run:
    python tools/pdf_metadata_editor.py

Optional drag and drop:
    pip install tkinterdnd2

Build exe:
    pyinstaller --onefile --windowed tools/pdf_metadata_editor.py
"""

import os
import re
import tkinter as tk
from datetime import datetime
from tkinter import filedialog, messagebox, ttk

from PyPDF2 import PdfReader, PdfWriter
from PyPDF2.generic import (
    ArrayObject,
    ByteStringObject,
    ContentStream,
    FloatObject,
    NameObject,
    TextStringObject,
)

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
except ImportError:
    DND_FILES = None
    TkinterDnD = None


METADATA_FIELDS = [
    ("Title", "/Title"),
    ("Author", "/Author"),
    ("Subject", "/Subject"),
    ("Keywords", "/Keywords"),
    ("Creator", "/Creator"),
    ("Producer", "/Producer"),
    ("Creation date", "/CreationDate"),
    ("Last updated", "/ModDate"),
]

DATE_FIELDS = {"/CreationDate", "/ModDate"}


def count_text_matches_in_pdf(path, find_text, case_sensitive):
    return count_operator_replaceable_matches_in_pdf(path, find_text, case_sensitive)


def count_operator_replaceable_matches_in_pdf(path, find_text, case_sensitive):
    reader = PdfReader(path)
    total = 0

    for page in reader.pages:
        if not page.get("/Contents"):
            continue
        content = ContentStream(page.get_contents(), reader)
        chunks = collect_page_text_chunks(content)
        page_text = "".join(chunk["text"] for chunk in chunks)
        total += len(find_matches_in_text(page_text, find_text, case_sensitive))

    return total


def find_matches_in_text(text, find_text, case_sensitive):
    if not find_text:
        return []
    haystack = text if case_sensitive else text.lower()
    needle = find_text if case_sensitive else find_text.lower()
    matches = []
    start = 0
    while True:
        index = haystack.find(needle, start)
        if index < 0:
            break
        matches.append((index, index + len(needle)))
        start = index + max(1, len(needle))
    return matches


def count_visible_text_matches_in_pdf(path, find_text, case_sensitive):
    total = 0
    reader = PdfReader(path)
    for page in reader.pages:
        text = page.extract_text() or ""
        total += len(find_matches_in_text(text, find_text, case_sensitive))
    return total


def is_pdf_text_object(value):
    return isinstance(value, (TextStringObject, ByteStringObject))


def text_object_to_string(value):
    if isinstance(value, TextStringObject):
        return str(value)
    if isinstance(value, ByteStringObject):
        try:
            return bytes(value).decode("latin-1")
        except UnicodeDecodeError:
            return None
    return None


def string_to_matching_text_object(original, value):
    if isinstance(original, TextStringObject):
        return TextStringObject(value)
    if isinstance(original, ByteStringObject):
        return ByteStringObject(value.encode("latin-1"))
    raise TypeError(f"Unsupported text object: {type(original)!r}")


def collect_page_text_chunks(content):
    chunks = []

    for operation_index, (operands, operator) in enumerate(content.operations):
        if operator == b"TJ":
            array = operands[0] if operands else None
            if not isinstance(array, ArrayObject):
                continue
            container = array
        elif operator in (b"Tj", b"'", b'"'):
            container = operands
        else:
            continue

        for index, item in enumerate(container):
            if not is_pdf_text_object(item):
                continue
            value = text_object_to_string(item)
            if value is None:
                continue
            chunks.append({
                "container": container,
                "index": index,
                "original": item,
                "text": value,
                "operation_index": operation_index,
            })

    return chunks


def get_font_metrics(page, font_name, cache):
    if not font_name:
        return None
    if font_name in cache:
        return cache[font_name]

    try:
        font = page["/Resources"]["/Font"][font_name].get_object()
        first_char = int(font.get("/FirstChar", 0))
        widths_object = font.get("/Widths")
        widths = widths_object.get_object() if widths_object else []
        descriptor = font.get("/FontDescriptor")
        descriptor = descriptor.get_object() if descriptor else {}
        missing_width = float(descriptor.get("/MissingWidth", 500))
        encoding = str(font.get("/Encoding", "/WinAnsiEncoding"))
        metrics = {
            "first_char": first_char,
            "widths": [float(width) for width in widths],
            "missing_width": missing_width,
            "encoding": encoding,
        }
    except (KeyError, TypeError, ValueError, AttributeError):
        metrics = None

    cache[font_name] = metrics
    return metrics


def character_code(character, encoding):
    codec = "cp1252" if encoding == "/WinAnsiEncoding" else "latin-1"
    try:
        encoded = character.encode(codec)
    except UnicodeEncodeError:
        return None
    return encoded[0] if len(encoded) == 1 else None


def text_width(text, font_size, metrics, char_spacing, word_spacing):
    if not metrics:
        return None

    width = 0.0
    first_char = metrics["first_char"]
    widths = metrics["widths"]
    for character in text:
        code = character_code(character, metrics["encoding"])
        width_index = code - first_char if code is not None else -1
        glyph_width = (
            widths[width_index]
            if 0 <= width_index < len(widths)
            else metrics["missing_width"]
        )
        width += glyph_width * font_size / 1000.0
        width += char_spacing
        if character == " ":
            width += word_spacing
    return width


def text_operation_advance(operands, operator, state, metrics):
    if operator == b"TJ":
        array = operands[0] if operands else None
        if not isinstance(array, ArrayObject):
            return None
        advance = 0.0
        for item in array:
            if is_pdf_text_object(item):
                value = text_object_to_string(item)
                if value is None:
                    return None
                value_width = text_width(
                    value,
                    state["font_size"],
                    metrics,
                    state["char_spacing"],
                    state["word_spacing"],
                )
                if value_width is None:
                    return None
                advance += value_width
            else:
                try:
                    advance -= float(item) * state["font_size"] / 1000.0
                except (TypeError, ValueError):
                    return None
    elif operator in (b"Tj", b"'", b'"'):
        values = [
            text_object_to_string(item)
            for item in operands
            if is_pdf_text_object(item)
        ]
        if any(value is None for value in values):
            return None
        advance = text_width(
            "".join(values),
            state["font_size"],
            metrics,
            state["char_spacing"],
            state["word_spacing"],
        )
        if advance is None:
            return None
    else:
        return None

    return advance * state["horizontal_scaling"] / 100.0


def collect_text_operation_states(content):
    states = {}
    font_name = None
    font_size = 0.0
    char_spacing = 0.0
    word_spacing = 0.0
    horizontal_scaling = 100.0
    tm_index = None

    for operation_index, (operands, operator) in enumerate(content.operations):
        if operator == b"Tf" and len(operands) >= 2:
            font_name = operands[0]
            font_size = float(operands[1])
        elif operator == b"Tc" and operands:
            char_spacing = float(operands[0])
        elif operator == b"Tw" and operands:
            word_spacing = float(operands[0])
        elif operator == b"Tz" and operands:
            horizontal_scaling = float(operands[0])
        elif operator == b"Tm" and len(operands) >= 6:
            tm_index = operation_index
        elif operator in (b"TJ", b"Tj", b"'", b'"'):
            states[operation_index] = {
                "font_name": font_name,
                "font_size": font_size,
                "char_spacing": char_spacing,
                "word_spacing": word_spacing,
                "horizontal_scaling": horizontal_scaling,
                "tm_index": tm_index,
            }

    return states


def chunk_index_at_position(strings, starts, position):
    for index, start in enumerate(starts):
        if start <= position < start + len(strings[index]):
            return index
    return len(strings) - 1 if strings else None


def reflow_matched_operations(page, content, chunks, strings, matches):
    starts = []
    offset = 0
    for value in strings:
        starts.append(offset)
        offset += len(value)

    states = collect_text_operation_states(content)
    font_cache = {}

    for match_start, match_end in matches:
        first_index = chunk_index_at_position(strings, starts, match_start)
        last_index = chunk_index_at_position(strings, starts, match_end - 1)
        if first_index is None or last_index is None:
            continue

        operation_indexes = []
        for chunk in chunks[first_index:last_index + 1]:
            operation_index = chunk["operation_index"]
            if not operation_indexes or operation_indexes[-1] != operation_index:
                operation_indexes.append(operation_index)

        for previous_index, current_index in zip(operation_indexes, operation_indexes[1:]):
            previous_state = states.get(previous_index)
            current_state = states.get(current_index)
            if not previous_state or not current_state:
                continue
            previous_tm_index = previous_state["tm_index"]
            current_tm_index = current_state["tm_index"]
            if previous_tm_index is None or current_tm_index is None:
                continue

            previous_tm = content.operations[previous_tm_index][0]
            current_tm = content.operations[current_tm_index][0]
            if len(previous_tm) < 6 or len(current_tm) < 6:
                continue
            if any(abs(float(previous_tm[i]) - float(current_tm[i])) > 0.0001 for i in range(4)):
                continue
            if abs(float(previous_tm[5]) - float(current_tm[5])) > 0.1:
                continue

            metrics = get_font_metrics(page, previous_state["font_name"], font_cache)
            advance = text_operation_advance(
                content.operations[previous_index][0],
                content.operations[previous_index][1],
                previous_state,
                metrics,
            )
            if advance is None:
                continue

            current_tm[4] = FloatObject(float(previous_tm[4]) + float(previous_tm[0]) * advance)
            current_tm[5] = FloatObject(float(previous_tm[5]) + float(previous_tm[1]) * advance)


def replace_page_text(page, content, find_text, replace_text, case_sensitive, max_replacements=None):
    chunks = collect_page_text_chunks(content)
    strings = [chunk["text"] for chunk in chunks]
    matches = find_matches_in_text("".join(strings), find_text, case_sensitive)
    if max_replacements is not None:
        matches = matches[:max_replacements]
    new_strings, count = replace_text_sequence(
        strings,
        find_text,
        replace_text,
        case_sensitive,
        max_replacements,
    )
    if not count:
        return 0

    for chunk, value in zip(chunks, new_strings):
        chunk["container"][chunk["index"]] = string_to_matching_text_object(
            chunk["original"],
            value,
        )

    reflow_matched_operations(page, content, chunks, strings, matches)
    return count


def replace_text_sequence(
    strings,
    find_text,
    replace_text,
    case_sensitive,
    max_replacements=None,
):
    flat = "".join(strings)
    matches = find_matches_in_text(flat, find_text, case_sensitive)
    if max_replacements is not None:
        matches = matches[:max_replacements]
    if not matches:
        return strings, 0

    new_strings = list(strings)
    starts = []
    offset = 0
    for value in strings:
        starts.append(offset)
        offset += len(value)

    def string_index_at(position):
        for index, start in enumerate(starts):
            end = start + len(strings[index])
            if start <= position < end:
                return index
        return len(strings) - 1 if strings else None

    for start, end in reversed(matches):
        first_index = string_index_at(start)
        last_index = string_index_at(end - 1)
        if first_index is None or last_index is None:
            continue

        replacement_offset = 0
        for index in range(first_index, last_index + 1):
            current = new_strings[index]
            original_start = starts[index]
            original_end = original_start + len(strings[index])
            local_start = max(start, original_start) - original_start
            local_end = min(end, original_end) - original_start
            covered_length = local_end - local_start

            if index == last_index:
                replacement_part = replace_text[replacement_offset:]
            else:
                replacement_part = replace_text[
                    replacement_offset:replacement_offset + covered_length
                ]
            replacement_offset += len(replacement_part)
            new_strings[index] = (
                current[:local_start]
                + replacement_part
                + current[local_end:]
            )

    return new_strings, len(matches)


def count_text_operator_matches(operands, operator, find_text, case_sensitive):
    if operator == b"TJ":
        array = operands[0] if operands else None
        if not isinstance(array, ArrayObject):
            return 0
        strings = [
            text_object_to_string(item)
            for item in array
            if is_pdf_text_object(item)
        ]
        strings = [value for value in strings if value is not None]
        return len(find_matches_in_text("".join(strings), find_text, case_sensitive))

    if operator in (b"Tj", b"'", b'"'):
        total = 0
        for operand in operands:
            if not is_pdf_text_object(operand):
                continue
            value = text_object_to_string(operand)
            if value is None:
                continue
            total += len(find_matches_in_text(value, find_text, case_sensitive))
        return total

    return 0


def replace_text_operator(operands, operator, find_text, replace_text, case_sensitive, max_replacements=None):
    if operator == b"TJ":
        array = operands[0] if operands else None
        if not isinstance(array, ArrayObject):
            return 0

        indexes = []
        originals = []
        strings = []
        for index, item in enumerate(array):
            if not is_pdf_text_object(item):
                continue
            value = text_object_to_string(item)
            if value is None:
                continue
            indexes.append(index)
            originals.append(item)
            strings.append(value)

        new_strings, count = replace_text_sequence(
            strings,
            find_text,
            replace_text,
            case_sensitive,
            max_replacements,
        )
        if not count:
            return 0

        for index, original, value in zip(indexes, originals, new_strings):
            array[index] = string_to_matching_text_object(original, value)
        return count

    if operator not in (b"Tj", b"'", b'"'):
        return 0

    replacements = 0
    remaining = max_replacements
    for index, operand in enumerate(operands):
        if remaining is not None and remaining <= 0:
            break
        if not is_pdf_text_object(operand):
            continue
        value = text_object_to_string(operand)
        if value is None:
            continue
        new_strings, count = replace_text_sequence(
            [value],
            find_text,
            replace_text,
            case_sensitive,
            remaining,
        )
        if not count:
            continue
        operands[index] = string_to_matching_text_object(operand, new_strings[0])
        replacements += count
        if remaining is not None:
            remaining -= count

    return replacements


def replace_text_in_pdf(input_path, output_path, find_text, replace_text, case_sensitive, replace_all):
    reader = PdfReader(input_path)
    writer = PdfWriter()
    replacements = 0
    max_replacements = None if replace_all else 1

    for page in reader.pages:
        page_replacements = 0
        if page.get("/Contents") and (replace_all or replacements == 0):
            content = ContentStream(page.get_contents(), reader)
            remaining = None if max_replacements is None else max_replacements - replacements
            page_replacements = replace_page_text(
                page,
                content,
                find_text,
                replace_text,
                case_sensitive,
                remaining,
            )
            replacements += page_replacements

            if page_replacements:
                page[NameObject("/Contents")] = content

        writer.add_page(page)

    if reader.metadata:
        writer.add_metadata(dict(reader.metadata))

    if replacements:
        with open(output_path, "wb") as fh:
            writer.write(fh)
        return replacements

    return 0


def normalize_drop_path(raw_value):
    value = (raw_value or "").strip()
    if not value:
        return ""
    if value.startswith("{") and value.endswith("}"):
        value = value[1:-1]
    return value


def safe_output_path(path):
    folder, filename = os.path.split(path)
    stem, ext = os.path.splitext(filename)
    stem = re.sub(r"\s+", " ", stem).strip() or "document"
    candidate = os.path.join(folder, f"{stem}_metadata_updated{ext or '.pdf'}")
    counter = 2
    while os.path.exists(candidate):
        candidate = os.path.join(folder, f"{stem}_metadata_updated_{counter}{ext or '.pdf'}")
        counter += 1
    return candidate


def pdf_date_to_display(value):
    value = str(value or "").strip()
    if value.startswith("D:"):
        value = value[2:]
    match = re.match(r"^(\d{4})(\d{2})(\d{2})(\d{2})?(\d{2})?(\d{2})?", value)
    if not match:
        return value

    year, month, day, hour, minute, second = match.groups()
    hour = hour or "00"
    minute = minute or "00"
    second = second or "00"
    return f"{year}-{month}-{day} {hour}:{minute}:{second}"


def display_date_to_pdf(value):
    value = str(value or "").strip()
    if not value:
        return ""
    if value.startswith("D:"):
        return value

    formats = [
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d",
        "%Y/%m/%d %H:%M:%S",
        "%Y/%m/%d %H:%M",
        "%Y/%m/%d",
    ]
    for fmt in formats:
        try:
            parsed = datetime.strptime(value, fmt)
            return "D:" + parsed.strftime("%Y%m%d%H%M%S")
        except ValueError:
            pass

    if re.match(r"^\d{14}$", value):
        return "D:" + value

    raise ValueError(f"Invalid date: {value}. Use YYYY-MM-DD HH:MM:SS.")


class PdfMetadataEditor:
    def __init__(self, root):
        self.root = root
        self.root.title("PDF Metadata Editor")
        self.root.geometry("720x540")
        self.root.minsize(620, 500)

        self.pdf_path = tk.StringVar()
        self.status = tk.StringVar(value="Choose or drop a PDF file.")
        self.field_vars = {key: tk.StringVar() for _, key in METADATA_FIELDS}
        self.find_text = tk.StringVar()
        self.replace_text = tk.StringVar()
        self.case_sensitive = tk.BooleanVar(value=True)
        self.allow_different_length = tk.BooleanVar(value=False)

        self.build_ui()
        self.configure_drag_drop()

    def build_ui(self):
        main = ttk.Frame(self.root, padding=14)
        main.pack(fill="both", expand=True)

        file_frame = ttk.LabelFrame(main, text="PDF file", padding=10)
        file_frame.pack(fill="x")

        path_entry = ttk.Entry(file_frame, textvariable=self.pdf_path)
        path_entry.pack(side="left", fill="x", expand=True)

        ttk.Button(file_frame, text="Choose PDF", command=self.choose_pdf).pack(side="left", padx=(8, 0))
        ttk.Button(file_frame, text="Reload", command=self.load_metadata).pack(side="left", padx=(8, 0))

        drop_text = "Drop a PDF anywhere in this window" if TkinterDnD else "Drag/drop needs tkinterdnd2; use Choose PDF"
        ttk.Label(main, text=drop_text, foreground="#666").pack(anchor="w", pady=(8, 0))
        notebook = ttk.Notebook(main)
        notebook.pack(fill="both", expand=True, pady=(12, 0))

        metadata_tab = ttk.Frame(notebook, padding=10)
        replace_tab = ttk.Frame(notebook, padding=10)
        notebook.add(metadata_tab, text="Metadata")
        notebook.add(replace_tab, text="Text Replace")

        self.build_metadata_tab(metadata_tab)
        self.build_replace_tab(replace_tab)

        ttk.Label(main, textvariable=self.status, foreground="#444").pack(anchor="w", pady=(10, 0))

    def build_metadata_tab(self, parent):
        ttk.Label(
            parent,
            text="Date format: YYYY-MM-DD HH:MM:SS. Leave blank to omit from saved metadata.",
            foreground="#666"
        ).pack(anchor="w", pady=(0, 8))

        fields = ttk.LabelFrame(parent, text="Metadata", padding=10)
        fields.pack(fill="both", expand=True)
        fields.columnconfigure(1, weight=1)

        for row_index, (label, key) in enumerate(METADATA_FIELDS):
            ttk.Label(fields, text=label).grid(row=row_index, column=0, sticky="w", padx=(0, 10), pady=5)
            ttk.Entry(fields, textvariable=self.field_vars[key]).grid(row=row_index, column=1, sticky="ew", pady=5)

        buttons = ttk.Frame(parent)
        buttons.pack(fill="x", pady=(12, 0))

        ttk.Button(buttons, text="Save Copy", command=self.save_copy).pack(side="left")
        ttk.Button(buttons, text="Overwrite Original", command=self.overwrite_original).pack(side="left", padx=(8, 0))
        ttk.Button(buttons, text="Clear Fields", command=self.clear_fields).pack(side="left", padx=(8, 0))

    def build_replace_tab(self, parent):
        parent.columnconfigure(1, weight=1)

        ttk.Label(
            parent,
            text="Same-style operator replacement. Different-length replacements can affect spacing; save a copy first.",
            foreground="#666"
        ).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 12))

        ttk.Label(parent, text="Find").grid(row=1, column=0, sticky="w", padx=(0, 10), pady=5)
        ttk.Entry(parent, textvariable=self.find_text).grid(row=1, column=1, columnspan=2, sticky="ew", pady=5)

        ttk.Label(parent, text="Replace with").grid(row=2, column=0, sticky="w", padx=(0, 10), pady=5)
        ttk.Entry(parent, textvariable=self.replace_text).grid(row=2, column=1, columnspan=2, sticky="ew", pady=5)

        ttk.Checkbutton(parent, text="Case sensitive", variable=self.case_sensitive).grid(
            row=3, column=1, sticky="w", pady=(6, 2)
        )
        ttk.Checkbutton(parent, text="Allow different length", variable=self.allow_different_length).grid(
            row=4, column=1, sticky="w", pady=(0, 12)
        )

        buttons = ttk.Frame(parent)
        buttons.grid(row=5, column=0, columnspan=3, sticky="ew")

        ttk.Button(buttons, text="Count Matches", command=self.count_matches).pack(side="left")
        ttk.Button(buttons, text="Save Copy - Replace First", command=lambda: self.save_replaced_copy(False)).pack(side="left", padx=(8, 0))
        ttk.Button(buttons, text="Save Copy - Replace All", command=lambda: self.save_replaced_copy(True)).pack(side="left", padx=(8, 0))
        ttk.Button(buttons, text="Overwrite - Replace All", command=self.overwrite_replaced_all).pack(side="left", padx=(8, 0))

    def configure_drag_drop(self):
        if not TkinterDnD:
            return
        self.root.drop_target_register(DND_FILES)
        self.root.dnd_bind("<<Drop>>", self.handle_drop)

    def handle_drop(self, event):
        paths = self.root.tk.splitlist(event.data)
        if not paths:
            return
        self.open_pdf(normalize_drop_path(paths[0]))

    def choose_pdf(self):
        path = filedialog.askopenfilename(
            title="Choose PDF",
            filetypes=[("PDF files", "*.pdf"), ("All files", "*.*")]
        )
        if path:
            self.open_pdf(path)

    def open_pdf(self, path):
        path = normalize_drop_path(path)
        if not path:
            return
        if not os.path.isfile(path):
            messagebox.showerror("File not found", path)
            return
        if not path.lower().endswith(".pdf"):
            if not messagebox.askyesno("Not a .pdf file", "This file does not end with .pdf. Try anyway?"):
                return
        self.pdf_path.set(path)
        self.load_metadata()

    def load_metadata(self):
        path = self.pdf_path.get().strip()
        if not path:
            self.status.set("Choose or drop a PDF file.")
            return
        try:
            reader = PdfReader(path)
            metadata = reader.metadata or {}
        except Exception as exc:
            messagebox.showerror("Could not read PDF", str(exc))
            return

        for _, key in METADATA_FIELDS:
            value = str(metadata.get(key, "") or "")
            if key in DATE_FIELDS:
                value = pdf_date_to_display(value)
            self.field_vars[key].set(value)

        self.status.set(f"Loaded metadata from: {os.path.basename(path)}")

    def metadata_payload(self):
        payload = {}
        for _, key in METADATA_FIELDS:
            value = self.field_vars[key].get().strip()
            if value:
                payload[key] = display_date_to_pdf(value) if key in DATE_FIELDS else value
        return payload

    def write_pdf(self, output_path):
        input_path = self.pdf_path.get().strip()
        if not input_path:
            messagebox.showwarning("No PDF selected", "Choose or drop a PDF first.")
            return False

        try:
            reader = PdfReader(input_path)
            writer = PdfWriter()

            for page in reader.pages:
                writer.add_page(page)

            writer.add_metadata(self.metadata_payload())

            with open(output_path, "wb") as fh:
                writer.write(fh)
        except Exception as exc:
            messagebox.showerror("Could not save PDF", str(exc))
            return False

        self.status.set(f"Saved: {output_path}")
        return True

    def save_copy(self):
        input_path = self.pdf_path.get().strip()
        if not input_path:
            messagebox.showwarning("No PDF selected", "Choose or drop a PDF first.")
            return
        output_path = filedialog.asksaveasfilename(
            title="Save PDF copy",
            initialfile=os.path.basename(safe_output_path(input_path)),
            initialdir=os.path.dirname(input_path),
            defaultextension=".pdf",
            filetypes=[("PDF files", "*.pdf"), ("All files", "*.*")]
        )
        if output_path:
            self.write_pdf(output_path)

    def overwrite_original(self):
        input_path = self.pdf_path.get().strip()
        if not input_path:
            messagebox.showwarning("No PDF selected", "Choose or drop a PDF first.")
            return
        if not messagebox.askyesno(
            "Overwrite original?",
            "This rewrites the selected PDF file. Continue?"
        ):
            return

        temp_path = safe_output_path(input_path)
        if self.write_pdf(temp_path):
            try:
                os.replace(temp_path, input_path)
            except Exception as exc:
                messagebox.showerror("Could not overwrite original", str(exc))
                return
            self.status.set(f"Overwrote: {input_path}")

    def clear_fields(self):
        for var in self.field_vars.values():
            var.set("")

    def replacement_inputs(self):
        input_path = self.pdf_path.get().strip()
        find_text = self.find_text.get()
        replace_text = self.replace_text.get()

        search = self.search_inputs()
        if not search:
            return None
        input_path, find_text, case_sensitive = search

        replace_text = self.replace_text.get()
        if not replace_text:
            messagebox.showwarning("No replacement text", "Enter replacement text.")
            return None
        if len(find_text) != len(replace_text) and not self.allow_different_length.get():
            messagebox.showwarning(
                "Different length",
                "Find and replace text must be the same character length unless 'Allow different length' is checked."
            )
            return None
        if len(find_text) != len(replace_text):
            if not messagebox.askyesno(
                "Different length replacement?",
                "Different-length replacements can affect spacing or overlap nearby text. Continue?"
            ):
                return None

        return input_path, find_text, replace_text, case_sensitive

    def search_inputs(self):
        input_path = self.pdf_path.get().strip()
        find_text = self.find_text.get()

        if not input_path:
            messagebox.showwarning("No PDF selected", "Choose or drop a PDF first.")
            return None
        if not find_text:
            messagebox.showwarning("No search text", "Enter text to find.")
            return None

        return input_path, find_text, self.case_sensitive.get()

    def count_matches(self):
        inputs = self.search_inputs()
        if not inputs:
            return
        input_path, find_text, case_sensitive = inputs

        try:
            visible_count = count_visible_text_matches_in_pdf(input_path, find_text, case_sensitive)
            raw_count = count_operator_replaceable_matches_in_pdf(input_path, find_text, case_sensitive)
        except Exception as exc:
            messagebox.showerror("Could not count matches", str(exc))
            return

        message = (
            f"Visible text matches: {visible_count}\n"
            f"Same-style replaceable matches: {raw_count}"
        )
        if visible_count and not raw_count:
            message += "\n\nThis PDF stores the visible text in a way this tool cannot replace without changing style."
        self.status.set(message)
        messagebox.showinfo("Match count", message)

    def replacement_output_path(self, input_path):
        folder, filename = os.path.split(input_path)
        stem, ext = os.path.splitext(filename)
        default_name = f"{stem}_text_replaced{ext or '.pdf'}"
        return filedialog.asksaveasfilename(
            title="Save replaced PDF copy",
            initialfile=default_name,
            initialdir=folder,
            defaultextension=".pdf",
            filetypes=[("PDF files", "*.pdf"), ("All files", "*.*")]
        )

    def save_replaced_copy(self, replace_all):
        inputs = self.replacement_inputs()
        if not inputs:
            return
        input_path, find_text, replace_text, case_sensitive = inputs
        output_path = self.replacement_output_path(input_path)
        if not output_path:
            return

        try:
            count = replace_text_in_pdf(
                input_path,
                output_path,
                find_text,
                replace_text,
                case_sensitive,
                replace_all,
            )
        except Exception as exc:
            messagebox.showerror("Could not replace text", str(exc))
            return

        if count == 0:
            visible_count = count_visible_text_matches_in_pdf(input_path, find_text, case_sensitive)
            if visible_count:
                detail = "The text is visible in the PDF, but not same-style replaceable. No PDF was saved."
            else:
                detail = "No matches were found. No PDF was saved."
            messagebox.showwarning("No replacements", detail)
            self.status.set(detail)
            return

        self.status.set(f"Saved {output_path} with {count} replacement{'s' if count != 1 else ''}.")

    def overwrite_replaced_all(self):
        inputs = self.replacement_inputs()
        if not inputs:
            return
        input_path, find_text, replace_text, case_sensitive = inputs

        if not messagebox.askyesno(
            "Overwrite original?",
            "This rewrites the selected PDF file after replacing all matches. Continue?"
        ):
            return

        temp_path = safe_output_path(input_path)
        try:
            count = replace_text_in_pdf(
                input_path,
                temp_path,
                find_text,
                replace_text,
                case_sensitive,
                True,
            )
            if count == 0:
                if os.path.exists(temp_path):
                    os.remove(temp_path)
                visible_count = count_visible_text_matches_in_pdf(input_path, find_text, case_sensitive)
                if visible_count:
                    detail = "The text is visible in the PDF, but not same-style replaceable. Original was not changed."
                else:
                    detail = "No matches were found. Original was not changed."
                messagebox.showwarning("No replacements", detail)
                self.status.set(detail)
                return
            os.replace(temp_path, input_path)
        except Exception as exc:
            if os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except OSError:
                    pass
            messagebox.showerror("Could not overwrite original", str(exc))
            return

        self.status.set(f"Overwrote {input_path} with {count} replacement{'s' if count != 1 else ''}.")


def main():
    root_cls = TkinterDnD.Tk if TkinterDnD else tk.Tk
    root = root_cls()
    PdfMetadataEditor(root)
    root.mainloop()


if __name__ == "__main__":
    main()
