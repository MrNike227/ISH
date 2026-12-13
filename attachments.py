"""Local attachment queue. Tk owns drafts, workers never touch widgets."""
from __future__ import annotations

import base64
import io
import queue
import threading
import tkinter as tk
from dataclasses import dataclass, field
from pathlib import Path
from tkinter import filedialog, ttk

from app_configuration import MAX_ATTACHMENT_CHARS
from app_helpers import IMAGE_FORMATS, image_text, opaque_rgb, open_image, read_attachment
from ui_dialogs import messagebox

IMAGES = " ".join("*" + ext for ext in IMAGE_FORMATS)
DOCUMENTS = "*.txt *.md *.csv *.json *.py *.log *.xml *.html *.htm *.yaml *.yml *.ini *.sql *.pdf *.docx"


@dataclass
class Draft:
    files: list = field(default_factory=list)
    stop: threading.Event = field(default_factory=threading.Event)
    progress: str = ""
    busy: bool = False

    def content(self):
        names = ", ".join(item[0] for item in self.files).replace("]", ")").replace("\n", " ")
        text = "\n\n".join((f"--- {name} ---\n" if len(self.files) > 1 else "") + value
                           for name, value, _ in self.files)
        return names[:240], text

    def images(self):
        return [encoded for _, _, encoded in self.files if encoded]


def crop_box(start, end, size, display):
    if start is None or end is None:
        return None
    x1, x2 = sorted((start[0], end[0]))
    y1, y2 = sorted((start[1], end[1]))
    box = tuple(round(max(0, min(value, bound)) * total / bound)
                for value, bound, total in zip((x1, y1, x2, y2), display * 2, size * 2, strict=True))
    if box[2] - box[0] > 2 and box[3] - box[1] > 2:
        return box
    return None


def preview_image(parent, name, image, vision):
    from PIL import ImageTk

    dialog = tk.Toplevel(parent)
    dialog.title("ISH · " + name)
    dialog.transient(parent)
    ttk.Label(dialog, text="Мышью выдели область или оставь всё изображение.").pack(padx=16, pady=10)
    photo = ImageTk.PhotoImage(image, master=dialog)
    canvas = tk.Canvas(dialog, width=image.width, height=image.height, highlightthickness=0)
    canvas.pack(padx=12)
    canvas.create_image(0, 0, image=photo, anchor="nw")
    selection = [None, None]
    result = []
    def begin(event):
        selection[:] = [(event.x, event.y), None]
        canvas.delete("crop")

    def drag(event):
        if selection[0] is not None:
            selection[1] = (event.x, event.y)
            canvas.delete("crop")
            canvas.create_rectangle(*selection[0], *selection[1], outline="#8256ec", width=3, tags="crop")

    def accept():
        result.append(tuple(selection))
        dialog.destroy()

    canvas.bind("<Button-1>", begin)
    canvas.bind("<B1-Motion>", drag)
    buttons = ttk.Frame(dialog)
    buttons.pack(pady=12)
    ttk.Button(buttons, text="Отмена", command=dialog.destroy).pack(side="left", padx=5)
    label = "Прикрепить для локальной Vision" if vision else "Распознать текст"
    ttk.Button(buttons, text=label, command=accept, style="Accent.TButton").pack(side="left")
    dialog.bind("<Escape>", lambda e: dialog.destroy())
    dialog.bind("<Return>", lambda e: accept())
    dialog.grab_set()
    parent.wait_window(dialog)
    return result[0] if result else None


def process_files(events, cid, draft, sources, vision, preview=True):
    def send(kind, value):
        if not draft.stop.is_set():
            events.put(("attachment", (cid, draft, kind, value)))

    try:
        for i, src in enumerate(sources, 1):
            if draft.stop.is_set():
                break
            name = src.name if isinstance(src, Path) else "Буфер.png"
            send("progress", f"{i}/{len(sources)} · {name[:25]}")
            encoded = None
            try:
                if isinstance(src, Path) and src.suffix.lower() not in IMAGE_FORMATS:
                    if vision:
                        raise ValueError("Vision принимает только изображения.")
                    text = read_attachment(src, cancel=draft.stop, progress=lambda s: send("progress", s))
                else:
                    image = open_image(src) if isinstance(src, Path) else opaque_rgb(src)
                    if preview:
                        thumb = image.copy()
                        thumb.thumbnail((680, 390))
                        reply = queue.Queue(maxsize=1)
                        send("preview", (name, thumb, vision, reply))
                        while not draft.stop.is_set():
                            try:
                                selection = reply.get(timeout=.15)
                                break
                            except queue.Empty:
                                continue
                        if draft.stop.is_set() or selection is None:
                            break
                        box = crop_box(*selection, image.size, thumb.size)
                        if box:
                            image = image.crop(box)
                    if draft.stop.is_set():
                        return
                    if vision:
                        image.thumbnail((1800, 1800))
                        buffer = io.BytesIO()
                        image.save(buffer, "PNG")
                        encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
                        text = "Изображение передано локальной модели Vision."
                    else:
                        send("progress", f"OCR · {i}/{len(sources)}")
                        text = image_text(image)
                    del image
                if len(text) > MAX_ATTACHMENT_CHARS:
                    text = text[:MAX_ATTACHMENT_CHARS] + "\n[Текст сокращён до лимита вложения.]"
                send("file", (name, text, encoded))
            except InterruptedError:
                break
            except Exception as exc:
                send("error", f"{name}\n{exc}")
    finally:
        send("done", None)


def text_dialog(parent, title, content, action, editable=True):
    dialog = tk.Toplevel(parent)
    dialog.transient(parent)
    dialog.title(title)
    dialog.geometry("720x490")
    buttons = ttk.Frame(dialog)
    buttons.pack(side="bottom", fill="x", padx=14, pady=10)
    box = tk.Text(dialog, wrap="word", undo=True, padx=14, pady=10, font=("Segoe UI", 11))
    scroll = ttk.Scrollbar(dialog, command=box.yview)
    box.configure(yscrollcommand=scroll.set)
    scroll.pack(side="right", fill="y")
    box.pack(fill="both", expand=True)
    box.insert("1.0", content)
    if not editable:
        box.configure(state="disabled")
    result = []
    def accept():
        result.append(box.get("1.0", "end-1c"))
        dialog.destroy()
    ttk.Button(buttons, text=action, style="Accent.TButton", command=accept).pack(side="right")
    ttk.Button(buttons, text="Отмена", command=dialog.destroy).pack(side="right", padx=12)
    dialog.bind("<Escape>", lambda e: dialog.destroy())
    dialog.grab_set()
    parent.wait_window(dialog)
    return result[0] if result else None


class AttachmentMixin:
    def _bind_files(self):
        self.input_box.bind("<<Paste>>", self._paste_image)
        try:
            from tkinterdnd2 import DND_FILES, TkinterDnD
            TkinterDnD._require(self.root)
            for widget in (self.input_box, self.chat_view):
                widget.drop_target_register(DND_FILES)
                widget.dnd_bind("<<Drop>>", self._drop_files)
        except (ImportError, RuntimeError, tk.TclError):
            self._set_status("Перетаскивание недоступно. Используй кнопку «Прикрепить».")

    def _drop_files(self, event):
        self._start_files([Path(p) for p in self.root.tk.splitlist(event.data)])
        return "copy"

    def _paste_image(self, event=None):
        try:
            from PIL import ImageGrab
            data = ImageGrab.grabclipboard()
        except (OSError, ImportError, NotImplementedError):
            return None
        if data is None:
            return None  # preserve native text pasting
        self._start_files([Path(p) for p in data] if isinstance(data, list) else [data])
        return "break"

    def attach_file(self, vision=False):
        if vision and not self.config.get("vision_model", "").strip():
            messagebox.showinfo("Локальная Vision", "Укажи установленную визуальную модель Ollama в настройках моделей.")
            return
        paths = filedialog.askopenfilenames(parent=self.root,
            title="Локальная Vision" if vision else "Документы и изображения",
            filetypes=[("Изображения", IMAGES)] if vision else [
                ("Поддерживаемые файлы", DOCUMENTS + " " + IMAGES),
                ("Изображения", IMAGES), ("Документы", DOCUMENTS), ("Все файлы", "*.*")])
        self._start_files([Path(p) for p in paths], vision)

    def _start_files(self, sources, vision=False):
        if not sources:
            return
        cid = self.current_chat_id
        draft = self.drafts.setdefault(cid, Draft())
        if draft.busy or len(sources) + len(draft.files) > 10:
            self._set_status("Дождись завершения обработки. В одном запросе помещается до 10 файлов.")
            return
        draft.busy = True
        draft.progress = "Подготовка…"
        self._sync_draft()
        threading.Thread(target=process_files, args=(self.events, cid, draft, sources, vision),
                         daemon=True).start()

    def _sync_draft(self):
        draft = self.drafts.get(self.current_chat_id)
        self.pending_attachment = draft.content() if draft and draft.files else None
        self.attachment_processing = bool(draft and draft.busy)
        if not draft or not (draft.busy or draft.files):
            self.attachment_label_var.set("")
            self.remove_file_button.pack_forget()
            self.review_file_button.pack_forget()
        else:
            title = draft.progress if draft.busy else f"Файлы · {len(draft.files)} · {draft.files[0][0][:16]}"
            self.attachment_label_var.set(title)
            self.remove_file_button.pack(side="right", padx=3)
            self.review_file_button.pack(side="right")
        self._update_route_hint()

    def remove_files(self):
        draft = self.drafts.pop(self.current_chat_id, None)
        if draft:
            draft.stop.set()
        self._sync_draft()

    def review_files(self):
        draft = self.drafts.get(self.current_chat_id)
        if not draft or draft.busy:
            return
        for index, (name, text, encoded) in enumerate(draft.files):
            if encoded:
                continue
            value = text_dialog(self.root, f"Текст · {name}", text, "Применить")
            if value is None:
                break
            draft.files[index] = (name, value[:MAX_ATTACHMENT_CHARS], None)
        self._sync_draft()

    def _file_event(self, payload):
        cid, draft, kind, value = payload
        if self.drafts.get(cid) is not draft or draft.stop.is_set():
            return
        if not self.store.get_conversation(cid):
            self.drafts.pop(cid, None)
            draft.stop.set()
            return
        if kind == "progress":
            draft.progress = value
        elif kind == "preview":
            name, thumb, vision, response = value
            # A different chat must never gain the preview or its attachment.
            if cid == self.current_chat_id:
                response.put(preview_image(self.root, name, thumb, vision))
            else:
                response.put(None)
        elif kind == "file":
            draft.files.append(value)
        elif kind == "error":
            messagebox.showerror("Не удалось прочитать файл", value)
        elif kind == "done":
            draft.busy = False
            if cid == self.current_chat_id and draft.files:
                self._set_status("Вложение готово. Нажми на его название для просмотра текста.")
        if cid == self.current_chat_id:
            self._sync_draft()
