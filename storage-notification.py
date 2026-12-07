#!/usr/bin/env python3
"""Notification au branchement d'un stockage externe (clé USB, disque, carte SD, téléphone) pour
GNOME 46, qui ne le signale plus. Bouton « Ouvrir » : le gestionnaire de fichiers par défaut
(Nautilus, Odysseus…). Bouton « Analyser » si ClamAV est installé : Moly (l'interface de ClamAV) s'il est là,
sinon clamscan en fond, puis une notification avec le résultat. Pas pour les téléphones et appareils photo
(leur chemin FUSE est trop lent à lire en entier). Présence vérifiée à chaque branchement.

Service utilisateur, sans udev ni root : on écoute GIO (Gio.VolumeMonitor, comme Nautilus), qui
annonce le montage terminé avec le nom, l'icône et le dossier du support — téléphones (MTP) et
appareils photo compris. Notification par D-Bus (org.freedesktop.Notifications), sans dépendance
au-delà de python3-gi, présent sur toute installation GNOME.

  storage-notification.py           lance la surveillance (le service systemd le fait au démarrage)
  storage-notification.py --test    affiche une notification d'essai et quitte
"""

from __future__ import annotations

import locale
import os
import shutil
import sys

import gi

gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib  # noqa: E402

SOUND = "/usr/share/sounds/zorin/stereo/device-added.oga"     # son de Zorin, s'il existe
TIMEOUT_MS = 10000      # délai d'effacement : GNOME Shell l'ignore, d'autres bureaux le suivent


def ui_language() -> str:
    """« fr », « de » ou « en », dans l'ordre de gettext : LANGUAGE (liste « de:en », seulement si la locale
    n'est pas C), LC_ALL, LC_MESSAGES, LANG. Ainsi un système en anglais avec des formats français (LANG=en_US,
    LC_TIME=fr_FR…) reste en anglais, et LANGUAGE choisi dans GNOME passe avant LANG."""
    env = os.environ
    base = env.get("LC_ALL") or env.get("LC_MESSAGES") or env.get("LANG") or ""
    candidates = []
    if base and base.split(".")[0] not in ("C", "POSIX"):
        candidates += env.get("LANGUAGE", "").split(":")
    candidates.append(base)
    if not base:            # rien dans l'environnement : la locale du processus
        candidates.append(locale.getlocale()[0] or "")
    for c in candidates:
        code = c.strip().lower()[:2]
        if code in ("fr", "de", "en"):
            return code
    return "en"


LANG = ui_language()


def _(fr: str, en: str, de: str) -> str:
    return {"fr": fr, "de": de}.get(LANG, en)


APP_NAME = _("Stockage externe", "External storage", "Externer Speicher")
TITLE = _("Stockage externe connecté", "External storage connected", "Externer Speicher verbunden")
OPEN = _("Ouvrir", "Open", "Öffnen")
SCAN = _("Analyser", "Scan", "Prüfen")
MOLY_DESKTOP = "io.github.moly.Moly.desktop"


def moly_app():
    """Lanceur de Moly installé, ou None (PyGObject lève TypeError quand le constructeur rend NULL)."""
    try:
        return Gio.DesktopAppInfo.new(MOLY_DESKTOP)
    except TypeError:
        return None


def scanner() -> str:
    """« moly » (l'interface de ClamAV, si installée), « clamscan » (ClamAV seul) ou « » (rien : pas de bouton)."""
    if moly_app() is not None or shutil.which("moly"):
        return "moly"
    return "clamscan" if shutil.which("clamscan") else ""


def scannable_path(mount: Gio.Mount):
    """Dossier local du support, à analyser ; None pour un téléphone / appareil photo (MTP, PTP, AFC) : par
    FUSE, l'appareil ne répond qu'à une demande à la fois, tout lire prendrait des heures."""
    root = mount.get_root()
    if root is None or root.get_uri_scheme() != "file":
        return None
    path = root.get_path()
    return path if path and os.path.isdir(path) else None


def icon_name(gicon) -> str:
    """Nom d'icône pour la notification (celle que GIO donne au support : clé, disque, carte SD,
    téléphone…)."""
    if isinstance(gicon, Gio.ThemedIcon):
        names = gicon.get_names()
        if names:
            return names[0]
    return "drive-removable-media"


def is_external(mount: Gio.Mount) -> bool:
    """Supports qu'on vient de brancher : amovibles (clé, disque USB, carte SD), téléphones et
    appareils photo. Pas les partitions internes ouvertes à la main, ni les partages réseau."""
    if mount.is_shadowed():
        return False
    root = mount.get_root()
    scheme = root.get_uri_scheme() if root is not None else ""
    if scheme in ("mtp", "gphoto2", "afc"):
        return True
    drive = mount.get_drive()
    if drive is None:
        return False
    return drive.is_removable() or drive.is_media_removable() or drive.can_eject()


def describe(mount: Gio.Mount) -> str:
    """« SANDISK (SanDisk Cruzer Blade) » : le nom du volume, puis celui de l'appareil s'il diffère."""
    name = mount.get_name() or ""
    drive = mount.get_drive()
    model = drive.get_name() if drive is not None else ""
    if model and model.lower() not in name.lower():
        return f"{name} ({model})" if name else model
    return name or model or _("Périphérique", "Device", "Gerät")


class Notifier:
    def __init__(self, loop: GLib.MainLoop):
        self.loop = loop
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self.targets: dict[int, tuple] = {}        # identifiant de notification → (URI, dossier, nom)
        self.scanning: set = set()                 # supports en cours d'analyse (clamscan seul)
        self.progress: dict[str, int] = {}         # dossier → notification « Analyse en cours »
        self.bus.signal_subscribe("org.freedesktop.Notifications", "org.freedesktop.Notifications",
                                  "ActionInvoked", "/org/freedesktop/Notifications", None,
                                  Gio.DBusSignalFlags.NONE, self._on_action)
        self.bus.signal_subscribe("org.freedesktop.Notifications", "org.freedesktop.Notifications",
                                  "NotificationClosed", "/org/freedesktop/Notifications", None,
                                  Gio.DBusSignalFlags.NONE, self._on_closed)

    def notify(self, body: str, icon: str, uri: str, path=None):
        # urgence critique (comme l'ancienne version) : GNOME Shell déplie la bannière d'office,
        # le bouton « Ouvrir » est visible sans survol ; elle reste jusqu'au clic ou à la fermeture
        hints = {"category": GLib.Variant("s", "device.added"), "urgency": GLib.Variant("y", 2)}
        fm = Gio.AppInfo.get_default_for_type("inode/directory", False)
        if fm is not None and fm.get_id():
            # icône / nom de l'application dans la notification : le gestionnaire de fichiers choisi
            hints["desktop-entry"] = GLib.Variant("s", fm.get_id().removesuffix(".desktop"))
        if os.path.exists(SOUND):
            hints["sound-file"] = GLib.Variant("s", SOUND)
        # « default » : un clic sur la notification elle-même ouvre aussi le support
        actions = ["default", OPEN, "open", OPEN]
        if path and scanner():
            actions += ["scan", SCAN]
        self._send(icon, TITLE, body, actions, hints, (uri, path, body))

    def _send(self, icon, title, body, actions, hints, target, replaces: int = 0):
        params = GLib.Variant("(susssasa{sv}i)", (APP_NAME, replaces, icon, title, body, actions, hints, TIMEOUT_MS))
        self.bus.call("org.freedesktop.Notifications", "/org/freedesktop/Notifications",
                      "org.freedesktop.Notifications", "Notify", params, GLib.VariantType("(u)"),
                      Gio.DBusCallFlags.NONE, -1, None, self._sent, target)

    def _sent(self, bus, res, target):
        try:
            nid = bus.call_finish(res).unpack()[0]
        except GLib.Error as e:
            print(_("storage-notification : notification impossible :", "storage-notification: cannot notify:", "storage-notification: Benachrichtigung nicht möglich:"), e.message, file=sys.stderr)
            return
        if target and target[0] == "progress":
            self.progress[target[1]] = nid          # remplacée par le résultat (replaces_id)
            return
        self.targets[nid] = target

    def _on_action(self, _bus, _sender, _path, _iface, _signal, params):
        nid, action = params.unpack()
        target = self.targets.pop(nid, None)
        if not target:
            return
        uri, path, name = target
        if action in ("default", "open"):
            try:
                # gestionnaire de fichiers PAR DÉFAUT (inode/directory) : Nautilus, Odysseus…
                Gio.AppInfo.launch_default_for_uri(uri, None)
            except GLib.Error as e:
                print(_("storage-notification : ouverture impossible :", "storage-notification: cannot open:", "storage-notification: Öffnen nicht möglich:"), e.message, file=sys.stderr)
        elif action == "scan" and path:
            self.scan(path, name, uri)

    # ------------------------------------------------------------------ analyse
    def scan(self, path: str, name: str, uri: str):
        tool = scanner()
        if tool == "moly":
            info = moly_app()
            try:
                if info is not None:
                    info.launch([Gio.File.new_for_path(path)], None)    # sa fenêtre s'ouvre, l'analyse démarre
                else:
                    Gio.Subprocess.new(["moly", path], Gio.SubprocessFlags.NONE)
                return
            except GLib.Error as e:
                print("storage-notification: moly:", e.message, file=sys.stderr)
        if not shutil.which("clamscan"):
            return
        if path in self.scanning:
            return                                  # déjà en cours pour ce support
        self.scanning.add(path)
        try:
            proc = Gio.Subprocess.new(["clamscan", "-r", "--infected", "--no-summary", "--stdout", "--", path],
                                      Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_PIPE)
        except GLib.Error as e:
            self.scanning.discard(path)
            print("storage-notification: clamscan:", e.message, file=sys.stderr)
            return
        self._send("security-medium-symbolic", _("Analyse en cours", "Scanning", "Prüfung läuft"), name,
                   [], {"urgency": GLib.Variant("y", 1)}, ("progress", path))
        proc.communicate_utf8_async(None, None, self._scanned, (path, name, uri))

    def _scanned(self, proc, res, data):
        path, name, uri = data
        self.scanning.discard(path)
        try:
            _ok, out, err = proc.communicate_utf8_finish(res)
        except GLib.Error as e:
            out, err = "", e.message
        code = proc.get_exit_status() if proc.get_if_exited() else -1
        found = [line.rsplit(": ", 1)[0] for line in (out or "").splitlines() if line.endswith(" FOUND")]
        rid = self.progress.pop(path, 0)
        actions = ["default", OPEN, "open", OPEN]
        hints = {"urgency": GLib.Variant("y", 2 if found else 1)}
        if found:
            names = ", ".join(os.path.basename(f) for f in found[:3]) + ("…" if len(found) > 3 else "")
            n = len(found)
            title = _(f"{n} menace{'s' if n > 1 else ''} sur {name}", f"{n} threat{'s' if n > 1 else ''} on {name}",
                      f"{n} Bedrohung{'en' if n > 1 else ''} auf {name}")
            self._send("dialog-warning", title, names, actions, hints, (uri, path, name), rid)
        elif code in (0, 1) or (code == 2 and not (err or "").strip().startswith("LibClamAV Error")):
            self._send("security-high-symbolic", _(f"Aucune menace sur {name}", f"No threats on {name}",
                                                  f"Keine Bedrohung auf {name}"), "", actions, hints, (uri, path, name), rid)
        else:
            detail = ((err or "").strip().splitlines() or [""])[-1]
            self._send("dialog-error", _(f"Analyse impossible : {name}", f"Scan failed: {name}",
                                         f"Prüfung fehlgeschlagen: {name}"), detail, actions, hints, (uri, path, name), rid)

    def _on_closed(self, _bus, _sender, _path, _iface, _signal, params):
        nid, _reason = params.unpack()
        # GNOME envoie ActionInvoked avant NotificationClosed : on peut oublier la cible
        GLib.timeout_add(2000, lambda: (self.targets.pop(nid, None), False)[1])


def main() -> int:
    loop = GLib.MainLoop()
    notifier = Notifier(loop)
    if "--test" in sys.argv:
        home = os.path.expanduser("~")
        notifier.notify("TEST (SanDisk Cruzer Blade)", "drive-removable-media-usb",
                        GLib.filename_to_uri(home, None), home)
        GLib.timeout_add(1500, lambda: (loop.quit(), False)[1])
        loop.run()
        return 0
    monitor = Gio.VolumeMonitor.get()
    pending: dict[str, tuple] = {}          # URI → (montage le plus récent, minuteur)
    recent: dict[str, int] = {}             # URI → instant de la dernière notification (µs)

    # Téléphone (MTP) : GVfs annonce d'abord le montage brut (nom « mtp »), puis le volume le
    # recouvre d'un montage « ombre » qui porte le vrai nom du téléphone (le brut devient
    # is_shadowed()). On attend un peu que ça se tasse : une seule notification, avec le dernier
    # montage annoncé pour ce dossier et le nom qu'il a au moment de notifier.
    def announce(uri):
        mount = pending.pop(uri)[0]
        if mount.is_shadowed() or not is_external(mount):
            return False
        now = GLib.get_monotonic_time()
        if now - recent.get(uri, 0) < 5_000_000:       # même support déjà annoncé à l'instant
            return False
        recent[uri] = now
        notifier.notify(describe(mount), icon_name(mount.get_icon()), uri, scannable_path(mount))
        return False

    def added(_monitor, mount):
        root = mount.get_root()
        if root is None:
            return
        uri = root.get_uri()
        if uri in pending:
            GLib.source_remove(pending[uri][1])
        pending[uri] = (mount, GLib.timeout_add(1500, announce, uri))
    monitor.connect("mount-added", added)
    # les supports déjà branchés au démarrage de la session ne sont pas annoncés : seulement les nouveaux
    loop.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
