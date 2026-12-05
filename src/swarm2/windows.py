"""Native HIDAPI transport for one directly connected MC7 on Windows."""

from contextlib import ExitStack
import ctypes
import hashlib
import os
from pathlib import Path
import platform
import re
from uuid import UUID

from .descriptor import DescriptorError, MAX_DESCRIPTOR_BYTES, Usage, parse_descriptor
from .devices import load_hidapi
from .macos import MacOSTransport
from .transport import DeviceError

WINDOWS_DEVICE_ID = "mc7-windows"
_VID, _PID = 0x10F5, 0x502C
_USB_BUS = 1
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
_VENDOR_USAGE = Usage(0xFF01, 1)
_USB_DEVICE_ID = r"USB\\VID_10F5&PID_502C"
_USB_INTERFACE_ID = re.compile(_USB_DEVICE_ID + r"&MI_0([12])\\[^\\]+")
_USB_PARENT_ID = re.compile(_USB_DEVICE_ID + r"\\[^\\]+")
_MAX_DEVICE_ID_LEN = 200
_DEVPROP_TYPE_STRING = 0x12


class _DevicePropertyKey(ctypes.Structure):
    _fields_ = [("guid", ctypes.c_ubyte * 16), ("pid", ctypes.c_uint32)]


_INSTANCE_ID_KEY = _DevicePropertyKey(
    (ctypes.c_ubyte * 16).from_buffer_copy(
        UUID("78c34fc8-104a-4aca-9ea4-524d52996e57").bytes_le),
    256,
)


def _configure_windows_api(hid_library, kernel32, cfgmgr32):
    hid_library.HidD_SetFeature.restype = ctypes.c_ubyte
    hid_library.HidD_SetFeature.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong]
    hid_library.HidD_GetFeature.restype = ctypes.c_ubyte
    hid_library.HidD_GetFeature.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong]
    kernel32.CreateFileW.restype = ctypes.c_void_p
    kernel32.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    uint32 = ctypes.c_uint32
    pointer = ctypes.POINTER(uint32)
    signatures = {
        "CM_Get_Device_Interface_PropertyW": [
            ctypes.c_wchar_p, ctypes.POINTER(_DevicePropertyKey), pointer,
            ctypes.c_void_p, pointer, uint32],
        "CM_Locate_DevNodeW": [pointer, ctypes.c_wchar_p, uint32],
        "CM_Get_Parent": [pointer, uint32, uint32],
        "CM_Get_Device_IDW": [uint32, ctypes.c_wchar_p, uint32, uint32],
    }
    for name, arguments in signatures.items():
        function = getattr(cfgmgr32, name)
        function.restype = uint32
        function.argtypes = arguments


class _WindowsControlHandle:
    def __init__(self, hid_library, kernel32, handle, description):
        self.hid_library = hid_library
        self.kernel32 = kernel32
        self.handle = handle
        self.description = description

    def close(self):
        if self.handle is not None:
            self.kernel32.CloseHandle(self.handle)
            self.handle = None

    def _handle(self):
        if self.handle is None:
            raise DeviceError("MC7 HID handle is closed")
        return self.handle

    def get_report_descriptor(self) -> bytes:
        return self.description

    def send_feature_report(self, report: bytes) -> int:
        buffer = (ctypes.c_ubyte * len(report)).from_buffer_copy(report)
        if not self.hid_library.HidD_SetFeature(self._handle(), buffer, len(buffer)):
            raise DeviceError("Windows MC7 feature write failed")
        return len(report)

    def get_feature_report(self, report_id: int, length: int, selector: int) -> bytes:
        buffer = (ctypes.c_ubyte * length)()
        buffer[0] = report_id
        buffer[1] = selector
        if not self.hid_library.HidD_GetFeature(self._handle(), buffer, length):
            raise DeviceError("Windows MC7 feature read failed")
        return bytes(buffer)


class _PythonEventHandle:
    def __init__(self, device, description):
        self.device = device
        self.description = description

    def close(self):
        if self.device is not None:
            self.device.close()
            self.device = None

    def get_report_descriptor(self):
        return self.description

    def set_nonblocking(self, value):
        if self.device is None:
            raise DeviceError("MC7 HID handle is closed")
        self.device.set_nonblocking(value)

    def read(self, length, timeout_ms=0):
        if self.device is None:
            raise DeviceError("MC7 HID handle is closed")
        return bytes(self.device.read(length, timeout_ms))


class _WindowsHidapi:
    def __init__(self, module, hid_library, kernel32, cfgmgr32):
        self.module = module
        self.hid_library = hid_library
        self.kernel32 = kernel32
        self.cfgmgr32 = cfgmgr32
        try:
            _configure_windows_api(hid_library, kernel32, cfgmgr32)
        except AttributeError as error:
            raise DeviceError(
                "Windows does not provide the HID APIs required for MC7 access"
            ) from error

    def enumerate(self):
        return self.module.enumerate(_VID, _PID)

    def usb_identity(self, path: bytes) -> tuple[int, str]:
        """Resolve the HID collection's interface and physical device through PnP."""
        api = self.cfgmgr32
        instance_id = ctypes.create_unicode_buffer(_MAX_DEVICE_ID_LEN)
        size = ctypes.c_uint32(ctypes.sizeof(instance_id))
        value_type = ctypes.c_uint32()
        if (api.CM_Get_Device_Interface_PropertyW(
                path.decode("utf-8"), ctypes.byref(_INSTANCE_ID_KEY), ctypes.byref(value_type),
                instance_id, ctypes.byref(size), 0) != 0
                or value_type.value != _DEVPROP_TYPE_STRING or not instance_id.value):
            raise DeviceError("Windows could not identify the MC7 HID collection")

        # The HID collection is a child of the USB interface, which is a
        # child of the physical composite mouse. See HIDAPI's USB detection.
        node = ctypes.c_uint32()
        usb_interface = ctypes.c_uint32()
        usb_parent = ctypes.c_uint32()
        if (api.CM_Locate_DevNodeW(ctypes.byref(node), instance_id.value, 0) != 0
                or api.CM_Get_Parent(ctypes.byref(usb_interface), node.value, 0) != 0
                or api.CM_Get_Parent(ctypes.byref(usb_parent), usb_interface.value, 0) != 0):
            raise DeviceError("Windows could not locate the MC7 in the USB device tree")

        if api.CM_Get_Device_IDW(usb_interface.value, instance_id, len(instance_id), 0) != 0:
            raise DeviceError("Windows could not identify the MC7 USB interface")
        interface = _USB_INTERFACE_ID.fullmatch(instance_id.value.upper())
        if interface is None:
            raise DeviceError("The MC7 vendor collection is not on a supported USB interface")

        if api.CM_Get_Device_IDW(usb_parent.value, instance_id, len(instance_id), 0) != 0:
            raise DeviceError("Windows could not identify the physical MC7 USB device")
        parent = instance_id.value.upper()
        if _USB_PARENT_ID.fullmatch(parent) is None:
            raise DeviceError("The MC7 vendor collection has no matching USB parent")
        return int(interface[1]), parent

    def open_path(self, path: bytes, interface: int):
        probe = self.module.device()
        try:
            probe.open_path(path)
            description = bytes(probe.get_report_descriptor())
            if not 0 < len(description) <= MAX_DESCRIPTOR_BYTES:
                raise DeviceError("Windows returned an invalid MC7 report descriptor")
            if interface == 1:
                return _PythonEventHandle(probe, description)
        except BaseException:
            probe.close()
            raise
        probe.close()
        path_text = path.decode("utf-8")
        handle = self.kernel32.CreateFileW(
            path_text, 0xC0000000, 0x00000003, None, 3, 0, None)
        if handle in (None, _INVALID_HANDLE_VALUE):
            raise DeviceError("Cannot open the MC7 vendor interface on Windows")
        return _WindowsControlHandle(
            self.hid_library, self.kernel32, handle, description)


def _load_backend():
    module = load_hidapi()
    loader = getattr(ctypes, "WinDLL", None)
    if loader is None:
        raise DeviceError("The Windows HID transport requires Windows")
    try:
        hid_library = loader("hid.dll", use_last_error=True)
        kernel32 = loader("kernel32.dll", use_last_error=True)
        cfgmgr32 = loader("cfgmgr32.dll", use_last_error=True)
    except OSError as error:
        raise DeviceError("Cannot load the native Windows HID API") from error
    return _WindowsHidapi(module, hid_library, kernel32, cfgmgr32)


def _candidate_paths(records, usb_identity) -> dict[bytes, int]:
    # Windows exposes every top-level HID collection as a separate path. The
    # two configuration collections share the vendor usage but differ by USB
    # interface. Keyboard, media, firmware and other collections are excluded.
    candidates: dict[str, bytes] = {}
    for record in records:
        if record.get("vendor_id") != _VID or record.get("product_id") != _PID:
            continue
        bus = record.get("bus_type")
        if bus not in (None, 0, _USB_BUS):
            continue
        if (record.get("usage_page"), record.get("usage")) != (_VENDOR_USAGE.page, _VENDOR_USAGE.usage):
            continue
        path = record.get("path")
        try:
            if isinstance(path, str):
                path = path.encode("utf-8")
            if not isinstance(path, bytes) or not path or b"\x00" in path:
                raise DeviceError("Windows returned an invalid MC7 device path")
            candidates.setdefault(path.decode("utf-8").lower(), path)
        except UnicodeError as error:
            raise DeviceError("Windows returned an invalid MC7 device path") from error
    if len(candidates) != 2:
        raise DeviceError(
            "Connect exactly one MC7 directly by USB with both vendor HID collections available"
        )
    paths: dict[bytes, int] = {}
    parents = set()
    for path in candidates.values():
        interface, parent = usb_identity(path)
        paths[path] = interface
        parents.add(parent)
    if len(parents) != 1 or not next(iter(parents)) or set(paths.values()) != {1, 2}:
        raise DeviceError("The MC7 control and event collections must belong to one physical USB mouse")
    return paths


def _lock_path() -> Path:
    root = os.environ.get("LOCALAPPDATA")
    directory = Path(root) if root and Path(root).is_absolute() else Path.home() / "AppData" / "Local"
    return directory / "MC7 Studio" / "locks" / "mc7.lock"


class WindowsTransport(MacOSTransport):
    """Windows implementation of the bounded MC7 HID session API."""

    def __init__(self, device_id: str = WINDOWS_DEVICE_ID):
        self.device_id = device_id
        self._stack = ExitStack()
        self._opened = False
        self.acknowledgements: list[str] = []

    def __enter__(self):
        if platform.system() != "Windows":
            raise DeviceError("The Windows HIDAPI transport requires Windows")
        if self.device_id != WINDOWS_DEVICE_ID:
            raise DeviceError("Unknown Windows MC7 device selection")
        if self._opened:
            raise DeviceError("The MC7 session is already open")
        try:
            import msvcrt
            lock_path = _lock_path()
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            self._stack.callback(os.close, fd)
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"\0")
            os.lseek(fd, 0, os.SEEK_SET)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            except OSError as error:
                raise DeviceError("Another swarm2 process is using the MC7") from error
            self._stack.callback(msvcrt.locking, fd, msvcrt.LK_UNLCK, 1)

            backend = _load_backend()
            paths = _candidate_paths(backend.enumerate(), backend.usb_identity)
            for path, interface in paths.items():
                handle = backend.open_path(path, interface)
                self._stack.callback(handle.close)
                summary = parse_descriptor(handle.get_report_descriptor())
                kind, length = ("feature", 64) if interface == 2 else ("input", 8)
                matches = [
                    report for report in summary.reports
                    if report.kind == kind and report.report_id == 0x10
                    and report.report_bytes == length
                    and _VENDOR_USAGE in report.application_usages
                ]
                if summary.warnings or len(matches) != 1:
                    raise DeviceError(
                        f"MC7 USB interface {interface} has an unrecognized report descriptor"
                    )
                if interface == 2:
                    self.control = handle
                else:
                    self.events = handle
            identity = hashlib.sha256(b"\0".join(sorted(paths))).hexdigest()[:16]
            self.location_id = f"windows:{identity}"
            self.events.set_nonblocking(1)
            self._opened = True
            return self
        except (OSError, RuntimeError, DescriptorError) as error:
            self._stack.close()
            if isinstance(error, DeviceError):
                raise
            raise DeviceError(f"Windows MC7 access failed: {error}") from error
        except BaseException:
            self._stack.close()
            raise
