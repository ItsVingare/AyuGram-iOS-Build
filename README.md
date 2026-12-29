# Ayu for iOS

Independent source changes for a personal, unsigned iPhone build. No affiliation with Telegram or Radolyn Labs.

[Telegram for iOS](https://github.com/TelegramMessenger/Telegram-iOS/tree/4334a025cfdfcbf10ed5d98d5f07914797e7c19f) is the exact base. The interface and settings adapt features of [AyuGram Desktop](https://github.com/AyuGram/AyuGramDesktop/tree/b4ae06c3e4b9831027c863e5dbb0a70fe8b66404). See LICENSE and upstream notices. Respect the [Telegram API terms](https://core.telegram.org/api/terms). This experimental client includes changes to online and read indicators that may be incompatible with those terms.

This source snapshot is distributed as AyuGram-iOS.patch against the pinned upstream source. The build uses ci/macos.sh to fetch the pinned checkout and apply the patch, then ci/release.py to compile it. The workflows are limited to the repository owner on the default branch. No signing profiles, personal client data or service credentials are included. The artifact does not include a configured Telegram application identity.

To reproduce the source on macOS, set GITHUB_WORKSPACE to the root of this checkout and RUNNER_TEMP to an empty working directory, verify ci/patch.sha256, then run bash ci/macos.sh prepare. The resulting checkout is in RUNNER_TEMP/AyuGram-iOS. The pinned SDK and toolchain are listed in its versions.json. Review the required version before building.
