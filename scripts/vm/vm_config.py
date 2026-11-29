from dataclasses import dataclass
import json
import os
from pathlib import Path
import stat


class ConfigError(ValueError):
    """A profile or requested override cannot produce a supported launch."""


def object_fields(value, label, required, optional=()):
    if not isinstance(value, dict):
        raise ConfigError(f'{label} must be an object')
    missing = set(required) - value.keys()
    unknown = value.keys() - set(required) - set(optional)
    if missing or unknown:
        raise ConfigError(f'{label}: missing fields {sorted(missing)}, unknown fields {sorted(unknown)}')
    return value


def text(value, label):
    if not isinstance(value, str) or not value or any(ord(char) < 32 for char in value):
        raise ConfigError(f'{label} must be a nonempty string without control characters')
    return value


def choice(value, label, choices):
    if value not in choices or not isinstance(value, str):
        raise ConfigError(f'{label} must be one of {", ".join(choices)}')
    return value


def integer(value, label, minimum, maximum):
    # JSON booleans are Python ints too; accepting true as one CPU hides typos.
    if type(value) is not int or not minimum <= value <= maximum:
        raise ConfigError(f'{label} must be an integer in {minimum}..{maximum}')
    return value


def boolean(value, label):
    if type(value) is not bool:
        raise ConfigError(f'{label} must be a boolean')
    return value


def path_at(value, base, label):
    path = Path(text(value, label)).expanduser()
    return (base / path).resolve()


def socket_path_at(value, base, label):
    # Peers compare socket paths as written; resolving symlinks such as /tmp would change the accepted sender.
    path = Path(text(value, label)).expanduser()
    return Path(os.path.abspath(base / path))


def datagram_value(local, remote, mac=None):
    # The --device grammar used by --net: ',,' is a literal comma in a path.
    value = f"dgram,local={str(local).replace(',', ',,')},remote={str(remote).replace(',', ',,')}"
    return value + (f',mac={mac}' if mac else '')


def datagram_link(network, net, base):
    # (local, remote) for mode dgram; a link needs both paths, nothing else may set them.
    paths = [name for name in ('local', 'remote') if network.get(name) is not None]
    if net != 'dgram':
        if paths and network['mode'] == 'dgram':
            return None  # an explicit --net override replaces the saved link for this run
        if paths:
            raise ConfigError('network.local/remote require network.mode=dgram')
        return None
    if len(paths) != 2:
        raise ConfigError('network.mode=dgram requires network.local and network.remote')
    return (socket_path_at(network['local'], base, 'network.local'),
            socket_path_at(network['remote'], base, 'network.remote'))


# Pass values through to the launcher so profiles use the same validation grammar.
USER_SETTING_TEXT = ('net', 'host', 'dns', 'dhcpstart', 'hostname', 'domainname',
                     'ipv6-net', 'ipv6-host', 'ipv6-dns')
USER_SETTING_SWITCHES = ('dhcp', 'restrict', 'host-loopback', 'ipv6')


def user_settings(network, net, override):
    raw = network.get('settings')
    if raw is None:
        return ''
    if net != 'user':
        if override is not None:
            return ''  # an explicit --net override replaces the saved network and its settings
        raise ConfigError('network.settings requires network.mode=user')
    settings = object_fields(raw, 'network.settings', (),
                             USER_SETTING_TEXT + USER_SETTING_SWITCHES + ('dnssearch',))
    items = []
    for key in USER_SETTING_TEXT + USER_SETTING_SWITCHES:
        if key not in settings:
            continue
        label = f'network.settings.{key}'
        if key in USER_SETTING_SWITCHES:
            value = 'on' if boolean(settings[key], label) else 'off'
        else:
            value = text(settings[key], label)
        items.append(f",{key}={value.replace(',', ',,')}")  # ',,' is a literal comma
    search = settings.get('dnssearch', [])
    if not isinstance(search, list):
        raise ConfigError('network.settings.dnssearch must be an array')
    for name in search:
        items.append(f",dnssearch={text(name, 'network.settings.dnssearch entry').replace(',', ',,')}")
    return ''.join(items)


def unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ConfigError(f'duplicate JSON field: {key}')
        result[key] = value
    return result


@dataclass(frozen=True)
class Disk:
    path: Path
    interface: str
    mode: str
    format: str = 'auto'


@dataclass(frozen=True)
class UsbDisk:
    path: Path
    mode: str
    format: str = 'auto'


@dataclass(frozen=True)
class Tpm:
    binary: Path
    state: Path

    @property
    def data(self):
        return self.state / 'data'

    @property
    def control(self):
        return self.state / 'ctrl'


@dataclass(frozen=True)
class Share:
    tag: str
    path: Path
    mode: str = 'read-only'


@dataclass(frozen=True)
class Profile:
    source: Path
    name: str
    binary: Path
    machine: str
    cpus: int
    ram_mib: int
    pmu: str
    firmware: Path
    variables: Path
    disk: Disk | None
    display: str
    gpu: str
    pointer: str
    display_scaling: str
    usb: bool
    network: str
    forwards: tuple[str, ...]
    entropy: str
    cdrom: Path | None
    tpm: Tpm | None
    runtime: Path
    lock: Path
    screenshot: bool
    balloon: bool = False
    audio: str = 'none'
    audio_compat: str = 'standard'
    usb_disk: UsbDisk | None = None
    monitor: Path | None = None
    cdrom_drive: bool = False
    guest_agent: bool = False
    resume: Path | None = None
    shares: tuple[Share, ...] = ()
    share_uid: int = 1000
    share_gid: int = 1000
    clipboard: bool = False
    guest_exec: bool = False  # allow monitor guest.exec; requires guest_agent
    datagram: tuple[Path, Path] | None = None  # (local, remote) when network is dgram
    mac: str | None = None
    user_settings: str = ''  # ',KEY=VALUE' --net user settings
    network_device: str = 'virtio-net'

    def command(self, run_directory=None):
        command = [
            str(self.binary), '--backend', 'hvf', '--machine', self.machine,
            '--cpus', str(self.cpus), '--ram-mib', str(self.ram_mib),
            '--pmu', self.pmu, '--firmware', str(self.firmware),
            '--uefi-vars', str(self.variables),
        ]
        for share in self.shares:
            command += ['--share-rw' if share.mode == 'persistent' else '--share',
                        f'{share.tag}={share.path}']
        if self.shares:
            command += ['--share-uid', str(self.share_uid), '--share-gid', str(self.share_gid)]
        if self.disk:
            command += ['--disk', str(self.disk.path), '--disk-interface', self.disk.interface]
            if self.disk.format != 'auto':
                command += ['--disk-format', self.disk.format]
            if self.disk.mode == 'persistent':
                command.append('--disk-writable')
            elif self.disk.mode == 'ephemeral':
                command.append('--disk-ephemeral')
        if self.display != 'none':
            command += ['--display', self.display, '--gpu', self.gpu, '--pointer', self.pointer]
        if self.display == 'cocoa':
            command += ['--display-scaling', self.display_scaling]
        if self.usb:
            command.append('--usb')
        if self.clipboard:
            command += ["--clipboard"]
        if self.guest_agent:
            command += ['--guest-agent']
        if self.guest_exec:
            command += ['--guest-exec']
        if self.balloon:
            command += ['--balloon']
        if self.audio == 'host':
            command += ['--audio', 'host']
            if self.audio_compat != 'standard':
                command += ['--audio-compat', self.audio_compat]
        if self.network_device == 'usb-net' and self.network != 'none':
            if self.network == 'user':
                value = 'usb-net,backend=user' + self.user_settings
                if self.mac:
                    value += f',mac={self.mac}'
                for rule in self.forwards:
                    value += ',hostfwd=' + rule.replace(',', ',,')
            else:
                value = 'usb-net,backend=' + datagram_value(*self.datagram, self.mac)
            command += ['--device', value]
        elif self.network == 'user':
            command += ['--net', 'user' + self.user_settings + (f',mac={self.mac}' if self.mac else '')]
            for rule in self.forwards:
                command += ['--hostfwd', rule]
        elif self.network == 'dgram':
            command += ['--net', datagram_value(*self.datagram, self.mac)]
        if self.entropy == 'host':
            command += ['--rng', 'host']
        if self.cdrom:
            command += ['--cdrom', str(self.cdrom)]
        elif self.cdrom_drive:
            command.append('--cdrom-empty')
        if self.usb_disk:
            command += ['--usb-disk', str(self.usb_disk.path)]
            if self.usb_disk.format != 'auto':
                command += ['--usb-disk-format', self.usb_disk.format]
            if self.usb_disk.mode == 'persistent':
                command.append('--usb-disk-writable')
            elif self.usb_disk.mode == 'ephemeral':
                command.append('--usb-disk-ephemeral')
        if self.tpm:
            command += ['--tpm-swtpm', str(self.tpm.data), '--tpm-control', str(self.tpm.control)]
        if self.resume:
            command += ['--resume', str(self.resume)]
        if self.monitor:
            command += ['--monitor-dir', str(self.monitor)]
        if self.screenshot and run_directory is not None:
            command += ['--screenshot', str(run_directory / 'final.ppm')]
        return command

    def guarded_images(self):
        images = [(self.variables, True)]
        if self.disk:
            images.append((self.disk.path, self.disk.mode == 'persistent'))
        if self.usb_disk:
            images.append((self.usb_disk.path, self.usb_disk.mode == 'persistent'))
        return images

    def check_files(self):
        for share in self.shares:
            if not share.path.is_dir():
                raise ConfigError(f'shared folder must be a directory: {share.path}')
        files = [(self.binary, True, False), (self.firmware, False, False),
                 (self.variables, False, True)]
        if self.disk:
            files.append((self.disk.path, False, self.disk.mode == 'persistent'))
        if self.cdrom:
            files.append((self.cdrom, False, False))
        if self.usb_disk:
            files.append((self.usb_disk.path, False, self.usb_disk.mode == 'persistent'))
            size = self.usb_disk.path.stat().st_size
            # Container virtual capacity belongs to the Yugolang parser. The
            # launcher checks alignment for explicit raw or unrecognized magic.
            with self.usb_disk.path.open('rb') as stream:
                signature = stream.read(8)
            raw = self.usb_disk.format == 'raw' or (self.usb_disk.format == 'auto' and
                  not (signature.startswith(b'QFI\xfb') or signature == b'vhdxfile'))
            if raw and (size < 512 or size % 512):
                raise ConfigError('USB disk image must contain complete 512-byte logical blocks')
        if self.tpm:
            files.append((self.tpm.binary, True, False))
            if not self.tpm.state.is_dir():
                raise ConfigError(f'TPM state directory must already exist: {self.tpm.state}')
        identities = {}
        for path, executable, writable in files:
            info = path.stat()
            if not stat.S_ISREG(info.st_mode):
                raise ConfigError(f'expected a regular file: {path}')
            access = os.R_OK | (os.X_OK if executable else 0) | (os.W_OK if writable else 0)
            if not os.access(path, access):
                raise ConfigError(f'file lacks required read/write/execute access: {path}')
            identity = (info.st_dev, info.st_ino)
            # In particular, never open the code ROM or a disk as writable
            # variable flash, including through a hard-link alias.
            if identity in identities:
                raise ConfigError(f'profile inputs alias the same file: {identities[identity]} and {path}')
            identities[identity] = path
        if self.lock.exists():
            info = self.lock.stat()
            if (info.st_dev, info.st_ino) in identities:
                raise ConfigError('runtime.lock must not alias a guest input or executable')


def load_profile(filename, options):
    source = Path(filename).expanduser().resolve(strict=True)
    raw = json.loads(source.read_text(), object_pairs_hook=unique_fields)
    if isinstance(raw, dict) and raw.get('machine') == APPLE_VIRT_MACHINE:
        return load_apple_virt_profile(source, raw, options)
    data = object_fields(raw, 'profile',
                         ('version', 'name', 'binary', 'machine', 'cpu', 'memory_mib',
                          'firmware', 'disk', 'display', 'usb', 'network', 'tpm', 'runtime'),
                         ('media', 'entropy', 'balloon', 'guest_agent', 'guest_exec', 'clipboard', 'audio', 'audio_compat', 'usb_disk', 'monitor', 'shares', 'share_uid', 'share_gid'))
    if type(data['version']) is not int or data['version'] != 1:
        raise ConfigError('unsupported profile version; expected 1')
    base = source.parent

    def saved_path(value, label):
        return path_at(value, base, label)

    def override_path(option, saved, label):
        value = getattr(options, option, None)
        # Saved paths are profile-relative; command-line paths are cwd-relative.
        return path_at(value, Path.cwd(), label) if value is not None else saved_path(saved, label)

    machine = choice(data['machine'], 'machine', ('virt-aarch64-v1', 'virt-aarch64-v2'))
    cpu = object_fields(data['cpu'], 'cpu', ('count', 'pmu'))
    cpus = integer(options.cpus if options.cpus is not None else cpu['count'], 'cpu.count', 1, 4)
    if cpus not in (1, 2, 4) or (machine == 'virt-aarch64-v1' and cpus != 1):
        raise ConfigError('this machine supports 1 CPU on v1 and 1, 2 or 4 CPUs on v2')
    # These are the current UEFI/board limits, not a JSON-format restriction.
    ram_limit_mib = 1024 if machine == 'virt-aarch64-v1' else 8192
    ram = integer(options.ram_mib if options.ram_mib is not None else data['memory_mib'],
                  'memory_mib', 128, ram_limit_mib)
    firmware = object_fields(data['firmware'], 'firmware', ('code', 'variables'))
    disk = None
    if data['disk'] is not None:
        entry = object_fields(data['disk'], 'disk', ('path', 'interface', 'mode'), ('format',))
        disk = Disk(saved_path(entry['path'], 'disk.path'),
                    choice(entry['interface'], 'disk.interface', ('virtio', 'nvme')),
                    choice(entry['mode'], 'disk.mode', ('read-only', 'persistent', 'ephemeral')),
                    choice(entry.get('format', 'auto'), 'disk.format', ('auto', 'raw', 'qcow2', 'vhdx')))
    usb_disk = None
    if data.get('usb_disk') is not None:
        entry = object_fields(data['usb_disk'], 'usb_disk', ('path',), ('mode', 'format'))
        usb_disk = UsbDisk(saved_path(entry['path'], 'usb_disk.path'),
                           choice(entry.get('mode', 'read-only'), 'usb_disk.mode',
                                  ('read-only', 'persistent', 'ephemeral')),
                           choice(entry.get('format', 'auto'), 'usb_disk.format', ('auto', 'raw', 'qcow2', 'vhdx')))
    if options.no_usb_disk:
        usb_disk = None
    elif options.usb_disk is not None:
        # Replacing an image never inherits permission to persist writes from
        # the saved attachment. The override must opt into writing explicitly.
        usb_disk = UsbDisk(path_at(options.usb_disk, Path.cwd(), '--usb-disk'), 'read-only')
    if options.usb_disk_mode is not None:
        if usb_disk is None:
            raise ConfigError('--usb-disk-mode requires a USB disk attachment')
        usb_disk = UsbDisk(usb_disk.path, options.usb_disk_mode, usb_disk.format)
    if options.usb_disk_format is not None:
        if usb_disk is None:
            raise ConfigError('--usb-disk-format requires a USB disk attachment')
        usb_disk = UsbDisk(usb_disk.path, usb_disk.mode, options.usb_disk_format)
    display = object_fields(data['display'], 'display', ('backend', 'adapter', 'pointer'), ('scaling',))
    display_mode = choice(options.display or display['backend'], 'display.backend', ('cocoa', 'headless', 'none'))
    scaling = choice(options.display_scaling or display.get('scaling', 'none'),
                     'display.scaling', ('none', 'fit', 'sharp', 'integer'))
    if display_mode != 'cocoa' and (scaling != 'none' or options.display_scaling is not None):
        raise ConfigError('display.scaling/--display-scaling requires the cocoa display')
    network = object_fields(data['network'], 'network', ('mode',), ('forwards', 'local', 'remote', 'mac', 'settings', 'device'))
    network_device = choice(network.get('device', 'virtio-net'), 'network.device', ('virtio-net', 'usb-net'))
    if network_device == 'usb-net' and machine != 'virt-aarch64-v2':
        raise ConfigError('network.device=usb-net requires virt-aarch64-v2')
    net = choice(options.net or network['mode'], 'network.mode', ('none', 'user', 'dgram'))
    datagram = datagram_link(network, net, base)
    network_settings = user_settings(network, net, options.net)
    network_mac = text(network['mac'], 'network.mac') if network.get('mac') is not None and net != 'none' else None
    rules = network.get('forwards', [])
    if not isinstance(rules, list):
        raise ConfigError('network.forwards must be an array')
    forwards = tuple(text(rule, 'network.forwards entry') for rule in rules)
    if forwards and net != 'user':
        if options.net is not None:
            forwards = ()  # an explicit override replaces the saved network and its forwards
        else:
            raise ConfigError('network.forwards requires network.mode=user')
    media = object_fields(data.get('media', {}), 'media', (), ('cdrom', 'installer', 'cdrom_drive'))
    saved_cdrom = saved_path(media['cdrom'], 'media.cdrom') if media.get('cdrom') is not None else None
    saved_installer = saved_path(media['installer'], 'media.installer') if media.get('installer') is not None else None
    cdrom = None
    cdrom_drive = boolean(media.get('cdrom_drive', False), 'media.cdrom_drive')
    if options.action == 'install':
        selected = options.iso
        if selected is not None:
            cdrom = path_at(selected, Path.cwd(), '--iso')
        elif saved_installer is not None:
            cdrom = saved_installer
        else:
            raise ConfigError('install requires --iso or media.installer in the profile')
    elif options.cdrom is not None:
        cdrom = path_at(options.cdrom, Path.cwd(), '--cdrom')
    elif options.cdrom_empty:
        cdrom_drive = True
    elif options.no_cdrom:
        cdrom_drive = False
    else:
        cdrom = saved_cdrom
    cdrom_drive = cdrom_drive or cdrom is not None
    tpm = None
    if data['tpm'] is not None:
        entry = object_fields(data['tpm'], 'tpm', ('backend', 'binary', 'state'))
        choice(entry['backend'], 'tpm.backend', ('swtpm',))
        tpm = Tpm(saved_path(entry['binary'], 'tpm.binary'), saved_path(entry['state'], 'tpm.state'))
        # swtpm's comma-separated option grammar has no path quoting here.
        # The Yugo Unix-socket adapter shares Darwin's 103-byte path limit.
        if ',' in str(tpm.state) or max(len(os.fsencode(tpm.data)), len(os.fsencode(tpm.control))) > 103:
            raise ConfigError('TPM state path must have no commas and socket paths must fit 103 bytes')
    usb = boolean(data['usb'], 'usb')
    clipboard = getattr(options, 'clipboard', None)
    if clipboard is None:
        clipboard = boolean(data.get('clipboard', False), 'clipboard')
    if clipboard and machine != 'virt-aarch64-v2':
        raise ConfigError('clipboard requires virt-aarch64-v2')
    guest_agent = getattr(options, 'guest_agent', None)
    if guest_agent is None:
        guest_agent = boolean(data.get('guest_agent', False), 'guest_agent')
    guest_exec = getattr(options, 'guest_exec', None)
    if guest_exec is None:
        guest_exec = boolean(data.get('guest_exec', False), 'guest_exec')
    if guest_exec and not guest_agent:
        raise ConfigError('guest_exec requires guest_agent')
    if guest_agent and machine != 'virt-aarch64-v2':
        raise ConfigError('guest agent requires virt-aarch64-v2')
    balloon = getattr(options, 'balloon', None)
    if balloon is None:
        balloon = boolean(data.get('balloon', False), 'balloon')
    if balloon and machine != 'virt-aarch64-v2':
        raise ConfigError('balloon requires virt-aarch64-v2')
    audio = choice(getattr(options, 'audio', None) or data.get('audio', 'none'), 'audio', ('none', 'host'))
    audio_compat = choice(getattr(options, 'audio_compat', None) or data.get('audio_compat', 'standard'),
                          'audio_compat', ('standard', 'windows'))
    if audio == 'host' and machine != 'virt-aarch64-v2':
        raise ConfigError('USB audio requires virt-aarch64-v2')
    if machine == 'virt-aarch64-v1' and (usb or cdrom_drive or usb_disk or tpm or (disk and disk.interface == 'nvme')):
        raise ConfigError('USB storage/input, TPM and NVMe require virt-aarch64-v2')
    runtime = object_fields(data['runtime'], 'runtime', ('directory',), ('lock', 'screenshot'))
    directory = saved_path(runtime['directory'], 'runtime.directory')
    lock = saved_path(runtime['lock'], 'runtime.lock') if 'lock' in runtime else directory / 'launch.lock'
    screenshot = boolean(runtime.get('screenshot', False), 'runtime.screenshot')
    if screenshot and display_mode == 'none':
        raise ConfigError('runtime.screenshot requires a display')
    monitor = path_at(data['monitor'], base, 'monitor') if data.get('monitor') is not None else None
    if getattr(options, 'monitor_dir', None) is not None:
        monitor = path_at(options.monitor_dir, Path.cwd(), '--monitor-dir')
    if monitor is not None:
        if len(os.fsencode(monitor / 'control.sock')) > 103:
            raise ConfigError('monitor directory plus /control.sock must fit 103 bytes')
        if not monitor.parent.is_dir():
            raise ConfigError('monitor parent directory must exist')
    raw_shares = data.get('shares', [])
    if not isinstance(raw_shares, list) or len(raw_shares) > 4:
        raise ConfigError('shares must be an array of at most four exports')
    shares = []
    for index, item in enumerate(raw_shares):
        item = object_fields(item, f'shares[{index}]', ('tag', 'path'), ('mode',))
        tag = text(item['tag'], f'shares[{index}].tag')
        if not 1 <= len(tag.encode('utf-8')) <= 36 or '\0' in tag or '=' in tag:
            raise ConfigError('share tag must be 1..36 UTF-8 bytes without NUL or =')
        if any(share.tag == tag for share in shares):
            raise ConfigError('shared-folder tags must be unique')
        shares.append(Share(tag, saved_path(item['path'], f'shares[{index}].path'),
                            choice(item.get('mode', 'read-only'), 'share.mode', ('read-only', 'persistent'))))
    if shares and machine != 'virt-aarch64-v2':
        raise ConfigError('shared folders require virt-aarch64-v2')
    if shares and getattr(options, 'state', None):
        raise ConfigError('resume with shared folders is not supported')
    identities = []
    for name in ('share_uid', 'share_gid'):
        value = data.get(name, 1000)
        if type(value) is not int or not 0 <= value < 0xffffffff:
            raise ConfigError(f'{name} must be an integer in 0..4294967294')
        identities.append(value)
    profile = Profile(
        source, text(data['name'], 'name'), override_path('binary', data['binary'], 'binary'),
        machine, cpus, ram, choice(cpu['pmu'], 'cpu.pmu', ('none', 'cycles')),
        override_path('firmware', firmware['code'], 'firmware.code'),
        saved_path(firmware['variables'], 'firmware.variables'), disk, display_mode,
        choice(display['adapter'], 'display.adapter', ('virtio', 'ramfb')),
        choice(options.pointer or display['pointer'], 'display.pointer', ('absolute', 'relative')),
        scaling,
        usb, net, forwards, choice(data.get('entropy', 'none'), 'entropy', ('none', 'host')),
        cdrom, tpm, directory, lock, screenshot, balloon, audio, audio_compat, usb_disk, monitor, cdrom_drive, guest_agent,
        shares=tuple(shares), share_uid=identities[0], share_gid=identities[1], clipboard=clipboard,
        guest_exec=guest_exec, datagram=datagram, mac=network_mac, user_settings=network_settings, network_device=network_device,
    )
    if getattr(options, 'state', None):
        if network_device == 'usb-net' and net != 'none':
            raise ConfigError('resume with USB Ethernet is not supported')
        from dataclasses import replace
        prefix = Path(options.state).expanduser().absolute()
        for suffix in ('.save', '.ram'):
            if not Path(str(prefix) + suffix).is_file():
                raise ConfigError(f'missing suspend file: {prefix}{suffix}')
        profile = replace(profile, resume=prefix)
    profile.check_files()
    return profile


APPLE_VIRT_MACHINE = 'apple-virt'
# skopjemu-apple-virt's parse-time bounds; VZ's host maxima are checked at launch.
APPLE_VIRT_MAXIMUM_CPUS = 64
APPLE_VIRT_MAXIMUM_MEMORY_MIB = 1024 * 1024


@dataclass(frozen=True)
class AppleVirtDisk:
    path: Path
    mode: str
    format: str = 'auto'
    transport: str = 'auto'


@dataclass(frozen=True)
class AppleVirtProfile:
    source: Path
    name: str
    binary: Path
    boot: str                      # 'efi', 'linux' or 'macos'
    efi_variables: Path | None
    kernel: Path | None
    initrd: Path | None
    append: str | None
    macos_bundle: Path | None
    machine_id: Path | None
    cpus: int | None
    ram_mib: int | None
    disk: AppleVirtDisk | None
    cdrom: Path | None
    display: str
    display_scaling: str
    resolution: str | None
    network: str
    forwards: tuple[str, ...]
    mac: str | None
    entropy: str
    shares: tuple[Share, ...]
    clipboard: bool
    guest_agent: bool
    guest_exec: bool
    runtime: Path
    lock: Path
    monitor: Path | None = None
    resume: Path | None = None
    datagram: tuple[Path, Path] | None = None  # (local, remote) when network is dgram
    user_settings: str = ''        # ',KEY=VALUE' --net user settings
    tpm: None = None               # no TPM: vm_process starts no swtpm
    screenshot: bool = False       # VZ exposes no frame buffer to capture
    cdrom_drive: bool = False

    def command(self, run_directory=None):
        command = [str(self.binary)]
        if self.boot == 'efi':
            command += ['--efi-vars', str(self.efi_variables)]
        elif self.boot == 'linux':
            command += ['--kernel', str(self.kernel)]
            if self.initrd:
                command += ['--initrd', str(self.initrd)]
            if self.append is not None:
                command += ['--append', self.append]
        else:
            command += ['--macos-bundle', str(self.macos_bundle)]
        if self.machine_id:
            command += ['--machine-id', str(self.machine_id)]
        if self.cpus is not None:
            command += ['--cpus', str(self.cpus)]
        if self.ram_mib is not None:
            command += ['--ram-mib', str(self.ram_mib)]
        if self.disk:
            command += ['--disk', str(self.disk.path)]
            if self.disk.format != 'auto':
                command += ['--disk-format', self.disk.format]
            if self.disk.transport != 'auto':
                command += ['--disk-transport', self.disk.transport]
            if self.disk.mode == 'persistent':
                command.append('--disk-writable')
            elif self.disk.mode == 'ephemeral':
                command.append('--disk-ephemeral')
        if self.cdrom:
            command += ['--cdrom', str(self.cdrom)]
        elif self.cdrom_drive:
            command.append('--cdrom-empty')
        if self.network == 'dgram':
            # This launcher takes the address from --mac, not a mac= property.
            command += ['--net', datagram_value(*self.datagram)]
            if self.mac:
                command += ['--mac', self.mac]
        elif self.network != 'none':
            command += ['--net', self.network + (self.user_settings if self.network == 'user' else '')]
            for rule in self.forwards:
                command += ['--hostfwd', rule]
            if self.mac:
                command += ['--mac', self.mac]
        for share in self.shares:
            command += ['--share-rw' if share.mode == 'persistent' else '--share', f'{share.tag}={share.path}']
        if self.entropy == 'host':
            command += ['--rng', 'host']
        if self.clipboard:
            command.append('--clipboard')
        if self.guest_agent:
            command.append('--guest-agent')
        if self.guest_exec:
            command.append('--guest-exec')
        if self.display == 'cocoa':
            command += ['--display', 'cocoa', '--display-scaling', self.display_scaling]
            if self.resolution:
                command += ['--display-resolution', self.resolution]
        if self.resume:
            command += ['--resume', str(self.resume)]
        if self.monitor:
            command += ['--monitor-dir', str(self.monitor)]
        return command

    def guarded_images(self):
        # VZ takes its own image locks after launch; guard writable disks and EFI variables until then.
        images = []
        if self.efi_variables:
            images.append((self.efi_variables, True))
        if self.disk:
            images.append((self.disk.path, self.disk.mode == 'persistent'))
        return images

    def check_files(self):
        for share in self.shares:
            if not share.path.is_dir():
                raise ConfigError(f'shared folder must be a directory: {share.path}')
        files = [(self.binary, True, False)]
        for path, writable in ((self.efi_variables, True), (self.kernel, False), (self.initrd, False),
                               (self.machine_id, False), (self.cdrom, False)):
            if path:
                files.append((path, False, writable))
        if self.disk:
            files.append((self.disk.path, False, self.disk.mode == 'persistent'))
        if self.macos_bundle and not self.macos_bundle.is_dir():
            raise ConfigError(f'macOS bundle must be a directory: {self.macos_bundle}')
        identities = {}
        for path, executable, writable in files:
            info = path.stat()
            if not stat.S_ISREG(info.st_mode):
                raise ConfigError(f'expected a regular file: {path}')
            access = os.R_OK | (os.X_OK if executable else 0) | (os.W_OK if writable else 0)
            if not os.access(path, access):
                raise ConfigError(f'file lacks required read/write/execute access: {path}')
            identity = (info.st_dev, info.st_ino)
            if identity in identities:
                raise ConfigError(f'profile inputs alias the same file: {identities[identity]} and {path}')
            identities[identity] = path


def load_apple_virt_profile(source, raw, options):
    data = object_fields(raw, 'profile', ('version', 'name', 'binary', 'machine', 'boot', 'runtime'),
                         ('cpu', 'memory_mib', 'machine_id', 'disk', 'media', 'display', 'network', 'entropy',
                          'shares', 'clipboard', 'guest_agent', 'guest_exec', 'monitor'))
    if type(data['version']) is not int or data['version'] != 1:
        raise ConfigError('unsupported profile version; expected 1')
    base = source.parent

    def saved_path(value, label):
        return path_at(value, base, label)

    if getattr(options, 'firmware', None) is not None:
        raise ConfigError('--firmware does not apply: Apple provides the EFI firmware for apple-virt profiles')
    for option, label in (('usb_disk', '--usb-disk'), ('usb_disk_mode', '--usb-disk-mode'),
                          ('usb_disk_format', '--usb-disk-format'), ('audio', '--audio'),
                          ('audio_compat', '--audio-compat'), ('pointer', '--pointer'), ('balloon', '--balloon')):
        if getattr(options, option, None) not in (None, False):
            raise ConfigError(f'{label} is not available for apple-virt profiles')
    if getattr(options, 'no_usb_disk', False):
        raise ConfigError('USB disks are not available for apple-virt profiles')
    boot = object_fields(data['boot'], 'boot', (), ('efi_variables', 'kernel', 'initrd', 'append', 'macos_bundle'))
    kinds = [kind for kind, key in (('efi', 'efi_variables'), ('linux', 'kernel'), ('macos', 'macos_bundle')) if key in boot]
    if len(kinds) != 1:
        raise ConfigError('boot must name exactly one of efi_variables, kernel or macos_bundle')
    kind = kinds[0]
    if kind != 'linux' and ('initrd' in boot or 'append' in boot):
        raise ConfigError('boot.initrd and boot.append require boot.kernel')
    efi_variables = saved_path(boot['efi_variables'], 'boot.efi_variables') if kind == 'efi' else None
    kernel = saved_path(boot['kernel'], 'boot.kernel') if kind == 'linux' else None
    initrd = saved_path(boot['initrd'], 'boot.initrd') if 'initrd' in boot else None
    append = text(boot['append'], 'boot.append') if 'append' in boot else None
    macos_bundle = saved_path(boot['macos_bundle'], 'boot.macos_bundle') if kind == 'macos' else None
    machine_id = saved_path(data['machine_id'], 'machine_id') if data.get('machine_id') is not None else None
    if machine_id and kind == 'macos':
        raise ConfigError('machine_id is for Linux and EFI guests; a macOS bundle holds its own identity')
    cpu = object_fields(data.get('cpu', {}), 'cpu', (), ('count',))
    cpus = options.cpus if options.cpus is not None else cpu.get('count')
    if cpus is not None:
        cpus = integer(cpus, 'cpu.count', 1, APPLE_VIRT_MAXIMUM_CPUS)
    ram = options.ram_mib if options.ram_mib is not None else data.get('memory_mib')
    if ram is not None:
        ram = integer(ram, 'memory_mib', 1, APPLE_VIRT_MAXIMUM_MEMORY_MIB)
    disk = None
    if data.get('disk') is not None:
        entry = object_fields(data['disk'], 'disk', ('path', 'mode'), ('format', 'transport'))
        disk = AppleVirtDisk(saved_path(entry['path'], 'disk.path'),
                             choice(entry['mode'], 'disk.mode', ('read-only', 'persistent', 'ephemeral')),
                             choice(entry.get('format', 'auto'), 'disk.format', ('auto', 'raw', 'qcow2', 'vhdx')),
                             choice(entry.get('transport', 'auto'), 'disk.transport', ('auto', 'nbd', 'image')))
    media = object_fields(data.get('media', {}), 'media', (), ('cdrom', 'installer', 'cdrom_drive'))
    cdrom_drive = boolean(media.get('cdrom_drive', False), 'media.cdrom_drive')
    cdrom = None
    if options.action == 'install':
        if options.iso is not None:
            cdrom = path_at(options.iso, Path.cwd(), '--iso')
        elif media.get('installer') is not None:
            cdrom = saved_path(media['installer'], 'media.installer')
        else:
            raise ConfigError('install requires --iso or media.installer in the profile')
    elif options.cdrom is not None:
        cdrom = path_at(options.cdrom, Path.cwd(), '--cdrom')
    elif getattr(options, 'cdrom_empty', False):
        cdrom_drive = True
    elif options.no_cdrom:
        cdrom_drive = False
    elif media.get('cdrom') is not None:
        cdrom = saved_path(media['cdrom'], 'media.cdrom')
    display = object_fields(data.get('display', {'backend': 'none'}), 'display', ('backend',), ('scaling', 'resolution'))
    display_mode = choice(options.display or display['backend'], 'display.backend', ('none', 'cocoa'))
    scaling = choice(options.display_scaling or display.get('scaling', 'none'), 'display.scaling', ('none', 'fit'))
    if display_mode != 'cocoa' and (scaling != 'none' or options.display_scaling is not None):
        raise ConfigError('display.scaling/--display-scaling requires the cocoa display')
    resolution = display.get('resolution')
    if resolution is not None:
        text(resolution, 'display.resolution')
        if display_mode != 'cocoa':
            raise ConfigError('display.resolution requires the cocoa display')
    network = object_fields(data.get('network', {'mode': 'none'}), 'network', ('mode',),
                            ('forwards', 'mac', 'local', 'remote', 'settings'))
    net = choice(options.net or network['mode'], 'network.mode', ('none', 'user', 'nat', 'dgram'))
    datagram = datagram_link(network, net, base)
    network_settings = user_settings(network, net, options.net)
    rules = network.get('forwards', [])
    if not isinstance(rules, list):
        raise ConfigError('network.forwards must be an array')
    forwards = tuple(text(rule, 'network.forwards entry') for rule in rules)
    if forwards and net != 'user':
        if options.net is not None:
            forwards = ()  # an explicit override drops the saved forwards
        else:
            raise ConfigError('network.forwards requires network.mode=user')
    mac = text(network['mac'], 'network.mac') if network.get('mac') is not None else None
    if mac and net == 'none':
        mac = None
    raw_shares = data.get('shares', [])
    if not isinstance(raw_shares, list) or len(raw_shares) > 4:
        raise ConfigError('shares must be an array of at most four exports')
    shares = []
    for index, item in enumerate(raw_shares):
        item = object_fields(item, f'shares[{index}]', ('tag', 'path'), ('mode',))
        tag = text(item['tag'], f'shares[{index}].tag')
        if not 1 <= len(tag.encode('utf-8')) <= 36 or '\0' in tag or '=' in tag:
            raise ConfigError('share tag must be 1..36 UTF-8 bytes without NUL or =')
        if any(share.tag == tag for share in shares):
            raise ConfigError('shared-folder tags must be unique')
        shares.append(Share(tag, saved_path(item['path'], f'shares[{index}].path'),
                            choice(item.get('mode', 'read-only'), 'share.mode', ('read-only', 'persistent'))))

    def flag(name):
        value = getattr(options, name, None)
        return boolean(data.get(name, False), name) if value is None else value

    clipboard, guest_agent, guest_exec = flag('clipboard'), flag('guest_agent'), flag('guest_exec')
    if guest_exec and not guest_agent:
        raise ConfigError('guest_exec requires guest_agent')
    runtime = object_fields(data['runtime'], 'runtime', ('directory',), ('lock',))
    directory = saved_path(runtime['directory'], 'runtime.directory')
    lock = saved_path(runtime['lock'], 'runtime.lock') if 'lock' in runtime else directory / 'launch.lock'
    monitor = path_at(data['monitor'], base, 'monitor') if data.get('monitor') is not None else None
    if getattr(options, 'monitor_dir', None) is not None:
        monitor = path_at(options.monitor_dir, Path.cwd(), '--monitor-dir')
    if monitor is not None:
        if len(os.fsencode(monitor / 'control.sock')) > 103:
            raise ConfigError('monitor directory plus /control.sock must fit 103 bytes')
        if not monitor.parent.is_dir():
            raise ConfigError('monitor parent directory must exist')
    resume = None
    if getattr(options, 'state', None):
        resume = Path(options.state).expanduser().absolute()
        for suffix in ('.save', '.vzstate'):
            if not Path(str(resume) + suffix).is_file():
                raise ConfigError(f'missing suspend file: {resume}{suffix}')
    binary = path_at(options.binary, Path.cwd(), '--binary') if getattr(options, 'binary', None) else saved_path(data['binary'], 'binary')
    profile = AppleVirtProfile(
        source, text(data['name'], 'name'), binary, kind, efi_variables, kernel, initrd, append, macos_bundle,
        machine_id, cpus, ram, disk, cdrom, display_mode, scaling, resolution, net, forwards, mac,
        choice(data.get('entropy', 'none'), 'entropy', ('none', 'host')), tuple(shares), clipboard, guest_agent,
        guest_exec, directory, lock, monitor, resume, datagram, network_settings, cdrom_drive=cdrom_drive)
    profile.check_files()
    return profile
