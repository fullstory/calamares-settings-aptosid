#!/usr/bin/env python3
# -*- coding: utf-8 -*-
#
# SPDX-FileCopyrightText: 2026 Kel Modderman <kelvmod@gmail.com>
# SPDX-License-Identifier: GPL-3.0-or-later
#
"""Swap grub-pc for grub's EFI package on a UEFI install from a grub medium.

pyfll stashes the EFI package on grub media, which carry grub-pc; with it
the installed system's ESP loader stays current on upgrades. grub-pc is
purged, as a later purge would delete /etc/default/grub, which is kept
aside meanwhile. The stash leaves the target either way.
"""

import glob
import os
import shutil
import subprocess

import libcalamares
from libcalamares.utils import check_target_env_call

import gettext
_ = gettext.translation("calamares-python",
                        localedir=libcalamares.utils.gettext_path(),
                        languages=libcalamares.utils.gettext_languages(),
                        fallback=True).gettext

STASH = "/var/lib/fll/grub-efi"
DEFAULT = "/etc/default/grub"


def pretty_name():
    return _("Install the boot loader package")


def swap(root, debs):
    env = ["env", "DEBIAN_FRONTEND=noninteractive"]
    default = root + DEFAULT
    kept = os.path.isfile(default)
    if kept:
        os.rename(default, default + ".aptosid")
    try:
        check_target_env_call(env + ["dpkg", "--purge", "--force-depends", "grub-pc"])
    finally:
        if kept:
            os.rename(default + ".aptosid", default)
    check_target_env_call(env + ["dpkg", "--install"] +
                          [STASH + "/" + os.path.basename(d) for d in debs])


def run():
    root = libcalamares.globalstorage.value("rootMountPoint")
    stash = root + STASH
    debs = sorted(glob.glob(os.path.join(stash, "*.deb")))
    try:
        if debs and libcalamares.globalstorage.value("firmwareType") == "efi":
            swap(root, debs)
    except subprocess.CalledProcessError as e:
        return (_("The boot loader package could not be installed"), str(e))
    finally:
        shutil.rmtree(stash, ignore_errors=True)
    return None
