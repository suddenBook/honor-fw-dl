# honor-fw-dl

Official full firmware for HONOR phones, tablets and televisions: **https://suddenbook.github.io/honor-fw-dl/**

Pick your phone, its region and a version. A version has three files that belong together: base is the system, cust the part for your region, preload the preinstalled apps. A new phone may have no preload yet, because HONOR releases one only when it changes. A few versions are one single file instead. Firmware for demo units and for companies is at the end of the region list.

The lists hold the versions that HONOR's update server knows and whose files can still be downloaded, test builds included. A few may be missing, since the server only answers questions and has no list. HONOR has deleted most files from before September 2023.

## Command line

    uv tool install git+https://github.com/suddenBook/honor-fw-dl

    honorfw versions PTP-N49 C185                      # list all versions
    honorfw download PTP-N49 C185                      # download the newest build and verify it
    honorfw download PTP-N49 C185 --version 10.0.0.166 # or an older one
    honorfw extract 985452 --parts boot,init_boot      # single partitions, without the full download
    honorfw check --adb                                # ask HONOR about the connected phone

`check` needs the keys of a real HONOR phone. `honorfw extract-pki --adb` reads them from a rooted one into `./pki`. Never share that folder. `honorfw --help` lists the rest.

## Maintenance

The workflow `update.yml` makes one complete check a week, on Monday: it finds new packages, asks HONOR for the newest build of every phone and whether it knows the other new ones, removes broken links and updates the page. That takes about two hours. If it fails or the exit node is asleep, it tries again twice a day until it succeeds. What takes too long for one run, such as the first search for older versions, goes on in the next one, which starts by itself. Its summary lists anything that needs a person, such as a company code without a name in `honorfw/devices.py`.

It uses the secrets `HONOR_DEVICE_CERTIFICATE`, `HONOR_KEY_ATTESTATION` and `HONOR_DEVICE_ID` (the three files in `pki`), and `TS_OAUTH_CLIENT_ID`, `TS_OAUTH_SECRET` and `TS_EXIT_NODE` for a Tailscale exit node at home, because HONOR ignores GitHub's addresses.

## Limits

Phones from before the split from Huawei, such as the Honor 20, 30, V30, 9X and View20, are not on HONOR's servers.

Unofficial and not connected to HONOR. The code is under the [MIT license](LICENSE). Package history up to id 920693 comes from [rabits/honor-tools](https://github.com/rabits/honor-tools) (MIT).
