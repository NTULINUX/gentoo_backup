Gentoo for LinuxCNC
==========

Dependencies:

 - btrfs-progs
 - dosfstools
 - e2fsprogs
 - f2fs-tools
 - git (required for fetching the installer)
 - parted
 - xfsprogs
 - Recent coreutils with b2sum
 - curl
 - pv

For the Qt6 front-end installer, you will need pyside6 installed. You can choose between the classic Bash installer, or use the graphical tool.

Fetching the tree
----------
`git clone -b linuxcnc https://github.com/NTULINUX/gentoo_backup.git`

Running the Bash installer
----------
`cd gentoo_backup && sudo ./installer.sh`

Running the Qt6 installer (no sudo)
----------
`cd gentoo_backup && python3 installer_qt6.py`

A password will be required once you hit `Start Installation`. Tested on COSMIC (Wayland)
