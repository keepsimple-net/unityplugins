#! /usr/bin/env python3
# Requirements: python3, a git checkout, Xcode command line tools

"""Build, sign and pack the Apple Unity Plug-Ins under a publisher identity of your choosing.

This is the CI entry point. It wraps the three steps that have to agree with each other:

  1. upi_rebrand.py   rewrites package identity (package name, author, display name, bundle id prefix)
  2. build.py         builds the native libraries, signs them, and packs each plug-in into a .tgz
  3. verification     confirms every expected .tgz exists and carries the expected identity, inside and out

The identity itself is declared once, in publisher.toml at the repository root, rather than retyped into every
invocation. Nine packages whose names and author must agree with two C# constants is not something to pass by
hand; a typo in one of them produces a package that installs and then silently links no native libraries.

Step 3 is not redundant. build.py reports a failed pack as a warning and still exits 0, so a green exit code
from it does not mean packages were produced. This script exits non-zero if they were not.

By default nothing in the working tree is modified: the tree is snapshotted into a throwaway git worktree, the
rebrand and build happen there, and the worktree is removed afterwards. That is what makes the rename a build
parameter rather than a repository state, so rebasing onto apple/unityplugins stays a clean rebase.

The keychain password is read from the UPI_KEYCHAIN_PASSWORD environment variable, never from an argument,
because arguments are visible to any process that can run `ps`.

Examples:
    ./release.py -c DCDDB4C3C10818ED43028F311D9B6925D3E3AD2C -o dist
        Every plug-in, every platform, signed, under the identity in publisher.toml. This is the CI invocation.

    ./release.py -p Core -m iOS -c DCDDB4C3C10818ED43028F311D9B6925D3E3AD2C
        One plug-in, one platform, for a quick check.

    ./release.py --no-rebrand -p Core -m iOS
        Apple's own identity, unsigned. For reproducing an upstream result; not redistributable.

    ./release.py --author "Keep Simple Ltd" -c DCDDB4C3C10818ED43028F311D9B6925D3E3AD2C
        Any field of publisher.toml can be overridden for a one-off build without editing the file.

    ./release.py --sign -o dist
        Build, then stage the packages for signing and stop. Unity signs a package only at pack time, and only from
        an Editor holding a signed-in user token, so signing is a menu item in scripts/unity/UpiPacker rather than
        something this script can drive unattended. Finish with --collect-signed.

    ./release.py --collect-signed -o dist
        Verify what the Editor produced -- signature present, payload byte-identical to the unsigned build, commit
        stamp matching the staged revision -- and copy it to the output folder.

    ./release.py --publish 2026.11.28 -o dist
        Attach those packages to a GitHub release at that tag, as a draft for review. Every package carries the
        commit it was built from, so this refuses to publish any whose stamp is not the tagged commit: the
        download and the source it came from cannot drift apart. Builds nothing.
"""

import argparse
import hashlib
import json
import os
import pathlib
import plistlib
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile

REPO_ROOT = pathlib.Path(__file__).resolve().parent
ALL_PLUGINS = ["Accessibility", "BackgroundAssets", "Core", "CoreHaptics", "GameController",
               "GameKit", "PHASE", "SpatialController", "StoreKit"]
KEYCHAIN_PASSWORD_VARIABLE = "UPI_KEYCHAIN_PASSWORD"
# Where the signing hand-off lives: the unsigned tarballs, the packages extracted for the Editor to pack,
# the job it reads and the result it writes. Build output, and gitignored as such.
SIGN_ROOT = REPO_ROOT / ".release-sign"
# The release description is assembled from the notes file rather than written per release: everything below the
# marker is the part that is the same every time. What is new in a release is added in the release itself.
RELEASE_NOTES = REPO_ROOT / "Documentation" / "ReleaseNotes.md"
RELEASE_BODY_MARKER = "<!-- release-body-begins -->"

sys.path.insert(0, str(REPO_ROOT / "scripts" / "python"))
import upi_publisher  # noqa: E402  -- needs REPO_ROOT above to be importable


def run(command, cwd=None, check=True, capture=False):
    """Runs a command, echoing it first so a CI log shows exactly what was done."""
    print(f"  $ {' '.join(str(part) for part in command)}", flush=True)
    result = subprocess.run(command, cwd=cwd, text=True,
                            stdout=subprocess.PIPE if capture else None,
                            stderr=subprocess.STDOUT if capture else None)
    if check and result.returncode != 0:
        if capture and result.stdout:
            print(result.stdout)
        sys.exit(f"error: command failed with exit code {result.returncode}")
    return result


def git(*args, check=True):
    result = subprocess.run(["git", "-C", str(REPO_ROOT), *args], text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if check and result.returncode != 0:
        sys.exit(f"error: git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def snapshot_to_worktree(destination):
    """Checks the working tree out into a throwaway worktree, uncommitted changes included.

    A temporary index is used so the caller's staged changes are untouched. Ignored files are excluded, which is
    what makes the worktree build from clean rather than inheriting stale native output.

    The index lives in $TMPDIR rather than beside the checkout, because `git add -A` scans the working tree and
    would capture the index file -- and the .lock git holds open while the add runs -- into the very tree being
    built. A snapshot could then never equal HEAD even from a clean tree, which defeats the point of taking one.
    """
    index_directory = tempfile.mkdtemp(prefix="upi-release-index-")
    try:
        environment = dict(os.environ, GIT_INDEX_FILE=str(pathlib.Path(index_directory) / "index"))
        for args in (["read-tree", "HEAD"], ["add", "-A"]):
            result = subprocess.run(["git", "-C", str(REPO_ROOT), *args], env=environment,
                                    text=True, capture_output=True)
            if result.returncode != 0:
                sys.exit(f"error: could not snapshot the working tree: {result.stderr.strip()}")

        tree = subprocess.run(["git", "-C", str(REPO_ROOT), "write-tree"], env=environment,
                              text=True, capture_output=True).stdout.strip()
    finally:
        shutil.rmtree(index_directory, ignore_errors=True)

    commit = git("commit-tree", tree, "-p", git("rev-parse", "HEAD"), "-m", "release.py snapshot")
    git("worktree", "prune")
    if destination.exists():
        shutil.rmtree(destination, ignore_errors=True)
    git("worktree", "add", "--detach", str(destination), commit)
    print(f"  snapshot {commit[:10]} checked out at {destination}")
    return commit


def unlock_keychain(keychain_path):
    """Unlocks a keychain so codesign can reach its identities without a UI prompt."""
    password = os.environ.get(KEYCHAIN_PASSWORD_VARIABLE)
    if password is None:
        sys.exit(f"error: --keychain-path given but {KEYCHAIN_PASSWORD_VARIABLE} is not set.")

    resolved = str(pathlib.Path(keychain_path).expanduser().resolve())
    print(f"  unlocking {resolved}")
    # Not through run(): the password must not be echoed.
    for command in (["security", "unlock-keychain", "-p", password, resolved],
                    ["security", "set-keychain-settings", "-lut", "7200", resolved]):
        if subprocess.run(command, capture_output=True, text=True).returncode != 0:
            sys.exit(f"error: {command[1]} failed for {resolved}")


def signing_identity_name(identity_hash):
    """The human-readable name for a signing identity hash, or None if this machine does not have it."""
    output = subprocess.run(["security", "find-identity", "-v", "-p", "codesigning"],
                            text=True, capture_output=True).stdout
    for match in re.finditer(r'^\s*\d+\)\s+([0-9A-F]{40})\s+"(.+)"\s*$', output, re.MULTILINE):
        if match.group(1).upper() == identity_hash.upper():
            return match.group(2)
    return None


def bundle_identifier(bundle):
    """CFBundleIdentifier from a bundle's Info.plist, or None if it has none.

    Read from the plist rather than from `codesign -d`, which reports an identifier only for a signed bundle.
    An unsigned build still has correct bundle identifiers, and failing its verification over a missing signature
    field would report a rebrand problem that does not exist.
    """
    # Flat bundles (iOS/tvOS frameworks) keep Info.plist at the root; macOS frameworks and .bundle wrappers put it
    # under Contents or Resources, sometimes via a symlink into Versions.
    for relative in ("Info.plist", "Contents/Info.plist", "Resources/Info.plist"):
        candidate = bundle / relative
        if candidate.is_file():
            try:
                return plistlib.loads(candidate.read_bytes()).get("CFBundleIdentifier")
            except (OSError, plistlib.InvalidFileException):
                return None
    return None


def verify_packages(build_output, plugins, expect_identity, expect_bundle_prefix,
                    expect_package_prefix=None, expect_author=None):
    """Confirms a .tgz was produced per plug-in and that its contents carry the expected identity.

    build.py warns and exits 0 when a pack fails, so this is the step that decides whether the release worked.

    Three separate things get checked, because they fail three different ways. A missing .tgz is a build failure.
    A wrong code signature ships a library nothing will load. A wrong package name or author is the quiet one:
    everything builds, everything packs, and the Editor then declines to associate the native libraries with the
    package, so a user installs the plug-in and gets an Xcode project with nothing linked.

    Each archive is extracted into its own directory. Every UPM tarball roots at "package/", so extracting them
    into one place makes them overwrite each other: the manifests collide exactly, leaving a single package.json
    to check out of nine, and the libraries merge into a union whose membership depends on extraction order.
    """
    print("\nVerifying packages")
    archives = sorted(build_output.glob("*.tgz"))
    if not archives:
        sys.exit(f"error: no .tgz packages were produced in {build_output}")

    for archive in archives:
        print(f"  {archive.name}  ({archive.stat().st_size // 1024} KiB)")

    failures = []
    if len(archives) != len(plugins):
        failures.append(f"expected {len(plugins)} package(s), found {len(archives)}")

    if not (expect_identity or expect_bundle_prefix or expect_package_prefix or expect_author):
        print("  nothing further to check: no signing identity and no rebrand to confirm")
        return True

    extracted = build_output / ".verify"
    shutil.rmtree(extracted, ignore_errors=True)
    extracted.mkdir(parents=True)

    manifests_checked = 0
    bundles_checked = 0
    try:
        for archive in archives:
            # One directory per archive, named after the archive, so a failure names the package it came from.
            root = extracted / archive.name[: -len(".tgz")]
            root.mkdir(parents=True)
            subprocess.run(["tar", "-xzf", str(archive), "-C", str(root)], check=True)
            label = root.name

            if expect_package_prefix or expect_author:
                # Only the manifest at the package root counts. Anything deeper is a sample or a test fixture,
                # and holding those to the publisher's identity would fail a release for no reason.
                manifest = root / "package" / "package.json"
                if not manifest.is_file():
                    failures.append(f"{label} has no package/package.json")
                else:
                    manifests_checked += 1
                    try:
                        metadata = json.loads(manifest.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError) as error:
                        failures.append(f"{label} package.json could not be read: {error}")
                        metadata = None

                    if metadata is not None:
                        name = metadata.get("name", "<none>")
                        author = metadata.get("author") or {}
                        author_name = author.get("name", "<none>") if isinstance(author, dict) else str(author)
                        if expect_package_prefix and not name.startswith(expect_package_prefix + "."):
                            failures.append(f"{label} is named '{name}', expected it to begin with "
                                            f"'{expect_package_prefix}.'")
                        if expect_author and author_name != expect_author:
                            failures.append(f"{label} records author '{author_name}', expected '{expect_author}'")

            if not (expect_identity or expect_bundle_prefix):
                continue

            bundles = [path for path in root.rglob("*")
                       if path.suffix in (".framework", ".bundle")
                       and ".dSYM" not in str(path) and "Release" in path.parts]
            if not bundles:
                # Not every plug-in ships a framework or bundle; PHASE ships static libraries on most platforms,
                # and a .a carries no signature at all. Absence is only a failure when nothing anywhere has one.
                continue

            for bundle in bundles:
                bundles_checked += 1

                if expect_identity:
                    details = subprocess.run(["codesign", "-d", "--verbose=4", str(bundle)],
                                             text=True, capture_output=True)
                    blob = details.stdout + details.stderr
                    if f"Authority={expect_identity}" not in blob:
                        failures.append(f"{label}: {bundle.name} ({bundle.parent.name}) is not signed by "
                                        f"'{expect_identity}'")

                if expect_bundle_prefix:
                    actual = bundle_identifier(bundle)
                    if not actual or not actual.startswith(expect_bundle_prefix + "."):
                        failures.append(f"{label}: {bundle.name} ({bundle.parent.name}) has bundle id "
                                        f"'{actual or '<none>'}', expected it to begin with "
                                        f"'{expect_bundle_prefix}.'")

        if (expect_identity or expect_bundle_prefix) and bundles_checked == 0:
            failures.append("no Release frameworks or bundles found inside any package")

        if expect_package_prefix or expect_author:
            print(f"  checked {manifests_checked} package manifest(s) across {len(archives)} archive(s)")
        if expect_identity or expect_bundle_prefix:
            # Say which of the two was actually checked. Without -c there is no identity to compare against,
            # so the pass reads bundle identifiers only, and calling that a signature check would overstate it.
            what = "signature and bundle identifier" if expect_identity else "bundle identifier"
            print(f"  checked {bundles_checked} Release library {what}(s)")
    finally:
        shutil.rmtree(extracted, ignore_errors=True)

    if failures:
        print("\nVerification failed:")
        for failure in failures:
            print(f"  - {failure}")
        return False

    print("  all checks passed")
    return True


def origin_url():
    """The origin URL, which is what Unity stamps into package.json when it packs from inside a working tree."""
    return git("remote", "get-url", "origin", check=False)


def package_contents(tarball):
    """Digest and mode of every real file in a package tarball.

    Three kinds of entry are left out, because they differ by construction between a `tar` archive and one Unity
    packed, and comparing them would report a difference for every file rather than a real one:

      - AppleDouble sidecars (._name). macOS tar writes one per file that carries extended attributes; Unity's
        pack writes none. They are inert -- Unity ignores dot files -- but there are hundreds per package.
      - Directory entries. `tar` records them, Unity records only files.
      - The attestation, which is the thing signing adds.

    Modes are compared alongside digests because the payload includes Mach-O binaries inside frameworks and
    bundles, and a repack that dropped their executable bit would be a real regression that a content-only
    comparison would miss.
    """
    contents = {}
    with tarfile.open(tarball) as archive:
        for member in archive.getmembers():
            if not member.isfile():
                continue
            if member.name.rsplit("/", 1)[-1].startswith("._"):
                continue
            if member.name.endswith(".attestation.p7m"):
                continue
            digest = hashlib.sha256(archive.extractfile(member).read()).hexdigest()
            contents[member.name] = (digest, member.mode)
    return contents


def package_manifest(tarball):
    """The parsed package.json from a package tarball."""
    with tarfile.open(tarball) as archive:
        return json.load(archive.extractfile("package/package.json"))


def package_is_signed(tarball):
    with tarfile.open(tarball) as archive:
        return any(member.name.endswith(".attestation.p7m") for member in archive.getmembers())


def signing_instructions(job):
    return (f"  1. Open {REPO_ROOT / 'scripts' / 'unity' / 'UpiPacker'} through Unity Hub,\n"
            f"     signed in as a member of organization {job['ownerOrgId']}.\n"
            f"     The Hub is what hands the Editor the session token signing needs; an Editor launched from a\n"
            f"     script has none and Client.Pack refuses.\n"
            f"  2. Keep Simple > Sign Staged Packages.\n"
            f"  3. {sys.argv[0]} --collect-signed -o <output>")


def extract_package(tarball, destination):
    """Unpacks a package tarball, preserving modes."""
    # The "data" filter would normalise permissions, which would strip the executable bit from the Mach-O
    # binaries inside each framework. "tar" keeps them. The argument only exists from Python 3.12.
    keywords = {"filter": "tar"} if hasattr(tarfile, "data_filter") else {}
    with tarfile.open(tarball) as archive:
        archive.extractall(destination, **keywords)


def stage_for_signing(build_output, owner_org_id):
    """Extracts the built packages so the Editor can repack them signed, and writes the job it reads.

    Staging happens inside the repository on purpose. Unity's pack adds a package.json "repository" block -- the
    origin URL and HEAD -- whenever the folder it packs sits in a git working tree, and that stamp is the only
    provenance the package itself carries. It is worth having, so this insists on a clean tree: a stamp taken over
    uncommitted edits names a commit that does not describe what was packed, which is worse than no stamp at all.
    """
    dirty = git("status", "--porcelain")
    if dirty:
        listing = "\n".join(f"         {line}" for line in dirty.splitlines())
        sys.exit("error: --sign needs a clean working tree, because Unity stamps each package with HEAD and a\n"
                 "       stamp taken over uncommitted edits would name a commit that does not describe what was\n"
                 f"       packed. Commit or stash first:\n{listing}")

    revision = git("rev-parse", "HEAD")
    unsigned_directory = SIGN_ROOT / "unsigned"
    staging = SIGN_ROOT / "staging"
    signed = SIGN_ROOT / "signed"
    for directory in (unsigned_directory, staging, signed):
        if directory.exists():
            shutil.rmtree(directory)
        directory.mkdir(parents=True)

    packages = []
    for tarball in sorted(build_output.glob("*.tgz")):
        shutil.copy2(tarball, unsigned_directory / tarball.name)
        name = tarball.name[: -len(".tgz")]
        destination = staging / name
        destination.mkdir()
        extract_package(tarball, destination)
        package_folder = destination / "package"
        if not (package_folder / "package.json").is_file():
            sys.exit(f"error: {tarball.name} does not contain package/package.json")
        packages.append({"name": name, "packageFolder": str(package_folder)})
        print(f"  staged {name}")

    job = {"ownerOrgId": owner_org_id,
           "outputFolder": str(signed),
           "expectedRevision": revision,
           "expectedRepositoryUrl": origin_url(),
           "packages": packages}
    (SIGN_ROOT / "job.json").write_text(json.dumps(job, indent=2) + "\n")
    stale_result = SIGN_ROOT / "result.json"
    if stale_result.exists():
        stale_result.unlink()

    print(f"\n  {len(packages)} package(s) staged at {staging}")
    print(f"  revision to be stamped: {revision[:10]}")
    print(f"  repository to be stamped: {job['expectedRepositoryUrl'] or '(no origin remote)'}")
    print("\nSigning is a manual step:")
    print(signing_instructions(job))


def collect_signed(final_output):
    """Verifies what the Editor signed against the unsigned build, then copies it to the release folder."""
    job_path = SIGN_ROOT / "job.json"
    result_path = SIGN_ROOT / "result.json"
    if not job_path.is_file():
        sys.exit(f"error: no staged signing job at {job_path}. Run --sign first.")

    job = json.loads(job_path.read_text())
    if not result_path.is_file():
        sys.exit(f"error: {result_path} does not exist, so nothing has been signed yet.\n"
                 f"{signing_instructions(job)}")

    result = json.loads(result_path.read_text())
    print(f"  Editor {result.get('editorVersion')}, organization {result.get('ownerOrgId')}")
    print(f"  the Editor reports {result.get('succeeded')} signed and {result.get('failed')} failed")

    entries = result.get("packages", [])
    unsigned_entries = [entry for entry in entries if entry.get("status") != "signed"]
    for entry in unsigned_entries:
        print(f"  FAILED {entry.get('name')}: {entry.get('error')}")
    if unsigned_entries:
        sys.exit(f"error: {len(unsigned_entries)} package(s) did not sign.")
    if len(entries) != len(job["packages"]):
        sys.exit(f"error: the job staged {len(job['packages'])} package(s) but the result covers {len(entries)}.")

    problems = []
    collected = []
    for entry in entries:
        name = entry["name"]
        signed_tarball = pathlib.Path(entry["tarballPath"])
        unsigned_tarball = SIGN_ROOT / "unsigned" / f"{name}.tgz"

        if not signed_tarball.is_file():
            problems.append(f"{name}: reported signed, but {signed_tarball} is missing")
            continue
        if not unsigned_tarball.is_file():
            problems.append(f"{name}: no unsigned counterpart at {unsigned_tarball} to compare against")
            continue
        if not package_is_signed(signed_tarball):
            problems.append(f"{name}: no attestation inside the archive")

        before = package_contents(unsigned_tarball)
        after = package_contents(signed_tarball)
        manifest_path = "package/package.json"
        # The manifest is compared parsed, below: Unity reformats it and adds the repository block.
        before.pop(manifest_path, None)
        after.pop(manifest_path, None)

        missing = sorted(set(before) - set(after))
        added = sorted(set(after) - set(before))
        changed = sorted(path for path in set(before) & set(after) if before[path] != after[path])
        if missing or added or changed:
            problems.append(f"{name}: payload differs -- {len(missing)} missing, {len(added)} added, "
                            f"{len(changed)} changed (e.g. {(missing + added + changed)[:3]})")

        before_manifest = package_manifest(unsigned_tarball)
        after_manifest = package_manifest(signed_tarball)
        stamp = after_manifest.pop("repository", None)
        if before_manifest != after_manifest:
            differing = sorted(key for key in set(before_manifest) | set(after_manifest)
                               if before_manifest.get(key) != after_manifest.get(key))
            problems.append(f"{name}: package.json changed beyond the repository stamp: {differing}")

        if stamp is None:
            problems.append(f"{name}: no repository stamp, so the package carries no commit provenance")
        else:
            if stamp.get("revision") != job["expectedRevision"]:
                problems.append(f"{name}: stamped revision {stamp.get('revision', '')[:10]} but the job staged "
                                f"{job['expectedRevision'][:10]}")
            if job.get("expectedRepositoryUrl") and stamp.get("url") != job["expectedRepositoryUrl"]:
                problems.append(f"{name}: stamped repository {stamp.get('url')} but origin is "
                                f"{job['expectedRepositoryUrl']}")

        collected.append((name, signed_tarball, len(after)))

    if problems:
        print()
        for problem in problems:
            print(f"  {problem}")
        sys.exit(f"error: {len(problems)} problem(s); nothing collected.")

    print(f"\n  verified {len(collected)} package(s): signature present, payload and modes byte-identical to the")
    print(f"  unsigned build, manifest unchanged apart from a repository stamp at "
          f"{job['expectedRevision'][:10]}")

    print("\nCollecting")
    for name, signed_tarball, file_count in collected:
        destination = final_output / signed_tarball.name
        shutil.copy2(signed_tarball, destination)
        print(f"  {destination}  ({file_count} files)")

    for directory in (SIGN_ROOT / "staging", SIGN_ROOT / "unsigned"):
        shutil.rmtree(directory, ignore_errors=True)
    print(f"\n  removed the extracted copies under {SIGN_ROOT}; job.json and result.json kept for the record")
    return 0


def release_body(tag, tarballs):
    """The GitHub release description: the recurring half of the notes, under a heading naming the tag."""
    if not RELEASE_NOTES.is_file():
        sys.exit(f"error: {RELEASE_NOTES} does not exist, so there is no release description to publish.")
    text = RELEASE_NOTES.read_text(encoding="utf-8")
    if RELEASE_BODY_MARKER not in text:
        sys.exit(f"error: {RELEASE_NOTES} has no {RELEASE_BODY_MARKER} marker. Everything below it becomes the\n"
                 "       release description; without it there is nothing to take.")
    body = text.split(RELEASE_BODY_MARKER, 1)[1].strip()
    total = sum(tarball.stat().st_size for tarball in tarballs)
    header = (f"{len(tarballs)} packages, {total / 1024 / 1024:.0f} MB in total, built from `{tag}` and signed.\n"
              "Download the ones you need and install each with Package Manager.")
    return f"{header}\n\n{body}\n"


def gh(*args, check=True):
    """Runs gh, returning stdout. gh prints its own errors, so nothing here reformats them."""
    result = subprocess.run(["gh", *args], text=True, capture_output=True)
    if check and result.returncode != 0:
        sys.exit(f"error: gh {' '.join(args)} failed:\n{result.stderr.strip()}")
    return result.stdout.strip() if result.returncode == 0 else None


def remote_tag_commit(tag):
    """The commit origin's copy of a tag names, or None if origin does not have the tag.

    Asked for an exact refs/tags/<name>, ls-remote advertises the tag object of an annotated tag rather than the
    commit under it, so comparing what it returns against a commit never matches and every annotated tag looks
    as though it had been moved. The peel happens locally, which holds whenever the tag was created or fetched
    here. If it cannot be peeled the object name is returned unchanged, so an object this repository has never
    seen compares unequal and the caller refuses rather than publishing against an unknown tag.
    """
    listing = git("ls-remote", "--tags", "origin", f"refs/tags/{tag}", check=False)
    if not listing:
        return None
    object_name = listing.split()[0]
    return git("rev-parse", f"{object_name}^{{commit}}", check=False) or object_name


def github_repository():
    """The owner/name origin points at.

    Every gh call names this explicitly. Left to itself gh picks a remote by its own convention, and in a fork
    with three of them -- the publishing origin, a personal remote for upstream pull requests, and apple -- it
    chose apple, which is the one repository a release must never be created in.
    """
    url = origin_url()
    match = re.search(r"github\.com[:/]+([^/]+)/(.+?)(?:\.git)?/?$", url)
    if not match:
        sys.exit(f"error: origin is '{url}', which is not a GitHub URL, so there is nowhere to publish a release.")
    return f"{match.group(1)}/{match.group(2)}"


def verify_release_assets(tarballs, commit, expected_names):
    """Every asset must be signed and stamped with the commit the tag names.

    This is the check the whole signing pipeline exists to make possible. A release whose downloads were built
    from some other commit is worse than one with no provenance at all, because the stamp inside each package
    asserts a lineage that does not hold, and nobody downloading it has a way to notice.
    """
    problems = []
    if expected_names is not None:
        found = set()
        for tarball in tarballs:
            found.add(package_manifest(tarball).get("name"))
        missing = sorted(expected_names - found)
        extra = sorted(found - expected_names)
        if missing:
            problems.append(f"missing package(s): {', '.join(missing)}")
        if extra:
            problems.append(f"unexpected package(s): {', '.join(extra)}")

    origin = origin_url()
    for tarball in tarballs:
        if not package_is_signed(tarball):
            problems.append(f"{tarball.name}: no attestation, so Unity will report it unsigned")
        stamp = package_manifest(tarball).get("repository")
        if not stamp:
            problems.append(f"{tarball.name}: no repository stamp, so it carries no commit provenance")
            continue
        if stamp.get("revision") != commit:
            problems.append(f"{tarball.name}: built from {stamp.get('revision', '')[:10]}, but the tag is "
                            f"{commit[:10]}")
        if origin and stamp.get("url") != origin:
            problems.append(f"{tarball.name}: stamped repository {stamp.get('url')} but origin is {origin}")
    return problems


def publish_release(tag, packages_directory, expected_names):
    """Creates or updates a draft GitHub release at an existing tag, with the signed packages attached."""
    if shutil.which("gh") is None:
        sys.exit("error: --publish needs the GitHub CLI. Install it with 'brew install gh' and run 'gh auth login'.")

    repository = github_repository()
    commit = git("rev-parse", f"{tag}^{{commit}}", check=False)
    if not commit:
        sys.exit(f"error: no tag '{tag}' in this repository. Create it at the commit the packages were built\n"
                 "       from -- 'git tag <tag> <commit>' -- so the release and its downloads agree.")

    tarballs = sorted(packages_directory.glob("*.tgz"))
    if not tarballs:
        sys.exit(f"error: no .tgz packages in {packages_directory}. Point -o at the collected release output.")

    print(f"  repository: {repository}")
    print(f"  tag:        {tag} -> {commit[:10]}")
    print(f"  packages:   {len(tarballs)} from {packages_directory}")
    problems = verify_release_assets(tarballs, commit, expected_names)
    if problems:
        print()
        for problem in problems:
            print(f"  {problem}")
        sys.exit(f"error: {len(problems)} problem(s); nothing published.")
    print("  every package is signed and stamped with the tagged commit")

    remote_commit = remote_tag_commit(tag)
    if remote_commit is None:
        print(f"\n  pushing {tag} to origin")
        # Named in full, so this pushes one ref. A bare `git push --tags` would also push the several hundred
        # per-plug-in tags inherited from the upstream fork.
        git("push", "origin", f"refs/tags/{tag}")
    elif remote_commit != commit:
        sys.exit(f"error: origin already has a tag '{tag}' at {remote_commit[:10]}, not {commit[:10]}.\n"
                 "       Moving a published tag breaks every checkout of it; use a new tag instead.")

    body_path = SIGN_ROOT / "release-body.md"
    body_path.parent.mkdir(parents=True, exist_ok=True)
    body_path.write_text(release_body(tag, tarballs), encoding="utf-8")

    existing = gh("release", "view", tag, "--repo", repository, "--json", "isDraft", check=False)
    assets = [str(tarball) for tarball in tarballs]
    if existing is None:
        print(f"\n  creating a draft release at {tag}")
        # --verify-tag attaches the release to the tag that is already on origin instead of letting GitHub create
        # one. Without it a release records a target branch, and a draft published later would tag whatever the
        # branch tip had become -- a different commit from the one stamped inside every attached package.
        # A draft, always. The packages have to be tested against a real project and the Asset Store submission
        # has its own timing, neither of which this script knows anything about; going live is one click away.
        gh("release", "create", tag, "--repo", repository, "--verify-tag", "--target", commit,
           "--draft", "--title", tag, "--notes-file", str(body_path), *assets)
    else:
        print(f"\n  a release already exists at {tag}; replacing its notes and assets")
        gh("release", "edit", tag, "--repo", repository, "--notes-file", str(body_path))
        gh("release", "upload", tag, "--repo", repository, "--clobber", *assets)

    url = gh("release", "view", tag, "--repo", repository, "--json", "url", "--jq", ".url", check=False)
    print(f"\n  {len(assets)} asset(s) attached; description from {RELEASE_NOTES.name} via {body_path.name}")
    if url:
        # A draft has no public URL yet, so GitHub serves it under an "untagged-<id>" name until it is published.
        print(f"  {url}")
    print("\nDraft, not published. Review it, then:")
    print(f"  gh release edit {tag} --repo {repository} --draft=false")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("-p", "--plugins", nargs="*", default=["all"],
                        help=f"Plug-ins to release. Default 'all'. Choices: {', '.join(ALL_PLUGINS)}")
    parser.add_argument("-m", "--platforms", nargs="*", default=["all"],
                        help="Platforms passed through to build.py. Default 'all'.")
    parser.add_argument("-c", "--codesign-identity", default="",
                        help="Signing identity hash, as 'security find-identity -v -p codesigning' reports it.")
    parser.add_argument("-o", "--output-path", default="Build",
                        help="Where the packaged .tgz files are collected. Default 'Build'.")
    parser.add_argument("--keychain-path",
                        help=f"Keychain to unlock before building. Its password is read from {KEYCHAIN_PASSWORD_VARIABLE}.")
    parser.add_argument("--publisher", metavar="PATH",
                        help=f"Publisher identity file. Default {upi_publisher.DEFAULT_PATH.name} at the repository "
                             "root, when it exists. Every --author/--*-prefix flag below overrides a field in it.")
    parser.add_argument("--no-rebrand", action="store_true",
                        help="Ignore the identity file and build under Apple's own identity. Use this to reproduce "
                             "an upstream result; the output is not redistributable.")
    parser.add_argument("--package-prefix",
                        help="Rebrand: reverse-DNS package namespace you control, e.g. com.example.unityplugin.")
    parser.add_argument("--author", help="Rebrand: publisher name recorded in every package.json.")
    parser.add_argument("--author-email", help="Rebrand: support address recorded in every package.json.")
    parser.add_argument("--author-url", help="Rebrand: publisher URL recorded in every package.json.")
    parser.add_argument("--display-prefix", help="Rebrand: replaces the 'Apple.' displayName prefix.")
    parser.add_argument("--bundle-prefix",
                        help="Native bundle identifier prefix. Applied as a build setting, so it needs no file edit. "
                             "Defaults to --package-prefix when rebranding.")
    parser.add_argument("--sign", action="store_true",
                        help="Stage the built packages for signing in the Editor instead of collecting them. "
                             "Unity signs only at pack time and only from a signed-in Editor, so this stops "
                             "with instructions; finish with --collect-signed.")
    parser.add_argument("--collect-signed", action="store_true", dest="collect_signed",
                        help="Verify and collect what the Editor signed. Builds nothing.")
    parser.add_argument("--publish", metavar="TAG",
                        help="Attach the packages in -o to a draft GitHub release at TAG, after confirming each "
                             "one is signed and stamped with the commit TAG names. Builds nothing.")
    parser.add_argument("--in-place", action="store_true",
                        help="Build in the working tree instead of a throwaway snapshot. A rebrand will modify files.")
    args = parser.parse_args()

    plugins = ALL_PLUGINS if "all" in args.plugins else args.plugins
    for plugin in plugins:
        if plugin not in ALL_PLUGINS:
            sys.exit(f"error: unknown plug-in '{plugin}'. Choices: {', '.join(ALL_PLUGINS)}")

    identity_flags = {"--package-prefix": args.package_prefix, "--author": args.author,
                      "--author-email": args.author_email, "--author-url": args.author_url,
                      "--display-prefix": args.display_prefix, "--bundle-prefix": args.bundle_prefix,
                      "--publisher": args.publisher}
    if args.no_rebrand:
        # Silently ignoring these would produce an Apple-identity build from a command line that asks for a
        # rebranded one, which is exactly the mistake worth being loud about.
        conflicting = sorted(flag for flag, value in identity_flags.items() if value)
        if conflicting:
            sys.exit(f"error: --no-rebrand cannot be combined with {', '.join(conflicting)}.")
        publisher = None
    else:
        publisher = upi_publisher.load(args.publisher, required=bool(args.publisher))

    if publisher:
        args.package_prefix = args.package_prefix or publisher.package_prefix
        args.author = args.author or publisher.author_name
        args.author_email = args.author_email or publisher.author_email
        args.author_url = args.author_url or publisher.author_url
        args.display_prefix = args.display_prefix or publisher.display_prefix
        args.bundle_prefix = args.bundle_prefix or publisher.bundle_prefix

    owner_org_id = publisher.owner_org_id if publisher else ""
    if args.sign and not owner_org_id:
        sys.exit("error: --sign needs owner_org_id in publisher.toml. It is the Unity organization a signed\n"
                 "       package is attributed to, and Client.Pack will not sign without one.")
    if args.sign and args.collect_signed:
        sys.exit("error: --sign and --collect-signed are separate phases; the Editor runs between them.")
    if args.publish and (args.sign or args.collect_signed):
        sys.exit("error: --publish is the phase after --collect-signed, and runs on its own.")

    rebranding = bool(args.package_prefix)
    if rebranding and not args.author:
        sys.exit("error: --package-prefix requires --author.")
    if rebranding and not args.bundle_prefix:
        args.bundle_prefix = args.package_prefix

    identity_name = None
    if args.codesign_identity:
        identity_name = signing_identity_name(args.codesign_identity)
        if identity_name is None:
            sys.exit(f"error: no code signing identity on this machine matches {args.codesign_identity}.\n"
                     "       Run 'security find-identity -v -p codesigning' to list them.")

    print("Apple Unity Plug-Ins release")
    print(f"  plug-ins:       {', '.join(plugins)}")
    print(f"  platforms:      {', '.join(args.platforms)}")
    print(f"  identity:       {identity_name or 'none (unsigned)'}")
    print(f"  identity file:  {publisher.source.name if publisher else 'none (--no-rebrand)'}")
    print(f"  package prefix: {args.package_prefix or 'com.apple.unityplugin (unchanged)'}")
    print(f"  author:         {args.author or 'Apple, Inc (unchanged)'}")
    print(f"  bundle prefix:  {args.bundle_prefix or 'unchanged'}")
    print(f"  mode:           {'in place' if args.in_place else 'snapshot worktree'}")

    if args.keychain_path:
        print("\nKeychain")
        unlock_keychain(args.keychain_path)

    final_output = pathlib.Path(args.output_path)
    if not final_output.is_absolute():
        final_output = (REPO_ROOT / final_output).resolve()
    final_output.mkdir(parents=True, exist_ok=True)

    if args.publish:
        print("Publishing")
        expected = None
        if args.package_prefix:
            expected = {f"{args.package_prefix}.{plugin.lower()}" for plugin in plugins}
        return publish_release(args.publish, final_output, expected)

    if args.collect_signed:
        print("Collecting signed packages")
        return collect_signed(final_output)

    worktree = None
    try:
        if args.in_place:
            build_root = REPO_ROOT
        else:
            print("\nSnapshot")
            worktree = REPO_ROOT / ".release-worktree"
            snapshot_to_worktree(worktree)
            build_root = worktree

        if rebranding:
            print("\nRebrand")
            rebrand = [sys.executable, "scripts/python/upi_rebrand.py",
                       "--package-prefix", args.package_prefix, "--author", args.author, "--apply"]
            for flag, value in (("--author-email", args.author_email),
                                ("--author-url", args.author_url),
                                ("--display-prefix", args.display_prefix),
                                ("--bundle-prefix", args.bundle_prefix)):
                if value:
                    rebrand += [flag, value]
            run(rebrand, cwd=build_root)

        print("\nBuild and pack")
        build_output = build_root / "Build"
        build = [sys.executable, "build.py", "-p", *plugins, "-m", *args.platforms,
                 "-b", "build", "pack", "-o", "Build"]
        if args.codesign_identity:
            build += ["-c", args.codesign_identity]
        # Bundle identifiers come from the xcconfig; overriding the prefix here needs no file edit at all.
        if args.bundle_prefix:
            build += ["-X", f"UPI_BUNDLE_PREFIX={args.bundle_prefix}"]
        run(build, cwd=build_root)

        if not verify_packages(build_output, plugins, identity_name, args.bundle_prefix,
                               args.package_prefix, args.author):
            return 1

        if args.sign:
            print("\nStaging for signing")
            stage_for_signing(build_output, owner_org_id)
        else:
            print("\nCollecting")
            for archive in sorted(build_output.glob("*.tgz")):
                shutil.copy2(archive, final_output / archive.name)
                print(f"  {final_output / archive.name}")

    finally:
        if worktree is not None and worktree.exists():
            git("worktree", "remove", "--force", str(worktree), check=False)
            git("worktree", "prune")
            shutil.rmtree(worktree, ignore_errors=True)
            print(f"\nRemoved snapshot worktree {worktree}")

    if args.sign:
        print("\nStaged, not released: the packages are unsigned until the Editor step above has run.")
    else:
        print("\nRelease complete.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
