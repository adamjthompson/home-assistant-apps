# Changelog

# 1.2.6

- Home Assistant now downloads a prebuilt image instead of building the app on your device, so installs and updates are faster. No configuration changes.
- Dropped the 32-bit architectures (armhf, armv7, i386), which Home Assistant no longer supports. Only aarch64 and amd64 are published.

# 1.2.5
- Added additional error code states

# 1.2.4
- Added app icon

# 1.2.3
- Fixed a flaw in the local AOK response that was causing the litter robot's memory to overflow after a few hours

# 1.2.2
- Adjust script so that server responses are properly routed

# 1.2.1
- Added logging for local and Whisker server responses