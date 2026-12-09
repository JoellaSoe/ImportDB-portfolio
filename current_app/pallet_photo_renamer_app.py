"""AI-assisted desktop app for byte-preserving pallet photo renaming."""

from __future__ import annotations

import json
import os
import queue
import threading
import time
import tkinter as tk
from dataclasses import asdict, dataclass
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from PIL import Image, ImageOps, ImageTk

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
except ImportError:
    DND_FILES = None
    TkinterDnD = None

from pallet_photo_renamer import (
    OpenAiLabelRecognizer,
    PalletAiError,
    PalletRenameError,
    ScanResult,
    assign_proposed_names,
    build_rename_plan,
    discover_images,
    execute_rename,
    normalize_letter_candidate,
    normalize_reference,
    reference_from_folder,
    undo_rename,
)


APP_NAME = "Pallet Photo Renamer"
APP_VERSION = "1.1.1"


def app_data_dir() -> Path:
    base = os.environ.get("APPDATA") or os.environ.get("LOCALAPPDATA")
    if base:
        return Path(base) / "Importtoys" / "PalletPhotoRenamer"
    return Path.home() / ".importtoys" / "pallet-photo-renamer"


@dataclass
class AppSettings:
    folder: str = ""
    reference: str = ""
    latest_manifest: str = ""


def load_settings(path: Path | None = None) -> AppSettings:
    settings_path = path or app_data_dir() / "settings.json"
    try:
        payload = json.loads(settings_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return AppSettings()
    return AppSettings(
        folder=str(payload.get("folder") or ""),
        reference=str(payload.get("reference") or ""),
        latest_manifest=str(payload.get("latest_manifest") or ""),
    )


def save_settings(settings: AppSettings, path: Path | None = None) -> Path:
    settings_path = path or app_data_dir() / "settings.json"
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = settings_path.with_suffix(".tmp")
    temporary.write_text(json.dumps(asdict(settings), indent=2), encoding="utf-8")
    os.replace(temporary, settings_path)
    return settings_path


class PalletPhotoRenamerApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.settings = load_settings()
        self.results: list[ScanResult] = []
        self.events: queue.Queue[dict] = queue.Queue()
        self.preview_image = None
        self.running = False

        self.folder_var = tk.StringVar(value=self.settings.folder)
        self.reference_var = tk.StringVar(value=self.settings.reference)
        self.api_key_var = tk.StringVar(value=os.environ.get("OPENAI_API_KEY", ""))
        self.letter_var = tk.StringVar()
        self.row_reference_var = tk.StringVar()
        self.status_var = tk.StringVar(value="Choose a photo folder")
        self.progress_var = tk.DoubleVar()

        self._configure_root()
        self._build_ui()
        self.root.after(100, self._drain_events)

    def _configure_root(self):
        self.root.title(f"{APP_NAME} {APP_VERSION}")
        self.root.geometry("1220x780")
        self.root.minsize(980, 680)
        self.root.configure(bg="#F4F7FA")
        style = ttk.Style(self.root)
        if "vista" in style.theme_names():
            style.theme_use("vista")
        style.configure("App.TFrame", background="#F4F7FA")
        style.configure(
            "Header.TLabel",
            background="#123B67",
            foreground="white",
            font=("Segoe UI", 18, "bold"),
            padding=(18, 14),
        )
        style.configure(
            "Subheader.TLabel",
            background="#123B67",
            foreground="#DCEBFA",
            padding=(18, 0, 18, 14),
        )
        style.configure("Primary.TButton", font=("Segoe UI", 10, "bold"), padding=(12, 7))
        style.configure("Treeview", rowheight=25, font=("Segoe UI", 9))
        style.configure("Treeview.Heading", font=("Segoe UI", 9, "bold"))

    def _build_ui(self):
        shell = ttk.Frame(self.root, style="App.TFrame")
        shell.pack(fill="both", expand=True)
        ttk.Label(shell, text=APP_NAME, style="Header.TLabel").pack(fill="x")
        ttk.Label(
            shell,
            text=(
                "Read pallet letters and references with AI, correct results when needed, then rename "
                "without decoding, re-encoding, or changing a single image byte"
            ),
            style="Subheader.TLabel",
        ).pack(fill="x")

        body = ttk.Frame(shell, style="App.TFrame", padding=14)
        body.pack(fill="both", expand=True)

        source = ttk.LabelFrame(body, text="1. Select and scan", padding=10)
        source.pack(fill="x", pady=(0, 10))
        source.columnconfigure(1, weight=1)
        ttk.Label(source, text="Photo folder").grid(row=0, column=0, sticky="w", padx=(0, 8))
        self.drop_zone = tk.Label(
            source,
            text=self.folder_var.get() or "Drop a folder here, or browse",
            bg="#E7EFF7",
            fg="#173C62",
            relief="groove",
            padx=10,
            pady=8,
            anchor="w",
            cursor="hand2",
        )
        self.drop_zone.grid(row=0, column=1, sticky="ew")
        self.drop_zone.bind("<Button-1>", lambda _event: self._choose_folder())
        ttk.Button(source, text="Browse...", command=self._choose_folder).grid(
            row=0, column=2, padx=(8, 0)
        )
        if DND_FILES and hasattr(self.drop_zone, "drop_target_register"):
            self.drop_zone.drop_target_register(DND_FILES)
            self.drop_zone.dnd_bind("<<Drop>>", self._folder_dropped)

        ttk.Label(source, text="OpenAI API key").grid(
            row=1, column=0, sticky="w", padx=(0, 8), pady=(8, 0)
        )
        ttk.Entry(source, textvariable=self.api_key_var, width=46, show="*").grid(
            row=1, column=1, sticky="ew", pady=(8, 0)
        )
        ttk.Label(source, text="Key not saved; resized photos are sent to OpenAI").grid(
            row=1, column=2, sticky="w", padx=(8, 0), pady=(8, 0)
        )

        ttk.Label(source, text="Reference fallback").grid(
            row=2, column=0, sticky="w", padx=(0, 8), pady=(8, 0)
        )
        ttk.Entry(source, textvariable=self.reference_var, width=18).grid(
            row=2, column=1, sticky="w", pady=(8, 0)
        )
        self.scan_button = ttk.Button(
            source,
            text="Scan photos",
            style="Primary.TButton",
            command=self._start_scan,
        )
        self.scan_button.grid(row=2, column=2, padx=(8, 0), pady=(8, 0))

        review = ttk.LabelFrame(body, text="2. Review and correct", padding=8)
        review.pack(fill="both", expand=True, pady=(0, 10))
        review.columnconfigure(0, weight=3)
        review.columnconfigure(1, weight=1)
        review.rowconfigure(0, weight=1)

        table_frame = ttk.Frame(review)
        table_frame.grid(row=0, column=0, sticky="nsew", padx=(0, 10))
        table_frame.rowconfigure(0, weight=1)
        table_frame.columnconfigure(0, weight=1)
        columns = ("source", "letter", "reference", "proposed", "confidence", "note")
        self.tree = ttk.Treeview(table_frame, columns=columns, show="headings", selectmode="browse")
        headings = {
            "source": "Original filename",
            "letter": "Pallet",
            "reference": "Reference",
            "proposed": "New filename",
            "confidence": "Check",
            "note": "Note",
        }
        widths = {
            "source": 210,
            "letter": 58,
            "reference": 90,
            "proposed": 175,
            "confidence": 78,
            "note": 190,
        }
        for column in columns:
            self.tree.heading(column, text=headings[column])
            self.tree.column(column, width=widths[column], minwidth=45)
        y_scroll = ttk.Scrollbar(table_frame, orient="vertical", command=self.tree.yview)
        x_scroll = ttk.Scrollbar(table_frame, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=y_scroll.set, xscrollcommand=x_scroll.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        y_scroll.grid(row=0, column=1, sticky="ns")
        x_scroll.grid(row=1, column=0, sticky="ew")
        self.tree.bind("<<TreeviewSelect>>", self._selection_changed)

        editor = ttk.Frame(review)
        editor.grid(row=0, column=1, sticky="nsew")
        self.preview = tk.Label(
            editor,
            text="Select a row to preview",
            bg="#E8EDF2",
            fg="#536575",
            width=34,
            height=15,
            relief="sunken",
        )
        self.preview.pack(fill="both", expand=True, pady=(0, 8))
        form = ttk.Frame(editor)
        form.pack(fill="x")
        ttk.Label(form, text="Pallet letter").grid(row=0, column=0, sticky="w")
        ttk.Entry(form, textvariable=self.letter_var, width=8).grid(
            row=0, column=1, sticky="w", padx=(8, 0)
        )
        ttk.Label(form, text="Reference").grid(row=1, column=0, sticky="w", pady=(7, 0))
        ttk.Entry(form, textvariable=self.row_reference_var, width=16).grid(
            row=1, column=1, sticky="w", padx=(8, 0), pady=(7, 0)
        )
        ttk.Button(form, text="Apply correction", command=self._apply_correction).grid(
            row=2, column=0, columnspan=2, sticky="ew", pady=(9, 0)
        )

        controls = ttk.Frame(body, style="App.TFrame")
        controls.pack(fill="x")
        ttk.Label(
            controls,
            textvariable=self.status_var,
            background="#E7EFF7",
            foreground="#173C62",
            padding=(10, 8),
        ).pack(side="left", fill="x", expand=True)
        self.undo_button = ttk.Button(controls, text="Undo last rename", command=self._undo)
        self.undo_button.pack(side="right", padx=(8, 0))
        self.rename_button = ttk.Button(
            controls,
            text="Rename reviewed photos",
            style="Primary.TButton",
            command=self._rename,
            state="disabled",
        )
        self.rename_button.pack(side="right", padx=(8, 0))
        ttk.Progressbar(body, variable=self.progress_var, maximum=100).pack(
            fill="x", pady=(8, 0)
        )

    def _settings(self) -> AppSettings:
        return AppSettings(
            folder=self.folder_var.get().strip(),
            reference=normalize_reference(self.reference_var.get()),
            latest_manifest=self.settings.latest_manifest,
        )

    def _save_settings(self):
        self.settings = self._settings()
        save_settings(self.settings)

    def _set_folder(self, folder: Path):
        folder = folder.resolve()
        self.folder_var.set(str(folder))
        self.drop_zone.configure(text=str(folder))
        inferred = reference_from_folder(folder)
        if inferred:
            self.reference_var.set(inferred)
        self.results.clear()
        self._refresh_table()
        self.status_var.set("Ready to scan selected folder")
        self._save_settings()

    def _choose_folder(self):
        selected = filedialog.askdirectory(
            title="Choose the folder containing pallet photos",
            initialdir=self.folder_var.get() or str(Path.home()),
        )
        if selected:
            self._set_folder(Path(selected))

    def _folder_dropped(self, event):
        paths = self.root.tk.splitlist(event.data)
        if paths:
            path = Path(paths[0])
            self._set_folder(path.parent if path.is_file() else path)

    def _start_scan(self):
        if self.running:
            return
        api_key = self.api_key_var.get().strip()
        if not api_key:
            messagebox.showerror(
                APP_NAME,
                "Enter an OpenAI API key before scanning.",
                parent=self.root,
            )
            return
        folder = Path(self.folder_var.get().strip())
        try:
            files = discover_images(folder)
        except PalletRenameError as exc:
            messagebox.showerror(APP_NAME, str(exc), parent=self.root)
            return
        if not files:
            messagebox.showinfo(APP_NAME, "No supported images were found.", parent=self.root)
            return
        fallback = normalize_reference(self.reference_var.get()) or reference_from_folder(folder)
        self.reference_var.set(fallback)
        self.results.clear()
        self._refresh_table()
        self.running = True
        self.scan_button.configure(state="disabled")
        self.rename_button.configure(state="disabled")
        self.status_var.set(f"Scanning 0/{len(files)}")
        self.progress_var.set(0)
        self._save_settings()
        threading.Thread(
            target=self._scan_worker,
            args=(files, fallback, api_key),
            daemon=True,
        ).start()

    def _scan_worker(self, files: list[Path], fallback: str, api_key: str):
        try:
            recognizer = OpenAiLabelRecognizer(api_key)
            for index, path in enumerate(files, 1):
                try:
                    result = recognizer.recognize(path, fallback)
                except PalletAiError as exc:
                    self.events.put({"type": "fatal", "message": str(exc)})
                    return
                except Exception as exc:
                    result = ScanResult(path, reference=fallback, note=str(exc))
                self.events.put(
                    {"type": "scan", "result": result, "index": index, "total": len(files)}
                )
            self.events.put({"type": "scan_complete"})
        except Exception as exc:
            self.events.put({"type": "fatal", "message": str(exc)})

    def _drain_events(self):
        try:
            while True:
                event = self.events.get_nowait()
                if event["type"] == "scan":
                    self.results.append(event["result"])
                    assign_proposed_names(self.results)
                    self._refresh_table()
                    self.progress_var.set(event["index"] / event["total"] * 100)
                    self.status_var.set(f"Scanning {event['index']}/{event['total']}")
                elif event["type"] == "scan_complete":
                    self.running = False
                    self.scan_button.configure(state="normal")
                    self._refresh_table()
                    incomplete = sum(
                        not normalize_letter_candidate(item.letter)
                        or not normalize_reference(item.reference)
                        for item in self.results
                    )
                    flagged = sum(
                        item.confidence not in {"High", "Reviewed"}
                        and normalize_letter_candidate(item.letter)
                        and normalize_reference(item.reference)
                        for item in self.results
                    )
                    self.status_var.set(
                        f"{len(self.results)} photo(s) scanned — "
                        f"{incomplete} incomplete; {flagged} flagged for optional review"
                    )
                elif event["type"] == "fatal":
                    self.running = False
                    self.scan_button.configure(state="normal")
                    self.status_var.set("Scan failed")
                    messagebox.showerror(APP_NAME, event["message"], parent=self.root)
        except queue.Empty:
            pass
        self.root.after(100, self._drain_events)

    def _refresh_table(self):
        selected = self.tree.selection()
        selected_index = int(selected[0]) if selected else None
        for item in self.tree.get_children():
            self.tree.delete(item)
        assign_proposed_names(self.results)
        for index, result in enumerate(self.results):
            self.tree.insert(
                "",
                "end",
                iid=str(index),
                values=(
                    result.source.name,
                    result.letter,
                    result.reference,
                    result.proposed_name,
                    result.confidence,
                    result.note,
                ),
            )
        if selected_index is not None and selected_index < len(self.results):
            self.tree.selection_set(str(selected_index))
        valid = bool(self.results) and all(
            normalize_letter_candidate(item.letter)
            and normalize_reference(item.reference)
            for item in self.results
        )
        self.rename_button.configure(state="normal" if valid and not self.running else "disabled")

    def _selection_changed(self, _event=None):
        selection = self.tree.selection()
        if not selection:
            return
        result = self.results[int(selection[0])]
        self.letter_var.set(result.letter)
        self.row_reference_var.set(result.reference)
        try:
            with Image.open(result.source) as raw:
                image = ImageOps.exif_transpose(raw)
                image.thumbnail((330, 330), Image.Resampling.LANCZOS)
                display = image.copy()
            self.preview_image = ImageTk.PhotoImage(display)
            self.preview.configure(image=self.preview_image, text="", width=0, height=0)
        except OSError as exc:
            self.preview.configure(image="", text=f"Preview unavailable\n{exc}")

    def _apply_correction(self):
        selection = self.tree.selection()
        if not selection:
            return
        letter = normalize_letter_candidate(self.letter_var.get())
        reference = normalize_reference(self.row_reference_var.get())
        if not letter or not reference:
            messagebox.showerror(
                APP_NAME,
                "Enter one pallet letter and a reference containing letters/numbers.",
                parent=self.root,
            )
            return
        result = self.results[int(selection[0])]
        result.letter = letter
        result.reference = reference
        result.confidence = "Reviewed"
        result.note = "Manually confirmed"
        self._refresh_table()

    def _rename(self):
        try:
            plan = build_rename_plan(self.results)
        except PalletRenameError as exc:
            messagebox.showerror(APP_NAME, str(exc), parent=self.root)
            return
        if not messagebox.askyesno(
            "Confirm lossless rename",
            (
                f"Rename {len(plan)} photo(s)?\n\n"
                "The app only changes filenames. It verifies every file's SHA-256 "
                "hash afterward and automatically rolls back if any byte differs."
            ),
            parent=self.root,
        ):
            return
        stamp = time.strftime("%Y%m%d-%H%M%S")
        manifest = app_data_dir() / "manifests" / f"rename-{stamp}.json"
        try:
            execute_rename(plan, manifest)
        except Exception as exc:
            messagebox.showerror("Rename failed", str(exc), parent=self.root)
            return
        self.settings.latest_manifest = str(manifest)
        save_settings(self.settings)
        self.status_var.set(f"Renamed and hash-verified {len(plan)} photo(s)")
        messagebox.showinfo(
            APP_NAME,
            (
                f"Renamed {len(plan)} photo(s).\n\n"
                "Every file has exactly the same byte length and SHA-256 hash as before."
            ),
            parent=self.root,
        )
        self._start_scan()

    def _undo(self):
        manifest_text = self.settings.latest_manifest
        if not manifest_text or not Path(manifest_text).is_file():
            selected = filedialog.askopenfilename(
                title="Choose a rename manifest",
                initialdir=str(app_data_dir() / "manifests"),
                filetypes=[("Rename manifest", "*.json")],
            )
            if not selected:
                return
            manifest_text = selected
        if not messagebox.askyesno(
            "Undo rename",
            "Restore the original filenames from this verified rename manifest?",
            parent=self.root,
        ):
            return
        try:
            count = undo_rename(Path(manifest_text))
        except Exception as exc:
            messagebox.showerror("Undo failed", str(exc), parent=self.root)
            return
        self.settings.latest_manifest = ""
        save_settings(self.settings)
        self.status_var.set(f"Restored {count} original filename(s)")
        messagebox.showinfo(APP_NAME, f"Restored {count} original filename(s).", parent=self.root)
        if Path(self.folder_var.get()).is_dir():
            self._start_scan()


def main() -> int:
    root_class = TkinterDnD.Tk if TkinterDnD else tk.Tk
    root = root_class()
    PalletPhotoRenamerApp(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
