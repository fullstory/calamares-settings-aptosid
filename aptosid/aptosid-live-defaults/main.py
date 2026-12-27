#!/usr/bin/env python3
# -*- coding: utf-8 -*-
#
# SPDX-FileCopyrightText: 2026 Kel Modderman <kelvmod@gmail.com>
# SPDX-License-Identifier: GPL-3.0-or-later
#
"""Give a downloaded desktop the defaults that a live boot sets up.

LXQt and the greetd sessions are configured by fll_desktop at every live boot.
A live install copies the result; a downloaded one runs the script in the
target, once the keyboard is configured and before the user gets /etc/skel.
"""

import os
import shutil

import libcalamares

import gettext
_ = gettext.translation("calamares-python",
                        localedir=libcalamares.utils.gettext_path(),
                        languages=libcalamares.utils.gettext_languages(),
                        fallback=True).gettext

FLL_DESKTOP = "/usr/share/fll-live-initscripts/fll_desktop"
DEFAULTS = "/etc/default/distro"


def pretty_name():
    return _("Set up the desktop's defaults")


def run():
    gs = libcalamares.globalstorage
    desktop = gs.value("aptosidDesktop")
    if not desktop:
        return None
    root = gs.value("rootMountPoint")
    greetd = os.path.exists(os.path.join(root, "usr/sbin/greetd"))
    if not greetd and not desktop.startswith("lxqt"):
        return None

    user = gs.value("autoLoginUser") if gs.contains("autoLoginUser") else ""
    work = os.path.join(root, "fll")
    os.mkdir(work)
    try:
        shutil.copy(FLL_DESKTOP, work)
        shutil.copy(DEFAULTS, work)
        libcalamares.utils.target_env_process_output(
            ["sh", "-c", '. /fll/distro; FLL_LIVE_DESKTOP="$1"; '
             'FLL_LIVE_USER="${2:-nobody}"; FLL_AUTOLOGIN="${2:+yes}"; '
             ". /fll/fll_desktop", "sh", desktop, user or ""])
    finally:
        shutil.rmtree(work)

    if not greetd:
        # displaymanager's to write
        conf = os.path.join(root, "etc/sddm.conf.d", (user or "nobody") + ".conf")
        if os.path.exists(conf):
            os.unlink(conf)
    return None
