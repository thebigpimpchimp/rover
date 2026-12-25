# Rover

Rover downloads your Spotify playlists, albums and liked songs from Soulseek and plays them on your Android phone. It searches for the best quality copy it can find (depending on what you set the filter to), keeps your playlists in step with Spotify (optional), and has a full music player built in.

> **A note before you start:** Rover is a small personal project and is still fairly simple. Sorry in advance for any bugs or rough edges you run into.

## Download

Get the newest **Rover-x.y.apk** from the [Releases](../../releases) page on your phone, then open it to install. Android will ask you to allow installs from your browser the first time; that's normal for apps that don't come from the Play Store. Updates install over the old version and keep your settings and music.

Needs Android 8 or newer on a 64-bit (arm64) phone.

## Setup (about 5 minutes)

You need two things: a **Spotify Client ID** (Spotify premium is needed for this) and a **Soulseek username and password**.

### 1. Spotify Client ID

Rover reads your playlists through your own Spotify developer app:

1. Go to [developer.spotify.com/dashboard](https://developer.spotify.com/dashboard) and log in with your Spotify account.
2. Tap **Create app**. Any name and description will do.
3. Under **Redirect URIs**, add exactly: `http://127.0.0.1:8888/callback`
4. Tick **Web API**, agree to the terms and save.
5. Open the app's **Settings** and copy the **Client ID**.

### 2. Soulseek account

Just pick a username and password. If the username is new, Soulseek creates the account the first time Rover connects. There's nothing to sign up for.

### 3. First start

1. Open Rover and allow notifications, then **Allow access to manage all files** (so songs can be saved to your Music folder).
2. Paste your Client ID and enter your Soulseek username and password.
3. Log in to Spotify when asked.
4. Pick a playlist and tap **Download**.

Songs are saved to `Music/spotseek` on your phone by default; you can change the folder in Settings.

## Android Auto

Rover works in the car as an **offline music player** for the songs you've already downloaded. Browse and search your playlists, albums, artists and songs (or ask your voice assistant), and use the full-screen player with its controls. Downloading isn't available in the car; that stays on your phone.

Because Rover isn't installed from the Play Store, Android Auto hides it until you allow apps from other sources. You only need to do this once:

1. On your phone, open **Settings › Apps › Android Auto**, then open Android Auto's own settings (on some phones this is **Additional settings in the app**).
2. Scroll to the bottom and tap **Version** about 10 times, until developer mode is turned on.
3. Tap the **⋮** menu, choose **Developer settings** and tick **Unknown sources**.
4. Reconnect your phone to the car. Rover shows up with your other music apps.

Menu names can differ slightly between phones. Rover also shows these steps the first time you open it, and any time from **Settings › Android Auto**.

## Good to know

- **Bit-perfect playback is not available yet.** It's meant to send music untouched to a USB DAC, but it doesn't currently work as intended, so it's greyed out in this version. Normal playback through USB DACs, headphones and Bluetooth works as usual.
- Downloads come from other Soulseek users, so speed and availability depend on who is online. Songs that aren't found are retried automatically, and you can use **Retry download** on any song if you get a bad copy.
- Please only download music you have the right to.

## Building it yourself

The code is an Android app (Kotlin, in `app/src/main/java`) with the engine and screens in Python and HTML (in `app/src/main/python`, run with [Chaquopy](https://chaquo.com/chaquopy/)).

- It needs JDK 17, Gradle 8.13 and Python 3.13.
- The Soulseek library depends on `pydantic-core`, which has to be compiled for Android (arm64) and placed in `wheels/` before building, for example with [cibuildwheel](https://cibuildwheel.pypa.io/) using `CIBW_PLATFORM=android`.
- Build with `gradle :app:assembleRelease -PpublicBuild=true`.
- The signing key isn't included, so your build is signed with Android's debug key. It can't update the official download; uninstall that first.
