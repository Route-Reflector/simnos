
# Github actions
A really nice feature to have always is a fully automated platform which tests the code in multiple platforms at once. In this case we are using Github Actions to do so. The configuration is stored in the `.github/workflows` folder.

## Current workflows

- `main.yml`: It ensures the correctness of the code. On every pull request and push it checks the code style, runs the test suite on Linux, builds the Docker image, and scans it with Trivy (`docker-scan`). Tag pushes, the weekly schedule (Monday 00:00 UTC) and manual runs (`gh workflow run main.yml --ref <branch>`) also run the full matrix on macOS and Windows. The weekly schedule runs on the default branch (`main`) only, so on `2.x` use a manual run before a release.
- `docker-scan.yml`: A reusable workflow that builds the runtime Docker image and fails on a CRITICAL / HIGH vulnerability that has a fixed version, or on a CRITICAL / HIGH secret found in the image. It is called by `main.yml` and by the release workflow, so a vulnerability in the base image shows up in CI before it can block a release.
- `pypi-publish.yml` (shown as **Release**): Runs when a GitHub Release is published. It runs its gates first (the Docker scan, the package build, and the tag and PyPI checks), then pushes the image to GHCR, and uploads to PyPI last. See [Releasing](#releasing).
- `docs.yml`: It deploys automatically a newly updated documentation to the `gh-pages` branch.
- `compatibility.yml`: Interop tests against netmiko / scrapli / ansible. Manual runs only (`gh workflow run compatibility.yml --ref <branch>`).

## Releasing

The Release workflow publishes final versions only (`vX.Y.Z`). Release candidates are shipped as git tags without a GitHub Release.

This is the `2.x` maintenance branch: v2 releases (critical / security fixes only) are cut from `2.x`, not from `main`. A v2 release moves the `2` / `2.Y` Docker tags but never `latest`, which stays on the newest v3.

1. Bump `version` in `pyproject.toml`, run `uv lock`, and give the changelog (`docs/changelog.md`) a `## vX.Y.Z - YYYY-MM-DD` heading. Merge this to `2.x`.
2. Check that `main.yml` on the `2.x` commit you will tag is green, **including `docker-scan`**. `docker-scan` is not a required check (a vulnerability in the base image is unrelated to most pull requests, so it should not block their merge), which is why it has to be checked here.
3. Push an annotated tag `vX.Y.Z` on that commit. The tag push runs `main.yml` again, this time with the macOS / Windows full matrix. **Wait until that run is green.**
4. Publish a GitHub Release for the tag (not marked as a pre-release). Publish one release at a time.

The Release workflow then runs, in this order:

1. **Gates:** the Docker scan; the package build; the tag check (a final `vX.Y.Z` that matches the `pyproject.toml` version, on a Release not marked as a pre-release); a check that PyPI does not already hold a file of this version with different content.
2. **Docker publish job:** builds the `linux/amd64` / `linux/arm64` images and pushes them to GHCR.
3. **PyPI publish job:** uploads the package. It goes last because PyPI never accepts a version twice, while a GHCR tag can be pushed again.

What the Docker scan covers:

- It fails on CRITICAL / HIGH vulnerabilities that have a fixed version, and on CRITICAL / HIGH secrets found in the image. A vulnerability with no fix yet does not block the release; it is still listed in the Security tab when the SARIF upload succeeds.
- It scans the `linux/amd64` image only, and the Docker publish job builds both images again. Findings specific to `linux/arm64`, or differences introduced by that rebuild, are not checked by the gate.

Shared Docker tags (`latest`, `X`, `X.Y`) move only when the release is the newest final version in their scope, judged by the git tags. Re-running an older release therefore does not point them back at it, as long as the newer git tags exist. If you abandon a release before anything reached PyPI, delete its git tag: otherwise, since it looks newer, it keeps the releases below it from moving the shared tags. (Deleting the git tag does not remove what was already pushed to GHCR.) This applies to releases made with the current workflow; a re-run uses the workflow of its own tag.

If the Release workflow fails, first check what PyPI holds for the version (`https://pypi.org/project/simnos/X.Y.Z/`):

- **PyPI has never received a file of this version:** the version can still be used (an image the run pushed to GHCR is overwritten later).
    - No change needed on our side (a transient error, or a base image fixed upstream since): open the failed run and use **Re-run failed jobs**, or **Re-run all jobs** if the run ended as cancelled. Re-runs are possible for 30 days.
    - The Release was marked as a pre-release by mistake: delete the GitHub Release (keep the tag) and publish it again without the mark. A re-run would only repeat the same event.
    - The fix needs a change: fix it on `2.x`, delete the GitHub Release and the tag (`git tag -d vX.Y.Z` and `git push origin :refs/tags/vX.Y.Z`), then repeat steps 3–4 on the fixed commit with the same version: push the tag, wait for its `main.yml` run, and publish the Release.
- **Some or all files are on PyPI:** do not move the tag.
    - Only part of the upload went through and nothing needs to change: use **Re-run failed jobs**. PyPI accepts the files it already has again (same content) and adds the rest. PyPI rejects new files for a release older than 14 days, so do this soon.
    - Anything else (a change is needed, or the files on PyPI differ from the build): release the next version.

## Testing workflows locally
In the case that you want to change any of the workflows, instead of doing 1000 pull-requests or commits to try it out, it is possible (and recommended) to run the workflows locally. To do so, you need to install the `act` package. Refer to their [official documentation](https://nektosact.com/) for more information. With the command `act` you can run the workflows locally. That's all!

!!! tip
    The full command is: **`act -P ubuntu-latest=ghcr.io/catthehacker/ubuntu:act-latest`**

!!! failure
    Currently, the default runner does not work. It is recommended to use the `ghcr.io/catthehacker/ubuntu:act-latest`. Therefore the full command is `act -P ubuntu-latest=ghcr.io/catthehacker/ubuntu:act-latest`. In this case the image is way larger... but it works. As well see this [Github notice](https://github.blog/changelog/2024-03-07-github-actions-all-actions-will-run-on-node20-instead-of-node16-by-default/).
