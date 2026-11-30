# Working in this repository

Notes for whoever — person or agent — is changing this checkout.

## Releases are an agent decision

When a change needs a tag before consumers can use it, decide and do it in the
same piece of work: bump the version, make sure CI is green, tag `vX.Y.Z`,
publish, then verify the published coordinate resolves (the registry URL, the
release asset, or the package's `--version`) and record the result in the
release notes or changelog. Do not stop to ask.

The gates that still apply are the mechanical ones: green CI before the tag,
one issue per pull request, Conventional Commits, no secret in the artifact,
and no rebuild or restart of this machine's NixOS units (or of the phone's
services) without a reason.

## Device work

Run `phone-prepare --json --stay-on` before touching a phone and stop on a
non-zero exit code; do not hand-drive the keyguard. The PIN is in
`$PHONE_SECRETS` — a readable copy is linked at
`~/.config/phone-tools/phone-socks-secrets` — and never goes on a command line,
in a log, or in an issue. Two adb transports to the same phone are normal; use
the serial `phone-state` prints.

## Commits

Conventional Commits, one change per commit. Author and committer
`MBanucu <michael.banucu@googlemail.com>`; the last line of every commit is
`Co-Authored-By: Codebuff <noreply@codebuff.com>`.
