#! /usr/bin/env python3
# Requirements: python3, the signed packages from release.py --collect-signed

"""Place the signed packages into a Unity project as embedded packages, ready for the Asset Store uploader.

The Asset Store is the fourth channel for these plug-ins, after the GitHub release, and the only one this
script cannot finish: Asset Store Tools has no public API and no command line. Its entire surface is
`internal`, and the `InternalsVisibleTo` list names only its own tests, DynamicProxyGenAssembly2, ab-builder
and Inspector-Editor. So this does everything up to the button and then stops.

What it exists to get right is the shape the uploader insists on, which is not the shape a .tgz has:

  - The uploader lists only packages whose PackageSource is Embedded or Local. A `file:` reference to a
    tarball resolves as LocalTarball, which is neither, so packages imported that way are invisible to it
    however correctly they install. Each package therefore has to be extracted into the project's Packages
    folder rather than referenced as an archive.
  - "The UPM package folder and the package.json name must match the package's technical name." A tarball
    extracts to `package/`, so the extraction has to be renamed to the package name, and that name has to
    be reserved in the product draft before the upload will be accepted.

All nine belong to one product. Unity's UPM publishing documentation describes a product as a container for
one or more packages -- "Various packages uploaded and linked to this product draft", each with its own
version history -- and advises splitting a dependency into a product of its own only when it is shared
across products. Apple.Core is shared across the other eight, but all nine are in this one product, so it
stays where it is.

Examples:
    ./publish.py --project "~/code/github/Distribution/KeepSimple/Enhanced Plugins for Apple Platforms" \\
                 -i ../unityplugins-signed-20261128 --tag 2026.11.28
        Verify the nine packages carry the commit that tag names, then place them in the project.

    ./publish.py --project <path> -i <dir> --dry-run
        Report what would be placed and what the product draft needs reserved, and change nothing.
"""

import argparse
import json
import os
import pathlib
import shutil
import sys

REPO_ROOT = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(REPO_ROOT))
import release  # noqa: E402  -- reuses the tarball readers that release.py already verifies against

# Unity's documented ceiling for a single UPM package on the Asset Store. Ours are nowhere near it, but a
# package that exceeds it is rejected after the upload rather than before, which is a slow way to find out.
PACKAGE_SIZE_LIMIT = 550 * 1024 * 1024


def describe(tarball):
    """Reads a package's identity and provenance out of the tarball without extracting it."""
    manifest = release.package_manifest(tarball)
    stamp = manifest.get("repository") or {}
    return {"name": manifest.get("name"),
            "version": manifest.get("version"),
            "signed": release.package_is_signed(tarball),
            "revision": stamp.get("revision"),
            "url": stamp.get("url"),
            "size": tarball.stat().st_size,
            "tarball": tarball}


def verify(packages, expected_revision):
    """Everything that would make an upload wrong, checked before anything is written.

    The revisions have to agree with each other whether or not a tag was named. Nine packages built from
    different commits would install perfectly and leave no way to say afterwards what the product contained,
    which is the problem the signing pipeline was built to avoid.
    """
    problems = []
    for package in packages:
        label = package["tarball"].name
        if not package["name"]:
            problems.append(f"{label}: package.json has no name")
        if not package["signed"]:
            problems.append(f"{label}: not signed")
        if not package["revision"]:
            problems.append(f"{label}: no repository stamp, so it carries no commit provenance")
        if package["size"] > PACKAGE_SIZE_LIMIT:
            problems.append(f"{label}: {package['size'] / 1024 / 1024:.0f} MB exceeds the "
                            f"{PACKAGE_SIZE_LIMIT / 1024 / 1024:.0f} MB limit for one UPM package")

    revisions = {package["revision"] for package in packages if package["revision"]}
    if len(revisions) > 1:
        problems.append(f"the packages were built from {len(revisions)} different commits: "
                        f"{sorted(revision[:10] for revision in revisions)}")
    elif expected_revision and revisions and expected_revision not in revisions:
        problems.append(f"the packages are stamped {sorted(revisions)[0][:10]} but the tag names "
                        f"{expected_revision[:10]}")
    return problems


def place(package, packages_directory, dry_run):
    """Extracts one package into Packages/<package name>/, which is the layout the uploader requires."""
    destination = packages_directory / package["name"]
    if dry_run:
        return destination

    # A stale copy of a previous version would otherwise survive alongside the new one: the extraction only
    # overwrites the files it brings, and Unity would import whatever was left behind.
    if destination.exists():
        shutil.rmtree(destination)

    staging = packages_directory / f".{package['name']}.incoming"
    shutil.rmtree(staging, ignore_errors=True)
    try:
        release.extract_package(package["tarball"], staging)
        extracted = staging / "package"
        if not (extracted / "package.json").is_file():
            sys.exit(f"error: {package['tarball'].name} does not contain package/package.json")
        # The attestation signs the tarball, and the tarball is not what goes to the store -- Unity packs and
        # signs the product itself. Leaving it behind would ship a signature for an archive that no longer
        # exists, so it does not travel into this channel.
        attestation = extracted / ".attestation.p7m"
        if attestation.exists():
            attestation.unlink()
        extracted.rename(destination)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return destination


def rewrite_manifest(manifest_path, package_names, dry_run):
    """Drops our packages from the project manifest, because they are embedded now.

    An embedded package and a dependency of the same name are two answers to one question. Unity resolves it
    in favour of the embedded copy, so leaving the dependency behind changes nothing about what is imported
    and everything about what the file appears to say.
    """
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    dependencies = manifest.get("dependencies", {})
    removed = sorted(name for name in dependencies if name in package_names)
    if not removed or dry_run:
        return removed
    for name in removed:
        del dependencies[name]
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return removed


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--project", required=True, metavar="PATH",
                        help="Unity project to place the packages in. Deliberately not defaulted: the "
                             "distribution project lives outside this repository, so its path is local to "
                             "whoever is publishing and has no business being committed here.")
    parser.add_argument("-i", "--packages", default="Build", metavar="PATH",
                        help="Directory holding the signed .tgz files from --collect-signed. Default 'Build'.")
    parser.add_argument("--tag", help="Require every package to be stamped with the commit this tag names.")
    parser.add_argument("--dry-run", action="store_true",
                        help="Report what would happen and write nothing.")
    args = parser.parse_args()

    project = pathlib.Path(os.path.expanduser(args.project)).resolve()
    if not (project / "ProjectSettings" / "ProjectVersion.txt").is_file():
        sys.exit(f"error: {project} does not look like a Unity project (no ProjectSettings/ProjectVersion.txt).")
    packages_directory = project / "Packages"
    manifest_path = packages_directory / "manifest.json"
    if not manifest_path.is_file():
        sys.exit(f"error: {manifest_path} does not exist.")

    source = pathlib.Path(os.path.expanduser(args.packages))
    if not source.is_absolute():
        source = (REPO_ROOT / source).resolve()
    tarballs = sorted(source.glob("*.tgz"))
    if not tarballs:
        sys.exit(f"error: no .tgz packages in {source}. Run release.py --collect-signed first.")

    expected_revision = None
    if args.tag:
        expected_revision = release.git("rev-parse", f"{args.tag}^{{commit}}", check=False)
        if not expected_revision:
            sys.exit(f"error: no tag '{args.tag}' in this repository.")

    packages = [describe(tarball) for tarball in tarballs]
    editor = (project / "ProjectSettings" / "ProjectVersion.txt").read_text(encoding="utf-8").split()[1]

    print("Asset Store staging")
    print(f"  project:   {project}")
    print(f"  editor:    {editor}")
    print(f"  packages:  {len(packages)} from {source}")
    if args.tag:
        print(f"  tag:       {args.tag} -> {expected_revision[:10]}")

    problems = verify(packages, expected_revision)
    if problems:
        print()
        for problem in problems:
            print(f"  {problem}")
        sys.exit(f"error: {len(problems)} problem(s); nothing placed.")

    revision = packages[0]["revision"]
    print(f"  all signed, all stamped {revision[:10]}")

    print(f"\n{'Would place' if args.dry_run else 'Placing'}")
    for package in packages:
        destination = place(package, packages_directory, args.dry_run)
        print(f"  {package['name']}  {package['version']}  ->  Packages/{destination.name}/")

    names = {package["name"] for package in packages}
    removed = rewrite_manifest(manifest_path, names, args.dry_run)
    if removed:
        verb = "would drop" if args.dry_run else "dropped"
        noun = "dependency" if len(removed) == 1 else "dependencies"
        print(f"\n  {verb} {len(removed)} now-redundant {noun} from Packages/manifest.json: "
              f"{', '.join(removed)}")

    print("\nTechnical names the product draft has to have reserved, one per package:")
    for package in sorted(packages, key=lambda p: p["name"]):
        print(f"  {package['name']}")

    print("\nThe rest is in the Editor, and the upload is yours to click:")
    print(f"  1. Open the project. Package Manager should show {len(packages)} packages under 'In Project'.")
    print("  2. Tools > Asset Store > Validator, validation type UPM, once per package.")
    print("  3. Tools > Asset Store > Uploader > UPM Packages tab, then Upload on each package.")
    print("     The uploader lists only embedded and local packages, which is what they now are.")
    if args.dry_run:
        print("\nDry run: nothing was written.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
