"""Rebuild the unsigned Device Doctor v2.5 APK from its v2.4 release."""
import argparse
import copy
import hashlib
from pathlib import Path
import struct
import tempfile
from zipfile import ZIP_STORED, ZipFile

ROOT = Path(__file__).resolve().parent
BASE_SHA256 = '0a2afc3b391415e68013b8fb6abdfdc03c4219dfb13550c677e7a43bb75ac32f'


def version_manifest(manifest):
    data = bytearray(manifest)
    # The pinned manifest has a UTF-16 string pool. Both names are the same length.
    old = '2.4'.encode('utf-16le')
    if data.count(old) != 1:
        raise ValueError('Unexpected version name in the base manifest')
    start = data.index(old)
    data[start:start + len(old)] = '2.5'.encode('utf-16le')

    offset = 8
    resource_ids = ()
    updates = 0
    while offset < len(data):
        kind, header_size, chunk_size = struct.unpack_from('<HHI', data, offset)
        if chunk_size < header_size or header_size < 8:
            raise ValueError('Invalid binary XML chunk')
        if kind == 0x0180:  # XML resource map
            count = (chunk_size - header_size) // 4
            resource_ids = struct.unpack_from(f'<{count}I', data, offset + header_size)
        if kind == 0x0102:  # XML start element
            extension = offset + header_size
            first, stride, count = struct.unpack_from('<HHH', data, extension + 8)
            for index in range(count):
                attr = extension + first + index * stride
                name = struct.unpack_from('<I', data, attr + 4)[0]
                if name < len(resource_ids) and resource_ids[name] == 0x0101021b:
                    old_code = struct.unpack_from('<I', data, attr + 16)[0]
                    if old_code != 14 or data[attr + 15] != 0x10:
                        raise ValueError('Unexpected versionCode')
                    struct.pack_into('<I', data, attr + 16, 15)
                    updates += 1
        offset += chunk_size
    if updates != 1 or offset != len(data):
        raise ValueError('Could not update versionCode')
    return data


def rebuild(source, output):
    with source.open('rb') as f:
        if hashlib.file_digest(f, 'sha256').hexdigest() != BASE_SHA256:
            raise ValueError('Expected the original app-release(1).apk, version 2.4 (14)')
    if output.exists():
        raise FileExistsError(f'Output already exists: {output}')
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=output.parent, suffix='.apk.tmp', delete=False) as temp:
        staged = Path(temp.name)
    try:
        with ZipFile(source) as base, ZipFile(staged, 'w') as out:
            for entry in base.infolist():
                name = entry.filename
                if name == 'AndroidManifest.xml':
                    content = version_manifest(base.read(entry))
                elif name.startswith('assets/web/'):
                    content = (ROOT / 'src' / name).read_bytes()
                else:
                    content = base.read(entry)
                info = copy.copy(entry)
                info.extra = b''
                if info.compress_type == ZIP_STORED:
                    alignment = 16384 if name.startswith('lib/') and name.endswith('.so') else 4
                    position = out.fp.tell() + 30 + len(name.encode('utf-8'))
                    if position % alignment:
                        padding = (-position - 6) % alignment
                        info.extra = struct.pack('<HHH', 0xd935, padding + 2, alignment) + bytes(padding)
                out.writestr(info, content)
        staged.rename(output)
    finally:
        staged.unlink(missing_ok=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('base_apk', type=Path)
    parser.add_argument('output_apk', type=Path)
    args = parser.parse_args()
    rebuild(args.base_apk, args.output_apk)
