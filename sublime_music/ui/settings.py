"""
What the settings window is made of: pages (chosen in a sidebar) of groups of settings,
every setting a row with its name, what it does, and its control.
"""

from typing import Optional

from gi.repository import Gtk, Pango


class SettingsGroup(Gtk.Box):
    """Settings which belong together: a title above a framed list of them."""

    def __init__(self, title: str, description: Optional[str] = None):
        Gtk.Box.__init__(self, orientation=Gtk.Orientation.VERTICAL)
        self.get_style_context().add_class("settings-group")
        title_label = Gtk.Label(label=title, halign=Gtk.Align.START)
        title_label.get_style_context().add_class("settings-group-title")
        self.add(title_label)
        if description:
            self.add(_description_label(description, "settings-group-description"))

        self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.list.get_style_context().add_class("settings-list")
        self.add(self.list)

    def add_row(
        self, label: str, control: Gtk.Widget, description: Optional[str] = None
    ) -> Gtk.ListBoxRow:
        """
        Adds a setting: its name (and what it does, ``description``) on the left and its
        ``control`` on the right.
        """
        row = Gtk.ListBoxRow(activatable=False, selectable=False)
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)

        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, valign=Gtk.Align.CENTER, spacing=2)
        name = Gtk.Label(label=label, halign=Gtk.Align.START, xalign=0, wrap=True)
        text.add(name)
        if description:
            text.add(_description_label(description, "settings-row-description"))
        box.pack_start(text, True, True, 0)

        control.set_valign(Gtk.Align.CENTER)
        box.pack_end(control, False, False, 0)
        row.add(box)
        self.list.add(row)
        return row


def _description_label(text: str, style_class: str) -> Gtk.Label:
    label = Gtk.Label(
        label=text,
        halign=Gtk.Align.START,
        xalign=0,
        wrap=True,
        wrap_mode=Pango.WrapMode.WORD_CHAR,
        # Wrap instead of asking for the width of the whole text.
        max_width_chars=50,
    )
    label.get_style_context().add_class(style_class)
    return label


class SettingsPage(Gtk.ScrolledWindow):
    """A page of the settings window: groups below each other, scrolling if need be."""

    def __init__(self) -> None:
        Gtk.ScrolledWindow.__init__(self, hscrollbar_policy=Gtk.PolicyType.NEVER)
        self.box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.box.get_style_context().add_class("settings-page")
        self.add(self.box)

    def add_group(self, title: str, description: Optional[str] = None) -> SettingsGroup:
        group = SettingsGroup(title, description)
        self.box.add(group)
        return group
