"""In-app text entry with ordinary GTK buttons for pointer/controller navigation."""
import random

from gi.repository import Gtk


class TextKeyboard(Gtk.Box):
    def __init__(self, submit, cancel, text="", secret=False, numeric=False, max_length=128, *, search=False):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.entry = Gtk.Entry()
        self.entry.set_visibility(not secret)
        self.entry.set_max_length(max_length)
        self.entry.set_text(text)
        self.on_submit = submit
        self.entry.get_accessible().set_name("PIN" if secret and numeric else "Text to enter")
        self.entry.connect("activate", lambda *_: self.submit())
        self.pack_start(self.entry, False, False, 0)
        self.buttons = []
        self.numeric = numeric
        self.shifted = False
        self.grid = Gtk.Grid(column_spacing=6, row_spacing=6)
        self.grid.set_column_homogeneous(True)
        self.grid.get_style_context().add_class("text-keyboard")
        self.pack_start(self.grid, False, False, 0)
        self.characters = []
        if search:
            rows = ("qwertyuiop", "asdfghjkl", "zxcvbnm", "1234567890")
        elif numeric and secret:
            # A fresh digit order each time, so the focus highlight on a TV
            # doesn't show the PIN to anyone watching.
            digits = list("0123456789")
            random.SystemRandom().shuffle(digits)
            order = "".join(digits)
            rows = (order[0:3], order[3:6], order[6:9], order[9])
        else:
            rows = None
        rows = rows or (("123", "456", "789", "0") if numeric else (
            "1234567890", "qwertyuiop", "asdfghjkl", "zxcvbnm", "@._-+!?/:"))
        for row, letters in enumerate(rows):
            for col, char in enumerate(letters):
                button = self.add_button(char, lambda char=char: self.insert(char), col, row)
                self.characters.append((button, char))
        row = len(rows)
        if search:
            # Title matching ignores case and punctuation. Keep editing and results within one row.
            for label, callback, column, span in (
                    ("Space", lambda: self.insert(" "), 0, 2), ("Delete", self.delete, 2, 2),
                    ("Clear", self.clear, 4, 2), ("Show results", self.submit, 6, 4)):
                self.add_button(label, callback, column, row, span)
            return
        if not numeric:
            self.add_button("Shift", self.shift, 0, row, 3)
            self.add_button("Space", lambda: self.insert(" "), 3, row, 4)
            self.add_button("Delete", self.delete, 7, row, 3)
            width = 10
        else:
            self.add_button("Delete", self.delete, 1, row - 1, 2)
            width = 3
        self.add_button("Clear", lambda: self.entry.set_text(""), 0, row + 1, width)
        self.add_button("Continue", self.submit, 0, row + 2, width)
        self.add_button("Cancel", cancel, 0, row + 3, width)

    def add_button(self, label, callback, col, row, width=1):
        button = Gtk.Button(label=label)
        button.connect("clicked", lambda *_: callback())
        self.grid.attach(button, col, row, width, 1)
        self.buttons.append(button)
        return button

    def insert(self, char):
        if self.numeric and not char.isdigit():
            return
        if self.shifted:
            char = char.upper()
        # Append consistently whether selected by pointer or controller. Users
        # can edit the Entry directly with the RDP keyboard if preferred.
        self.entry.set_text(self.entry.get_text() + char)
        self.entry.set_position(-1)

    def submit(self):
        self.on_submit(self.entry.get_text())

    def delete(self):
        self.entry.set_text(self.entry.get_text()[:-1])

    def shift(self):
        self.shifted = not self.shifted
        for button, char in self.characters:
            button.set_label(char.upper() if self.shifted else char)

    def clear(self):
        self.entry.set_text("")
