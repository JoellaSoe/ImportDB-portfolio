"""Guided Windows desktop app for lossless image metadata removal."""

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

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
except ImportError:
    DND_FILES = None
    TkinterDnD = None

from image_metadata_cleaner import clean_image_file, discover_images


APP_NAME = "Image Metadata Cleaner"
APP_VERSION = "1.0.0"
SETTINGS_FILENAME = "settings.json"


def app_data_dir() -> Path:
    base = os.environ.get("APPDATA") or os.environ.get("LOCALAPPDATA")
    if base:
        return Path(base) / "Importtoys" / "ImageMetadataCleaner"
    return Path.home() / ".importtoys" / "image-metadata-cleaner"


@dataclass
class AppSettings:
    source_folder: str = ""
    output_folder: str = ""
    recursive: bool = True
    replace_existing: bool = False


def load_settings(path: Path | None = None) -> AppSettings:
    settings_path = path or app_data_dir() / SETTINGS_FILENAME
    if not settings_path.is_file():
        return AppSettings()
    try:
        payload = json.loads(settings_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return AppSettings()
    return AppSettings(
        source_folder=str(payload.get("source_folder") or ""),
        output_folder=str(payload.get("output_folder") or ""),
        recursive=bool(payload.get("recursive", True)),
        replace_existing=bool(payload.get("replace_existing", False)),
    )


def save_settings(settings: AppSettings, path: Path | None = None) -> Path:
    settings_path = path or app_data_dir() / SETTINGS_FILENAME
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = settings_path.with_suffix(".tmp")
    temporary.write_text(json.dumps(asdict(settings), indent=2), encoding="utf-8")
    temporary.replace(settings_path)
    return settings_path


def suggested_output_folder(source_folder: Path) -> Path:
    return source_folder.parent / f"{source_folder.name}_metadata_cleaned"


class ImageMetadataCleanerApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.settings = load_settings()
        self.events: queue.Queue[dict] = queue.Queue()
        self.stop_requested = threading.Event()
        self.running = False
        self.close_when_finished = False

        self.source_var = tk.StringVar(value=self.settings.source_folder)
        self.output_var = tk.StringVar(value=self.settings.output_folder)
        self.recursive_var = tk.BooleanVar(value=self.settings.recursive)
        self.replace_var = tk.BooleanVar(value=self.settings.replace_existing)
        self.stage_var = tk.StringVar(value="Ready")
        self.file_var = tk.StringVar(value="Choose a folder to begin")
        self.progress_var = tk.DoubleVar(value=0)

        self._configure_root()
        self._build_ui()
        self.root.after(100, self._drain_events)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _configure_root(self):
        self.root.title(f"{APP_NAME} {APP_VERSION}")
        self.root.geometry("960x700")
        self.root.minsize(820, 620)
        self.root.configure(bg="#F5F7F8")
        style = ttk.Style(self.root)
        if "vista" in style.theme_names():
            style.theme_use("vista")
        style.configure("App.TFrame", background="#F5F7F8")
        style.configure(
            "Header.TLabel",
            background="#0F6B68",
            foreground="white",
            font=("Segoe UI", 18, "bold"),
            padding=(18, 14),
        )
        style.configure(
            "Subheader.TLabel",
            background="#0F6B68",
            foreground="#D8F3F1",
            font=("Segoe UI", 9),
            padding=(18, 0, 18, 14),
        )
        style.configure("Section.TLabelframe", background="#FFFFFF", borderwidth=1, relief="solid")
        style.configure(
            "Section.TLabelframe.Label",
            background="#FFFFFF",
            foreground="#18324A",
            font=("Segoe UI", 10, "bold"),
        )
        style.configure("Primary.TButton", font=("Segoe UI", 10, "bold"), padding=(12, 8))
        style.configure(
            "Status.TLabel",
            background="#EDF4F7",
            foreground="#18324A",
            font=("Segoe UI", 10, "bold"),
            padding=(12, 8),
        )

    def _build_ui(self):
        container = ttk.Frame(self.root, style="App.TFrame")
        container.pack(fill="both", expand=True)
        ttk.Label(container, text=APP_NAME, style="Header.TLabel").pack(fill="x")
        ttk.Label(
            container,
            text="Create clean image copies without EXIF, location, camera, profile, comment, or XMP metadata",
            style="Subheader.TLabel",
        ).pack(fill="x")

        body = ttk.Frame(container, style="App.TFrame", padding=16)
        body.pack(fill="both", expand=True)

        workflow = ttk.LabelFrame(body, text="Workflow", style="Section.TLabelframe", padding=12)
        workflow.pack(fill="x", pady=(0, 10))
        ttk.Label(
            workflow,
            text=(
                "1. Choose or drop a folder containing JPEG, PNG, or WebP images.\n"
                "2. Cleaned copies are written to a separate folder; originals are never modified.\n"
                "3. Image pixels remain compressed exactly as stored. Folder structure is preserved."
            ),
            justify="left",
            wraplength=900,
            background="#FFFFFF",
        ).pack(anchor="w")

        folders = ttk.LabelFrame(body, text="Folders", style="Section.TLabelframe", padding=12)
        folders.pack(fill="x", pady=(0, 10))
        folders.columnconfigure(1, weight=1)

        ttk.Label(folders, text="Images folder", background="#FFFFFF").grid(
            row=0, column=0, sticky="w", padx=(0, 10), pady=(0, 8)
        )
        self.drop_zone = tk.Label(
            folders,
            text=self.source_var.get() or "Drop an image folder here, or click to browse",
            bg="#EDF4F7",
            fg="#18324A",
            relief="groove",
            borderwidth=1,
            padx=12,
            pady=11,
            cursor="hand2",
            anchor="w",
        )
        self.drop_zone.grid(row=0, column=1, sticky="ew", pady=(0, 8))
        self.drop_zone.bind("<Button-1>", lambda _event: self._choose_source())
        ttk.Button(folders, text="Browse...", command=self._choose_source).grid(
            row=0, column=2, padx=(8, 0), pady=(0, 8)
        )
        if DND_FILES and hasattr(self.drop_zone, "drop_target_register"):
            self.drop_zone.drop_target_register(DND_FILES)
            self.drop_zone.dnd_bind("<<Drop>>", self._folder_dropped)

        ttk.Label(folders, text="Clean copies", background="#FFFFFF").grid(
            row=1, column=0, sticky="w", padx=(0, 10)
        )
        ttk.Entry(folders, textvariable=self.output_var).grid(row=1, column=1, sticky="ew")
        ttk.Button(folders, text="Browse...", command=self._choose_output).grid(
            row=1, column=2, padx=(8, 0)
        )

        options = ttk.LabelFrame(body, text="Options", style="Section.TLabelframe", padding=12)
        options.pack(fill="x", pady=(0, 10))
        ttk.Checkbutton(
            options,
            text="Include subfolders",
            variable=self.recursive_var,
            command=self._settings_changed,
        ).pack(side="left")
        ttk.Checkbutton(
            options,
            text="Replace existing cleaned copies",
            variable=self.replace_var,
            command=self._settings_changed,
        ).pack(side="left", padx=(24, 0))
        ttk.Label(
            options,
            text="Supported: .jpg, .jpeg, .png, .webp",
            background="#FFFFFF",
            foreground="#526675",
        ).pack(side="right")

        controls = ttk.Frame(body, style="App.TFrame")
        controls.pack(fill="x", pady=(0, 10))
        self.start_button = ttk.Button(
            controls,
            text="Remove metadata",
            style="Primary.TButton",
            command=self._start,
        )
        self.start_button.pack(side="left")
        self.stop_button = ttk.Button(
            controls,
            text="Stop after current image",
            command=self._stop,
            state="disabled",
        )
        self.stop_button.pack(side="left", padx=8)
        ttk.Button(controls, text="Open output folder", command=self._open_output).pack(side="right")

        status = ttk.Frame(body, style="App.TFrame")
        status.pack(fill="x", pady=(0, 8))
        ttk.Label(status, textvariable=self.file_var, style="Status.TLabel").pack(
            side="left", fill="x", expand=True
        )
        ttk.Label(status, textvariable=self.stage_var, style="Status.TLabel").pack(
            side="right", padx=(8, 0)
        )
        self.progress = ttk.Progressbar(body, variable=self.progress_var, maximum=100)
        self.progress.pack(fill="x", pady=(0, 8))

        log_frame = ttk.LabelFrame(body, text="Activity", style="Section.TLabelframe", padding=8)
        log_frame.pack(fill="both", expand=True)
        self.log = tk.Text(
            log_frame,
            height=12,
            wrap="word",
            state="disabled",
            font=("Consolas", 9),
            bg="#FFFFFF",
            fg="#25313C",
            relief="flat",
        )
        scrollbar = ttk.Scrollbar(log_frame, orient="vertical", command=self.log.yview)
        self.log.configure(yscrollcommand=scrollbar.set)
        self.log.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        self._append_log("Ready. Originals are never modified.")

    def _current_settings(self) -> AppSettings:
        return AppSettings(
            source_folder=self.source_var.get().strip(),
            output_folder=self.output_var.get().strip(),
            recursive=self.recursive_var.get(),
            replace_existing=self.replace_var.get(),
        )

    def _settings_changed(self):
        try:
            save_settings(self._current_settings())
        except OSError as exc:
            self._append_log(f"Could not save settings: {exc}")

    def _set_source(self, folder: Path):
        folder = folder.resolve()
        self.source_var.set(str(folder))
        self.output_var.set(str(suggested_output_folder(folder)))
        self.drop_zone.configure(text=str(folder))
        self.file_var.set("Ready to scan selected folder")
        self._settings_changed()

    def _choose_source(self):
        selected = filedialog.askdirectory(
            title="Choose the folder containing images",
            initialdir=self.source_var.get() or str(Path.home()),
        )
        if selected:
            self._set_source(Path(selected))

    def _folder_dropped(self, event):
        paths = self.root.tk.splitlist(event.data)
        if not paths:
            return
        folder = Path(paths[0])
        if folder.is_file():
            folder = folder.parent
        if folder.is_dir():
            self._set_source(folder)
        else:
            messagebox.showerror("Invalid folder", "The dropped path is not a folder.", parent=self.root)

    def _choose_output(self):
        selected = filedialog.askdirectory(
            title="Choose where cleaned copies should be saved",
            initialdir=self.output_var.get() or str(Path.home()),
        )
        if selected:
            self.output_var.set(str(Path(selected).resolve()))
            self._settings_changed()

    def _validate(self) -> tuple[Path, Path, list[Path]] | None:
        source_text = self.source_var.get().strip()
        output_text = self.output_var.get().strip()
        source = Path(source_text)
        if not source.is_dir():
            messagebox.showerror("Images folder unavailable", "Choose an existing images folder.", parent=self.root)
            return None
        if not output_text:
            messagebox.showerror("Output folder unavailable", "Choose an output folder.", parent=self.root)
            return None
        output = Path(output_text)

        source = source.resolve()
        output = output.resolve()
        if source == output:
            messagebox.showerror(
                "Separate output required",
                "The output folder must be different from the source folder.",
                parent=self.root,
            )
            return None

        files = discover_images(source, self.recursive_var.get(), output)
        if not files:
            messagebox.showinfo(
                "No supported images",
                "No JPEG, PNG, or WebP images were found in the selected folder.",
                parent=self.root,
            )
            return None
        self._settings_changed()
        return source, output, files

    def _start(self):
        if self.running:
            return
        validated = self._validate()
        if validated is None:
            return
        source, output, files = validated
        self.running = True
        self.stop_requested.clear()
        self.start_button.configure(state="disabled")
        self.stop_button.configure(state="normal")
        self.progress_var.set(0)
        self.stage_var.set("Starting")
        self._append_log(f"Found {len(files):,} supported image(s).")
        threading.Thread(
            target=self._worker,
            args=(source, output, files, self.replace_var.get()),
            daemon=True,
        ).start()

    def _worker(self, source: Path, output: Path, files: list[Path], replace_existing: bool):
        cleaned_count = 0
        skipped_count = 0
        errors = []
        removed_bytes = 0
        for index, path in enumerate(files, start=1):
            if self.stop_requested.is_set():
                break
            relative = path.relative_to(source)
            destination = output / relative
            self.events.put(
                {"type": "file", "name": str(relative), "index": index, "total": len(files)}
            )
            if destination.exists() and not replace_existing:
                skipped_count += 1
                self.events.put({"type": "log", "message": f"Skipped existing: {relative}"})
                continue
            try:
                result = clean_image_file(path, destination)
                cleaned_count += 1
                removed_bytes += result.removed_bytes
                self.events.put(
                    {
                        "type": "log",
                        "message": f"Cleaned {relative} ({result.removed_bytes:,} metadata byte(s) removed)",
                    }
                )
            except Exception as exc:
                errors.append((str(relative), str(exc)))
                self.events.put({"type": "log", "message": f"ERROR {relative}: {exc}"})

        stopped = self.stop_requested.is_set()
        self.events.put(
            {
                "type": "complete",
                "cleaned": cleaned_count,
                "skipped": skipped_count,
                "errors": errors,
                "removed_bytes": removed_bytes,
                "output": str(output),
                "stopped": stopped,
            }
        )

    def _stop(self):
        self.stop_requested.set()
        self.stop_button.configure(state="disabled")
        self.stage_var.set("Stopping")
        self._append_log("Stop requested. The app will stop after the current image.")

    def _open_output(self):
        output = Path(self.output_var.get().strip())
        try:
            output.mkdir(parents=True, exist_ok=True)
            os.startfile(output)
        except OSError as exc:
            messagebox.showerror("Could not open output folder", str(exc), parent=self.root)

    def _drain_events(self):
        try:
            while True:
                event = self.events.get_nowait()
                if event["type"] == "log":
                    self._append_log(event["message"])
                elif event["type"] == "file":
                    self.file_var.set(event["name"])
                    self.stage_var.set(f"{event['index']}/{event['total']}")
                    self.progress_var.set((event["index"] / event["total"]) * 100)
                elif event["type"] == "complete":
                    self.running = False
                    self.start_button.configure(state="normal")
                    self.stop_button.configure(state="disabled")
                    self.progress_var.set(100 if not event["stopped"] else self.progress_var.get())
                    self.stage_var.set("Stopped" if event["stopped"] else "Complete")
                    self.file_var.set(
                        f"{event['cleaned']:,} cleaned, {event['skipped']:,} skipped, "
                        f"{len(event['errors']):,} error(s)"
                    )
                    self._append_log(
                        f"{'Stopped' if event['stopped'] else 'Complete'}: "
                        f"{event['cleaned']:,} cleaned, {event['skipped']:,} skipped, "
                        f"{len(event['errors']):,} error(s), "
                        f"{event['removed_bytes']:,} metadata byte(s) removed."
                    )
                    if not event["stopped"]:
                        messagebox.showinfo(
                            APP_NAME,
                            (
                                f"Cleaned {event['cleaned']:,} image(s).\n"
                                f"Skipped {event['skipped']:,} existing file(s).\n"
                                f"Errors: {len(event['errors']):,}\n\n"
                                f"Clean copies:\n{event['output']}"
                            ),
                            parent=self.root,
                        )
                    if self.close_when_finished:
                        self.root.destroy()
                        return
        except queue.Empty:
            pass
        self.root.after(100, self._drain_events)

    def _append_log(self, message: str):
        timestamp = time.strftime("%H:%M:%S")
        self.log.configure(state="normal")
        self.log.insert("end", f"[{timestamp}] {message}\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def _on_close(self):
        if not self.running:
            self.root.destroy()
            return
        if messagebox.askyesno(
            "Cleaning in progress",
            "Stop after the current image and close when finished?",
            parent=self.root,
        ):
            self.close_when_finished = True
            self._stop()


def main() -> int:
    root_class = TkinterDnD.Tk if TkinterDnD else tk.Tk
    root = root_class()
    ImageMetadataCleanerApp(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
