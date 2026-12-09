#!/usr/bin/env python3
"""Exercise clipboard integration against isolated data-control-only Wayland servers."""

import array
import ctypes
import os
from pathlib import Path
import select
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest


CB = str(Path(sys.argv.pop(1)).resolve())


def uint(value):
    return struct.pack("=I", value)


def string(value):
    data = value.encode() + b"\0"
    return uint(len(data)) + data + b"\0" * (-len(data) % 4)


def read_string(data, offset):
    size = struct.unpack_from("=I", data, offset)[0]
    return data[offset + 4:offset + 3 + size].decode(), offset + 4 + (size + 3) // 4 * 4


class Compositor:
    def __init__(self, directory, protocols, clipboard=None):
        self.protocols = protocols
        self.clipboard = clipboard
        self.clipboard_version = 0
        self.primary_clipboard = None
        self.primary_version = 0
        self.clipboard_on_receive = None
        self.selections = []
        self.devices = []
        self.receives = []
        self.destroyed_offers = []
        self.published = []
        self.requests = []
        self.errors = []
        self.condition = threading.Condition()
        self.stopping = threading.Event()
        self.listener = socket.socket(socket.AF_UNIX)
        self.listener.bind(str(Path(directory) / "wayland-test"))
        self.listener.listen()
        self.listener.settimeout(0.1)
        self.clients = []
        self.disconnections = {}
        self.threads = []
        self.thread = threading.Thread(target=self.accept)
        self.thread.start()

    def accept(self):
        while not self.stopping.is_set():
            try:
                client, _ = self.listener.accept()
            except socket.timeout:
                continue
            self.clients.append(client)
            self.disconnections[client] = threading.Event()
            thread = threading.Thread(target=self.handle, args=(client,))
            self.threads.append(thread)
            thread.start()

    @staticmethod
    def send(client, object_id, opcode, data=b"", fd=None):
        message = uint(object_id) + uint(((len(data) + 8) << 16) | opcode) + data
        ancillary = [] if fd is None else [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array("i", [fd]))]
        count = client.sendmsg([message], ancillary)
        if count < len(message):
            client.sendall(message[count:])

    def handle(self, client):
        objects = {1: "wl_display"}
        sources = {}
        offers = {}
        next_offer = 0xFF000000
        device = None
        offer_interface = None
        last_version = -1
        last_primary_version = 0
        descriptors = []
        buffer = b""

        def send_selection(clipboard, opcode):
            nonlocal next_offer
            if clipboard is None:
                self.send(client, device, opcode, uint(0))
                return
            offer = next_offer
            next_offer += 1
            objects[offer] = offer_interface
            offers[offer] = clipboard
            self.send(client, device, 0, uint(offer))
            for mime in clipboard:
                self.send(client, offer, 0, string(mime))
            self.send(client, device, opcode, uint(offer))

        def publish():
            nonlocal last_version, last_primary_version
            with self.condition:
                if device is None:
                    return
                if last_version != self.clipboard_version:
                    send_selection(self.clipboard, 1)
                    last_version = self.clipboard_version
                    self.published.append((client, last_version))
                if last_primary_version != self.primary_version and offer_interface.startswith("ext_"):
                    send_selection(self.primary_clipboard, 3)
                    last_primary_version = self.primary_version
                self.condition.notify_all()

        try:
            while not self.stopping.is_set():
                publish()
                if not select.select([client], [], [], 0.1)[0]:
                    continue
                chunk, ancillary, _, _ = client.recvmsg(65536, socket.CMSG_SPACE(16 * array.array("i").itemsize))
                for level, kind, value in ancillary:
                    if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
                        received = array.array("i")
                        received.frombytes(value)
                        descriptors.extend(received)
                if not chunk:
                    return
                buffer += chunk
                while len(buffer) >= 8:
                    object_id, header = struct.unpack_from("=II", buffer)
                    size, opcode = header >> 16, header & 0xFFFF
                    if len(buffer) < size:
                        break
                    data, buffer = buffer[8:size], buffer[size:]
                    interface = objects[object_id]
                    self.requests.append((interface, opcode))
                    if interface == "wl_display" and opcode == 1:
                        registry = struct.unpack("=I", data)[0]
                        objects[registry] = "wl_registry"
                        self.send(client, registry, 0, uint(1) + string("wl_seat") + uint(1))
                        for name, protocol in enumerate(self.protocols, 2):
                            self.send(client, registry, 0, uint(name) + string(protocol) + uint(1))
                    elif interface == "wl_display" and opcode == 0:
                        callback = struct.unpack("=I", data)[0]
                        self.send(client, callback, 0, uint(1))
                        self.send(client, 1, 1, uint(callback))
                    elif interface == "wl_registry" and opcode == 0:
                        bound_interface, offset = read_string(data, 4)
                        _, new_id = struct.unpack_from("=II", data, offset)
                        objects[new_id] = bound_interface
                    elif interface.endswith("data_control_manager_v1"):
                        if opcode == 0:
                            source = struct.unpack("=I", data)[0]
                            objects[source] = interface.replace("manager", "source")
                            sources[source] = []
                        elif opcode == 1:
                            device, _ = struct.unpack("=II", data)
                            objects[device] = interface.replace("manager", "device")
                            offer_interface = interface.replace("manager", "offer")
                            with self.condition:
                                self.devices.append((client, device))
                                self.condition.notify_all()
                            publish()
                    elif interface.endswith("data_control_offer_v1") and opcode == 0:
                        mime, _ = read_string(data, 0)
                        fd = descriptors.pop(0)
                        try:
                            if self.clipboard_on_receive is not None:
                                self.set_clipboard(self.clipboard_on_receive)
                                self.clipboard_on_receive = None
                                publish()
                            os.write(fd, offers[object_id][mime])
                        finally:
                            os.close(fd)
                        with self.condition:
                            self.receives.append((client, object_id, mime))
                            self.condition.notify_all()
                    elif interface.endswith("data_control_offer_v1") and opcode == 1:
                        del offers[object_id]
                        del objects[object_id]
                        with self.condition:
                            self.destroyed_offers.append((client, object_id))
                            self.condition.notify_all()
                    elif interface.endswith("data_control_source_v1") and opcode == 0:
                        mime, _ = read_string(data, 0)
                        sources[object_id].append(mime)
                    elif interface.endswith("data_control_device_v1") and opcode == 0:
                        source = struct.unpack("=I", data)[0]
                        with self.condition:
                            self.selections.append((client, source, sources[source], objects[source]))
                            self.condition.notify_all()
                    elif interface.endswith("data_control_device_v1") and opcode == 1:
                        device = None
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as error:
            with self.condition:
                self.errors.append(error)
                self.condition.notify_all()
        finally:
            for fd in descriptors:
                os.close(fd)
            self.disconnections[client].set()

    def set_clipboard(self, clipboard):
        with self.condition:
            self.clipboard = clipboard
            self.clipboard_version += 1
            return self.clipboard_version

    def set_primary_clipboard(self, clipboard):
        with self.condition:
            self.primary_clipboard = clipboard
            self.primary_version += 1

    def selection(self):
        with self.condition:
            ready = self.condition.wait_for(lambda: self.selections or self.errors, timeout=10)
            if self.errors:
                raise self.errors[0]
            if not ready:
                raise AssertionError("Clipboard writer never set a data-control selection")
            return self.selections[-1]

    def receive(self, mime):
        client, source, offered, _ = self.selection()
        if mime not in offered:
            raise AssertionError(f"{mime} was not advertised: {offered}")
        read_fd, write_fd = os.pipe()
        try:
            self.send(client, source, 0, string(mime), write_fd)
        finally:
            os.close(write_fd)
        chunks = []
        try:
            while True:
                if not select.select([read_fd], [], [], 10)[0]:
                    raise AssertionError("Clipboard transfer timed out")
                chunk = os.read(read_fd, 65536)
                if not chunk:
                    return b"".join(chunks)
                chunks.append(chunk)
        finally:
            os.close(read_fd)

    def close(self):
        self.stopping.set()
        self.thread.join()
        for thread in self.threads:
            thread.join()
        for client in self.clients:
            client.close()
        self.listener.close()


@unittest.skipUnless(sys.platform == "linux", "Isolated daemon cleanup requires Linux")
class ClipboardDataControl(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Adopt cb's daemon children so cleanup cannot leave background processes behind.
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(36, 1, 0, 0, 0) != 0:
            raise OSError(ctypes.get_errno(), "Unable to become a child subreaper")

    @staticmethod
    def stop_children():
        children = Path(f"/proc/{os.getpid()}/task/{os.getpid()}/children").read_text().split()
        for child in children:
            pid = int(child)
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            os.waitpid(pid, 0)

    @staticmethod
    def environment(directory):
        environment = os.environ.copy()
        environment.pop("DISPLAY", None)
        environment.pop("WAYLAND_SOCKET", None)
        for name in ("CLIPBOARD_NOGUI", "CLIPBOARD_REQUIREX11", "CLIPBOARD_NO_FORK", "CLIPBOARD_FORCETTY"):
            environment.pop(name, None)
        environment.update({
            "XDG_RUNTIME_DIR": directory,
            "XDG_SESSION_TYPE": "wayland",
            "WAYLAND_DISPLAY": "wayland-test",
            "CLIPBOARD_TMPDIR": directory,
            "CLIPBOARD_PERSISTDIR": directory,
            "CLIPBOARD_REQUIREWAYLAND": "1",
            "CLIPBOARD_NOAUDIO": "1",
            "CLIPBOARD_NOREMOTE": "1",
        })
        return environment

    def exercise(self, protocols, payload, mime):
        with tempfile.TemporaryDirectory(prefix="cb-data-control-") as directory:
            compositor = Compositor(directory, protocols)
            environment = self.environment(directory)
            with tempfile.TemporaryFile() as output:
                process = subprocess.Popen(
                    [CB, "copy"],
                    env=environment,
                    stdin=subprocess.PIPE,
                    stdout=output,
                    stderr=output,
                    start_new_session=True,
                )
                try:
                    process.communicate(payload, timeout=15)
                    output.seek(0)
                    diagnostic = output.read().decode(errors="replace")
                    self.assertEqual(process.returncode, 0, diagnostic)
                    self.assertEqual(compositor.receive(mime), payload)
                    self.assertEqual(compositor.receive(mime), payload)
                    selected_client, source, _, selected_interface = compositor.selection()
                    preferred = "ext_data_control_manager_v1" if "ext_data_control_manager_v1" in protocols else protocols[0]
                    self.assertEqual(
                        selected_interface,
                        preferred.replace("manager", "source"),
                    )
                    self.assertFalse(any(name == "wl_compositor" for name, _ in compositor.requests))
                    self.assertFalse(compositor.errors, compositor.errors)
                    compositor.send(selected_client, source, 1)
                    self.assertTrue(compositor.disconnections[selected_client].wait(5), "Cancelled writer did not exit")
                finally:
                    try:
                        os.killpg(process.pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                    process.wait(timeout=5)
                    self.stop_children()
                    compositor.close()

    def test_ext_writes_without_a_surface(self):
        self.exercise(["ext_data_control_manager_v1"], b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 1024, "image/png")

    def test_wlr_writes_without_a_surface(self):
        self.exercise(["zwlr_data_control_manager_v1"], b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 1024, "image/png")

    def test_ext_is_preferred_when_both_are_available(self):
        self.exercise(["zwlr_data_control_manager_v1", "ext_data_control_manager_v1"], b"short text", "text/plain;charset=utf-8")

    def exercise_import(self, protocol, mime, background=False):
        with tempfile.TemporaryDirectory(prefix="cb-data-control-") as directory:
            source = Path(directory) / "new file.txt"
            source.write_bytes(b"File copied in a file manager\n")
            uri = source.as_uri().encode() + b"\r\n"
            clipboard = {mime: b"copy\n" + uri if mime == "x-special/gnome-copied-files" else uri}
            compositor = Compositor(directory, [protocol], None if background else clipboard)
            environment = self.environment(directory)
            environment["DISPLAY"] = "invalid-test-display"
            old_entry = Path(directory) / "Clipboard/0/data/0"
            old_entry.mkdir(parents=True)
            (old_entry / "old file.txt").write_text("Previously copied file\n")
            try:
                result = subprocess.run(
                    [CB, "info" if background else "show"],
                    env=environment,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=15,
                )
                diagnostic = (result.stdout + result.stderr).decode(errors="replace")
                self.assertEqual(result.returncode, 0, diagnostic)
                self.assertNotIn("Found getX11Clipboard", diagnostic)
                if not background:
                    self.assertIn(source.name, diagnostic)
                    self.assertNotIn("old file.txt", diagnostic)
                else:
                    compositor.set_clipboard(clipboard)
                deadline = time.monotonic() + (5 if background else 0)
                while True:
                    imported = list((old_entry.parent).glob("*/new file.txt"))
                    if imported or time.monotonic() >= deadline:
                        break
                    time.sleep(0.05)
                self.assertTrue(imported, f"File manager selection was not imported: {diagnostic}")
                self.assertEqual(imported[0].read_bytes(), source.read_bytes())
                status = subprocess.run(
                    [CB, "status"],
                    env=environment,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=15,
                )
                self.assertEqual(status.returncode, 0, status.stderr.decode(errors="replace"))
                self.assertFalse(compositor.errors, compositor.errors)
                self.assertFalse(any(name == "wl_compositor" for name, _ in compositor.requests))
            finally:
                self.stop_children()
                compositor.close()

    def test_show_refreshes_ext_file_selection_immediately(self):
        self.exercise_import("ext_data_control_manager_v1", "x-special/gnome-copied-files")

    def test_show_refreshes_wlr_file_selection_immediately(self):
        self.exercise_import("zwlr_data_control_manager_v1", "text/uri-list")

    def test_file_selection_is_imported_in_the_background(self):
        self.exercise_import("ext_data_control_manager_v1", "x-special/gnome-copied-files", background=True)

    def exercise_watch(self, protocol, replace_during_transfer=False):
        with tempfile.TemporaryDirectory(prefix="cb-data-control-") as directory:
            compositor = Compositor(directory, [protocol], {"text/plain": b"first selection"})
            if replace_during_transfer:
                compositor.clipboard_on_receive = {"text/plain": b"replacement during transfer"}
            environment = self.environment(directory)
            data = Path(directory) / "Clipboard/0/data"

            def wait_for(predicate, message):
                deadline = time.monotonic() + 5
                while not predicate():
                    if compositor.errors:
                        raise compositor.errors[0]
                    if time.monotonic() >= deadline:
                        self.fail(message)
                    time.sleep(0.02)

            def imported(text):
                return any(entry.read_bytes() == text for entry in data.glob("*/rawdata.clipboard"))

            try:
                result = subprocess.run(
                    [CB, "info"],
                    env=environment,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=15,
                )
                self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
                wait_for(lambda: imported(b"first selection"), "Initial selection was not imported")
                if replace_during_transfer:
                    wait_for(
                        lambda: imported(b"replacement during transfer"),
                        "Selection arriving during a transfer was lost",
                    )
                self.assertEqual(len(compositor.devices), 1)
                client, device = compositor.devices[0]
                self.assertFalse(compositor.disconnections[client].is_set(), "Watcher closed its connection")

                if protocol.startswith("ext_"):
                    compositor.set_primary_clipboard({"text/plain": b"primary selection"})
                    wait_for(
                        lambda: len(compositor.destroyed_offers) >= (2 if replace_during_transfer else 1),
                        "Unused primary-selection offer was not destroyed",
                    )
                    self.assertFalse(imported(b"primary selection"))

                for number in range(3):
                    text = f"updated selection {number}".encode()
                    compositor.set_clipboard({"text/plain": text})
                    wait_for(lambda: imported(text), "Clipboard notification was not imported")

                clear_version = compositor.set_clipboard(None)
                wait_for(
                    lambda: (client, clear_version) in compositor.published,
                    "Cleared selection was not published",
                )
                wait_for(
                    lambda: len(compositor.destroyed_offers) == len(compositor.receives) + int(protocol.startswith("ext_")),
                    "Obsolete clipboard offers were not destroyed",
                )
                compositor.set_clipboard({"text/plain": b"selection after clear"})
                wait_for(lambda: imported(b"selection after clear"), "Watcher stopped after a cleared selection")
                self.assertEqual(len(compositor.devices), 1, "Watcher reconnected instead of using notifications")
                self.assertTrue(all(connection is client for connection, _, _ in compositor.receives))
                self.assertFalse(any(name == "wl_compositor" for name, _ in compositor.requests))
                self.assertFalse(compositor.errors, compositor.errors)
                compositor.send(client, device, 2)
                self.assertTrue(compositor.disconnections[client].wait(5), "Finished watcher did not exit")
            finally:
                self.stop_children()
                compositor.close()

    def test_ext_watches_multiple_selections_on_one_connection(self):
        self.exercise_watch("ext_data_control_manager_v1")

    def test_wlr_watches_multiple_selections_on_one_connection(self):
        self.exercise_watch("zwlr_data_control_manager_v1")

    def test_selection_replaced_during_transfer_remains_valid(self):
        self.exercise_watch("ext_data_control_manager_v1", replace_during_transfer=True)


if __name__ == "__main__":
    unittest.main()
