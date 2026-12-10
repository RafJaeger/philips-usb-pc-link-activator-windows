# Philips USB PC Link Activator for Windows

Windows utility for restoring Philips USB PC Link playback on modern Windows
systems.

Target platform: Windows 10 and Windows 11. Windows 8/8.1 may work, but it is
not release-validated yet.

This project was idealized and originally validated by **Rafael Jaeger** on a
Philips FW-M589/FWM589 unit. The first supported device family appears in
Windows as `Philips Audio Set` with USB ID `0471:0111`.

## Current Status

- Restores PC Link with the standard FWM/FWC wake-up sequence or the MCM Sound Agent 2 negotiation.
- Keeps Windows USB Audio on `MI_00`.
- Installs WinUSB only on the control interface `MI_03`.
- Reactivates PC Link after reconnects and retries failed MCM activation automatically.
- Saves the explicit FWM/FWC or MCM selection because the shared USB descriptors cannot distinguish them safely.
- Maps radio buttons to Windows media controls.
- Surround Link: up to 10 stereos playing together as a home theater (stereo, 5.1, 7.1, 9.1, 7.1.4 or custom).
  Other stereos on the PC's audio jacks can join too, and VB-CABLE is installed from the app.
- Includes diagnostics for remote-control button capture and new model support.
- In Portuguese, English and Spanish (follows Windows, or pick one in Settings).

Source code, driver notes, build instructions and release docs are in
[`public_app`](public_app/README.md).

## Credits

- Rafael Jaeger: original idea, hardware testing and first validated recovery
  path.
- Philips USB PC Link Linux community: public interoperability notes for the
  `0471:0111` activation sequence.
