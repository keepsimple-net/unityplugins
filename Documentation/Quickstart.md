| [Home](../README.md) | [Feedback](Feedback.md) | [Quick Start Guide](Quickstart.md) | [Build Script](BuildScript.md) |
| :---: | :---: | :---: | :---: |


# Apple Unity Plug-In Quick Start Guide

There are three ways to get these plug-ins into a Unity project, in the order most people should try them:

* [1. The Unity Asset Store](#1-the-unity-asset-store) &mdash; free, updates in place, and accepted by Unity's default package security policy
* [2. A tarball from a GitHub release](#2-a-tarball-from-a-github-release) &mdash; the same packages, signed and built from a tagged commit
* [3. Build them yourself](#3-build-them-yourself) &mdash; needs Xcode, and is the only option if you want to change the plug-ins

Whichever you choose, **Apple.Core has to be installed for any of the other plug-ins to work.** Beyond that you can mix and match in any combination.

## 1. The Unity Asset Store

The plug-ins are published free as [Enhanced Plug-Ins for Apple Platforms](https://assetstore.unity.com/search?q=enhanced+plugins+for+apple+platforms), under the **Keep Simple** publisher.

Add them to your account from the store page, then in the Unity Editor open **Window > Package Manager**, switch the dropdown to **My Assets**, and install **Apple.Core** before any of the others.

Prefer this one. Store packages update in place, and they install at Unity's default package security setting, which the tarballs below do not on Unity 6.7 and later.

## 2. A tarball from a GitHub release

Each [tagged release](https://github.com/keepsimple-net/unityplugins/releases) carries one `.tgz` per plug-in, signed and built from the commit the tag names. Download the ones you want &mdash; `Apple.Core` at minimum &mdash; and add each with [Installing a tarball package](#installing-a-tarball-package) below.

Do not extract the archives yourself. Package Manager unpacks them, and an already-extracted folder is not what it expects.

Two things to know before choosing this path over the store:

* On **Unity 6.7 and later** the project's package security setting has to be **Accept all signed packages**. The default accepts only packages signed by Unity, the Asset Store, or an organization you belong to, and no amount of signing changes that for an outside publisher. [Package signatures](ReleaseNotes.md#package-signatures-and-what-unity-67-does-with-them) covers the thresholds and what each one does.
* **Installing from a Git URL does not work**, although it looks as though it should. The native libraries are build output and are not in the repository, so such an install resolves, compiles, and then has nothing to call. [The release notes](ReleaseNotes.md#installing-from-a-git-url-will-not-work) explain it.

## 3. Build them yourself

Download or clone this repository. You will need Xcode, python3, npm and Unity installed; if you do not have Xcode, get it [here](https://developer.apple.com/xcode/).

The native libraries have to be compiled before the plug-ins will do anything. If you are familiar with Unity plug-ins, these are the compiled assets under a project's `Assets/.../Plugins/{iOS, macOS, tvOS}/` directories; together with some C# bridging scripts they are what talks to Apple devices' native technologies. `build.py`, at the root of the repository, builds them all:

```bash
python3 build.py
```

That builds every native library with `xcodebuild` and packs each plug-in into a `.tgz`, left in a `Build` directory at the root of the repository. Install those exactly as you would a downloaded release, with [Installing a tarball package](#installing-a-tarball-package) below.

The build script takes a number of options:

```bash
python3 build.py --help
```

For more detail and worked examples, see [Advanced Build Script Usage](BuildScript.md). To build and publish under your own publisher identity rather than ours, see [Redistribution](Redistribution.md).

## Installing a tarball package

This applies to both the release downloads and anything you build yourself. Installation is managed through the Unity Package Manager (UPM), Unity's integrated package management system. Open it with **Window > Package Manager** from the Editor menu:

![UPM](Images~/QSG001.png)

Note that referencing a plug-in from a `.tgz` loads it into your project read-only. If you plan to work on the plug-ins themselves, build them from source instead.

From the UPM window, open the **+** dropdown in the upper left and choose **Install package from tarball...** &mdash; older Editors label the same item **Add package from tarball...**

![TarballSelection](Images~/QSG002.png)

A file browser opens. Navigate to the tarball you downloaded or built.

![Browse](Images~/QSG003.png)

Select **Open**. The package loads and Unity compiles its scripts; when that finishes the UPM window shows the plug-in under the "Custom" heading with a green check mark:

![Loaded](Images~/QSG004.png)

Repeat for each plug-in you want, starting with Apple.Core. Your project can now use the features those plug-ins provide.

## Plug-in documentation

Each plug-in's own documentation covers its features and suggested usage:

| Plug-In | Readme |
|:--------|:------|
| Apple.Core | [Apple.Core Documentation](../plug-ins/Apple.Core/Apple.Core_Unity/Assets/Apple.Core/Documentation~/Apple.Core.md) |
| Apple.Accessibility | [Apple.Accessibility Documentation](../plug-ins/Apple.Accessibility/Apple.Accessibility_Unity/Assets/Apple.Accessibility/Documentation~/Apple.Accessibility.md) |
| Apple.BackgroundAssets | No readme of its own; see Apple's [Background Assets](https://developer.apple.com/documentation/backgroundassets) documentation |
| Apple.CoreHaptics | [Apple.CoreHaptics Documentation](../plug-ins/Apple.CoreHaptics/Apple.CoreHaptics_Unity/Assets/Apple.CoreHaptics/Documentation~/Apple.CoreHaptics.md) |
| Apple.GameController | [Apple.GameController Documentation](../plug-ins/Apple.GameController/Apple.GameController_Unity/Assets/Apple.GameController/Documentation~/Apple.GameController.md) |
| Apple.GameKit | [Apple.GameKit Documentation](../plug-ins/Apple.GameKit/Apple.GameKit_Unity/Assets/Apple.GameKit/Documentation~/Apple.GameKit.md) |
| Apple.PHASE | [Apple.PHASE Documentation](../plug-ins/Apple.PHASE/Apple.PHASE_Unity/Assets/Documentation~/Apple.PHASE.md) |
| Apple.SpatialController | [Apple.SpatialController Documentation](../plug-ins/Apple.SpatialController/README.md) |
| Apple.StoreKit | [Apple.StoreKit Documentation](../plug-ins/Apple.StoreKit/Apple.StoreKit_Unity/Assets/Apple.StoreKit/Documentation~/Apple.StoreKit.md) |

This repository is a fork of Apple's open-source [Apple Unity Plug-Ins](https://github.com/apple/unityplugins) project, kept in sync with it.
