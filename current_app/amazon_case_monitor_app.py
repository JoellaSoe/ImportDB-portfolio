"""Desktop controller for the guarded Amazon Seller Support case monitor."""

from __future__ import annotations

import json
import os
import queue
import threading
import time
import tkinter as tk
from dataclasses import asdict, dataclass
from pathlib import Path
from tkinter import messagebox, ttk

from amazon_case_monitor import (
    CaseMonitorError,
    build_driver,
    case_id_from_url,
    default_profile_dir,
    load_state,
    monitor_case,
)


APP_NAME = "Amazon Case Monitor"
APP_VERSION = "1.0.2"
DEFAULT_URL = (
    "https://sellercentral.amazon.de/cu/case-dashboard/view-case"
    "?ref=sc_cd_lobby_vc_v3&ie=UTF&caseID=13071286502"
)
DEFAULT_OBJECTIVE = (
    "Obtain substantive help for this existing case. Amazon transferred the case "
    "to the reinstatement team, which said it was outside its scope and instructed "
    "us to create a new case. Ask Amazon to take ownership, transfer the existing "
    "case back or to the correct internal team, or escalate it to a supervisor. "
    "Do not agree to abandon this case or open a replacement case."
)


def app_data_dir() -> Path:
    base = os.environ.get("APPDATA") or os.environ.get("LOCALAPPDATA")
    if base:
        return Path(base) / "Importtoys" / "AmazonCaseMonitor"
    return Path.home() / ".importtoys" / "amazon-case-monitor"


@dataclass
class AppSettings:
    url: str = DEFAULT_URL
    objective: str = DEFAULT_OBJECTIVE
    poll_minutes: int = 5
    max_per_day: int = 5
    cooldown_minutes: int = 30


def load_settings(path: Path | None = None) -> AppSettings:
    settings_path = path or app_data_dir() / "settings.json"
    try:
        payload = json.loads(settings_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return AppSettings()
    return AppSettings(
        url=str(payload.get("url") or DEFAULT_URL),
        objective=str(payload.get("objective") or DEFAULT_OBJECTIVE),
        poll_minutes=max(1, int(payload.get("poll_minutes") or 5)),
        max_per_day=max(1, int(payload.get("max_per_day") or 5)),
        cooldown_minutes=max(1, int(payload.get("cooldown_minutes") or 30)),
    )


def save_settings(settings: AppSettings, path: Path | None = None) -> Path:
    settings_path = path or app_data_dir() / "settings.json"
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = settings_path.with_suffix(".tmp")
    temporary.write_text(json.dumps(asdict(settings), indent=2), encoding="utf-8")
    os.replace(temporary, settings_path)
    return settings_path


class AmazonCaseMonitorApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.settings = load_settings()
        self.events: queue.Queue[dict] = queue.Queue()
        self.stop_event = threading.Event()
        self.running = False
        self.driver = None

        self.url_var = tk.StringVar(value=self.settings.url)
        self.api_key_var = tk.StringVar(value=os.environ.get("OPENAI_API_KEY", ""))
        self.poll_var = tk.IntVar(value=self.settings.poll_minutes)
        self.limit_var = tk.IntVar(value=self.settings.max_per_day)
        self.cooldown_var = tk.IntVar(value=self.settings.cooldown_minutes)
        self.status_var = tk.StringVar(value="Ready")

        self._configure_root()
        self._build_ui()
        self.root.after(100, self._drain_events)
        self.root.protocol("WM_DELETE_WINDOW", self._close)

    def _configure_root(self):
        self.root.title(f"{APP_NAME} {APP_VERSION}")
        self.root.geometry("1040x770")
        self.root.minsize(900, 680)
        self.root.configure(bg="#F3F6F9")
        style = ttk.Style(self.root)
        if "vista" in style.theme_names():
            style.theme_use("vista")
        style.configure("App.TFrame", background="#F3F6F9")
        style.configure(
            "Header.TLabel",
            background="#172A3A",
            foreground="white",
            font=("Segoe UI", 18, "bold"),
            padding=(18, 14),
        )
        style.configure(
            "Subheader.TLabel",
            background="#172A3A",
            foreground="#DCE7EF",
            padding=(18, 0, 18, 14),
        )
        style.configure("Primary.TButton", font=("Segoe UI", 10, "bold"), padding=(12, 8))

    def _build_ui(self):
        shell = ttk.Frame(self.root, style="App.TFrame")
        shell.pack(fill="both", expand=True)
        ttk.Label(shell, text=APP_NAME, style="Header.TLabel").pack(fill="x")
        ttk.Label(
            shell,
            text=(
                "Monitors one Seller Support case, replies only when a factual follow-up "
                "can help, and alerts you when Amazon provides meaningful assistance"
            ),
            style="Subheader.TLabel",
        ).pack(fill="x")
        body = ttk.Frame(shell, style="App.TFrame", padding=14)
        body.pack(fill="both", expand=True)

        case = ttk.LabelFrame(body, text="Case", padding=10)
        case.pack(fill="x", pady=(0, 10))
        case.columnconfigure(1, weight=1)
        ttk.Label(case, text="Seller Central URL").grid(row=0, column=0, sticky="w", padx=(0, 8))
        ttk.Entry(case, textvariable=self.url_var).grid(row=0, column=1, sticky="ew")
        ttk.Label(case, text="OpenAI API key").grid(
            row=1, column=0, sticky="w", padx=(0, 8), pady=(8, 0)
        )
        ttk.Entry(case, textvariable=self.api_key_var, show="•").grid(
            row=1, column=1, sticky="ew", pady=(8, 0)
        )
        ttk.Label(
            case,
            text="The API key is never saved. Case text is sent to OpenAI for analysis.",
            foreground="#5D6B77",
        ).grid(row=2, column=1, sticky="w", pady=(4, 0))

        objective_frame = ttk.LabelFrame(body, text="What successful help means", padding=10)
        objective_frame.pack(fill="x", pady=(0, 10))
        self.objective = tk.Text(
            objective_frame,
            height=6,
            wrap="word",
            font=("Segoe UI", 10),
        )
        self.objective.insert("1.0", self.settings.objective)
        self.objective.pack(fill="x")

        safety = ttk.LabelFrame(body, text="Monitoring and safety limits", padding=10)
        safety.pack(fill="x", pady=(0, 10))
        ttk.Label(safety, text="Check every").pack(side="left")
        ttk.Spinbox(safety, from_=1, to=60, textvariable=self.poll_var, width=5).pack(
            side="left", padx=(6, 3)
        )
        ttk.Label(safety, text="minutes").pack(side="left")
        ttk.Label(safety, text="Maximum automatic replies / 24h").pack(
            side="left", padx=(25, 6)
        )
        ttk.Spinbox(safety, from_=1, to=10, textvariable=self.limit_var, width=5).pack(side="left")
        ttk.Label(safety, text="Cooldown").pack(side="left", padx=(25, 6))
        ttk.Spinbox(safety, from_=5, to=240, textvariable=self.cooldown_var, width=5).pack(
            side="left"
        )
        ttk.Label(safety, text="minutes").pack(side="left", padx=(3, 0))

        controls = ttk.Frame(body, style="App.TFrame")
        controls.pack(fill="x", pady=(0, 10))
        self.start_button = ttk.Button(
            controls,
            text="Start monitored automatic replies",
            style="Primary.TButton",
            command=self._start,
        )
        self.start_button.pack(side="left")
        self.stop_button = ttk.Button(
            controls,
            text="Stop",
            state="disabled",
            command=self._stop,
        )
        self.stop_button.pack(side="left", padx=(8, 0))
        ttk.Label(
            controls,
            textvariable=self.status_var,
            background="#E3EBF2",
            foreground="#173A55",
            padding=(10, 9),
        ).pack(side="right", fill="x", expand=True, padx=(12, 0))

        log_frame = ttk.LabelFrame(body, text="Activity and sent replies", padding=8)
        log_frame.pack(fill="both", expand=True)
        self.log = tk.Text(
            log_frame,
            state="disabled",
            wrap="word",
            font=("Consolas", 9),
            bg="white",
            fg="#243442",
        )
        scroll = ttk.Scrollbar(log_frame, command=self.log.yview)
        self.log.configure(yscrollcommand=scroll.set)
        self.log.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        self._log("Ready. No message is sent until monitoring is explicitly started.")

    def _current_settings(self) -> AppSettings:
        return AppSettings(
            url=self.url_var.get().strip(),
            objective=self.objective.get("1.0", "end").strip(),
            poll_minutes=max(1, int(self.poll_var.get())),
            max_per_day=max(1, int(self.limit_var.get())),
            cooldown_minutes=max(1, int(self.cooldown_var.get())),
        )

    def _start(self):
        if self.running:
            return
        settings = self._current_settings()
        case_id = case_id_from_url(settings.url)
        if not case_id:
            messagebox.showerror(APP_NAME, "The URL does not contain a caseID.", parent=self.root)
            return
        if not settings.objective:
            messagebox.showerror(APP_NAME, "Describe the desired outcome first.", parent=self.root)
            return
        api_key = self.api_key_var.get().strip()
        if not api_key:
            messagebox.showerror(
                APP_NAME,
                "Enter an OpenAI API key or set OPENAI_API_KEY.",
                parent=self.root,
            )
            return
        if not messagebox.askyesno(
            "Enable automatic Seller Support replies",
            (
                f"Monitor Amazon case {case_id} and automatically send professional "
                "follow-ups when AI determines a reply can move the case forward?\n\n"
                f"Safety limit: {settings.max_per_day} replies per 24 hours, with a "
                f"{settings.cooldown_minutes}-minute cooldown.\n\n"
                "The monitor stops and alerts you when help arrives or human input is needed."
            ),
            parent=self.root,
        ):
            return

        save_settings(settings)
        self.settings = settings
        self.running = True
        self.stop_event.clear()
        self.start_button.configure(state="disabled")
        self.stop_button.configure(state="normal")
        self.status_var.set(f"Opening case {case_id}")
        self._log(f"Starting monitor for case {case_id}.")
        threading.Thread(
            target=self._worker,
            args=(settings, api_key, case_id),
            daemon=True,
        ).start()

    def _worker(self, settings: AppSettings, api_key: str, case_id: str):
        state_path = app_data_dir() / "cases" / f"{case_id}.json"
        state = load_state(state_path, case_id)
        try:
            self.driver = build_driver(default_profile_dir())
            monitor_case(
                driver=self.driver,
                url=settings.url,
                api_key=api_key,
                objective=settings.objective,
                state=state,
                state_path=state_path,
                poll_seconds=settings.poll_minutes * 60,
                max_per_day=settings.max_per_day,
                cooldown_minutes=settings.cooldown_minutes,
                stop_requested=self.stop_event.is_set,
                emit=self._emit,
            )
        except Exception as exc:
            self._emit("error", message=str(exc))
        finally:
            if self.driver is not None:
                try:
                    self.driver.quit()
                except Exception:
                    pass
                self.driver = None
            self._emit("finished")

    def _emit(self, event_type: str, **values):
        self.events.put({"type": event_type, **values})

    def _drain_events(self):
        try:
            while True:
                event = self.events.get_nowait()
                event_type = event["type"]
                if event_type == "log":
                    self._log(event["message"])
                elif event_type == "heartbeat":
                    self.status_var.set(event["message"])
                    self._log(event["message"])
                elif event_type == "decision":
                    self._log(
                        f"AI decision: {event['action']} — "
                        f"{event.get('reason') or 'No reason supplied'}"
                    )
                elif event_type == "sent":
                    self._log(f"SENT TO AMAZON:\n{event['reply']}")
                    self.status_var.set("Monitoring after automatic reply")
                elif event_type == "action_required":
                    self._notify(event["title"], event["message"], warning=True)
                elif event_type == "help_arrived":
                    self.status_var.set("Help has arrived")
                    self._log(f"HELP ARRIVED: {event['reason']}")
                    self._notify(
                        "Amazon help has arrived",
                        (
                            f"Case {case_id_from_url(self.settings.url)} now appears to have "
                            f"substantive help:\n\n{event['reason']}"
                        ),
                    )
                elif event_type == "human_required":
                    draft = event.get("draft")
                    self.status_var.set("Human input required")
                    self._log(f"HUMAN INPUT REQUIRED: {event['reason']}")
                    if draft:
                        self._log(f"Unsent draft:\n{draft}")
                    self._notify(
                        "Amazon case needs your attention",
                        event["reason"],
                        warning=True,
                    )
                elif event_type == "error":
                    self.status_var.set("Stopped with an error")
                    self._log(f"ERROR: {event['message']}")
                    self._notify("Amazon monitor stopped", event["message"], warning=True)
                elif event_type == "finished":
                    self.running = False
                    self.start_button.configure(state="normal")
                    self.stop_button.configure(state="disabled")
                    if self.stop_event.is_set():
                        self.status_var.set("Stopped")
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

    def _log(self, message: str):
        self.log.configure(state="normal")
        self.log.insert("end", f"[{time.strftime('%H:%M:%S')}] {message}\n\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def _stop(self):
        self.stop_event.set()
        self.stop_button.configure(state="disabled")
        self.status_var.set("Stopping")
        self._log("Stop requested.")

    def _close(self):
        if self.running:
            if not messagebox.askyesno(
                "Monitoring is active",
                "Stop monitoring and close the application?",
                parent=self.root,
            ):
                return
            self.stop_event.set()
        self.root.destroy()


def main() -> int:
    root = tk.Tk()
    AmazonCaseMonitorApp(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
