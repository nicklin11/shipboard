"""One recording per Wayland input-method-v2 connection, single seat only.

Small synchronous subset of the Wayland wire protocol. No keyboard grab,
popup, surrounding-text storage or deletion requests.
"""
import os
import select
import socket
import struct
import time


def words(*values):
    return struct.pack(f"={len(values)}I", *values)


def string(data):
    return words(len(data) + 1) + data + bytes(4 - len(data) % 4)


class UnsafeContext(Exception):
    """An observed field cannot safely be replaced by another backend."""


class Preedit:
    TRAIL_LIMIT = 48

    def __init__(self, sock):
        self.sock = sock
        self.globals = {}
        self.serial = 0
        self.active = self.lost = self.visible = False
        self.sensitive = False
        self.context = None
        self.draft_signature = None
        self.final_signature = None
        self.context_change = None
        self.changed = False
        self.reason = None
        # text_change_cause is double-buffered until the next done event.
        self.pending_cause = 0
        self.last_cause = None
        self.trail = []

    def _trail(self, code):
        self.trail.append(code)
        if len(self.trail) > self.TRAIL_LIMIT:
            del self.trail[:-self.TRAIL_LIMIT]

    def send(self, obj, opcode, args=b""):
        self.sock.sendall(words(obj, ((8 + len(args)) << 16) | opcode) + args)

    def read(self, size, deadline):
        buf = bytearray()
        while len(buf) < size:
            self.sock.settimeout(max(0, deadline - time.monotonic()))
            part = self.sock.recv(size - len(buf))
            if not part:
                raise OSError("Wayland disconnected")
            buf.extend(part)
        return buf

    def sync(self):
        # IDs: display 1, registry 2, reusable sync callback 3, seat 4,
        # manager 5, input method 6. Wait for delete_id before reusing 3.
        deadline = time.monotonic() + 0.25
        self.send(1, 0, words(3))
        while True:
            obj, header = struct.unpack("=II", self.read(8, deadline))
            op = header & 65535
            size = header >> 16
            if size < 8 or size % 4:
                raise OSError("Invalid Wayland event")
            data = self.read(size - 8, deadline)
            if obj == 1:
                if op == 0:
                    raise OSError("Wayland protocol error")
                if op == 1 and data == words(3):
                    return
            elif obj == 2:
                name, = struct.unpack_from("=I", data)
                if op == 0:
                    self.globals[name] = bytes(data[8:]).split(b"\0", 1)[0]
                elif self.globals.pop(name, None) in (b"wl_seat", b"zwp_input_method_manager_v2"):
                    self.lost = True
            elif obj == 6:
                self.event(op, data)

    def _note(self, reason):
        if self.reason is None:
            self.reason = reason

    def event(self, op, data):
        if op == 0:  # activate
            if self.active:
                self._note("activate_while_active")
                self._trail("activate_while_active")
            else:
                self._trail("activate")
            self.lost |= self.active
            self.active = True
            self.pending_cause = 0
            self.last_cause = None
        elif op == 1:  # deactivate
            self._note("deactivate")
            self._trail("deactivate")
            self.lost = True
        elif op == 6:  # unavailable
            self._note("unavailable")
            self._trail("unavailable")
            self.lost = True
        elif op == 2:  # surrounding_text, cursor and anchor in UTF-8 bytes
            size, = struct.unpack_from("=I", data)
            cursor, anchor = struct.unpack("=II", data[-8:])
            cause = {0: "im", 1: "other"}.get(self.pending_cause, f"cause{self.pending_cause}")
            if not size or 4 + ((size + 3) & ~3) + 8 != len(data) or cursor >= size:
                self.last_cause = cause
                self._note("surrounding_text_malformed")
                self._trail("ctx_malformed")
                self.changed = True
                return
            # Ignore wire padding and keep no surrounding text.
            context = (hash(bytes(data[4:4 + size])), cursor)
            if cursor != anchor:
                self.last_cause = cause
                self._note("surrounding_text_selection")
                self._trail(f"ctx_{cause}_selection")
                self.changed = True
            elif self.context is not None and context != self.context:
                # During submit verification a client may echo our own
                # final insertion. Consume this exception at most once.
                if self.final_signature and not self.changed:
                    length, signature = self.final_signature
                    self.final_signature = None
                    before, pos = self.context
                    text = bytes(data[4:3 + size])
                    if (cursor == pos + length and hash(text[pos:cursor]) == signature
                            and hash(text[:pos] + text[cursor:] + b"\0") == before):
                        self.context = context
                        return
                change = self._classify_change(bytes(data[4:3 + size]), cursor)
                if not self.changed:
                    self.context_change = change
                self.last_cause = cause
                self._trail(f"ctx_{cause}_{self._change_code(change)}")
                self._note("surrounding_text_changed")
                self.changed = True
            elif self.context is None:
                self._trail("ctx_initial")
            self.context = context
        elif op == 3:  # text_change_cause, applied with the following done
            if len(data) == 4:
                self.pending_cause, = struct.unpack_from("=I", data)
                cause_code = {0: "im", 1: "other"}.get(self.pending_cause, "unknown")
                self._trail(f"cause_{cause_code}")
        elif op == 4:
            hints, purpose = struct.unpack("=II", data)
            if hints & 0xc0 or purpose in (8, 9):
                self._note("content_type_sensitive")
                self._trail("content_sensitive")
                self.sensitive = True
        elif op == 5:
            self.serial += 1
            self.pending_cause = 0

    @staticmethod
    def _change_code(label):
        return {
            "cursor": "cursor",
            "draft_inserted": "insert",
            "draft_suffix": "suffix",
            "empty": "empty",
            "same_cursor": "samepos",
            "other": "other",
        }.get(label, "unknown")

    def _classify_change(self, text, cursor):
        # Compare in memory only. Log neither bytes, offsets nor fingerprints.
        before, pos = self.context
        if before == hash(text + b"\0"):
            return "cursor"
        if self.draft_signature:
            length, signature = self.draft_signature
            if (cursor == pos + length and hash(text[pos:cursor]) == signature
                    and hash(text[:pos] + text[cursor:] + b"\0") == before):
                return "draft_inserted"
            if cursor >= length and hash(text[cursor-length:cursor]) == signature:
                return "draft_suffix"
        if not text:
            return "empty"
        return "same_cursor" if cursor == pos else "other"

    def bind(self):
        self.send(1, 1, words(2))
        self.sync()
        for obj, interface in enumerate((b"wl_seat", b"zwp_input_method_manager_v2"), 4):
            names = [name for name, value in self.globals.items() if value == interface]
            if len(names) != 1:
                return False
            self.send(2, 0, words(names[0]) + string(interface) + words(1, obj))
        self.send(5, 0, words(4, 6))
        self.sync()
        # Niri sends text-input enter only after binding the IME.
        deadline = time.monotonic() + 0.15
        while not self.lost and not (self.active and self.serial):
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([self.sock], [], [], remaining)[0]:
                break
            self.sync()
        return self.active and self.serial and not self.lost

    def update(self, text, final=False, *, cancelled=None, verify_final=False):
        self.sync()
        if self.lost or self.sensitive or (self.changed and (text or final)):
            reason = self.reason or ("sensitive" if self.sensitive else "context_changed")
            raise OSError(f"Input context blocked: {reason}")
        data = text.encode()
        if len(data) > 4000:
            if final:
                raise OSError("Final exceeds Wayland message limit")
            data = data[-4000:].decode(errors="ignore").encode()
        draft = b"" if final else data
        if cancelled and cancelled():
            return False
        self.send(6, 1, string(draft) + words(len(draft), len(draft)))
        if final:
            self.send(6, 0, string(data))
        self.draft_signature = (len(draft), hash(draft)) if draft else None
        self.visible = bool(draft)
        self.send(6, 3, words(self.serial))
        if final and verify_final and self.context is not None:
            self.final_signature = len(data), hash(data)
        self.sync()
        if self.lost or self.sensitive:
            reason = self.reason or ("sensitive" if self.sensitive else "context_lost")
            raise OSError(f"Input context lost: {reason}")
        return True

    def close(self):
        try:
            if self.visible and not (self.lost or self.sensitive or self.changed):
                self.update("")
        except (OSError, struct.error):
            pass
        finally:
            self.sock.close()


def connect():
    display = os.getenv("WAYLAND_DISPLAY")
    if not display:
        return None
    try:
        ime = Preedit(socket.socket(socket.AF_UNIX))
    except OSError:
        return None
    try:
        ime.sock.settimeout(0.25)
        ime.sock.connect(os.path.join(os.environ["XDG_RUNTIME_DIR"], display))
        if ime.bind():
            return ime
    except (OSError, KeyError, struct.error):
        pass
    ime.close()
    if ime.active or ime.sensitive or ime.lost or ime.changed:
        raise UnsafeContext
    return None
