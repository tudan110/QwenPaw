#!/usr/bin/env python3
"""Prepare the offline gateway image build context and its content-based tag."""
import hashlib
import io
import json
import re
import sys
import tarfile
from pathlib import Path

DEPLOY = Path(__file__).resolve().parents[2]
HIGRESS_VERSION = '2.2.3'
BASE_GATEWAY = 'higress-registry.cn-hangzhou.cr.aliyuncs.com/higress/gateway'
PLUGINS = {
    'mcp-server': DEPLOY / 'higress-standalone/mcp/mcp-server-plugin-2.0.0.oci.tar.gz',
    'ext-auth': DEPLOY / 'mcp-gateway/plugins/ext-auth-plugin-2.0.4.oci.tar.gz',
}


def wasm(archive):
    with tarfile.open(archive) as src:
        files = {entry.name.removeprefix('./'): entry for entry in src if entry.isfile()}

        def read(name):
            return src.extractfile(files[name]).read()

        def blob(desc):
            digest = desc['digest']
            if not re.fullmatch(r'sha256:[0-9a-f]{64}', digest):
                raise ValueError(f'{archive.name}: unexpected OCI digest')
            data = read('blobs/' + digest.replace(':', '/'))
            if hashlib.sha256(data).hexdigest() != digest.split(':')[1] or len(data) != desc['size']:
                raise ValueError(f'{archive.name}: corrupt OCI blob')
            return data

        manifest, = json.loads(read('index.json'))['manifests']
        candidates = []
        for desc in json.loads(blob(manifest))['layers']:
            data = blob(desc)
            if desc['mediaType'] == 'application/vnd.oci.image.layer.v1.tar+gzip':
                with tarfile.open(fileobj=io.BytesIO(data)) as layer:
                    members = [x for x in layer if x.isfile() and x.name.removeprefix('./') == 'plugin.wasm']
                    if len(members) != 1:
                        raise ValueError(f'{archive.name}: expected exactly one plugin.wasm')
                    data = layer.extractfile(members[0]).read()
            if data.startswith(b'\x00asm\x01\x00\x00\x00'):
                candidates.append(data)
        if len(candidates) != 1:
            raise ValueError(f'{archive.name}: expected exactly one Wasm module')
        return candidates[0]


def main():
    image = Path(sys.argv[1])
    image.mkdir()
    for name, archive in PLUGINS.items():
        (image / f'{name}.wasm').write_bytes(wasm(archive))
    dockerfile = (f'FROM {BASE_GATEWAY}:{HIGRESS_VERSION}\n'
                  'COPY --chmod=0444 mcp-server.wasm /opt/zhiguan-mcp-server.wasm\n'
                  'COPY --chmod=0444 ext-auth.wasm /opt/zhiguan-ext-auth.wasm\n')
    fingerprint = hashlib.sha256(dockerfile.encode())
    for name in PLUGINS:
        fingerprint.update(hashlib.sha256((image / f'{name}.wasm').read_bytes()).digest())
    gateway_tag = f'{HIGRESS_VERSION}-zg-{fingerprint.hexdigest()[:12]}'
    (image / 'Dockerfile').write_text(dockerfile)
    print(f'{BASE_GATEWAY}:{gateway_tag}')


if __name__ == '__main__':
    main()
