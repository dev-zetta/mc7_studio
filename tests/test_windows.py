"""Windows HID transport contract tests with no physical USB access."""

import ctypes
from pathlib import Path
import tempfile
import types
import unittest
from unittest.mock import Mock, patch

from swarm2.protocol import build_sensor_read_request
from swarm2.transport import DeviceError
from swarm2.windows import WindowsTransport, _WindowsControlHandle, _WindowsHidapi, _candidate_paths


def record(path, interface, **overrides):
    values = {"path": path, "interface_number": interface, "vendor_id": 0x10F5,
              "product_id": 0x502C, "bus_type": 1, "usage_page": 0xFF01,
              "usage": 1, "serial_number": "000000000000"}
    return {**values, **overrides}


_EVENT = br"\\?\hid#vid_10f5&pid_502c&mi_01&col04#7&aaa&0&0003#{00000000-0000-0000-0000-000000000001}"
_CONTROL = br"\\?\hid#vid_10f5&pid_502c&mi_02&col04#7&bbb&0&0003#{00000000-0000-0000-0000-000000000001}"
_PARENT = r"USB\VID_10F5&PID_502C\000000000000"


def windows_collections():
    # One pointer, four interface-1 collections and four interface-2
    # collections, matching the MC7's captured wired report descriptors.
    return [
        record(b"pointer", 0, usage_page=1, usage=2),
        record(b"keyboard", 1, usage_page=1, usage=6),
        record(b"consumer", 1, usage_page=0x0C),
        record(b"system", 1, usage_page=1, usage=0x80),
        record(_EVENT, 1),
        record(b"firmware", 2, usage_page=0xFF0B, usage=0x104),
        record(b"vendor_ff02", 2, usage_page=0xFF02),
        record(b"vendor_ff00", 2, usage_page=0xFF00),
        record(_CONTROL, 2),
    ]


class FakeHandle:
    def __init__(self):
        self.sent = []
        self.reads = []
        self.gets = []

    def send_feature_report(self, report):
        self.sent.append(report)
        return len(report)

    def read(self, _length, _timeout=0):
        return self.reads.pop(0) if _timeout and self.reads else b""

    def get_feature_report(self, report_id, length, selector):
        self.gets.append((report_id, length, selector))
        return b"\x10\x10" + bytes(46)


class FakePnp:
    """Model the Windows calls from the HID collection to its USB parent."""

    def __init__(self):
        self.nodes = {
            1: r"HID\VID_10F5&PID_502C&MI_01&COL04\7&AAA&0&0003",
            2: r"HID\VID_10F5&PID_502C&MI_02&COL04\7&BBB&0&0003",
            3: r"usb\vid_10f5&pid_502c&mi_01\6&1234&0&0001",
            4: r"USB\VID_10F5&PID_502C&MI_02\6&1234&0&0002",
            5: _PARENT,
            6: r"USB\VID_10F5&PID_502C\8&9876&0&2",
        }
        self.parent = {1: 3, 2: 4, 3: 5, 4: 5}
        self.property_type = 0x12
        self.queried = []

    def CM_Get_Device_Interface_PropertyW(self, path, key, value_type, buffer, size, flags):
        self.queried.append(path)
        assert bytes(key._obj.guid).hex() == "c84fc3784a10ca4a9ea4524d52996e57"
        assert key._obj.pid == 256
        assert size._obj.value == ctypes.sizeof(buffer) and flags == 0
        node = {_EVENT.decode("ascii"): 1, _CONTROL.decode("ascii"): 2}.get(path)
        if node is None:
            return 0x25
        value_type._obj.value = self.property_type
        buffer.value = self.nodes[node]
        return 0

    def CM_Locate_DevNodeW(self, out, instance_id, flags):
        assert flags == 0
        out._obj.value = next(node for node, name in self.nodes.items() if name == instance_id)
        return 0

    def CM_Get_Parent(self, out, node, flags):
        assert flags == 0
        if node not in self.parent:
            return 0x0D
        out._obj.value = self.parent[node]
        return 0

    def CM_Get_Device_IDW(self, node, buffer, length, flags):
        assert length == 200 and flags == 0
        buffer.value = self.nodes[node]
        return 0


class WindowsTransportTests(unittest.TestCase):
    def transport(self):
        value = WindowsTransport()
        value.control = FakeHandle()
        value.events = FakeHandle()
        value._opened = True
        return value

    def test_selects_two_vendor_collections_out_of_nine_paths(self):
        records = windows_collections()
        # PnP locates the interfaces when HIDAPI doesn't report usable
        # interface metadata, including a USB device reported as bus unknown.
        records[4].update(interface_number=-1, bus_type=0)
        records[-1].update(interface_number=None)
        records += [record(_EVENT.upper().decode("ascii"), 1),
                    record(b"receiver", 2, product_id=0x502E),
                    record(b"other-device", 2, vendor_id=0x1234),
                    record(b"bluetooth", 2, bus_type=2)]
        cfg = FakePnp()
        with patch("swarm2.windows._configure_windows_api"):
            backend = _WindowsHidapi(None, None, None, cfg)
        self.assertEqual(_candidate_paths(records, backend.usb_identity), {_EVENT: 1, _CONTROL: 2})
        self.assertEqual(cfg.queried, [_EVENT.decode("ascii"), _CONTROL.decode("ascii")])

    def test_rejects_missing_or_ambiguous_collections_before_device_lookup(self):
        for records in ([record(_CONTROL, 2)],
                        [record(_EVENT, 1), record(_CONTROL, 2), record(b"other", 2)]):
            with self.subTest(records=records):
                lookup = Mock()
                with self.assertRaisesRegex(DeviceError, "exactly one"):
                    _candidate_paths(records, lookup)
                lookup.assert_not_called()

    def test_does_not_pair_collections_from_separate_mice_with_same_serial(self):
        cfg = FakePnp()
        cfg.parent[4] = 6
        with patch("swarm2.windows._configure_windows_api"):
            backend = _WindowsHidapi(None, None, None, cfg)
        with self.assertRaisesRegex(DeviceError, "one physical USB mouse"):
            _candidate_paths(windows_collections(), backend.usb_identity)

    def test_rejects_missing_or_foreign_usb_ancestry(self):
        with patch("swarm2.windows._configure_windows_api"):
            cfg = FakePnp()
            backend = _WindowsHidapi(None, None, None, cfg)
        with self.assertRaisesRegex(DeviceError, "identify the MC7 HID collection"):
            backend.usb_identity(b"stale-path")
        cfg.property_type = 0x07
        with self.assertRaisesRegex(DeviceError, "identify the MC7 HID collection"):
            backend.usb_identity(_EVENT)
        cfg.property_type = 0x12
        for interface_name, parent_name, error in (
            (r"USB\VID_10F5&PID_502C&MI_03\6&1234&0&0003", _PARENT, "not on a supported USB interface"),
            (cfg.nodes[3], r"BTHENUM\VID_10F5&PID_502C\wrong", "no matching USB parent"),
        ):
            with self.subTest(interface=interface_name, parent=parent_name):
                cfg.nodes.update({3: interface_name, 5: parent_name})
                with self.assertRaisesRegex(DeviceError, error):
                    backend.usb_identity(_EVENT)
        del cfg.parent[3]
        with self.assertRaisesRegex(DeviceError, "USB device tree"):
            backend.usb_identity(_EVENT)

    def test_session_opens_only_selected_collections_and_checks_descriptors(self):
        cfg = FakePnp()
        events = FakeHandle()
        control = FakeHandle()
        # One numbered vendor input or feature report, including the ID byte.
        minimum_desc = bytes.fromhex("0601ff0901a10185107508")
        events.get_report_descriptor = Mock(return_value=minimum_desc + bytes.fromhex("95078102c0"))
        control.get_report_descriptor = Mock(return_value=minimum_desc + bytes.fromhex("953fb102c0"))
        events.set_nonblocking = Mock()
        events.close = Mock()
        control.close = Mock()
        events.reads.append(bytes.fromhex("1000f21c00000000"))
        with patch("swarm2.windows._configure_windows_api"):
            api = _WindowsHidapi(None, None, None, cfg)
        backend = types.SimpleNamespace(
            enumerate=windows_collections, usb_identity=api.usb_identity,
            open_path=Mock(side_effect=[events, control]),
        )
        fake_msvcrt = types.SimpleNamespace(locking=Mock(), LK_NBLCK=1, LK_UNLCK=0)
        with tempfile.TemporaryDirectory(dir=Path.cwd() / "tmp" if Path("tmp").is_dir() else None) as directory:
            with (patch.dict("sys.modules", {"msvcrt": fake_msvcrt}),
                  patch("swarm2.windows._lock_path", return_value=Path(directory) / "mc7.lock"),
                  patch("swarm2.windows.platform.system", return_value="Windows"),
                  patch("swarm2.windows._load_backend", return_value=backend)):
                with WindowsTransport() as transport:
                    transport.send(build_sensor_read_request(0))
                    self.assertEqual(transport.get_sensor(), b"\x10\x10" + bytes(46))
                self.assertEqual([entry.args for entry in backend.open_path.call_args_list],
                                 [(_EVENT, 1), (_CONTROL, 2)])
                events.close.assert_called_once()
                control.close.assert_called_once()
                events.set_nonblocking.assert_called_once_with(1)

                control.get_report_descriptor.return_value = minimum_desc + bytes.fromhex("953eb102c0")
                backend.open_path.side_effect = [events, control]
                with self.assertRaisesRegex(DeviceError, "unrecognized report descriptor"):
                    with WindowsTransport():
                        self.fail("An incompatible descriptor must be rejected before the session opens")
                self.assertEqual(events.close.call_count, 2)
                self.assertEqual(control.close.call_count, 2)

    def test_feature_selector_and_acknowledgement_match_existing_protocol(self):
        transport = self.transport()
        transport.events.reads = [bytes.fromhex("1000f21c00000000")]
        report = build_sensor_read_request(0)
        transport.send(report)
        self.assertEqual(transport.control.sent, [report])
        self.assertEqual(transport.get_sensor(), b"\x10\x10" + bytes(46))
        self.assertEqual(transport.control.gets, [(0x10, 64, 0x10)])

    def test_rejects_wrong_acknowledgement_without_rewriting(self):
        transport = self.transport()
        transport.events.reads = [bytes.fromhex("1000f21c03000000")]
        with self.assertRaisesRegex(DeviceError, "rejected"):
            transport.send(build_sensor_read_request(0))
        self.assertEqual(len(transport.control.sent), 1)

    def test_native_windows_feature_read_preserves_selector_seed(self):
        class Hid:
            def __init__(self):
                self.write = None
                self.read = None

            def HidD_SetFeature(self, _handle, buffer, length):
                self.write = bytes(buffer[:length])
                return 1

            def HidD_GetFeature(self, _handle, buffer, length):
                self.read = bytes(buffer[:2])
                buffer[2] = 0xAA
                return 1

        class Kernel:
            def CloseHandle(self, _handle):
                return 1

        hid = Hid()
        handle = _WindowsControlHandle(hid, Kernel(), 123, b"descriptor")
        report = build_sensor_read_request(0)
        self.assertEqual(handle.send_feature_report(report), 64)
        self.assertEqual(hid.write, report)
        response = handle.get_feature_report(0x10, 64, 0x25)
        self.assertEqual(hid.read, b"\x10\x25")
        self.assertEqual(response[:3], b"\x10\x25\xaa")


if __name__ == "__main__":
    unittest.main()
