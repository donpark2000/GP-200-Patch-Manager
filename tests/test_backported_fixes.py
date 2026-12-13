"""Fixes brought over from the GP-200 & GP-50 Patch Manager (2026-12-12),
each found on real hardware there:

1. Valeton's PARM header at 0x28 in every exported file (without it
   Valeton's editor can't import the file).
2. A Style past Valeton's 20-entry list (0x3C >= 20) is written as 0 and
   said (such a value crashes Valeton's GP-200 software).
3. A write stops at once when the pedal is unplugged, instead of retrying
   every remaining slot against a pedal that isn't there.

Hardware-free: a fake Device stands in for the pedal. The fake's dumps start
with the 6 bytes a real dump starts with (00 00 04 00 01 00), not with a
.prst file's own bytes at 0x28: the fakes cut from files hid fix 1 for
months.
"""
import importlib.util, io, contextlib, os, struct, tempfile, atexit, shutil, types
from pathlib import Path

GP200_PATH = str(Path(__file__).resolve().parent.parent / "gp200.py")
spec = importlib.util.spec_from_file_location("gp200", GP200_PATH)
gp200 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gp200)

failures = []
def check(name, cond):
    print(("[PASS] " if cond else "[FAIL] ") + name)
    if not cond:
        failures.append(name)

_tmp = tempfile.mkdtemp(prefix="gp200_test_")
atexit.register(shutil.rmtree, _tmp, ignore_errors=True)
os.chdir(_tmp)

# No real waiting: the write loop's pauses don't matter to these checks.
gp200.time.sleep = lambda s: None

skeleton = gp200.resolve_skeleton_bytes(None)
START, CK = gp200.CONTENT_FILE_START, gp200.CHECKSUM_OFF
HEADER = bytes([0x4D, 0x52, 0x41, 0x50, 0x94, 0x04])  # "MRAP" 94 04, as Valeton's files have
DUMP_HEAD = bytes([0x00, 0x00, 0x04, 0x00, 0x01, 0x00])  # a real dump's first 6 bytes

def checksum_ok(b):
    return struct.unpack_from(">H", b, CK)[0] == gp200.prst_checksum(b)

def make_prst(name=b"Test", style=None, header=True):
    out = bytearray(skeleton)
    out[0x44:0x54] = (name + b"\x00" * 16)[:16]
    if style is not None:
        out[0x3C] = style
    if not header:
        out[0x28:0x2E] = DUMP_HEAD  # as this tool's exports were before the fix
    struct.pack_into(">H", out, CK, gp200.prst_checksum(out))
    return bytes(out)

def dump_of(file_bytes):
    """What the pedal sends back for a stored patch: its own head, then the content."""
    return DUMP_HEAD + bytes(file_bytes[START + 6:CK])


# ---- 1. PARM header -------------------------------------------------------
check("the skeleton itself has Valeton's header (so a test can't pass by luck)",
      bytes(skeleton[0x28:0x2E]) == HEADER)
src = make_prst(b"Header", style=5)
built = gp200.build_prst_from_dump(dump_of(src), "x", skeleton)
check("export from a real-looking dump: Valeton's PARM header at 0x28", built[0x28:0x2E] == HEADER)
check("export: the rest of the dump still laid out from 0x2E", built[0x2E:CK] == src[0x2E:CK])
check("export: checksum right", checksum_ok(built))
# A skeleton without the header (an older export given as --skeleton) still gives one.
old_skel = make_prst(header=False)
check("export on a skeleton without the header still writes it",
      gp200.build_prst_from_dump(dump_of(src), "x", old_skel)[0x28:0x2E] == HEADER)
normalized = gp200.normalize_export_dynamic_fields(built)
check("export normalization keeps the header", normalized[0x28:0x2E] == HEADER)
if hasattr(gp200, "has_parm_header"):
    check("has_parm_header: a Valeton/new file yes, an older export no",
          gp200.has_parm_header(built) and not gp200.has_parm_header(make_prst(header=False)))
else:
    check("has_parm_header exists", False)
# With or without the header, the upload sends the same bytes (it starts at 0x2E).
check("upload image is byte-identical with and without the header",
      gp200.build_upload_image(make_prst(header=True), 7) == gp200.build_upload_image(make_prst(header=False), 7))


# ---- A fake pedal for upload / apply-template -------------------------------
class FakeDevice:
    """Stores what's written; `unplug_at` = the write number (1-based) during
    which the pedal disappears. After that, sends go nowhere and reads get no
    answer, as a real unplugged pedal's do."""
    instances = []
    unplug_at = None
    send_raises = False

    def __init__(self, port_substr, debug=False):
        self.debug = debug
        self.present = True
        self.stored = {}
        self.writes = []
        self.closed = False
        FakeDevice.instances.append(self)

    def read_name(self, slot, retries=1):
        if not self.present:
            raise TimeoutError("no response")
        return "Old"

    def write_slot(self, slot, file_bytes, currently_active, commit=False):
        self.writes.append(slot)
        if FakeDevice.unplug_at is not None and len(self.writes) >= FakeDevice.unplug_at:
            self.present = False
            if FakeDevice.send_raises:
                raise OSError("the device is not connected")
            return
        self.stored[slot] = bytes(file_bytes)

    def verify_write_full(self, slot, file_bytes, skeleton_bytes, ignore_dead_bytes=True):
        if not self.present or slot not in self.stored:
            return False, None, "(no response)", None
        rt = gp200.build_prst_from_dump(dump_of(self.stored[slot]), "verify", skeleton_bytes)
        mm = gp200.diff_prst_content(file_bytes, rt)
        return not mm, mm, gp200.prst_file_name(rt), rt

    def port_present(self):
        return self.present

    def close(self):
        self.closed = True

gp200.Device = FakeDevice

def run(fn, args):
    out = io.StringIO()
    code = 0
    with contextlib.redirect_stdout(out):
        try:
            fn(args)
        except SystemExit as e:
            code = e.code
    return out.getvalue(), code

def upload_args(*targets):
    return types.SimpleNamespace(targets=list(targets), port=None, debug=False, force=True,
                                 method="flash", commit=False)

def reset_fake(unplug_at=None, send_raises=False):
    FakeDevice.instances.clear()
    FakeDevice.unplug_at = unplug_at
    FakeDevice.send_raises = send_raises


# ---- 2. Style past Valeton's list -----------------------------------------
Path("s20.prst").write_bytes(make_prst(b"Style20", style=20))
Path("s19.prst").write_bytes(make_prst(b"Style19", style=19))
s20_before = Path("s20.prst").read_bytes()
reset_fake()
text, code = run(gp200.cmd_upload, upload_args("s20.prst", "s19.prst", "60-A"))
dev = FakeDevice.instances[0]
w20, w19 = dev.stored.get(gp200.label_to_slot("60-A")), dev.stored.get(gp200.label_to_slot("60-B"))
check("upload: Style 20 is written as 0", w20 is not None and w20[0x3C] == 0)
check("upload: only Style and the checksum differ from the file",
      w20 is not None and [i for i in range(len(w20)) if w20[i] != s20_before[i]] in ([0x3C, CK], [0x3C, CK + 1], [0x3C, CK, CK + 1]))
check("upload: the written copy's checksum is right", w20 is not None and checksum_ok(w20))
check("upload: Style 19 (the last in the list, 'User 8') is kept", w19 is not None and w19[0x3C] == 19)
check("upload: the user's file is untouched", Path("s20.prst").read_bytes() == s20_before)
check("upload: the note names the slot and the Style",
      "60A: Style 20 isn't in Valeton's list (it crashes Valeton's editor); written as none." in text)
check("upload: Style 19 gives no note", "Style 19" not in text)
check("upload: both verified, exit 0", code in (0, None) and text.count("verified byte-for-byte") == 2)

reset_fake()
text, code = run(gp200.cmd_apply_template, types.SimpleNamespace(
    file="s20.prst", start="61-A", end="61-C", port=None, debug=False, force=True, method="flash", commit=False))
dev = FakeDevice.instances[0]
check("apply-template: every slot gets Style 0",
      len(dev.stored) == 3 and all(b[0x3C] == 0 for b in dev.stored.values()))
check("apply-template: the note is said once", text.count("Style 20 isn't in Valeton's list") == 1)
reset_fake()
text, _ = run(gp200.cmd_apply_template, types.SimpleNamespace(
    file="s19.prst", start="61-A", end="61-A", port=None, debug=False, force=True, method="flash", commit=False))
check("apply-template: a Style in the list says nothing", "Valeton's list" not in text)


# ---- 3. Unplugged mid-write --------------------------------------------------
names = []
for i in range(5):
    n = f"{i + 1}_P{i}.prst"
    Path(n).write_bytes(make_prst(f"P{i}".encode()))
    names.append(n)

for send_raises in (False, True):
    how = "sends raise" if send_raises else "sends go nowhere"
    reset_fake(unplug_at=3, send_raises=send_raises)
    text, code = run(gp200.cmd_upload, upload_args(*names, "62-A"))
    dev = FakeDevice.instances[0]
    check(f"unplugged during the 3rd write ({how}): no write after it", dev.writes == [gp200.label_to_slot(l) for l in ("62A", "62B", "62C")])
    check(f"unplugged ({how}): exits non-zero", code not in (0, None))
    msg = str(code)
    check(f"unplugged ({how}): says how many were verified and which wasn't confirmed",
          "Stopped: the pedal was disconnected. 2 of 5 verified; 62C wasn't confirmed; the rest were not written." in msg)
    check(f"unplugged ({how}): the ports were closed", dev.closed)

reset_fake(unplug_at=2)
text, code = run(gp200.cmd_apply_template, types.SimpleNamespace(
    file="s19.prst", start="63-A", end="63-D", port=None, debug=False, force=True, method="flash", commit=False))
dev = FakeDevice.instances[0]
check("apply-template unplugged during the 2nd write: stops there", len(dev.writes) == 2)
check("apply-template unplugged: 1 of 4 verified, 63B not confirmed",
      "1 of 4 verified; 63B wasn't confirmed" in str(code))

# The pedal present but not answering one read-back: still retried as before.
class SlowOnce(FakeDevice):
    def verify_write_full(self, slot, file_bytes, skeleton_bytes, ignore_dead_bytes=True):
        if len(self.writes) == 1:
            return False, None, "(no response)", None
        return super().verify_write_full(slot, file_bytes, skeleton_bytes)
gp200.Device = SlowOnce
reset_fake()
text, code = run(gp200.cmd_upload, upload_args(names[0], "64-A"))
dev = SlowOnce.instances[0]
check("no answer with the pedal still there: retried, then verified", len(dev.writes) == 2 and code in (0, None))
gp200.Device = FakeDevice

print()
print("ALL PASS" if not failures else f"{len(failures)} FAILURE(S): {failures}")
raise SystemExit(1 if failures else 0)
