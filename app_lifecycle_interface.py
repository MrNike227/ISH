# -*- coding: utf-8 -*-
"""Application lifecycle and window closing behavior."""
from __future__ import annotations

import os
import subprocess
import sys

from app_configuration import DATA_DIR
from ui_dialogs import messagebox


class AppLifecycleMixin:
    def open_data_folder(self) -> None:
        try:
            if os.name == "nt":
                os.startfile(DATA_DIR)  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(DATA_DIR)])
            else:
                subprocess.Popen(["xdg-open", str(DATA_DIR)])
        except Exception as exc:
            messagebox.showerror("Папка данных", str(exc))

    def _set_search_focus(self) -> None:
        self.search_entry.focus_set()

    def on_close(self) -> None:
        studio = getattr(getattr(self, "workspace", None), "discord", None)
        if studio is not None:
            if not studio.confirm_edits():
                return
            studio.stop()
        try:
            if getattr(self, "_storage_cancel", None):
                self._storage_cancel.set()
            if getattr(self, "_profile_cancel", None):
                self._profile_cancel.set()
            if getattr(self, "autonomy", None):
                self.autonomy.close()
            if getattr(self, "generation", None):
                self.generation.stop()
            for draft in getattr(self, "drafts", {}).values():
                draft.stop.set()
            # Persist unsaved research-page edits before stopping timers and destroying Tk.
            # This path is local-only: it must not start a new cloud sync or background job.
            try:
                self.save_research_settings_on_close()
            except Exception:
                # A save failure must not prevent the application from closing cleanly.
                pass
            self.resource_governor.stop()
            if self.voice_cancel_event is not None:
                self.voice_cancel_event.set()
            # The current config is saved on each explicit settings/memory update.
            if self._auto_improvement_after_id:
                try:
                    self.root.after_cancel(self._auto_improvement_after_id)
                except Exception:
                    pass
            if self._auto_research_after_id:
                try:
                    self.root.after_cancel(self._auto_research_after_id)
                except Exception:
                    pass
            for timer_id in (self.cloud_sync_after_id, self.cloud_sync_periodic_id):
                if timer_id:
                    try:
                        self.root.after_cancel(timer_id)
                    except Exception:
                        pass
            self.store.close()
            if self.avatar is not None:
                try:
                    self.avatar.window.destroy()
                except Exception:
                    pass
        finally:
            self.root.destroy()
