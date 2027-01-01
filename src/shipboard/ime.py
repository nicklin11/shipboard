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
        self.draft_context = None
        self.final_signature = None
        self.context_change = None
        self.changed = False
        self.reason = None
        # text_change_cause is double-buffered until the next done event.
        self.pending_cause = None
        self.pending_change = None
        self.previous_draft = None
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
            self.pending_cause = None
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
            if len(data) < 16:
                self._block("surrounding_text_malformed", "malformed")
                return
            size, = struct.unpack_from("=I", data)
            cursor, anchor = struct.unpack("=II", data[-8:])
            if (not size or 4 + ((size + 3) & ~3) + 8 != len(data)
                    or cursor >= size or data[3 + size] != 0):
                self._block("surrounding_text_malformed", "malformed")
                return
            text = bytes(data[4:3 + size])
            context = (hash(text + b"\0"), cursor)
            if cursor != anchor:
                self._block("surrounding_text_selection", "selection")
            elif self.pending_change:
                self._block("surrounding_text_changed", "multiple")
            elif self.context is None:
                self._trail("ctx_initial")
                self.context = context
            elif context != self.context and not self.changed:
                # The compositor can send the cause AFTER surrounding_text.
                # Keep only a classification until done, never the field bytes.
                change = self._classify_change(text, cursor)
                if (change in ("draft_at_anchor", "break_added", "break_removed")
                        and self.visible and self.active
                        and self.draft_context == self.context):
                    # IM-caused structural echo at the original anchor (draft
                    # reflected as preedit, or a compositor/editor line-break
                    # side effect) keeps the original baseline.
                    self.pending_change = change
                elif self.final_signature and self._matches(text, cursor, self.final_signature):
                    self.final_signature = None
                    self.context = context
                else:
                    self._block("surrounding_text_changed", change)
        elif op == 3:
            cause = {words(0): "im", words(1): "other"}.get(bytes(data), "unknown")
            self.pending_cause = cause if self.pending_cause is None else "unknown"
            self._trail(f"cause_{self.pending_cause}")
        elif op == 4:
            hints, purpose = struct.unpack("=II", data)
            if hints & 0xc0 or purpose in (8, 9):
                self._note("content_type_sensitive")
                self._trail("content_sensitive")
                self.sensitive = True
        elif op == 5:
            self.serial += 1
            if self.pending_change:
                if (self.pending_change in ("draft_at_anchor", "break_added", "break_removed")
                        and self.pending_cause == "im"
                        and not (self.changed or self.lost or self.sensitive)):
                    # Keep the original baseline. The next revision must
                    # independently match both sides and its own exact draft
                    # (or the same structural break side effect at anchor).
                    self._trail("ctx_im_echo")
                else:
                    self._block("surrounding_text_changed", self.pending_change)
                    self.last_cause = self.pending_cause or "missing"
                    self._trail(f"ctx_{self.last_cause}_{self._change_code(self.pending_change)}")
                self.pending_change = None
            self.pending_cause = None

    def _block(self, reason, change):
        if not self.changed:
            self.context_change = change
            self.pending_change = change
            self._note(reason)
            self.changed = True

    def _matches(self, text, cursor, signature, *, anchored=False):
        before, pos = self.context
        length, fingerprint = signature
        end = pos + length
        return (cursor == (pos if anchored else end) and end <= len(text)
                and hash(text[pos:end]) == fingerprint
                and hash(text[:pos] + text[end:] + b"\0") == before)

    @staticmethod
    def _change_code(label):
        return {
            "draft_inserted": "insert",
            "draft_suffix": "suffix",
            "same_cursor": "samepos",
        }.get(label, label)

    def _classify_change(self, text, cursor):
        # Compare in memory only. Log neither bytes, offsets nor fingerprints.
        before, pos = self.context
        if before == hash(text + b"\0"):
            return "cursor"
        if self.draft_signature:
            length, signature = self.draft_signature
            if self._matches(text, cursor, self.draft_signature):
                return "draft_inserted"
            if self._matches(text, cursor, self.draft_signature, anchored=True):
                return "draft_at_anchor"
            if self.previous_draft and self._matches(text, cursor, self.previous_draft, anchored=True):
                return "previous_at_anchor"
            if cursor >= length and hash(text[cursor-length:cursor]) == signature:
                return "draft_suffix"
        if cursor == pos:
            if hash(text[:pos] + b"\n" + text[pos:] + b"\0") == before:
                return "break_removed"
            if text[pos:pos+1] == b"\n" and hash(text[:pos] + text[pos+1:] + b"\0") == before:
                return "break_added"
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
        if self.pending_change:
            self._block("surrounding_text_changed", self.pending_change)
        if self.lost or self.sensitive or self.changed:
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
        self.draft_context = self.context
        self.previous_draft = self.draft_signature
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
