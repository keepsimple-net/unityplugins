# UpiPacker

A Unity project with one job: produce **signed** package tarballs.

Unity began checking tarball signatures in 6.3 and, from 6.7, enforces a trust policy that refuses
an unsigned package outright under either of the two stricter thresholds. A signature cannot be
attached to a tarball after the fact -- only Unity's own pack step can create one -- so a package
that is going to be installed from a tarball has to be packed by the Editor rather than by `tar`.

`Client.Pack(packageFolder, targetFolder, ownerOrgId)` is the API that does it. It needs a signed-in
user token, which a self-launched batch-mode Editor does not have: packing one unsigned succeeds in
batch mode, but passing an organization fails with

    `unityInfo.upmRegistry.userToken` is required when `options.ownerOrgId` is defined.

Hence the menu item. Open this project through Unity Hub, so the Editor starts with a session, and
the signing runs under your own login. No password is ever passed on a command line, which matters
because command-line arguments are readable by any local process -- the same reason `release.py`
takes the keychain password from the environment.

## Use

`release.py` stages the packages and writes `.release-sign/job.json` at the repository root. Then:

1. Open this project in Unity Hub, signed in as a member of the owning organization.
2. **Keep Simple > Sign Staged Packages**.
3. The signed tarballs land in the output folder named by the job, and `.release-sign/result.json`
   records what happened to each one.

Nothing here ships to anyone. This project is build tooling and is never packed into a package.
