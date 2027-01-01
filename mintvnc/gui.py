"""Settings window for the mintvnc daemon."""
import os
import pwd
import shlex
import socket
import subprocess
import sys
import time

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gio, GLib, Gtk  # noqa: E402

from . import __version__, auth, nvidia  # noqa: E402

CONFIG = "/etc/default/mintvnc"
APPLY = os.path.join(os.path.dirname(os.path.abspath(__file__)), "apply.py")


def read_options():
    options = {"listen": "0.0.0.0", "port": 5900, "fps": 60,
               "modifier": "", "verbose": False}
    words = []
    try:
        with open(CONFIG) as f:
            for line in f:
                if line.startswith("MINTVNC_OPTS="):
                    value = shlex.split(line.split("=", 1)[1])
                    words = shlex.split(value[0]) if value else []
    except (OSError, ValueError):
        pass
    i = 0
    while i < len(words):
        name, eq, value = words[i].partition("=")
        if name in ("-v", "--verbose"):
            options["verbose"] = True
        elif name[2:] in ("listen", "port", "fps", "modifier"):
            if not eq and i + 1 < len(words):
                i += 1
                value = words[i]
            key = name[2:]
            if key in ("port", "fps"):
                if value.isdigit():
                    options[key] = int(value)
            else:
                options[key] = value
        i += 1
    return options


def systemctl_query(*args):
    return subprocess.run(["systemctl", *args], capture_output=True,
                          text=True).stdout.strip()


def connect_text(options):
    """What to type into a viewer on the same network."""
    listen, port = options["listen"], options["port"]
    if listen.startswith("127."):
        return "Only from this computer"
    if listen != "0.0.0.0":
        # the host name need not lead to the one address being listened on
        return f"{listen}:{port}"
    return f"{socket.gethostname()}:{port}"


def nvidia_warning(parent=None):
    """Pop up what an NVIDIA system is missing, unless the user has had enough."""
    text = nvidia.problem()
    if text is None or nvidia.hidden():
        return
    dialog = Gtk.MessageDialog(transient_for=parent, modal=True,
                               message_type=Gtk.MessageType.WARNING,
                               buttons=Gtk.ButtonsType.OK,
                               text="mintvnc: NVIDIA setup needed")
    dialog.format_secondary_text(text)
    for child in dialog.get_message_area().get_children():
        child.set_selectable(True)  # so that the command can be copied
    again = Gtk.CheckButton(label="Do not show again")
    dialog.get_content_area().add(again)
    again.show()
    # keep the text from starting out selected
    dialog.get_widget_for_response(Gtk.ResponseType.OK).grab_focus()
    dialog.run()
    if again.get_active():
        try:
            nvidia.hide()
        except OSError as e:
            print(e, file=sys.stderr)
    dialog.destroy()


class Window(Gtk.Window):
    def __init__(self):
        super().__init__(title=f"mintvnc {__version__}", border_width=12,
                         resizable=False)
        self.set_icon_name("preferences-desktop-remote-desktop")
        options = read_options()
        grid = Gtk.Grid(row_spacing=8, column_spacing=12)
        self.add(grid)
        self.row = 0

        def add(label, widget, tip=None):
            if label:
                grid.attach(Gtk.Label(label=label, xalign=0), 0, self.row, 1, 1)
            if tip:
                widget.set_tooltip_text(tip)
            widget.set_hexpand(True)
            grid.attach(widget, 1 if label else 0, self.row, 1 if label else 2, 1)
            self.row += 1
            return widget

        self.status = add("Daemon", Gtk.Label(xalign=0))
        self.listen = add("Listen address", Gtk.Entry(text=options["listen"]),
                          "0.0.0.0 means every network interface")
        self.port = add("Port", Gtk.SpinButton.new_with_range(1024, 65535, 1))
        self.port.set_value(options["port"])
        self.fps = add("Max frames per second",
                       Gtk.SpinButton.new_with_range(1, 240, 1))
        self.fps.set_value(options["fps"])
        self.modifier = add("DRM modifier", Gtk.Entry(
            text=options["modifier"], placeholder_text="automatic"),
            "Troubleshooting only, for a garbled picture")
        self.verbose = add(None, Gtk.CheckButton(
            label="Verbose log", active=options["verbose"]))
        self.boot = add(None, Gtk.CheckButton(
            label="Start at boot",
            active=systemctl_query("is-enabled", "mintvnc") == "enabled"))

        buttons = Gtk.Box(spacing=6, halign=Gtk.Align.END)
        self.stop_button = Gtk.Button(label="Stop daemon")
        self.stop_button.connect("clicked", self.on_stop)
        self.apply_button = Gtk.Button(label="Apply and restart")
        self.apply_button.connect("clicked", self.on_apply)
        buttons.pack_start(self.stop_button, False, False, 0)
        buttons.pack_start(self.apply_button, False, False, 0)
        add(None, buttons)

        add(None, Gtk.Separator())
        self.password_state = add("Password", Gtk.Label(xalign=0))
        self.password = add("New password", Gtk.Entry(visibility=False),
                            "Only the first 8 characters count")
        self.confirm = add("Again", Gtk.Entry(visibility=False))
        pw_buttons = Gtk.Box(spacing=6, halign=Gtk.Align.END)
        self.remove_button = Gtk.Button(label="Remove password")
        self.remove_button.connect("clicked", self.on_remove)
        set_button = Gtk.Button(label="Set password")
        set_button.connect("clicked", self.on_set)
        pw_buttons.pack_start(self.remove_button, False, False, 0)
        pw_buttons.pack_start(set_button, False, False, 0)
        add(None, pw_buttons)

        add(None, Gtk.Separator())
        self.address = add("Connect to", Gtk.Label(xalign=0, selectable=True),
                           "Enter this in a viewer on the same network")

        # The password file lives in the home of the user the daemon runs as.
        daemon_user = systemctl_query("show", "mintvnc", "-p", "User", "--value")
        me = pwd.getpwuid(os.getuid()).pw_name
        self.own_daemon = daemon_user in ("", me)
        if not self.own_daemon:
            for widget in (self.password, self.confirm, pw_buttons):
                widget.set_sensitive(False)
                widget.set_tooltip_text(f"The daemon runs as {daemon_user}")

        self.refresh()
        GLib.timeout_add_seconds(2, self.refresh)

    def refresh(self):
        state = systemctl_query("is-active", "mintvnc")
        self.status.set_text({"active": "Running", "inactive": "Stopped",
                              "activating": "Restarting (check the log)",
                              "failed": "Failed (check the log)"}.get(state, state))
        self.stop_button.set_sensitive(state in ("active", "activating"))
        has = os.path.exists(auth.PATH)
        if self.own_daemon:
            self.password_state.set_text("Set" if has else "None: anyone can connect")
            self.remove_button.set_sensitive(has)
        else:
            self.password_state.set_text("Belongs to another user")
        # From the saved settings, not from fields that are not applied yet.
        text = connect_text(read_options())
        if text != self.address.get_text():  # keeps a selection for copying
            self.address.set_text(text)
        return True

    def message(self, text, kind=Gtk.MessageType.INFO, buttons=Gtk.ButtonsType.OK):
        dialog = Gtk.MessageDialog(transient_for=self, modal=True, text=text,
                                   message_type=kind, buttons=buttons)
        answer = dialog.run()
        dialog.destroy()
        return answer

    def confirm_action(self, text):
        return self.message(text, Gtk.MessageType.WARNING,
                            Gtk.ButtonsType.OK_CANCEL) == Gtk.ResponseType.OK

    def run_as_root(self, *args):
        try:
            if os.stat(APPLY).st_uid != 0:
                raise OSError("Install mintvnc first; this copy is not root-owned.")
            process = Gio.Subprocess.new(
                ["pkexec", "/usr/bin/python3", "-I", APPLY, *args],
                Gio.SubprocessFlags.STDERR_PIPE)
        except (OSError, GLib.Error) as e:
            self.message(str(e), Gtk.MessageType.ERROR)
            return
        self.apply_button.set_sensitive(False)
        process.communicate_utf8_async(None, None, self.on_done)

    def on_done(self, process, result):
        _, _, errors = process.communicate_utf8_finish(result)
        self.apply_button.set_sensitive(True)
        status = process.get_exit_status() if process.get_if_exited() else 1
        if status not in (0, 126):  # 126: authentication dialog dismissed
            self.message(errors.strip() or "That did not work.", Gtk.MessageType.ERROR)
        self.refresh()

    def on_apply(self, _button):
        self.port.update()
        self.fps.update()
        if not self.confirm_action(
                "Restart the daemon now? Connected viewers are disconnected. "
                "If you changed the address or port, reconnect with the new one."):
            return
        args = ["save", f"--listen={self.listen.get_text().strip()}",
                f"--port={self.port.get_value_as_int()}",
                f"--fps={self.fps.get_value_as_int()}",
                f"--modifier={self.modifier.get_text().strip()}",
                f"--boot={'on' if self.boot.get_active() else 'off'}"]
        if self.verbose.get_active():
            args.append("--verbose")
        self.run_as_root(*args)

    def on_stop(self, _button):
        if self.confirm_action("Stop the daemon? If you are connected over VNC, "
                               "you cannot reconnect to start it again."):
            self.run_as_root("stop")

    def on_set(self, _button):
        password = self.password.get_text()
        if not password or password != self.confirm.get_text():
            self.message("The passwords are empty or do not match.",
                         Gtk.MessageType.ERROR)
            return
        try:
            auth.save(password)
        except OSError as e:
            self.message(str(e), Gtk.MessageType.ERROR)
            return
        self.password.set_text("")
        self.confirm.set_text("")
        self.refresh()
        self.message("Password set. It applies to new connections.")

    def on_remove(self, _button):
        if self.confirm_action("Remove the password? Anyone who can reach the "
                               "port will be able to control this computer."):
            try:
                os.unlink(auth.PATH)
            except OSError as e:
                self.message(str(e), Gtk.MessageType.ERROR)
            self.refresh()


def main():
    if os.geteuid() == 0:
        print("Run mintvnc-config as your own user, without sudo.", file=sys.stderr)
        return 1
    if sys.argv[1:] == ["--nvidia-check"]:  # used by the installers
        time.sleep(2)  # the capture helper has only just been restarted
        nvidia_warning()
        return 0
    window = Window()
    window.connect("destroy", Gtk.main_quit)
    window.show_all()
    nvidia_warning(window)
    Gtk.main()
    return 0


sys.exit(main())
