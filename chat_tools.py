"""Chat controls and the boundary between the UI and one generation worker."""
from __future__ import annotations

import os
import re
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import ttk

from ai_router import requires_local, route, routing_settings, sensitive_request, sensitive_text
from attachments import AttachmentMixin, Draft, text_dialog
from chat_stream import Generation, Stopped
from offline import local_url
from ollama_profile import chat_settings
from project_memory import chat_memory_config
from ui_dialogs import messagebox, simpledialog


def export_pdf(path, markdown):
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.pdfgen.canvas import Canvas
    from reportlab.lib.utils import simpleSplit

    candidates = [Path(os.getenv("WINDIR", "C:/Windows")) / "Fonts" / "arial.ttf",
                  Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")]
    font = next((p for p in candidates if p.is_file()), None)
    if not font:
        raise RuntimeError("Для экспорта PDF нужен Arial или DejaVu Sans.")
    pdfmetrics.registerFont(TTFont("ISHBody", str(font)))
    pdf = Canvas(str(path), pagesize=A4)
    width, height = A4
    y = height - 46
    for line in markdown.splitlines():
        size = 16 if line.startswith("# ") else 12 if line.startswith("## ") else 10
        for part in simpleSplit(line.lstrip("# ") if size > 10 else line, "ISHBody", size, width - 84) or [""]:
            while True:
                stop = len(part)
                if pdfmetrics.stringWidth(part, "ISHBody", size) > width - 84:
                    stop = 1
                    while stop < len(part) and pdfmetrics.stringWidth(part[:stop+1], "ISHBody", size) <= width - 84:
                        stop += 1
                if y < 46:
                    pdf.showPage()
                    y = height - 46
                pdf.setFont("ISHBody", size)
                pdf.drawString(42, y, part[:stop])
                y -= size + 5
                part = part[stop:]
                if not part:
                    break
    pdf.save()


def add_code(widget, text, base, colors):
    """Use lexical highlighting for fenced code blocks. Unknown languages stay plain."""
    pos = 0
    for match in re.finditer(r"^\x60{3}([^\n]*)\n(.*?)^\x60{3}[ \t]*$", text, re.M | re.S):
        widget.insert("end", text[pos:match.start()], base)
        pos = match.end()
        code = match[2]
        fallback = ("code", base)
        widget.tag_configure("code", font=("Consolas", 11), background=colors["panel2"])
        widget.tag_raise("code")
        try:
            from pygments import lex
            from pygments.lexers import get_lexer_by_name
            from pygments.token import Comment, Keyword, Literal, Name
            lexer = get_lexer_by_name(match[1].strip() or "text", stripnl=False, ensurenl=False)
            for token, value in lex(code, lexer):
                color = next((c for cat, c in ((Keyword, "accent"), (Comment, "muted"),
                             (Literal, "success"), (Name.Function, "danger")) if token in cat), "text")
                tag = "syntax_" + color
                widget.tag_configure(tag, foreground=colors[color])
                widget.tag_raise(tag)
                widget.insert("end", value, (*fallback, tag))
        except (ImportError, ValueError):
            widget.insert("end", code, fallback)
    widget.insert("end", text[pos:] + "\n\n", base)


class ChatToolsMixin(AttachmentMixin):
    def _switch_chat(self, cid):
        old = self.current_chat_id
        if cid != old:
            self.prompt_drafts[old] = self.input_box.get("1.0", "end-1c")
            self.input_box.delete("1.0", "end")
            self.input_box.insert("1.0", self.prompt_drafts.pop(cid, ""))
            self.input_box.edit_reset()
            self.current_chat_id = cid
        self._sync_draft()
        self._render_current_chat()

    def temporary_chat(self):
        self._switch_chat(self.store.create_temporary())
        self.show_page("chat")
        self._set_status("Временная история живёт в ОЗУ до закрытия ISH. Только локальная модель.")

    def _chat_options_menu(self, menu):
        opts = self.store.options(self.current_chat_id)
        def set_value(key, value):
            self.store.set_options(self.current_chat_id, **{key: value})
            self._refresh_chat_list()
            self._update_route_hint()

        def move():
            name = simpledialog.askstring("Папка", "Имя папки или пустая строка для удаления из папки",
                                          parent=self.root, initialvalue=opts["folder"])
            if name is not None:
                set_value("folder", name)

        def exclude():
            if not opts["excluded"] and not messagebox.askyesno("Исключить из синхронизации?",
                    "Новые сообщения не попадут в синхронизацию истории. Уже отправленные копии сохранятся. "
                    "Полные резервные копии базы по-прежнему включают этот чат. Продолжить?"):
                return
            set_value("excluded", not opts["excluded"])

        menu.add_command(label="Новый временный чат", command=self.temporary_chat)
        menu.add_command(label="Открепить" if opts["pinned"] else "Закрепить",
                         command=lambda: set_value("pinned", not opts["pinned"]))
        menu.add_command(label="Переместить в папку…", command=move)
        if not self.store.is_temporary(self.current_chat_id):
            menu.add_command(label="Включить синхронизацию" if opts["excluded"] else "Исключить из синхронизации",
                             command=exclude)
        menu.add_separator()

    def search_chat(self):
        term = simpledialog.askstring("Найти в диалоге", "Слово или фраза", parent=self.root)
        if not term:
            return
        rows = self.store.search_messages(term, conversation_id=self.current_chat_id, limit=200)
        if not rows:
            self._set_status("Совпадений нет")
            return
        dialog = tk.Toplevel(self.root)
        dialog.title(f"Совпадения · {len(rows)}")
        dialog.transient(self.root)
        results = tk.Listbox(dialog, width=82, height=14)
        results.pack(expand=True, fill="both", padx=12, pady=10)
        for row in rows:
            start = max(0, row["content"].casefold().find(term.strip().casefold()) - 25)
            results.insert("end", row["content"][start:start + 90].replace("\n", " "))
        def jump(event=None):
            if results.curselection():
                target = rows[results.curselection()[0]]
                dialog.destroy()
                self._render_current_chat(before=target["id"] + 1)
                self._set_status("Совпадение в последнем сообщении страницы.")
        results.bind("<Double-1>", jump)
        results.bind("<Return>", jump)
        ttk.Button(dialog, text="Показать сообщение", command=jump).pack(pady=5)
        dialog.grab_set()

    def _revise(self, edit=True, message_id=None):
        if self.busy or self.attachment_processing:
            return
        cid = self.current_chat_id
        page = self.store.get_message_page(cid, before_id=message_id + 1 if message_id else None, limit=50)
        user = next((row for row in reversed(page) if row["role"] == "user"), None)
        if user is None:
            self._set_status("Нет вопроса для повторной отправки")
            return
        if user["source"] == "Vision":
            self._set_status("Прикрепи изображение заново. Исходные пиксели не сохраняются в истории.")
            return
        if edit:
            prompt, sep, attachment = user["content"].partition("\n\n[Контекст файла: ")
            value = text_dialog(self.root, "Изменить вопрос в новой ветке", prompt, "Создать ветку")
            if value is None or not value.strip():
                return
            branch = self.store.branch_before(cid, user["id"])
            self._switch_chat(branch)
            self.input_box.insert("1.0", value)
            if sep:
                name, _, text = attachment.partition("]\n")
                self.drafts[branch] = Draft(files=[(name, text, None)])
                self._sync_draft()
            self.input_box.focus_set()
        else:
            # Regeneration doesn't re-run local commands or re-add the question.
            self._begin_reply(user["content"], through=user["id"])

    def _update_route_hint(self, event=None):
        if not hasattr(self, "chat_subtitle_label"):
            return
        if getattr(self, "_route_delay", None):
            self.root.after_cancel(self._route_delay)
            self._route_delay = None
        if event is not None:
            self._route_delay = self.root.after(180, self._update_route_hint)
            return
        opts = self.store.options(self.current_chat_id)
        temporary = self.store.is_temporary(self.current_chat_id)
        params = dict(routing_settings(self.config), api_key=self.api_key, temporary=temporary,
                      latencies=self.latencies)
        draft = self.drafts.get(self.current_chat_id)
        params["images"] = draft.images() if draft else []
        params["resource_pressure"] = self.resource_governor.last_snapshot.system_pressure
        params["sensitive_input"] = getattr(self, "_history_sensitive", False)
        text = self.input_box.get("1.0", "end").strip()
        if self.pending_attachment:
            text += "\n" + self.pending_attachment[1]
        messages = [{"role": "user", "content": text}]
        order, reason = route(self.chat_mode_var.get(), messages, params)
        title = "Локально" if order[0] == "local" else "Облако"
        privacy = "Временный · " if temporary else "Без синхронизации · " if opts["excluded"] else ""
        self.chat_subtitle_label.configure(text=f"{privacy}{title} · {reason}")

    def _begin_reply(self, prompt, *, web="", through=None, images=None, sensitive_input=False):
        cid = self.current_chat_id
        mode = self.chat_mode_var.get()
        self.config["mode"] = mode
        settings = self._current_model_settings()
        job = Generation(self.events, cid)
        settings.update(job=job, temporary=self.store.is_temporary(cid), images=images,
                        memory_query=prompt[:4000], latencies=dict(self.latencies))
        if images:
            settings["ollama_model"] = self.config.get("vision_model", "")
        if self.store.options(cid)["excluded"]:
            # An excluded conversation must not leak via the web or cloud fallback.
            settings["temporary"] = True
        if requires_local(settings):
            settings.update(memory_semantic_enabled=False, memory_cache_path=None)
        try:
            messages = self._build_api_messages(cid, through=through)
        except ValueError as exc:
            self._set_status(str(exc))
            return
        if requires_local(settings) or mode == "Только локально":
            web = ""
            if not local_url(settings.get("ollama_url", "")):
                self._set_status("Для локального режима укажи адрес Ollama на этом компьютере.")
                return
        settings["sensitive_input"] = sensitive_input or sensitive_text(prompt)
        sensitive = settings["sensitive_input"] or sensitive_request(mode, messages, settings)
        if mode == "Только локально" or sensitive:
            settings.update(memory_semantic_enabled=False, memory_cache_path=None)
            web = ""
        scoped = chat_memory_config(self._chat_memory_host(), cid, sensitive or requires_local(settings))
        settings.update(memory=scoped["memory"], memory_metadata=scoped["memory_metadata"])
        if web and settings["confirm_online"] and text_dialog(
                self.root, "Запрос поисковой системе", web, "Искать", False) is None:
            self._set_status("Поиск отменён")
            return
        self.generation = job
        self.busy = True
        self.resource_governor.set_foreground_busy(True)
        if self.avatar is not None:
            self.avatar.set_talking(True)
        self.send_button.configure(state="normal", text="■  Остановить", command=self.stop_reply)
        self._set_status("Ищу в интернете…" if web else "Готовлю ответ…")
        args = (mode, settings, messages, cid)
        if web:
            args = (web, *args)
        threading.Thread(target=self._web_chat_worker if web else self._reply_worker,
                         args=args, daemon=True).start()

    def _run_providers(self, mode, settings, messages):
        order, reason = route(mode, messages, settings)
        settings["local_only"] = order == ("local",)
        errors = []
        job = settings.get("job")
        for provider in order:
            online = provider == "online"
            label = "Облако" if online else "Локально"
            current = settings if online else chat_settings(settings, messages)
            model = current.get("online_model" if online else "ollama_model", "")
            if not online and "deep_reply" in current:
                label += " · " + ("экономия ресурсов" if current["reduced_load"] else
                                  "подробно" if current["deep_reply"] else "быстро")
            try:
                if job:
                    job.check()
                    job.emit("route", f"{label} · {model} · {reason}")
                    if online and settings.get("confirm_online"):
                        job.approve(settings["online_url"], messages)
                    job.first_token = None
                    job.started = time.monotonic()
                if not online and settings["local_only"] and job and not local_url(settings.get("ollama_url", "")):
                    raise RuntimeError("Нужен локальный адрес Ollama.")
                answer = (self._call_online if online else self._call_ollama)(current, messages)
                if job:
                    elapsed = job.first_token or time.monotonic() - job.started
                    job.emit("latency", (provider, elapsed))
                return answer, f"{label} · {model}" + (" · резервная модель" if errors else "")
            except Stopped:
                raise
            except Exception as exc:
                errors.append(f"{label} · {exc}")
                if job:
                    job.check()
                    if job.first_token is not None:
                        break
        raise RuntimeError("\n".join(errors))

    def stop_reply(self):
        job = getattr(self, "generation", None)
        if job:
            job.stop()
            self.generation = None
            self.busy = False
            self.resource_governor.set_foreground_busy(False)
            if self.avatar is not None:
                self.avatar.set_talking(False)
            self.send_button.configure(text="Отправить  ↗", command=self.send_message)
            self._render_current_chat()
            self._set_status("Запрос остановлен")

    def _generation_event(self, payload):
        job, kind, value = payload
        if job is not self.generation or job.cancel.is_set():
            return
        if kind == "approve":
            url, messages, reply = value
            text = "\n\n".join(f"[{m['role']}]\n{m['content']}" for m in messages)
            reply.put(text_dialog(self.root, "Данные для " + url, text, "Отправить в облако", False) is not None)
        elif kind == "cancel":
            self.stop_reply()
        elif kind == "token":
            if job.cid == self.current_chat_id:
                self.chat_view.configure(state="normal")
                if not job.partial:
                    self.chat_view.insert("end", "ISH\n", "assistant_name")
                self.chat_view.insert("end", value, "assistant_body")
                self.chat_view.configure(state="disabled")
                self.chat_view.see("end")
            job.partial += value
        elif kind == "latency":
            self.latencies[value[0]] = value[1]
        elif kind == "route":
            self._set_status(value)
        elif kind in {"reply", "failure"}:
            self.generation = None
            if kind == "failure":
                self._render_current_chat()
            return kind, value
