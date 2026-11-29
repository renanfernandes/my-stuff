# SpotiBird Appliance Roadmap

Status: future work only. Not part of the current Spotify reliability release.

## First-Boot Setup

- Start from a reproducible Raspberry Pi OS Lite image for one supported Pi model.
- Bundle the application, systemd units and a tested RGB matrix driver build.
- Generate unique device credentials and identifiers on first boot. Never clone
  Wi-Fi passwords, SSH host keys, Spotify credentials or token caches.
- Use NetworkManager to create a password-protected setup hotspot when unconfigured.
- Provide a phone-friendly setup address and QR code. Captive-portal detection is
  an enhancement, not the only way to reach setup.
- Scan for home networks, collect the Wi-Fi password without logging it, test the
  connection, and return to setup if the join fails.
- Expect the phone to disconnect when the Pi leaves hotspot mode. Provide local
  discovery and a way to find the device after it joins the home network.

## Account Onboarding

- Connect each Spotify profile separately and verify distinct Spotify user IDs.
- Design a supported HTTPS callback arrangement for phone-based OAuth before
  promising setup without SSH. LAN HTTP is not an allowed Spotify redirect.
- Confirm Spotify development-mode user allowlisting, Premium requirements and
  quotas for the intended audience. Wider distribution needs a separate review.
- Show connection, reauthorization, cooldown and playback state per profile.
- Keep network provisioning privileges separate from the display web interface.

## Updates And Recovery

- Install versioned, signed releases with integrity verification and health checks.
- Retain the previous working application version and roll back failed updates.
- Keep settings and tokens outside application releases. Do not roll refreshed
  tokens backward during an application rollback.
- Design recovery for power loss during updates; evaluate an A/B image approach
  if whole-OS updates become necessary.
- Add a physical setup/reset button. Reopen provisioning without erasing accounts
  unless the user explicitly requests a factory reset.
- Bound logs and caches, expose useful diagnostics, and avoid storing secrets in logs.

## Milestones

1. A freshly flashed card joins home Wi-Fi through a phone, without SSH.
2. Both Spotify profiles can be connected through supported OAuth.
3. The web interface installs a verified application update and can roll it back.
4. Test cold boots, wrong passwords, router changes, missing internet, revoked
   tokens, interrupted updates, power loss and factory reset on real hardware.

The current deployment script is not an automatic updater. Appliance provisioning,
OTA updates and captive portals remain deferred until this roadmap is approved.