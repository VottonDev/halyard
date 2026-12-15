"""Sharing controls for a single selection in the desktop mount."""

from datetime import datetime, timezone

from gi.repository import Adw, Gtk


def _button(label, callback, *, icon=None):
    button = Gtk.Button(valign=Gtk.Align.CENTER, tooltip_text=label)
    if icon:
        button.set_icon_name(icon)
        button.add_css_class("flat")
    else:
        button.set_label(label)
    button.connect("clicked", lambda *_: callback())
    return button


def _expiry(link):
    return datetime.fromisoformat(link.expires.replace("Z", "+00:00")).astimezone()


def _roles(selected="viewer"):
    roles = Gtk.DropDown.new_from_strings(["Viewer", "Editor"])
    roles.set_valign(Gtk.Align.CENTER)
    roles.set_selected(int(selected == "editor"))
    roles.set_tooltip_text("Access level")
    return roles


def _role(roles):
    return "editor" if roles.get_selected() else "viewer"


class SharingDialog(Adw.Dialog):
    def __init__(self, client, target):
        super().__init__(title="Share", content_width=500, content_height=640)
        self.client = client
        self.target = target
        self.closed = False
        self.busy = False
        self.connect("closed", self._closed)
        self.overlay = Adw.ToastOverlay()
        self.set_child(self.overlay)
        self.view = Adw.ToolbarView()
        self.overlay.set_child(self.view)
        header = Adw.HeaderBar()
        header.set_title_widget(Adw.WindowTitle(title="Share", subtitle=target["relative"],
                                                tooltip_text=target["relative"]))
        self.reload = _button("Refresh sharing", self.request, icon="view-refresh-symbolic")
        header.pack_start(self.reload)
        self.view.add_top_bar(header)
        self.request()

    def _closed(self, *_):
        self.closed = True
        self.view.set_content(None)

    def request(self, action="read", **fields):
        if self.busy or self.closed:
            return
        self.busy = True
        self.reload.set_sensitive(False)
        self.view.set_content(Adw.Spinner(halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER,
                                          width_request=32, height_request=32))

        def finished(state=None, error=None):
            if self.closed:
                return
            self.busy = False
            self.reload.set_sensitive(True)
            if error:
                page = Adw.StatusPage(title="Couldn’t load or change sharing",
                                      icon_name="dialog-warning-symbolic")
                page.set_child(Gtk.Label(label=error, wrap=True, justify=Gtk.Justification.CENTER))
                self.view.set_content(page)
            else:
                self.render(state)

        self.client.sharing(self.target, dict(action=action, **fields), finished,
                            lambda error: finished(error=error))

    def toast(self, message):
        self.overlay.add_toast(Adw.Toast(title=message))

    def render(self, state):
        page = Adw.PreferencesPage()
        group = Adw.PreferencesGroup()
        page.add(group)
        link = state.link
        switch = Adw.SwitchRow(title="Share by link", active=bool(link))
        access = "edit" if link and link.role == "editor" else "view"
        audience = "Anyone with the link" + (" and password" if link and link.password else "")
        switch.set_subtitle(f"{audience} can {access}." if link else "Create a view-only link.")
        if link and link.expires and _expiry(link) <= datetime.now(timezone.utc):
            switch.set_subtitle("This link has expired. Change or remove the expiry to restore access.")
        switch.connect("notify::active", lambda row, _: self.request("enable" if row.get_active() else "disable"))
        group.add(switch)
        if link:
            self._link(group, link)

        invite = Adw.PreferencesGroup(title="Invite someone")
        email = Adw.EntryRow(title="Email address", input_purpose=Gtk.InputPurpose.EMAIL)
        roles = _roles()
        email.add_suffix(roles)
        invite.add(email)
        def send(*_):
            self.request("invite", email=email.get_text().strip(), role=_role(roles))
        button = _button("Invite", send)
        button.add_css_class("suggested-action")
        button.set_sensitive(False)
        email.connect("changed", lambda row: button.set_sensitive(bool(row.get_text().strip())))
        email.connect("entry-activated", lambda *_: send() if button.get_sensitive() else None)
        invite.set_header_suffix(button)
        page.add(invite)

        access = Adw.PreferencesGroup(title="Direct access",
                                      description="Access through parent folders is managed separately.")
        if not state.people:
            access.add(Adw.ActionRow(title="No members or invitations"))
        for person in state.people:
            access.add(self._person(person))
        page.add(access)
        self.view.set_content(page)

    def _person(self, person):
        subtitle = {"member": "Member", "invited": "Invitation pending",
                    "external": "Invited by email"}.get(person.status, "")
        row = Adw.ActionRow(title=person.email, use_markup=False, title_lines=1,
                            subtitle=subtitle, tooltip_text=person.email)
        if person.role in ("viewer", "editor"):
            roles = _roles(person.role)
            roles.connect("notify::selected", lambda widget, _: self.request(
                "role", email=person.email, role=_role(widget)))
            row.add_suffix(roles)
            row.add_suffix(_button("Remove access", lambda: self.request("remove", email=person.email),
                                   icon="user-trash-symbolic"))
        else:
            row.add_suffix(Gtk.Label(label=person.role.title()))
        return row

    def _link(self, group, link):
        def copy():
            self.get_clipboard().set(link.url)
            self.toast("Link copied")

        url = Adw.ActionRow(title=link.url.partition("#")[0], use_markup=False, title_lines=1)
        url.add_suffix(_button("Copy link", copy))
        group.add(url)

        password = Adw.PasswordEntryRow(title="Link password", text=link.password or "")
        save = _button("Save password", lambda: self.request("password", value=password.get_text()),
                       icon="object-select-symbolic")
        save.set_sensitive(False)
        password.connect("changed", lambda row: save.set_sensitive(
            bool(row.get_text().strip()) and row.get_text() != link.password))
        password.connect("entry-activated", lambda *_: save.emit("clicked") if save.get_sensitive() else None)
        password.add_suffix(save)
        if link.password:
            password.add_suffix(_button("Remove password", lambda: self.request("password", value=None),
                                        icon="user-trash-symbolic"))
        group.add(password)

        date = ""
        if link.expires:
            date = _expiry(link).date().isoformat()
        expiry = Adw.EntryRow(title="Expires at end of day (YYYY-MM-DD)", text=date)

        def change():
            try:
                local = datetime.strptime(expiry.get_text().strip(), "%Y-%m-%d").replace(
                    hour=23, minute=59, second=59)
                utc = local.astimezone(timezone.utc)
            except (ValueError, OverflowError):
                self.toast("Enter a date in YYYY-MM-DD format")
                return
            if utc <= datetime.now(timezone.utc):
                self.toast("Choose today or a later date")
                return
            self.request("expiry", value=utc.strftime("%Y-%m-%dT%H:%M:%SZ"))

        apply = _button("Save expiry", change, icon="object-select-symbolic")
        apply.set_sensitive(False)
        expiry.connect("changed", lambda row: apply.set_sensitive(
            bool(row.get_text().strip()) and row.get_text() != date))
        expiry.connect("entry-activated", lambda *_: change() if apply.get_sensitive() else None)
        expiry.add_suffix(apply)
        if link.expires:
            expiry.add_suffix(_button("Remove expiry", lambda: self.request("expiry", value=None),
                                      icon="user-trash-symbolic"))
        group.add(expiry)
