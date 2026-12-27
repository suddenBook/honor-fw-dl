# honor-fw-dl

Official full firmware for HONOR phones, tablets and televisions: **https://suddenbook.github.io/honor-fw-dl/**

Pick your phone and its region to get the newest build. It has three files that belong together: base is the system, cust the part for your region, preload the preinstalled apps. A new phone may have no preload yet, because HONOR releases one only when it changes. Firmware for demo units and for companies is below the regions.

## Command line

    uv tool install git+https://github.com/suddenBook/honor-fw-dl

    honorfw download PTP-N49 C431                      # download a build and verify it
    honorfw extract 985452 --parts boot,init_boot      # single partitions, without the full download
    honorfw check --adb                                # ask HONOR about the connected phone

`check` needs the keys of a real HONOR phone. `honorfw extract-pki --adb` reads them from a rooted one into `./pki`. Never share that folder. `honorfw --help` lists the rest.

## Maintenance

The workflow `update.yml` runs every Monday: it finds new packages, asks HONOR for the newest build of every phone, and updates the page. Its summary lists anything that needs a person.

It uses the secrets `HONOR_DEVICE_CERTIFICATE`, `HONOR_KEY_ATTESTATION` and `HONOR_DEVICE_ID` (the three files in `pki`), and `TS_OAUTH_CLIENT_ID`, `TS_OAUTH_SECRET` and `TS_EXIT_NODE` for a Tailscale exit node at home, because HONOR ignores GitHub's addresses.

## Limits

Phones from before the split from Huawei, such as the Honor 20, 30, V30, 9X and View20, are not on HONOR's servers.

Unofficial and not connected to HONOR. The code is under the [MIT license](LICENSE). Package history up to id 920693 comes from [rabits/honor-tools](https://github.com/rabits/honor-tools) (MIT).
