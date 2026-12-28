"""CODEC's small question window on Windows: one line to type, or a file or a folder to pick.

codec_win.ask_text, ask_file and ask_folder start this as a program of its own, because Tk wants the main thread. The question
comes on stdin and the answer goes to stdout, both UTF-8. No answer: nothing is printed.
    python scripts/win_ask.py text|file|folder
"""
import ctypes
import sys
import tkinter as tk
from tkinter import filedialog

BACK, LINE, TEXT, SOFT, ORANGE = "#0a0a0a", "#2a2a2a", "#eeeeee", "#9a9a9a", "#E8711A"


def in_front(window) -> None:
    """Windows gives the keyboard only to the program in front; the last call acts like Alt+Tab."""
    window.update()
    user = ctypes.WinDLL("user32")
    user.GetAncestor.restype = user.GetForegroundWindow.restype = ctypes.c_void_p
    hwnd = ctypes.c_void_p(user.GetAncestor(ctypes.c_void_p(window.winfo_id()), 2))
    if user.GetForegroundWindow() != hwnd.value:
        user.SwitchToThisWindow(hwnd, True)
    window.focus_force()


def text(question: str) -> str:
    said = []
    root = tk.Tk()
    root.title("CODEC")
    root.configure(bg=BACK, padx=18, pady=16)
    root.attributes("-topmost", True)
    root.resizable(False, False)
    tk.Label(root, text=question, bg=BACK, fg=SOFT, font=("Segoe UI", 10), anchor="w", justify="left", wraplength=520).pack(fill="x")
    box = tk.Entry(root, width=56, bg="#141414", fg=TEXT, insertbackground=ORANGE, relief="flat", font=("Segoe UI", 13),
                   highlightthickness=1, highlightbackground=LINE, highlightcolor=ORANGE)
    box.pack(fill="x", pady=(8, 0), ipady=6)

    def send(_event=None):
        said.append(box.get())
        root.destroy()
    box.bind("<Return>", send)
    root.bind("<Escape>", lambda _event: root.destroy())
    root.update_idletasks()
    wide, high = root.winfo_reqwidth(), root.winfo_reqheight()
    root.geometry(f"+{(root.winfo_screenwidth() - wide) // 2}+{(root.winfo_screenheight() - high) // 3}")
    in_front(root)
    box.focus_set()
    root.mainloop()
    return said[0] if said else ""


def _pick(chooser, question: str) -> str:
    root = tk.Tk()
    root.attributes("-topmost", True, "-alpha", 0.0)      # the picker opens in front of its owner, which nobody sees
    in_front(root)
    return chooser(parent=root, title=question)


def file(question: str) -> str:
    return _pick(filedialog.askopenfilename, question)


def folder(question: str) -> str:
    return _pick(filedialog.askdirectory, question)


if __name__ == "__main__":
    ctypes.WinDLL("shcore").SetProcessDpiAwareness(1)     # a sharp window on a screen that is set larger than 100%
    asked = sys.stdin.buffer.read().decode("utf-8", "replace")
    sys.stdout.buffer.write({"text": text, "file": file, "folder": folder}[sys.argv[1]](asked).encode())
