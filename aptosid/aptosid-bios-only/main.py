#!/usr/bin/env python3
# -*- coding: utf-8 -*-
#
# SPDX-FileCopyrightText: 2026 Kel Modderman <kelvmod@gmail.com>
# SPDX-License-Identifier: GPL-3.0-or-later
#
"""Refuse to install from a BIOS only medium booted with UEFI.

pyfll runs this at startup and ahead of partition on media whose bootloader
is grub (grub-pc): their installs are BIOS only.
"""

import libcalamares

import gettext
_ = gettext.translation("calamares-python",
                        localedir=libcalamares.utils.gettext_path(),
                        languages=libcalamares.utils.gettext_languages(),
                        fallback=True).gettext


def pretty_name():
    return _("Check the firmware")


def run():
    if libcalamares.globalstorage.value("firmwareType") == "efi":
        return (_("This medium installs on BIOS only, but was started with "
                  "UEFI. Start it in legacy BIOS mode, or install from a UEFI "
                  "medium."), "")
    return None
