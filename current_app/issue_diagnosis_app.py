"""Desktop worker for diagnosing untouched incoming issues with Chrome."""

from __future__ import annotations

import os
import queue
import sys
import threading
import time
from pathlib import Path
from tkinter import messagebox
import tkinter as tk
from tkinter import ttk

import mysql.connector
from dotenv import load_dotenv
from openai import OpenAI


def _load_desktop_env():
    candidates = [
        Path.cwd() / ".env",
        Path(sys.executable).resolve().parent / ".env",
        Path(sys.executable).resolve().parent.parent / ".env",
        Path(__file__).resolve().parents[1] / ".env",
    ]
    for candidate in candidates:
        if candidate.exists():
            load_dotenv(candidate, override=False)


_load_desktop_env()

from issue_diagnosis import (  # noqa: E402
    MODEL,
    complete_diagnosis,
    db_config_from_env,
    diagnose_evidence,
    fail_diagnosis,
    load_issue_evidence,
    start_manual_diagnosis,
)
from issue_diagnosis_browser import (  # noqa: E402
    build_diagnosis_driver,
    collect_browser_evidence,
)


APP_NAME = "Importtoys Issue Diagnosis Worker"
APP_VERSION = "1.3.2"


def parse_issue_id(value: str) -> int:
    try:
        issue_id = int(str(value).strip())
    except (TypeError, ValueError):
        raise ValueError("Enter a numeric issue ID.") from None
    if issue_id <= 0:
        raise ValueError("Issue ID must be greater than zero.")
    return issue_id


def database_target_label(config: dict) -> str:
    host = str(config.get("host") or "")
    port = int(config.get("port") or 3306)
    if host.casefold() in {"127.0.0.1", "localhost", "::1"}:
        return f"local SSH tunnel at {host}:{port}"
    return f"database at {host}:{port}"


def packaged_database_smoke_test() -> int:
    connection = None
    try:
        connection = mysql.connector.connect(**db_config_from_env())
        cursor = connection.cursor()
        try:
            cursor.execute("SELECT 1")
            cursor.fetchone()
        finally:
            cursor.close()
        return 0
    except Exception:
        return 1
    finally:
        if connection is not None:
            connection.close()


class IssueDiagnosisApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.events: queue.Queue[dict] = queue.Queue()
        self.stop_event = threading.Event()
        self.running = False
        self.driver = None

        self.api_key_var = tk.StringVar(value=os.getenv("OPENAI_API_KEY", ""))
        self.issue_id_var = tk.StringVar()
        self.status_var = tk.StringVar(value="Ready")

        self._build_ui()
        self.root.after(100, self._drain_events)
        self.root.protocol("WM_DELETE_WINDOW", self._close)

    def _build_ui(self):
        self.root.title(f"{APP_NAME} {APP_VERSION}")
        self.root.geometry("900x650")
        self.root.minsize(760, 520)

        outer = ttk.Frame(self.root, padding=14)
        outer.pack(fill="both", expand=True)

        ttk.Label(
            outer,
            text=APP_NAME,
            font=("Segoe UI", 16, "bold"),
        ).pack(anchor="w")
        ttk.Label(
            outer,
            text=(
                "Enter one issue ID to diagnose. Seller Central and customer-facing "
                "Amazon pages are inspected in your persistent Chrome profile."
            ),
            wraplength=840,
        ).pack(anchor="w", pady=(2, 14))

        settings = ttk.LabelFrame(outer, text="Worker settings", padding=10)
        settings.pack(fill="x")
        settings.columnconfigure(1, weight=1)

        ttk.Label(settings, text="OpenAI API key").grid(row=0, column=0, sticky="w")
        ttk.Entry(
            settings,
            textvariable=self.api_key_var,
            show="•",
        ).grid(row=0, column=1, sticky="ew", padx=(10, 0))
        ttk.Label(settings, text="Issue ID").grid(
            row=1, column=0, sticky="w", pady=(8, 0)
        )
        issue_entry = ttk.Entry(
            settings,
            textvariable=self.issue_id_var,
            width=18,
        )
        issue_entry.grid(row=1, column=1, sticky="w", padx=(10, 0), pady=(8, 0))
        issue_entry.bind("<Return>", lambda _event: self._start())
        ttk.Label(
            settings,
            text=(
                "Database and Amazon login secrets are not stored by this app. "
                "They are loaded from your environment/.env; the OpenAI key is never saved."
            ),
            foreground="#666666",
            wraplength=800,
        ).grid(row=2, column=0, columnspan=2, sticky="w", pady=(8, 0))

        controls = ttk.Frame(outer)
        controls.pack(fill="x", pady=12)
        self.start_button = ttk.Button(
            controls,
            text="Diagnose issue",
            command=self._start,
        )
        self.start_button.pack(side="left")
        self.stop_button = ttk.Button(
            controls,
            text="Stop after current step",
            command=self._stop,
            state="disabled",
        )
        self.stop_button.pack(side="left", padx=(8, 0))
        ttk.Label(controls, textvariable=self.status_var).pack(side="right")

        log_frame = ttk.LabelFrame(outer, text="Activity", padding=8)
        log_frame.pack(fill="both", expand=True)
        scrollbar = ttk.Scrollbar(log_frame)
        scrollbar.pack(side="right", fill="y")
        self.log = tk.Text(
            log_frame,
            wrap="word",
            state="disabled",
            yscrollcommand=scrollbar.set,
            font=("Consolas", 10),
        )
        self.log.pack(side="left", fill="both", expand=True)
        scrollbar.configure(command=self.log.yview)
        self._log(
            "Ready. Enter an issue ID; nothing runs until Diagnose issue is clicked."
        )

    def _log(self, message: str):
        stamp = time.strftime("%H:%M:%S")
        self.log.configure(state="normal")
        self.log.insert("end", f"[{stamp}] {message}\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def _emit(self, event_type: str, **values):
        self.events.put({"type": event_type, **values})

    def _start(self):
        if self.running:
            return
        api_key = self.api_key_var.get().strip()
        if not api_key:
            messagebox.showerror(
                APP_NAME,
                "Enter an OpenAI API key or configure OPENAI_API_KEY.",
                parent=self.root,
            )
            return
        try:
            db_config_from_env()
            issue_id = parse_issue_id(self.issue_id_var.get())
        except Exception as exc:
            messagebox.showerror(APP_NAME, str(exc), parent=self.root)
            return
        if not messagebox.askyesno(
            f"Diagnose issue {issue_id}",
            (
                f"The tool will diagnose issue {issue_id}, even if it is not new. "
                "It will open Seller Central and customer-facing Amazon pages in "
                "Chrome, then send relevant rendered page text and screenshots to "
                "OpenAI.\n\n"
                "It writes only the diagnosis, suggested priority, and an empty next "
                "action. It does not change Amazon listings.\n\nStart diagnosis?"
            ),
            parent=self.root,
        ):
            return

        self.running = True
        self.stop_event.clear()
        self.start_button.configure(state="disabled")
        self.stop_button.configure(state="normal")
        self.status_var.set(f"Starting issue {issue_id}")
        self._log(f"Manual diagnosis requested for issue {issue_id}.")
        threading.Thread(
            target=self._worker,
            args=(api_key, issue_id),
            daemon=True,
        ).start()

    def _stop(self):
        self.stop_event.set()
        self.stop_button.configure(state="disabled")
        self.status_var.set("Stopping safely")
        self._log("Stop requested. No diagnosis will be saved after human activity or interruption.")

    def _worker(self, api_key: str, issue_id: int):
        client = OpenAI(api_key=api_key)
        connection = None
        job = None
        failed = False
        try:
            db_config = db_config_from_env()
            self._emit(
                "log",
                message=f"Connecting through {database_target_label(db_config)}.",
            )
            connection = mysql.connector.connect(**db_config)
            job = start_manual_diagnosis(connection, issue_id)
            self._emit("diagnosing", issue_id=issue_id)
            evidence = load_issue_evidence(connection, issue_id)
            if self.driver is None:
                self._emit(
                    "log",
                    message="Opening Chrome with the shared persistent Seller Central profile.",
                )
                self.driver = build_diagnosis_driver()
            evidence, screenshots = collect_browser_evidence(
                self.driver,
                client,
                evidence,
                self.stop_event.is_set,
                self._emit,
            )
            if self.stop_event.is_set():
                raise RuntimeError("Diagnosis stopped by user before AI analysis")
            self._emit(
                "log",
                message=f"Issue {issue_id}: asking AI to diagnose the browser evidence.",
            )
            result = diagnose_evidence(
                evidence,
                client=client,
                model=MODEL,
                browser_images=screenshots[:8],
            )
            saved = complete_diagnosis(connection, job, result, model=MODEL)
            if saved:
                self._emit(
                    "completed",
                    issue_id=issue_id,
                    summary=result.diagnosis_summary,
                )
            else:
                self._emit(
                    "log",
                    message=(
                        f"Issue {issue_id}: diagnosis discarded because the issue "
                        "changed while the tool was investigating."
                    ),
                )
        except Exception as exc:
            failed = True
            if connection is not None and job:
                try:
                    fail_diagnosis(connection, job, exc)
                except Exception:
                    pass
            self._emit("error", message=str(exc), stopped=self.stop_event.is_set())
        finally:
            if connection is not None:
                try:
                    connection.close()
                except Exception:
                    pass
            if self.driver is not None and not failed:
                try:
                    self.driver.quit()
                except Exception:
                    pass
                self.driver = None
            elif self.driver is not None:
                self._emit(
                    "log",
                    message=(
                        "Chrome was left open at the failure point for inspection "
                        "and will be reused if you retry."
                    ),
                )
            self._emit("finished")

    def _drain_events(self):
        try:
            while True:
                event = self.events.get_nowait()
                event_type = event["type"]
                if event_type == "log":
                    self._log(event["message"])
                elif event_type == "diagnosing":
                    issue_id = event["issue_id"]
                    self.status_var.set(f"Diagnosing issue {issue_id}")
                    self._log(f"Loaded issue {issue_id} for diagnosis.")
                elif event_type == "action_required":
                    self.status_var.set("Your activity is required in Chrome")
                    self._log(event["message"])
                    self._notify(event["title"], event["message"], warning=True)
                elif event_type == "completed":
                    self.status_var.set("Diagnosis complete")
                    self._log(
                        f"Issue {event['issue_id']} diagnosed: {event['summary']}"
                    )
                    self._notify(
                        f"Issue {event['issue_id']} diagnosis complete",
                        event["summary"],
                    )
                elif event_type == "error":
                    if not event.get("stopped"):
                        self.status_var.set("Diagnosis error")
                        self._log(f"ERROR: {event['message']}")
                elif event_type == "finished":
                    self.running = False
                    self.start_button.configure(state="normal")
                    self.stop_button.configure(state="disabled")
                    if self.status_var.get() not in {"Diagnosis complete", "Diagnosis error"}:
                        self.status_var.set("Ready")
        except queue.Empty:
            pass
        self.root.after(100, self._drain_events)

    def _notify(self, title: str, message: str, warning: bool = False):
        self.root.bell()
        self.root.deiconify()
        self.root.lift()
        self.root.attributes("-topmost", True)
        try:
            function = messagebox.showwarning if warning else messagebox.showinfo
            function(title, message, parent=self.root)
        finally:
            self.root.attributes("-topmost", False)

    def _close(self):
        if self.running:
            if not messagebox.askyesno(
                APP_NAME,
                "Stop the worker and close its Chrome window?",
                parent=self.root,
            ):
                return
            self.stop_event.set()
        if self.driver is not None:
            try:
                self.driver.quit()
            except Exception:
                pass
            self.driver = None
        self.root.destroy()


def main():
    root = tk.Tk()
    IssueDiagnosisApp(root)
    root.mainloop()


if __name__ == "__main__":
    if os.getenv("ISSUE_DIAGNOSIS_DB_SMOKE_TEST") == "1":
        raise SystemExit(packaged_database_smoke_test())
    main()
