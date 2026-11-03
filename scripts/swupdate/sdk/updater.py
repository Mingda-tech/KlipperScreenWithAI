"""Package-owned Updater replacement, subordinate to the SDK/AI transaction."""
import ast
import ctypes
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import stat
import struct


SERVICE = 'mingda-updater.service'
DEFAULTS = {'root': '/opt/mingda/apps/updater', 'binary': '/usr/libexec/mingda-updater',
            'supervisorPath': '/usr/libexec/mingda-updater-supervisor',
            'configurationRoot': '/etc/mingda-updater'}
TERMINAL = {'COMMIT', 'ROLLED_BACK', 'CANCELLED', 'EXPIRED'}
PROC = Path('/proc')


class UpdaterError(RuntimeError):
    pass


def safe(path):
    path = Path(path).absolute()
    if '..' in path.parts or any(p.is_symlink() for p in (path, *path.parents)):
        raise UpdaterError('Updater path contains an unexpected link or traversal')
    return path


def checksum(path):
    value = hashlib.sha256()
    with safe(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            value.update(block)
    return value.hexdigest()


def read(path, limit=4 * 1024 * 1024):
    path = safe(path)
    if not path.is_file() or path.stat().st_size > limit:
        raise UpdaterError('Updater metadata is missing or exceeds its size limit')
    value = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(value, dict):
        raise UpdaterError('Updater metadata must be an object')
    return value


def sync(path):
    descriptor = os.open(str(safe(path)), os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def metadata(path):
    path = safe(path)
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o7022:
        raise UpdaterError('Updater fixed file has unsafe ownership or permissions')
    return {'sha256': checksum(path), 'mode': stat.S_IMODE(info.st_mode),
            'uid': info.st_uid, 'gid': info.st_gid}


def exchange(left, right):
    library = ctypes.CDLL(None, use_errno=True)
    function = getattr(library, 'renameat2', None)
    if function is None:
        raise UpdaterError('Updater atomic release exchange is unavailable')
    function.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    function.restype = ctypes.c_int
    if function(-100, os.fsencode(safe(left)), -100, os.fsencode(safe(right)), 2):
        raise OSError(ctypes.get_errno(), 'Updater release exchange failed')
    sync(Path(left).parent)


class Updater:
    def __init__(self, host):
        self.host = host
        self.spec = host.spec['updater']
        self.strict = getattr(host, 'require_root', True)
        if not isinstance(self.spec, dict):
            raise UpdaterError('Invalid Updater declaration')
        if (not re.fullmatch(r'\d+\.\d+\.\d+', str(self.spec.get('version', '')))
                or self.spec.get('variantId') != 'aarch64'):
            raise UpdaterError('Invalid Updater version or variant')
        for name in ('payload', 'supervisor'):
            if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', str(self.spec.get(name, ''))):
                raise UpdaterError('Invalid Updater material name')
        for name, default in DEFAULTS.items():
            value = self.spec.get(name)
            if not isinstance(value, str) or not Path(value).is_absolute() or self.strict and value != default:
                raise UpdaterError('Updater paths differ from the supported installed layout')
            setattr(self, name, safe(value))
        self.payload = safe(host.materials / self.spec['payload'])
        self.supervisor = safe(host.materials / self.spec['supervisor'])
        self.backup = safe(host.job / 'updater-baseline')
        self.target = safe(self.root / 'releases' / self.spec['version'] / self.spec['variantId'])
        self.stage_path = self.target.with_name('.' + self.target.name + '.mdu-' + host.job.name)

    @property
    def state(self):
        return (self.host.state or {}).get('updater')

    def save(self, phase, **values):
        row = dict(self.state or {})
        row.update(values, phase=phase)
        self.host.save(self.host.state['phase'], updater=row)

    def descriptor(self, directory):
        value = read(directory / 'component.json')
        if (value.get('schemaVersion') != 1 or value.get('componentId') != 'updater'
                or not re.fullmatch(r'\d+\.\d+\.\d+', str(value.get('version', '')))
                or value.get('variantId') != 'aarch64'):
            raise UpdaterError('Updater release identity is invalid')
        return value

    def marker(self, directory):
        path = directory / '.mdu-sdk-ai.json'
        return path.is_file() and read(path) == self.host.identity()

    def current(self):
        link = self.root / 'current'
        if not link.is_symlink():
            raise UpdaterError('An installed Updater current link is required')
        target = link.resolve(strict=False)
        parts = target.relative_to(self.root / 'releases').parts
        if len(parts) != 2:
            raise UpdaterError('Updater current link escapes its release root')
        safe(target)
        if not target.is_dir():
            row = self.state or {}
            if (not self.host.state or self.host.state.get('phase') != 'ROLLBACK_INTENT'
                    or row.get('phase') != 'ROLLBACK_INTENT' or row.get('targetExisted') is not False
                    or target != self.target or not self.marker(self.stage_path)):
                raise UpdaterError('Updater current link selects a missing release')
        else:
            descriptor = self.descriptor(target)
            if parts != (descriptor['version'], descriptor['variantId']):
                raise UpdaterError('Updater path and release identity disagree')
            for path in (self.root, self.root / 'releases', target.parent, target, target / 'bin',
                         target / 'bin/application', target / 'component.json'):
                info = safe(path).stat()
                if self.strict and info.st_uid != 0 or info.st_mode & 0o022:
                    raise UpdaterError('Updater releases must remain controlled by root')
        if self.strict and link.lstat().st_uid != 0:
            raise UpdaterError('Updater current link must remain controlled by root')
        if self.state and str(target) not in (self.state['baseline']['current']['target'], str(self.target)):
            raise UpdaterError('Updater current link changed outside this task')
        if (self.state and str(target) != self.state['baseline']['current']['target'] and target.is_dir()
                and (not self.host.state.get('stopIntent') or not self.marker(target))):
            raise UpdaterError('Updater current selects an unowned candidate')
        return {'link': os.readlink(link), 'target': str(target)}

    def configuration(self):
        config_path = self.configurationRoot / 'config.json'
        config = read(config_path)
        paths = [config_path, *self.configurationRoot.rglob('*.json')]
        for field in ('credentialsPath', 'deviceProfilePath', 'trustedRootPath', 'machineSnPath'):
            value = config.get(field)
            if not isinstance(value, str) or not Path(value).is_absolute():
                raise UpdaterError('Installed Updater configuration is incomplete')
            paths.append(Path(value))
        policy = config.get('componentPolicyDir')
        if not isinstance(policy, str) or not safe(policy).is_dir():
            raise UpdaterError('Installed Updater policy directory is missing')
        paths.extend(safe(policy).glob('*.json'))
        records = {}
        for path in paths:
            path = safe(path)
            info = path.stat()
            if (not path.is_file() or info.st_size > 4 * 1024 * 1024 or info.st_mode & 0o022
                    or self.strict and str(path) != config['credentialsPath'] and info.st_uid != 0):
                raise UpdaterError('Installed Updater configuration is unsafe')
            if str(path) == config['credentialsPath'] and info.st_mode & 0o077:
                raise UpdaterError('Updater credentials must remain private')
            records[str(path)] = {'sha256': checksum(path), 'mode': stat.S_IMODE(info.st_mode),
                                  'uid': info.st_uid, 'gid': info.st_gid}
        if self.state and records != self.state['baseline']['configuration']:
            raise UpdaterError('Updater identity or configuration changed during the task')
        return config, records

    def transactions(self, config):
        root = safe(config.get('stateRoot') or '/var/lib/mingda-updater/transactions')
        if self.strict:
            root.relative_to(Path('/var/lib/mingda-updater'))
        if not root.exists():
            return
        if not root.is_dir():
            raise UpdaterError('Updater transaction directory is invalid')
        for item in root.iterdir():
            safe(item)
            if not item.is_dir():
                continue
            value = read(item / 'state.json')
            components = value.get('components')
            phase = value.get('phase')
            if (type(value.get('schemaVersion')) is not int or value['schemaVersion'] != 1 or value.get('jobId') != item.name
                    or not isinstance(value.get('releaseId'), str) or not value['releaseId']
                    or not isinstance(components, dict)):
                raise UpdaterError('Updater has an invalid transaction journal')
            for field in ('pendingRestart', 'reportPending', 'activationGranted', 'cancelPending'):
                if field in value and type(value[field]) is not bool:
                    raise UpdaterError('Updater transaction control flags are invalid')
            for field in ('executionId', 'cancelRequestId'):
                if field in value and not isinstance(value[field], str):
                    raise UpdaterError('Updater transaction execution identity is invalid')
            control_path = item / 'control.json'
            if control_path.exists():
                control = read(control_path)
                execution = control.get('executionId')
                if (control.get('jobId') != value['jobId'] or control.get('releaseId') != value['releaseId']
                        or not isinstance(execution, str) or not execution
                        or value.get('executionId') and value['executionId'] != execution
                        or value.get('cancelRequestId') and control.get('cancelRequestId')
                        and value['cancelRequestId'] != control['cancelRequestId']
                        or 'cancelRequestId' in control and not isinstance(control['cancelRequestId'], str)
                        or 'activationGranted' in control and type(control['activationGranted']) is not bool):
                    raise UpdaterError('Updater execution control journal differs from its transaction')
                value['activationGranted'] = value.get('activationGranted', False) or control.get('activationGranted', False)
                value['cancelRequestId'] = value.get('cancelRequestId') or control.get('cancelRequestId', '')
            elif value.get('executionId'):
                raise UpdaterError('Updater execution control journal is missing')
            if any(not isinstance(row, dict) or type(row.get('changed')) is not bool
                   or type(row.get('switched')) is not bool for row in components.values()):
                raise UpdaterError('Updater component recovery records are invalid')
            switched = any(row.get('switched') for row in components.values())
            changed = any(row.get('changed') for row in components.values())
            if (value.get('pendingRestart') or value.get('cancelPending')
                    or phase not in TERMINAL and not (phase == 'FAILURE' and not switched and not changed
                                                     and not value.get('activationGranted'))
                    or phase in ('ROLLED_BACK', 'CANCELLED', 'EXPIRED') and switched):
                raise UpdaterError('Updater has an unfinished or uncertain online update')

    def service_info(self):
        value = self.host.service(SERVICE, 'User', 'ExecStart', 'MainPID', 'ActiveState', 'ControlGroup')
        command = value.get('ExecStart', '')
        match = re.search(r'argv\[\]=([^;]+)', command)
        args = shlex.split(match.group(1).strip() if match else command)
        if value.get('User', '') not in ('', 'root') or args != ['/usr/bin/python3', str(self.supervisorPath)]:
            raise UpdaterError('Updater service does not use the supported root supervisor')
        active = value.get('ActiveState')
        pid = value.get('MainPID', '')
        if (active not in ('active', 'inactive', 'failed') or not pid.isdecimal()
                or active == 'active' and int(pid) < 2 or active != 'active' and pid != '0'):
            raise UpdaterError('Updater service state is unknown or changing')
        return value

    @staticmethod
    def arm64(path):
        with safe(path).open('rb') as stream:
            header = stream.read(64)
        if (len(header) < 20 or header[:7] != b'\x7fELF\x02\x01\x01'
                or int.from_bytes(header[16:18], 'little') not in (2, 3)
                or int.from_bytes(header[18:20], 'little') != 183):
            raise UpdaterError('Updater material is not a Linux ARM64 executable')

    def version(self, path):
        value = self.host.command([str(safe(path)), '--version'], 30).strip()
        if not re.fullmatch(r'\d+\.\d+\.\d+', value):
            raise UpdaterError('Updater did not report a valid version')
        return value

    def check(self):
        self.arm64(self.payload)
        ast.parse(self.supervisor.read_text(encoding='utf-8'))
        for path in (self.binary, self.supervisorPath):
            value = metadata(path)
            if self.strict and value['uid'] != 0:
                raise UpdaterError('Updater fixed bootstrap files must be root-owned')
        self.service_info()
        config, records = self.configuration()
        self.transactions(config)
        current = self.current()
        if self.state:
            self.verify_backups()
            baseline = self.state['baseline']
            directory = Path(current['target'])
            if (str(directory) == baseline['current']['target'] and directory.is_dir()
                    and not (directory == self.target and self.marker(directory))
                    and (self.descriptor(directory) != baseline['descriptor']
                         or checksum(directory / 'bin/application') != baseline['workerSha256'])):
                raise UpdaterError('Original Updater worker changed during the task')
            for name, path, source in (('binary', self.binary, self.payload),
                                       ('supervisor', self.supervisorPath, self.supervisor)):
                allowed = {baseline['files'][name]['sha256']}
                if self.host.state.get('stopIntent'):
                    allowed.add(checksum(source))
                if checksum(path) not in allowed:
                    raise UpdaterError('Updater fixed file was changed outside this task')
        elif self.version(Path(current['target']) / 'bin/application') != self.descriptor(Path(current['target']))['version']:
            raise UpdaterError('Installed Updater worker identity differs')
        return config, records

    def atomic_copy(self, source, destination, original):
        destination = safe(destination)
        temporary = destination.with_name('.' + destination.name + '.mdu-' + self.host.job.name + '.next')
        safe(temporary)
        descriptor = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, 'wb') as output, safe(source).open('rb') as stream:
            shutil.copyfileobj(stream, output, 1024 * 1024)
            os.fchmod(output.fileno(), original['mode'])
            os.fchown(output.fileno(), original['uid'], original['gid'])
            output.flush(); os.fsync(output.fileno())
        os.replace(temporary, destination)
        sync(destination.parent)

    def capture(self):
        if self.state and self.state.get('phase') != 'BASELINE_COPY_INTENT':
            self.verify_backups()
            return
        if self.host.state.get('stopIntent'):
            raise UpdaterError('Cannot learn an Updater baseline after service disruption')
        if not self.state:
            config, records = self.check()
            current = self.current()
            files = {name: metadata(path) for name, path in (('binary', self.binary), ('supervisor', self.supervisorPath))}
            baseline = {'current': current, 'descriptor': self.descriptor(Path(current['target'])),
                        'workerSha256': checksum(Path(current['target']) / 'bin/application'),
                        'files': files, 'fixedVersion': self.version(self.binary),
                        'configuration': records, 'service': self.service_info()}
            self.save('BASELINE_COPY_INTENT', baseline=baseline, identity=self.host.identity())
        self.backup.mkdir(mode=0o700, exist_ok=True)
        for name, path in (('binary', self.binary), ('supervisor', self.supervisorPath)):
            original = self.state['baseline']['files'][name]
            if metadata(path) != original:
                raise UpdaterError('Original Updater fixed file changed before its backup completed')
            self.atomic_copy(path, self.backup / name, {**original, 'mode': 0o600})
        sync(self.backup)
        self.save('CAPTURED')
        self.verify_backups()

    def verify_backups(self):
        if not self.state or self.state.get('identity') != self.host.identity():
            raise UpdaterError('Updater recovery state does not belong to this task')
        if self.state.get('phase') == 'BASELINE_COPY_INTENT':
            return
        for name, row in self.state['baseline']['files'].items():
            if checksum(self.backup / name) != row['sha256']:
                raise UpdaterError('Saved Updater bootstrap baseline changed')

    def stage(self):
        self.capture()
        if self.host.state.get('stopIntent'):
            raise UpdaterError('Cannot restage Updater after services may have changed')
        self.check()
        self.target.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
        safe(self.target.parent)
        os.chmod(self.target.parent, 0o755)
        if self.stage_path.exists():
            if self.state.get('stage') != str(self.stage_path):
                raise UpdaterError('A foreign Updater staging directory exists')
            safe(self.stage_path)
            shutil.rmtree(self.stage_path)
        existing = self.state.get('targetExisted')
        if existing is None:
            existing = self.target.exists()
        if self.target.exists():
            descriptor = self.descriptor(self.target)
            if descriptor['version'] != self.spec['version']:
                raise UpdaterError('Existing Updater target has a different identity')
        elif existing:
            raise UpdaterError('Original cached Updater target disappeared')
        required = self.payload.stat().st_size + self.supervisor.stat().st_size + 64 * 1024 * 1024
        if shutil.disk_usage(self.target.parent).free < required:
            raise UpdaterError('Insufficient storage to stage Updater and retain its baseline')
        self.save('STAGING_INTENT', target=str(self.target), stage=str(self.stage_path), targetExisted=existing)
        self.stage_path.mkdir(mode=0o700)
        (self.stage_path / 'bin').mkdir(mode=0o755)
        os.chmod(self.stage_path / 'bin', 0o755)
        original = {'mode': 0o755, 'uid': os.geteuid(), 'gid': os.getegid()}
        self.atomic_copy(self.payload, self.stage_path / 'bin/application', original)
        for name, value in (('component.json', {'schemaVersion': 1, 'componentId': 'updater',
                                             'version': self.spec['version'], 'variantId': 'aarch64'}),
                            ('.mdu-sdk-ai.json', self.host.identity())):
            path = self.stage_path / name
            with path.open('x', encoding='utf-8') as stream:
                json.dump(value, stream, sort_keys=True); stream.write('\n')
                stream.flush(); os.fchmod(stream.fileno(), 0o644); os.fsync(stream.fileno())
        self.arm64(self.stage_path / 'bin/application')
        if self.version(self.stage_path / 'bin/application') != self.spec['version']:
            raise UpdaterError('Staged Updater version differs')
        sync(self.stage_path / 'bin'); sync(self.stage_path); sync(self.target.parent)
        self.save('STAGED')

    def stop(self):
        config, _ = self.configuration()
        self.transactions(config)
        self._stop_group = self.service_info().get('ControlGroup', '')
        self.host.command(['systemctl', 'stop', SERVICE], 60)
        self.stopped()
        self.current()
        self.transactions(config)

    def stopped(self):
        value = self.service_info()
        if value.get('MainPID') != '0' or value.get('ActiveState') not in ('inactive', 'failed'):
            raise UpdaterError('Updater supervisor did not stop')
        # The control-group property may already be empty after systemctl stop.
        # /proc works with both cgroup v1 and v2, including deleted executables
        # and a custom KillMode which leaves a worker or helper alive.
        groups = {value.get('ControlGroup'), getattr(self, '_stop_group', None)}
        if self.state:
            groups.add(self.state['baseline']['service'].get('ControlGroup'))
        groups.discard(None); groups.discard('')
        for process in PROC.iterdir():
            if not process.name.isdecimal():
                continue
            try:
                try:
                    executable = os.readlink(process / 'exe')
                except FileNotFoundError:
                    executable = ''  # A kernel thread or zombie has no userspace executable.
                candidate = Path(executable.removesuffix(' (deleted)')) if executable else None
                if candidate is not None and (candidate == self.binary or candidate == self.root or self.root in candidate.parents):
                    raise UpdaterError('Updater executable is still running after service stop')
                for line in (process / 'cgroup').read_text().splitlines():
                    parts = line.split(':', 2)
                    if len(parts) != 3:
                        raise UpdaterError('Cannot confirm Updater process cgroup identity')
                    group = parts[2]
                    if (SERVICE in Path(group).parts
                            or any(group == name or group.startswith(name + '/') for name in groups)):
                        raise UpdaterError('Updater service still has running worker or helper processes')
            except FileNotFoundError:
                if process.exists():
                    raise UpdaterError('Cannot confirm a live process exited the Updater service')
            except PermissionError as error:
                raise UpdaterError('Cannot inspect processes to confirm Updater stopped') from error

    def link(self, value):
        target = Path(value)
        resolved = target if target.is_absolute() else self.root / target
        safe(resolved).relative_to(self.root / 'releases')
        if not resolved.is_dir():
            raise UpdaterError('Updater link target is unavailable')
        temporary = self.root / ('.current.mdu-' + self.host.job.name)
        if temporary.is_symlink():
            allowed = {str(self.target), self.state['baseline']['current']['link']}
            if os.readlink(temporary) not in allowed:
                raise UpdaterError('Foreign pending Updater current link')
            temporary.unlink()
        elif temporary.exists():
            raise UpdaterError('Pending Updater current path is not a link')
        os.symlink(value, temporary)
        os.replace(temporary, self.root / 'current')
        sync(self.root)

    def switch(self):
        self.verify_backups()
        if not self.host.state.get('stopIntent'):
            raise UpdaterError('Updater switch requires a durable stop intent')
        self.stopped()
        self.current()
        if not self.marker(self.target):
            if not self.marker(self.stage_path):
                raise UpdaterError('Verified Updater candidate is missing')
            self.save('RELEASE_INTENT')
            os.chmod(self.stage_path, 0o755)
            sync(self.stage_path)
            if self.state['targetExisted']:
                exchange(self.target, self.stage_path)
            else:
                if self.target.exists():
                    raise UpdaterError('Updater target appeared outside this task')
                os.replace(self.stage_path, self.target); sync(self.target.parent)
        self.save('LINK_INTENT')
        self.link(str(self.target))
        for name, source, target in (('binary', self.payload, self.binary),
                                     ('supervisor', self.supervisor, self.supervisorPath)):
            self.save('FIXED_' + name.upper() + '_INTENT')
            self.atomic_copy(source, target, self.state['baseline']['files'][name])
        self.save('SWITCHED')

    def start(self):
        if (self.state and self.state.get('phase') == 'ROLLED_BACK'
                and self.state['baseline']['service'].get('ActiveState') != 'active'):
            return
        self.host.command(['systemctl', 'start', SERVICE], 60)

    @staticmethod
    def process(pid):
        directory = Path('/proc') / str(pid)
        status = dict(line.split(':', 1) for line in (directory / 'status').read_text().splitlines() if ':' in line)
        raw = (directory / 'stat').read_text().rsplit(')', 1)[1].split()
        info = (directory / 'exe').stat()
        return {'ppid': int(status['PPid']), 'inode': (info.st_dev, info.st_ino), 'start': raw[19],
                'cgroup': (directory / 'cgroup').read_text(),
                'argv': (directory / 'cmdline').read_bytes().rstrip(b'\0').split(b'\0')}

    def socket_version(self, path, service, expected):
        pid = int(service.get('MainPID', '0'))
        if service.get('ActiveState') != 'active' or pid < 2:
            raise UpdaterError('Updater supervisor is not active')
        supervisor = self.process(pid)
        if len(supervisor['argv']) != 2 or supervisor['argv'][1] != os.fsencode(self.supervisorPath):
            raise UpdaterError('Updater service process is not its configured supervisor')
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(5)
            connection.connect(str(safe(path)))
            worker_pid, uid, _ = struct.unpack('3i', connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            worker = self.process(worker_pid)
            application = safe(expected / 'bin/application').stat()
            if (self.strict and uid != 0 or worker['ppid'] != pid or worker['cgroup'] != supervisor['cgroup']
                    or worker['inode'] != (application.st_dev, application.st_ino)):
                raise UpdaterError('Updater socket does not belong to the selected worker')
            connection.sendall(b'{"action":"version"}\n')
            raw = b''
            while b'\n' not in raw and len(raw) <= 65536:
                block = connection.recv(min(4096, 65537 - len(raw)))
                if not block:
                    break
                raw += block
            if len(raw) > 65536 or not raw.endswith(b'\n'):
                raise UpdaterError('Updater socket returned an incomplete version reply')
            result = json.loads(raw)
            if not isinstance(result, dict) or result.get('accepted') is not True:
                raise UpdaterError('Updater socket rejected its version request')
            if self.process(worker_pid) != worker or self.process(pid) != supervisor:
                raise UpdaterError('Updater process identity changed during its health check')
            return result.get('updaterVersion')

    def health(self, target=True):
        self.verify_backups()
        expected = self.target if target else Path(self.state['baseline']['current']['target'])
        version = self.spec['version'] if target else self.state['baseline']['descriptor']['version']
        fixed = self.spec['version'] if target else self.state['baseline']['fixedVersion']
        deadline = self.host.monotonic() + 30
        while True:
            try:
                config, _ = self.configuration()
                self.transactions(config)
                if self.current()['target'] != str(expected):
                    raise UpdaterError('Updater current does not select the verified release')
                if target and not self.marker(expected):
                    raise UpdaterError('Updater current candidate has no task identity')
                if not target and checksum(expected / 'bin/application') != self.state['baseline']['workerSha256']:
                    raise UpdaterError('Restored Updater worker differs from its original baseline')
                for name, path, source in (('binary', self.binary, self.payload),
                                           ('supervisor', self.supervisorPath, self.supervisor)):
                    original = self.state['baseline']['files'][name]
                    expected_file = {**original, 'sha256': checksum(source)} if target else original
                    if metadata(path) != expected_file:
                        raise UpdaterError('Updater bootstrap file identity differs')
                if self.version(self.binary) != fixed or self.version(expected / 'bin/application') != version:
                    raise UpdaterError('Updater executable version differs from its installed identity')
                service = self.service_info()
                if not target and self.state['baseline']['service'].get('ActiveState') != 'active':
                    if service.get('MainPID') != '0' or service.get('ActiveState') not in ('inactive', 'failed'):
                        raise UpdaterError('Originally stopped Updater did not remain stopped after rollback')
                    return
                path = config.get('wakeSocket') or '/run/mingda-updater/updater.sock'
                if self.socket_version(path, service, expected) != version:
                    raise UpdaterError('Running Updater reports a different version')
                return
            except Exception:
                if self.host.monotonic() >= deadline:
                    raise UpdaterError('Updater local health verification timed out')
                self.host.sleep(1)

    def rollback(self):
        self.verify_backups()
        if self.state.get('phase') == 'ROLLED_BACK':
            return
        self.stopped()
        self.save('ROLLBACK_INTENT')
        self.current()
        if self.marker(self.target):
            if self.state['targetExisted']:
                if not self.stage_path.is_dir() or self.marker(self.stage_path):
                    raise UpdaterError('Original Updater target backup is unavailable')
                exchange(self.target, self.stage_path)
            else:
                if self.stage_path.exists():
                    raise UpdaterError('Updater candidate withdrawal conflicts with its stage')
                os.replace(self.target, self.stage_path); sync(self.target.parent)
        self.link(self.state['baseline']['current']['link'])
        for name, path in (('binary', self.binary), ('supervisor', self.supervisorPath)):
            self.save('ROLLBACK_' + name.upper() + '_INTENT')
            self.atomic_copy(self.backup / name, path, self.state['baseline']['files'][name])
        self.save('ROLLED_BACK')
