#!/usr/bin/env python3
"""Wrap the supplied SDK/AI release in a signed, package-owned offline update."""
import argparse
import ast
import gzip
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import tarfile

ROOT = Path(__file__).resolve().parents[1]


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    value = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(value)
    return value


def canonical(value):
    return (json.dumps(value, sort_keys=True, indent=2, ensure_ascii=False) + '\n').encode('utf-8')


def digest(path):
    checksum = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(4 * 1024 * 1024), b''):
            checksum.update(block)
    return checksum.hexdigest()


def read_updater_source(path, archive_root):
    """Read bounded publisher assets without extracting or executing them."""
    if not isinstance(archive_root, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,254}', archive_root):
        raise ValueError('Invalid source archive root for Updater assets')
    paths = {'build-source.json': 256 * 1024, 'dist/mingda-updater': 64 * 1024 * 1024,
             'scripts/updater-supervisor.py': 256 * 1024}
    wanted = {archive_root + '/' + name: (name, limit) for name, limit in paths.items()}
    found = {}
    with gzip.open(path, 'rb') as compressed:
        with tarfile.open(fileobj=compressed, mode='r|') as archive:
            for entry in archive:
                if entry.name not in wanted:
                    continue
                name, limit = wanted[entry.name]
                if name in found:
                    raise ValueError('Duplicate Updater source asset')
                if not entry.isfile() or not 0 < entry.size <= limit or entry.mode & ~0o777:
                    raise ValueError('Updater source assets must be bounded regular files')
                if name == 'dist/mingda-updater' and not entry.mode & 0o111:
                    raise ValueError('Updater source executable lacks execute permission')
                raw = archive.extractfile(entry).read()
                if len(raw) != entry.size:
                    raise ValueError('Truncated Updater source asset')
                found[name] = raw
        # Read past the tar terminator so gzip checks its trailer and CRC too.
        while compressed.read(1024 * 1024):
            pass
    if set(found) != set(paths):
        raise ValueError('Missing formal Updater source metadata or payload')
    try:
        source = json.loads(found['build-source.json'])
    except (ValueError, UnicodeError) as error:
        raise ValueError('Invalid Updater build-source metadata') from error
    if (not isinstance(source, dict) or type(source.get('schemaVersion')) is not int
            or source['schemaVersion'] != 1
            or not isinstance(source.get('updaterVersion'), str)
            or not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+', str(source.get('updaterVersion', '')))
            or len(source['updaterVersion']) > 64
            or tuple(map(int, source['updaterVersion'].split('.'))) < (1, 1, 0)
            or not isinstance(source.get('updaterCommit'), str)
            or not re.fullmatch(r'[0-9a-f]{40}', source['updaterCommit'])
            or not isinstance(source.get('sdkCommit'), str)
            or not re.fullmatch(r'[0-9a-f]{40}', source['sdkCommit'])
            or not isinstance(source.get('sdkVersion'), str) or not source['sdkVersion']):
        raise ValueError('Invalid formal Updater version or source identity')
    binary = found['dist/mingda-updater']
    if (len(binary) < 64 or binary[:7] != b'\x7fELF\x02\x01\x01'
            or int.from_bytes(binary[16:18], 'little') not in (2, 3)
            or int.from_bytes(binary[18:20], 'little') != 183):
        raise ValueError('Updater payload must be a Linux ARM64 ELF executable')
    try:
        ast.parse(found['scripts/updater-supervisor.py'].decode('utf-8'), filename='updater-supervisor.py')
    except (SyntaxError, ValueError, UnicodeError) as error:
        raise ValueError('Invalid Updater supervisor Python source') from error
    return source, {'updater-worker': binary, 'updater-supervisor.py': found['scripts/updater-supervisor.py']}


def build(args):
    archive, output = Path(args.archive).absolute(), Path(args.output).absolute()
    materials = output.with_suffix('.materials')
    if output.suffix != '.mdu' or output.exists() or materials.exists():
        raise ValueError('The output package and materials folder must not exist')
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,80}', args.version) or args.sequence < 1:
        raise ValueError('Invalid package version or sequence')
    scripts = ROOT / 'scripts/swupdate/sdk'
    reader = module('sdk_release_archive', scripts / 'archive.py')
    archive_digest = digest(archive)
    output.parent.mkdir(parents=True, exist_ok=True)
    materials.mkdir()
    layout = reader.build_optimized_payloads(archive, materials)
    updater_source = None
    if getattr(args, 'include_updater', False):
        updater_source, assets = read_updater_source(archive, layout['sourceArchiveRoot'])
        if updater_source['sdkVersion'] != layout['sdkVersion']:
            raise ValueError('SDK and Updater build-source versions do not match')
        for name, raw in assets.items():
            (materials / name).write_bytes(raw)
    runtime_files = ['installer.py', 'archive.py', 'compatibility.py', 'state_backup.py', 'retention.py', 'update.sh']
    if updater_source:
        runtime_files.append('updater.py')
    for name in runtime_files:
        (materials / name).write_bytes((scripts / name).read_bytes().replace(b'\r\n', b'\n'))
    (materials / 'README-SDK.txt').write_bytes((scripts / 'README.md').read_bytes().replace(b'\r\n', b'\n'))
    if digest(archive) != archive_digest:
        raise ValueError('The source SDK archive changed during packaging')
    sources = {p.name: str(p) for p in materials.iterdir() if p.is_file() and p.name != 'update.sh'}
    release_id = 'sdk-ai-' + args.version
    spec = {
        'schemaVersion': 1, 'releaseId': release_id, 'component': 'sdk-ai',
        'source': {'layoutVersion': 2, 'layoutFile': 'layout.json',
                   'archiveRoot': layout['sourceArchiveRoot'],
                   'archiveBytes': archive.stat().st_size, 'archiveSha256': archive_digest,
                   'sdkVersion': layout['sdkVersion'], 'runtimeVariants': layout['runtimeVariants'],
                   'catalog': layout['catalog'], 'regularBytes': layout['regularBytes'],
                   'entryCount': layout['entryCount'], 'sourceEntryCount': layout['sourceEntries']},
        'targetRoots': {'sdk': '/opt/mingda/apps/sdk', 'ai-runtime': '/opt/mingda/apps/ai-runtime'},
        'services': {'sdk': 'mingda-app@sdk.service', 'ai-runtime': 'mingda-app@ai-runtime.service'},
        'materials': {name: digest(path) for name, path in sources.items()},
    }
    if updater_source:
        spec['updater'] = {'version': updater_source['updaterVersion'], 'variantId': 'aarch64',
                           'payload': 'updater-worker', 'supervisor': 'updater-supervisor.py',
                           'root': '/opt/mingda/apps/updater', 'binary': '/usr/libexec/mingda-updater',
                           'supervisorPath': '/usr/libexec/mingda-updater-supervisor',
                           'configurationRoot': '/etc/mingda-updater'}
    release = materials / 'release.json'
    release.write_bytes(canonical(spec))
    sources['release.json'] = str(release)
    metadata = {
        'schemaVersion': 2, 'scriptApi': 1, 'releaseId': release_id, 'version': args.version,
        'description': 'SDK and matching X527 AI runtime/models from the supplied release archive',
        'components': [{'id': 'sdk', 'version': layout['sdkVersion'], 'sequence': args.sequence},
                       {'id': 'ai-runtime', 'version': args.version, 'sequence': args.sequence}],
        'firmware': [], 'configChanges': [], 'touchesFirmware': False,
        'touchesScreen': False, 'bootRescue': False, 'recoveryMode': 'replay',
    }
    if updater_source:
        metadata['components'].append({'id': 'updater', 'version': updater_source['updaterVersion'],
                                       'sequence': args.sequence})
        metadata['description'] = 'SDK, matching X527 AI runtime/models and Updater from the supplied release archive'
    recipe = materials / 'recipe.json'
    recipe.write_bytes(canonical({'metadata': metadata, 'script': str(materials / 'update.sh'), 'sources': sources}))
    native = module('sdk_native_builder', ROOT / 'scripts/build-swu.py')
    native.build(recipe, args.key, output, openssl=args.openssl)
    checksum = digest(output)
    output.with_suffix('.mdu.sha256').write_text(checksum + '  ' + output.name + '\n', encoding='ascii')
    receipt = {
        'package': output.name, 'packageBytes': output.stat().st_size, 'packageSha256': checksum,
        'version': args.version, 'sequence': args.sequence, 'releaseId': release_id,
        'sourceArchive': archive.name, 'sourceArchiveSha256': archive_digest,
        'sourceArchiveBytes': archive.stat().st_size, 'sourceArchiveRoot': layout['sourceArchiveRoot'],
        'sourceArchiveBytesPreserved': False, 'releaseFileBytesPreserved': True, 'sdkVersion': layout['sdkVersion'],
        'runtimeVariants': layout['runtimeVariants'], 'entryCount': layout['entryCount'],
        'sourceEntryCount': layout['sourceEntries'], 'regularBytes': layout['regularBytes'],
        'sourceRegularBytes': layout['sourceRegularBytes'], 'layoutVersion': 2,
        'payloads': {name: {'entries': value['entryCount'], 'regularBytes': value['regularBytes'],
                           'compressedBytes': (materials / name).stat().st_size}
                     for name, value in layout['payloads'].items()}, 'selectedComponents': ['sdk', 'ai-runtime'],
        'installsUpdater': False, 'installsJanus': False, 'installsLockSupport': False,
        'touchesFirmware': False, 'touchesScreen': False, 'modifiesCorePrinterServices': False,
        'unknownPreviousVersionAllowed': True, 'requiresRegisteredComponents': [],
        'productFileShaPolicy': 'preserve-source-policy-no-new-file-or-model-digest-gates',
        'outerSignature': 'RSA/SHA256', 'privateKeyIncluded': False, 'physicalPrinterAccessed': False,
    }
    if updater_source:
        receipt.update(installsUpdater=True, updaterVersion=updater_source['updaterVersion'],
                       updaterCommit=updater_source['updaterCommit'], sdkCommit=updater_source['sdkCommit'],
                       updaterSource={'metadata': 'build-source.json', 'binary': 'dist/mingda-updater',
                                      'supervisor': 'scripts/updater-supervisor.py'})
        receipt['selectedComponents'].append('updater')
    (materials / 'build-info.json').write_bytes(canonical(receipt))
    return receipt


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive', required=True)
    parser.add_argument('--version', required=True)
    parser.add_argument('--sequence', required=True, type=int)
    parser.add_argument('--include-updater', action='store_true', help='Include the source archive\'s formal Updater release')
    parser.add_argument('--key', required=True)
    parser.add_argument('--openssl', default='openssl')
    parser.add_argument('--output', required=True)
    print(json.dumps(build(parser.parse_args()), indent=2))
