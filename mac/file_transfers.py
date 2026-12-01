"""100 MiB local transfers with bounded reads and immutable upload storage."""
import contextlib
import hashlib
import io
import json
import os
import re
import time
from urllib.parse import parse_qs, urlsplit
import uuid

from bridge.uploads import Uploads, file_name, image_type, _internal_dir, _stored_suffix
from bridge.remote import RemoteUnavailable
from bridge.store import StoreUnavailable

FILE_BYTES = 100 * 1024 * 1024
CHUNK_BYTES = 256 * 1024
UPLOAD = re.compile(r'^/api/sessions/([0-9a-f-]{36})/uploads$')


def copy_transfer(source, target, size, digest=None):
    if not isinstance(size, int) or isinstance(size, bool) or not 0 < size <= FILE_BYTES:
        raise ValueError('单个文件需为 1 字节至 100 MiB')
    remaining, prefix = size, b''
    while remaining:
        chunk = source.read(min(CHUNK_BYTES, remaining))
        if not chunk: raise ValueError('文件传输不完整，请重试')
        if len(chunk) > remaining: raise ValueError('文件传输长度无效')
        if len(prefix) < 16: prefix += chunk[:16 - len(prefix)]
        target.write(chunk)
        if digest is not None: digest.update(chunk)
        remaining -= len(chunk)
    return prefix


class FileUploads(Uploads):
    def put(self, thread, identifier, name, data):
        if not isinstance(data, bytes): raise ValueError('附件数据无效')
        return self.put_stream(thread, identifier, name, io.BytesIO(data), len(data))

    def put_stream(self, thread, identifier, name, source, size):
        uuid.UUID(thread); uuid.UUID(identifier); file_name(name)
        if not 0 < size <= FILE_BYTES: raise ValueError('单个附件需为 1 字节至 100 MiB')
        with self.lock:
            folder = self.root / thread / identifier
            meta = folder.with_suffix('.json')
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            internal = _internal_dir(folder, self.root)
            if any(path.is_symlink() for path in (folder.parent, folder, internal, meta)):
                raise ValueError('附件路径无效')
            temporary = internal / ('upload-' + uuid.uuid4().hex + '.part')
            target = None
            try:
                descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                digest = hashlib.sha256()
                with os.fdopen(descriptor, 'wb') as stream:
                    prefix = copy_transfer(source, stream, size, digest)
                    stream.flush(); os.fsync(stream.fileno())
                checksum = digest.hexdigest()
                if meta.exists():
                    prior = self.get(thread, identifier)
                    if prior['sha256'] != checksum or prior['name'] != name:
                        raise ValueError('同一附件标识不能用于不同文件')
                    return self.public(prior)
                image = image_type(prefix)
                target = internal / ('original' + _stored_suffix(name, image))
                temporary.replace(target)
                path = str(target.resolve())
                row = {'id': identifier, 'name': name, 'size': size, 'sha256': checksum,
                       'createdAt': time.time(), 'image': image, 'path': path, 'localPath': path}
                pending = meta.with_suffix('.tmp')
                pending.write_text(json.dumps(row, ensure_ascii=False), encoding='utf-8')
                pending.chmod(0o600); pending.replace(meta)
                return self.public(row)
            finally:
                with contextlib.suppress(FileNotFoundError): temporary.unlink()
                if not meta.exists():
                    if target is not None:
                        with contextlib.suppress(OSError): target.unlink()
                    with contextlib.suppress(OSError): meta.with_suffix('.tmp').unlink()
                    with contextlib.suppress(OSError): internal.rmdir()
                    with contextlib.suppress(OSError): folder.rmdir()


def handle_upload(handler, write, path):
    match = UPLOAD.fullmatch(path) if write else None
    if not match: return False
    try:
        handler.check_request(True)
        if not handler.authorized(True): return True
        query = parse_qs(urlsplit(handler.path).query)
        value = lambda key, default='': query.get(key, [default])[0]
        bridge = handler.server.bridge.for_host(value('host', 'local'))
        if not isinstance(getattr(bridge, 'uploads', None), FileUploads): return False
        if handler.headers.get('Transfer-Encoding') or handler.headers.get_content_type() != 'application/octet-stream':
            raise ValueError('附件上传格式无效')
        sizes = handler.headers.get_all('Content-Length', [])
        if len(sizes) != 1 or not sizes[0].isdigit() or not 0 < int(sizes[0]) <= FILE_BYTES:
            raise ValueError('单个附件需为 1 字节至 100 MiB')
        bridge.store.get(match[1])  # Uploads must never activate a conversation.
        result = bridge.uploads.put_stream(match[1], value('id'), value('name'), handler.rfile, int(sizes[0]))
        handler.output(200, result)
    except PermissionError as exc:
        handler.close_connection = True; handler.output(403, {'error': str(exc)})
    except KeyError:
        handler.close_connection = True; handler.output(404, {'error': '找不到这个会话'})
    except (ValueError, TypeError) as exc:
        handler.close_connection = True; handler.output(400, {'error': str(exc)})
    except (StoreUnavailable, RemoteUnavailable):
        handler.close_connection = True; handler.output(409, {'error': '会话暂不可用，请稍后重试'})
    except OSError:
        handler.close_connection = True; handler.output(409, {'error': '文件传输失败，请检查网络或磁盘空间后重试'})
    return True
