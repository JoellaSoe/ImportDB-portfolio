"""Desktop application for guided Seller Central Policy Compliance exports."""

from __future__ import annotations

import contextlib
import json
import os
import queue
import shutil
import sys
import threading
import time
import tkinter as tk
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
except ImportError:  # The Browse button remains fully functional.
    DND_FILES = None
    TkinterDnD = None

from policy_compliance_report import (
    InventoryFileError,
    create_compliance_workbook,
    read_inventory_csv,
)
from scrape_policy_compliance import (
    MARKETPLACES,
    NA_MARKETPLACE_CODES,
    authentication_required,
    build_driver,
    current_marketplace_name,
    default_profile_dir,
    marketplace_name_matches,
    marketplace_picker_required,
    marketplace_url,
    scrape_marketplace,
    switch_marketplace,
    verify_marketplace_selection,
    verify_policy_page,
    write_exports,
)


APP_NAME = "Policy Compliance Collector"
APP_VERSION = "1.1.2"
SETTINGS_FILENAME = "settings.json"
MARKETPLACE_SELECTION_ATTEMPTS = 3


def bundled_resource(*parts: str) -> Path:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
    return base.joinpath(*parts)


def app_data_dir() -> Path:
    base = os.environ.get("APPDATA") or os.environ.get("LOCALAPPDATA")
    return Path(base) / "Importtoys" / "PolicyComplianceCollector" if base else Path.home() / ".importtoys" / "policy-compliance-collector"


def default_output_dir() -> Path:
    documents = Path.home() / "Documents"
    base = documents if documents.exists() else Path.home()
    return base / "Policy Compliance Exports"


def marketplace_batches(marketplaces: list[dict]) -> list[tuple[str, dict, list[dict]]]:
    eu_marketplaces = [item for item in marketplaces if item["code"] not in NA_MARKETPLACE_CODES]
    na_marketplaces = [item for item in marketplaces if item["code"] in NA_MARKETPLACE_CODES]
    by_code = {item["code"]: item for item in MARKETPLACES}
    batches = []
    if eu_marketplaces:
        batches.append(("Europe", by_code["DE"], eu_marketplaces))
    if na_marketplaces:
        batches.append(("North America", by_code["US"], na_marketplaces))
    return batches


def open_marketplace_policy_page(driver, region_entry: dict, marketplace: dict) -> str:
    switch_marketplace(driver, marketplace)
    return open_selected_marketplace_policy_page(driver, region_entry, marketplace)


def open_selected_marketplace_policy_page(driver, region_entry: dict, marketplace: dict) -> str:
    policy_url = marketplace_url(region_entry)
    driver.get(policy_url)
    verify_policy_page(driver)
    selected = verify_marketplace_selection(driver, marketplace)
    if selected:
        print(f"[{marketplace['code']}] Confirmed Seller Central marketplace: {selected}")
    return policy_url


def wait_for_manual_marketplace_selection(
    driver,
    marketplace: dict,
    stop_event: threading.Event,
    poll_interval: float = 1.0,
) -> str:
    while not stop_event.is_set():
        if not driver.window_handles:
            raise RuntimeError("The Seller Central Chrome window was closed")
        try:
            selected = current_marketplace_name(driver, timeout=2)
        except Exception:
            selected = ""
        if marketplace_name_matches(selected, marketplace):
            return selected
        time.sleep(poll_interval)
    return ""


@dataclass
class AppSettings:
    output_dir: str = field(default_factory=lambda: str(default_output_dir()))
    inventory_file: str = ""
    selected_marketplaces: list[str] = field(default_factory=lambda: ["DE"])


def load_settings(path: Path | None = None) -> AppSettings:
    settings_path = path or app_data_dir() / SETTINGS_FILENAME
    if not settings_path.is_file():
        return AppSettings()
    try:
        payload = json.loads(settings_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return AppSettings()
    valid_codes = {marketplace["code"] for marketplace in MARKETPLACES}
    selected = [code for code in payload.get("selected_marketplaces", []) if code in valid_codes]
    return AppSettings(
        output_dir=str(payload.get("output_dir") or default_output_dir()),
        inventory_file=str(payload.get("inventory_file") or ""),
        selected_marketplaces=selected or ["DE"],
    )


def save_settings(settings: AppSettings, path: Path | None = None) -> Path:
    settings_path = path or app_data_dir() / SETTINGS_FILENAME
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = settings_path.with_suffix(".tmp")
    temporary.write_text(json.dumps(asdict(settings), indent=2), encoding="utf-8")
    temporary.replace(settings_path)
    return settings_path


def load_latest_rows(output_dir: Path, marketplace_codes: list[str]) -> list[dict]:
    rows = []
    missing = []
    for code in marketplace_codes:
        path = output_dir / f"policy_compliance_{code}_latest.json"
        if not path.is_file():
            missing.append(code)
            continue
        payload = json.loads(path.read_text(encoding="utf-8"))
        rows.extend(payload.get("rows", []))
    if missing:
        raise FileNotFoundError("No saved scrape is available for: " + ", ".join(missing))
    if not rows:
        raise ValueError("The selected saved scrapes contain no policy rows")
    return rows


def build_report_from_rows(
    rows: list[dict],
    inventory_file: Path,
    output_dir: Path,
) -> tuple[Path, str | None]:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    output_path = output_dir / f"policy_compliance_inventory_{stamp}.xlsx"
    output_path, warning = create_compliance_workbook(
        rows,
        inventory_file,
        output_path,
        create_native_pivot=True,
    )
    latest = output_dir / "policy_compliance_inventory_latest.xlsx"
    shutil.copy2(output_path, latest)
    return output_path, warning


class QueueWriter:
    def __init__(self, callback):
        self.callback = callback
        self.pending = ""

    def write(self, value):
        self.pending += str(value)
        while "\n" in self.pending:
            line, self.pending = self.pending.split("\n", 1)
            if line.strip():
                self.callback(line.rstrip())
        return len(value)

    def flush(self):
        if self.pending.strip():
            self.callback(self.pending.rstrip())
        self.pending = ""


class PolicyComplianceApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.settings = load_settings()
        self.events: queue.Queue[dict] = queue.Queue()
        self.stop_after_current = threading.Event()
        self.running = False
        self.close_when_finished = False
        self.marketplace_vars: dict[str, tk.BooleanVar] = {}

        self.output_var = tk.StringVar(value=self.settings.output_dir)
        self.inventory_var = tk.StringVar(value=self.settings.inventory_file)
        self.stage_var = tk.StringVar(value="Ready")
        self.country_var = tk.StringVar(value="Ready for automatic country switching")
        self.progress_var = tk.DoubleVar(value=0)

        self._configure_root()
        self._build_ui()
        self._refresh_inventory_status()
        self.root.after(100, self._drain_events)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _configure_root(self):
        self.root.title(f"{APP_NAME} {APP_VERSION}")
        icon_path = bundled_resource("assets", "policy_compliance_scraper.ico")
        if icon_path.is_file():
            with contextlib.suppress(tk.TclError, OSError):
                self.root.iconbitmap(default=str(icon_path))
        self.root.geometry("1080x820")
        self.root.minsize(920, 720)
        self.root.configure(bg="#F5F7F8")
        style = ttk.Style(self.root)
        if "vista" in style.theme_names():
            style.theme_use("vista")
        style.configure("App.TFrame", background="#F5F7F8")
        style.configure("Header.TLabel", background="#0F6B68", foreground="white", font=("Segoe UI", 18, "bold"), padding=(18, 14))
        style.configure("Subheader.TLabel", background="#0F6B68", foreground="#D8F3F1", font=("Segoe UI", 9), padding=(18, 0, 18, 14))
        style.configure("Section.TLabelframe", background="#FFFFFF", borderwidth=1, relief="solid")
        style.configure("Section.TLabelframe.Label", background="#FFFFFF", foreground="#18324A", font=("Segoe UI", 10, "bold"))
        style.configure("Primary.TButton", font=("Segoe UI", 10, "bold"), padding=(12, 8))
        style.configure("Confirm.TButton", font=("Segoe UI", 11, "bold"), padding=(16, 10))
        style.configure("Status.TLabel", background="#EDF4F7", foreground="#18324A", font=("Segoe UI", 10, "bold"), padding=(12, 8))

    def _build_ui(self):
        container = ttk.Frame(self.root, style="App.TFrame")
        container.pack(fill="both", expand=True)

        ttk.Label(container, text="Policy Compliance Collector", style="Header.TLabel").pack(fill="x")
        ttk.Label(
            container,
            text="Guided Seller Central collection with inventory matching and Excel reporting",
            style="Subheader.TLabel",
        ).pack(fill="x")

        body = ttk.Frame(container, style="App.TFrame", padding=16)
        body.pack(fill="both", expand=True)

        instructions = ttk.LabelFrame(body, text="Workflow", style="Section.TLabelframe", padding=12)
        instructions.pack(fill="x", pady=(0, 10))
        workflow = (
            "1. Choose an output folder, drop in the newest inventory CSV, and select countries.\n"
            "2. Start automatic collection. Sign in only when Seller Central asks; the app detects when login is complete.\n"
            "3. Countries switch automatically. North American countries open the United States region first and may require a separate login."
        )
        ttk.Label(instructions, text=workflow, justify="left", wraplength=1000, background="#FFFFFF").pack(anchor="w")

        files = ttk.LabelFrame(body, text="Files", style="Section.TLabelframe", padding=12)
        files.pack(fill="x", pady=(0, 10))
        files.columnconfigure(1, weight=1)
        ttk.Label(files, text="Save exports to", background="#FFFFFF").grid(row=0, column=0, sticky="w", padx=(0, 10), pady=(0, 8))
        ttk.Entry(files, textvariable=self.output_var).grid(row=0, column=1, sticky="ew", pady=(0, 8))
        ttk.Button(files, text="Browse...", command=self._choose_output).grid(row=0, column=2, padx=(8, 0), pady=(0, 8))

        ttk.Label(files, text="Inventory CSV", background="#FFFFFF").grid(row=1, column=0, sticky="w", padx=(0, 10))
        self.drop_zone = tk.Label(
            files,
            text="Drop the newest Voorraad CSV here, or click to browse",
            bg="#EDF4F7",
            fg="#18324A",
            relief="groove",
            borderwidth=1,
            padx=12,
            pady=12,
            cursor="hand2",
            anchor="w",
        )
        self.drop_zone.grid(row=1, column=1, sticky="ew")
        self.drop_zone.bind("<Button-1>", lambda _event: self._choose_inventory())
        ttk.Button(files, text="Browse...", command=self._choose_inventory).grid(row=1, column=2, padx=(8, 0))
        self.inventory_status = ttk.Label(files, text="", background="#FFFFFF")
        self.inventory_status.grid(row=2, column=1, sticky="w", pady=(6, 0))
        if DND_FILES and hasattr(self.drop_zone, "drop_target_register"):
            self.drop_zone.drop_target_register(DND_FILES)
            self.drop_zone.dnd_bind("<<Drop>>", self._inventory_dropped)

        marketplaces = ttk.LabelFrame(body, text="Countries", style="Section.TLabelframe", padding=12)
        marketplaces.pack(fill="x", pady=(0, 10))
        selected = set(self.settings.selected_marketplaces)
        for index, marketplace in enumerate(MARKETPLACES):
            variable = tk.BooleanVar(value=marketplace["code"] in selected)
            self.marketplace_vars[marketplace["code"]] = variable
            ttk.Checkbutton(
                marketplaces,
                text=f"{marketplace['country']} ({marketplace['code']})",
                variable=variable,
                command=self._settings_changed,
            ).grid(row=index // 4, column=index % 4, sticky="w", padx=(0, 20), pady=3)
        for column in range(4):
            marketplaces.columnconfigure(column, weight=1)

        controls = ttk.Frame(body, style="App.TFrame")
        controls.pack(fill="x", pady=(0, 10))
        self.start_button = ttk.Button(controls, text="Start automatic collection", style="Primary.TButton", command=self._start_scrape)
        self.start_button.pack(side="left")
        self.stop_button = ttk.Button(controls, text="Stop after current country", command=self._stop_scrape, state="disabled")
        self.stop_button.pack(side="left", padx=8)
        self.rebuild_button = ttk.Button(controls, text="Build Excel from saved results", command=self._rebuild_report)
        self.rebuild_button.pack(side="right")
        ttk.Button(controls, text="Open output folder", command=self._open_output).pack(side="right", padx=8)

        status = ttk.Frame(body, style="App.TFrame")
        status.pack(fill="x", pady=(0, 8))
        ttk.Label(status, textvariable=self.country_var, style="Status.TLabel").pack(side="left", fill="x", expand=True)
        ttk.Label(status, textvariable=self.stage_var, style="Status.TLabel").pack(side="right", padx=(8, 0))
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
        self._append_log("Ready. Settings are saved automatically on this computer.")

    def _selected_codes(self) -> list[str]:
        return [marketplace["code"] for marketplace in MARKETPLACES if self.marketplace_vars[marketplace["code"]].get()]

    def _current_settings(self) -> AppSettings:
        return AppSettings(
            output_dir=self.output_var.get().strip(),
            inventory_file=self.inventory_var.get().strip(),
            selected_marketplaces=self._selected_codes(),
        )

    def _settings_changed(self):
        try:
            save_settings(self._current_settings())
        except OSError as exc:
            self._append_log(f"Could not save settings: {exc}")

    def _choose_output(self):
        selected = filedialog.askdirectory(initialdir=self.output_var.get() or str(default_output_dir()))
        if selected:
            self.output_var.set(selected)
            self._settings_changed()

    def _choose_inventory(self):
        selected = filedialog.askopenfilename(
            title="Select the newest inventory export",
            filetypes=[("CSV files", "*.csv"), ("All files", "*.*")],
            initialdir=str(Path(self.inventory_var.get()).parent) if self.inventory_var.get() else str(Path.home()),
        )
        if selected:
            self._set_inventory_file(Path(selected))

    def _inventory_dropped(self, event):
        paths = self.root.tk.splitlist(event.data)
        if paths:
            self._set_inventory_file(Path(paths[0]))

    def _set_inventory_file(self, path: Path):
        try:
            rows, _headers = read_inventory_csv(path)
        except InventoryFileError as exc:
            messagebox.showerror("Invalid inventory CSV", str(exc), parent=self.root)
            return
        self.inventory_var.set(str(path.resolve()))
        self.inventory_status.configure(text=f"{path.name} - {len(rows):,} ASIN rows", foreground="#0F6B68")
        self.drop_zone.configure(text=path.name)
        self._settings_changed()
        self._append_log(f"Inventory source updated: {path}")

    def _refresh_inventory_status(self):
        value = self.inventory_var.get().strip()
        if not value:
            self.inventory_status.configure(text="No inventory CSV selected", foreground="#9C2F2F")
            return
        try:
            rows, _headers = read_inventory_csv(Path(value))
        except InventoryFileError as exc:
            self.inventory_status.configure(text=str(exc), foreground="#9C2F2F")
            return
        self.drop_zone.configure(text=Path(value).name)
        self.inventory_status.configure(text=f"{len(rows):,} ASIN rows ready", foreground="#0F6B68")

    def _validate_inputs(self) -> tuple[Path, Path, list[dict]] | None:
        codes = self._selected_codes()
        if not codes:
            messagebox.showwarning("Select countries", "Select at least one country to continue.", parent=self.root)
            return None
        output_dir = Path(self.output_var.get().strip())
        try:
            output_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            messagebox.showerror("Output folder unavailable", str(exc), parent=self.root)
            return None
        inventory_file = Path(self.inventory_var.get().strip())
        try:
            read_inventory_csv(inventory_file)
        except InventoryFileError as exc:
            messagebox.showerror("Inventory CSV unavailable", str(exc), parent=self.root)
            return None
        selected = [marketplace for marketplace in MARKETPLACES if marketplace["code"] in codes]
        self._settings_changed()
        return output_dir, inventory_file, selected

    def _start_scrape(self):
        if self.running:
            return
        inputs = self._validate_inputs()
        if inputs is None:
            return
        output_dir, inventory_file, marketplaces = inputs
        self.running = True
        self.stop_after_current.clear()
        self.start_button.configure(state="disabled")
        self.rebuild_button.configure(state="disabled")
        self.stop_button.configure(state="normal")
        self.progress_var.set(0)
        worker = threading.Thread(
            target=self._scrape_worker,
            args=(output_dir, inventory_file, marketplaces),
            daemon=True,
        )
        worker.start()

    def _emit(self, event_type: str, **payload):
        self.events.put({"type": event_type, **payload})

    def _worker_log(self, message: str):
        self._emit("log", message=message)

    def _wait_for_region_session(self, driver, region: str, entry: dict) -> bool:
        target_url = marketplace_url(entry)
        self._emit("region_opening", region=region, entry=entry)
        driver.get(target_url)
        state = None
        last_navigation = 0.0

        while not self.stop_after_current.is_set():
            if not driver.window_handles:
                raise RuntimeError("The Seller Central Chrome window was closed")
            if authentication_required(driver):
                next_state = "login"
            elif marketplace_picker_required(driver):
                next_state = "picker"
            else:
                try:
                    verify_policy_page(driver)
                    self._emit("region_ready", region=region)
                    return True
                except RuntimeError:
                    next_state = "navigate"

            if next_state != state:
                state = next_state
                if state == "login":
                    self._worker_log(f"Waiting for the {region} Seller Central login to finish in Chrome...")
                    self._emit(
                        "action_required",
                        title=f"{region} Seller Central sign-in required",
                        message=(
                            f"Complete the {region} Seller Central sign-in in the open Chrome window. "
                            "Collection will resume automatically."
                        ),
                    )
                elif state == "picker":
                    self._worker_log("Finish Amazon's account/country picker in Chrome; collection resumes automatically.")
                    self._emit(
                        "action_required",
                        title="Seller Central country selection required",
                        message=(
                            "Finish Amazon's account/country picker in the open Chrome window. "
                            "Collection will resume automatically."
                        ),
                    )

            if state == "navigate" and time.monotonic() - last_navigation >= 5:
                self._worker_log(f"Opening the {region} Policy Compliance page...")
                driver.get(target_url)
                last_navigation = time.monotonic()
            time.sleep(1)
        return False

    def _scrape_worker(self, output_dir: Path, inventory_file: Path, marketplaces: list[dict]):
        driver = None
        all_rows = []
        errors = []
        writer = QueueWriter(self._worker_log)
        try:
            with contextlib.redirect_stdout(writer), contextlib.redirect_stderr(writer):
                self._worker_log("Opening Chrome with a private persistent Seller Central profile...")
                driver = build_driver(default_profile_dir(), False)
                index = 0
                for region, entry, region_marketplaces in marketplace_batches(marketplaces):
                    if self.stop_after_current.is_set():
                        break
                    if not self._wait_for_region_session(driver, region, entry):
                        break

                    for marketplace in region_marketplaces:
                        index += 1
                        self._emit("switching", marketplace=marketplace, index=index, total=len(marketplaces))
                        try:
                            selected_automatically = False
                            last_switch_error = None
                            for attempt in range(1, MARKETPLACE_SELECTION_ATTEMPTS + 1):
                                try:
                                    open_marketplace_policy_page(driver, entry, marketplace)
                                    selected_automatically = True
                                    break
                                except Exception as exc:
                                    last_switch_error = exc
                                    self._worker_log(
                                        f"[{marketplace['code']}] Automatic selection attempt "
                                        f"{attempt}/{MARKETPLACE_SELECTION_ATTEMPTS} failed: {exc}"
                                    )
                                    if attempt < MARKETPLACE_SELECTION_ATTEMPTS:
                                        time.sleep(2)

                            if not selected_automatically:
                                self._emit(
                                    "manual_marketplace",
                                    marketplace=marketplace,
                                    error=str(last_switch_error or "Automatic selection failed"),
                                    attempts=MARKETPLACE_SELECTION_ATTEMPTS,
                                )
                                selected = wait_for_manual_marketplace_selection(
                                    driver,
                                    marketplace,
                                    self.stop_after_current,
                                )
                                if not selected:
                                    break
                                self._worker_log(
                                    f"[{marketplace['code']}] Manual marketplace selection detected: {selected}"
                                )
                                open_selected_marketplace_policy_page(driver, entry, marketplace)

                            self._emit("scraping", marketplace=marketplace, index=index, total=len(marketplaces))
                            rows = scrape_marketplace(
                                driver,
                                marketplace,
                                max_pages=500,
                                navigate=False,
                            )
                            write_exports(output_dir, rows, [], [marketplace["code"]])
                            all_rows.extend(rows)
                            self._emit("country_complete", marketplace=marketplace, rows=len(rows), index=index, total=len(marketplaces))
                        except Exception as exc:
                            errors.append({"code": marketplace["code"], "error": str(exc)})
                            self._worker_log(f"[{marketplace['code']}] Failed: {exc}")
                        if self.stop_after_current.is_set():
                            break

                if all_rows:
                    completed_codes = sorted({row.get("code", "") for row in all_rows if row.get("code")})
                    write_exports(output_dir, all_rows, errors, completed_codes)
                    self._emit("building_report")
                    workbook, warning = build_report_from_rows(all_rows, inventory_file, output_dir)
                    if warning:
                        self._worker_log(warning)
                    self._emit("complete", rows=len(all_rows), workbook=str(workbook), errors=errors)
                elif self.stop_after_current.is_set():
                    self._emit("stopped")
                else:
                    raise RuntimeError("No policy rows were collected")
        except Exception as exc:
            self._emit("error", message=str(exc))
        finally:
            writer.flush()
            if driver is not None:
                try:
                    driver.quit()
                except Exception:
                    pass
            self._emit("worker_finished")

    def _stop_scrape(self):
        self.stop_after_current.set()
        self.stop_button.configure(state="disabled")
        self._append_log("Stop requested. The browser will close after the current country finishes.")

    def _rebuild_report(self):
        if self.running:
            return
        inputs = self._validate_inputs()
        if inputs is None:
            return
        output_dir, inventory_file, marketplaces = inputs
        codes = [marketplace["code"] for marketplace in marketplaces]
        self.running = True
        self.start_button.configure(state="disabled")
        self.rebuild_button.configure(state="disabled")
        self.stage_var.set("Building Excel")
        self.progress.configure(mode="indeterminate")
        self.progress.start(12)

        def worker():
            try:
                rows = load_latest_rows(output_dir, codes)
                workbook, warning = build_report_from_rows(rows, inventory_file, output_dir)
                if warning:
                    self._emit("log", message=warning)
                self._emit("complete", rows=len(rows), workbook=str(workbook), errors=[])
            except Exception as exc:
                self._emit("error", message=str(exc))
            finally:
                self._emit("worker_finished")

        threading.Thread(target=worker, daemon=True).start()

    def _open_output(self):
        path = Path(self.output_var.get().strip())
        path.mkdir(parents=True, exist_ok=True)
        try:
            os.startfile(path)
        except OSError as exc:
            messagebox.showerror("Could not open folder", str(exc), parent=self.root)

    def _notify_user_action_required(self, title: str, message: str):
        self.root.bell()
        try:
            self.root.deiconify()
            self.root.lift()
            self.root.attributes("-topmost", True)
            messagebox.showwarning(title, message, parent=self.root)
        finally:
            try:
                self.root.attributes("-topmost", False)
            except tk.TclError:
                pass

    def _drain_events(self):
        try:
            while True:
                event = self.events.get_nowait()
                event_type = event["type"]
                if event_type == "log":
                    self._append_log(event["message"])
                elif event_type == "region_opening":
                    self.country_var.set(f"Opening {event['region']} Seller Central")
                    self.stage_var.set("Checking session")
                    self.progress.configure(mode="determinate")
                elif event_type == "action_required":
                    self.stage_var.set("User action needed")
                    self._append_log(event["message"])
                    self._notify_user_action_required(event["title"], event["message"])
                elif event_type == "region_ready":
                    self.country_var.set(f"{event['region']} session ready")
                    self.stage_var.set("Switching countries")
                elif event_type == "switching":
                    marketplace = event["marketplace"]
                    self.country_var.set(f"Switching automatically to {marketplace['country']} ({marketplace['code']})")
                    self.stage_var.set(f"Switching {event['index']}/{event['total']}")
                    self.progress.configure(mode="determinate")
                    self.progress_var.set(((event["index"] - 1) / event["total"]) * 100)
                elif event_type == "scraping":
                    marketplace = event["marketplace"]
                    self.country_var.set(f"Scraping {marketplace['country']} ({marketplace['code']})")
                    self.stage_var.set("Scraping")
                    self.progress.configure(mode="indeterminate")
                    self.progress.start(12)
                elif event_type == "manual_marketplace":
                    marketplace = event["marketplace"]
                    self.progress.stop()
                    self.progress.configure(mode="determinate")
                    self.country_var.set(
                        f"Select {marketplace['country']} ({marketplace['code']}) in Chrome"
                    )
                    self.stage_var.set("Manual country selection needed")
                    self._append_log(
                        f"{marketplace['country']}: automatic selection failed "
                        f"{event['attempts']} times. "
                        "Select this country in the open Chrome window; collection will resume automatically."
                    )
                    self._notify_user_action_required(
                        f"Select {marketplace['country']} in Seller Central",
                        (
                            f"Automatic selection of {marketplace['country']} failed "
                            f"{event['attempts']} times. "
                            "Select it in the open Chrome window; collection will resume automatically."
                        ),
                    )
                elif event_type == "country_complete":
                    self.progress.stop()
                    self.progress.configure(mode="determinate")
                    self.progress_var.set((event["index"] / event["total"]) * 100)
                    self._append_log(f"{event['marketplace']['country']}: saved {event['rows']:,} rows.")
                elif event_type == "building_report":
                    self.country_var.set("All selected countries completed")
                    self.stage_var.set("Building Excel")
                    self.progress.configure(mode="indeterminate")
                    self.progress.start(12)
                elif event_type == "complete":
                    self.progress.stop()
                    self.progress.configure(mode="determinate")
                    self.progress_var.set(100)
                    self.stage_var.set("Complete")
                    self.country_var.set(f"Saved {event['rows']:,} policy rows")
                    self._append_log(f"Excel report: {event['workbook']}")
                    if event.get("errors"):
                        self._append_log(f"Completed with {len(event['errors'])} country error(s).")
                    messagebox.showinfo(
                        "Export complete",
                        f"Saved {event['rows']:,} policy rows.\n\nExcel report:\n{event['workbook']}",
                        parent=self.root,
                    )
                elif event_type == "stopped":
                    self.stage_var.set("Stopped")
                    self.country_var.set("Run stopped")
                elif event_type == "error":
                    self.progress.stop()
                    self.stage_var.set("Failed")
                    self.country_var.set("The run did not complete")
                    self._append_log(f"ERROR: {event['message']}")
                    messagebox.showerror("Policy Compliance Collector", event["message"], parent=self.root)
                elif event_type == "worker_finished":
                    self.running = False
                    self.stop_button.configure(state="disabled")
                    self.start_button.configure(state="normal")
                    self.rebuild_button.configure(state="normal")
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
            "Stop after current country?",
            "A run is active. Stop after the current country and close the app?",
            parent=self.root,
        ):
            self.close_when_finished = True
            self._stop_scrape()


def main() -> int:
    root_class = TkinterDnD.Tk if TkinterDnD else tk.Tk
    root = root_class()
    PolicyComplianceApp(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
