"""Small Windows Cloud Files binding for a read-only, on-demand provider.

ABI follows the Windows SDK cfapi.h. No third-party driver, COM server,
Explorer extension or privileged access is installed by this module.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import ctypes as C
from dataclasses import dataclass
from pathlib import Path
import threading
from uuid import UUID

U32, I32, I64, U16 = C.c_uint32, C.c_int32, C.c_int64, C.c_uint16
PTR, STR = C.c_void_p, C.c_wchar_p
PAGE = 4096
BLOCK = 4 * 1024 * 1024
PROVIDER = 'LZX Google Drive'
GUID = UUID('615e3671-ad80-45d2-b1b3-f586e6e873cd').bytes_le


class CloudError(OSError):
    def __init__(self, operation, hresult):
        self.hresult = hresult & 0xffffffff
        super().__init__(f'{operation} 失败（Windows 0x{self.hresult:08X}）')


def checked(result, name):
    if result < 0:
        raise CloudError(name, result)


class PolicyPair(C.Structure):
    _fields_ = [('primary', U16), ('modifier', U16)]


class Policies(C.Structure):
    _fields_ = [('size', U32), ('hydration', PolicyPair), ('population', PolicyPair),
                ('insync', U32), ('hardlink', U32), ('management', U32)]


class Registration(C.Structure):
    _fields_ = [('size', U32), ('name', STR), ('version', STR), ('identity', PTR),
                ('identity_size', U32), ('file_id', PTR), ('file_id_size', U32),
                ('provider_id', C.c_ubyte * 16)]


class RootInfo(C.Structure):
    _fields_ = [('root_id', I64), ('hydration', PolicyPair), ('population', PolicyPair),
                ('insync', U32), ('hardlink', U32), ('status', U32),
                ('name', C.c_wchar * 256), ('version', C.c_wchar * 256),
                ('identity_size', U32), ('identity', C.c_ubyte)]


class Basic(C.Structure):
    _fields_ = [('created', I64), ('accessed', I64), ('written', I64), ('changed', I64), ('attributes', U32)]


class Metadata(C.Structure):
    _fields_ = [('basic', Basic), ('length', I64)]


class CreateInfo(C.Structure):
    _fields_ = [('name', STR), ('metadata', Metadata), ('identity', PTR), ('identity_size', U32),
                ('flags', U32), ('result', I32), ('usn', I64)]


class StandardInfo(C.Structure):
    _fields_ = [('disk', I64), ('validated', I64), ('modified', I64), ('properties', I64),
                ('pin', U32), ('insync', U32), ('file_id', I64), ('root_id', I64),
                ('identity_size', U32), ('identity', C.c_ubyte)]


class CallbackInfo(C.Structure):
    _fields_ = [('size', U32), ('connection', I64), ('context', PTR), ('volume_guid', STR),
                ('volume_name', STR), ('serial', U32), ('root_id', I64), ('root_identity', PTR),
                ('root_identity_size', U32), ('file_id', I64), ('file_size', I64),
                ('identity', PTR), ('identity_size', U32), ('path', STR), ('transfer', I64),
                ('priority', C.c_ubyte), ('vector', PTR), ('process', PTR), ('request', I64)]


class FetchParams(C.Structure):
    # ParamSize then the aligned union's FetchData member (only needed prefix).
    _fields_ = [('size', U32), ('_pad', U32), ('flags', U32), ('offset', I64), ('length', I64)]


class CallbackRegistration(C.Structure):
    _fields_ = [('kind', U32), ('callback', PTR)]


class OperationInfo(C.Structure):
    _fields_ = [('size', U32), ('kind', U32), ('connection', I64), ('transfer', I64),
                ('vector', PTR), ('sync_status', PTR), ('request', I64)]


class TransferParams(C.Structure):
    _fields_ = [('size', U32), ('_pad', U32), ('flags', U32), ('status', I32),
                ('buffer', PTR), ('offset', I64), ('length', I64)]


@dataclass(frozen=True)
class Fetch:
    connection: int
    transfer: int
    request: int
    identity: bytes
    size: int
    offset: int
    length: int

    def aligned(self):
        offset = self.offset // PAGE * PAGE
        end = self.size if self.length < 0 else min(self.size, (self.offset + self.length + PAGE - 1) // PAGE * PAGE)
        return offset, end


def _buffer_identity(buf, structure):
    value = structure.from_buffer(buf)
    count = value.identity_size
    if count > 4096:
        raise ValueError('Windows 占位符身份长度异常。')
    return value, buf.raw[structure.identity.offset:structure.identity.offset+count]


class NativeCloud:
    def __init__(self):
        if not hasattr(C, 'WinDLL') or C.sizeof(PTR) != 8:
            raise OSError('原生云文件需要 64 位 Windows 10/11。')
        self.dll = C.WinDLL('CldApi.dll', use_last_error=True, winmode=0x800)
        self.kernel = C.WinDLL('kernel32', use_last_error=True, winmode=0x800)
        signatures = {
            'CfRegisterSyncRoot': [STR, C.POINTER(Registration), C.POINTER(Policies), U32],
            'CfUnregisterSyncRoot': [STR],
            'CfGetSyncRootInfoByPath': [STR, U32, PTR, U32, C.POINTER(U32)],
            'CfConnectSyncRoot': [STR, C.POINTER(CallbackRegistration), PTR, U32, C.POINTER(I64)],
            'CfDisconnectSyncRoot': [I64],
            'CfCreatePlaceholders': [STR, C.POINTER(CreateInfo), U32, U32, C.POINTER(U32)],
            'CfExecute': [C.POINTER(OperationInfo), C.POINTER(TransferParams)],
            'CfGetPlaceholderInfo': [PTR, U32, PTR, U32, C.POINTER(U32)],
            'CfUpdatePlaceholder': [PTR, C.POINTER(Metadata), PTR, U32, PTR, U32, U32, PTR, PTR],
            'CfHydratePlaceholder': [PTR, I64, I64, U32, PTR],
            'CfSetPinState': [PTR, U32, U32, PTR],
        }
        for name, types in signatures.items():
            method = getattr(self.dll, name)
            method.argtypes, method.restype = types, I32
        self.kernel.CreateFileW.argtypes = [STR, U32, U32, PTR, U32, U32, PTR]
        self.kernel.CreateFileW.restype = PTR
        self.kernel.CloseHandle.argtypes = [PTR]
        self.kernel.CloseHandle.restype = I32
        self.kernel.GetVolumeInformationW.argtypes = [STR, STR, U32, PTR, PTR, PTR, STR, U32]
        self.kernel.GetVolumeInformationW.restype = I32
        self.kernel.GetDriveTypeW.argtypes = [STR]
        self.kernel.GetDriveTypeW.restype = U32

    def validate_volume(self, root):
        anchor = Path(root).anchor
        fs = C.create_unicode_buffer(32)
        if (self.kernel.GetDriveTypeW(anchor) not in {2, 3}
                or not self.kernel.GetVolumeInformationW(anchor, None, 0, None, None, None, fs, len(fs))
                or fs.value.upper() != 'NTFS'):
            raise ValueError('请选择本地 NTFS 盘上的目录；不支持网络盘、FAT 或 exFAT。')

    def register(self, root, identity):
        self.validate_volume(root)
        buf = C.create_string_buffer(8192)
        status = self.dll.CfGetSyncRootInfoByPath(str(root), 1, buf, len(buf), None)
        if status >= 0:
            info, current = _buffer_identity(buf, RootInfo)
            if info.name != PROVIDER or current != identity:
                raise ValueError('该目录属于其他同步根，未接管。')
            return
        raw = C.create_string_buffer(identity)
        registration = Registration(C.sizeof(Registration), PROVIDER, '1', C.cast(raw, PTR), len(identity))
        registration.provider_id[:] = GUID
        policy = Policies(C.sizeof(Policies), PolicyPair(1, 0), PolicyPair(3, 0), 0, 0, 0)
        checked(self.dll.CfRegisterSyncRoot(str(root), C.byref(registration), C.byref(policy), 4),
                '注册 Windows 云文件目录')

    def create(self, path, identity, size, modified):
        raw = C.create_string_buffer(identity)
        info = CreateInfo(path.name, Metadata(Basic(modified, modified, modified, modified, 0x80), size),
                          C.cast(raw, PTR), len(identity), 2)
        checked(self.dll.CfCreatePlaceholders(str(path.parent), C.byref(info), 1, 1, None), '创建云文件占位符')
        checked(info.result, '创建云文件占位符')

    @contextmanager
    def handle(self, path, *, write=False, hydrate=False):
        access = 0x80000000 if hydrate else 0x80  # READ_DATA or READ_ATTRIBUTES
        if write:
            access |= 0x40000000
        flags = 0 if hydrate else 0x00200000  # open reparse point, never hydrate for metadata
        handle = self.kernel.CreateFileW(str(path), access, 1 if write else 7, None, 3, flags, None)
        if handle == PTR(-1).value or handle is None:
            raise C.WinError(C.get_last_error())
        try:
            yield handle
        finally:
            self.kernel.CloseHandle(handle)

    @contextmanager
    def directory_lease(self, path):
        # No DELETE sharing: prevent a parent from being swapped for a
        # junction while creating or replacing descendants.
        handle = self.kernel.CreateFileW(str(path), 0x80, 3, None, 3, 0x02200000, None)
        if handle == PTR(-1).value or handle is None:
            raise C.WinError(C.get_last_error())
        try:
            yield
        finally:
            self.kernel.CloseHandle(handle)

    def _file_info(self, handle):
        buf = C.create_string_buffer(8192)
        checked(self.dll.CfGetPlaceholderInfo(handle, 1, buf, len(buf), None), '读取占位符身份')
        value, identity = _buffer_identity(buf, StandardInfo)
        return value, identity

    def file_info(self, path):
        with self.handle(path) as handle:
            value, identity = self._file_info(handle)
            return identity, value.disk, bool(value.insync), value.pin

    def update(self, path, expected, identity, size, modified):
        with self.handle(path, write=True) as handle:
            old, actual = self._file_info(handle)
            if actual == identity:
                return
            if actual != expected or not old.insync or old.modified:
                raise ValueError('本地文件已被修改，保留原内容，未覆盖。')
            raw = C.create_string_buffer(identity)
            meta = Metadata(Basic(0, 0, modified, 0, 0), size)
            if old.pin == 1:
                checked(self.dll.CfSetPinState(handle, 0, 0, None), '更新已下载版本')
            checked(self.dll.CfUpdatePlaceholder(handle, C.byref(meta), raw, len(identity),
                    None, 0, 1 | 2 | 4, None, None), '更新云文件占位符')

    def hydrate(self, path, expected, start, length):
        with self.handle(path, hydrate=True) as handle:
            _value, actual = self._file_info(handle)
            if actual != expected:
                raise ValueError('占位符身份已变化，未预下载。')
            checked(self.dll.CfHydratePlaceholder(handle, start, length, 0, None), '下载云文件内容')

    def pin(self, path, expected):
        with self.handle(path) as handle:
            _value, actual = self._file_info(handle)
            if actual != expected:
                raise ValueError('占位符身份已变化，未设为离线。')
            checked(self.dll.CfSetPinState(handle, 1, 0, None), '标为本地保留')

    def transfer(self, fetch, offset, length, raw=None):
        buf = None if raw is None else C.c_char_p(raw)
        operation = OperationInfo(C.sizeof(OperationInfo), 0, fetch.connection, fetch.transfer,
                                  None, None, fetch.request)
        params = TransferParams(C.sizeof(TransferParams), 0, 0, 0 if raw is not None else -1073741823,
                                C.cast(buf, PTR), offset, length)
        checked(self.dll.CfExecute(C.byref(operation), C.byref(params)), '返回云文件内容')


class Connection:
    """Keep callback state alive, cap in-flight work, always answer failed reads."""
    def __init__(self, native, root, read, on_error=lambda _error: None):
        self.native, self.read, self.on_error = native, read, on_error
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.active = {}
        self.pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix='cloud-files')
        self.connection = I64()
        callback = C.WINFUNCTYPE(None, C.POINTER(CallbackInfo), C.POINTER(FetchParams))
        self.fetch_cb = callback(self._submit)
        self.cancel_cb = callback(self._cancel)
        self.table = (CallbackRegistration * 3)(
            CallbackRegistration(0, C.cast(self.fetch_cb, PTR)),
            CallbackRegistration(2, C.cast(self.cancel_cb, PTR)), CallbackRegistration(0xffffffff, None))
        try:
            checked(native.dll.CfConnectSyncRoot(str(root), self.table, None, 8, C.byref(self.connection)),
                    '连接 Windows 云文件目录')
        except BaseException:
            self.pool.shutdown()
            raise

    def _key(self, info):
        request = info.request if info.size >= CallbackInfo.request.offset + 8 else 0
        return info.transfer, request

    def _submit(self, info_ptr, params_ptr):
        fetch = None
        try:
            info, p = info_ptr.contents, params_ptr.contents
            transfer, request = self._key(info)
            raw = C.string_at(info.identity, info.identity_size) if info.identity and 0 < info.identity_size <= 4096 else b''
            fetch = Fetch(info.connection, transfer, request, raw, info.file_size, p.offset, p.length)
            with self.lock:
                if self.stop.is_set() or len(self.active) >= 12:
                    raise RuntimeError('读取队列繁忙或正停止。')
                # Same transfer key can have concurrent, separate ranges.
                ticket, canceled = object(), threading.Event()
                self.active[ticket] = (transfer, request, canceled)
                self.pool.submit(self._serve, fetch, canceled, ticket)
        except Exception as error:
            if fetch is not None:
                offset, end = fetch.aligned()
                self._fail(fetch, offset, end-offset)
            self.on_error(error)

    def _cancel(self, info_ptr, _params):
        key = self._key(info_ptr.contents)
        with self.lock:
            for transfer, request, canceled in self.active.values():
                if (transfer, request) == key:
                    canceled.set()

    def _fail(self, fetch, start, length):
        try:
            self.native.transfer(fetch, start, length)
        except OSError:
            pass  # request may have already been canceled by Windows

    def _serve(self, fetch, canceled, ticket):
        start, end = fetch.aligned()
        def check():
            if canceled.is_set() or self.stop.is_set():
                raise InterruptedError('按需读取已取消。')
        try:
            if not fetch.identity or start < 0 or start % PAGE or end <= start:
                raise ValueError('Windows 请求的文件范围无效。')
            check()
            with self.read(fetch.identity, fetch.size) as read:
                while start < end:
                    check()
                    length = min(BLOCK, end-start)
                    data = read(start, length)
                    check()
                    if len(data) != length:
                        raise OSError('云端返回的字节数不匹配。')
                    self.native.transfer(fetch, start, length, data)
                    start += length
        except Exception as error:
            if not canceled.is_set():
                self._fail(fetch, start, max(1, end-start))
                if not self.stop.is_set():
                    self.on_error(error)
        finally:
            with self.lock:
                self.active.pop(ticket, None)

    def close(self):
        self.stop.set()
        self.pool.shutdown()
        checked(self.native.dll.CfDisconnectSyncRoot(self.connection), '断开 Windows 云文件目录')
