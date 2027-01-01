#!/usr/bin/env python3
# -*- coding: utf-8 -*-
#
# SPDX-FileCopyrightText: 2026 Kel Modderman <kelvmod@gmail.com>
# SPDX-License-Identifier: GPL-3.0-or-later
#
"""Bootstrap a minimal aptosid, or one of the desktops, into the target.

The alternative to unpacking the live media's readonly filesystem: debootstrap
a bare system into the target, hand it the live session's own apt
configuration, and install nothing beyond essential utilities, a kernel, a
boot loader, and the packages of the desktop if one was chosen.

It runs twice: before partitioning it only asks apt whether all of that can be
installed today, so that a broken mirror, network or package costs no disk.
What a desktop takes is asked of pyfll at that time, not baked into the medium.

Everything that shapes the result is read from the running live system - apt
sources and their keyrings, the kernel metapackage, the boot loader, the
firmware this machine's hardware asks for - so the installed system matches the
medium it was installed from, and no build time state has to be baked into this
module.

Mirrors what pyfll does when it builds the live media itself (pyfll/apt.py).
"""

import glob
import os
import re
import shutil
import subprocess
import tempfile

import libcalamares

import gettext
_ = gettext.translation("calamares-python",
                        localedir=libcalamares.utils.gettext_path(),
                        languages=libcalamares.utils.gettext_languages(),
                        fallback=True).gettext

# apt in a chroot: no recommends (this is a minimal system), no translations,
# and none of the interactive progress decoration.
APT_OPTIONS = [
    "-o", "APT::Install-Recommends=0",
    "-o", "Acquire::Languages=none",
    "-o", "Dpkg::Use-Pty=0",
    "-o", "Dpkg::Progress-Fancy=0",
    "-o", "APT::Color=0",
]

# Firmware detection. The kernel keeps no record of what it loaded - the
# "direct-loading" line is a dev_dbg and CONFIG_FW_LOADER_DEBUG is not set on
# these kernels - so the question is answered from the other end: the modules
# that are loaded, and the firmware they declare.
PROC_MODULES = "/proc/modules"
PROC_CPUINFO = "/proc/cpuinfo"
# the same tree twice on a merged-usr system; the first hit wins
FIRMWARE_DIRS = ("/usr/lib/firmware", "/lib/firmware")
# Debian compresses firmware, so a request for iwlwifi-x.ucode is served by
# iwlwifi-x.ucode.xz
FIRMWARE_SUFFIXES = ("", ".xz", ".zst")
# modinfo lives in /usr/sbin, which is not always on PATH
MODINFO = ("/usr/sbin/modinfo", "/sbin/modinfo", "modinfo")
# CPU microcode is declared by no module, and a loaded module may well declare
# another vendor's blobs (an Intel machine can end up asking for amd_sev
# firmware), so microcode is decided by the CPU vendor alone and excluded from
# whatever the module scan turns up.
MICROCODE = {"GenuineIntel": "intel-microcode", "AuthenticAMD": "amd64-microcode"}

# Where the bootloader module's own configuration is found, in search order:
# /etc takes precedence over the shipped defaults, as it does in calamares.
BOOTLOADER_CONF = (
    "/etc/calamares/modules/bootloader.conf",
    "/usr/share/calamares/modules/bootloader.conf",
)

# The smallest base each tool can lay down. These are not equivalent:
# cdebootstrap's "minimal" is Essential plus apt, while minbase is Essential
# plus Priority: required. The configured package list is padded for the
# smaller of the two, which is what makes the tools converge - measured against
# the sid indices, the only required-priority package a minbase has and this
# list does not pull in is an awk, so gawk is named there. (The archive also
# marks bsdutils required, but util-linux ships logger(1) these days and the
# live system does not install it either.)
#
# The consequence, and the reason the list is as long as it is: nothing arrives
# by priority. Anything an installed system needs - login(1), an init, zoneinfo,
# an editor - is named in the configuration or it is simply absent.
BASE_ARGS = {
    "debootstrap": ["--variant=minbase"],
    "cdebootstrap": ["--flavour=minimal"],
    "mmdebstrap": ["--variant=minbase"],
}

# grub's EFI package per architecture; the BIOS case is always grub-pc.
GRUB_EFI = {
    "amd64": "grub-efi-amd64",
    "i386": "grub-efi-ia32",
    "arm64": "grub-efi-arm64",
}

# apt on the live system
LIVE_APT = ["env", "LC_ALL=C.UTF-8", "apt-get", "-q"] + APT_OPTIONS

# asks a fresh pyfll what a desktop takes, and where the answer goes
PYFLL = "/usr/share/calamares/helpers/aptosid-pyfll"
PROFILE_CONF = "/run/aptosid-bootstrap-profile.conf"

status = ""


def pretty_name():
    return _("Bootstrap a minimal system")


def pretty_status_message():
    return status or pretty_name()


def report(message, fraction):
    """Push a status message and progress fraction to the UI."""
    global status
    status = message
    libcalamares.utils.debug(message)
    libcalamares.job.setprogress(fraction)


class OutputProgress:
    """Show a command's output as the step's status message, creeping the
    progress bar from *start* towards *end* as lines arrive. Once apt has
    said how many packages it installs, it prints five lines about each."""

    def __init__(self, start, end, step=0.002):
        self.value = start
        self.end = end
        self.step = step
        self.last = ""

    def __call__(self, line):
        # Calamares may hand over one line in two pieces
        found = re.search(r"\d+ upgraded, (\d+) newly installed", self.last + line)
        self.last = line
        line = line.strip().removeprefix("I: ")
        if not line:
            return
        global status
        # the page takes HTML, and a long line would widen it
        status = "".join(c for c in line if c.isprintable() and c not in "<>&")[:100]
        if found and not self.step:
            self.step = (self.end - self.value) / (5 * int(found[1]) + 1)
        self.value = min(self.end, self.value + self.step)
        libcalamares.job.setprogress(self.value)


def host_output(args, check=True):
    """Run a command on the live system, returning its output lines.

    Calamares hands the output over as it arrives, so not always in whole lines.
    With *check* false a non-zero exit is not an error and the output produced
    before it is still returned: calamares leaves the exception's own output
    empty whenever it collects output line by line, so there is no other way
    to have both."""
    lines = []
    try:
        libcalamares.utils.host_env_process_output(args, lines)
    except subprocess.CalledProcessError:
        if check:
            raise
    return "".join(lines).splitlines()


def dpkg_installed(status):
    """True when a dpkg ${Status} field says the package is installed.

    Only the last two words are ours to judge: the selection in front of them
    is not always "install". The live medium holds its kernel packages (pyfll
    freezes them, calamares releases the hold on the installed system), and a
    held package reads "hold ok installed"."""
    fields = status.split()
    return len(fields) == 3 and fields[1:] == ["ok", "installed"]


def host_installed(package):
    """True when *package* is installed on the live system."""
    try:
        lines = host_output(["dpkg-query", "-W", "-f", "${Status}", package])
    except subprocess.CalledProcessError:
        return False
    return dpkg_installed(" ".join(lines))


def target_apt(command, packages=None, progress=None):
    """Run apt-get in the target. Non-interactive: the target's debconf has no
    terminal to ask questions on."""
    args = ["env", "DEBIAN_FRONTEND=noninteractive",
            "apt-get", "--yes", "-q"] + APT_OPTIONS + [command]
    if packages:
        args += packages
    libcalamares.utils.target_env_process_output(args, progress)


def deb822_stanzas(path):
    """Parse a deb822 apt sources file into a list of field mappings.

    Continuation lines are skipped: the only multi-line field pyfll writes is
    an embedded Signed-by key, which travels with the file when it is copied
    and needs no further handling here."""
    stanzas = []
    fields = {}
    with open(path) as sources:
        for line in sources:
            if not line.strip():
                if fields:
                    stanzas.append(fields)
                    fields = {}
                continue
            if line.startswith(("#", " ", "\t")):
                continue
            key, _colon, value = line.partition(":")
            fields[key.strip().lower()] = value.strip()
    if fields:
        stanzas.append(fields)
    return stanzas


def live_apt_sources():
    """Every deb822 stanza configured on the live system."""
    stanzas = []
    sources_dir = "/etc/apt/sources.list.d"
    for name in sorted(os.listdir(sources_dir)):
        if name.endswith(".sources"):
            stanzas += deb822_stanzas(os.path.join(sources_dir, name))
    return stanzas


def apt_keyrings(stanzas):
    """Signed-by keyring files referenced by the live system's apt sources."""
    keyrings = []
    for fields in stanzas:
        for path in fields.get("signed-by", "").split():
            if os.path.isfile(path) and path not in keyrings:
                keyrings.append(path)
    return keyrings


def keyring_packages(keyrings):
    """The archive-keyring packages owning *keyrings*, so that the installed
    system keeps following archive key rotations by itself."""
    packages = []
    for keyring in keyrings:
        package = re.sub(r"\.(gpg|asc)$", "", os.path.basename(keyring))
        if package.endswith("-archive-keyring") and package not in packages:
            packages.append(package)
    return packages


def kernel_metapackage(arch):
    """The live system's linux-image metapackage, e.g.
    linux-image-aptosid-amd64: the installed linux-image package that depends
    on the running kernel's versioned image."""
    running = "linux-image-" + os.uname().release
    candidates = []
    for line in host_output(["dpkg-query", "-W", "-f",
                             "${Package}|${Status}|${Depends}\n", "linux-image-*"]):
        package, _bar, rest = line.partition("|")
        state, _bar, depends = rest.partition("|")
        if not dpkg_installed(state) or package == running:
            continue
        if running in depends:
            return package
        # versioned images are not metapackages
        if not re.match(r"linux-image-\d", package):
            candidates.append(package)

    if candidates:
        return sorted(candidates, key=len)[0]

    libcalamares.utils.warning(
        "no linux-image metapackage found on the live system; "
        "falling back to Debian's linux-image-{}".format(arch))
    return "linux-image-" + arch


def modinfo_command():
    """modinfo, wherever it lives on this medium."""
    for candidate in MODINFO:
        found = shutil.which(candidate)
        if found:
            return found
    return None


def declared_firmware(modinfo):
    """Firmware file names the currently loaded modules ask for."""
    with open(PROC_MODULES) as modules:
        loaded = sorted(line.split()[0] for line in modules if line.strip())

    names = set()
    for module in loaded:
        try:
            output = host_output([modinfo, "-F", "firmware", module])
        except subprocess.CalledProcessError:
            # a module modinfo cannot read tells us nothing about firmware
            continue
        # an empty name would match the firmware directory itself, and every
        # package with a file in it
        names.update(name for name in output if name)
    return names


def firmware_paths(names):
    """Of the declared firmware, the files this medium actually ships.

    A name the medium has no file for is a package we cannot want. Some modules
    declare wildcards (intel/ish/ish_*.bin), hence the globbing."""
    paths = []
    for name in sorted(names):
        for directory in FIRMWARE_DIRS:
            found = []
            for suffix in FIRMWARE_SUFFIXES:
                candidate = os.path.join(directory, name + suffix)
                if "*" in candidate:
                    found += sorted(glob.glob(candidate))
                elif os.path.exists(candidate):
                    found.append(candidate)
            if found:
                paths += found
                break
    return paths


def dpkg_owners(paths):
    """The packages owning *paths*, from a single dpkg -S call.

    dpkg exits non-zero when any one path is unowned - regulatory.db is an
    alternatives symlink belonging to nobody, and firmware can also arrive in
    /lib/firmware/updates - but it still reports the rest, so the exit code is
    ignored and whatever it did report is parsed."""
    if not paths:
        return []

    packages = []
    for line in host_output(["dpkg", "-S"] + paths, check=False):
        owners, colon, path = line.partition(": ")
        if not colon or not path.startswith("/"):
            continue
        for owner in owners.split(", "):
            package = owner.split(":")[0]  # drop any :arch qualifier
            if package and package not in packages:
                packages.append(package)
    return packages


def microcode_packages():
    """The microcode package for this machine's CPU, if the medium has it."""
    try:
        with open(PROC_CPUINFO) as cpuinfo:
            text = cpuinfo.read()
    except OSError:
        return []
    for vendor, package in MICROCODE.items():
        if vendor in text and host_installed(package):
            return [package]
    return []


def firmware_packages():
    """The firmware packages this machine needs, rather than all of them.

    The live medium carries firmware for everything; an installed minimal system
    only needs what its own hardware asks for. Loaded modules name the firmware
    they may request, the medium either ships that file or does not, and dpkg
    says which package owns it - and package granularity is all that matters,
    since any iwlwifi blob means firmware-iwlwifi either way.

    It over-installs where one module covers several vendors: btusb declares
    Bluetooth firmware for Intel, Realtek, MediaTek and Broadcom, so a machine
    with any Bluetooth asks for all of those packages. Narrowing that would mean
    teaching this module which blob belongs to which USB device, which belongs
    in the drivers, not here."""
    modinfo = modinfo_command()
    if not modinfo:
        libcalamares.utils.warning(
            "no modinfo on this medium; not detecting firmware")
        return []

    names = declared_firmware(modinfo)
    paths = firmware_paths(names)
    packages = [p for p in dpkg_owners(paths) if p not in MICROCODE.values()]
    packages += microcode_packages()

    libcalamares.utils.debug(
        "firmware: {!s} names declared, {!s} files present, packages: {!s}".format(
            len(names), len(paths), " ".join(packages) or "none"))
    return packages


def efi_boot_loader():
    """The loader the bootloader module is configured to install. pyfll bakes
    the live medium's own loader into that module's configuration at build
    time, so this is the authoritative answer - and the target needs packages
    for exactly the loader that module will go on to install."""
    for path in BOOTLOADER_CONF:
        if os.path.isfile(path):
            # load_yaml warns and returns an empty mapping on a broken file
            loader = libcalamares.utils.load_yaml(path).get("efiBootLoader")
            if loader:
                return loader
    return "grub"


def bootloader_packages(arch, efi):
    """Boot loader packages for the target, mimicking the live media's loader.

    The live medium only needs the EFI binaries (grub-efi-*-bin); the target
    gets the full package instead, so its maintainer script refreshes the
    loader on future upgrades. BIOS boot is grub-pc whatever the medium used,
    since neither systemd-boot nor rEFInd can boot it."""
    if not efi:
        return ["grub-pc"]
    loader = efi_boot_loader()
    if loader == "systemd-boot":
        return ["systemd-boot", "systemd-boot-efi"]
    if loader == "refind":
        return ["refind"]
    return [GRUB_EFI.get(arch, GRUB_EFI["amd64"])]


def bootstrapper(conf):
    """The bootstrap tool to use: the first of the preferred tools installed on
    the live system, unless the configuration names one explicitly."""
    named = conf.get("bootstrapper", "")
    if named in BASE_ARGS:
        return named
    if named:
        libcalamares.utils.warning(
            "unknown bootstrapper {!s} configured; ignoring it".format(named))
    for tool in ("mmdebstrap", "cdebootstrap", "debootstrap"):
        if shutil.which(tool):
            return tool
    libcalamares.utils.warning("no bootstrap tool installed on the live system")
    return "debootstrap"


def bootstrap_command(tool, conf, arch, suite, mirror, root):
    """The bootstrapper command line, following pyfll's debbootstrap()."""
    include = ",".join(conf.get("bootstrapInclude", []))

    if tool == "mmdebstrap":
        # mmdebstrap makes every mount private, which would keep the target
        # mounted in the live system's services after the install
        command = ["unshare", "--mount", "mmdebstrap",
                   "--architectures=" + arch,
                   "--mode=root",
                   "--format=directory"]
    elif tool == "cdebootstrap":
        command = ["cdebootstrap", "--arch=" + arch]
    else:
        command = ["debootstrap", "--arch=" + arch, "--merged-usr"]

    command += BASE_ARGS[tool]
    if include:
        command.append("--include=" + include)
    command += [suite, root, mirror]
    return command


def bootstrap(tool, conf, arch, suite, mirror, root):
    """Lay down the base system. mmdebstrap wants an empty folder, but the
    target has /dev, /run and others mounted already, so it gets a folder of
    its own on the same disk."""
    base = os.path.join(root, "bootstrap") if tool == "mmdebstrap" else root
    run_on_host = libcalamares.utils.host_env_process_output
    run_on_host(bootstrap_command(tool, conf, arch, suite, mirror, base),
                OutputProgress(0.02, 0.2))
    if base != root:
        mounted = [os.path.join(base, name)
                   for name in ("dev", "proc", "run", "sys")]
        if any(os.path.ismount(path) for path in mounted):
            raise OSError("mmdebstrap left something mounted in " + base)
        run_on_host(["rm", "-r", "--one-file-system"] + mounted)
        run_on_host(["cp", "-a", base + "/.", root])
        shutil.rmtree(base)


def prime_apt(root, stanzas):
    """Give the target the live system's apt configuration: its sources, its
    pinning and the keyrings those sources are signed by.

    The bootstrapper's own one-line sources.list is dropped - the live media
    uses deb822 sources exclusively, and keeping both would configure the
    Debian mirror twice."""
    for relpath in ("etc/apt/sources.list.d", "etc/apt/preferences.d"):
        source_dir = os.path.join("/", relpath)
        if not os.path.isdir(source_dir):
            continue
        target_dir = os.path.join(root, relpath)
        os.makedirs(target_dir, exist_ok=True)
        for name in sorted(os.listdir(source_dir)):
            source = os.path.join(source_dir, name)
            if os.path.isfile(source):
                shutil.copy2(source, os.path.join(target_dir, name))

    preferences = "etc/apt/preferences"
    if os.path.isfile(os.path.join("/", preferences)):
        shutil.copy2(os.path.join("/", preferences),
                     os.path.join(root, preferences))

    sources_list = os.path.join(root, "etc/apt/sources.list")
    if os.path.isfile(sources_list):
        os.unlink(sources_list)

    for keyring in apt_keyrings(stanzas):
        target_keyring = os.path.join(root, keyring.lstrip("/"))
        os.makedirs(os.path.dirname(target_keyring), exist_ok=True)
        shutil.copy2(keyring, target_keyring)


def write_resolv_conf(root):
    """Give the target a resolver while packages are installed into it: apt
    runs there under chroot, which shares the live session's network but not
    its /run, so systemd-resolved's stub symlink would dangle. Prefer the
    upstream servers resolved knows about, else whatever the live system uses
    (copied, not linked, so the target sees the contents).

    Only for the install itself; the networkcfg module replaces this later with
    the live system's own /etc/resolv.conf, symlink and all."""
    for source in ("/run/systemd/resolve/resolv.conf", "/etc/resolv.conf"):
        if os.path.isfile(source):
            shutil.copy(source, os.path.join(root, "etc/resolv.conf"))
            return
    libcalamares.utils.warning("no resolv.conf to copy into the target")


def drop_bootstrap_entry_token(root, esp):
    """Forget the entry token, and the boot entries filed under it, that
    systemd-boot's postinst made from the bootstrap's machine-id."""
    token_file = os.path.join(root, "etc/kernel/entry-token")
    try:
        with open(token_file) as handle:
            token = handle.read().strip()
    except FileNotFoundError:
        return
    os.remove(token_file)
    if not re.fullmatch(r"[0-9a-f]{32}", token):
        return

    esp_root = os.path.join(root, esp.lstrip("/"))
    shutil.rmtree(os.path.join(esp_root, token), ignore_errors=True)
    for entry in glob.glob(os.path.join(
            esp_root, "loader/entries", glob.escape(token) + "-*.conf")):
        os.remove(entry)
    libcalamares.utils.debug(
        "dropped the bootstrap's entry token {!s}".format(token))


def splash_theme(root):
    """Show the medium's boot splash, if the target has one at all."""
    conf = "etc/plymouth/plymouthd.conf"
    if all(os.path.exists(os.path.join(top, conf)) for top in ("/", root)):
        shutil.copy2(os.path.join("/", conf), os.path.join(root, conf))


def policy_rc_d(root, deny):
    """Deny (or allow again) service startup in the target while packages are
    installed there, as pyfll does for its build chroots: maintainer scripts
    must not start daemons in a chroot on the live system's behalf."""
    path = os.path.join(root, "usr/sbin/policy-rc.d")
    if not deny:
        if os.path.isfile(path):
            os.unlink(path)
        return
    with open(path, "w") as policy:
        policy.write("#!/bin/sh\n")
        policy.write('echo "$0 denied action: $1 $2" >&2\n')
        policy.write("exit 101\n")
    os.chmod(path, 0o755)


def target_packages(conf, arch, efi, partitions, install):
    """The full package list for the target: the configured essentials, tools
    for the filesystems it is being installed onto, the kernel and boot loader
    taken from the live system, and the chosen desktop."""
    packages = conf.get("packages", {})
    wanted = list(packages.get("essential", []))
    if efi:
        wanted += packages.get("efi", [])
    if conf.get("detectFirmware", True):
        wanted += firmware_packages()
    wanted += packages.get("firmware", [])
    wanted += packages.get("extra", [])

    # Filesystem tools, by the names the partition module puts in globalstorage
    # (KPMcore's, so fat32 rather than vfat). Without them the installed system
    # cannot fsck what it was installed onto, and an encrypted one cannot
    # unlock its root at all. A filesystem with no entry needs no tools.
    tools = packages.get("filesystems", {})
    luks = packages.get("luks", [])
    if partitions is None:
        # before the partition job any of them may be needed. Not the unlock
        # packages: a new soname in sid would refuse installs without them
        wanted += sum([*tools.values(), luks], [])
    for partition in partitions or []:
        wanted += tools.get((partition.get("fs") or "").lower(), [])
    if any(partition.get("luksMapperName") for partition in partitions or []):
        wanted += luks
    unlocks = packages.get("unlock", {})
    for partition in partitions or []:
        wanted += unlocks.get(partition.get("luksUnlock") or "", [])

    wanted.append(kernel_metapackage(arch))
    wanted += bootloader_packages(arch, efi)
    if install:
        live = packages.get("live", [])
        wanted += [p for p in install["packages"]["extra"] if p not in live]
        wanted += packages.get("desktop", [])

    # apt would not mind the duplicates a two-ext4 layout produces, but the
    # log reads better without them
    return list(dict.fromkeys(wanted))


def attempt(args):
    """Run a command on the live system. Returns None, or the last thing it
    said when it failed: from apt's first "E:" line on, if there is one."""
    lines = []
    try:
        libcalamares.utils.host_env_process_output(args, lines)
    except subprocess.CalledProcessError:
        output = "\n" + "".join(lines)
        start = output.find("\nE: ")
        if start < 0:
            return output.splitlines()[-5:]
        return output[start:].split("\n")[1:13]
    libcalamares.utils.debug("".join(["done: "] + lines[-1:]).strip())
    return None


def simulate(wanted):
    """Ask apt, on the live system, whether *wanted* can be installed today.
    Returns None, or what stands in the way."""
    with tempfile.TemporaryDirectory() as empty:
        status = os.path.join(empty, "status")
        open(status, "w").close()
        return attempt(LIVE_APT + [
            "-o", "Dir::State::status=" + status,
            "-o", "Dir::State::extended_states=" + status + ".auto",
            "--simulate", "install"] + wanted)


def check(conf, efi, profile):
    """See whether the target can be installed today, before anything is
    written to the disk. Returns None, or what stands in the way."""
    problem = attempt(LIVE_APT + ["-o", "APT::Update::Error-Mode=any",
                                  "update"])
    if problem is None and profile:
        problem = attempt([PYFLL, conf["pyfll"], profile, PROFILE_CONF])
    if problem is not None:
        return problem
    install = profile_conf(profile)
    if profile and not install:
        return ["E: pyfll's answer for {!s} can't be read".format(profile)]
    arch = host_output(["dpkg", "--print-architecture"])[0].strip()
    return simulate(conf.get("bootstrapInclude", [])
                    + keyring_packages(apt_keyrings(live_apt_sources()))
                    + target_packages(conf, arch, efi, None, install))


def profile_conf(profile):
    """What pyfll said about *profile*. Nothing for the minimal system, or if
    it can't be read: load_yaml only logs that."""
    install = libcalamares.utils.load_yaml(PROFILE_CONF) if profile else {}
    return install if install.get("packages") else {}


def run_scripts(root, scripts):
    """Run the scripts that pyfll runs after installing the same packages into
    an image. They read the image's settings, which stay on the medium."""
    defaults = "etc/default/distro"
    shutil.copy2(os.path.join("/", defaults), os.path.join(root, defaults))
    work = os.path.join(root, "fll")
    os.mkdir(work)
    try:
        for name, text in scripts.items():
            with open(os.path.join(work, name), "w") as script:
                script.write(text)
            os.chmod(os.path.join(work, name), 0o755)
            libcalamares.utils.target_env_process_output(
                ["/fll/" + name, "postinst"])
    finally:
        shutil.rmtree(work)
        os.unlink(os.path.join(root, defaults))


def run():
    """Bootstrap the target when that was chosen over the live system."""
    conf = libcalamares.job.configuration
    gs = libcalamares.globalstorage

    mode_key = conf.get("modeKey", "packagechooser_installmode")
    unpack_key = conf.get("unpackKey", "unpackfs")
    live_item = conf.get("liveItem", "live")
    minimal_item = conf.get("minimalItem", "minimal")

    chosen = (gs.value(mode_key) if gs.contains(mode_key) else "") or live_item
    # any other item is a pyfll package profile
    profile = "" if chosen in (live_item, minimal_item) else chosen

    # unpackfsc reads this as its "condition", so exactly one of the two runs.
    gs.insert(unpack_key, chosen == live_item)
    gs.insert("aptosidDesktop", "")
    if chosen == live_item:
        libcalamares.utils.debug(
            "live install: leaving the readonly filesystem to unpackfsc")
        return None

    efi = gs.value("firmwareType") == "efi"
    # nothing is mounted before the partition job
    if not gs.contains("rootMountPoint"):
        report(_("Checking that all packages can be installed..."), 0.1)
        problem = check(conf, efi, profile)
        if problem is not None:
            return (_("This can't be installed right now"),
                    _("Nothing on the disk was changed. Check the network, or "
                      "try again later: the package archive may be changing.")
                    + "\n\n" + "\n".join(problem))
        return None

    install = profile_conf(profile)
    # for the jobs that set up a downloaded desktop
    gs.insert("aptosidDesktop", install.get("desktop", ""))

    root = gs.value("rootMountPoint")
    if not root or not os.path.isdir(root):
        return (_("Bootstrap failed"),
                _("There is no mounted target to bootstrap into."))

    try:
        arch = host_output(["dpkg", "--print-architecture"])[0].strip()

        # the mirror and suite to bootstrap from: whatever the live session
        # installs its own Debian packages from
        source = conf.get("bootstrapSource", "debian")
        stanzas = deb822_stanzas(
            "/etc/apt/sources.list.d/{}.sources".format(source))
        mirror = stanzas[0]["uris"].split()[0]
        suite = stanzas[0]["suites"].split()[0]

        tool = bootstrapper(conf)
        report(_("Bootstrapping a minimal system ({!s} {!s})...")
               .format(suite, arch), 0.02)
        bootstrap(tool, conf, arch, suite, mirror, root)

        if tool == "cdebootstrap":
            # cdebootstrap's runlevel helper has no place in an installed system
            libcalamares.utils.target_env_process_output(
                ["dpkg", "--purge", "cdebootstrap-helper-rc.d"])

        report(_("Configuring apt in the target system..."), 0.21)
        stanzas = live_apt_sources()
        prime_apt(root, stanzas)
        write_resolv_conf(root)

        policy_rc_d(root, True)
        try:
            target_apt("update")

            wanted = keyring_packages(apt_keyrings(stanzas))
            wanted += target_packages(conf, arch, efi,
                                      gs.value("partitions") or [], install)
            if install.get("debconf"):
                libcalamares.utils.target_env_process_output(
                    ["debconf-set-selections"], None,
                    "\n".join(install["debconf"]) + "\n")
            if "refind" in wanted:
                # rEFInd's maintainer script must not install itself to the
                # ESP here; the bootloader module and the aptosid-refind job
                # own the target's ESP.
                libcalamares.utils.target_env_process_output(
                    ["debconf-set-selections"], None,
                    "refind refind/install_to_esp boolean false\n")
            for package in bootloader_packages(arch, efi):
                if package.startswith("grub-efi-"):
                    # upgrades refresh the fallback loader Calamares installs
                    libcalamares.utils.target_env_process_output(
                        ["debconf-set-selections"], None,
                        package + " grub2/force_efi_extra_removable boolean true\n")

            report(_("Installing the base system..."), 0.25)
            libcalamares.utils.debug("installing: {!s}".format(" ".join(wanted)))
            target_apt("install", wanted, OutputProgress(0.25, 0.99, 0))
            splash_theme(root)
            if install.get("scripts"):
                run_scripts(root, install["scripts"])
        finally:
            policy_rc_d(root, False)

        if efi:
            drop_bootstrap_entry_token(
                root, gs.value("efiSystemPartition") or "/boot/efi")
    except subprocess.CalledProcessError as error:
        return (_("Bootstrap failed"),
                _("The command <code>{!s}</code> returned error code {!s}.")
                .format(error.cmd, error.returncode))
    except (OSError, IndexError, KeyError) as error:
        return (_("Bootstrap failed"), str(error))

    report(_("Bootstrapped a minimal system"), 1.0)
    return None
