"""Private pipe to the system AT-SPI bindings (also works from pipx)."""
import json
import socket
import subprocess


class Editor:
    def __init__(self, pid):
        self.channel, child = socket.socketpair()
        self.channel.settimeout(1)
        with child:
            self.proc = subprocess.Popen(
                ["/usr/bin/python3", "-I", __file__, str(pid)],
                stdin=child, stdout=child, stderr=subprocess.DEVNULL)

    def _request(self, before, after):
        self.channel.sendall(json.dumps([before, after]).encode() + b"\n")
        if self.channel.recv(1) != b"+":
            raise RuntimeError("Cannot verify editable range")

    def replace(self, before, after):
        self._request(before, after)

    def verify(self, text):
        # Range.replace checks the snapshot and skips edits for equal strings.
        self._request(text, text)

    def enter(self, text):
        self._request(text, None)

    def close(self):
        self.proc.kill()
        self.proc.wait()
        self.channel.close()


class Range:
    def __init__(self, field):
        self.field = field
        text, self.start = field.snapshot()
        self.left, self.right = text[:self.start], text[self.start:]

    def check(self, written):
        if self.field.snapshot() != (self.left + written + self.right, self.start + len(written)):
            raise RuntimeError("Editor changed")

    def replace(self, before, after):
        self.check(before)
        if after is None:
            self.field.enter()
            return
        if before == after:
            return
        # AT-SPI offsets count Unicode characters. Replace the entire owned
        # span so a diff never splits a combining sequence or ZWJ cluster.
        if before:
            self.field.delete(self.start, self.start + len(before))
            self.check("")
        if after:
            self.field.insert(self.start, after)
        self.check(after)


def focused_field(pid, api):
    state = api.StateType

    class Field:
        def snapshot(self):
            node.clear_cache()
            if (node.get_role() not in (api.Role.ENTRY, api.Role.TEXT)
                    or "EditableText" not in node.get_interfaces()):
                raise RuntimeError("Unsafe field role")
            states = node.get_state_set()
            count = node.get_character_count()
            if (not all(states.contains(s) for s in (state.FOCUSED, state.EDITABLE))
                    or node.get_n_selections() != 0 or not 0 <= count <= 65536):
                raise RuntimeError("Unsafe field")
            text = api.Text.get_text(node, 0, count)
            caret = node.get_caret_offset()
            if len(text) != count or not 0 <= caret <= count:
                raise RuntimeError("Unknown offset")
            return text, caret

        def enter(self):
            # Target the field directly. Never synthesize a global keystroke.
            for index in range(node.get_n_actions()):
                if node.get_action_name(index).lower() == "activate":
                    if node.do_action(index):
                        return
                    break
            raise RuntimeError("No verified submit action")

        def delete(self, start, end):
            if not node.delete_text(start, end):
                raise RuntimeError("Delete failed")

        def insert(self, start, text):
            if not node.insert_text(start, text, len(text.encode())):
                raise RuntimeError("Insert failed")

    def children(parent):
        for i in range(min(parent.get_child_count(), 256)):
            child = parent.get_child_at_index(i)
            if child:
                yield child

    stack = [app for app in children(api.get_desktop(0)) if app.get_process_id() == pid]
    for _ in range(512):
        if not stack:
            break
        node = stack.pop()
        if node.get_state_set().contains(state.FOCUSED):
            return Field()
        stack.extend(children(node))
    raise RuntimeError("No focused plain text field")


if __name__ == "__main__":
    import sys

    import gi
    gi.require_version("Atspi", "2.0")
    from gi.repository import Atspi

    Atspi.set_timeout(250, 250)
    editor = Range(focused_field(int(sys.argv[1]), Atspi))
    for line in sys.stdin:
        editor.replace(*json.loads(line))
        sys.stdout.write("+")
        sys.stdout.flush()
